"""Muse 用 CLI 入口(`rigol-muse`)。

MCP サーバー(server.py)がプロセス内に接続状態と confirm トークンを保持する
のに対し、本 CLI は **1実行 = 1セッション** とし、起動 → 接続 → 操作 →
切断 → 結果 JSON を stdout に1つだけ出して終了する。プロセスを跨いだ状態を
必要としないホスト(Muse)から、MCP と同じ service 層を使って機器を操作する
ための入口である。設計の経緯は docs/muse-integration.md を参照。

終了コード:
- 0: 正常
- 1: 機器・パラメータ等のエラー(結果 JSON に機械可読エラーを含む)
- 2: 承認不足(RESTRICTED / DANGEROUS な操作に承認フラグ
  --allow-restricted / --allow-dangerous が無い。SCPI は1バイトも
  送っておらず、その旨を結果 JSON の detail.scpi_sent=false で明示する)

機器は単一セッション前提なので、実行全体をホスト上のロックファイルで
直列化する(flock)。ロックが取れなければ待たずに SCOPE_BUSY を返す
(設計書 §5.2-3)。このロックで防げるのは CLI 同士の競合だけで、手元で
動かす MCP サーバーとの同時アクセスは運用ルールで避ける。
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import os
import signal
import sys
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

from .cli_dispatch import (
    APPROVAL_REQUIRED,
    Approval,
    CliSession,
    _CliAuditLogger,
    call_tool,
    check_approval,
    check_effective_approval,
    check_fixed_class_approval,
    validate_setup_values,
    validate_static_call,
    validate_tool_args,
)
from .safety import OperationClass
from .config import Config, load_config
from .errors import ErrorCode, ScopeError
from .service import ConnectionManager

# 実機なしで試すためのフラグ(server.py の FAKE_ENV_VAR と同じ環境変数)
FAKE_ENV_VAR = "RIGOL_MCP_FAKE"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

DEFAULT_TIMEOUT_S = 120.0

#: 実行直列化ロックの置き場所を上書きする環境変数
LOCK_ENV_VAR = "RIGOL_MUSE_LOCK_FILE"


def _default_lock_path(env: Mapping[str, str] | None = None) -> Path:
    """ロックファイルの既定パス(監査ログと同じ XDG state 配下の流儀)。"""
    env = os.environ if env is None else env
    override = env.get(LOCK_ENV_VAR)
    if override:
        return Path(override).expanduser()
    state_home = env.get("XDG_STATE_HOME") or "~/.local/state"
    return (
        Path(state_home).expanduser()
        / "rigol-oscilloscope-mcp"
        / "rigol-muse.lock"
    )


@contextlib.contextmanager
def _device_lock(path: Path) -> Iterator[None]:
    """機器アクセスの排他ロックを取る。取れなければ SCOPE_BUSY で即座に失敗。

    待つことはしない(キューで黙って溜まるより、呼び出し側が即座に
    「使用中」と伝えられる方がよい、という設計書 §5.2-3 の判断)。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ScopeError(
                "SCOPE_BUSY",
                "another rigol-muse run is using the device; retry later",
                {"lock_file": str(path)},
            ) from None
        yield
    finally:
        os.close(fd)  # fd を閉じればロックは解放される


def _fake_enabled(env: Mapping[str, str] | None = None) -> bool:
    value = (os.environ if env is None else env).get(FAKE_ENV_VAR)
    return value is not None and value.strip().lower() in _TRUTHY


def _fake_transport_factory() -> Callable[[str, str, int, float], Any]:
    """FakeScope を1台だけ持ち、再接続でも同じ状態を返すファクトリ(server.py と同じ)。"""
    from .testing import FakeScope, FakeTransport  # noqa: PLC0415 - 通常経路には載せない

    scope = FakeScope()

    def factory(transport: str, address: str, port: int, timeout_s: float) -> FakeTransport:
        return FakeTransport(scope)

    return factory


def _build_manager(
    config: Config, approval: Approval | None = None
) -> ConnectionManager:
    # 接続自体の監査にも via を付ける(書き込み系は CliSession 側の
    # ControlService が同じ流儀で付与する)
    audit = _CliAuditLogger(
        config.audit_log, approval if approval is not None else Approval()
    )
    factory = _fake_transport_factory() if _fake_enabled() else None
    return ConnectionManager(config, transport_factory=factory, audit=audit)


