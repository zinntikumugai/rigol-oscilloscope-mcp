"""Muse CLI 用の Tool ディスパッチ(READ_ONLY + SAFE_WRITE Tool)。

MCP サーバー(server.py)の Tool 本体は service / driver 層への薄い委譲なので、
本モジュールは同じ委譲を CLI から呼べる形に写した対応表を持つ。MCP SDK には
依存しない(server.py の関数を import しない。設計: docs/muse-integration.md)。

対応範囲は段階的に広げる:
- PR-1: READ_ONLY Tool
- PR-2(本モジュール): SAFE_WRITE Tool を追加。書き込みは MCP と同じ
  ControlService を通すため、範囲検証・requested/applied の read-back・
  監査は共通層の実装がそのまま効く
- RESTRICTED / DANGEROUS Tool は PR-3(承認フラグ)までは未対応とし、
  `call_tool` が INVALID_PARAMETER で明示する(黙って成功扱いにしない)。
  `raw_scpi` は CLI では恒久的に無効で、dispatch 表に載せない。
  引数依存の昇格(例: `configure_channel` の impedance="50" は
  RESTRICTED_WRITE へ昇格)も、SCPI を送る前にここで弾く
  対応漏れの検出は tests/test_cli_parity.py が担う
"""

from __future__ import annotations

import inspect
from dataclasses import asdict
from datetime import datetime
from typing import Any

from . import service
from .config import Config
from .errors import ErrorCode, ScopeError
from .safety import AuditLogger, ConfirmTokenStore, OperationClass, classify
from .service import ConnectionManager, ConnectionStatus, ControlService
from .service.control import _is_restricted_impedance


def profile_dict(name: str | None, confidence: str | None) -> dict | None:
    return None if name is None else {"name": name, "confidence": confidence}


def status_dict(status: ConnectionStatus) -> dict:
    """ConnectionStatus を返却用の JSON dict へ(server.py の _status_dict と同形)。"""
    from .service.connection import DISCONNECTED_MESSAGE

    data: dict[str, Any] = {
        "connected": status.connected,
        "address": status.address,
        "transport": status.transport,
        "port": status.port,
        "idn": asdict(status.idn) if status.idn is not None else None,
        "profile": profile_dict(status.profile_name, status.profile_confidence),
        "unsupported_vendor": status.unsupported_vendor,
    }
    if not status.connected:
        data["message"] = DISCONNECTED_MESSAGE
    return data


def check_escalation(tool: str, args: dict) -> None:
    """引数依存の操作クラス昇格を検査する(SCPI は送らない)。

    昇格する呼び方(現行では `configure_channel` の impedance="50" のみ)は
    RESTRICTED_WRITE として PR-3 の承認フラグ行きであり、SAFE_WRITE の
    dispatch では実行しない。判定は ControlService と同じ
    `_is_restricted_impedance` を使う(判定を二重に持ってずらさない)。
    """
    if tool == "configure_channel" and _is_restricted_impedance(args.get("impedance")):
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            "configure_channel with impedance='50' escalates to "
            "RESTRICTED_WRITE and is not available via the CLI yet "
            "(it needs the approval flow added in a later PR)",
            {"tool": tool, "escalated_to": OperationClass.RESTRICTED_WRITE},
        )


def validate_tool_args(session: CliSession, tool: str, args: dict) -> None:
    """dispatch 前の引数検査(SCPI は送らない)。

    引数名がメソッドのシグネチャに無いもの・昇格する呼び方を
    INVALID_PARAMETER で弾く。複合コマンド(setup)が「全項目を検証してから
    変更を始める」ためにも使う。値そのものの範囲検証は共通層
    (ControlService / driver)が実行時に担う。
    """
    method_name = DISPATCH.get(tool)
    if method_name is None:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"Tool not available via CLI: {tool!r} "
            "(unknown name, or not implemented in the CLI yet)",
            {"tool": tool},
        )
    params = inspect.signature(getattr(session, method_name)).parameters
    unknown = sorted(set(args) - set(params))
    if unknown:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"Invalid arguments for tool {tool!r}: unknown {unknown}",
            {"tool": tool, "unknown": unknown},
        )
    check_escalation(tool, args)


