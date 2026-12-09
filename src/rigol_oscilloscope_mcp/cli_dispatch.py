"""Muse CLI 用の Tool ディスパッチ(全操作クラス)。

MCP サーバー(server.py)の Tool 本体は service / driver 層への薄い委譲なので、
本モジュールは同じ委譲を CLI から呼べる形に写した対応表を持つ。MCP SDK には
依存しない(server.py の関数を import しない。設計: docs/muse-integration.md)。

対応範囲:
- READ_ONLY / SAFE_WRITE Tool はそのまま dispatch する。書き込みは MCP と
  同じ ControlService を通すため、範囲検証・requested/applied の read-back・
  監査は共通層の実装がそのまま効く
- RESTRICTED_WRITE / DANGEROUS_WRITE Tool は承認フラグ(`Approval`)が
  ある場合にのみ dispatch する。フラグが無ければ、SCPI を1バイトも
  送る前に `APPROVAL_REQUIRED` で拒否する(終了コード 2 は muse_cli 側が
  付ける)。引数依存の昇格(例: `configure_channel` の impedance="50" は
  RESTRICTED_WRITE へ昇格)も同じ承認判定を通す
- 承認を経た実行は、共通層の confirm トークン発行→消費を同一プロセス内で
  完結させる(トークンはプロセス外へ出ない)。監査には `via: muse-cli` と
  承認フラグ使用の事実を付与する
- `raw_scpi` は CLI では恒久的に無効で、承認フラグでも開かない
  (dispatch 表に載せない)
  対応漏れの検出は tests/test_cli_parity.py が担う
"""

from __future__ import annotations

import inspect
import math
import types
import typing
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from . import service
from .config import Config
from .driver.parsers import parse_nr3
from .driver.scope import (
    COUPLINGS,
    IMPEDANCES,
    SETUP_MAX_BYTES,
    ScopeDriver,
    _ACQUIRE_BITS_MODE,
    _ACQUIRE_PREFIX,
    _TRIGGER_COMMON_ITEMS,
    _TRIGGER_SUBTREES,
    _video_lines,
)
from .errors import ErrorCode, ScopeError
from .safety import AuditLogger, ConfirmTokenStore, OperationClass, classify
from .safety.audit import _utc_now_iso
from .service import ConnectionManager, ConnectionStatus, ControlService
from .service.control import _is_restricted_impedance, _specified


def profile_dict(name: str | None, confidence: str | None) -> dict | None:
    return None if name is None else {"name": name, "confidence": confidence}


def status_dict(status: ConnectionStatus) -> dict:
    """ConnectionStatus を返却用の JSON dict へ(server.py の _status_dict と同形)。"""
    from .service.connection import DISCONNECTED_MESSAGE

    data: dict[str, Any] = {
        "connected": status.connected,
        "address": status.address,
        "transport": status.transport,
        "port": status.port,
        "idn": asdict(status.idn) if status.idn is not None else None,
        "profile": profile_dict(status.profile_name, status.profile_confidence),
        "unsupported_vendor": status.unsupported_vendor,
    }
    if not status.connected:
        data["message"] = DISCONNECTED_MESSAGE
    return data


#: 承認不足を表すエラーコード(muse_cli が終了コード 2 に対応させる)
APPROVAL_REQUIRED = "APPROVAL_REQUIRED"

#: 操作クラス → 対応する承認フラグ(CLI 引数名)
APPROVAL_FLAGS: dict[OperationClass, str] = {
    OperationClass.RESTRICTED_WRITE: "--allow-restricted",
    OperationClass.DANGEROUS_WRITE: "--allow-dangerous",
}


@dataclass(frozen=True)
class Approval:
    """CLI 実行に与えられた承認フラグ(会話での明示承認の置き換え)。

    フラグは1実行にだけ効く。RESTRICTED_WRITE には allow_restricted、
    DANGEROUS_WRITE には allow_dangerous が要る(互いに代用しない。
    安全側への操作(disable_afg 等)は SAFE_WRITE なので常に対象外)。
    """

    allow_restricted: bool = False
    allow_dangerous: bool = False

    def allows(self, operation_class: OperationClass) -> bool:
        if operation_class is OperationClass.RESTRICTED_WRITE:
            return self.allow_restricted
        if operation_class is OperationClass.DANGEROUS_WRITE:
            return self.allow_dangerous
        return True

    def audit_detail(self) -> dict:
        """監査に残す「承認フラグ使用の事実」。使ったフラグだけを残す。"""
        detail: dict[str, Any] = {}
        if self.allow_restricted:
            detail["allow_restricted"] = True
        if self.allow_dangerous:
            detail["allow_dangerous"] = True
        return detail


def approval_error(
    tool: str, operation_class: OperationClass, *, escalated: bool = False
) -> ScopeError:
    """承認不足の拒否(SCPI はまだ1バイトも送っていない段階で投げる)。"""
    flag = APPROVAL_FLAGS[operation_class]
    detail: dict[str, Any] = {
        "tool": tool,
        "operation_class": operation_class.value,
        "required_flag": flag,
        "scpi_sent": False,
    }
    if escalated:
        detail["escalated_to"] = operation_class.value
    return ScopeError(
        APPROVAL_REQUIRED,
        f"tool {tool!r} is {operation_class.value} and needs explicit "
        f"approval: rerun with {flag} (no SCPI was sent)",
        detail,
    )


def check_approval(
    tool: str, operation_class: OperationClass, approval: Approval
) -> None:
    """操作クラスが承認フラグで許可されていなければ APPROVAL_REQUIRED。"""
    if operation_class in APPROVAL_FLAGS and not approval.allows(operation_class):
        raise approval_error(tool, operation_class)


def effective_class(tool: str, args: dict) -> OperationClass:
    """引数依存の昇格まで含めた実効の操作クラス。

    昇格する呼び方は現行では `configure_channel` の impedance="50" のみ
    (判定は ControlService と同じ `_is_restricted_impedance` を使う)。
    文字列でない impedance は昇格と数えない(型エラーとして別途弾く)。
    """
    base = classify(tool)
    if tool == "configure_channel":
        impedance = args.get("impedance")
        if isinstance(impedance, str) and _is_restricted_impedance(impedance):
            return OperationClass.RESTRICTED_WRITE
    return base


def check_escalation(
    tool: str, args: dict, approval: Approval | None = None
) -> None:
    """引数依存の操作クラス昇格を検査する(SCPI は送らない)。

    昇格する呼び方(現行では `configure_channel` の impedance="50" のみ)は
    RESTRICTED_WRITE として承認判定に通す: `--allow-restricted` が無ければ
    APPROVAL_REQUIRED で拒否し、あれば通す。判定は ControlService と同じ
    `_is_restricted_impedance` を使う(判定を二重に持ってずらさない)。

    文字列でない impedance は型として弾く。`_is_restricted_impedance` は
    文字列以外に false を返す一方、ControlService の setter は `str(v)`
    変換してから driver へ渡すため、JSON 数値の `50` を素通しすると
    承認なしで 50Ω 設定が SCPI 送信されてしまう(昇格判定の迂回になる)。
    """
    if tool != "configure_channel":
        return
    impedance = args.get("impedance")
    if impedance is None:
        return
    if not isinstance(impedance, str):
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            "configure_channel impedance must be a string "
            f"('1M' or '50'): {impedance!r}",
            {"tool": tool, "impedance": repr(impedance)},
        )
    if _is_restricted_impedance(impedance):
        if approval is None or not approval.allows(
            OperationClass.RESTRICTED_WRITE
        ):
            raise approval_error(
                tool, OperationClass.RESTRICTED_WRITE, escalated=True
            )