class _OverallTimeout(Exception):
    """CLI 全体の実行時間上限を超えた。"""


def _run_with_timeout(seconds: float, fn: Callable[[], dict]) -> dict:
    """fn を全体タイムアウトつきで実行する(SIGALRM が使える環境のみ)。"""
    if seconds <= 0 or not hasattr(signal, "SIGALRM"):
        return fn()

    def handler(signum: int, frame: Any) -> None:
        raise _OverallTimeout

    previous = signal.signal(signal.SIGALRM, handler)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        return fn()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


# --------------------------------------------------------------------------
# コマンド実装(すべて接続済みセッションに対して動く)
# --------------------------------------------------------------------------


def _parse_call_args(args: argparse.Namespace) -> dict:
    """`call` の --args を JSON として読み、オブジェクトであることを確かめる。

    ロック取得・接続の前に呼べるよう、セッションには触れない
    (execute の事前検証が使う)。
    """
    raw = sys.stdin.read() if args.args == "-" else args.args
    try:
        tool_args = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"--args is not valid JSON: {exc}",
            {"tool": args.tool},
        ) from exc
    if not isinstance(tool_args, dict):
        # JSON の null は Python の None になり、call_tool の「引数省略」と
        # 区別できない。CLI の契約(--args は JSON オブジェクト)としてここで弾く
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            "--args must be a JSON object",
            {"tool": args.tool},
        )
    return tool_args


def _cmd_call(session: CliSession, args: argparse.Namespace) -> dict:
    # 事前検証で読み済みならそれを使う(stdin を二度読みしない)
    tool_args = getattr(args, "parsed_tool_args", None)
    if tool_args is None:
        tool_args = _parse_call_args(args)
    return call_tool(session, args.tool, tool_args)


def _cmd_inspect(session: CliSession, args: argparse.Namespace) -> dict:
    sections = _split_list(args.sections) if args.sections else None
    return {
        "connection": session.scope_identify(),
        "capabilities": session.get_capabilities(),
        "state": session.get_state(sections),
    }


def _split_list(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _cmd_measure(session: CliSession, args: argparse.Namespace) -> dict:
    measurements = _split_list(args.measurements)
    result: dict[str, Any] = {
        "measurement": session.measure(args.channel, measurements, args.channel_b)
    }
    if args.statistics:
        result["statistics"] = session.get_measurement_statistics(
            args.channel, measurements, channel_b=args.channel_b
        )
    return result


# capture で --analyses を付けた場合の注記。analyze_waveform は service 層で
# 波形を取り直してから解析するため、連続取得中は同一実行で保存した波形と
# 別アクイジションになり得る(合成自体は設計どおり。共通層は変えない)
_ANALYSIS_NOTE = (
    "analysis is computed from a separate acquisition: analyze_waveform "
    "re-reads the waveform, so while the acquisition is running it may "
    "differ from the waveform saved in this run. Stop the acquisition "
    "first if both must describe the same acquisition."
)


def _cmd_capture(session: CliSession, args: argparse.Namespace) -> dict:
    result: dict[str, Any] = {}
    if not args.no_screenshot:
        result["screenshot"] = session.capture_screenshot(
            path=args.screenshot_path, format=args.format
        )
    if not args.no_waveform:
        result["waveform"] = session.capture_waveform(
            args.channel, max_points=args.max_points
        )
    if args.analyses:
        result["analysis"] = session.analyze_waveform(
            args.channel,
            analyses=_split_list(args.analyses),
            max_points=args.max_points,
        )
        result["analysis_note"] = _ANALYSIS_NOTE
    return result


#: afg 複合コマンドの設定項目(CliSession.configure_afg の引数名に対応)
_AFG_CONFIGURE_KEYS = (
    "waveform",
    "frequency_hz",
    "amplitude_vpp",
    "offset_v",
    "phase_deg",
    "duty_percent",
    "symmetry_percent",
    "impedance",
    "arb_file",
)


def _parse_afg_modulation(args: argparse.Namespace) -> dict | None:
    """afg の --modulation(JSON オブジェクト)を読み、dict にして返す。

    modulation は configure_afg の dict 引数なので、基本項目のような
    個別オプションではなく JSON で受ける(`call` / `setup` の流儀)。
    読み結果は args に持たせ、事前検証と本体で stdin を二度読まない
    ようにする。変調は出力状態には触れない(configure_afg は
    SAFE_WRITE のままで、承認区分には影響しない)。
    """
    parsed = getattr(args, "parsed_modulation", None)
    if parsed is not None:
        return parsed
    raw = getattr(args, "modulation_json", None)
    if raw is None:
        return None
    text = sys.stdin.read() if raw == "-" else raw
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"--modulation is not valid JSON: {exc}",
            {"tool": "configure_afg", "argument": "modulation"},
        ) from exc
    if not isinstance(parsed, dict):
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            "--modulation must be a JSON object",
            {"tool": "configure_afg", "argument": "modulation"},
        )
    args.parsed_modulation = parsed
    return parsed


