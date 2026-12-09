"""Muse 用 CLI 入口(`rigol-muse`)。

MCP サーバー(server.py)がプロセス内に接続状態と confirm トークンを保持する
のに対し、本 CLI は **1実行 = 1セッション** とし、起動 → 接続 → 操作 →
切断 → 結果 JSON を stdout に1つだけ出して終了する。プロセスを跨いだ状態を
必要としないホスト(Muse)から、MCP と同じ service 層を使って機器を操作する
ための入口である。設計の経緯は docs/muse-integration.md を参照。

終了コード:
- 0: 正常
- 1: 機器・パラメータ等のエラー(結果 JSON に機械可読エラーを含む)
- 2: 承認不足(後続 PR で導入する RESTRICTED / DANGEROUS 用。本 PR では未使用)
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import signal
import sys
from collections.abc import Callable, Mapping
from typing import Any

from .cli_dispatch import CliSession, call_tool
from .config import Config, load_config
from .errors import ErrorCode, ScopeError
from .safety import AuditLogger
from .service import ConnectionManager

# 実機なしで試すためのフラグ(server.py の FAKE_ENV_VAR と同じ環境変数)
FAKE_ENV_VAR = "RIGOL_MCP_FAKE"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

DEFAULT_TIMEOUT_S = 120.0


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


def _build_manager(config: Config) -> ConnectionManager:
    audit = AuditLogger(config.audit_log)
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


def _cmd_call(session: CliSession, args: argparse.Namespace) -> dict:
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


_COMMANDS: dict[str, Callable[[CliSession, argparse.Namespace], dict]] = {
    "call": _cmd_call,
    "inspect": _cmd_inspect,
    "measure": _cmd_measure,
    "capture": _cmd_capture,
}


# --------------------------------------------------------------------------
# 実行の枠組み
# --------------------------------------------------------------------------


def execute(
    argv: list[str],
    *,
    config: Config | None = None,
    manager: ConnectionManager | None = None,
) -> tuple[int, dict]:
    """CLI を1回実行し、(終了コード, 結果 dict) を返す。stdout には触らない。

    テストからは config / manager を注入できる(FakeScope の差し替え)。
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
        if resolved_manager is None:
            resolved_manager = _build_manager(resolved_config)
        session = CliSession(resolved_config, resolved_manager)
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
    return parser


def main(argv: list[str] | None = None) -> int:
    code, result = execute(sys.argv[1:] if argv is None else argv)
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