def _value_matches_type(value: Any, hint: Any) -> bool:
    """JSON 値が型注釈に合うか(単純型のみ。判定できない注釈は素通し)。

    CLI は任意の JSON を受けるため、メソッドの型注釈はそのままでは効かない。
    MCP 経路ではスキーマが保証する型を、CLI でも dispatch 前に検査する。
    特に文字列注釈の引数へ数値を渡すと、共通層の setter が `str(v)` 変換で
    解釈を変えてしまう(例: impedance の数値 50)ため、ここで型として弾く。
    float 注釈へ int を渡すのは JSON の数値として自然なので許す。
    """
    origin = typing.get_origin(hint)
    if origin in (types.UnionType, typing.Union):
        return any(
            _value_matches_type(value, option) for option in typing.get_args(hint)
        )
    if hint is type(None):
        return value is None
    if hint is str:
        return isinstance(value, str)
    if hint is bool:
        return isinstance(value, bool)
    if hint is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if hint is float:
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        )
    if hint is dict or origin is dict:
        return isinstance(value, dict)
    if hint is list or origin is list:
        if not isinstance(value, list):
            return False
        element_hints = typing.get_args(hint)
        if element_hints:
            return all(
                _value_matches_type(item, element_hints[0]) for item in value
            )
        return True
    return True


#: setup のセクションになる configure Tool は「変更項目ゼロ」を共通層
#: (ControlService)が INVALID_PARAMETER にする。同じ規則を静的検証でも
#: 先に適用し、setup が適用開始前に全体を弾けるようにする
_EMPTY_REQUEST_TOOLS = frozenset(
    {
        "configure_channel",
        "configure_timebase",
        "configure_trigger",
        "configure_acquisition",
    }
)


#: ControlService の各 configure が `_specified` に渡す actions 引数の
#: 対応。actions のキー(settings 等の「一発動作」)は、False や空の
#: dict/list には意味が無いため、共通層は「指定した」と数えない。
#: 静的検証も `_specified` 自体で数えて意味論を揃える(空の
#: trigger.settings だけの setup が検証を通過し、退避まで作った後に
#: configure_trigger で失敗する、という不整合を防ぐ)
_EMPTY_REQUEST_ACTIONS: dict[str, tuple[str, ...]] = {
    "configure_trigger": ("settings",),
}


def _check_not_empty_request(tool: str, args: dict) -> None:
    if tool not in _EMPTY_REQUEST_TOOLS:
        return
    # configure_channel の channel は対象指定であって変更項目ではない
    values = {
        key: value
        for key, value in args.items()
        if not (tool == "configure_channel" and key == "channel")
    }
    if not _specified(values, actions=_EMPTY_REQUEST_ACTIONS.get(tool, ())):
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"No item to change was specified for tool {tool!r}",
            {"tool": tool},
        )


def validate_tool_args(
    session: CliSession | None,
    tool: str,
    args: dict,
    approval: Approval | None = None,
) -> None:
    """dispatch 前の引数検査(SCPI は送らない)。

    承認判定(実効クラス)は引数検証より先に行う: RESTRICTED /
    DANGEROUS な呼び方と昇格する呼び方(impedance="50")は、フラグが
    無ければ引数の正しさ以前に APPROVAL_REQUIRED で弾く。そのうえで、
    引数名がメソッドのシグネチャに無いもの・必須引数の欠落・型注釈に
    合わない値を INVALID_PARAMETER で弾く。接続前に呼べる静的検証であり、
    複合コマンド(setup)が「全項目を検証してから変更を始める」ためにも
    使う。値そのものの範囲・enum 検証は共通層(ControlService / driver)が
    実行時に担う(setup では `validate_setup_values` が同じ検証を適用前に
    先行させる)。

    `session` は互換のために受けるが、検査は CliSession のメソッド
    シグネチャだけを見る(機器には触れない)。`approval` を省略した場合は
    session の承認を使う(どちらも無ければ承認なしとして扱う)。
    """
    method_name = DISPATCH.get(tool)
    if method_name is None:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"Tool not available via CLI: {tool!r} "
            "(unknown name, or not implemented in the CLI yet)",
            {"tool": tool},
        )
    if approval is None:
        approval = session.approval if session is not None else Approval()
    # 承認判定(実効クラス・引数依存の昇格込み)は引数検証より先に行う。
    # この関数を直接通る経路(setup のセクション検証など)でも、未承認の
    # 呼び出しが引数エラーの詳細ではなく APPROVAL_REQUIRED で弾かれる
    # 不変条件を、呼び出し側の前段チェックに頼らず関数自体で満たす
    check_effective_approval(tool, args, approval)
    method = getattr(CliSession, method_name)
    params = {
        name: param
        for name, param in inspect.signature(method).parameters.items()
        if name != "self"
    }
    unknown = sorted(set(args) - set(params))
    if unknown:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"Invalid arguments for tool {tool!r}: unknown {unknown}",
            {"tool": tool, "unknown": unknown},
        )
    missing = sorted(
        name
        for name, param in params.items()
        if param.default is inspect.Parameter.empty
        and param.kind
        not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        and name not in args
    )
    if missing:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"Invalid arguments for tool {tool!r}: missing required {missing}",
            {"tool": tool, "missing": missing},
        )
    try:
        hints = typing.get_type_hints(method)
    except Exception:  # noqa: BLE001 - 注釈を解決できなければ型検査は共通層に委ねる
        hints = {}
    for name, value in args.items():
        hint = hints.get(name)
        if hint is not None and not _value_matches_type(value, hint):
            raise ScopeError(
                ErrorCode.INVALID_PARAMETER,
                f"Argument {name!r} for tool {tool!r} has the wrong type: "
                f"{value!r}",
                {"tool": tool, "argument": name, "value": repr(value)},
            )
    _check_not_empty_request(tool, args)
    # 昇格の承認判定は冒頭の check_effective_approval で済んでいる。
    # ここでは文字列でない impedance の型拒否(昇格とは数えず、型エラー
    # として弾く分)を担う
    check_escalation(tool, args, approval)


def check_effective_approval(
    tool: str, args: dict, approval: Approval | None = None
) -> None:
    """実効クラス(引数依存の昇格込み)での承認判定(SCPI は送らない)。

    承認判定は引数検証より先に行うための部品: RESTRICTED / DANGEROUS な
    呼び方は、フラグが無ければ引数の正しさ以前に APPROVAL_REQUIRED で
    拒否する(未承認の呼び出しに検証の詳細を返さない)。`call` の
    validate_static_call と、複合コマンド setup のセクション検証が使う。

    dispatch 表に誤って承認必須クラスが混ざっても、フラグなしでは
    実行しない。昇格による拒否は detail.escalated_to で素のクラスとの
    違いを示す。
    """
    if approval is None:
        approval = Approval()
    base_class = classify(tool)
    eff_class = effective_class(tool, args)
    if eff_class in APPROVAL_FLAGS and not approval.allows(eff_class):
        raise approval_error(tool, eff_class, escalated=eff_class is not base_class)


