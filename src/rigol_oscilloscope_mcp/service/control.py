"""設定変更・Acquisition操作(tools.md 3章・4章)。

Safety Layer(confirmトークン・監査ログ)とドライバの結合点。本層の責務は3つ:

- **未指定は変更しない**: `None` の項目にはコマンドを1件も送らない(送信コストと
  「知らないうちに変わっていた」事故の双方を避ける)
- **requested / applied 両値返却**(Requirements.md 7.3): 機器がスナップしても
  要求値は書き換えず、read-backで得た適用値を併せて返す
- **承認と記録**(Requirements.md 6.2 / 7.6): 昇格操作は confirmトークン無しで
  機器へ**1コマンドも送らない**。書き込みは Before / Action / After を監査する

操作クラスの静的分類は safety.classes、引数依存の昇格(impedance="50")は本層の
責務(safety/classes.py の注記どおり)。
"""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime, timedelta, timezone
from collections.abc import Callable
from dataclasses import asdict

from ..driver.scope import STOPPED_TRIGGER_STATUS, ScopeDriver
from ..errors import ErrorCode, ScopeError
from ..safety import AuditLogger, AuditScope, ConfirmTokenStore, token_digest
from .state import get_channel_dict, get_state, get_timebase_dict, get_trigger_dict

#: RESTRICTED_WRITE へ昇格させる入力インピーダンス(tools.md 3章)
RESTRICTED_IMPEDANCE = "50"

#: 取り込み完了待ち(`wait_s`)の上限と、`:TRIGger:STATus?` のポーリング間隔。
#: **`*OPC?` は使えない** — 実機実測でトリガ待ち(WAIT)のままでも即 `1` を返す
#: (issue #53)。完了は STOP の観測でしか分からない
MAX_WAIT_S = 60.0
_WAIT_POLL_S = 0.1

#: autoset 実行後、返却に必ず添える注記(tools.md 4章)
AUTOSET_NOTE = "Auto Setup was executed. The settings have been changed substantially."

#: autoset 実行後に返す状態のセクション
AUTOSET_SECTIONS = ["channels", "timebase", "trigger"]

_50OHM_RISK = (
    "The 50 ohm input has a low voltage rating; an excessive input "
    "(high voltage or large amplitude) will damage the device. "
    "Confirm the signal source output level and what is connected "
    "with the human user."
)

_AUTOSET_DESCRIPTION = "Run Auto Setup (autoscale)"
_AUTOSET_RISK = (
    "The current settings will be changed substantially. "
    "Vertical scale, timebase and trigger are auto-adjusted, and the previous "
    "settings are lost."
)

_RESTORE_SETUP_DESCRIPTION = "Restore the instrument setup from a saved file"
_RESTORE_SETUP_RISK = (
    "All current settings (channels, timebase, trigger, measurements, decode, "
    "etc.) are replaced by the ones in the file, and the current settings are "
    "lost unless they were saved first with save_setup."
)
_SET_CLOCK_DESCRIPTION = "Set the instrument clock"
_SET_CLOCK_RISK = (
    "The date and time of the instrument change. They are stamped on screenshots "
    "and files saved on the instrument, and the previous setting is not kept."
)
_UTC_OFFSET_RE = re.compile(r"([+-])(\d{2}):(\d{2})")
_WALL_CLOCK_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")

_BODE_DESCRIPTION = (
    "Run a bode plot: the built-in generator sweeps a {amplitude_v:g} V sine from "
    "{start_hz:g} Hz to {stop_hz:g} Hz (input {input_channel}, output {output_channel})"
)
_BODE_RISK = (
    "The built-in signal generator drives a swept sine into whatever is connected to "
    "the AFG output. The scope also changes the vertical scale and coupling of the "
    "input/output channels, the timebase and the memory depth, and turns the AFG "
    "outputs off. Save the setup first (save_setup) to bring the settings back with "
    "restore_setup; the AFG outputs are not restored by it."
)
_BODE_RUN_NOTE = (
    "The sweep is running (it takes a while: about 1.5 s per point). The gain and "
    "phase curves are only drawn on the screen; check them with capture_screenshot, "
    "and call stop_bode_plot when done. The bode plot owns the acquisition while it "
    "sweeps: do not call run / stop / single / force_trigger until then."
)
_BODE_STOP_NOTE = (
    "The bode plot is off. The scope left the channel scales/coupling, timebase and "
    "memory depth as the bode plot set them, and the AFG outputs are off; use "
    "restore_setup with a setup saved before, and enable_afg if outputs are needed."
)

_RESTORE_SETUP_NOTE = (
    "The setup was restored. Settings have been replaced; read them back with "
    "get_state before relying on them."
)

_AFG_OUTPUT_DESCRIPTION = (
    "Turn on AFG channel {n} output (inject a real signal into whatever is "
    "connected)"
)
_AFG_OUTPUT_RISK = (
    "Turning the generator output on drives a real signal into whatever is "
    "physically connected to the AFG output right now. Ask the human user to "
    "confirm the physical setup first: what is connected to the generator "
    "output, and is it safe to drive? Do not enable the output into a live or "
    "powered circuit unless the user has explicitly confirmed it is safe. The "
    "configured waveform, frequency, amplitude and offset are applied the "
    "moment the output turns on — read them back with get_afg_state and show "
    "them to the user before asking for confirmation."
)


def _invalid(message: str, detail: dict) -> ScopeError:
    return ScopeError(ErrorCode.INVALID_PARAMETER, message, detail)


def _specified(values: dict, actions: tuple[str, ...] = ()) -> dict:
    """`None` でない項目だけを、宣言順のまま取り出す。

    `actions` に挙げたキーは**一発動作**(`threshold_default` / `statistics_reset`
    / `settings` 等)で、`False` や空のリスト・辞書には意味が無い。それらを
    「変更する項目を指定した」と数えると、1コマンドも送らないまま成功が返り
    呼び出し側が「適用された」と誤解する。
    """
    return {
        key: value
        for key, value in values.items()
        if value is not None and (key not in actions or value)
    }


#: `get_math_config` の返却のうち、設定ではなく測定結果として毎回変わりうるキー。
#: `changed` の判定から除く(監査ログには完全なスナップショットを残す)。
_MATH_DYNAMIC_KEYS = ("peaks", "peak_warnings")


def _math_settings(state: dict) -> dict:
    """MATH状態から設定項目だけを取り出す(ピーク表などの動的値を除く)。"""
    return {key: value for key, value in state.items() if key not in _MATH_DYNAMIC_KEYS}


#: TRACkモードのカーソルは**Y位置が波形に追従して機器側で動く**。設定として
#: 指定していなくても読むたびに変わるため、`changed` の判定から除く
#: (MANualのY位置は利用者が決める設定値なので除かない)。
_CURSOR_TRACKED_KEYS = ("ay", "by")


def _cursor_settings(state: dict) -> dict:
    """カーソル状態から設定項目だけを取り出す(TRACkの追従Y位置を除く)。"""
    if state.get("mode") != "track":
        return state
    return {
        key: value for key, value in state.items() if key not in _CURSOR_TRACKED_KEYS
    }


def _validate_wait(wait_s: object) -> None:
    """`wait_s` は 0 < wait_s <= MAX_WAIT_S の数値(送信前に検証する)。"""
    if wait_s is None:
        return
    if (
        isinstance(wait_s, bool)
        or not isinstance(wait_s, (int, float))
        or not 0 < wait_s <= MAX_WAIT_S
    ):
        raise _invalid(
            f"wait_s must be a number greater than 0 and at most {MAX_WAIT_S:g}: {wait_s!r}",
            {"wait_s": wait_s, "max": MAX_WAIT_S},
        )


