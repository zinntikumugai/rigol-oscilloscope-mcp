"""表示の設定(:DISPlay。ガイド3.9。issue #101)のテスト。"""

import pytest

from rigol_oscilloscope_mcp.driver.scope import ScopeDriver
from rigol_oscilloscope_mcp.driver.session import ScpiSession
from rigol_oscilloscope_mcp.errors import ErrorCode, ScopeError
from rigol_oscilloscope_mcp.profiles import load_profile
from rigol_oscilloscope_mcp.safety import AuditLogger, ConfirmTokenStore
from rigol_oscilloscope_mcp.service.control import ControlService
from rigol_oscilloscope_mcp.testing import FakeScope, FakeTransport


def make_driver(scope: FakeScope, profile_name: str = "mho98") -> ScopeDriver:
    transport = FakeTransport(scope)
    transport.open()
    return ScopeDriver(ScpiSession(transport), load_profile(profile_name))


@pytest.fixture
def scope() -> FakeScope:
    return FakeScope()


@pytest.fixture
def driver(scope: FakeScope) -> ScopeDriver:
    return make_driver(scope)


def test_get_display_reads_every_item(driver: ScopeDriver) -> None:
    assert driver.get_display() == {
        "persistence": "min",
        "wave_brightness": 100,
        "grid": "full",
        "grid_brightness": 50,
        "cursor_brightness": 80,
        "rulers": True,
        "ruler_tracking": False,
        "color_grade": False,
        "freeze": False,
    }


def test_configure_display_sets_and_reads_back(driver: ScopeDriver, scope: FakeScope) -> None:
    applied = driver.configure_display(persistence="infinite", grid="half", wave_brightness=60)

    assert applied == {"persistence": "infinite", "grid": "half", "wave_brightness": 60}
    assert ":DISPlay:GRADing:TIME INFinite" in scope.command_log
    assert ":DISPlay:GRID HALF" in scope.command_log


def test_persistence_accepts_the_guide_seconds(driver: ScopeDriver, scope: FakeScope) -> None:
    assert driver.configure_display(persistence="0.5")["persistence"] == "0.5"
    assert ":DISPlay:GRADing:TIME 0.5" in scope.command_log


def test_clear_display(driver: ScopeDriver, scope: FakeScope) -> None:
    driver.clear_display()

    assert ":DISPlay:CLEar" in scope.command_log


@pytest.mark.parametrize(
    "kwargs",
    [
        {"persistence": "3"},
        {"grid": "dotted"},
        {"wave_brightness": 0},
        {"grid_brightness": 101},
        {"freeze": "yes"},
    ],
)
def test_invalid_values_send_nothing(driver: ScopeDriver, scope: FakeScope, kwargs) -> None:
    scope.command_log.clear()

    with pytest.raises(ScopeError) as excinfo:
        driver.configure_display(**kwargs)

    assert excinfo.value.code == ErrorCode.INVALID_PARAMETER
    assert scope.command_log == []


@pytest.mark.parametrize("call", ["get", "configure", "clear"])
def test_unsupported_profile_sends_nothing(scope: FakeScope, call: str) -> None:
    driver = make_driver(scope, "rigol-generic")

    with pytest.raises(ScopeError) as excinfo:
        {
            "get": driver.get_display,
            "configure": lambda: driver.configure_display(grid="none"),
            "clear": driver.clear_display,
        }[call]()

    assert excinfo.value.code == ErrorCode.UNSUPPORTED_FEATURE
    assert scope.command_log == []


def test_control_service_configure_display(driver: ScopeDriver, tmp_path) -> None:
    control = ControlService(ConfirmTokenStore(), AuditLogger(tmp_path / "audit.jsonl"))

    result = control.configure_display(driver, persistence="infinite", clear=True)

    assert result["applied"] == {"persistence": "infinite"}
    assert result["cleared"] is True
    with pytest.raises(ScopeError) as excinfo:
        control.configure_display(driver)
    assert excinfo.value.code == ErrorCode.INVALID_PARAMETER


def test_persistence_accepts_seconds_as_numbers(driver: ScopeDriver, scope: FakeScope) -> None:
    assert driver.configure_display(persistence=0.5)["persistence"] == "0.5"
    assert driver.configure_display(persistence=10)["persistence"] == "10"


def test_invalid_values_are_rejected_before_reading_the_display(
    driver: ScopeDriver, scope: FakeScope, tmp_path
) -> None:
    control = ControlService(ConfirmTokenStore(), AuditLogger(tmp_path / "audit.jsonl"))
    scope.command_log.clear()

    with pytest.raises(ScopeError):
        control.configure_display(driver, grid="dotted")

    assert scope.command_log == []

