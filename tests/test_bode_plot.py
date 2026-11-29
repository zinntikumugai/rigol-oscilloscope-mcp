"""ボード線図(:BODeplot。ガイド3.5。issue #102)のテスト。

実機で確かめた挙動(docs/verification/mho98-m6.md §29): 実行すると内蔵 AFG から掃引
信号を出し、チャンネルの縦軸・結合、時間軸、メモリ深さを書き換え、AFG の出力を
切る。結果を数値で読むクエリは無い(画面のみ)。入力と出力に同じchは指定できない。
"""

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


@pytest.fixture
def control(tmp_path) -> ControlService:
    return ControlService(ConfirmTokenStore(), AuditLogger(tmp_path / "audit.jsonl"))


def test_get_bode_plot_reads_the_settings(driver: ScopeDriver) -> None:
    assert driver.get_bode_plot() == {
        "enabled": False,
        "running": False,
        "sweep_type": "log",
        "input_channel": "CH1",
        "output_channel": "CH2",
        "start_hz": 100.0,
        "stop_hz": 1.0e6,
        "points_per_decade": 10,
        "amplitude_v": 0.2,
        "gain_curve": True,
        "phase_curve": True,
    }


def test_configure_bode_plot_sets_and_reads_back(driver: ScopeDriver, scope: FakeScope) -> None:
    applied = driver.configure_bode_plot(
        start_hz=1000, stop_hz=100000, points_per_decade=20, amplitude_v=0.5, sweep_type="linear"
    )

    assert applied == {
        "sweep_type": "linear",
        "start_hz": 1000.0,
        "stop_hz": 100000.0,
        "points_per_decade": 20,
        "amplitude_v": 0.5,
    }
    assert ":BODeplot:VOLTage ALL,0.5" in scope.command_log


@pytest.mark.parametrize(
    "kwargs",
    [
        {"input_channel": "CH2"},  # 出力(CH2)と同じ
        {"input_channel": "CH1", "output_channel": "CH1"},
        {"start_hz": 5},
        {"stop_hz": 5e7},
        {"start_hz": 2e5, "stop_hz": 1e5},
        {"points_per_decade": 5},
        {"amplitude_v": 20},
        {"sweep_type": "octave"},
    ],
)
def test_invalid_settings_send_nothing(driver: ScopeDriver, scope: FakeScope, kwargs) -> None:
    scope.command_log.clear()

    with pytest.raises(ScopeError) as excinfo:
        driver.configure_bode_plot(**kwargs)

    assert excinfo.value.code == ErrorCode.INVALID_PARAMETER
    assert [c for c in scope.command_log if "?" not in c] == []


def test_run_needs_confirmation_and_sends_nothing_before(
    driver: ScopeDriver, control: ControlService, scope: FakeScope
) -> None:
    scope.command_log.clear()

    with pytest.raises(ScopeError) as excinfo:
        control.run_bode_plot(driver, 1)

    assert excinfo.value.code == ErrorCode.USER_CONFIRMATION_REQUIRED
    assert [c for c in scope.command_log if "?" not in c] == []
    token = excinfo.value.detail["confirm_token"]
    result = control.run_bode_plot(driver, 1, confirm_token=token)

    assert result["bode_plot"]["running"] is True
    assert ":BODeplot:ENABle ON" in scope.command_log
    assert ":BODeplot:RUNStop ON" in scope.command_log
    assert "capture_screenshot" in result["note"]


def test_stop_bode_plot(driver: ScopeDriver, control: ControlService, scope: FakeScope) -> None:
    with pytest.raises(ScopeError) as excinfo:
        control.run_bode_plot(driver, 1)
    control.run_bode_plot(driver, 1, confirm_token=excinfo.value.detail["confirm_token"])

    result = control.stop_bode_plot(driver)

    assert result["bode_plot"]["enabled"] is False
    assert result["bode_plot"]["running"] is False
    assert "AFG" in result["note"]


def test_unsupported_profile_sends_nothing(scope: FakeScope) -> None:
    driver = make_driver(scope, "rigol-generic")

    with pytest.raises(ScopeError) as excinfo:
        driver.get_bode_plot()

    assert excinfo.value.code == ErrorCode.UNSUPPORTED_FEATURE
    assert scope.command_log == []