def _afg_configure_args(args: argparse.Namespace) -> dict:
    """afg の設定項目(指定されたものだけ)を configure_afg の引数にする。"""
    configure = {
        key: getattr(args, key) for key in _AFG_CONFIGURE_KEYS
    }
    result = {
        "channel": args.channel,
        **{key: value for key, value in configure.items() if value is not None},
    }
    modulation = _parse_afg_modulation(args)
    if modulation is not None:
        result["modulation"] = modulation
    return result


def _cmd_afg(session: CliSession, args: argparse.Namespace) -> dict:
    """AFG の設定 → 状態確認 →(承認時のみ)出力 ON/OFF を1接続で行う。

    設定(configure_afg)は SAFE_WRITE、出力 ON(enable_afg)は
    DANGEROUS_WRITE で --allow-dangerous が要る(承認判定は dispatch 層が
    接続前に済ませてあり、call_tool でも再確認する)。出力 OFF
    (disable_afg)は安全方向なので承認なしで実行できる。
    """
    result: dict[str, Any] = {"channel": args.channel}
    configure = _afg_configure_args(args)
    if len(configure) > 1:  # channel 以外に指定がある場合だけ設定する
        result["configure"] = call_tool(session, "configure_afg", configure)
    result["state"] = session.get_afg_state(args.channel)
    if args.output == "on":
        result["output"] = call_tool(
            session, "enable_afg", {"channel": args.channel}
        )
        result["state"] = session.get_afg_state(args.channel)
    elif args.output == "off":
        result["output"] = call_tool(
            session, "disable_afg", {"channel": args.channel}
        )
        result["state"] = session.get_afg_state(args.channel)
    return result


def _cmd_restore_point(session: CliSession, args: argparse.Namespace) -> dict:
    """変更前の退避を単独で行う(restore_setup で戻せる .stp を保存する)。"""
    return {"restore_point": session.save_setup(path=args.path)}


#: setup の --set で指定できるセクション → 対応する configure Tool。
#: 適用順はこの定義順(channel → timebase → trigger → acquisition)
_SETUP_SECTIONS: dict[str, str] = {
    "channel": "configure_channel",
    "timebase": "configure_timebase",
    "trigger": "configure_trigger",
    "acquisition": "configure_acquisition",
}