#: 引数依存で実効クラスが変わり得る Tool(現行では configure_channel の
#: impedance 昇格のみ)。これらだけは実効クラスの判定に引数が要るため、
#: 承認判定は引数読みの後になることが避けられない。それ以外の Tool は
#: 名前だけでクラスが確定する(固定クラス)。
ESCALATING_TOOLS: frozenset[str] = frozenset({"configure_channel"})


def check_fixed_class_approval(tool: str, approval: Approval) -> None:
    """固定クラス Tool の承認判定を、引数読みより前に行う部品。

    RESTRICTED / DANGEROUS 固定の Tool は、クラスが Tool 名だけで
    確定する。`call` の事前検証が --args の読み取り・JSON パースより
    先にこれを呼ぶことで、JSON が壊れていてもフラグが無ければ
    APPROVAL_REQUIRED を先に返せる(未承認の呼び出しに引数エラーの
    詳細を返さない、「承認判定は引数処理より先」の原則)。

    対象外:
    - 格上げ規則を持つ Tool(ESCALATING_TOOLS): 実効クラスが引数依存
      のため、引数読み後の check_effective_approval に委ねる
    - raw_scpi: 承認フラグでも開かない恒久無効であり、
      validate_static_call が恒久無効として弾く
    - dispatch 表に無い Tool(未知の名前を含む): 従来どおり
      validate_static_call が「CLI で使えない」として弾く
    """
    if tool in ESCALATING_TOOLS or tool == "raw_scpi":
        return
    if DISPATCH.get(tool) is None:
        return
    check_approval(tool, classify(tool), approval)


def validate_static_call(
    tool: str, args: dict, approval: Approval | None = None
) -> None:
    """`call` の静的検証一式(Tool の有無・承認クラス・引数。SCPI は送らない)。

    接続もロック取得もしていない段階で呼べるため、muse_cli が不正な
    呼び出しを機器占有前に弾くために使う。`call_tool` 自身も dispatch
    直前に同じ検証を通す(直接呼ばれた場合の fail-closed)。

    承認判定は引数検証より先に行う: RESTRICTED / DANGEROUS な操作は、
    フラグが無ければ引数の正しさ以前に APPROVAL_REQUIRED で拒否する
    (承認されていない呼び出しに、機器はもちろん検証のための情報も
    渡さない)。`raw_scpi` は承認フラグでも開かない(恒久的に無効)。
    """
    if approval is None:
        approval = Approval()
    if not isinstance(args, dict):
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            "Tool arguments must be a JSON object",
            {"tool": tool},
        )
    if tool == "raw_scpi":
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            "raw_scpi is permanently disabled in the CLI "
            "(approval flags do not enable it)",
            {"tool": tool, "permanently_disabled": True},
        )
    if DISPATCH.get(tool) is None:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"Tool not available via CLI: {tool!r} "
            "(unknown name, or not implemented in the CLI yet)",
            {"tool": tool},
        )
    # 引数依存の昇格まで含めた実効クラスで承認判定する
    check_effective_approval(tool, args, approval)
    # 引数名・必須・型・昇格を、SCPI を送る前に検証する(シグネチャ
    # 参照だけなので、接続もセッションも要らない)
    validate_tool_args(None, tool, args, approval)


# ---------------------------------------------------------------------------
# setup 用の値検証(適用前に全セクション分を先行させる)
#
# ControlService の configure_* は項目ごとに「検証 → 送信」を行うため、
# 複数セクションを続けて適用すると、後段セクションの不正で先行セクション
# だけ変更された状態が残り得る。setup はそれを防ぐため、接続後に・変更を
# 始める前に、全セクションの値検証をここで先行させる。検証規則は二重に
# 持たず、driver 自身の検証部品(送信しない plan / check 系)をそのまま使う。
# 読み取りクエリ(現在のトリガ種別・取得モードの確認)だけは起こり得るが、
# 変更系コマンドは1つも送らない。
# ---------------------------------------------------------------------------

_CHANNEL_BASIC_KEYS = frozenset(
    {
        "enabled",
        "scale_v_per_div",
        "offset_v",
        "coupling",
        "probe_ratio",
        "bandwidth_limit",
        "impedance",
    }
)

_TIMEBASE_BASIC_KEYS = frozenset({"scale_s_per_div", "position_s", "mode"})


def _validate_channel_values(driver: ScopeDriver, args: dict) -> None:
    channel = args["channel"]
    driver._channel_number(channel)
    if args.get("coupling") is not None:
        ScopeDriver._validate_choice(args["coupling"], COUPLINGS, "coupling")
    if args.get("impedance") is not None:
        # "50" は静的検証で昇格として拒否済み。ここでは driver と同じ
        # 選択肢検証と capability ゲートを先行させる
        ScopeDriver._validate_choice(
            args["impedance"], IMPEDANCES, "input impedance"
        )
        driver._require("impedance_control", "setting the input impedance")
    if args.get("probe_ratio") is not None:
        driver._validate_probe_ratio(float(args["probe_ratio"]))
    if args.get("bandwidth_limit"):
        driver._required_dialect("bwlimit_on", "enabling the bandwidth limit")
    extras = {
        key: value
        for key, value in args.items()
        if key not in _CHANNEL_BASIC_KEYS and key != "channel" and value is not None
    }
    if extras:
        driver.plan_channel_extras(channel, **extras)


def _validate_timebase_values(driver: ScopeDriver, args: dict) -> None:
    if args.get("mode") is not None:
        driver.check_timebase_mode(args["mode"])
    extras = {
        key: value
        for key, value in args.items()
        if key not in _TIMEBASE_BASIC_KEYS and value is not None
    }
    if extras:
        driver.plan_timebase_extras(**extras)


