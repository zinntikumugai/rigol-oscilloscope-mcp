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
        {"start_hz": 2e5},  # 終了(1MHz)まで1桁に満たない
        {"start_hz": 1e3, "stop_hz": 5e3},
        {"input_channel": "CHANnel2"},  # 表記が違っても出力と同じch
        {"input_channel": "chan2"},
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
    assert [c for c in scope.command_log if "?" not in c] == []  # 承認前は書かない
    assert "0.2 V" in excinfo.value.detail["description"]  # 承認する掃引の中身を見せる
    token = excinfo.value.detail["confirm_token"]
    result = control.run_bode_plot(driver, 1, confirm_token=token)

    assert result["bode_plot"]["running"] is True
    assert ":BODeplot:ENABle ON" in scope.command_log
    assert ":BODeplot:RUNStop ON" in scope.command_log
    assert "capture_screenshot" in result["note"]
    assert "do not call run / stop / single" in result["note"]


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


def test_fake_scope_clamps_the_span_to_one_decade(driver: ScopeDriver, scope: FakeScope) -> None:
    """**実機実測**: 開始は終了の1/10へ、終了は開始の10倍へ、エラーなしで丸められる。"""
    scope.handle(":BODeplot:STARt 2e6")
    scope.handle(":BODeplot:STOP 50")

    assert driver.get_bode_plot()["start_hz"] == 1.0e5
    assert driver.get_bode_plot()["stop_hz"] == 1.0e6


def test_raising_the_span_sends_stop_before_start(driver: ScopeDriver, scope: FakeScope) -> None:
    """今の終了(1MHz)より上へ開始を動かすときは、先に終了を上げないと開始が丸められる。"""
    applied = driver.configure_bode_plot(start_hz=2e6, stop_hz=3e7)

    assert applied["start_hz"] == 2e6
    assert applied["stop_hz"] == 3e7
    sent = [c for c in scope.command_log if "?" not in c]
    first = [c.split()[0] for c in sent if c.startswith((":BODeplot:STOP ", ":BODeplot:STARt "))]
    assert first == [":BODeplot:STOP", ":BODeplot:STARt"]


def test_lowering_the_span_sends_start_before_stop(driver: ScopeDriver) -> None:
    driver.configure_bode_plot(start_hz=1e5, stop_hz=1e7)

    applied = driver.configure_bode_plot(start_hz=10, stop_hz=1e3)

    assert (applied["start_hz"], applied["stop_hz"]) == (10.0, 1e3)


def test_swapping_input_and_output_channels(driver: ScopeDriver) -> None:
    """入力と出力を入れ替える。途中で同じchになると機器が拒否する(-222)ので空きchを経由する。"""
    applied = driver.configure_bode_plot(input_channel="CH2", output_channel="CH1")

    assert applied == {"input_channel": "CH2", "output_channel": "CH1"}
    state = driver.get_bode_plot()
    assert (state["input_channel"], state["output_channel"]) == ("CH2", "CH1")


def test_moving_input_onto_the_old_output(driver: ScopeDriver) -> None:
    applied = driver.configure_bode_plot(input_channel="CH2", output_channel="CH3")

    assert applied == {"input_channel": "CH2", "output_channel": "CH3"}


def test_fake_scope_refuses_the_same_channel(scope: FakeScope) -> None:
    scope.handle(":BODeplot:REF:IN CHAN2")

    assert scope.handle(":SYSTem:ERRor?").startswith(b"-222")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"gain_curve": False},  # 機器は受け付けるが、掃引中の設定変更は一律に拒否する
        {"phase_curve": False},
        {"amplitude_v": 10},  # 承認した掃引の信号を承認なしで変えさせない
        {"start_hz": 1000},
        {"output_channel": "CH3"},
        {"sweep_type": "linear"},
    ],
)
def test_settings_cannot_change_while_running(
    driver: ScopeDriver, scope: FakeScope, kwargs
) -> None:
    """掃引中の設定変更は送信前に拒否する(先に stop_bode_plot)。"""
    driver.start_bode_plot()
    scope.command_log.clear()

    with pytest.raises(ScopeError) as excinfo:
        driver.configure_bode_plot(**kwargs)

    assert excinfo.value.code == ErrorCode.INVALID_PARAMETER
    assert [c for c in scope.command_log if "?" not in c] == []