def _parse_setup_plan(
    session: CliSession, args: argparse.Namespace
) -> list[tuple[str, dict]]:
    """`setup` の --set を読み、セクション単位の静的検証まで済ませた計画を返す。

    セクション名・引数名・必須・型・昇格(impedance="50" 等)はここで全件
    検証する。ロック取得・接続の前に呼べる(execute の事前検証が使う)。
    値の範囲・enum の検証は接続後に validate_setup_values が担う。

    承認判定は引数検証より先に、全セクション分を済ませる: 未承認の
    RESTRICTED セクション(昇格する channel 等)が混ざる setup は、引数の
    正しさ以前に APPROVAL_REQUIRED で拒否する(`call` の
    validate_static_call と同じ原則。未承認の呼び出しに検証の詳細を
    返さない)。
    """
    raw = sys.stdin.read() if args.set == "-" else args.set
    try:
        spec = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"--set is not valid JSON: {exc}",
            {},
        ) from exc
    if not isinstance(spec, dict) or not spec:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            "--set must be a non-empty JSON object with sections: "
            + ", ".join(_SETUP_SECTIONS),
            {},
        )
    unknown_sections = sorted(set(spec) - set(_SETUP_SECTIONS))
    if unknown_sections:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"unknown setup sections: {unknown_sections} "
            f"(allowed: {sorted(_SETUP_SECTIONS)})",
            {"sections": unknown_sections},
        )
    sections: list[tuple[str, dict]] = []
    for section, tool in _SETUP_SECTIONS.items():
        if section not in spec:
            continue
        tool_args = spec[section]
        if not isinstance(tool_args, dict):
            raise ScopeError(
                ErrorCode.INVALID_PARAMETER,
                f"setup section {section!r} must be a JSON object",
                {"section": section},
            )
        sections.append((tool, tool_args))
    # 承認判定(実効クラス)は引数検証より先に全セクション分を済ませる
    for tool, tool_args in sections:
        check_effective_approval(tool, tool_args, session.approval)
    plan: list[tuple[str, dict]] = []
    for tool, tool_args in sections:
        validate_tool_args(session, tool, tool_args)
        plan.append((tool, tool_args))
    return plan


def _cmd_setup(session: CliSession, args: argparse.Namespace) -> dict:
    """設定変更をまとめて行う: 検証 → 変更前 state → 退避 → 適用 → 変更後 state。

    全セクションの検証(静的な引数検査 + 値の範囲・enum 検証)が終わるまで
    変更系コマンドは1つも送らない(途中のセクションだけ適用された状態を
    作らない)。退避(save_setup)は既定で取り、--no-restore-point で省略
    できる。退避先は結果に含めるので、戻すときは restore_setup
    (PR-3 の承認フロー)で使える。
    """
    # 事前検証で読み済みならそれを使う(stdin を二度読みしない)
    plan = getattr(args, "setup_plan", None)
    if plan is None:
        plan = _parse_setup_plan(session, args)
    # 値の検証は接続が要る(driver のプロファイル依存)ため、接続後・
    # 変更開始前に全セクション分を先行させる。不正があれば変更も
    # 退避も始めない
    validate_setup_values(session, plan)

    result: dict[str, Any] = {"before": session.get_state()}
    if not args.no_restore_point:
        result["restore_point"] = session.save_setup()
    applied: dict[str, Any] = {}
    for tool, tool_args in plan:
        applied[tool] = call_tool(session, tool, tool_args)
    result["applied"] = applied
    result["after"] = session.get_state()
    return result


def _cmd_acquire(session: CliSession, args: argparse.Namespace) -> dict:
    """取り込み制御(run / stop / single / force_trigger)+ 結果の状態確認。"""
    if args.action == "run":
        outcome = session.run()
    elif args.action == "stop":
        outcome = session.stop()
    elif args.action == "single":
        outcome = session.single(args.wait_s)
    else:  # force_trigger(argparse の choices で保証される)
        outcome = session.force_trigger(args.wait_s)
    return {
        "action": args.action,
        "result": outcome,
        "acquisition": session.get_acquisition_state(),
    }


_COMMANDS: dict[str, Callable[[CliSession, argparse.Namespace], dict]] = {
    "call": _cmd_call,
    "inspect": _cmd_inspect,
    "measure": _cmd_measure,
    "capture": _cmd_capture,
    "setup": _cmd_setup,
    "acquire": _cmd_acquire,
    "restore-point": _cmd_restore_point,
    "afg": _cmd_afg,
}


# --------------------------------------------------------------------------
# 実行の枠組み
# --------------------------------------------------------------------------