def _validate_trigger_values(driver: ScopeDriver, args: dict) -> None:
    """driver.configure_trigger の「送信前の検証」だけを同じ部品で先行させる。"""
    trigger_type = args.get("type")
    merged: dict = dict(args.get("settings") or {})
    for key in ("source", "level_v", "slope"):
        if args.get(key) is not None:
            merged[key] = args[key]
    driver._writable_trigger_types()
    if trigger_type is not None:
        types = driver._trigger_types_with(name=trigger_type)
        subtree_name = trigger_type
    else:
        subtree_name = driver._trigger_type()
        types = driver._trigger_types_with(name=subtree_name)
    subtree = _TRIGGER_SUBTREES.get(subtree_name) if subtree_name in types else None
    if subtree is None:
        raise ScopeError(
            ErrorCode.UNSUPPORTED_FEATURE,
            f"trigger type '{subtree_name}' is unverified in this model's profile",
            {
                "trigger_type": subtree_name,
                "profile": driver.profile.name,
                "supported": sorted(types),
            },
        )
    prefix, items = subtree
    allowed = [key for key, _, _ in items]
    unknown = sorted(key for key in merged if key not in allowed)
    if unknown:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"the {subtree_name} trigger does not have these settings: {unknown}",
            {"type": subtree_name, "unknown": unknown, "allowed": allowed},
        )
    if args.get("noise_reject") is not None:
        driver._require("trigger_noise_reject", "trigger noise rejection")
    # 値の変換・範囲検証は driver の送信計画そのものに委ねる(送らない)
    driver._command_plan(prefix, 0, items, merged)
    driver._command_plan(
        ":TRIGger",
        0,
        _TRIGGER_COMMON_ITEMS,
        {
            "sweep_mode": args.get("sweep_mode"),
            "holdoff_s": args.get("holdoff_s"),
            "coupling": args.get("coupling"),
            "noise_reject": args.get("noise_reject"),
        },
    )
    if subtree_name == "i2s" and (
        merged.get("user_bits") is not None or merged.get("data_bits") is not None
    ):
        # driver.configure_trigger と同じ突き合わせ(片方だけなら現在値を読む)
        width = merged.get("data_bits")
        if width is None:
            width = parse_nr3(driver.session.query(f"{prefix}:WIDTh?"))
        user = merged.get("user_bits")
        if user is None:
            user = parse_nr3(driver.session.query(f"{prefix}:UWIDth?"))
        if int(user) > int(width):
            raise ScopeError(
                ErrorCode.INVALID_PARAMETER,
                f"user_bits ({int(user)}) must not exceed data_bits "
                f"({int(width)}); pass both to change them together",
                {"user_bits": int(user), "data_bits": int(width)},
            )
    if subtree_name == "video" and merged.get("line") is not None:
        # 規格外の行番号は機器が黙って丸めるため、driver と同じく先に拒否する
        standard = merged.get("standard")
        if standard is None:
            _, from_standard = driver._afg_enum(
                "trigger_video_standards", "the video standard"
            )
            standard = from_standard(driver.session.query(f"{prefix}:STANdard?"))
        standard = str(standard).strip().lower()
        limit = _video_lines(standard)
        if not 1 <= int(merged["line"]) <= limit:
            raise ScopeError(
                ErrorCode.INVALID_PARAMETER,
                f"line must be 1-{limit} for the {standard} standard: "
                f"{merged['line']!r}",
                {"line": merged["line"], "standard": standard, "max": limit},
            )


def _validate_acquisition_values(driver: ScopeDriver, args: dict) -> None:
    values = {
        key: args.get(key)
        for key in ("mode", "averages", "adc_bits", "memory_depth")
    }
    items = driver._acquire_items()
    if values["adc_bits"] is not None and all(
        key != "adc_bits" for key, _, _ in items
    ):
        raise ScopeError(
            ErrorCode.UNSUPPORTED_FEATURE,
            "this model's profile does not declare the ADC resolution setting",
            {"dialect": "acquire_bits", "profile": driver.profile.name},
        )
    if values["memory_depth"] is not None and all(
        key != "memory_depth" for key, _, _ in items
    ):
        raise ScopeError(
            ErrorCode.UNSUPPORTED_FEATURE,
            "this model's profile does not declare the memory depth setting",
            {"dialect": "acquire_memory_depths", "profile": driver.profile.name},
        )
    driver._command_plan(_ACQUIRE_PREFIX, 0, items, values)
    if values["adc_bits"] is not None:
        effective = (
            values["mode"] if values["mode"] is not None else driver._acquire_mode()
        )
        if effective != _ACQUIRE_BITS_MODE:
            raise ScopeError(
                ErrorCode.INVALID_PARAMETER,
                f"adc_bits can only be set in {_ACQUIRE_BITS_MODE} mode "
                f"(the device rejects it in {effective!r} mode); "
                f'pass mode="{_ACQUIRE_BITS_MODE}" in the same call',
                {"adc_bits": values["adc_bits"], "mode": effective},
            )


_SETUP_VALUE_VALIDATORS = {
    "configure_channel": _validate_channel_values,
    "configure_timebase": _validate_timebase_values,
    "configure_trigger": _validate_trigger_values,
    "configure_acquisition": _validate_acquisition_values,
}


def validate_setup_values(
    session: CliSession, plan: list[tuple[str, dict]]
) -> None:
    """setup の全セクションの値検証を変更開始前に済ませる。

    静的検証(validate_tool_args)では見ない範囲・enum・プロファイル依存の
    検証を、driver 自身の検証部品で先行させる。1つでも不正なら例外になり、
    呼び出し側(setup)は変更も退避も始めない。
    """
    driver = session.manager.require_scope()
    for tool, tool_args in plan:
        validator = _SETUP_VALUE_VALIDATORS.get(tool)
        if validator is not None:
            validator(driver, tool_args)


class _CliAuditLogger(AuditLogger):
    """CLI 経由の監査に `via: muse-cli` と承認フラグ使用の事実を付与する。

    共通層(ControlService / ConnectionManager)は監査の detail を操作
    ごとに決めるため、入口の付帯情報は AuditLogger 側で合成する
    (共通層には Muse 専用分岐を持ち込まない)。confirm トークンの
    発行・消費イベントにも同じ付帯情報を添える。
    """

    def __init__(self, path: Any, approval: Approval) -> None:
        super().__init__(path)
        self._approval = approval

    def _extra_detail(self) -> dict:
        return {"via": "muse-cli", **self._approval.audit_detail()}

    def record(
        self,
        tool: str,
        requested: dict,
        before: dict | None,
        after: dict | None,
        result: str,
        detail: dict | None = None,
    ) -> None:
        super().record(
            tool,
            requested,
            before,
            after,
            result,
            {**self._extra_detail(), **(detail or {})},
        )

    def record_confirm(self, event: str, tool: str, token_digest: str) -> None:
        self._write(
            {
                "timestamp": _utc_now_iso(),
                "event": event,
                "tool": tool,
                "token_digest": token_digest,
                "detail": self._extra_detail(),
            }
        )


