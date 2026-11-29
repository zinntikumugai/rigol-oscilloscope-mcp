"""波形の録画・再生(:RECord。ガイド3.19。issue #97)のテスト。

FakeScope は実機で確かめた挙動をなぞる(docs/verification/mho98-m6.md §23):
録画が終わると取り込みは STOP、録画を有効に戻すと録ったフレームは消える、
フレームの時刻は FCURrent を書いてから少し待たないと更新されない。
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
def driver(scope: FakeScope, monkeypatch) -> ScopeDriver:
    monkeypatch.setattr(ScopeDriver, "_settle", lambda self, s: None)
    return make_driver(scope)


@pytest.fixture
def control(tmp_path) -> ControlService:
    service = ControlService(ConfirmTokenStore(), AuditLogger(tmp_path / "audit.jsonl"))
    service._sleep = lambda s: None  # 待ちを詰める(FakeScope は即座に録画を終える)
    return service


def test_get_recording_reads_the_state(driver: ScopeDriver) -> None:
    state = driver.get_recording()

    assert state == {
        "enabled": False,
        "recording": False,
        "frames": 1000,
        "interval_s": pytest.approx(1e-8),
        "max_frames": 31744,
        "recorded_frames": 0,
        "current_frame": None,
        "current_time_s": None,
        "completion_beep": True,
    }


def test_configure_recording_sets_and_reads_back(driver: ScopeDriver, scope: FakeScope) -> None:
    applied = driver.configure_recording(enabled=True, frames=20, interval_s=0.2)

    assert applied == {"enabled": True, "frames": 20, "interval_s": pytest.approx(0.2)}
    assert ":RECord:WRECord:FRAMes 20" in scope.command_log


def test_configure_recording_max_frames(driver: ScopeDriver, scope: FakeScope) -> None:
    applied = driver.configure_recording(frames="max")

    assert applied["frames"] == 31744
    assert ":RECord:WRECord:FRAMes:MAX" in scope.command_log


@pytest.mark.parametrize(
    "kwargs",
    [
        {"frames": 0},
        {"frames": 40000},  # 録画できる最大フレーム数を超える
        {"frames": "all"},
        {"interval_s": 5e-9},
        {"interval_s": 2.0},
    ],
)
def test_configure_recording_rejects_out_of_range_values(
    driver: ScopeDriver, scope: FakeScope, kwargs
) -> None:
    scope.command_log.clear()

    with pytest.raises(ScopeError) as excinfo:
        driver.configure_recording(**kwargs)

    assert excinfo.value.code == ErrorCode.INVALID_PARAMETER
    assert [c for c in scope.command_log if "?" not in c] == []


def test_record_start_waits_until_the_recording_ends(
    driver: ScopeDriver, control: ControlService
) -> None:
    driver.configure_recording(enabled=True, frames=10, interval_s=0.05)

    result = control.record(driver, "start", wait_s=5.0)

    assert result["completed"] is True
    assert result["recording"]["recorded_frames"] == 10
    assert result["recording"]["recording"] is False


def test_record_requires_recording_to_be_enabled(
    driver: ScopeDriver, control: ControlService, scope: FakeScope
) -> None:
    scope.command_log.clear()

    with pytest.raises(ScopeError) as excinfo:
        control.record(driver, "start")

    assert excinfo.value.code == ErrorCode.INVALID_PARAMETER
    assert ":RECord:WRECord:OPERate RUN" not in scope.command_log


def test_record_rejects_an_unknown_action(driver: ScopeDriver, control: ControlService) -> None:
    with pytest.raises(ScopeError) as excinfo:
        control.record(driver, "pause")

    assert excinfo.value.code == ErrorCode.INVALID_PARAMETER


def test_select_recorded_frame_returns_the_frame_and_its_time(
    driver: ScopeDriver, control: ControlService, monkeypatch
) -> None:
    """**実機実測**: フレームの時刻は FCURrent を書いてから約0.3秒たたないと
    更新されない。書いたら待ってから時刻を読む。"""
    waits: list[float] = []
    monkeypatch.setattr(ScopeDriver, "_settle", lambda self, s: waits.append(s))
    driver.configure_recording(enabled=True, frames=10, interval_s=0.2)
    control.record(driver, "start", wait_s=5.0)

    selected = driver.select_recorded_frame(4)

    assert selected["frame"] == 4
    assert selected["time_s"] == pytest.approx(0.6, rel=0.1)
    assert waits and waits[-1] >= 0.3


@pytest.mark.parametrize("frame", [0, 11, "2"])
def test_select_recorded_frame_rejects_frames_that_were_not_recorded(
    driver: ScopeDriver, control: ControlService, scope: FakeScope, frame
) -> None:
    driver.configure_recording(enabled=True, frames=10, interval_s=0.2)
    control.record(driver, "start", wait_s=5.0)
    scope.command_log.clear()

    with pytest.raises(ScopeError) as excinfo:
        driver.select_recorded_frame(frame)

    assert excinfo.value.code == ErrorCode.INVALID_PARAMETER
    assert [c for c in scope.command_log if "?" not in c] == []


def test_enabling_again_clears_the_recorded_frames(
    driver: ScopeDriver, control: ControlService
) -> None:
    """**実機実測**: 録画を無効にしても録ったフレームは残るが、有効に戻すと消える。"""
    driver.configure_recording(enabled=True, frames=10, interval_s=0.2)
    control.record(driver, "start", wait_s=5.0)
    driver.configure_recording(enabled=False)
    assert driver.get_recording()["recorded_frames"] == 10

    driver.configure_recording(enabled=True)

    assert driver.get_recording()["recorded_frames"] == 0


@pytest.mark.parametrize("call", ["get", "configure", "select"])
def test_unsupported_profile_sends_nothing(scope: FakeScope, call: str) -> None:
    driver = make_driver(scope, "rigol-generic")

    with pytest.raises(ScopeError) as excinfo:
        {
            "get": driver.get_recording,
            "configure": lambda: driver.configure_recording(enabled=True),
            "select": lambda: driver.select_recorded_frame(1),
        }[call]()

    assert excinfo.value.code == ErrorCode.UNSUPPORTED_FEATURE
    assert scope.command_log == []


def test_enabling_while_already_enabled_keeps_the_frames(
    driver: ScopeDriver, control: ControlService, scope: FakeScope
) -> None:
    """**実機実測**: 有効なときに `ENABle ON` を書いても録ったフレームが消える。
    値が変わらない書き込みは送らない(間隔だけ変えるつもりで録画を失わない)。"""
    driver.configure_recording(enabled=True, frames=10, interval_s=0.2)
    control.record(driver, "start", wait_s=5.0)
    scope.command_log.clear()

    driver.configure_recording(enabled=True, interval_s=0.1)

    assert ":RECord:WRECord:ENABle ON" not in scope.command_log
    assert driver.get_recording()["recorded_frames"] == 10


def test_record_waits_while_the_device_is_still_recording(
    driver: ScopeDriver, control: ControlService, scope: FakeScope
) -> None:
    scope.recording_polls = 3  # OPERate? が3回 RUN を返してから STOP
    driver.configure_recording(enabled=True, frames=10, interval_s=0.1)
    polls: list[float] = []
    control._sleep = lambda s: polls.append(s)

    result = control.record(driver, "start", wait_s=5.0)

    assert result["completed"] is True
    assert len(polls) == 2  # 開始直後の確認で1回、残り2回は待ちながら RUN を見た


def test_record_times_out_while_recording(
    driver: ScopeDriver, control: ControlService, scope: FakeScope, monkeypatch
) -> None:
    scope.recording_polls = 10_000
    driver.configure_recording(enabled=True, frames=10, interval_s=0.1)
    clock = iter(range(0, 10_000))
    monkeypatch.setattr("rigol_oscilloscope_mcp.service.control.time.monotonic", lambda: next(clock))

    result = control.record(driver, "start", wait_s=3.0)

    assert result["completed"] is False
    assert result["recording"]["recording"] is True


def test_stopping_while_another_call_waits_is_not_reported_as_completed(
    driver: ScopeDriver, control: ControlService, scope: FakeScope
) -> None:
    """待っている間に別の呼び出しが録画を止めたら、`completed` は false
    (途中までのフレームを全部録れたと取り違えない)。"""
    scope.recording_polls = 5
    driver.configure_recording(enabled=True, frames=10, interval_s=0.1)

    def interrupt(seconds: float) -> None:
        control._sleep = lambda s: None
        control.record(driver, "stop")

    control._sleep = interrupt

    result = control.record(driver, "start", wait_s=5.0)

    assert result["completed"] is False
    assert result["interrupted"] is True


def test_selected_frame_changes_what_the_waveform_read_returns(
    driver: ScopeDriver, control: ControlService
) -> None:
    """**V-1**: 録ったフレームを選ぶと `:WAVeform:DATA?` がそのフレームを返す。
    フェイクはフレームごとに波形をずらすので、選んだフレームで読み出しが変わる。"""
    from rigol_oscilloscope_mcp.config import Config
    from rigol_oscilloscope_mcp.service.waveform import read_samples

    driver.configure_recording(enabled=True, frames=10, interval_s=0.1)
    control.record(driver, "start", wait_s=5.0)

    driver.select_recorded_frame(2)
    second = read_samples(driver, Config(), "CH1").samples
    driver.select_recorded_frame(9)
    ninth = read_samples(driver, Config(), "CH1").samples

    assert second != ninth
    assert sum(ninth) / len(ninth) > sum(second) / len(second)
