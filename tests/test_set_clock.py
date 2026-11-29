"""機器の時刻の設定(:SYSTem:DATE / :TIME の書き込み。issue #10)のテスト。

機器の時計はタイムゾーンを持たない(壁時計)。既定では**機器の今のタイムゾーンを保った
まま**ホストの時計へ合わせる(実機は日本時間、ホストは UTC という環境で確認した)。
"""

from datetime import datetime, timedelta, timezone

import pytest

from rigol_oscilloscope_mcp.driver.scope import ScopeDriver
from rigol_oscilloscope_mcp.driver.session import ScpiSession
from rigol_oscilloscope_mcp.errors import ErrorCode, ScopeError
from rigol_oscilloscope_mcp.profiles import load_profile
from rigol_oscilloscope_mcp.safety import AuditLogger, ConfirmTokenStore
from rigol_oscilloscope_mcp.service.control import ControlService
from rigol_oscilloscope_mcp.testing import FakeScope, FakeTransport

HOST_NOW = datetime(2026, 11, 29, 17, 30, 0, tzinfo=timezone.utc)


def make_driver(scope: FakeScope, profile_name: str = "mho98") -> ScopeDriver:
    transport = FakeTransport(scope)
    transport.open()
    return ScopeDriver(ScpiSession(transport), load_profile(profile_name))


@pytest.fixture
def scope() -> FakeScope:
    fake = FakeScope()
    # 機器は日本時間(+09:00)で、24秒進んでいる
    fake.clock = datetime(2026, 11, 30, 2, 30, 24)
    return fake


@pytest.fixture
def driver(scope: FakeScope) -> ScopeDriver:
    return make_driver(scope)


@pytest.fixture
def control(tmp_path) -> ControlService:
    service = ControlService(ConfirmTokenStore(), AuditLogger(tmp_path / "audit.jsonl"))
    service._now = lambda: HOST_NOW
    return service


def confirmed(control: ControlService, driver: ScopeDriver, **kwargs) -> dict:
    with pytest.raises(ScopeError) as excinfo:
        control.set_device_clock(driver, 1, **kwargs)
    assert excinfo.value.code == ErrorCode.USER_CONFIRMATION_REQUIRED
    token = excinfo.value.detail["confirm_token"]
    return control.set_device_clock(driver, 1, confirm_token=token, **kwargs)


def test_set_device_time_writes_date_and_time(driver: ScopeDriver, scope: FakeScope) -> None:
    driver.set_device_time(datetime(2026, 1, 2, 3, 4, 5))

    assert ":SYSTem:DATE 2026,1,2" in scope.command_log
    assert ":SYSTem:TIME 3,4,5" in scope.command_log
    assert driver.get_device_time() == datetime(2026, 1, 2, 3, 4, 5)


def test_default_keeps_the_device_timezone(
    driver: ScopeDriver, control: ControlService
) -> None:
    """既定: 機器の今のタイムゾーン(ずれを15分単位に丸めて +09:00)を保ち、ずれ(24秒)だけ直す。"""
    result = confirmed(control, driver)

    assert result["utc_offset"] == "+09:00"
    assert result["device_time"] == "2026-11-30T02:30:00"
    assert driver.get_device_time() == datetime(2026, 11, 30, 2, 30, 0)


def test_utc_offset_sets_that_timezone(driver: ScopeDriver, control: ControlService) -> None:
    result = confirmed(control, driver, utc_offset="+00:00")

    assert result["device_time"] == "2026-11-29T17:30:00"


def test_explicit_time(driver: ScopeDriver, control: ControlService) -> None:
    result = confirmed(control, driver, time="2027-03-04T05:06:07")

    assert result["device_time"] == "2027-03-04T05:06:07"


def test_nothing_is_sent_before_confirmation(
    driver: ScopeDriver, control: ControlService, scope: FakeScope
) -> None:
    scope.command_log.clear()

    with pytest.raises(ScopeError):
        control.set_device_clock(driver, 1)

    assert [c for c in scope.command_log if "?" not in c] == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"time": "2026-13-01T00:00:00"},
        {"time": "yesterday"},
        {"time": "1800-01-01T00:00:00"},
        {"utc_offset": "+25:00"},
        {"utc_offset": "JST"},
        {"time": "2026-01-01T00:00:00", "utc_offset": "+09:00"},
    ],
)
def test_invalid_arguments_are_rejected_before_confirmation(
    driver: ScopeDriver, control: ControlService, scope: FakeScope, kwargs
) -> None:
    scope.command_log.clear()

    with pytest.raises(ScopeError) as excinfo:
        control.set_device_clock(driver, 1, **kwargs)

    assert excinfo.value.code == ErrorCode.INVALID_PARAMETER
    assert [c for c in scope.command_log if "?" not in c] == []


def test_default_needs_an_offset_when_the_timezone_cannot_be_inferred(
    driver: ScopeDriver, control: ControlService, scope: FakeScope
) -> None:
    """ずれが時差(15分単位±2分)に見えない(3時間22分など)ときは推測せず、指定を求める。"""
    scope.clock = HOST_NOW.replace(tzinfo=None) + timedelta(hours=3, minutes=22)

    with pytest.raises(ScopeError) as excinfo:
        control.set_device_clock(driver, 1)

    assert excinfo.value.code == ErrorCode.INVALID_PARAMETER
    assert "utc_offset" in excinfo.value.message


def test_unsupported_profile_sends_nothing(scope: FakeScope, control: ControlService) -> None:
    driver = make_driver(scope, "rigol-generic")

    with pytest.raises(ScopeError) as excinfo:
        driver.set_device_time(datetime(2026, 1, 1))

    assert excinfo.value.code == ErrorCode.UNSUPPORTED_FEATURE
    assert scope.command_log == []
