"""safety/classes.py のテスト(Requirements.md 6.1 / tools.md 10章)。"""

import pytest

from rigol_oscilloscope_mcp.errors import ErrorCode, ScopeError
from rigol_oscilloscope_mcp.safety.classes import (
    TOOL_CLASSES,
    OperationClass,
    classify,
)

# docs/tools.md 10章のサマリ表(Phase 1/2/4 + M1/M2/M3 + 開発用 raw_scpi)
EXPECTED = {
    "connect": "SAFE_WRITE",
    "disconnect": "SAFE_WRITE",
    "scope_identify": "READ_ONLY",
    "get_capabilities": "READ_ONLY",
    "get_state": "READ_ONLY",
    "get_channel": "READ_ONLY",
    "get_timebase": "READ_ONLY",
    "get_trigger": "READ_ONLY",
    "get_acquisition_state": "READ_ONLY",
    "measure": "READ_ONLY",
    "clear_measurements": "SAFE_WRITE",
    "configure_measurement": "SAFE_WRITE",
    "configure_acquisition": "SAFE_WRITE",
    "get_measurement_statistics": "READ_ONLY",
    "capture_waveform": "READ_ONLY",
    "analyze_waveform": "READ_ONLY",
    "capture_screenshot": "READ_ONLY",
    "configure_channel": "SAFE_WRITE",
    "configure_timebase": "SAFE_WRITE",
    "configure_trigger": "SAFE_WRITE",
    "run": "SAFE_WRITE",
    "stop": "SAFE_WRITE",
    "single": "SAFE_WRITE",
    "force_trigger": "SAFE_WRITE",
    "configure_search": "SAFE_WRITE",
    "get_search_results": "READ_ONLY",
    "configure_mask": "SAFE_WRITE",
    "get_mask_result": "READ_ONLY",
    "configure_autoset": "SAFE_WRITE",
    "configure_logic_analyzer": "SAFE_WRITE",
    "get_logic_analyzer": "READ_ONLY",
    "configure_display": "SAFE_WRITE",
    "get_display": "READ_ONLY",
    "configure_beeper": "SAFE_WRITE",
    "configure_bode_plot": "SAFE_WRITE",
    "get_bode_plot": "READ_ONLY",
    "run_bode_plot": "DANGEROUS_WRITE",
    "stop_bode_plot": "SAFE_WRITE",
    "configure_recording": "SAFE_WRITE",
    "record": "SAFE_WRITE",
    "get_recording": "READ_ONLY",
    "select_recorded_frame": "SAFE_WRITE",
    "get_measurement_histogram": "READ_ONLY",

    "save_setup": "READ_ONLY",
    "restore_setup": "RESTRICTED_WRITE",
    "set_device_clock": "RESTRICTED_WRITE",
    "autoset": "RESTRICTED_WRITE",
    "configure_decode": "SAFE_WRITE",
    "get_decode_result": "READ_ONLY",
    "configure_afg": "SAFE_WRITE",
    "get_afg_state": "READ_ONLY",
    "enable_afg": "DANGEROUS_WRITE",
    "disable_afg": "SAFE_WRITE",
    "sync_afg_phase": "SAFE_WRITE",
    "configure_math": "SAFE_WRITE",
    "get_math_state": "READ_ONLY",
    "configure_cursor": "SAFE_WRITE",
    "get_cursor_measurement": "READ_ONLY",
    "configure_meter": "SAFE_WRITE",
    "get_meter_value": "READ_ONLY",
    "configure_histogram": "SAFE_WRITE",
    "get_histogram_result": "READ_ONLY",
    "configure_reference": "SAFE_WRITE",
    "get_reference_state": "READ_ONLY",
    "raw_scpi": "DANGEROUS_WRITE",
}


def test_operation_class_members_and_values() -> None:
    assert {member.name: member.value for member in OperationClass} == {
        "READ_ONLY": "READ_ONLY",
        "SAFE_WRITE": "SAFE_WRITE",
        "RESTRICTED_WRITE": "RESTRICTED_WRITE",
        "DANGEROUS_WRITE": "DANGEROUS_WRITE",
    }


def test_operation_class_is_str() -> None:
    """StrEnum のため JSON 直列化・文字列比較がそのまま通ること。"""
    assert OperationClass.READ_ONLY == "READ_ONLY"
    assert f"{OperationClass.DANGEROUS_WRITE}" == "DANGEROUS_WRITE"


def test_tool_classes_covers_exactly_the_catalog() -> None:
    assert set(TOOL_CLASSES) == set(EXPECTED)


@pytest.mark.parametrize(("tool", "expected"), sorted(EXPECTED.items()))
def test_classify_matches_catalog(tool: str, expected: str) -> None:
    result = classify(tool)
    assert result == expected
    assert isinstance(result, OperationClass)
    assert TOOL_CLASSES[tool] == expected


def test_classify_unknown_tool_raises_invalid_parameter() -> None:
    with pytest.raises(ScopeError) as exc_info:
        classify("factory_default")
    err = exc_info.value
    assert err.code == ErrorCode.INVALID_PARAMETER
    assert err.detail.get("tool") == "factory_default"


def test_classify_is_case_sensitive() -> None:
    """Tool名は tools.md 0.1 のスネークケース。大文字表記は未知として扱う。"""
    with pytest.raises(ScopeError):
        classify("RAW_SCPI")


def test_tool_classes_values_are_operation_class() -> None:
    for value in TOOL_CLASSES.values():
        assert isinstance(value, OperationClass)


def test_dangerous_and_restricted_sets() -> None:
    """confirmトークンを要する集合が意図どおりであること(6.1)。"""
    needs_confirm = {
        tool
        for tool, cls in TOOL_CLASSES.items()
        if cls in (OperationClass.RESTRICTED_WRITE, OperationClass.DANGEROUS_WRITE)
    }
    assert needs_confirm == {"autoset", "enable_afg", "raw_scpi", "set_device_clock", "run_bode_plot", "restore_setup"}