def _prevalidate(args: argparse.Namespace, session: CliSession) -> None:
    """ロック取得・接続の前に済ませられる検証をここで終わらせる。

    - call: 固定クラス Tool の承認判定(--args の読みより先)、
      --args の JSON 読みと静的検証(Tool の有無・承認クラス・
      引数名/必須/型/昇格)
    - setup: --set の読みとセクション単位の静的検証
    - afg: 出力 ON の承認判定(引数処理より先)と、設定項目の静的検証

    不正な呼び出しが、機器を掴んでから失敗したり、他実行中だと
    INVALID_PARAMETER でなく SCOPE_BUSY に化けたりしないようにする。
    読み結果は args に持たせ、コマンド本体が stdin を二度読まない
    ようにする。値の範囲・enum などプロファイル依存の検証は接続が
    要るため対象外(setup は接続後に validate_setup_values が担う)。
    """
    if args.command == "call":
        # 固定クラス Tool の承認判定は --args の読み取り・JSON パース
        # より先に行う(クラスが Tool 名だけで確定するため、壊れた
        # JSON でも未承認なら APPROVAL_REQUIRED が先に返る)。格上げ
        # 規則を持つ Tool は実効クラスが引数依存でこの時点では判定
        # できないため対象外とし、パース後の validate_static_call で
        # 判定する(check_fixed_class_approval の docstring 参照)
        check_fixed_class_approval(args.tool, session.approval)
        tool_args = _parse_call_args(args)
        validate_static_call(args.tool, tool_args, session.approval)
        args.parsed_tool_args = tool_args
    elif args.command == "setup":
        args.setup_plan = _parse_setup_plan(session, args)
    elif args.command == "afg":
        # 出力 ON の承認判定は、設定項目の引数処理(--modulation の
        # パースは stdin 読み取りを含む)より先に行う。未承認の実行が
        # 引数エラーの詳細を受け取ったり stdin を消費したりしない
        # ようにする(承認判定は引数処理より先、の原則を afg 経路でも
        # 満たす)
        if args.output == "on":
            check_approval(
                "enable_afg",
                OperationClass.DANGEROUS_WRITE,
                session.approval,
            )
        # 設定項目の静的検証も接続前に済ませる(承認が無いのに接続
        # してから enable_afg で失敗する、という中途半端な実行に
        # しない)
        configure = _afg_configure_args(args)
        if len(configure) > 1:
            validate_tool_args(session, "configure_afg", configure)