def test_failed_start_turns_the_bode_plot_off(
    driver: ScopeDriver, scope: FakeScope, monkeypatch
) -> None:
    """掃引を始められなければ有効にしたボード線図を無効へ戻す(AFG を掴んだままにしない)。"""
    write_checked = driver.session.write_checked

    def refuse(command: str) -> None:
        if command == ":BODeplot:RUNStop ON":
            raise ScopeError(ErrorCode.SCPI_ERROR, "refused", {})
        write_checked(command)

    monkeypatch.setattr(driver.session, "write_checked", refuse)

    with pytest.raises(ScopeError):
        driver.start_bode_plot()

    assert ":BODeplot:ENABle OFF" in scope.command_log
    assert driver.get_bode_plot()["enabled"] is False


def test_run_on_unsupported_profile_fails_before_confirmation(
    scope: FakeScope, control: ControlService
) -> None:
    driver = make_driver(scope, "rigol-generic")

    with pytest.raises(ScopeError) as excinfo:
        control.run_bode_plot(driver, 1)

    assert excinfo.value.code == ErrorCode.UNSUPPORTED_FEATURE
    assert scope.command_log == []


def test_token_is_bound_to_the_settings_it_approved(
    driver: ScopeDriver, control: ControlService, scope: FakeScope
) -> None:
    """承認の後に振幅などを変えるとトークンは使えない(enable_afg と同じ)。"""
    with pytest.raises(ScopeError) as excinfo:
        control.run_bode_plot(driver, 1)
    token = excinfo.value.detail["confirm_token"]
    control.configure_bode_plot(driver, amplitude_v=10)

    with pytest.raises(ScopeError):
        control.run_bode_plot(driver, 1, confirm_token=token)

    assert ":BODeplot:RUNStop ON" not in scope.command_log


def test_failed_stop_still_turns_the_bode_plot_off(
    driver: ScopeDriver, scope: FakeScope, monkeypatch
) -> None:
    driver.start_bode_plot()
    write_checked = driver.session.write_checked

    def refuse(command: str) -> None:
        if command == ":BODeplot:RUNStop OFF":
            raise ScopeError(ErrorCode.SCPI_ERROR, "refused", {})
        write_checked(command)

    monkeypatch.setattr(driver.session, "write_checked", refuse)

    with pytest.raises(ScopeError):
        driver.stop_bode_plot()

    assert ":BODeplot:ENABle OFF" in scope.command_log


def test_failed_read_back_after_start_stops_the_sweep(
    driver: ScopeDriver, control: ControlService, scope: FakeScope, monkeypatch
) -> None:
    """掃引を始めた後の読み戻しに失敗したら、止めて無効にしてから失敗を返す。"""
    with pytest.raises(ScopeError) as excinfo:
        control.run_bode_plot(driver, 1)
    token = excinfo.value.detail["confirm_token"]
    get_bode_plot = driver.get_bode_plot

    def flaky() -> dict:
        if scope.bode["running"]:
            raise ScopeError(ErrorCode.SCPI_ERROR, "no response", {})
        return get_bode_plot()

    monkeypatch.setattr(driver, "get_bode_plot", flaky)

    with pytest.raises(ScopeError):
        control.run_bode_plot(driver, 1, confirm_token=token)

    assert scope.bode["running"] is False
    assert scope.bode["enabled"] is False


@pytest.mark.parametrize("curve", ["GAINcurve", "PHASEcurve"])
@pytest.mark.parametrize(("value", "expected"), [("OFF", b"0"), ("ON", b"1")])
def test_fake_scope_accepts_curve_toggles_while_sweeping(
    scope: FakeScope, curve: str, value: str, expected: bytes
) -> None:
    """**実機実測**: ガイド3.5.10-11 と違い、掃引中でも曲線の表示は No error で切り替わり、
    掃引も止まらない(GAINcurve / PHASEcurve の OFF / ON の4通り)。"""
    scope.handle(":BODeplot:ENABle ON")
    scope.handle(":BODeplot:RUNStop ON")
    scope.handle(f":BODeplot:{curve}:ENABle {'ON' if value == 'OFF' else 'OFF'}")  # 逆の値から
    scope.handle(f":BODeplot:{curve}:ENABle {value}")

    assert scope.handle(":SYSTem:ERRor?").startswith(b"0,")
    assert scope.handle(f":BODeplot:{curve}:ENABle?") == expected
    assert scope.handle(":BODeplot:RUNStop?") == b"1"  # 掃引は止まらない(実機実測)