def _is_restricted_impedance(impedance: str | None) -> bool:
    """`"50"` のみ昇格対象。表記ゆれ(前後空白)は吸収する。"""
    return isinstance(impedance, str) and impedance.strip() == RESTRICTED_IMPEDANCE


class ControlService:
    """設定変更とAcquisition操作を、承認・監査つきで実行する。

    ドライバは呼び出しごとに受け取る(接続の生存管理は ConnectionManager の責務)。
    `generation` は接続世代で、トークン発行後に接続が切り替わった場合に
    確認を無効化するために使う(Requirements.md 6.2)。
    """

    def __init__(
        self,
        confirm_store: ConfirmTokenStore,
        audit: AuditLogger,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._confirm = confirm_store
        self._audit = audit
        # 取り込み完了待ち(wait_s)のポーリング間に眠る関数。サーバーは機器ロックを
        # 眠る間だけ手放す版を渡す(待機中に stop / force_trigger を割り込ませるため)
        self._sleep = sleep
        # ホストの現在時刻(タイムゾーンつき)。テストで差し替える
        self._now: Callable[[], datetime] = lambda: datetime.now().astimezone()
        # 時刻を秒の境目に合わせる待ち。**ロックを手放さない**(テストで差し替える)
        self._clock_sleep: Callable[[float], None] = time.sleep
        # 取り込み操作(run / stop / single / force_trigger / autoset)の通し番号。
        # 待機中にロックを手放している間に別の操作が入ったかを見分ける
        self._acquisition_epoch = 0

    # -- 設定変更 ---------------------------------------------------------

    def configure_channel(
        self,
        driver: ScopeDriver,
        generation: int,
        channel: str,
        *,
        enabled: bool | None = None,
        scale_v_per_div: float | None = None,
        offset_v: float | None = None,
        coupling: str | None = None,
        probe_ratio: float | None = None,
        bandwidth_limit: bool | None = None,
        impedance: str | None = None,
        confirm_token: str | None = None,
        **extras: object,
    ) -> dict:
        """垂直軸を設定する。未指定(None)の項目は変更しない。

        `extras` はチャンネルの追加属性(反転・単位・ラベル等。issue #67)。基本項目の
        後に `configure_channel_extras` でまとめて送る。

        `impedance="50"` のみ RESTRICTED_WRITE へ昇格し、confirmトークンを要求する。
        """
        requested = _specified(
            {
                "enabled": enabled,
                "scale_v_per_div": scale_v_per_div,
                "offset_v": offset_v,
                "coupling": coupling,
                "probe_ratio": probe_ratio,
                "bandwidth_limit": bandwidth_limit,
                "impedance": impedance,
                **extras,
            }
        )
        if not requested:
            raise _invalid(
                "No item to change was specified "
                "(specify at least one of enabled / scale_v_per_div / offset_v / "
                "coupling / probe_ratio / bandwidth_limit / impedance or an extra "
                "attribute)",
                {"channel": channel},
            )

        args = {"channel": channel, **requested}
        if _is_restricted_impedance(impedance):
            self._require_confirmation(
                "configure_channel",
                args,
                generation,
                confirm_token,
                description=f"Change the input impedance of {channel} to 50 ohm",
                risk=_50OHM_RISK,
            )

        # 適用順は setter の宣言順(requested の順)。1項目でも失敗したら中断する。
        setters: dict[str, Callable[[object], object]] = {
            "enabled": lambda v: driver.set_channel_enabled(channel, bool(v)),
            "scale_v_per_div": lambda v: driver.set_channel_scale(channel, float(v)),
            "offset_v": lambda v: driver.set_channel_offset(channel, float(v)),
            "coupling": lambda v: driver.set_channel_coupling(channel, str(v)),
            "probe_ratio": lambda v: driver.set_channel_probe_ratio(channel, float(v)),
            "bandwidth_limit": lambda v: driver.set_channel_bwlimit(channel, bool(v)),
            "impedance": lambda v: driver.set_channel_impedance(channel, str(v)),
        }

        extra_values = {key: value for key, value in requested.items() if key not in setters}
        if extra_values:
            # 追加項目は基本項目を書く**前に**検証する(不正なら1コマンドも書かない)
            driver.plan_channel_extras(channel, **extra_values)
        with self._audited("configure_channel", args) as record:
            before = self._channel_snapshot(driver, channel, extra_values)
            record.before(before)
            applied = {
                key: setters[key](value)
                for key, value in requested.items()
                if key in setters
            }
            if extra_values:
                applied.update(driver.configure_channel_extras(channel, **extra_values))
            after = self._channel_snapshot(driver, channel, extra_values)
            record.after(after)

        return {
            "channel": after["channel"],
            "requested": requested,
            "applied": applied,
            "changed": before != after,
        }

    @staticmethod
    def _timebase_snapshot(driver: ScopeDriver, requested: dict) -> dict:
        """基本状態。拡張項目やモードを変える呼び出しでは拡張項目も含める。"""
        state = get_timebase_dict(driver)
        if any(key not in ("scale_s_per_div", "position_s") for key in requested):
            state.update(driver.get_timebase_extras())
        return state

    @staticmethod
    def _channel_snapshot(driver: ScopeDriver, channel: str, extras: dict) -> dict:
        """基本状態。追加属性を変える呼び出しでは追加属性も含める(changed 判定用)。"""
        state = get_channel_dict(driver, channel)
        if extras:
            state.update(driver.get_channel_extras(channel))
        return state

    def configure_timebase(
        self,
        driver: ScopeDriver,
        *,
        scale_s_per_div: float | None = None,
        position_s: float | None = None,
        mode: str | None = None,
        **extras: object,
    ) -> dict:
        """水平軸を設定する(SAFE_WRITE)。未指定の項目は変更しない。

        `mode`(MAIN / ROLL)は**スケールより前**に送る(ROLL は時間軸を 50ms/div に
        書き換えるので、後に送ると同じ呼び出しのスケールが上書きされる。実機実測)。
        `extras` は遅延掃引・水平基準などの拡張項目(issue #68)。基本項目の後に送る。
        """
        requested = _specified(
            {
                "mode": mode,
                "scale_s_per_div": scale_s_per_div,
                "position_s": position_s,
                **extras,
            }
        )
        if not requested:
            raise _invalid(
                "No item to change was specified "
                "(specify at least one of scale_s_per_div / position_s / mode or an "
                "extra timebase setting)",
                {},
            )

        setters: dict[str, Callable[[object], object]] = {
            "mode": lambda v: driver.set_timebase_mode(str(v)),
            "scale_s_per_div": lambda v: driver.set_timebase_scale(float(v)),
            "position_s": lambda v: driver.set_timebase_position(float(v)),
        }
        extra_values = {key: value for key, value in requested.items() if key not in setters}
        # モードと拡張項目は、基本項目を書く**前に**検証する(不正なら1コマンドも書かない)
        if mode is not None:
            driver.check_timebase_mode(mode)
        if extra_values:
            driver.plan_timebase_extras(**extra_values)

        with self._audited("configure_timebase", requested) as record:
            before = self._timebase_snapshot(driver, requested)
            record.before(before)
            applied = {
                key: setters[key](value)
                for key, value in requested.items()
                if key in setters
            }
            if extra_values:
                applied.update(driver.configure_timebase_extras(**extra_values))
            after = self._timebase_snapshot(driver, requested)
            record.after(after)

        return {"requested": requested, "applied": applied, "changed": before != after}

    def configure_acquisition(
        self,
        driver: ScopeDriver,
        *,
        mode: str | None = None,
        averages: int | None = None,
        adc_bits: int | None = None,
        memory_depth: int | str | None = None,
    ) -> dict:
        """取得モードを設定する(SAFE_WRITE。issue #52 / #66)。未指定の項目は変更しない。"""
        requested = _specified(
            {
                "mode": mode,
                "averages": averages,
                "adc_bits": adc_bits,
                "memory_depth": memory_depth,
            }
        )
        if not requested:
            raise _invalid(
                "No item to change was specified "
                "(specify at least one of mode / averages / adc_bits / memory_depth)",
                {},
            )

        with self._audited("configure_acquisition", requested) as record:
            before = driver.get_acquisition_config()
            record.before(before)
            applied = driver.configure_acquisition(**requested)
            after = driver.get_acquisition_config()
            record.after(after)

        return {"requested": requested, "applied": applied, "changed": before != after}

    def configure_search(
        self,
        driver: ScopeDriver,
        *,
        enabled: bool | None = None,
        mode: str | None = None,
        settings: dict | None = None,
    ) -> dict:
        """イベント検索を設定する(SAFE_WRITE。issue #56)。未指定の項目は変更しない。

        検索は取り込み済みの波形に印を付けるだけで、取り込み条件にも出力にも
        触れない(`configure_measurement` と同じ扱い)。
        """
        requested = _specified(
            {"enabled": enabled, "mode": mode, "settings": settings}, actions=("settings",)
        )
        if not requested:
            raise _invalid(
                "No item to change was specified "
                "(specify at least one of enabled / mode / settings)",
                {},
            )

        with self._audited("configure_search", requested) as record:
            before = driver.get_search_config()
            record.before(before)
            applied = driver.configure_search(enabled=enabled, mode=mode, settings=settings)
            after = driver.get_search_config()
            record.after(after)

        return {
            "requested": requested,
            "applied": applied,
            "changed": before != after,
            "search": after,
        }

    def configure_mask(
        self,
        driver: ScopeDriver,
        *,
        enabled: bool | None = None,
        source: str | None = None,
        x_margin: float | None = None,
        y_margin: float | None = None,
        create: bool | None = None,
        reset: bool | None = None,
        running: bool | None = None,
    ) -> dict:
        """Pass/Fail(マスク)試験の設定と操作(SAFE_WRITE。issue #57)。"""
        values = {
            "enabled": enabled,
            "source": source,
            "x_margin": x_margin,
            "y_margin": y_margin,
            "create": create,
            "reset": reset,
            "running": running,
        }
        requested = _specified(values, actions=("create", "reset"))
        if not requested:
            raise _invalid(
                "No item to change was specified (specify at least one of enabled / "
                "source / x_margin / y_margin / create / reset / running)",
                {},
            )

        with self._audited("configure_mask", requested) as record:
            before = driver.get_mask_result()
            record.before(before)
            applied = driver.configure_mask(**values)
            after = driver.get_mask_result()
            record.after(after)

        return {"requested": requested, "applied": applied, "mask": after}

    def configure_autoset(
        self,
        driver: ScopeDriver,
        *,
        peak_priority: bool | None = None,
        enabled_channels_only: bool | None = None,
        overlay: bool | None = None,
        keep_coupling: bool | None = None,
    ) -> dict:
        """オートセットの挙動設定(SAFE_WRITE。issue #70)。autoset は実行しない。"""
        requested = _specified(
            {
                "peak_priority": peak_priority,
                "enabled_channels_only": enabled_channels_only,
                "overlay": overlay,
                "keep_coupling": keep_coupling,
            }
        )
        if not requested:
            raise _invalid(
                "No item to change was specified (specify at least one of "
                "peak_priority / enabled_channels_only / overlay / keep_coupling)",
                {},
            )
        with self._audited("configure_autoset", requested) as record:
            before = driver.get_autoset_options()
            record.before(before)
            applied = driver.configure_autoset_options(**requested)
            after = driver.get_autoset_options()
            record.after(after)
        return {"requested": requested, "applied": applied, "changed": before != after}

    def configure_display(
        self,
        driver: ScopeDriver,
        *,
        clear: bool = False,
        **settings: object,
    ) -> dict:
        """表示の設定(SAFE_WRITE。issue #101)。未指定の項目は変更しない。

        `clear=True` は設定の後に画面の波形を消す(残光を溜め直したいとき)。
        """
        requested = _specified(settings)
        if not requested and not clear:
            raise _invalid(
                "No item to change was specified (specify a display setting or clear=true)",
                {},
            )
        driver.check_display(**requested)  # 不正な値は機器を読む前に拒否する
        with self._audited("configure_display", {**requested, "clear": clear}) as record:
            before = driver.get_display()
            record.before(before)
            applied = driver.configure_display(**requested) if requested else {}
            if clear:
                driver.clear_display()
            after = driver.get_display()
            record.after(after)
        return {"requested": requested, "applied": applied, "cleared": clear, "changed": before != after}

    def configure_beeper(self, driver: ScopeDriver, enabled: bool) -> dict:
        """ブザーの ON / OFF(SAFE_WRITE。issue #104)。"""
        if not isinstance(enabled, bool):  # 機器を読む前に拒否する
            raise _invalid(f"enabled must be true or false: {enabled!r}", {"enabled": enabled})
        with self._audited("configure_beeper", {"enabled": enabled}) as record:
            before = driver.get_beeper()
            record.before({"enabled": before})
            applied = driver.set_beeper(enabled)
            record.after({"enabled": applied})
        return {"requested": {"enabled": enabled}, "applied": {"enabled": applied}, "changed": before != applied}

    def configure_bode_plot(self, driver: ScopeDriver, **settings: object) -> dict:
        """ボード線図の設定(SAFE_WRITE。issue #102)。実行はしない。"""
        requested = _specified(settings)
        if not requested:
            raise _invalid("No item to change was specified", {})
        with self._audited("configure_bode_plot", requested) as record:
            applied = driver.configure_bode_plot(**requested)
            record.after(applied)
        return {"requested": requested, "applied": applied}

    def run_bode_plot(
        self, driver: ScopeDriver, generation: int, confirm_token: str | None = None
    ) -> dict:
        """ボード線図を実行する(DANGEROUS_WRITE。AFG から信号が出る)。承認を要求する。"""
        # トークンは発行時の設定に束縛する: 承認の後に振幅などを変えるとトークンは
        # 使えない(enable_afg と同じ。承認後の振幅吊り上げの防止)
        settings = driver.get_bode_plot()
        self._require_confirmation(
            "run_bode_plot", {"settings": settings}, generation, confirm_token,
            description=_BODE_DESCRIPTION.format(**settings), risk=_BODE_RISK,
        )
        with self._audited("run_bode_plot", {}) as record:
            self._acquisition_epoch += 1  # 取り込みの設定も変わる
            driver.start_bode_plot()
            try:
                state = driver.get_bode_plot()
            except ScopeError:
                # 掃引が動いているか分からないまま失敗を返さない: 止めてから返す
                try:
                    driver.stop_bode_plot()
                except ScopeError:
                    pass  # 元の失敗を返す
                raise
            record.after(state)
        return {"result": "ok", "bode_plot": state, "note": _BODE_RUN_NOTE}

    def stop_bode_plot(self, driver: ScopeDriver) -> dict:
        """ボード線図を止めて無効にする(SAFE_WRITE)。"""
        with self._audited("stop_bode_plot", {}) as record:
            driver.stop_bode_plot()
            state = driver.get_bode_plot()
            record.after(state)
        return {"result": "ok", "bode_plot": state, "note": _BODE_STOP_NOTE}

    def configure_recording(
        self,
        driver: ScopeDriver,
        *,
        enabled: bool | None = None,
        frames: int | str | None = None,
        interval_s: float | None = None,
        completion_beep: bool | None = None,
    ) -> dict:
        """録画の設定(SAFE_WRITE。issue #97)。未指定の項目は変更しない。"""
        requested = _specified(
            {"enabled": enabled, "frames": frames, "interval_s": interval_s, "completion_beep": completion_beep}
        )
        if not requested:
            raise _invalid(
                "No item to change was specified (specify at least one of enabled / "
                "frames / interval_s / completion_beep)",
                {},
            )
        with self._audited("configure_recording", requested) as record:
            before = driver.get_recording()
            record.before(before)
            applied = driver.configure_recording(**requested)
            after = driver.get_recording()
            record.after(after)
        result = {"requested": requested, "applied": applied, "changed": before != after}
        if enabled and before["recorded_frames"] and not after["recorded_frames"]:
            result["warning"] = (
                f"enabling recording discarded the {before['recorded_frames']} frames "
                "recorded before"
            )
        return result

    def record(self, driver: ScopeDriver, action: str, wait_s: float | None = None) -> dict:
        """録画を始める / 止める(SAFE_WRITE。issue #97)。

        `wait_s` を渡すと、録り終える(録画が止まる)まで最大その秒数だけ待つ。
        待つあいだは `_sleep`(サーバーではロックを外す)。別の取り込み操作が
        割り込んだら待つのをやめる(`_acquisition` と同じ)。
        """
        if action not in ("start", "stop"):
            raise _invalid(
                f"action must be 'start' or 'stop': {action!r}",
                {"action": action, "allowed": ["start", "stop"]},
            )
        _validate_wait(wait_s)
        requested: dict = {"action": action, **({} if wait_s is None else {"wait_s": wait_s})}
        with self._audited("record", requested) as audit:
            if action == "stop":
                driver.stop_recording()
                # 待っている record(start) に「途中で止められた」と分かるようにする
                self._acquisition_epoch += 1
                state = driver.get_recording()
                audit.after(state)
                return {"result": "ok", "recording": state}
            driver.start_recording()
            self._acquisition_epoch += 1
            mine = self._acquisition_epoch
            interrupted = False
            active = driver.recording_active()
            if wait_s is not None:
                deadline = time.monotonic() + wait_s
                while active:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._sleep(min(_WAIT_POLL_S, remaining))
                    if self._acquisition_epoch != mine:
                        interrupted = True
                        break
                    active = driver.recording_active()
            state = driver.get_recording()
            audit.after(state)
        result: dict = {"result": "ok", "recording": state}
        if wait_s is not None:
            # 録画が止まっただけでなく、設定したフレーム数を録り終えていること
            result["completed"] = (
                not state["recording"]
                and state["recorded_frames"] >= state["frames"]
                and not interrupted
            )
            result["interrupted"] = interrupted
        return result

    def select_recorded_frame(self, driver: ScopeDriver, frame: int) -> dict:
        """再生するフレームを選ぶ(SAFE_WRITE。issue #97)。表示とデータの読み出し先が
        変わるだけで、録ったフレームは変わらない。"""
        with self._audited("select_recorded_frame", {"frame": frame}) as audit:
            selected = driver.select_recorded_frame(frame)
            audit.after(selected)
        return selected

    def configure_logic_analyzer(
        self,
        driver: ScopeDriver,
        *,
        enabled: bool | None = None,
        pods: dict | None = None,
        channels: dict | None = None,
        active: str | None = None,
        autosort: str | None = None,
        size: str | None = None,
    ) -> dict:
        """ロジックアナライザを設定する(SAFE_WRITE。issue #86)。未指定の項目は変更しない。"""
        requested = _specified(
            {
                "enabled": enabled,
                "pods": pods or None,
                "channels": channels or None,
                "active": active,
                "autosort": autosort,
                "size": size,
            }
        )
        if not requested:
            raise _invalid(
                "No item to change was specified (specify at least one of enabled / "
                "pods / channels / active / autosort / size)",
                {},
            )
        with self._audited("configure_logic_analyzer", requested) as record:
            before = driver.get_logic_analyzer()
            record.before(before)
            applied = driver.configure_logic_analyzer(**requested)
            after = driver.get_logic_analyzer()
            record.after(after)
        return {"requested": requested, "applied": applied, "changed": before != after}

    def configure_trigger(
        self,
        driver: ScopeDriver,
        *,
        type: str | None = None,
        source: str | None = None,
        level_v: float | None = None,
        slope: str | None = None,
        sweep_mode: str | None = None,
        holdoff_s: float | None = None,
        settings: dict | None = None,
        coupling: str | None = None,
        noise_reject: bool | None = None,
    ) -> dict:
        """トリガを設定する(SAFE_WRITE)。未指定の項目は変更しない。

        `type` 省略時はドライバが `:TRIGger:MODE?` を読み、**今の種別のサブツリー**
        へ書く。`applied` はドライバの返り値をそのまま透過する(種別ごとに項目が
        違うため、`TriggerState` のフィールドから引き直すことはできない)。
        """
        requested = _specified(
            {
                "type": type,
                "source": source,
                "level_v": level_v,
                "slope": slope,
                "sweep_mode": sweep_mode,
                "holdoff_s": holdoff_s,
                "coupling": coupling,
                "noise_reject": noise_reject,
                "settings": settings,
            },
            actions=("settings",),
        )
        if not requested:
            raise _invalid(
                "No item to change was specified (specify at least one of "
                "type / source / level_v / slope / sweep_mode / holdoff_s / coupling / "
                "noise_reject / settings)",
                {},
            )

        with self._audited("configure_trigger", requested) as record:
            before = get_trigger_dict(driver)
            record.before(before)
            applied = driver.configure_trigger(
                type=type,
                source=source,
                level_v=level_v,
                slope=slope,
                sweep_mode=sweep_mode,
                holdoff_s=holdoff_s,
                settings=settings,
                coupling=coupling,
                noise_reject=noise_reject,
            )
            after = get_trigger_dict(driver)
            record.after(after)

        return {
            "requested": requested,
            "applied": applied,
            "changed": before != after,
            "trigger": after,
        }

    def configure_decode(
        self,
        driver: ScopeDriver,
        bus: int,
        protocol: str,
        *,
        enabled: bool | None = None,
        event_table: bool | None = None,
        data_format: str | None = None,
        settings: dict | None = None,
    ) -> dict:
        """シリアルデコードを設定する(SAFE_WRITE)。未指定の項目は変更しない。

        表示・解析層のみを変える完全に可逆な操作なので承認は要求しない。
        引数依存の昇格も無い(デコード設定は取り込み設定も出力も変えない)。
        """
        requested = _specified(
            {
                "enabled": enabled,
                "event_table": event_table,
                "data_format": data_format,
                "settings": settings,
            }
        )
        args = {"bus": bus, "protocol": protocol, **requested}

        # CAN-FD の項目を変えるときだけ FD 項目も読み比べる(オプションの照会が要る)
        include_can_fd = isinstance(settings, dict) and any(
            key.startswith("fd_") for key in settings
        )
        with self._audited("configure_decode", args) as record:
            # ビット別ソースまで見ないと `changed` が取りこぼす(走査は書き込みを伴う)
            before = driver.get_decode_config(
                bus, include_bit_sources=True, include_can_fd=include_can_fd
            )
            record.before(before)
            applied = driver.configure_decode(
                bus,
                protocol,
                enabled=enabled,
                event_table=event_table,
                data_format=data_format,
                settings=settings,
            )
            after = driver.get_decode_config(
                bus, include_bit_sources=True, include_can_fd=include_can_fd
            )
            record.after(after)

        return {
            "bus": after["bus"],
            "requested": requested,
            "applied": applied,
            "changed": before != after,
        }

    def configure_afg(
        self,
        driver: ScopeDriver,
        channel: int = 1,
        *,
        waveform: str | None = None,
        frequency_hz: float | None = None,
        amplitude_vpp: float | None = None,
        offset_v: float | None = None,
        phase_deg: float | None = None,
        duty_percent: float | None = None,
        symmetry_percent: float | None = None,
        impedance: str | None = None,
        arb_file: str | None = None,
        modulation: dict | None = None,
    ) -> dict:
        """信号発生器を設定する(SAFE_WRITE)。未指定の項目は変更しない。

        **出力状態には一切触れない**ため、この操作だけで信号が外へ出ることはない
        (出力のON/OFFは承認フロー付きの別Toolの責務)。したがって引数依存の昇格も
        承認要求も無い。`arb_file` は機器内蔵ストレージの既存ARBファイルを選択する
        だけで、ファイルの作成・転送・削除は行わない(docs/Requirements.md 3.4)。
        """
        requested = _specified(
            {
                "waveform": waveform,
                "frequency_hz": frequency_hz,
                "amplitude_vpp": amplitude_vpp,
                "offset_v": offset_v,
                "phase_deg": phase_deg,
                "duty_percent": duty_percent,
                "symmetry_percent": symmetry_percent,
                "impedance": impedance,
                "arb_file": arb_file,
                "modulation": modulation,
            }
        )
        if not requested:
            raise _invalid(
                "No item to change was specified "
                "(specify at least one of waveform / frequency_hz / amplitude_vpp / "
                "offset_v / phase_deg / duty_percent / symmetry_percent / "
                "impedance / arb_file / modulation)",
                {"channel": channel},
            )

        args = {"channel": channel, **requested}
        with self._audited("configure_afg", args) as record:
            before = driver.get_afg_config(channel)
            record.before(before)
            applied = driver.configure_afg(channel, **requested)
            after = driver.get_afg_config(channel)
            record.after(after)

        return {
            "channel": after["channel"],
            "requested": requested,
            "applied": applied,
            "changed": before != after,
        }

    def enable_afg(
        self,
        driver: ScopeDriver,
        generation: int,
        channel: int = 1,
        confirm_token: str | None = None,
    ) -> dict:
        """信号発生の出力をONにする(DANGEROUS_WRITE)。

        **本Toolだけが実際に信号を外へ出す。** 接続先の被測定回路に何が繋がって
        いるかはサーバー側からは分からないため、承認は必須(トークンはチャンネル
        単位・単回・接続世代つき)。トークン無しでは機器へ**書き込みを1つも
        送らない**(現在設定の読み取りのみ行う)。

        トークンは発行時点のAFG設定スナップショットにも束縛する: 発行と消費の
        間に設定(振幅等)を変更すると引数ダイジェストが一致せず、トークンは
        無効になる(承認後の振幅吊り上げの防止)。
        """
        settings = driver.get_afg_config(channel)
        self._require_confirmation(
            "enable_afg",
            {"channel": channel, "settings": settings},
            generation,
            confirm_token,
            description=_AFG_OUTPUT_DESCRIPTION.format(n=channel),
            risk=_AFG_OUTPUT_RISK,
        )
        return self._set_afg_output(driver, "enable_afg", channel, True)

    def disable_afg(self, driver: ScopeDriver, channel: int = 1) -> dict:
        """信号発生の出力をOFFにする(SAFE_WRITE)。

        **承認は要求しない。** 出力停止は常に安全側への操作であり、緊急停止を
        確認フローでブロックしてはならない(tools.md 7章)。
        """
        return self._set_afg_output(driver, "disable_afg", channel, False)

    def _set_afg_output(
        self, driver: ScopeDriver, tool: str, channel: int, enabled: bool
    ) -> dict:
        """出力の切り替えを監査つきで実行し、切替後の全設定を返す。

        返却に設定一式を添えるのは、出力ONで実際に何が出ているか(波形・周波数・
        振幅・オフセット)を呼び出し側がそのまま利用者へ示せるようにするため。
        """
        with self._audited(tool, {"channel": channel}) as record:
            record.before(driver.get_afg_config(channel))
            driver.set_afg_output(channel, enabled)
            after = driver.get_afg_config(channel)
            record.after(after)

        return {"result": "ok", "channel": after["channel"], "state": after}

    def sync_afg_phase(self, driver: ScopeDriver, channel: int = 1) -> dict:
        """信号発生の両チャンネルの位相を同期する(SAFE_WRITE)。

        振幅・出力状態には一切触れない整列操作(プリセットの周波数・位相を
        再適用するだけ)なので承認は要求しない。**両チャンネルとも影響を受ける**
        操作のため監査の requested には `channel`(送信先の選択にすぎない)を
        含めない。read-back対象が存在しないwrite-onlyコマンドのため、
        run/stop・clear_measurementsと同型で `{"result": "ok"}` のみ返す。
        """
        with self._audited("sync_afg_phase", {}) as record:
            driver.sync_afg_phase(channel)
            record.after({})
        return {"result": "ok"}

    def configure_math(
        self,
        driver: ScopeDriver,
        channel: int = 1,
        *,
        display: bool | None = None,
        operator: str | None = None,
        source1: str | None = None,
        source2: str | None = None,
        lsource1: str | None = None,
        lsource2: str | None = None,
        scale: float | None = None,
        offset_v: float | None = None,
        invert: bool | None = None,
        fft: dict | None = None,
        # `filter` は組込み名と重なるが、Tool引数名(ガイドの :FILTer)を優先する
        filter: dict | None = None,
    ) -> dict:
        """MATH演算を設定する(SAFE_WRITE)。未指定の項目は変更しない。

        configure_decode と同じ根拠で承認は要求しない: 表示・解析層のみを変える
        完全に可逆な操作で、取り込み設定にも出力にも触れない。引数依存の昇格も無い。
        """
        items = {
            "display": display,
            "operator": operator,
            "source1": source1,
            "source2": source2,
            "lsource1": lsource1,
            "lsource2": lsource2,
            "scale": scale,
            "offset_v": offset_v,
            "invert": invert,
            "fft": fft,
            "filter": filter,
        }
        requested = _specified(items)
        if not requested:
            raise _invalid(
                "No item to change was specified "
                f"(specify at least one of {' / '.join(items)})",
                {"channel": channel},
            )

        args = {"channel": channel, **requested}
        with self._audited("configure_math", args) as record:
            before = driver.get_math_config(channel)
            record.before(before)
            applied = driver.configure_math(channel, **requested)
            after = driver.get_math_config(channel)
            record.after(after)

        return {
            "channel": after["channel"],
            "requested": requested,
            "applied": applied,
            "changed": _math_settings(before) != _math_settings(after),
        }

    # -- カーソル・計測器・ヒストグラム(Phase M2)-------------------------

    def configure_cursor(
        self,
        driver: ScopeDriver,
        *,
        mode: str | None = None,
        # `type` は組込み名と重なるが、Tool引数名(ガイドの :TYPE)を優先する
        type: str | None = None,
        source: str | None = None,
        source1: str | None = None,
        source2: str | None = None,
        ax: float | None = None,
        ay: float | None = None,
        bx: float | None = None,
        by: float | None = None,
    ) -> dict:
        """カーソル測定を設定する(SAFE_WRITE)。未指定の項目は変更しない。

        configure_math / configure_decode と同じ根拠で承認は要求しない: 画面の
        カーソルを動かすだけの完全に可逆な操作で、取り込み設定にも出力にも触れない。

        `changed` の判定はカーソルの**設定**だけで行う(読み値 —
        ΔX・ΔY等 — は get_cursor_measurement の責務で、常に動く)。
        """
        items = {
            "mode": mode,
            "type": type,
            "source": source,
            "source1": source1,
            "source2": source2,
            "ax": ax,
            "ay": ay,
            "bx": bx,
            "by": by,
        }
        requested = _specified(items)
        if not requested:
            raise _invalid(
                "No item to change was specified "
                f"(specify at least one of {' / '.join(items)})",
                {},
            )

        with self._audited("configure_cursor", requested) as record:
            before = driver.get_cursor_config()
            record.before(before)
            applied = driver.configure_cursor(**requested)
            after = driver.get_cursor_config()
            record.after(after)

        return {
            "mode": after["mode"],
            "requested": requested,
            "applied": applied,
            "changed": _cursor_settings(before) != _cursor_settings(after),
        }

    def configure_meter(
        self,
        driver: ScopeDriver,
        kind: str,
        *,
        enabled: bool | None = None,
        source: str | None = None,
        mode: str | None = None,
        digits: int | None = None,
        totalize_enabled: bool | None = None,
        clear_totalize: bool | None = None,
    ) -> dict:
        """周波数カウンタ / 電圧計を設定する(SAFE_WRITE)。未指定の項目は変更しない。

        承認を要求しない根拠は configure_cursor と同じ(測定表示のみ)。

        `clear_totalize` は設定ではなく総カウントの一発クリアなので、**設定を
        送り終えた後**に実行する(「モードを変えて数え直す」が1往復で済む)。
        カウンタ専用の統計なので、電圧計へ指定すれば送信前に拒否する。
        設定を1つも伴わないクリアだけの呼び出しも受け付ける。
        """
        items = {
            "enabled": enabled,
            "source": source,
            "mode": mode,
            "digits": digits,
            "totalize_enabled": totalize_enabled,
            "clear_totalize": clear_totalize,
        }
        requested = _specified(items)
        if not requested:
            raise _invalid(
                "No item to change was specified "
                f"(specify at least one of {' / '.join(items)})",
                {"kind": kind},
            )
        if clear_totalize is not None and kind != "counter":
            raise _invalid(
                "clear_totalize is only available for the counter meter "
                f"(kind is {kind!r}): the totalized count is a counter statistic",
                {"kind": kind},
            )

        settings = {
            key: value for key, value in requested.items() if key != "clear_totalize"
        }
        args = {"kind": kind, **requested}
        with self._audited("configure_meter", args) as record:
            before = driver.get_meter_config(kind)
            record.before(before)
            # 設定が空(クリアのみ)なら設定コマンドは1件も送らない
            applied = (
                driver.configure_meter(kind, **settings)
                if settings
                else {"kind": kind}
            )
            if clear_totalize:
                driver.clear_counter_totalize()
                applied["clear_totalize"] = True
            after = driver.get_meter_config(kind)
            record.after(after)

        return {
            "kind": after["kind"],
            "requested": requested,
            "applied": applied,
            "changed": before != after,
        }

    def configure_histogram(
        self,
        driver: ScopeDriver,
        *,
        enabled: bool | None = None,
        # `type` は組込み名と重なるが、Tool引数名(ガイドの :TYPE)を優先する
        type: str | None = None,
        source: str | None = None,
        height: int | None = None,
        left_s: float | None = None,
        right_s: float | None = None,
        bottom_v: float | None = None,
        top_v: float | None = None,
        reset: bool | None = None,
    ) -> dict:
        """ヒストグラムを設定する(SAFE_WRITE)。未指定の項目は変更しない。

        承認を要求しない根拠は configure_cursor と同じ(表示・解析層のみ)。

        `reset` は設定ではなく統計の一発リセットなので、**設定を送り終えた後**に
        実行する(「対象を変えて取り直す」が1往復で済む)。設定を1つも伴わない
        リセットだけの呼び出しも受け付ける。

        `changed` の判定はヒストグラムの**設定**だけで行う(統計はヒット数が
        増え続ける動的値で、get_histogram_result の責務)。
        """
        items = {
            "enabled": enabled,
            "type": type,
            "source": source,
            "height": height,
            "left_s": left_s,
            "right_s": right_s,
            "bottom_v": bottom_v,
            "top_v": top_v,
            "reset": reset,
        }
        # `reset` は一発動作なので False には意味が無い(送信ゼロの成功を防ぐ)
        requested = _specified(items, actions=("reset",))
        if not requested:
            raise _invalid(
                "No item to change was specified "
                f"(specify at least one of {' / '.join(items)})",
                {},
            )

        settings = {key: value for key, value in requested.items() if key != "reset"}
        with self._audited("configure_histogram", requested) as record:
            before = driver.get_histogram_config()
            record.before(before)
            # 設定が空(リセットのみ)なら設定コマンドは1件も送らない
            applied = driver.configure_histogram(**settings) if settings else {}
            if reset:
                driver.reset_histogram()
                applied["reset"] = True
            after = driver.get_histogram_config()
            record.after(after)

        return {
            "requested": requested,
            "applied": applied,
            "changed": before != after,
        }

    # -- 測定の前提設定(Phase M4)-----------------------------------------

    def configure_measurement(
        self,
        driver: ScopeDriver,
        *,
        source: str | None = None,
        threshold_source: str | None = None,
        threshold_type: str | None = None,
        threshold_max: float | None = None,
        threshold_mid: float | None = None,
        threshold_min: float | None = None,
        threshold_default: bool | None = None,
        area: str | None = None,
        region_ax_s: float | None = None,
        region_bx_s: float | None = None,
        region_linked: bool | None = None,
        amp_type: str | None = None,
        amp_top: str | None = None,
        amp_base: str | None = None,
        statistics_enabled: bool | None = None,
        statistics_count: int | None = None,
        statistics_reset: bool | None = None,
        statistics_items: list[str] | None = None,
        histogram_enabled: bool | None = None,
    ) -> dict:
        """測定の前提設定を変える(SAFE_WRITE)。未指定の項目は変更しない。

        承認を要求しない根拠は configure_histogram と同じ — 取り込み条件(垂直・
        水平・トリガ)にも出力にも触れず、測定値の**解釈のしかた**だけを変える。

        送信順はドライバの項目表が持つ(`threshold_default` が先頭、
        `statistics_reset` が末尾)。`changed` の判定は設定だけで行う。
        """
        items = {
            "source": source,
            "threshold_source": threshold_source,
            "threshold_type": threshold_type,
            "threshold_max": threshold_max,
            "threshold_mid": threshold_mid,
            "threshold_min": threshold_min,
            "threshold_default": threshold_default,
            "area": area,
            "region_ax_s": region_ax_s,
            "region_bx_s": region_bx_s,
            "region_linked": region_linked,
            "amp_type": amp_type,
            "amp_top": amp_top,
            "amp_base": amp_base,
            "statistics_enabled": statistics_enabled,
            "statistics_count": statistics_count,
            "statistics_reset": statistics_reset,
            "statistics_items": statistics_items,
            "histogram_enabled": histogram_enabled,
        }
        # `statistics_enabled` は**設定**なので False も有効。一発動作
        # (`threshold_default` / `statistics_reset`)と空の `statistics_items`
        # だけを「指定なし」として扱う
        requested = _specified(
            items,
            actions=("threshold_default", "statistics_reset", "statistics_items"),
        )
        if not requested:
            raise _invalid(
                "No item to change was specified "
                f"(specify at least one of {' / '.join(items)})",
                {},
            )

        with self._audited("configure_measurement", requested) as record:
            before = driver.get_measurement_config()
            record.before(before)
            applied = driver.configure_measurement(**items)
            after = driver.get_measurement_config()
            record.after(after)

        return {
            "requested": requested,
            "applied": applied,
            "changed": before != after,
        }

    # -- リファレンス波形(Phase M3)---------------------------------------

    def configure_reference(
        self,
        driver: ScopeDriver,
        ref: int = 1,
        *,
        source: str | None = None,
        scale: float | None = None,
        offset_v: float | None = None,
        color: str | None = None,
        label: str | None = None,
        label_display: bool | None = None,
        save: bool | None = None,
        reset: bool | None = None,
    ) -> dict:
        """リファレンス波形を設定する(SAFE_WRITE)。未指定の項目は変更しない。

        承認を要求しない根拠は configure_math / configure_cursor と同じ(表示・
        解析層のみで、取り込み設定にも出力にも触れない)。

        設定ではない一発動作が2つあり、送る位置が意味的に決まっている:

        - `reset`(`:REFerence:RESet`)は垂直スケール/位置を既定へ戻す**設定**
          なので、**設定より前**に送る(後に送ると同じ呼び出しの scale /
          offset_v を捨ててしまう)
        - `save`(`:REFerence:SAVE`)は「今の波形をこの枠へ焼く」操作なので、
          ソース選択を含む設定を送り終えた**最後**に送る。**不可逆**で、その枠に
          入っていた波形は戻せない(枠にデータがあるかを問い合わせる手段も無い)

        設定を1つも伴わない、動作だけの呼び出しも受け付ける。
        """
        items = {
            "source": source,
            "scale": scale,
            "offset_v": offset_v,
            "color": color,
            "label": label,
            "label_display": label_display,
            "save": save,
            "reset": reset,
        }
        actions = ("save", "reset")
        # 一発動作は True のときだけ意味を持つ(送信ゼロの成功を防ぐ)
        requested = _specified(items, actions=actions)
        if not requested:
            raise _invalid(
                "No item to change was specified "
                f"(specify at least one of {' / '.join(items)})",
                {"ref": ref},
            )

        settings = {
            key: value for key, value in requested.items() if key not in actions
        }
        args = {"ref": ref, **requested}
        with self._audited("configure_reference", args) as record:
            before = driver.get_reference_config(ref)
            record.before(before)
            if reset:
                driver.reset_reference(ref)
            # 設定が空(動作のみ)なら設定コマンドは1件も送らない
            applied = (
                driver.configure_reference(ref, **settings)
                if settings
                else {"ref": ref}
            )
            if reset:
                applied["reset"] = True
            if save:
                driver.save_reference(ref)
                applied["save"] = True
            after = driver.get_reference_config(ref)
            record.after(after)

        return {
            "ref": after["ref"],
            "requested": requested,
            "applied": applied,
            "changed": before != after,
        }

    # -- Acquisition ------------------------------------------------------

    def run(self, driver: ScopeDriver) -> dict:
        """波形取り込みを開始する。"""
        return self._acquisition(driver, "run", driver.run)

    def stop(self, driver: ScopeDriver) -> dict:
        """波形取り込みを停止する。"""
        return self._acquisition(driver, "stop", driver.stop)

    def single(self, driver: ScopeDriver, wait_s: float | None = None) -> dict:
        """シングルショット取り込みを行う。`wait_s` があれば完了(STOP)まで待つ。"""
        return self._acquisition(driver, "single", driver.single, wait_s)

    def force_trigger(self, driver: ScopeDriver, wait_s: float | None = None) -> dict:
        """強制トリガ(issue #53)。トリガ待ちのシングルを終わらせる用途。"""
        return self._acquisition(
            driver,
            "force_trigger",
            driver.force_trigger,
            wait_s,
            # 監査用の事前クエリより前にゲートする(未宣言機種は送信ゼロ)
            precheck=driver.force_trigger_command,
        )

    def clear_measurements(self, driver: ScopeDriver) -> dict:
        """Resultビューの全測定項目を消す(SAFE_WRITE。issue #16)。

        表示のみの変更で取得条件に触れず、再測定で完全に可逆。readbackの
        対象が存在しないため requested/applied は返さない(run/stopと同型)。
        """
        with self._audited("clear_measurements", {}) as record:
            driver.clear_measurements()
            record.after({})
        return {"result": "ok"}

    def _acquisition(
        self,
        driver: ScopeDriver,
        tool: str,
        action: Callable[[], None],
        wait_s: float | None = None,
        precheck: Callable[[], object] | None = None,
    ) -> dict:
        _validate_wait(wait_s)
        requested = {} if wait_s is None else {"wait_s": wait_s}
        with self._audited(tool, requested) as record:
            if precheck is not None:
                precheck()
            # before は監査記録専用。無効時は実機への1クエリ(≒30ms)を省く
            if self._audit.enabled:
                record.before({"trigger_status": driver.get_trigger_status()})
            action()
            self._acquisition_epoch += 1
            mine = self._acquisition_epoch
            interrupted = False
            status = driver.get_trigger_status()
            if wait_s is not None:
                deadline = time.monotonic() + wait_s
                while status != STOPPED_TRIGGER_STATUS:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    # 残り時間を超えて眠らない(短い wait_s を間隔で超過しない)
                    self._sleep(min(_WAIT_POLL_S, remaining))
                    status = driver.get_trigger_status()
                    # 眠っている間に別の取り込み操作が入った。以後の STOP は
                    # その操作の結果かもしれないので、待つのをやめて知らせる
                    if self._acquisition_epoch != mine:
                        interrupted = True
                        break
            record.after({"trigger_status": status})

        result: dict = {"result": "ok", "trigger_status": status}
        if wait_s is not None:
            # 割り込まれたら、観測した STOP は自分の取り込みの完了とは限らない
            result["completed"] = status == STOPPED_TRIGGER_STATUS and not interrupted
            result["interrupted"] = interrupted
        return result

    def autoset(
        self,
        driver: ScopeDriver,
        generation: int,
        confirm_token: str | None = None,
    ) -> dict:
        """Auto Setup(RESTRICTED_WRITE)。confirmトークンによる承認を要求する。

        利用者の設定を大きく上書きするため、返却には実行済みである旨の注記と
        実行後の主要設定を必ず添える(tools.md 4章)。
        """
        self._require_confirmation(
            "autoset",
            {},
            generation,
            confirm_token,
            description=_AUTOSET_DESCRIPTION,
            risk=_AUTOSET_RISK,
        )

        with self._audited("autoset", {}) as record:
            # 承認後・実行前に AUTO機能の可否を確かめる(issue #55)。承認前は
            # 1コマンドも送らない不変条件を保つため、ここで初めて読む
            if driver.autoset_available() is False:
                raise ScopeError(
                    ErrorCode.UNSUPPORTED_FEATURE,
                    "Auto Setup was not run: the AUTO function is disabled or "
                    "locked on the device. Ask the human user to enable and "
                    "unlock the AUTO function on the front panel first.",
                    {"autoset_available": False},
                )
            # before はチャンネル4本分(28クエリ)を避け、水平軸とトリガに絞る。
            # 記録専用なので、監査無効時はクエリごと省く
            if self._audit.enabled:
                record.before(
                    {
                        "timebase": get_timebase_dict(driver),
                        "trigger": get_trigger_dict(driver),
                    }
                )
            driver.autoset()
            self._acquisition_epoch += 1
            state = get_state(driver, AUTOSET_SECTIONS)
            record.after(
                {"timebase": state["timebase"], "trigger": state["trigger"]}
            )

        return {"result": "ok", "note": AUTOSET_NOTE, "state": state}

    def restore_setup(
        self,
        driver: ScopeDriver,
        generation: int,
        path: str,
        data: bytes,
        confirm_token: str | None = None,
    ) -> dict:
        """設定一式の復元(RESTRICTED_WRITE。issue #72)。承認を要求する。

        中身の検証(設定ファイルの識別子・サイズ)は承認より前に済ませる。承認前は
        機器へ1コマンドも送らない。
        """
        driver.check_setup(data)
        # 承認はファイルの**中身**に結びつける(承認後に差し替わったら通さない)
        digest = hashlib.sha256(bytes(data)).hexdigest()
        self._require_confirmation(
            "restore_setup",
            {"path": path, "sha256": digest},
            generation,
            confirm_token,
            description=_RESTORE_SETUP_DESCRIPTION,
            risk=_RESTORE_SETUP_RISK,
        )
        with self._audited("restore_setup", {"path": path, "size_bytes": len(data)}) as record:
            if self._audit.enabled:
                record.before({"timebase": get_timebase_dict(driver)})
            # 復元は取り込み条件も書き換える。待機中の single / force_trigger に
            # 割り込んだ操作として数える(失敗しても途中まで書き換わりうるので先に)
            self._acquisition_epoch += 1
            driver.restore_setup(data)
            timebase = get_timebase_dict(driver)
            record.after({"timebase": timebase})
        return {"result": "ok", "note": _RESTORE_SETUP_NOTE, "timebase": timebase}

    def set_device_clock(
        self,
        driver: ScopeDriver,
        generation: int,
        *,
        time: str | None = None,
        utc_offset: str | None = None,
        confirm_token: str | None = None,
    ) -> dict:
        """機器の時計を合わせる(RESTRICTED_WRITE。issue #10)。承認を要求する。

        機器の時計はタイムゾーンを持たない壁時計。`time` を渡せばその時刻、
        `utc_offset`(`+09:00` 形式)を渡せば UTC の今にその時差を足した時刻にする。
        どちらも省略すると、**機器の今のタイムゾーンを保ったまま**ホストの時計に
        合わせる(今のずれを15分単位に丸めて時差とみなす。時差に見えなければ指定を
        求める)。検証と推定は承認より前に済ませ、承認前は1コマンドも書かない。
        """
        from .clock import _TIMEZONE_SLACK_S, _TIMEZONE_STEP_S  # 時刻の確認と同じ規則

        driver.check_clock_writable()
        if time is not None and utc_offset is not None:
            raise _invalid("pass either time or utc_offset, not both", {"time": time, "utc_offset": utc_offset})
        target: datetime | None = None
        offset: timedelta | None = None
        if time is not None:
            # 書式は YYYY-MM-DDTHH:MM:SS だけ(機器は秒単位。秒未満や日付だけを黙って
            # 切り捨て・補わない)
            try:
                target = (
                    datetime.fromisoformat(time)
                    if isinstance(time, str) and _WALL_CLOCK_RE.fullmatch(time)
                    else None
                )
            except ValueError:
                target = None
            if target is None or target.tzinfo is not None or not 1900 <= target.year <= 2100:
                raise _invalid(
                    f"time must be a wall-clock time like 2026-01-31T12:00:00 (no timezone, "
                    f"years 1900-2100): {time!r}",
                    {"time": time},
                )
        elif utc_offset is not None:
            offset = _parse_utc_offset(utc_offset)
        else:
            device = driver.get_device_time()
            host = self._now()
            skew = (device - host.replace(tzinfo=None)).total_seconds() if device else 0.0
            # ずれは機器とホストの**相対**の時差 + 時計のずれ。15分単位に丸めた分を時差
            # とみなし(7.5分未満は時差なし = ただのずれ)、ホストの時差を足して絶対値にする
            steps = round(skew / _TIMEZONE_STEP_S)
            if steps and abs(skew - steps * _TIMEZONE_STEP_S) > _TIMEZONE_SLACK_S:
                raise _invalid(
                    f"the instrument clock is {skew:+.0f} s off the host and that does not "
                    "look like a timezone difference; pass utc_offset (e.g. \"+09:00\") or time",
                    {"time_skew_s": round(skew, 1)},
                )
            offset = (host.utcoffset() or timedelta(0)) + timedelta(seconds=steps * _TIMEZONE_STEP_S)
            if not timedelta(hours=-12) <= offset <= timedelta(hours=14):
                raise _invalid(
                    f"the inferred instrument timezone ({_format_utc_offset(offset)}) is out of "
                    "range; pass utc_offset (e.g. \"+09:00\") or time",
                    {"time_skew_s": round(skew, 1)},
                )
        offset_text = None if offset is None else _format_utc_offset(offset)
        self._require_confirmation(
            "set_device_clock",
            {"time": time, "utc_offset": offset_text},
            generation,
            confirm_token,
            description=_SET_CLOCK_DESCRIPTION,
            risk=_SET_CLOCK_RISK,
        )
        with self._audited("set_device_clock", {"time": time, "utc_offset": offset_text}) as record:
            record.before({"device_time": str(driver.get_device_time())})
            if target is None:
                # 承認後に計算する(承認を待つ間に時刻が進むため)。機器は秒単位でしか
                # 持てないので、ホストの時計が次の秒に変わる瞬間まで待ってその秒を書く
                # (実機実測: 秒未満を切り捨てて書くと1〜2秒遅れ、境目で書くと −0.1秒)
                host = self._now()
                # ロックを持ったまま待つ(最大1秒)。_sleep(サーバーではロックを手放す)
                # だと、待つ間に別の時刻設定が割り込み、古い target で上書きしてしまう
                self._clock_sleep(1.0 - host.microsecond / 1e6)
                aligned = host.replace(microsecond=0) + timedelta(seconds=1)
                target = (aligned.astimezone(timezone.utc) + offset).replace(tzinfo=None)
            target = target.replace(microsecond=0)
            written = driver.set_device_time(target)
            record.after({"device_time": written.isoformat()})
        result: dict = {
            "result": "ok",
            "requested": target.isoformat(),
            "applied": written.isoformat(),
            "utc_offset": offset_text,
        }
        if abs((written - target).total_seconds()) >= 2.0:
            result["warning"] = "the instrument clock read back differs from the requested time"
        return result

    # -- 承認(Requirements.md 6.2)---------------------------------------

    def _require_confirmation(
        self,
        tool: str,
        args: dict,
        generation: int,
        confirm_token: str | None,
        description: str,
        risk: str,
    ) -> None:
        """トークンが無ければ発行して中断し、あれば検証・消費する。

        中断する場合、機器へは1コマンドも送っていない。
        """
        if confirm_token is None:
            request = self._confirm.issue(tool, args, description, risk, generation)
            self._audit.record_confirm("issued", tool, token_digest(request.token))
            raise ScopeError(
                ErrorCode.USER_CONFIRMATION_REQUIRED,
                f"{description}. {risk}",
                {
                    "confirm_token": request.token,
                    "description": request.description,
                    "risk": request.risk,
                    "instruction": request.instruction,
                    "expires_in_s": request.expires_in_s,
                },
            )

        digest = token_digest(confirm_token)
        try:
            self._confirm.consume(confirm_token, tool, args, generation)
        except ScopeError:
            self._audit.record_confirm("rejected", tool, digest)
            raise
        self._audit.record_confirm("consumed", tool, digest)

    # -- 監査(Requirements.md 7.6)---------------------------------------

    def _audited(self, tool: str, requested: dict) -> AuditScope:
        """Before / Action / After を1行の監査記録にまとめるコンテキスト。"""
        return AuditScope(self._audit, tool, requested)


def _parse_utc_offset(text: str) -> timedelta:
    """`+09:00` 形式の時差(−12:00〜+14:00)。"""
    match = _UTC_OFFSET_RE.fullmatch(str(text).strip())
    if match is None:
        raise _invalid(f"utc_offset must look like +09:00 or -05:30: {text!r}", {"utc_offset": text})
    sign, hours, minutes = match.groups()
    value = timedelta(hours=int(hours), minutes=int(minutes)) * (1 if sign == "+" else -1)
    if int(minutes) >= 60 or not timedelta(hours=-12) <= value <= timedelta(hours=14):
        raise _invalid(f"utc_offset must be between -12:00 and +14:00: {text!r}", {"utc_offset": text})
    return value


def _format_utc_offset(value: timedelta) -> str:
    minutes = int(value.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    return f"{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"