class CliSession:
    """1回の CLI 実行が保持する接続セッション。

    `manager` は接続の生存管理、`config` は保存先などの解決に使う。
    Tool 本体は `require_scope()` でドライバを得る(server.py と同じ規約)。
    `approval` はこの実行に与えられた承認フラグで、RESTRICTED /
    DANGEROUS な dispatch の可否と監査の付帯情報を決める。
    """

    def __init__(
        self,
        config: Config,
        manager: ConnectionManager,
        approval: Approval | None = None,
    ) -> None:
        self.config = config
        self.manager = manager
        self.approval = approval if approval is not None else Approval()
        self._control: ControlService | None = None

    @property
    def control(self) -> ControlService:
        """書き込み系 Tool の実行層(MCP の server.py と同じ ControlService)。

        confirm トークンの store は CLI プロセス寿命で使い捨てる。承認
        フラグがある操作では、トークンの発行→消費を同一プロセス内で
        完結させるために使う(トークンはプロセス外へ出ない)。監査は
        config の向き先へ MCP と同じ JSONL に書き、`via: muse-cli` と
        承認フラグ使用の事実を付与する。
        """
        if self._control is None:
            self._control = ControlService(
                ConfirmTokenStore(),
                _CliAuditLogger(self.config.audit_log, self.approval),
            )
        return self._control

    def _run_confirmed(self, invoke: Callable[[str | None], dict]) -> dict:
        """confirm トークンの発行→消費を同一プロセス内で完結させる。

        承認フラグが会話での明示承認の置き換えであり、トークンはその
        内側の安全装置(引数スナップショットへの束縛)として残す。
        1回目の呼び出しは共通層が USER_CONFIRMATION_REQUIRED を返して
        中断する(その時点で書き込みは送られていない)。発行された
        トークンで同じ引数のまま再呼び出しすると消費されて実行される。
        """
        try:
            return invoke(None)
        except ScopeError as exc:
            if exc.code != ErrorCode.USER_CONFIRMATION_REQUIRED:
                raise
            token = exc.detail.get("confirm_token")
            if not token:
                raise
            return invoke(token)

    # -- 接続管理(server.py の scope_identify / get_capabilities と同等) ----

    def scope_identify(self) -> dict:
        return status_dict(self.manager.status())

    def get_capabilities(self) -> dict:
        driver = self.manager.require_scope()
        status = self.manager.status()
        try:
            options = driver.installed_options()
        except ScopeError as exc:
            if exc.code != ErrorCode.UNSUPPORTED_FEATURE:
                raise
            options = None
        return {
            "profile": profile_dict(driver.profile.name, driver.profile.confidence),
            "capabilities": dict(driver.profile.capabilities),
            "options": options,
            "clock": service.clock_check(driver),
            "hardware": driver.get_hardware_info(),
            "unsupported_vendor": status.unsupported_vendor,
        }

    # -- 状態取得 --------------------------------------------------------

    def get_state(self, sections: list[str] | None = None) -> dict:
        return service.get_state(self.manager.require_scope(), sections)

    def get_channel(self, channel: str) -> dict:
        driver = self.manager.require_scope()
        return {
            **service.get_channel_dict(driver, channel),
            **driver.get_channel_extras(channel),
        }

    def get_timebase(self) -> dict:
        driver = self.manager.require_scope()
        return {**service.get_timebase_dict(driver), **driver.get_timebase_extras()}

    def get_trigger(self) -> dict:
        return service.get_trigger_dict(self.manager.require_scope())

    def get_acquisition_state(self) -> dict:
        return service.get_acquisition_dict(self.manager.require_scope())

    # -- 測定・データ取得 ---------------------------------------------------

    def measure(
        self,
        channel: str,
        measurements: list[str],
        channel_b: str | None = None,
    ) -> dict:
        return service.measure(
            self.manager.require_scope(), channel, measurements, channel_b
        )

    def get_measurement_statistics(
        self,
        channel: str,
        measurements: list[str],
        types: list[str] | None = None,
        channel_b: str | None = None,
    ) -> dict:
        return service.get_measurement_statistics(
            self.manager.require_scope(), channel, measurements, types, channel_b
        )

    def get_measurement_histogram(self) -> dict:
        return self.manager.require_scope().get_measurement_histogram()

    def capture_waveform(
        self, channel: str, max_points: int | None = None
    ) -> dict:
        return service.capture_waveform(
            self.manager.require_scope(), self.config, channel, max_points
        )

    def analyze_waveform(
        self,
        channel: str = "CH1",
        analyses: list[str] | None = None,
        max_points: int | None = None,
    ) -> dict:
        return service.analyze_waveform(
            self.manager.require_scope(), self.config, channel, analyses, max_points
        )

    def capture_screenshot(
        self,
        path: str | None = None,
        format: str | None = None,
        return_image: bool = True,
    ) -> dict:
        """スクリーンショットを保存し、メタデータだけを返す。

        CLI は画像バイトを stdout の JSON に載せない(return_image は MCP との
        引数互換のために受けるが、返却は常にメタデータのみ)。
        """
        shot = service.capture_screenshot(
            self.manager.require_scope(), self.config, path=path, format=format
        )
        return {
            "saved_path": shot.saved_path,
            "format": shot.format,
            "size_bytes": shot.size_bytes,
            "mime": shot.mime,
            "clock": shot.clock,
        }

    # -- 検索・マスク・表示・Bode・録画・ロジアナ -----------------------------

    def get_search_results(self, max_events: int = 100) -> dict:
        driver = self.manager.require_scope()
        search = driver.get_search_config()
        return {**driver.get_search_results(max_events), "search": search}

    def get_mask_result(self) -> dict:
        driver = self.manager.require_scope()
        result = driver.get_mask_result()
        result["acquisition_running"] = service.get_acquisition_dict(driver)["running"]
        return result

    def get_display(self) -> dict:
        return self.manager.require_scope().get_display()

    def get_bode_plot(self) -> dict:
        return self.manager.require_scope().get_bode_plot()

    def get_recording(self) -> dict:
        return self.manager.require_scope().get_recording()

    def get_logic_analyzer(self) -> dict:
        return self.manager.require_scope().get_logic_analyzer()

    # -- デコード・AFG・MATH・カーソル・計測器・ヒストグラム・リファレンス ----

    def get_decode_result(
        self, bus: int = 1, max_events: int | None = None
    ) -> dict:
        return service.get_decode_result(self.manager.require_scope(), bus, max_events)

    def get_afg_state(self, channel: int | None = None) -> dict:
        driver = self.manager.require_scope()
        if channel is not None:
            return driver.get_afg_config(channel)
        # 非対応機では afg_channels が 0。1本だけ問い合わせて
        # UNSUPPORTED_FEATURE を返させる(空dictを「正常」に見せない)
        count = driver.afg_channels or 1
        return {
            "channels": {
                str(n): driver.get_afg_config(n) for n in range(1, count + 1)
            }
        }

    def get_math_state(self, channel: int | None = None) -> dict:
        driver = self.manager.require_scope()
        if channel is not None:
            return driver.get_math_config(channel)
        count = driver.math_channels or 1
        return {
            "channels": {
                str(n): driver.get_math_config(n) for n in range(1, count + 1)
            }
        }

    def get_cursor_measurement(self) -> dict:
        return self.manager.require_scope().get_cursor_measurement()

    def get_meter_value(self, kind: str) -> dict:
        return service.get_meter_value(self.manager.require_scope(), kind)

    def get_histogram_result(self) -> dict:
        return self.manager.require_scope().get_histogram_result()

    def get_reference_state(self, ref: int | None = None) -> dict:
        driver = self.manager.require_scope()
        if ref is not None:
            return driver.get_reference_config(ref)
        count = driver.ref_channels or 1
        return {
            "channels": {
                str(n): driver.get_reference_config(n) for n in range(1, count + 1)
            }
        }

    # -- 設定変更(SAFE_WRITE。server.py の各 Tool と同じ ControlService 委譲) --

    def configure_channel(
        self,
        channel: str,
        enabled: bool | None = None,
        scale_v_per_div: float | None = None,
        offset_v: float | None = None,
        coupling: str | None = None,
        probe_ratio: float | None = None,
        bandwidth_limit: bool | None = None,
        impedance: str | None = None,
        invert: bool | None = None,
        vernier: bool | None = None,
        units: str | None = None,
        label: str | None = None,
        label_display: bool | None = None,
        bias_v: float | None = None,
        delay_calibration_s: float | None = None,
    ) -> dict:
        # impedance="50" は RESTRICTED_WRITE へ昇格する。confirm トークンを
        # 引数として受け付けることはせず、承認は実行のフラグ
        # (--allow-restricted)で受ける。validate_tool_args と同じ検査を
        # ここでも行い、メソッドを直接呼ばれた場合も fail-closed にする
        check_escalation(
            "configure_channel", {"impedance": impedance}, self.approval
        )
        extras = {
            "invert": invert,
            "vernier": vernier,
            "units": units,
            "label": label,
            "label_display": label_display,
            "bias_v": bias_v,
            "delay_calibration_s": delay_calibration_s,
        }

        def invoke(confirm_token: str | None) -> dict:
            return self.control.configure_channel(
                self.manager.require_scope(),
                self.manager.generation,
                channel,
                enabled=enabled,
                scale_v_per_div=scale_v_per_div,
                offset_v=offset_v,
                coupling=coupling,
                probe_ratio=probe_ratio,
                bandwidth_limit=bandwidth_limit,
                impedance=impedance,
                confirm_token=confirm_token,
                **{key: value for key, value in extras.items() if value is not None},
            )

        if impedance is not None and _is_restricted_impedance(impedance):
            # 承認フラグは check_escalation で確認済み。共通層の confirm
            # フロー(引数スナップショットへの束縛)をプロセス内で完結させる
            return self._run_confirmed(invoke)
        return invoke(None)

    def configure_timebase(
        self,
        scale_s_per_div: float | None = None,
        position_s: float | None = None,
        mode: str | None = None,
        vernier: bool | None = None,
        href_mode: str | None = None,
        href_position: int | None = None,
        auto_roll: bool | None = None,
        delay_enabled: bool | None = None,
        delay_scale_s: float | None = None,
        delay_offset_s: float | None = None,
    ) -> dict:
        extras = {
            "vernier": vernier,
            "href_mode": href_mode,
            "href_position": href_position,
            "auto_roll": auto_roll,
            "delay_enabled": delay_enabled,
            "delay_scale_s": delay_scale_s,
            "delay_offset_s": delay_offset_s,
        }
        return self.control.configure_timebase(
            self.manager.require_scope(),
            scale_s_per_div=scale_s_per_div,
            position_s=position_s,
            mode=mode,
            **{key: value for key, value in extras.items() if value is not None},
        )

    def configure_trigger(
        self,
        type: str | None = None,
        source: str | None = None,
        level_v: float | None = None,
        slope: str | None = None,
        sweep_mode: str | None = None,
        holdoff_s: float | None = None,
        settings: dict | None = None,
        coupling: str | None = None,
        noise_reject: bool | None = None,
    ) -> dict:
        return self.control.configure_trigger(
            self.manager.require_scope(),
            type=type,
            source=source,
            level_v=level_v,
            slope=slope,
            sweep_mode=sweep_mode,
            holdoff_s=holdoff_s,
            settings=settings,
            coupling=coupling,
            noise_reject=noise_reject,
        )

    def configure_acquisition(
        self,
        mode: str | None = None,
        averages: int | None = None,
        adc_bits: int | None = None,
        memory_depth: int | str | None = None,
    ) -> dict:
        return self.control.configure_acquisition(
            self.manager.require_scope(),
            mode=mode,
            averages=averages,
            adc_bits=adc_bits,
            memory_depth=memory_depth,
        )

    def configure_measurement(
        self,
        source: str | None = None,
        threshold_source: str | None = None,
        threshold_type: str | None = None,
        threshold_max: float | None = None,
        threshold_mid: float | None = None,
        threshold_min: float | None = None,
        threshold_default: bool | None = None,
        area: str | None = None,
        region_ax_s: float | None = None,
        region_bx_s: float | None = None,
        region_linked: bool | None = None,
        amp_type: str | None = None,
        amp_top: str | None = None,
        amp_base: str | None = None,
        statistics_enabled: bool | None = None,
        statistics_count: int | None = None,
        statistics_reset: bool | None = None,
        statistics_items: list[str] | None = None,
        histogram_enabled: bool | None = None,
    ) -> dict:
        return self.control.configure_measurement(
            self.manager.require_scope(),
            source=source,
            threshold_source=threshold_source,
            threshold_type=threshold_type,
            threshold_max=threshold_max,
            threshold_mid=threshold_mid,
            threshold_min=threshold_min,
            threshold_default=threshold_default,
            area=area,
            region_ax_s=region_ax_s,
            region_bx_s=region_bx_s,
            region_linked=region_linked,
            amp_type=amp_type,
            amp_top=amp_top,
            amp_base=amp_base,
            statistics_enabled=statistics_enabled,
            statistics_count=statistics_count,
            statistics_reset=statistics_reset,
            statistics_items=statistics_items,
            histogram_enabled=histogram_enabled,
        )

    def clear_measurements(self) -> dict:
        return self.control.clear_measurements(self.manager.require_scope())

    # -- Acquisition ------------------------------------------------------

    def run(self) -> dict:
        return self.control.run(self.manager.require_scope())

    def stop(self) -> dict:
        return self.control.stop(self.manager.require_scope())

    def single(self, wait_s: float | None = None) -> dict:
        return self.control.single(self.manager.require_scope(), wait_s)

    def force_trigger(self, wait_s: float | None = None) -> dict:
        return self.control.force_trigger(self.manager.require_scope(), wait_s)

    # -- 検索・マスク・自動セット・表示・Bode・録画・ロジアナ・ビーパー --------

    def configure_search(
        self,
        enabled: bool | None = None,
        mode: str | None = None,
        settings: dict | None = None,
    ) -> dict:
        return self.control.configure_search(
            self.manager.require_scope(),
            enabled=enabled,
            mode=mode,
            settings=settings,
        )

    def configure_mask(
        self,
        enabled: bool | None = None,
        source: str | None = None,
        x_margin: float | None = None,
        y_margin: float | None = None,
        create: bool | None = None,
        reset: bool | None = None,
        running: bool | None = None,
    ) -> dict:
        return self.control.configure_mask(
            self.manager.require_scope(),
            enabled=enabled,
            source=source,
            x_margin=x_margin,
            y_margin=y_margin,
            create=create,
            reset=reset,
            running=running,
        )

    def configure_autoset(
        self,
        peak_priority: bool | None = None,
        enabled_channels_only: bool | None = None,
        overlay: bool | None = None,
        keep_coupling: bool | None = None,
    ) -> dict:
        return self.control.configure_autoset(
            self.manager.require_scope(),
            peak_priority=peak_priority,
            enabled_channels_only=enabled_channels_only,
            overlay=overlay,
            keep_coupling=keep_coupling,
        )

    def configure_display(
        self,
        persistence: str | float | None = None,
        wave_brightness: int | None = None,
        grid: str | None = None,
        grid_brightness: int | None = None,
        cursor_brightness: int | None = None,
        rulers: bool | None = None,
        ruler_tracking: bool | None = None,
        color_grade: bool | None = None,
        freeze: bool | None = None,
        clear: bool = False,
    ) -> dict:
        settings = {
            "persistence": persistence,
            "wave_brightness": wave_brightness,
            "grid": grid,
            "grid_brightness": grid_brightness,
            "cursor_brightness": cursor_brightness,
            "rulers": rulers,
            "ruler_tracking": ruler_tracking,
            "color_grade": color_grade,
            "freeze": freeze,
        }
        return self.control.configure_display(
            self.manager.require_scope(), clear=clear, **settings
        )

    def configure_bode_plot(
        self,
        sweep_type: str | None = None,
        input_channel: str | None = None,
        output_channel: str | None = None,
        start_hz: float | None = None,
        stop_hz: float | None = None,
        points_per_decade: int | None = None,
        amplitude_v: float | None = None,
        gain_curve: bool | None = None,
        phase_curve: bool | None = None,
    ) -> dict:
        settings = {
            "sweep_type": sweep_type,
            "input_channel": input_channel,
            "output_channel": output_channel,
            "start_hz": start_hz,
            "stop_hz": stop_hz,
            "points_per_decade": points_per_decade,
            "amplitude_v": amplitude_v,
            "gain_curve": gain_curve,
            "phase_curve": phase_curve,
        }
        return self.control.configure_bode_plot(
            self.manager.require_scope(), **settings
        )

    def stop_bode_plot(self) -> dict:
        return self.control.stop_bode_plot(self.manager.require_scope())

    def configure_recording(
        self,
        enabled: bool | None = None,
        frames: int | str | None = None,
        interval_s: float | None = None,
        completion_beep: bool | None = None,
    ) -> dict:
        return self.control.configure_recording(
            self.manager.require_scope(),
            enabled=enabled,
            frames=frames,
            interval_s=interval_s,
            completion_beep=completion_beep,
        )

    def record(self, action: str, wait_s: float | None = None) -> dict:
        return self.control.record(self.manager.require_scope(), action, wait_s)

    def select_recorded_frame(self, frame: int) -> dict:
        return self.control.select_recorded_frame(
            self.manager.require_scope(), frame
        )

    def configure_beeper(self, enabled: bool) -> dict:
        return self.control.configure_beeper(self.manager.require_scope(), enabled)

    def configure_logic_analyzer(
        self,
        enabled: bool | None = None,
        pods: dict | None = None,
        channels: dict | None = None,
        active: str | None = None,
        autosort: str | None = None,
        size: str | None = None,
    ) -> dict:
        return self.control.configure_logic_analyzer(
            self.manager.require_scope(),
            enabled=enabled,
            pods=pods,
            channels=channels,
            active=active,
            autosort=autosort,
            size=size,
        )

    # -- デコード・AFG・MATH・カーソル・計測器・ヒストグラム・リファレンス ----

    def configure_decode(
        self,
        protocol: str,
        bus: int = 1,
        enabled: bool | None = None,
        event_table: bool | None = None,
        data_format: str | None = None,
        settings: dict | None = None,
    ) -> dict:
        return self.control.configure_decode(
            self.manager.require_scope(),
            bus,
            protocol,
            enabled=enabled,
            event_table=event_table,
            data_format=data_format,
            settings=settings,
        )

    def configure_afg(
        self,
        channel: int = 1,
        waveform: str | None = None,
        frequency_hz: float | None = None,
        amplitude_vpp: float | None = None,
        offset_v: float | None = None,
        phase_deg: float | None = None,
        duty_percent: float | None = None,
        symmetry_percent: float | None = None,
        impedance: str | None = None,
        arb_file: str | None = None,
        modulation: dict | None = None,
    ) -> dict:
        return self.control.configure_afg(
            self.manager.require_scope(),
            channel,
            waveform=waveform,
            frequency_hz=frequency_hz,
            amplitude_vpp=amplitude_vpp,
            offset_v=offset_v,
            phase_deg=phase_deg,
            duty_percent=duty_percent,
            symmetry_percent=symmetry_percent,
            impedance=impedance,
            arb_file=arb_file,
            modulation=modulation,
        )

    def disable_afg(self, channel: int = 1) -> dict:
        return self.control.disable_afg(self.manager.require_scope(), channel)

    def sync_afg_phase(self, channel: int = 1) -> dict:
        return self.control.sync_afg_phase(self.manager.require_scope(), channel)

    def configure_math(
        self,
        channel: int = 1,
        display: bool | None = None,
        operator: str | None = None,
        source1: str | None = None,
        source2: str | None = None,
        lsource1: str | None = None,
        lsource2: str | None = None,
        scale: float | None = None,
        offset_v: float | None = None,
        invert: bool | None = None,
        fft: dict | None = None,
        filter: dict | None = None,
    ) -> dict:
        return self.control.configure_math(
            self.manager.require_scope(),
            channel,
            display=display,
            operator=operator,
            source1=source1,
            source2=source2,
            lsource1=lsource1,
            lsource2=lsource2,
            scale=scale,
            offset_v=offset_v,
            invert=invert,
            fft=fft,
            filter=filter,
        )

    def configure_cursor(
        self,
        mode: str | None = None,
        type: str | None = None,
        source: str | None = None,
        source1: str | None = None,
        source2: str | None = None,
        ax: float | None = None,
        ay: float | None = None,
        bx: float | None = None,
        by: float | None = None,
    ) -> dict:
        return self.control.configure_cursor(
            self.manager.require_scope(),
            mode=mode,
            type=type,
            source=source,
            source1=source1,
            source2=source2,
            ax=ax,
            ay=ay,
            bx=bx,
            by=by,
        )

    def configure_meter(
        self,
        kind: str,
        enabled: bool | None = None,
        source: str | None = None,
        mode: str | None = None,
        digits: int | None = None,
        totalize_enabled: bool | None = None,
        clear_totalize: bool | None = None,
    ) -> dict:
        return self.control.configure_meter(
            self.manager.require_scope(),
            kind,
            enabled=enabled,
            source=source,
            mode=mode,
            digits=digits,
            totalize_enabled=totalize_enabled,
            clear_totalize=clear_totalize,
        )

    def configure_histogram(
        self,
        enabled: bool | None = None,
        type: str | None = None,
        source: str | None = None,
        height: int | None = None,
        left_s: float | None = None,
        right_s: float | None = None,
        bottom_v: float | None = None,
        top_v: float | None = None,
        reset: bool | None = None,
    ) -> dict:
        return self.control.configure_histogram(
            self.manager.require_scope(),
            enabled=enabled,
            type=type,
            source=source,
            height=height,
            left_s=left_s,
            right_s=right_s,
            bottom_v=bottom_v,
            top_v=top_v,
            reset=reset,
        )

    def configure_reference(
        self,
        ref: int = 1,
        source: str | None = None,
        scale: float | None = None,
        offset_v: float | None = None,
        color: str | None = None,
        label: str | None = None,
        label_display: bool | None = None,
        save: bool | None = None,
        reset: bool | None = None,
    ) -> dict:
        return self.control.configure_reference(
            self.manager.require_scope(),
            ref,
            source=source,
            scale=scale,
            offset_v=offset_v,
            color=color,
            label=label,
            label_display=label_display,
            save=save,
            reset=reset,
        )

    # -- 設定の保存(読み取り扱い: 機器の設定は変えない) -----------------------

    def save_setup(self, path: str | None = None) -> dict:
        driver = self.manager.require_scope()
        # ミリ秒まで含める(同じ秒に続けて保存しても上書きしない。server.py と同じ)
        stem = "scope_setup_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        target = service.resolve_write_path(path, self.config, stem, "stp")
        data = driver.read_setup()
        target.write_bytes(data)
        return {"saved_path": str(target), "size_bytes": len(data)}

    # -- 承認必須の操作(RESTRICTED / DANGEROUS。承認フラグがある場合のみ) --
    #
    # いずれも dispatch 前の静的検証(validate_static_call / call_tool)が
    # 承認フラグを確認済みで、ここへはフラグがある場合しか到達しない。
    # 実行段では共通層の confirm フローをプロセス内で完結させる
    # (_run_confirmed)。メソッドを直接呼ばれた場合に備え、入口でも
    # 承認を再確認して fail-closed にする

    def autoset(self) -> dict:
        check_approval("autoset", OperationClass.RESTRICTED_WRITE, self.approval)
        return self._run_confirmed(
            lambda token: self.control.autoset(
                self.manager.require_scope(), self.manager.generation, token
            )
        )

    def restore_setup(self, path: str) -> dict:
        check_approval(
            "restore_setup", OperationClass.RESTRICTED_WRITE, self.approval
        )
        driver = self.manager.require_scope()
        # ファイルの読みと上限チェックは server.py と同じ(承認の対象は
        # ファイルの中身であり、共通層が中身の検証とダイジェスト束縛を行う)
        source = service.resolve_read_path(path, self.config)
        with source.open("rb") as f:
            data = f.read(SETUP_MAX_BYTES + 1)
        if len(data) > SETUP_MAX_BYTES:
            raise ScopeError(
                ErrorCode.INVALID_PARAMETER,
                f"the file is too large to be a setup file "
                f"(more than {SETUP_MAX_BYTES} bytes)",
                {"path": str(source), "max": SETUP_MAX_BYTES},
            )
        return self._run_confirmed(
            lambda token: self.control.restore_setup(
                driver, self.manager.generation, str(source), data, token
            )
        )

    def set_device_clock(
        self, time: str | None = None, utc_offset: str | None = None
    ) -> dict:
        check_approval(
            "set_device_clock", OperationClass.RESTRICTED_WRITE, self.approval
        )
        return self._run_confirmed(
            lambda token: self.control.set_device_clock(
                self.manager.require_scope(),
                self.manager.generation,
                time=time,
                utc_offset=utc_offset,
                confirm_token=token,
            )
        )

    def enable_afg(self, channel: int = 1) -> dict:
        check_approval("enable_afg", OperationClass.DANGEROUS_WRITE, self.approval)
        return self._run_confirmed(
            lambda token: self.control.enable_afg(
                self.manager.require_scope(),
                self.manager.generation,
                channel,
                token,
            )
        )

    def run_bode_plot(self) -> dict:
        check_approval(
            "run_bode_plot", OperationClass.DANGEROUS_WRITE, self.approval
        )
        return self._run_confirmed(
            lambda token: self.control.run_bode_plot(
                self.manager.require_scope(), self.manager.generation, token
            )
        )


