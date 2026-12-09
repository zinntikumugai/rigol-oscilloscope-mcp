"""MCP Tool と CLI dispatch の対応漏れ検出。

規約: **TOOL_CLASSES の全 Tool は、CLI で「dispatch 済み」か「明示的に
拒否される」かのどちらかでなければならない。**

- READ_ONLY / SAFE_WRITE は全て dispatch 済みであること
- RESTRICTED_WRITE / DANGEROUS_WRITE は、承認フラグで開くものは dispatch
  済み、raw_scpi だけは恒久的に無効として dispatch しないこと
- 入口固有の connect / disconnect はセッション管理として内部化する

「対応したつもりが漏れている」状態を CI で落とすための機械検出。
"""

from rigol_oscilloscope_mcp.cli_dispatch import DISPATCH
from rigol_oscilloscope_mcp.safety.classes import TOOL_CLASSES, OperationClass

#: 入口固有の Tool。CLI ではセッション管理として内部化するため dispatch 対象外
ENTRY_TOOLS = {"connect", "disconnect"}

#: CLI では恒久的に無効な Tool(承認フラグでも開かない)
PERMANENTLY_DISABLED = {"raw_scpi"}


def _tools_of(operation_class: OperationClass) -> set[str]:
    return {
        name for name, cls in TOOL_CLASSES.items() if cls is operation_class
    }


def test_dispatch_targets_are_known_tools() -> None:
    assert set(DISPATCH) <= set(TOOL_CLASSES)


def test_all_read_only_tools_are_dispatched() -> None:
    missing = _tools_of(OperationClass.READ_ONLY) - set(DISPATCH)
    assert not missing, f"READ_ONLY tools missing from CLI dispatch: {sorted(missing)}"


def test_all_safe_write_tools_are_dispatched() -> None:
    missing = _tools_of(OperationClass.SAFE_WRITE) - ENTRY_TOOLS - set(DISPATCH)
    assert not missing, (
        f"SAFE_WRITE tools missing from CLI dispatch: {sorted(missing)}"
    )


def test_all_approval_tools_are_dispatched_except_raw_scpi() -> None:
    """RESTRICTED / DANGEROUS は承認フラグ経由で全て到達可能にする。"""
    approval_tools = _tools_of(OperationClass.RESTRICTED_WRITE) | _tools_of(
        OperationClass.DANGEROUS_WRITE
    )
    missing = approval_tools - PERMANENTLY_DISABLED - set(DISPATCH)
    assert not missing, (
        f"approval-class tools missing from CLI dispatch: {sorted(missing)}"
    )


def test_every_tool_is_dispatched_or_explicitly_refused() -> None:
    """全 Tool が dispatch 済みか、明示拒否(raw_scpi)のどちらかであること。"""
    pending = set(TOOL_CLASSES) - set(DISPATCH) - ENTRY_TOOLS
    assert pending == PERMANENTLY_DISABLED


def test_raw_scpi_is_not_dispatched() -> None:
    assert "raw_scpi" not in DISPATCH
