"""ブザーの設定(:SYSTem:BEEPer / :RECord:WRECord:PROMpt。issue #104)のテスト。"""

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


def test_beeper_round_trip(driver: ScopeDriver, scope: FakeScope) -> None:
    assert driver.get_beeper() is False
    assert driver.set_beeper(True) is True
    assert ":SYSTem:BEEPer ON" in scope.command_log
    assert driver.get_beeper() is True


def test_beeper_rejects_non_bool(driver: ScopeDriver, scope: FakeScope) -> None:
    scope.command_log.clear()
    with pytest.raises(ScopeError) as excinfo:
        driver.set_beeper("loud")
    assert excinfo.value.code == ErrorCode.INVALID_PARAMETER
    assert scope.command_log == []


def test_recording_completion_beep(driver: ScopeDriver, scope: FakeScope) -> None:
    """録画完了のブザー(:RECord:WRECord:PROMpt。実機の初期値は ON)。"""
    assert driver.get_recording()["completion_beep"] is True

    applied = driver.configure_recording(completion_beep=False)

    assert applied == {"completion_beep": False}
    assert ":RECord:WRECord:PROMpt OFF" in scope.command_log


def test_control_configure_beeper(driver: ScopeDriver, tmp_path) -> None:
    control = ControlService(ConfirmTokenStore(), AuditLogger(tmp_path / "audit.jsonl"))

    result = control.configure_beeper(driver, True)

    assert result == {"requested": {"enabled": True}, "applied": {"enabled": True}, "changed": True}


def test_unsupported_profile_sends_nothing(scope: FakeScope) -> None:
    driver = make_driver(scope, "rigol-generic")

    with pytest.raises(ScopeError) as excinfo:
        driver.set_beeper(True)

    assert excinfo.value.code == ErrorCode.UNSUPPORTED_FEATURE
    assert scope.command_log == []


def test_control_configure_recording_completion_beep(driver: ScopeDriver, tmp_path) -> None:
    control = ControlService(ConfirmTokenStore(), AuditLogger(tmp_path / "audit.jsonl"))

    result = control.configure_recording(driver, completion_beep=False)

    assert result["requested"] == {"completion_beep": False}
    assert result["applied"] == {"completion_beep": False}
    assert result["changed"] is True


def test_configure_beeper_rejects_non_bool_before_reading(
    driver: ScopeDriver, scope: FakeScope, tmp_path
) -> None:
    control = ControlService(ConfirmTokenStore(), AuditLogger(tmp_path / "audit.jsonl"))
    scope.command_log.clear()

    with pytest.raises(ScopeError):
        control.configure_beeper(driver, "on")

    assert scope.command_log == []


def test_beeper_state_is_in_the_hardware_info(driver: ScopeDriver) -> None:
    assert driver.get_hardware_info()["beeper"] is False