def execute(
    argv: list[str],
    *,
    config: Config | None = None,
    manager: ConnectionManager | None = None,
    lock_path: Path | None = None,
) -> tuple[int, dict]:
    """CLI を1回実行し、(終了コード, 結果 dict) を返す。stdout には触らない。

    テストからは config / manager / lock_path を注入できる(FakeScope の
    差し替えと、ロックファイルの隔離)。
    """
    parser = _build_parser()
    try:
        # argparse は --help の本文を stdout へ書く。stdout は結果 JSON 専用
        # という契約を守るため、パース中だけ stdout を stderr へ逃がす
        with contextlib.redirect_stdout(sys.stderr):
            args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse の usage エラー / --help
        if exc.code == 0:  # --help は正常終了でありエラーではない
            return 0, {
                "help": True,
                "message": "help text was written to stderr",
            }
        return 1, {
            "error": True,
            "code": "INVALID_PARAMETER",
            "message": "command line parse failed (see stderr)",
            "detail": {},
        }

    resolved_manager: ConnectionManager | None = manager
    session: CliSession | None = None

    def work() -> dict:
        assert resolved_manager is not None and session is not None
        resolved_manager.connect(
            address=args.address, transport=args.transport, port=args.port
        )
        try:
            return _COMMANDS[args.command](session, args)
        finally:
            resolved_manager.disconnect()

    try:
        # --timeout-s は有限の正数でなければならない。検証をここで行い、
        # 不正値を _run_with_timeout の SIGALRM 設定や素通り実行に委ねない
        # (nan / inf は setitimer で汎用例外になり、0 以下は無制限実行に
        # なってしまうため、どちらも INVALID_PARAMETER として弾く)
        if not math.isfinite(args.timeout_s) or args.timeout_s <= 0:
            raise ScopeError(
                ErrorCode.INVALID_PARAMETER,
                f"--timeout-s must be a finite positive number: {args.timeout_s!r}",
                {"timeout_s": repr(args.timeout_s)},
            )
        # --port も入力の時点で検証する。config 由来のポートは load_config が
        # 1-65535 を検証済みだが、CLI 引数はそちらを通らず、そのまま渡すと
        # 範囲外が接続段の DEVICE_NOT_FOUND 等に化けて、不正入力と機器異常の
        # 区別がつかなくなるため
        if args.port is not None and not (1 <= args.port <= 65535):
            raise ScopeError(
                ErrorCode.INVALID_PARAMETER,
                f"--port must be in the range 1-65535: {args.port!r}",
                {"port": args.port},
            )
        # 設定解決・マネージャ構築もエラーハンドリングの内側に置く。
        # 環境変数の不正値などで ScopeError がここから漏れると、機械可読
        # JSON でなく traceback が出てしまうため
        resolved_config = config if config is not None else load_config()
        # 承認フラグはこの実行にだけ効く。会話での明示承認を受けた
        # 呼び出し側が付けるもので、定数や設定では与えない
        approval = Approval(
            allow_restricted=args.allow_restricted,
            allow_dangerous=args.allow_dangerous,
        )
        if resolved_manager is None:
            resolved_manager = _build_manager(resolved_config, approval)
        session = CliSession(resolved_config, resolved_manager, approval)
        # 静的に検証できるものはロック取得・接続の前に済ませる
        # (不正な呼び出しが機器を占有したり SCOPE_BUSY に化けたりしない)
        _prevalidate(args, session)
        # 接続から切断までをロックで直列化する
        resolved_lock_path = (
            lock_path if lock_path is not None else _default_lock_path()
        )
        with _device_lock(resolved_lock_path):
            result = _run_with_timeout(args.timeout_s, work)
    except _OverallTimeout:
        if resolved_manager is not None:
            try:
                resolved_manager.disconnect()
            except Exception:  # noqa: BLE001 - 後始末の失敗で結果を上書きしない
                pass
        return 1, {
            "error": True,
            "code": "TIMEOUT",
            "message": f"overall timeout of {args.timeout_s} s exceeded; "
            "check the device state with inspect",
            "detail": {"timeout_s": args.timeout_s},
        }
    except ScopeError as exc:
        if exc.code == APPROVAL_REQUIRED:
            # 承認不足は専用の終了コード 2。承認判定は静的検証の段階
            # (接続前)か、遅くとも SCPI 送信前に行われるため、この時点で
            # 機器へは何も送られていない(detail.scpi_sent=false がそれを明示)
            return 2, {"error": True, **exc.to_dict()}
        return 1, {"error": True, **exc.to_dict()}
    except Exception as exc:  # noqa: BLE001 - CLI は例外を漏らさず機械可読に返す
        return 1, {
            "error": True,
            "code": "INTERNAL_ERROR",
            "message": str(exc),
            "detail": {"type": type(exc).__name__},
        }
    return 0, result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rigol-muse",
        description="Operate a RIGOL oscilloscope from Muse "
        "(one run = one session; result is a single JSON object on stdout).",
    )
    parser.add_argument("--address", help="device IP address / VISA resource")
    parser.add_argument("--transport", choices=["lan", "usb"], help="transport")
    parser.add_argument("--port", type=int, help="LAN SCPI port")
    parser.add_argument(
        "--allow-restricted",
        action="store_true",
        help="allow RESTRICTED_WRITE operations in this run only "
        "(requires explicit user approval in the conversation)",
    )
    parser.add_argument(
        "--allow-dangerous",
        action="store_true",
        help="allow DANGEROUS_WRITE operations in this run only "
        "(requires explicit user approval in the conversation; "
        "raw_scpi stays disabled)",
    )
    parser.add_argument(
        "--timeout-s",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"overall timeout in seconds (default {DEFAULT_TIMEOUT_S:g})",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_call = sub.add_parser("call", help="call one tool by name")
    p_call.add_argument("tool", help="tool name (see safety/classes.py)")
    p_call.add_argument(
        "--args",
        default="{}",
        help="arguments as a JSON object, or '-' to read from stdin",
    )

    p_inspect = sub.add_parser(
        "inspect", help="identify + capabilities + state in one run"
    )
    p_inspect.add_argument(
        "--sections",
        help="comma-separated get_state sections "
        "(channels,timebase,trigger,acquisition)",
    )

    p_measure = sub.add_parser("measure", help="measure items on a channel")
    p_measure.add_argument("--channel", required=True)
    p_measure.add_argument(
        "--measurements", required=True, help="comma-separated item names"
    )
    p_measure.add_argument("--channel-b", help="second source for delay/phase items")
    p_measure.add_argument(
        "--statistics", action="store_true", help="also read measurement statistics"
    )

    p_capture = sub.add_parser(
        "capture", help="screenshot + waveform (+ analysis) in one run"
    )
    p_capture.add_argument("--channel", default="CH1")
    p_capture.add_argument("--max-points", type=int)
    p_capture.add_argument("--screenshot-path", help="directory or file path")
    p_capture.add_argument("--format", help="png / jpg / bmp / webp")
    p_capture.add_argument("--no-screenshot", action="store_true")
    p_capture.add_argument("--no-waveform", action="store_true")
    p_capture.add_argument(
        "--analyses",
        help="comma-separated host analyses (stats,fft,pulse,...); note: "
        "analysis re-reads the waveform, so on a running acquisition it may "
        "cover a different acquisition than the saved waveform",
    )

    p_setup = sub.add_parser(
        "setup",
        help="apply channel/timebase/trigger/acquisition settings in one run "
        "(state before/after and a restore point are included)",
    )
    p_setup.add_argument(
        "--set",
        required=True,
        help="JSON object with sections channel/timebase/trigger/acquisition, "
        "each an arguments object for the matching configure tool; "
        "'-' reads from stdin",
    )
    p_setup.add_argument(
        "--no-restore-point",
        action="store_true",
        help="do not save a setup backup (save_setup) before changing settings",
    )

    p_acquire = sub.add_parser(
        "acquire", help="run / stop / single / force_trigger in one run"
    )
    p_acquire.add_argument(
        "--action",
        required=True,
        choices=["run", "stop", "single", "force_trigger"],
    )
    p_acquire.add_argument(
        "--wait-s",
        type=float,
        help="for single / force_trigger: wait up to this many seconds "
        "for the acquisition to complete",
    )

    p_afg = sub.add_parser(
        "afg",
        help="configure the function generator, read its state and "
        "(only with --allow-dangerous) turn the output on, in one run",
    )
    p_afg.add_argument("--channel", type=int, default=1)
    p_afg.add_argument(
        "--waveform",
        help="waveform name (profile-dependent: sine / square / ramp / "
        "noise / dc / arb / exp_rise / exp_fall / ecg / gaussian / "
        "lorentz / haversine / sinc)",
    )
    p_afg.add_argument("--frequency-hz", type=float)
    p_afg.add_argument("--amplitude-vpp", type=float)
    p_afg.add_argument("--offset-v", type=float)
    p_afg.add_argument("--phase-deg", type=float)
    p_afg.add_argument("--duty-percent", type=float)
    p_afg.add_argument("--symmetry-percent", type=float)
    p_afg.add_argument("--impedance", help="output impedance (e.g. highz / 50)")
    p_afg.add_argument(
        "--arb-file",
        help="built-in ARB file to select for the arb waveform "
        "(device storage path, e.g. D:/test.csv)",
    )
    p_afg.add_argument(
        "--modulation",
        dest="modulation_json",
        help="modulation settings as a JSON object (keys: enabled, "
        "type (am/fm/pm), am_depth_percent, fm_deviation_hz, "
        "pm_deviation_deg, frequency_hz, waveform), or '-' to read "
        "from stdin",
    )
    p_afg.add_argument(
        "--output",
        choices=["on", "off"],
        help="on = enable_afg (DANGEROUS: needs --allow-dangerous); "
        "off = disable_afg (safe direction, no approval needed)",
    )

    p_restore = sub.add_parser(
        "restore-point",
        help="save the current setup to a file (restore later with "
        "restore_setup)",
    )
    p_restore.add_argument("--path", help="directory or file path")

    return parser


def main(argv: list[str] | None = None) -> int:
    code, result = execute(sys.argv[1:] if argv is None else argv)
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
