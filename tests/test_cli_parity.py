"""MCP Tool と CLI dispatch の対応漏れ検出。

規約: **READ_ONLY と SAFE_WRITE Tool はすべて CLI からも呼べなければならない。**
RESTRICTED / DANGEROUS Tool は PR-3(承認フラグ)までは未対応のままでよいが、
「対応済みのつもりが漏れている」状態だけは CI で落とす。raw_scpi は
CLI では恒久的に無効なので、未対応のままであることもここで固定する。
"""

from rigol_oscilloscope_mcp.cli_dispatch import DISPATCH
from rigol_oscilloscope_mcp.safety.classes import TOOL_CLASSES, OperationClass

#: 入口固有の Tool。CLI ではセッション管理として内部化するため dispatch 対象外
ENTRY_TOOLS = {"connect", "disconnect"}


def test_dispatch_targets_are_known_tools() -> None:
    assert set(DISPATCH) <= set(TOOL_CLASSES)


def test_all_read_only_tools_are_dispatched() -> None:
    read_only = {
        name
        for name, cls in TOOL_CLASSES.items()
        if cls is OperationClass.READ_ONLY
    }
    missing = read_only - set(DISPATCH)
    assert not missing, f"READ_ONLY tools missing from CLI dispatch: {sorted(missing)}"


def test_all_safe_write_tools_are_dispatched() -> None:
    safe_write = {
        name
        for name, cls in TOOL_CLASSES.items()
        if cls is OperationClass.SAFE_WRITE
    } - ENTRY_TOOLS
    missing = safe_write - set(DISPATCH)
    assert not missing, (
        f"SAFE_WRITE tools missing from CLI dispatch: {sorted(missing)}"
    )


def test_pending_tools_are_approval_classes_only() -> None:
    """未対応として残るのは承認必須クラスだけ(対応漏れを混ぜない)。"""
    pending = set(TOOL_CLASSES) - set(DISPATCH) - ENTRY_TOOLS
    assert pending, "expected approval-class tools to be pending until PR-3"
    for name in pending:
        assert TOOL_CLASSES[name] in (
            OperationClass.RESTRICTED_WRITE,
            OperationClass.DANGEROUS_WRITE,
        ), name
    # raw_scpi は承認フラグでも開かない(CLI では恒久的に無効)
    assert "raw_scpi" in pending