#: Tool 名 → CliSession のメソッド名(読み取り専用 Tool のみ)。
#: 対応漏れは tests/test_cli_parity.py が READ_ONLY 集合との差分で検出する。
READ_ONLY_DISPATCH: dict[str, str] = {
    "scope_identify": "scope_identify",
    "get_capabilities": "get_capabilities",
    "get_state": "get_state",
    "get_channel": "get_channel",
    "get_timebase": "get_timebase",
    "get_trigger": "get_trigger",
    "get_acquisition_state": "get_acquisition_state",
    "measure": "measure",
    "get_measurement_statistics": "get_measurement_statistics",
    "get_measurement_histogram": "get_measurement_histogram",
    "capture_waveform": "capture_waveform",
    "analyze_waveform": "analyze_waveform",
    "capture_screenshot": "capture_screenshot",
    "get_search_results": "get_search_results",
    "get_mask_result": "get_mask_result",
    "get_display": "get_display",
    "get_bode_plot": "get_bode_plot",
    "get_recording": "get_recording",
    "get_logic_analyzer": "get_logic_analyzer",
    "get_decode_result": "get_decode_result",
    "get_afg_state": "get_afg_state",
    "get_math_state": "get_math_state",
    "get_cursor_measurement": "get_cursor_measurement",
    "get_meter_value": "get_meter_value",
    "get_histogram_result": "get_histogram_result",
    "get_reference_state": "get_reference_state",
    "save_setup": "save_setup",
}