class CliSession:
    """1回の CLI 実行が保持する接続セッション。

    `manager` は接続の生存管理、`config` は保存先などの解決に使う。
    Tool 本体は `require_scope()` でドライバを得る(server.py と同じ規約)。
    """

    def __init__(self, config: Config, manager: ConnectionManager) -> None:
        self.config = config
        self.manager = manager
        self._control: ControlService | None = None

    @property
    def control(self) -> ControlService:
        """書き込み系 Tool の実行層(MCP の server.py と同じ ControlService)。

        confirm トークンの store は CLI プロセス寿命で使い捨てる(PR-3 の
        承認フラグ導入までは RESTRICTED 系を実行しないため、トークンが
        実際に使われることはない)。監査は config の向き先へ MCP と同じ
        JSONL に書く。
        """
        if self._control is None:
            self._control = ControlService(
                ConfirmTokenStore(), AuditLogger(self.config.audit_log)
            )
        return self._control

    # -- 接続管理(server.py の scope_identify / get_capabilities と同等) ----

    def scope_identify(self) -> dict:
        return status_dict(self.manager.status())

    def get_capabilities(self) -> dict:
        driver = self.manager.require_scope()
        status = self.manager.status()
        try:
            options = driver.installed_options()
        except ScopeError as exc:
            if exc.code != ErrorCode.UNSUPPORTED_FEATURE:
                raise
            options = None
        return {
            "profile": profile_dict(driver.profile.name, driver.profile.confidence),
            "capabilities": dict(driver.profile.capabilities),
            "options": options,
            "clock": service.clock_check(driver),
            "hardware": driver.get_hardware_info(),
            "unsupported_vendor": status.unsupported_vendor,
        }

    # -- 状態取得 --------------------------------------------------------

    def get_state(self, sections: list[str] | None = None) -> dict:
        return service.get_state(self.manager.require_scope(), sections)

    def get_channel(self, channel: str) -> dict:
        driver = self.manager.require_scope()
        return {
            **service.get_channel_dict(driver, channel),
            **driver.get_channel_extras(channel),
        }

    def get_timebase(self) -> dict:
        driver = self.manager.require_scope()
        return {**service.get_timebase_dict(driver), **driver.get_timebase_extras()}

    def get_trigger(self) -> dict:
        return service.get_trigger_dict(self.manager.require_scope())

    def get_acquisition_state(self) -> dict:
        return service.get_acquisition_dict(self.manager.require_scope())

    # -- 測定・データ取得 ---------------------------------------------------

    def measure(
        self,
        channel: str,
        measurements: list[str],
        channel_b: str | None = None,
    ) -> dict:
        return service.measure(
            self.manager.require_scope(), channel, measurements, channel_b
        )

    def get_measurement_statistics(
        self,
        channel: str,
        measurements: list[str],
        types: list[str] | None = None,
        channel_b: str | None = None,
    ) -> dict:
        return service.get_measurement_statistics(
            self.manager.require_scope(), channel, measurements, types, channel_b
        )

    def get_measurement_histogram(self) -> dict:
        return self.manager.require_scope().get_measurement_histogram()

    def capture_waveform(
        self, channel: str, max_points: int | None = None
    ) -> dict:
        return service.capture_waveform(
            self.manager.require_scope(), self.config, channel, max_points
        )

    def analyze_waveform(
        self,
        channel: str = "CH1",
        analyses: list[str] | None = None,
        max_points: int | None = None,
    ) -> dict:
        return service.analyze_waveform(
            self.manager.require_scope(), self.config, channel, analyses, max_points
        )

    def capture_screenshot(
        self,
        path: str | None = None,
        format: str | None = None,
        return_image: bool = True,
    ) -> dict:
        """スクリーンショットを保存し、メタデータだけを返す。

        CLI は画像バイトを stdout の JSON に載せない(return_image は MCP との
        引数互換のために受けるが、返却は常にメタデータのみ)。
        """
        shot = service.capture_screenshot(
            self.manager.require_scope(), self.config, path=path, format=format
        )
        return {
            "saved_path": shot.saved_path,
            "format": shot.format,
            "size_bytes": shot.size_bytes,
            "mime": shot.mime,
            "clock": shot.clock,
        }

    # -- 検索・マスク・表示・Bode・録画・ロジアナ -----------------------------

    def get_search_results(self, max_events: int = 100) -> dict:
        driver = self.manager.require_scope()
        search = driver.get_search_config()
        return {**driver.get_search_results(max_events), "search": search}

    def get_mask_result(self) -> dict:
        driver = self.manager.require_scope()
        result = driver.get_mask_result()
        result["acquisition_running"] = service.get_acquisition_dict(driver)["running"]
        return result

    def get_display(self) -> dict:
        return self.manager.require_scope().get_display()

    def get_bode_plot(self) -> dict:
        return self.manager.require_scope().get_bode_plot()

    def get_recording(self) -> dict:
        return self.manager.require_scope().get_recording()

    def get_logic_analyzer(self) -> dict:
        return self.manager.require_scope().get_logic_analyzer()

    # -- デコード・AFG・MATH・カーソル・計測器・ヒストグラム・リファレンス ----

    def get_decode_result(
        self, bus: int = 1, max_events: int | None = None
    ) -> dict:
        return service.get_decode_result(self.manager.require_scope(), bus, max_events)

    def get_afg_state(self, channel: int | None = None) -> dict:
        driver = self.manager.require_scope()
        if channel is not None:
            return driver.get_afg_config(channel)
        # 非対応機では afg_channels が 0。1本だけ問い合わせて
        # UNSUPPORTED_FEATURE を返させる(空dictを「正常」に見せない)
        count = driver.afg_channels or 1
        return {
            "channels": {
                str(n): driver.get_afg_config(n) for n in range(1, count + 1)
            }
        }

    def get_math_state(self, channel: int | None = None) -> dict:
        driver = self.manager.require_scope()
        if channel is not None:
            return driver.get_math_config(channel)
        count = driver.math_channels or 1
        return {
            "channels": {
                str(n): driver.get_math_config(n) for n in range(1, count + 1)
            }
        }

    def get_cursor_measurement(self) -> dict:
        return self.manager.require_scope().get_cursor_measurement()

    def get_meter_value(self, kind: str) -> dict:
        return service.get_meter_value(self.manager.require_scope(), kind)

    def get_histogram_result(self) -> dict:
        return self.manager.require_scope().get_histogram_result()

    def get_reference_state(self, ref: int | None = None) -> dict:
        driver = self.manager.require_scope()
        if ref is not None:
            return driver.get_reference_config(ref)
        count = driver.ref_channels or 1
        return {
            "channels": {
                str(n): driver.get_reference_config(n) for n in range(1, count + 1)
            }
        }

    # -- 設定変更(SAFE_WRITE。server.py の各 Tool と同じ ControlService 委譲) --

    def configure_channel(
        self,
        channel: str,
        enabled: bool | None = None,
        scale_v_per_div: float | None = None,
        offset_v: float | None = None,
        coupling: str | None = None,
        probe_ratio: float | None = None,
        bandwidth_limit: bool | None = None,
        impedance: str | None = None,
        invert: bool | None = None,
        vernier: bool | None = None,
        units: str | None = None,
        label: str | None = None,
        label_display: bool | None = None,
        bias_v: float | None = None,
        delay_calibration_s: float | None = None,
    ) -> dict:
        # impedance="50" は RESTRICTED_WRITE へ昇格する。confirm トークンを
        # 受け付ける引数自体を持たず、昇格は SCPI を送る前に弾く(PR-3 で
        # 承認フラグ経由にする)。validate_tool_args と同じ検査をここでも
        # 行い、メソッドを直接呼ばれた場合も fail-closed にする
        check_escalation("configure_channel", {"impedance": impedance})
        extras = {
            "invert": invert,
            "vernier": vernier,
            "units": units,
            "label": label,
            "label_display": label_display,
            "bias_v": bias_v,
            "delay_calibration_s": delay_calibration_s,
        }
        return self.control.configure_channel(
            self.manager.require_scope(),
            self.manager.generation,
            channel,
            enabled=enabled,
            scale_v_per_div=scale_v_per_div,
            offset_v=offset_v,
            coupling=coupling,
            probe_ratio=probe_ratio,
            bandwidth_limit=bandwidth_limit,
            impedance=impedance,
            **{key: value for key, value in extras.items() if value is not None},
        )

    def configure_timebase(
        self,
        scale_s_per_div: float | None = None,
        position_s: float | None = None,
        mode: str | None = None,
        vernier: bool | None = None,
        href_mode: str | None = None,
        href_position: int | None = None,
        auto_roll: bool | None = None,
        delay_enabled: bool | None = None,
        delay_scale_s: float | None = None,
        delay_offset_s: float | None = None,
    ) -> dict:
        extras = {
            "vernier": vernier,
            "href_mode": href_mode,
            "href_position": href_position,
            "auto_roll": auto_roll,
            "delay_enabled": delay_enabled,
            "delay_scale_s": delay_scale_s,
            "delay_offset_s": delay_offset_s,
        }
        return self.control.configure_timebase(
            self.manager.require_scope(),
            scale_s_per_div=scale_s_per_div,
            position_s=position_s,
            mode=mode,
            **{key: value for key, value in extras.items() if value is not None},
        )

    def configure_trigger(
        self,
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
        return self.control.configure_trigger(
            self.manager.require_scope(),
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

    def configure_acquisition(
        self,
        mode: str | None = None,
        averages: int | None = None,
        adc_bits: int | None = None,
        memory_depth: int | str | None = None,
    ) -> dict:
        return self.control.configure_acquisition(
            self.manager.require_scope(),
            mode=mode,
            averages=averages,
            adc_bits=adc_bits,
            memory_depth=memory_depth,
        )

    def configure_measurement(
        self,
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
        return self.control.configure_measurement(
            self.manager.require_scope(),
            source=source,
            threshold_source=threshold_source,
            threshold_type=threshold_type,
            threshold_max=threshold_max,
            threshold_mid=threshold_mid,
            threshold_min=threshold_min,
            threshold_default=threshold_default,
            area=area,
            region_ax_s=region_ax_s,
            region_bx_s=region_bx_s,
            region_linked=region_linked,
            amp_type=amp_type,
            amp_top=amp_top,
            amp_base=amp_base,
            statistics_enabled=statistics_enabled,
            statistics_count=statistics_count,
            statistics_reset=statistics_reset,
            statistics_items=statistics_items,
            histogram_enabled=histogram_enabled,
        )

    def clear_measurements(self) -> dict:
        return self.control.clear_measurements(self.manager.require_scope())

    # -- Acquisition ------------------------------------------------------

    def run(self) -> dict:
        return self.control.run(self.manager.require_scope())

    def stop(self) -> dict:
        return self.control.stop(self.manager.require_scope())

    def single(self, wait_s: float | None = None) -> dict:
        return self.control.single(self.manager.require_scope(), wait_s)

    def force_trigger(self, wait_s: float | None = None) -> dict:
        return self.control.force_trigger(self.manager.require_scope(), wait_s)

    # -- 検索・マスク・自動セット・表示・Bode・録画・ロジアナ・ビーパー --------

    def configure_search(
        self,
        enabled: bool | None = None,
        mode: str | None = None,
        settings: dict | None = None,
    ) -> dict:
        return self.control.configure_search(
            self.manager.require_scope(),
            enabled=enabled,
            mode=mode,
            settings=settings,
        )

    def configure_mask(
        self,
        enabled: bool | None = None,
        source: str | None = None,
        x_margin: float | None = None,
        y_margin: float | None = None,
        create: bool | None = None,
        reset: bool | None = None,
        running: bool | None = None,
    ) -> dict:
        return self.control.configure_mask(
            self.manager.require_scope(),
            enabled=enabled,
            source=source,
            x_margin=x_margin,
            y_margin=y_margin,
            create=create,
            reset=reset,
            running=running,
        )

    def configure_autoset(
        self,
        peak_priority: bool | None = None,
        enabled_channels_only: bool | None = None,
        overlay: bool | None = None,
        keep_coupling: bool | None = None,
    ) -> dict:
        return self.control.configure_autoset(
            self.manager.require_scope(),
            peak_priority=peak_priority,
            enabled_channels_only=enabled_channels_only,
            overlay=overlay,
            keep_coupling=keep_coupling,
        )

    def configure_display(
        self,
        persistence: str | float | None = None,
        wave_brightness: int | None = None,
        grid: str | None = None,
        grid_brightness: int | None = None,
        cursor_brightness: int | None = None,
        rulers: bool | None = None,
        ruler_tracking: bool | None = None,
        color_grade: bool | None = None,
        freeze: bool | None = None,
        clear: bool = False,
    ) -> dict:
        settings = {
            "persistence": persistence,
            "wave_brightness": wave_brightness,
            "grid": grid,
            "grid_brightness": grid_brightness,
            "cursor_brightness": cursor_brightness,
            "rulers": rulers,
            "ruler_tracking": ruler_tracking,
            "color_grade": color_grade,
            "freeze": freeze,
        }
        return self.control.configure_display(
            self.manager.require_scope(), clear=clear, **settings
        )

    def configure_bode_plot(
        self,
        sweep_type: str | None = None,
        input_channel: str | None = None,
        output_channel: str | None = None,
        start_hz: float | None = None,
        stop_hz: float | None = None,
        points_per_decade: int | None = None,
        amplitude_v: float | None = None,
        gain_curve: bool | None = None,
        phase_curve: bool | None = None,
    ) -> dict:
        settings = {
            "sweep_type": sweep_type,
            "input_channel": input_channel,
            "output_channel": output_channel,
            "start_hz": start_hz,
            "stop_hz": stop_hz,
            "points_per_decade": points_per_decade,
            "amplitude_v": amplitude_v,
            "gain_curve": gain_curve,
            "phase_curve": phase_curve,
        }
        return self.control.configure_bode_plot(
            self.manager.require_scope(), **settings
        )

    def stop_bode_plot(self) -> dict:
        return self.control.stop_bode_plot(self.manager.require_scope())

    def configure_recording(
        self,
        enabled: bool | None = None,
        frames: int | str | None = None,
        interval_s: float | None = None,
        completion_beep: bool | None = None,
    ) -> dict:
        return self.control.configure_recording(
            self.manager.require_scope(),
            enabled=enabled,
            frames=frames,
            interval_s=interval_s,
            completion_beep=completion_beep,
        )

    def record(self, action: str, wait_s: float | None = None) -> dict:
        return self.control.record(self.manager.require_scope(), action, wait_s)

    def select_recorded_frame(self, frame: int) -> dict:
        return self.control.select_recorded_frame(
            self.manager.require_scope(), frame
        )

    def configure_beeper(self, enabled: bool) -> dict:
        return self.control.configure_beeper(self.manager.require_scope(), enabled)

    def configure_logic_analyzer(
        self,
        enabled: bool | None = None,
        pods: dict | None = None,
        channels: dict | None = None,
        active: str | None = None,
        autosort: str | None = None,
        size: str | None = None,
    ) -> dict:
        return self.control.configure_logic_analyzer(
            self.manager.require_scope(),
            enabled=enabled,
            pods=pods,
            channels=channels,
            active=active,
            autosort=autosort,
            size=size,
        )

    # -- デコード・AFG・MATH・カーソル・計測器・ヒストグラム・リファレンス ----

    def configure_decode(
        self,
        protocol: str,
        bus: int = 1,
        enabled: bool | None = None,
        event_table: bool | None = None,
        data_format: str | None = None,
        settings: dict | None = None,
    ) -> dict:
        return self.control.configure_decode(
            self.manager.require_scope(),
            bus,
            protocol,
            enabled=enabled,
            event_table=event_table,
            data_format=data_format,
            settings=settings,
        )

    def configure_afg(
        self,
        channel: int = 1,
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
        return self.control.configure_afg(
            self.manager.require_scope(),
            channel,
            waveform=waveform,
            frequency_hz=frequency_hz,
            amplitude_vpp=amplitude_vpp,
            offset_v=offset_v,
            phase_deg=phase_deg,
            duty_percent=duty_percent,
            symmetry_percent=symmetry_percent,
            impedance=impedance,
            arb_file=arb_file,
            modulation=modulation,
        )

    def disable_afg(self, channel: int = 1) -> dict:
        return self.control.disable_afg(self.manager.require_scope(), channel)

    def sync_afg_phase(self, channel: int = 1) -> dict:
        return self.control.sync_afg_phase(self.manager.require_scope(), channel)

    def configure_math(
        self,
        channel: int = 1,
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
        filter: dict | None = None,
    ) -> dict:
        return self.control.configure_math(
            self.manager.require_scope(),
            channel,
            display=display,
            operator=operator,
            source1=source1,
            source2=source2,
            lsource1=lsource1,
            lsource2=lsource2,
            scale=scale,
            offset_v=offset_v,
            invert=invert,
            fft=fft,
            filter=filter,
        )

    def configure_cursor(
        self,
        mode: str | None = None,
        type: str | None = None,
        source: str | None = None,
        source1: str | None = None,
        source2: str | None = None,
        ax: float | None = None,
        ay: float | None = None,
        bx: float | None = None,
        by: float | None = None,
    ) -> dict:
        return self.control.configure_cursor(
            self.manager.require_scope(),
            mode=mode,
            type=type,
            source=source,
            source1=source1,
            source2=source2,
            ax=ax,
            ay=ay,
            bx=bx,
            by=by,
        )

    def configure_meter(
        self,
        kind: str,
        enabled: bool | None = None,
        source: str | None = None,
        mode: str | None = None,
        digits: int | None = None,
        totalize_enabled: bool | None = None,
        clear_totalize: bool | None = None,
    ) -> dict:
        return self.control.configure_meter(
            self.manager.require_scope(),
            kind,
            enabled=enabled,
            source=source,
            mode=mode,
            digits=digits,
            totalize_enabled=totalize_enabled,
            clear_totalize=clear_totalize,
        )

    def configure_histogram(
        self,
        enabled: bool | None = None,
        type: str | None = None,
        source: str | None = None,
        height: int | None = None,
        left_s: float | None = None,
        right_s: float | None = None,
        bottom_v: float | None = None,
        top_v: float | None = None,
        reset: bool | None = None,
    ) -> dict:
        return self.control.configure_histogram(
            self.manager.require_scope(),
            enabled=enabled,
            type=type,
            source=source,
            height=height,
            left_s=left_s,
            right_s=right_s,
            bottom_v=bottom_v,
            top_v=top_v,
            reset=reset,
        )

    def configure_reference(
        self,
        ref: int = 1,
        source: str | None = None,
        scale: float | None = None,
        offset_v: float | None = None,
        color: str | None = None,
        label: str | None = None,
        label_display: bool | None = None,
        save: bool | None = None,
        reset: bool | None = None,
    ) -> dict:
        return self.control.configure_reference(
            self.manager.require_scope(),
            ref,
            source=source,
            scale=scale,
            offset_v=offset_v,
            color=color,
            label=label,
            label_display=label_display,
            save=save,
            reset=reset,
        )

    # -- 設定の保存(読み取り扱い: 機器の設定は変えない) -----------------------

    def save_setup(self, path: str | None = None) -> dict:
        driver = self.manager.require_scope()
        # ミリ秒まで含める(同じ秒に続けて保存しても上書きしない。server.py と同じ)
        stem = "scope_setup_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        target = service.resolve_write_path(path, self.config, stem, "stp")
        data = driver.read_setup()
        target.write_bytes(data)
        return {"saved_path": str(target), "size_bytes": len(data)}


#: Tool 名 → CliSession のメソッド名(読み取り専用 Tool のみ)。
#: 対応漏れは tests/test_cli_parity.py が READ_ONLY 集合との差分で検出する。
READ_ONLY_DISPATCH: dict[str, str] = {
    "scope_identify": "scope_identify",
    "get_capabilities": "get_capabilities",
    "get_state": "get_state",
    "get_channel": "get_channel",
    "get_timebase": "get_timebase",
    "get_trigger": "get_trigger",
    "get_acquisition_state": "get_acquisition_state",
    "measure": "measure",
    "get_measurement_statistics": "get_measurement_statistics",
    "get_measurement_histogram": "get_measurement_histogram",
    "capture_waveform": "capture_waveform",
    "analyze_waveform": "analyze_waveform",
    "capture_screenshot": "capture_screenshot",
    "get_search_results": "get_search_results",
    "get_mask_result": "get_mask_result",
    "get_display": "get_display",
    "get_bode_plot": "get_bode_plot",
    "get_recording": "get_recording",
    "get_logic_analyzer": "get_logic_analyzer",
    "get_decode_result": "get_decode_result",
    "get_afg_state": "get_afg_state",
    "get_math_state": "get_math_state",
    "get_cursor_measurement": "get_cursor_measurement",
    "get_meter_value": "get_meter_value",
    "get_histogram_result": "get_histogram_result",
    "get_reference_state": "get_reference_state",
    "save_setup": "save_setup",
}

#: Tool 名 → CliSession のメソッド名(SAFE_WRITE Tool)。connect / disconnect は
#: 入口固有(セッション管理として内部化)なので含めない
SAFE_WRITE_DISPATCH: dict[str, str] = {
    "configure_channel": "configure_channel",
    "configure_timebase": "configure_timebase",
    "configure_trigger": "configure_trigger",
    "configure_acquisition": "configure_acquisition",
    "configure_measurement": "configure_measurement",
    "clear_measurements": "clear_measurements",
    "run": "run",
    "stop": "stop",
    "single": "single",
    "force_trigger": "force_trigger",
    "configure_search": "configure_search",
    "configure_mask": "configure_mask",
    "configure_autoset": "configure_autoset",
    "configure_display": "configure_display",
    "configure_bode_plot": "configure_bode_plot",
    "stop_bode_plot": "stop_bode_plot",
    "configure_recording": "configure_recording",
    "record": "record",
    "select_recorded_frame": "select_recorded_frame",
    "configure_beeper": "configure_beeper",
    "configure_logic_analyzer": "configure_logic_analyzer",
    "configure_decode": "configure_decode",
    "configure_afg": "configure_afg",
    "disable_afg": "disable_afg",
    "sync_afg_phase": "sync_afg_phase",
    "configure_math": "configure_math",
    "configure_cursor": "configure_cursor",
    "configure_meter": "configure_meter",
    "configure_histogram": "configure_histogram",
    "configure_reference": "configure_reference",
}

#: 現時点で CLI が対応する Tool 名の集合(後続 PR で広げる)
DISPATCH: dict[str, str] = {**READ_ONLY_DISPATCH, **SAFE_WRITE_DISPATCH}


def call_tool(session: CliSession, tool: str, args: dict | None = None) -> dict:
    """Tool 名と引数 dict からディスパッチする。

    未知の Tool 名・未対応 Tool・引数の過不足は ScopeError
    (INVALID_PARAMETER)にする。機器由来の ScopeError はそのまま伝播する。
    """
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            "Tool arguments must be a JSON object",
            {"tool": tool},
        )
    method_name = DISPATCH.get(tool)
    if method_name is None:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"Tool not available via CLI: {tool!r} "
            "(unknown name, or not implemented in the CLI yet)",
            {"tool": tool},
        )
    # dispatch 表に誤って承認必須クラスが混ざっても実行しないための二重防御。
    # RESTRICTED / DANGEROUS は PR-3 の承認フラグ経由でのみ開く
    if classify(tool) in (
        OperationClass.RESTRICTED_WRITE,
        OperationClass.DANGEROUS_WRITE,
    ):
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"Tool requires approval and is not available via CLI: {tool!r}",
            {"tool": tool},
        )
    # 引数名と昇格を、SCPI を送る前に検証する
    validate_tool_args(session, tool, args)
    method = getattr(session, method_name)
    try:
        return method(**args)
    except TypeError as exc:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"Invalid arguments for tool {tool!r}: {exc}",
            {"tool": tool},
        ) from exc
