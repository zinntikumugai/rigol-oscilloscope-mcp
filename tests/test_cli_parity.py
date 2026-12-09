"""MCP Tool と CLI dispatch の対応漏れ検出。

規約: **READ_ONLY Tool はすべて CLI からも呼べなければならない。**
書き込み系 Tool は段階的に対応する(PR-2 / PR-3)が、その場合も
「READ_ONLY なのに CLI 未対応」という状態だけは CI で落とす。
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


def test_pending_tools_are_writes_only() -> None:
    """未対応として残るのは書き込み系だけ(読み取りの漏れを混ぜない)。"""
    pending = set(TOOL_CLASSES) - set(DISPATCH) - ENTRY_TOOLS
    assert pending, "expected some write tools to be pending in PR-1"
    for name in pending:
        assert TOOL_CLASSES[name] is not OperationClass.READ_ONLY, name