#: Tool 名 → CliSession のメソッド名(SAFE_WRITE Tool)。connect / disconnect は
#: 入口固有(セッション管理として内部化)なので含めない
SAFE_WRITE_DISPATCH: dict[str, str] = {
    "configure_channel": "configure_channel",
    "configure_timebase": "configure_timebase",
    "configure_trigger": "configure_trigger",
    "configure_acquisition": "configure_acquisition",
    "configure_measurement": "configure_measurement",
    "clear_measurements": "clear_measurements",
    "run": "run",
    "stop": "stop",
    "single": "single",
    "force_trigger": "force_trigger",
    "configure_search": "configure_search",
    "configure_mask": "configure_mask",
    "configure_autoset": "configure_autoset",
    "configure_display": "configure_display",
    "configure_bode_plot": "configure_bode_plot",
    "stop_bode_plot": "stop_bode_plot",
    "configure_recording": "configure_recording",
    "record": "record",
    "select_recorded_frame": "select_recorded_frame",
    "configure_beeper": "configure_beeper",
    "configure_logic_analyzer": "configure_logic_analyzer",
    "configure_decode": "configure_decode",
    "configure_afg": "configure_afg",
    "disable_afg": "disable_afg",
    "sync_afg_phase": "sync_afg_phase",
    "configure_math": "configure_math",
    "configure_cursor": "configure_cursor",
    "configure_meter": "configure_meter",
    "configure_histogram": "configure_histogram",
    "configure_reference": "configure_reference",
}

#: Tool 名 → CliSession のメソッド名(RESTRICTED_WRITE Tool)。
#: 承認フラグ(--allow-restricted)がある場合にのみ実行される
RESTRICTED_DISPATCH: dict[str, str] = {
    "autoset": "autoset",
    "restore_setup": "restore_setup",
    "set_device_clock": "set_device_clock",
}

#: Tool 名 → CliSession のメソッド名(DANGEROUS_WRITE Tool)。
#: 承認フラグ(--allow-dangerous)がある場合にのみ実行される。
#: raw_scpi は恒久的に無効なのでここにも載せない
DANGEROUS_DISPATCH: dict[str, str] = {
    "enable_afg": "enable_afg",
    "run_bode_plot": "run_bode_plot",
}

#: CLI が対応する Tool 名の集合。raw_scpi だけは意図的に含めない
DISPATCH: dict[str, str] = {
    **READ_ONLY_DISPATCH,
    **SAFE_WRITE_DISPATCH,
    **RESTRICTED_DISPATCH,
    **DANGEROUS_DISPATCH,
}


def call_tool(session: CliSession, tool: str, args: dict | None = None) -> dict:
    """Tool 名と引数 dict からディスパッチする。

    未知の Tool 名・未対応 Tool・引数の過不足は ScopeError
    (INVALID_PARAMETER)にする。機器由来の ScopeError はそのまま伝播する。
    """
    if args is None:
        args = {}
    # Tool の有無・承認クラス・引数名/必須/型/昇格を、SCPI を送る前に
    # 検証する(muse_cli が接続前に済ませた場合も、ここで再検証する)。
    # 承認判定にはセッション(=この実行)のフラグを使う
    validate_static_call(tool, args, session.approval)
    method = getattr(session, DISPATCH[tool])
    try:
        return method(**args)
    except TypeError as exc:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"Invalid arguments for tool {tool!r}: {exc}",
            {"tool": tool},
        ) from exc
