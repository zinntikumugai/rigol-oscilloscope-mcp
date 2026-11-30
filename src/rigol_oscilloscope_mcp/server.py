"""MCPサーバー(Phase 1: Read Only / Phase 2: 書き込み系 / Phase 4: デコード・信号発生 / tools.md 10章)。

MCP SDK(FastMCP)への依存は本モジュールに閉じ込め、下位層(service / driver)
はSDKを知らないまま保つ。

Tool実装の規約:

- 本体は全て**同期関数**とし、登録ラッパー(`_checked_tool`)が `manager.lock`
  で機器アクセス全体を囲んでSCPI送受信を直列化する(Requirements.md 6.5)。
  各Tool本体はロックを意識しない
- `ScopeError` はMCPのエラー応答にせず、`{"error": true, "code": ...}` の
  **正常返却**へ変換する(同じく登録ラッパーが担う)。LLMがコードを機械的に
  読めるようにするため(tools.md 0.3)
- 返却は `dict`(JSONプリミティブのみ)。SDKはこれを1つのtext contentとして
  JSON整形する。スクリーンショットのみ `[メタデータdict, Image]` を返し、
  text + image の2 contentになる
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import asdict
from datetime import datetime
from functools import wraps
from typing import Any

from mcp.server.fastmcp import FastMCP, Image

from . import service
from .config import Config, load_config
from .driver.scope import SETUP_MAX_BYTES
from .errors import ErrorCode, ScopeError
from .safety import AuditLogger, ConfirmTokenStore, OperationClass, classify
from .service import ConnectionManager, ConnectionStatus, ControlService
from .service.connection import DISCONNECTED_MESSAGE

SERVER_NAME = "rigol-oscilloscope-mcp"

INSTRUCTIONS = (
    "Server for controlling Rigol oscilloscopes over SCPI. "
    "Connect first with connect (ask the user for the device address), "
    "then check the current settings with get_state before operating. "
    "For numeric readings, prefer measure over the capture_screenshot image."
)

# errors.ErrorCode は機器由来のコード集合。想定外の例外はそれと区別する。
INTERNAL_ERROR = "INTERNAL_ERROR"

# 実機なしで手動E2Eを行うためのフラグ(FakeScopeを機器の代わりに使う)
FAKE_ENV_VAR = "RIGOL_MCP_FAKE"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


# --------------------------------------------------------------------------
# 組み立て
# --------------------------------------------------------------------------


#: config.log_level(9章)→ logging のレベル定数
_LOG_LEVELS = {
    "error": logging.ERROR,
    "warn": logging.WARNING,
    "info": logging.INFO,
    "debug": logging.DEBUG,
}

PACKAGE_LOGGER = __name__.rsplit(".", 1)[0]


def _configure_logging(level: str) -> None:
    """パッケージロガーだけを設定する(Requirements.md 8.3)。

    MCPは**stdoutをプロトコルに使う**ため、出力先は必ずstderr。ルートロガーを
    汚さないよう basicConfig は使わず、伝播も切る。多重呼び出しで
    ハンドラが積み重ならないよう、未設定のときだけ1つ付ける。
    """
    logger = logging.getLogger(PACKAGE_LOGGER)
    logger.setLevel(_LOG_LEVELS.get(level, logging.INFO))
    logger.propagate = False
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)


def _fake_enabled(env: Mapping[str, str] | None = None) -> bool:
    value = (os.environ if env is None else env).get(FAKE_ENV_VAR)
    return value is not None and value.strip().lower() in _TRUTHY


def _fake_transport_factory() -> Callable[[str, str, int, float], Any]:
    """FakeScope を1台だけ持ち、再接続でも同じ状態を返すファクトリ。"""
    from .testing import FakeScope, FakeTransport  # noqa: PLC0415 - 通常経路には載せない

    scope = FakeScope()

    def factory(transport: str, address: str, port: int, timeout_s: float) -> FakeTransport:
        return FakeTransport(scope)

    return factory


def _build_manager(config: Config, audit: AuditLogger) -> ConnectionManager:
    factory = _fake_transport_factory() if _fake_enabled() else None
    return ConnectionManager(config, transport_factory=factory, audit=audit)


# --------------------------------------------------------------------------
# エラー変換・返却整形
# --------------------------------------------------------------------------


def _tool_result(fn: Callable[..., Any]) -> Callable[..., Any]:
    """例外を機械可読なエラーdictへ変換する(MCPのisErrorには頼らない)。"""

    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ScopeError as exc:
            return {"error": True, **exc.to_dict()}
        except Exception as exc:  # noqa: BLE001 - Toolは例外を漏らさず返す
            return {
                "error": True,
                "code": INTERNAL_ERROR,
                "message": str(exc),
                "detail": {"type": type(exc).__name__},
            }

    return wrapper


#: 承認(confirmトークン)を要求する操作クラス(Requirements.md 6.1 / 6.2)
_CONFIRM_REQUIRED = (OperationClass.RESTRICTED_WRITE, OperationClass.DANGEROUS_WRITE)


def unlocked_sleep(
    lock: Any, current_scope: Callable[[], object]
) -> Callable[[float], None]:
    """眠る間だけ機器ロックを手放す sleep を返す(`single` / `force_trigger` の wait_s)。

    Tool本体は `_locked` の下で動くので、ポーリングの合間に眠る間もロックを
    握ったままだと、待機中は `stop` や `force_trigger` を割り込ませられない。
    SCPIの送受信そのものは常にロック下で行われ、直列化は崩れない。

    手放している間に `connect` / `disconnect` で接続が差し替わりうる。ロックを
    取り直したら `current_scope()` が眠る前と同じドライバかを確かめ、違えば
    古いドライバで読み続けずに DEVICE_DISCONNECTED で打ち切る。
    """

    def sleep(seconds: float) -> None:
        before = current_scope()
        lock.release()
        try:
            time.sleep(seconds)
        finally:
            lock.acquire()
        if current_scope() is not before:
            raise ScopeError(
                ErrorCode.DEVICE_DISCONNECTED,
                "The connection was closed or replaced while waiting; "
                "the wait was abandoned. Check the state with get_acquisition_state.",
                {"connected": current_scope() is not None},
            )

    return sleep


def _locked(lock: AbstractContextManager[Any]) -> Callable[..., Any]:
    """Tool本体全体を機器アクセスのロックで囲む(Requirements.md 6.5)。"""

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with lock:
                return fn(*args, **kwargs)

        return wrapper

    return decorate


def _checked_tool(
    server: FastMCP, lock: AbstractContextManager[Any]
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """操作クラス表と整合するToolだけを登録するデコレータを返す。

    表(safety/classes.py)を静的な飾りにせず、起動時の不変条件にする:
    表に無いTool名は `classify` の fail-closed で、承認必須クラスなのに
    `confirm_token` を受けないToolは SAFETY_POLICY_DENIED で起動を失敗させる。

    併せて、全Toolに共通の定型(ロック取得とエラー変換)をここで一度だけ被せる。
    実効順序はエラー変換が最外・ロックが本体側(ロック解放後に変換される)。
    """

    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        if classify(fn.__name__) in _CONFIRM_REQUIRED:
            if "confirm_token" not in inspect.signature(fn).parameters:
                raise ScopeError(
                    ErrorCode.SAFETY_POLICY_DENIED,
                    f"{fn.__name__} requires confirmation for its operation class "
                    f"but has no confirm_token parameter",
                    {"tool": fn.__name__},
                )
        return server.tool()(_tool_result(_locked(lock)(fn)))

    return register


def _profile_dict(name: str | None, confidence: str | None) -> dict | None:
    return None if name is None else {"name": name, "confidence": confidence}


def _status_dict(status: ConnectionStatus) -> dict:
    """ConnectionStatus をTool返却用のJSON dictへ(tools.md 1章)。"""
    data: dict[str, Any] = {
        "connected": status.connected,
        "address": status.address,
        "transport": status.transport,
        "port": status.port,
        "idn": asdict(status.idn) if status.idn is not None else None,
        "profile": _profile_dict(status.profile_name, status.profile_confidence),
        "unsupported_vendor": status.unsupported_vendor,
    }
    if not status.connected:
        # 未接続はエラーにせず、次の一手(connect)をLLMへ示す
        data["message"] = DISCONNECTED_MESSAGE
    return data


# --------------------------------------------------------------------------
# サーバー生成
# --------------------------------------------------------------------------


def create_server(
    config: Config | None = None,
    connection_manager: ConnectionManager | None = None,
) -> FastMCP:
    """Phase 1 / Phase 2 / Phase 4 のToolを登録したサーバーを組み立てる。

    `config` 省略時は環境変数・設定ファイルから解決する。
    `connection_manager` 省略時は生成し、`RIGOL_MCP_FAKE=1` なら実機の代わりに
    FakeScope へ接続する(実機なしでの手動確認用)。
    """
    resolved_config = load_config() if config is None else config
    _configure_logging(resolved_config.log_level)
    audit = AuditLogger(resolved_config.audit_log)
    print(f"audit log: {audit.path or 'disabled'}", file=sys.stderr)
    manager = (
        _build_manager(resolved_config, audit)
        if connection_manager is None
        else connection_manager
    )
    # confirmトークンはサーバー(=セッション)寿命で共有する。世代バインドは
    # 呼び出しごとに manager.generation を渡すことで効かせる(Requirements.md 6.2)
    control = ControlService(
        ConfirmTokenStore(),
        audit,
        sleep=unlocked_sleep(manager.lock, lambda: manager.current_scope),
    )

    server = FastMCP(SERVER_NAME, instructions=INSTRUCTIONS)
    _register = _checked_tool(server, manager.lock)

    # -- 接続管理 ---------------------------------------------------------

    @_register
    def connect(
        address: str | None = None,
        transport: str | None = None,
        port: int | None = None,
    ) -> dict:
        """Connect to the oscilloscope.

        Pass the address the user gave you (IP address etc.) as address.
        If you do not know it, ask the user instead of guessing. When omitted,
        transport is inferred from the address format ("lan" / "usb") and port
        falls back to the profile default. Any existing connection is replaced.
        """
        return _status_dict(manager.connect(address=address, transport=transport, port=port))

    @_register
    def disconnect() -> dict:
        """Close the current connection (not an error if not connected)."""
        manager.disconnect()
        return _status_dict(manager.status())

    @_register
    def scope_identify() -> dict:
        """Return the connection state and device identity (*IDN?, profile).

        Not an error when disconnected; returns connected: false instead.
        """
        return _status_dict(manager.status())

    @_register
    def get_capabilities() -> dict:
        """Return the features available on the connected device (channel count, supported features).

        Profile confidence is verified, family, guide (decoded from the official
        programming guide only, not confirmed on real hardware), or generic.
        Below verified, unverified features are restricted.
        options reports the installed license options, and is null when this
        model does not support option queries.
        clock compares the device clock with the host clock (time_skew_s is
        device minus host, in seconds) and carries a warning when they differ;
        it is null when the model has no clock query. This tool never sets the
        clock.
        hardware is what the device itself reports: analog_channels (the real
        channel count; other tools still use the profile's count) and autoset_available (false when the AUTO function is
        disabled or locked on the device); null when the model cannot report it.
        """
        driver = manager.require_scope()
        status = manager.status()
        try:
            options = driver.installed_options()
        except ScopeError as exc:
            if exc.code != ErrorCode.UNSUPPORTED_FEATURE:
                raise
            options = None
        return {
            "profile": _profile_dict(driver.profile.name, driver.profile.confidence),
            "capabilities": dict(driver.profile.capabilities),
            "options": options,
            "clock": service.clock_check(driver),
            "hardware": driver.get_hardware_info(),
            "unsupported_vendor": status.unsupported_vendor,
        }

    # -- 状態取得 ---------------------------------------------------------

    @_register
    def get_state(sections: list[str] | None = None) -> dict:
        """Get the main settings (channels / timebase / trigger / acquisition) in one call.

        When you know what you need, narrowing with sections is much faster
        (a full read is about 42 queries and can take several seconds).
        Omitting sections returns every section.
        """
        return service.get_state(manager.require_scope(), sections)

    @_register
    def get_channel(channel: str) -> dict:
        """Return the state of one channel ("CH1" to "CH4"), including invert,
        vernier, units, label, label_display, bias_v and delay_calibration_s when
        the model supports them (get_state omits those to stay fast)."""
        driver = manager.require_scope()
        return {
            **service.get_channel_dict(driver, channel),
            **driver.get_channel_extras(channel),
        }

    @_register
    def get_timebase() -> dict:
        """Return the horizontal (timebase) state, including mode, vernier, the
        horizontal reference, auto_roll and the delayed sweep (zoom) when the
        model supports them (get_state omits those to stay fast)."""
        driver = manager.require_scope()
        return {**service.get_timebase_dict(driver), **driver.get_timebase_extras()}

    @_register
    def get_trigger() -> dict:
        """Return the trigger settings and status."""
        return service.get_trigger_dict(manager.require_scope())

    @_register
    def get_acquisition_state() -> dict:
        """Return the acquisition state: whether it is running, the trigger status,
        and (when the model supports it) mode / averages / adc_bits / memory_depth."""
        return service.get_acquisition_dict(manager.require_scope())

    # -- 測定・データ取得 -------------------------------------------------

    @_register
    def measure(
        channel: str, measurements: list[str], channel_b: str | None = None
    ) -> dict:
        """Measure the given channel. Returned values use SI-suffixed keys
        (frequency_hz, vpp_v, ...); do not trust a value whose quality is not valid.

        Timing: frequency, period, rise_time, fall_time, pulse_width_pos,
        pulse_width_neg, duty, duty_neg, time_at_vmax, time_at_vmin.
        Amplitude: vpp, vmax, vmin, vtop, vbase, vamp, vupper, vmid, vlower,
        vavg, rms, period_rms, ac_rms, overshoot, preshoot.
        Area and slew rate: area, period_area, slew_rate_pos, slew_rate_neg.
        Counts: pulses_pos, pulses_neg, edges_pos, edges_neg.
        Two-source: delay_rise_rise, delay_rise_fall, delay_fall_rise,
        delay_fall_fall, phase_rise_rise, phase_rise_fall, phase_fall_rise,
        phase_fall_fall.

        The two-source items compare channel against channel_b, so pass
        channel_b for them and leave it out otherwise. Availability is
        model-dependent (get_capabilities measurements).
        """
        return service.measure(
            manager.require_scope(), channel, measurements, channel_b
        )

    @_register
    def clear_measurements() -> dict:
        """Remove all measurement items from the on-screen Result view.

        Reading measurements (measure) also enables each item on the
        instrument's Result view, so items accumulate on screen over time.
        This clears them all; re-measuring restores any item.
        """
        return control.clear_measurements(manager.require_scope())

    @_register
    def capture_waveform(channel: str, max_points: int | None = None) -> dict:
        """Capture waveform data and return it converted to volts (V).

        channel is "CH1"-"CH4" or a math trace "MATH1"-"MATH4" (configure one
        with configure_math). A math trace is read as the data currently
        displayed on screen, so turn its display on first.

        When there are many points the data is written to a CSV file and its
        path is returned in data_file. Screen data may be decimated, so read the
        effective sample rate as the reciprocal of sample_interval_s.

        A math trace using the fft operator has a frequency x axis: it returns
        x_unit "Hz" (sample_interval_s is then the frequency step in hertz and
        time_origin_s the start frequency) and no
        effective_sample_rate_sa_per_s. Every other source keeps the time axis
        and the usual shape.
        """
        return service.capture_waveform(
            manager.require_scope(), resolved_config, channel, max_points
        )

    @_register
    def analyze_waveform(
        channel: str = "CH1",
        analyses: list[str] | None = None,
        max_points: int | None = None,
    ) -> dict:
        """Analyze a waveform on the host and return only the summary.

        The raw samples are never returned; use capture_waveform when the data
        itself is needed. analyses is a subset of ["stats", "fft", "pulse",
        "noise", "thd", "jitter"]; when omitted only "stats" and "fft" run.
        stats gives min/max/mean/rms/std/vpp in volts; fft gives the dominant
        frequency and the strongest peaks. Frequency accuracy is limited by
        frequency_resolution_hz, so do not read more digits than that.
        pulse gives top/base (histogram modes), overshoot_percent and
        undershoot_percent (any dip below the base) for square waves and pulses. noise estimates the white
        noise RMS from sample-to-sample differences (robust to occasional edges;
        over-reads when edges fill most of the record).
        thd gives total harmonic distortion in percent with the harmonics up to
        the 10th (use a sine wave). jitter gives the period mean, period jitter
        (RMS and pk-pk) and cycle-to-cycle jitter from interpolated rising edges;
        capture many cycles for a meaningful number.

        channel is "CH1"-"CH4" or a math trace "MATH1"-"MATH4". A math trace
        using the fft operator is rejected: its x axis is already frequency, so
        time-domain statistics and a host-side FFT are meaningless. Read the
        instrument's own peak table with get_math_state, or fetch the spectrum
        points with capture_waveform.
        """
        return service.analyze_waveform(
            manager.require_scope(), resolved_config, channel, analyses, max_points
        )

    @_register
    def capture_screenshot(
        path: str | None = None,
        format: str | None = None,
        return_image: bool = True,
    ) -> Any:
        """Capture the screen, save it, and also return the image (for visual checks).

        path is the destination directory or file (defaults to the configured
        default directory). A relative path is resolved against the invocation
        directory (the default save location). Saving outside the allowed roots
        is rejected (add roots with RIGOL_MCP_ALLOWED_DIRS).
        format is png / jpg / jpeg / bmp / webp. With return_image=false only the
        metadata is returned, without the image (saves tokens).
        For numeric readings use measure, not this image.
        clock compares the device clock (shown on the screen) with the host
        clock right after the capture; if warning is set, tell the user that
        the on-screen time is off before relying on it (null when the model
        has no clock query).
        """
        shot = service.capture_screenshot(
            manager.require_scope(), resolved_config, path=path, format=format
        )
        metadata = {
            "saved_path": shot.saved_path,
            "format": shot.format,
            "size_bytes": shot.size_bytes,
            "mime": shot.mime,
            "clock": shot.clock,
        }
        if not return_image:
            return metadata
        return [metadata, Image(data=shot.image_bytes, format=shot.format)]

    # -- 設定変更(tools.md 3章)-------------------------------------------

    @_register
    def configure_channel(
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
        confirm_token: str | None = None,
    ) -> dict:
        """Configure the vertical axis (a channel). Omitted items are left unchanged.

        channel is "CH1" to "CH4", coupling is DC / AC / GND, impedance is
        "1M" / "50". Specify at least one item to change. The device may snap
        values, so trust applied (the read-back value), not requested.

        impedance="50" risks damaging the device and needs the confirmation flow:
        the first call does not execute and returns a confirm_token, so ask the
        human user whether to proceed and then call again with the same
        arguments plus that confirm_token.

        Extra attributes: invert (flip the waveform), vernier (fine scale steps),
        units ("volt" / "ampere" / "watt" / "unknown": set "ampere" for a current
        probe; measure then reports values in that unit and says so, although
        its keys keep the _v suffix), label (letters, digits, _ . + -) and
        label_display, bias_v (bias voltage, :POSition), delay_calibration_s
        (channel deskew, -100 ns to 100 ns).
        """
        extras = {
            "invert": invert,
            "vernier": vernier,
            "units": units,
            "label": label,
            "label_display": label_display,
            "bias_v": bias_v,
            "delay_calibration_s": delay_calibration_s,
        }
        return control.configure_channel(
            manager.require_scope(),
            manager.generation,
            channel,
            enabled=enabled,
            scale_v_per_div=scale_v_per_div,
            offset_v=offset_v,
            coupling=coupling,
            probe_ratio=probe_ratio,
            bandwidth_limit=bandwidth_limit,
            impedance=impedance,
            confirm_token=confirm_token,
            **{key: value for key, value in extras.items() if value is not None},
        )

    @_register
    def configure_timebase(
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
        """Configure the horizontal axis (timebase). Omitted items are left unchanged.

        Specify at least one item to change. The device may snap values, so trust
        applied (the read-back value).
        mode is "main" or "roll" (roll scrolls slow signals continuously; it is
        sent first because switching to roll sets 50 ms/div, and the scale stays
        there after returning to main). vernier enables fine scale steps.
        href_mode ("center" / "left" / "right" / "trigger" / "user") and
        href_position (-500 to 500, for "user") set the point the waveform
        expands around. auto_roll enters roll automatically at >= 50 ms/div.
        delay_enabled / delay_scale_s / delay_offset_s control the delayed sweep
        (zoom window); capture_waveform still returns the whole main timebase,
        not the zoomed part.
        """
        extras = {
            "vernier": vernier,
            "href_mode": href_mode,
            "href_position": href_position,
            "auto_roll": auto_roll,
            "delay_enabled": delay_enabled,
            "delay_scale_s": delay_scale_s,
            "delay_offset_s": delay_offset_s,
        }
        return control.configure_timebase(
            manager.require_scope(),
            scale_s_per_div=scale_s_per_div,
            position_s=position_s,
            mode=mode,
            **{key: value for key, value in extras.items() if value is not None},
        )

    @_register
    def configure_acquisition(
        mode: str | None = None,
        averages: int | None = None,
        adc_bits: int | None = None,
        memory_depth: int | str | None = None,
    ) -> dict:
        """Configure the acquisition mode. Omitted items are left unchanged.

        mode is "normal" / "peak" (peak detect: catches narrow glitches) /
        "average" (lowers random noise on a repetitive signal) /
        "high_resolution" (smooths noise within a single acquisition).
        averages is used in "average" mode and must be a power of 2 from 2 to
        65536 (2, 4, 8, ... 65536); other values are rejected.
        adc_bits (14 / 16) can only be set in high_resolution mode: pass
        mode="high_resolution" in the same call unless it is already active.
        memory_depth is "auto" or a point count (1000, 10000, 100000, 1000000,
        10000000, 25000000, 50000000, 100000000, 125000000, 200000000, 250000000,
        500000000). The limit depends on how many channels are on (500M with 1,
        250M with 2, 125M with 3-4); a larger value is clamped without an error,
        so trust applied.
        After "auto" the read-back is the actual depth, not "auto".
        Read the current values with get_acquisition_state.
        """
        return control.configure_acquisition(
            manager.require_scope(),
            mode=mode,
            averages=averages,
            adc_bits=adc_bits,
            memory_depth=memory_depth,
        )

    @_register
    def configure_search(
        enabled: bool | None = None,
        mode: str | None = None,
        settings: dict | None = None,
    ) -> dict:
        """Configure the event search (marks matching events in the captured
        waveform). Omitted items are left unchanged.

        mode is "edge" or "pulse"; settings depends on it:
        - edge: source ("CH1"-"CH4"), slope (rising/falling/either), threshold_v
        - pulse: source, polarity (positive/negative), when (greater/less/between),
          upper_width_s, lower_width_s, threshold_v
        Without mode, settings apply to the current mode. enabled=true starts the
        search (it is sent last, after the conditions). This only marks events; the
        acquisition is untouched. Read the events with get_search_results.
        """
        return control.configure_search(
            manager.require_scope(), enabled=enabled, mode=mode, settings=settings
        )

    @_register
    def get_search_results(max_events: int = 100) -> dict:
        """Return the events found by the search: count and the time of each event
        in seconds relative to the trigger point (events_s, oldest first).

        Call stop first: while running the event list can change between reads,
        so this refuses to read (SAFETY_POLICY_DENIED). Each event costs one query
        (about 26 ms), so at most max_events (1 to 1000) are read; truncated tells
        whether more exist. search echoes the current search settings.
        """
        driver = manager.require_scope()
        search = driver.get_search_config()
        return {**driver.get_search_results(max_events), "search": search}

    @_register
    def configure_mask(
        enabled: bool | None = None,
        source: str | None = None,
        x_margin: float | None = None,
        y_margin: float | None = None,
        create: bool | None = None,
        reset: bool | None = None,
        running: bool | None = None,
    ) -> dict:
        """Configure and run the pass/fail (mask) test: the scope compares every
        captured frame with a mask built from the current waveform and counts
        passed / failed frames. Omitted items are left unchanged.

        Typical use: enabled=true, source="CH1", x_margin / y_margin (tolerance
        around the waveform; the device snaps them, trust applied),
        create=true (builds the mask from the waveform on screen now; needs
        enabled), reset=true (zero the counters), running=true (start counting).
        Items are sent in that order. Then poll get_mask_result.
        A failed frame stops the acquisition on this device (observed), so
        get_mask_result reports acquisition_running. To continue, call run and then
        configure_mask(running=true): run alone does not restart the mask counting.
        """
        return control.configure_mask(
            manager.require_scope(),
            enabled=enabled,
            source=source,
            x_margin=x_margin,
            y_margin=y_margin,
            create=create,
            reset=reset,
            running=running,
        )

    @_register
    def get_mask_result() -> dict:
        """Return the pass/fail (mask) test settings and counters: total, passed and
        failed frames, plus acquisition_running (a failure stops the acquisition)."""
        driver = manager.require_scope()
        result = driver.get_mask_result()
        result["acquisition_running"] = service.get_acquisition_dict(driver)["running"]
        return result

    @_register
    def configure_trigger(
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
        """Configure the trigger. Omitted items are left unchanged.

        The trigger decides *when* the scope captures, so use it to make the
        instrument hunt for a problem instead of eyeballing waveforms: catch a
        glitch, a missing response, a timing violation. Read the captured result
        with measure / capture_waveform afterwards.

        type selects what to hunt for (availability is model-dependent, see
        get_capabilities):
        - edge: a level crossing. The default and the usual starting point
        - pulse: pulses whose width is out of range (glitches)
        - slope: edges whose transition time is out of range
        - timeout: no edge for a while (a dead or hung signal)
        - duration: a state that lasts too long or not long enough
        - runt: a pulse that fails to reach full amplitude (signal integrity)
        - window: the signal leaving or entering a voltage band
        - delay: the gap between edges on two sources being out of range
        - setup_hold: setup or hold time violations between data and clock
        - pattern: a logic combination across channels
        - nth_edge: the Nth edge after an idle period
        - video: the sync of a video signal (a line or field of PAL/NTSC/HD)

        **Omit type to write into the trigger that is active right now** (the
        current type is read back first). Passing settings that belong to a
        different type is rejected before anything is sent.

        source is "CH1"-"CH4", "EXT", "EXT5", "ACLINE" or "D0"-"D15";
        sweep_mode is auto / normal / single; holdoff_s is the rearm dead time.
        coupling filters the trigger path: dc (default), ac (blocks DC),
        lf_reject (blocks DC and low frequencies), hf_reject (blocks high
        frequencies); noise_reject=true makes noise less likely to trigger (it
        only has an effect with an analog channel as the source; the scope
        accepts it either way). Both apply to every type.
        level_v and slope apply to the types that have a single source and level.

        settings keys per type (all optional):
        - edge: source, level_v, slope (rising/falling/either)
        - pulse: source, level_v, polarity (positive/negative), when
          (greater/less/between), upper_width_s, lower_width_s. Example:
          {"polarity": "positive", "when": "less", "upper_width_s": 1e-7}
        - slope: source, polarity, when, upper_time_s, lower_time_s, window
          (a/b/ab), level_a_v, level_b_v
        - timeout: source, level_v, slope, time_s
        - duration: source, level_v, when (greater/less/between/outside),
          upper_time_s, lower_time_s, and pattern — **a list with one entry per
          analog channel**, each high / low / ignore, e.g.
          ["low", "ignore", "high", "low"]
        - runt: source, polarity, when (none/greater/less/between),
          upper_width_s, lower_width_s, level_a_v, level_b_v
        - window: source, slope (rising/falling/either), position
          (exit/enter/time), time_s, level_a_v, level_b_v
        - delay: source_a, slope_a (rising/falling), source_b, slope_b, when
          (greater/less/between/outside), upper_time_s, lower_time_s,
          level_a_v, level_b_v
        - setup_hold: data_source, clock_source, slope, pattern (high/low),
          when (setup/hold/both), setup_time_s, hold_time_s, data_level_v,
          clock_level_v
        - pattern: source, level_v, and pattern — **a list with one entry per
          analog channel**, each high / low / ignore / rising / falling, e.g.
          ["high", "low", "ignore", "ignore"]. Only one edge (rising or falling)
          may appear in the list
        - nth_edge: source, level_v, slope, idle_time_s, edge_number
        - video: source (CH1-CH4), polarity, mode (odd_field/even_field/line/
          all_lines), standard (pal_secam/ntsc/480p/576p/720p60-720p24/
          1080p60-1080p24/1080i60/1080i50), line (up to the standard's line
          count), level_v
        - uart: source, level_v, polarity, when (start/error/check_error/data),
          baud_bps, user_baud_bps, data_bits (5-8), stop_bits (1/1.5/2), parity
          (even/odd/none), data
        - i2c: clock_source, clock_level_v, data_source, data_level_v, when
          (start/restart/stop/nack/address/data/address_data), address_bits
          (7/8/10), address, direction (read/write/both), data_bytes (1-5), data
        - spi: clock_source, clock_level_v, clock_slope, data_source,
          data_level_v, cs_source, cs_level_v, cs_polarity (high/low), when
          (cs/timeout), timeout_s, data_bits (4-32), data
        - can: source, level_v, baud_bps, signal_type
          (can_h/can_l/rx_tx/differential), when (start_of_frame / error_frame /
          bit_error / …), sample_point_percent, extended_id, define (data/id),
          data_bytes (1-8), data
        - lin: source, level_v, standard (v1x/v2x/both), baud_bps,
          sample_point_percent, when (sync_break/id/data/error/…), error_type
          (sync/id/checksum), frame_id (0-63), data. **lin data reads back as a
          binary mask string** ("01100100", or "XXXXXXXX" while unset) rather
          than the integer the other protocols return
        - flexray / i2s / m1553 need their license option (FlexRay /
          Audio / Aero); without it the call is rejected before sending.
          flexray: source, level_v, baud_bps (2500000/5000000/10000000),
          channel (a/b), when (frame/symbol/error/tss), position
          (tss/fss/fes/dts), frame_type (null/sync/startup/any), symbol
          (cas/wus), error_type (header/trailer/decode/any).
          i2s: clock_source, data_source, ws_source, clock_level_v,
          ws_level_v, data_level_v, clock_slope (rising/falling), alignment
          (i2s/left/right), when (equal/not_equal/less/greater/in_range/
          out_of_range), audio (left/right/either), data_bits (4-32), user_bits
          (4-data_bits; data is clipped to this width, so set it too), data.
          m1553: source, when (sync_break/data/command/status/error),
          polarity, sync_type (data/status/all), error_type (sync/error),
          data_compare (same operators as i2s when), data (0-65535),
          level_a_v, level_b_v

        The serial types pair with configure_decode: trigger on the moment
        (a NACK, an error frame, one address) and decode to read what happened
        around it. They are separate subsystems, so configure them separately.
        """
        return control.configure_trigger(
            manager.require_scope(),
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

    # -- 測定の前提設定と統計(tools.md 14章 / Phase M4)---------------------

    @_register
    def configure_measurement(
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
        """Set how measurements are interpreted. Omitted items are left unchanged.

        This does not change acquisition (vertical, horizontal, trigger) or any
        output: it only changes how measure computes its numbers.

        Threshold: threshold_type is percent / absolute; threshold_max, _mid and
        _min are the reference levels (percent, or volts when the type is
        absolute). threshold_default=true restores the device defaults and is
        sent first, so it never overwrites levels given in the same call.
        threshold_source is "CH1"-"CH4".

        Measurement range: area is main / zoom / cursor. **zoom needs the
        delayed sweep enabled first, otherwise the device rejects it.** With
        cursor, region_ax_s and region_bx_s place the two cursors in seconds and
        region_linked moves them together.

        Amplitude method: amp_type is auto / manual; amp_top and amp_base are
        histogram / maxmin and only apply to the manual method.

        Statistics: statistics_enabled turns the statistics display on,
        statistics_count is the sample count (2-100000), and statistics_items
        enables statistics per measurement item — pass source in the same call,
        it is required. statistics_reset clears the history and is sent last.
        Read the results with get_measurement_statistics.
        histogram_enabled turns on the measurement histogram (the distribution of
        the most recently added measurement item); read it with
        get_measurement_histogram.

        source is "CH1"-"CH4" or "D0"-"D15" and selects what measure reads by
        default.
        """
        return control.configure_measurement(
            manager.require_scope(),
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

    @_register
    def get_measurement_histogram() -> dict:
        """Return the distribution of one measurement item over many acquisitions
        (the measurement histogram): stats.item names the item the device picked,
        then sum / peaks (hit counts), max, min, pk_pk,
        mean, median, mode, bin_width, sigma with *_unit. Positions whose meaning
        is undocumented are returned as-is in unlabeled; raw is always included.
        To choose the item: clear_measurements, measure only the item you want,
        then configure_measurement(histogram_enabled=true); otherwise the device
        may keep following an item that was already in its result list. Check
        stats.item. It accumulates while the scope runs.
        """
        return manager.require_scope().get_measurement_histogram()

    @_register
    def get_measurement_statistics(
        channel: str,
        measurements: list[str],
        types: list[str] | None = None,
        channel_b: str | None = None,
    ) -> dict:
        """Read statistics for measurement items: how much a value varies.

        Use this instead of capturing waveforms when you want to prove that a
        parameter drifts or occasionally goes out of range: deviation and the
        min/max spread answer that without transferring any waveform.

        types defaults to all of maximum / minimum / current / average /
        deviation / count. measurements uses the same item names as measure, and
        channel_b is required for the delay and phase items.

        **Enable the items first** with configure_measurement statistics_items,
        otherwise the device has nothing to report.
        """
        return service.get_measurement_statistics(
            manager.require_scope(), channel, measurements, types, channel_b
        )

    # -- シリアルデコード(tools.md 6章)-------------------------------------

    @_register
    def configure_decode(
        protocol: str,
        bus: int = 1,
        enabled: bool | None = None,
        event_table: bool | None = None,
        data_format: str | None = None,
        settings: dict | None = None,
    ) -> dict:
        """Configure a serial protocol decode bus. Omitted items are left unchanged.

        The bus count is model-dependent (get_capabilities decode_buses; 4 on MHO98).

        protocol is uart / i2c / spi / can / lin / parallel, plus i2s / flexray /
        m1553 when their license option is installed (rejected before sending
        otherwise).
        data_format is hex / ascii / dec / bin. Source values are "CH1"-"CH4",
        "D0"-"D15" or "off".

        settings keys per protocol (all optional):
        - uart: tx_source, rx_source, baud_bps, data_bits, parity (none/odd/even),
          stop_bits (1/1.5/2), endian (msb/lsb), polarity (positive/negative),
          tx_threshold_v, rx_threshold_v. Example: {"tx_source": "CH1",
          "baud_bps": 115200, "data_bits": 8, "parity": "none", "stop_bits": 1,
          "tx_threshold_v": 1.65}
        - i2c: scl_source, sda_source, swap_sda_scl, address_bits (7/8/10),
          scl_threshold_v, sda_threshold_v. Example: {"scl_source": "CH1",
          "sda_source": "CH2", "address_bits": 7}
        - spi: clk_source, clk_slope (rising/falling), mosi_source, miso_source,
          cs_source, cs_polarity (high/low), frame_mode (cs/timeout), timeout_s,
          data_bits (4-32), endian, polarity (high/low), clk_threshold_v,
          mosi_threshold_v, miso_threshold_v, cs_threshold_v. Example:
          {"clk_source": "CH1", "mosi_source": "CH2", "data_bits": 8}
        - can: source, signal_type (tx/rx/canh/canl/differential), baud_bps,
          sample_point_percent, threshold_v. Example: {"source": "CH1",
          "signal_type": "canh", "baud_bps": 500000}. For CAN-FD (needs the
          CAN-FD option) also fd_baud_bps (1000000-10000000, data phase) and
          fd_sample_point_percent (10-90)
        - lin: source, baud_bps, parity_enabled, standard (v1x/v2x/mixed),
          threshold_v. Example: {"source": "CH1", "baud_bps": 19200,
          "standard": "v2x"}
        - i2s: clock_source, data_source, ws_source, alignment (i2s/left/
          right), clock_slope (rising/falling), word_bits (4-32), receive_bits
          (4-32), ws_low (left/right), endian, polarity, clock_threshold_v,
          data_threshold_v, ws_threshold_v
        - flexray: source, baud_bps (2500000/5000000/10000000),
          sample_point_percent (10-90), signal_type (bp/bm/rt), channel (a/b),
          threshold_v
        - m1553: source, threshold_v
        - parallel: clk_source, clk_slope, bus (d7_d0/d15_d8/d15_d0/d0_d7/
          d8_d15/d0_d15/ch1-ch4/user), bus_width (1-16), bit_sources, endian,
          polarity. bus is the data source. Which end of a digital group is
          the MSB depends on endian: with endian "msb" the last-listed channel
          is the MSB, with "lsb" the first-listed one is (so for D15 as MSB use
          d8_d15 + msb or d15_d8 + lsb). bus_width and bit_sources only work while bus is "user" (the
          device rejects them otherwise), so set bus in the same call.
          bit_sources is a list of "CH1"-"CH4" / "D0"-"D15", one per data bit
          starting at bit 0, and no longer than bus_width. Example:
          {"bus": "user", "bus_width": 2, "bit_sources": ["CH1", "CH2"]}

        Set event_table=true (together with enabled=true) before reading the
        decoded results with get_decode_result.
        This only changes what the device displays and analyses: acquisition
        settings are untouched, so configure the channels and trigger separately.
        """
        return control.configure_decode(
            manager.require_scope(),
            bus,
            protocol,
            enabled=enabled,
            event_table=event_table,
            data_format=data_format,
            settings=settings,
        )

    @_register
    def get_decode_result(bus: int = 1, max_events: int | None = None) -> dict:
        """Read the decoded event table of a decode bus (bus 1-4).

        Call configure_decode with enabled=true and event_table=true first;
        otherwise no table is read and the reason is returned in warnings.
        Stop the acquisition (stop) before reading, or the table keeps changing
        between reads and is only a snapshot.

        The column names depend on the protocol and on the device (for example
        time_s, tx_rx, data, error for UART/RS232); read columns instead of
        assuming a fixed layout. time_s is in seconds relative to the trigger,
        and the other cells are strings formatted as the data_format of
        configure_decode selects (hex / ascii / dec / bin).

        max_events returns only the first N events; event_count is always the
        total number of events on the device before truncation.
        """
        return service.get_decode_result(manager.require_scope(), bus, max_events)

    # -- 信号発生(tools.md 7章)-------------------------------------------

    @_register
    def configure_afg(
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
        """Configure the built-in function generator (AFG). Omitted items are left unchanged.

        This never turns the generator output on or off. The output state is not
        touched at all, so nothing new reaches the wiring: a configured
        generator only emits a signal once its output is enabled with the
        separate, confirmation-gated tool enable_afg (and disable_afg turns it
        off again). Read the current output state with get_afg_state.

        channel is the generator channel (1 or 2 on MHO98; see get_capabilities
        afg_channels). Specify at least one item to change.

        waveform is sine / square / ramp / noise / dc / arb / exp_rise /
        exp_fall / ecg / gaussian / lorentz / haversine / sinc.
        amplitude_vpp is the peak-to-peak amplitude in volts (not the peak and
        not RMS), offset_v the DC offset in volts, frequency_hz the frequency in
        hertz, phase_deg the phase in degrees (0-360), duty_percent the duty
        cycle of the square wave (1-99) and symmetry_percent the symmetry of the
        ramp (0-100). Duty and symmetry are stored independently of the current
        waveform, so they can be set at any time.

        impedance is "highz" or "50" and is the GENERATOR's own output impedance
        setting, i.e. the load the amplitude is calibrated for. It has nothing to
        do with the oscilloscope input impedance of configure_channel.

        The frequency and amplitude limits depend on the installed options and
        on impedance, and the instrument clamps an out-of-range value silently
        (no error is reported): always compare applied (the read-back value)
        against requested. Writing a frequency while the waveform is dc or noise
        is rejected by the instrument.

        arb_file selects an existing arbitrary waveform file already stored on
        the instrument (local C:/... or USB D:/...), e.g. arb_file="D:/my.csv"
        together with waveform="arb". This server never creates, uploads or
        deletes instrument files - it only selects one that is already there.

        modulation configures AM/FM/PM (internal source only; there is no
        external modulation input). Give a dict with any of: enabled (bool),
        type ("am"/"fm"/"pm"), am_depth_percent (0-120), fm_deviation_hz (>0),
        pm_deviation_deg (0-360), frequency_hz (the MODULATING frequency, not
        the carrier - 2 mHz to 1 MHz), waveform (sine/square/triangle/upramp/
        dnramp/noise, the modulating waveform). frequency_hz and waveform are
        routed to the type given in the same call, or otherwise to whatever
        type is currently set on the instrument. The instrument silently
        ignores modulation parameter writes while modulation is off, so pass
        enabled=true together with the parameters (the server sends the
        enable before the parameters); parameters alone are rejected while
        modulation is off. Enabling modulation does NOT turn the output on,
        but if the output is already on, modulation takes effect immediately.
        """
        return control.configure_afg(
            manager.require_scope(),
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

    @_register
    def get_afg_state(channel: int | None = None) -> dict:
        """Return the function generator settings, including whether the output is on.

        With channel given, the settings of that channel are returned flat
        (channel, output, waveform, impedance, frequency_hz, amplitude_vpp,
        offset_v, phase_deg, duty_percent, symmetry_percent). With channel
        omitted, every generator channel is returned under channels, keyed by
        the channel number as a string: {"channels": {"1": {...}, "2": {...}}}.

        output tells whether the generator is currently driving its connector.
        Reading never changes it. modulation reports the modulation settings
        (enabled, type, the effective type's depth/deviation, frequency_hz,
        waveform). This is read-only: it costs about 14 queries per channel.
        """
        driver = manager.require_scope()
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

    @_register
    def enable_afg(channel: int = 1, confirm_token: str | None = None) -> dict:
        """DANGEROUS: turn the function generator output on (a real signal starts coming out).

        This is the only tool that makes the instrument drive a signal into
        whatever is wired to the generator output, so it needs the confirmation
        flow: the first call does not execute and returns a confirm_token, and
        only a second call carrying that confirm_token turns the output on.
        The token is bound to this channel, is single use, and expires.

        Before asking for confirmation, read the settings back with
        get_afg_state and show the human user what is about to be driven
        (waveform, frequency_hz, amplitude_vpp, offset_v) - those values take
        effect the instant the output turns on. Then ask the human user what is
        connected to the generator output and whether it is safe to drive it.
        Never confirm on your own, and never drive a live or powered circuit.

        Returns the settings of the channel in state, with output true.
        Turn the output off again with disable_afg.
        """
        return control.enable_afg(
            manager.require_scope(), manager.generation, channel, confirm_token
        )

    @_register
    def disable_afg(channel: int = 1) -> dict:
        """Turn the function generator output off immediately (no signal comes out any more).

        No confirmation is needed by design: stopping the output is always the
        safe direction, so it must never be blocked by the confirmation flow.
        Use it as soon as the measurement is done, and whenever the user asks
        for the signal to stop. The waveform settings are kept, so enable_afg
        drives the same signal again.

        Returns the settings of the channel in state, with output false.
        """
        return control.disable_afg(manager.require_scope(), channel)

    @_register
    def sync_afg_phase(channel: int = 1) -> dict:
        """Align the phase of both function generator channels to their preset settings.

        This re-applies both AFG channels' preset frequency and phase so their
        phases line up; it only has a visible effect when the two channels'
        frequencies are identical or one is an integer multiple of the other.
        It does not touch amplitude or output state (no confirmation needed).
        channel selects which channel's SCPI prefix issues the command, but
        both generator channels are affected.
        """
        return control.sync_afg_phase(manager.require_scope(), channel)

    # -- MATH演算(tools.md、Phase M1)--------------------------------------

    @_register
    def configure_math(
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
        """Configure a math (waveform arithmetic) trace. Omitted items are left unchanged.

        This computes a new trace inside the instrument from channels already
        being acquired; it changes nothing about the acquisition itself and
        drives no output. channel is the math trace 1-4 (see get_capabilities
        math_channels). Specify at least one item to change. Read the result
        back with get_math_state, and fetch the trace with
        capture_waveform(channel="MATH1").

        operator is add / subtract / multiply / divide / and / or / xor / not /
        fft / integrate / differentiate / sqrt / log10 / ln / exp / abs /
        lowpass / highpass / bandpass / bandstop / axb.

        source1 and source2 are the operands of the arithmetic operators:
        "CH1"-"CH4", "REF1"-"REF10", or another math trace "MATH1"-"MATH4".
        A math trace may only use a LOWER-numbered one (MATH2 can read MATH1,
        never MATH2 or MATH3), so cascade upwards.
        lsource1 and lsource2 are the operands of the logic operators
        (and / or / xor / not) and take "D0"-"D15" or "CH1"-"CH4" instead.
        scale is the vertical scale per division and offset_v the vertical
        offset in volts of the resulting trace; invert flips it vertically.

        fft is a dict for the fft operator, with any of: source (the input
        channel of the FFT - this is what selects it, not source1), window
        (rectangle / blackman / hanning / hamming / flattop / triangle), unit
        (vrms / db), mode (normal / average / maxhold), average_count (2-1000),
        scale and offset (vertical, in the unit above), freq_start_hz and
        freq_end_hz (the displayed span in hertz), search_enabled (bool, turns
        the instrument's peak table on), search_num (how many peaks),
        search_threshold and search_excursion (in the vertical unit), and
        search_order (amplitude / frequency). Read the peaks themselves back
        with get_math_state.

        filter is a dict for the lowpass / highpass / bandpass / bandstop
        operators, with any of: type (lowpass / highpass / bandpass /
        bandstop), w1_hz and w2_hz (the cut-off frequencies in hertz; w1 must
        be below w2 for bandpass and bandstop).

        Which parameters are valid depends on the operator, and the instrument
        enforces that: scale and offset_v do not exist for the logic operators
        or for fft (fft has its own scale and offset inside the fft dict), and
        a rejected write is reported as an error. Set the operator in the same
        call as its parameters. The device may snap values, so trust applied
        (the read-back value), not requested.
        """
        return control.configure_math(
            manager.require_scope(),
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

    @_register
    def get_math_state(channel: int | None = None) -> dict:
        """Return the math trace settings (channel, display, operator, sources).

        With channel given (1-4), that trace's settings are returned flat. With
        channel omitted, every math trace is returned under channels, keyed by
        the trace number as a string: {"channels": {"1": {...}, ..., "4": {...}}}.

        Only the keys that mean something for the current operator are read:
        scale and offset_v for the arithmetic operators, lsource1 and lsource2
        for the logic ones, an fft dict for the fft operator and a filter dict
        for the filter ones. With the fft operator and search_enabled true, the
        instrument's own peak table is returned in peaks, each entry having
        index, frequency_hz, amplitude and amplitude_unit (lines that could not
        be parsed are returned raw and noted in peak_warnings).

        This is read-only and never changes the display. It costs a few queries
        per trace (about 20 for an fft trace).
        """
        driver = manager.require_scope()
        if channel is not None:
            return driver.get_math_config(channel)
        # 非対応機では math_channels が 0。1本だけ問い合わせて
        # UNSUPPORTED_FEATURE を返させる(空dictを「正常」に見せない)
        count = driver.math_channels or 1
        return {
            "channels": {
                str(n): driver.get_math_config(n) for n in range(1, count + 1)
            }
        }

    # -- カーソル・計測器・ヒストグラム(tools.md、Phase M2)-----------------

    @_register
    def configure_cursor(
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
        """Configure the on-screen measurement cursors. Omitted items are left unchanged.

        This only moves the cursors the instrument draws over the trace: the
        acquisition is untouched and no output is driven. Read what the cursors
        report with get_cursor_measurement.

        mode is off / manual / track / xy. In manual mode both cursors are
        placed freely; in track mode they follow their source waveform.
        Positions and sources belong to the subtree of the ACTIVE mode: type
        and source are manual-only, source1 and source2 are track-only, and
        giving one to the other mode is rejected. When mode is omitted, the
        mode currently set on the instrument decides which subtree is written.
        While the mode is off or xy there is nowhere to write, so positions are
        rejected: mode="xy" is accepted as a mode (it is one the device
        supports) but its own position subtree is not exposed by this server.

        type is time / amplitude and selects what the manual cursors measure.
        source, source1 and source2 are "CH1"-"CH4", "MATH1"-"MATH4" or "NONE"
        (reference waveforms and digital channels are not valid cursor sources).

        ax and bx are the X positions of cursor A and B in seconds, ay and by
        their Y positions in volts.

        Specify at least one item to change. The device may snap values, so
        trust applied (the read-back value), not requested.
        """
        return control.configure_cursor(
            manager.require_scope(),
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

    @_register
    def get_cursor_measurement() -> dict:
        """Read what the cursors currently measure (positions and deltas).

        Returns mode and, from the active manual or track subtree, ax_s and
        bx_s (the X positions in seconds), ay_v and by_v (the Y positions in
        volts), xdelta_s and ydelta_v (cursor B minus cursor A) and ixdelta_hz
        (1/deltaX, the frequency that time difference corresponds to). A
        reading the instrument cannot produce (1/deltaX with deltaX = 0) is
        returned as null.

        While the cursor mode is off or xy there is nothing to read and only
        mode is returned; place the cursors with configure_cursor first.
        """
        return manager.require_scope().get_cursor_measurement()

    @_register
    def configure_meter(
        kind: str,
        enabled: bool | None = None,
        source: str | None = None,
        mode: str | None = None,
        digits: int | None = None,
        totalize_enabled: bool | None = None,
        clear_totalize: bool | None = None,
    ) -> dict:
        """Configure the frequency counter or the digital voltmeter. Omitted items are left unchanged.

        kind selects which one: "counter" or "dvm". Both only add a reading to
        the display; the acquisition is untouched and no output is driven. Read
        the value itself with get_meter_value.

        mode for the counter is frequency / period / totalize (totalize counts
        events instead of measuring a rate). mode for the dvm is ac_rms / dc /
        dc_rms (ac_rms is the RMS with the DC component removed, dc the
        average, dc_rms the RMS of the whole signal).

        source for the counter is "CH1"-"CH4" or a digital channel "D0"-"D15";
        the dvm accepts analog channels only. enabled turns the reading on.

        digits (the counter resolution, 3-6 digits) and totalize_enabled (the
        counter's totalize statistics) exist for the counter only. How they
        couple to the mode is enforced by the instrument, not host-side: digits
        is rejected while the mode is totalize, and totalize_enabled is invalid
        in totalize mode (it applies to frequency and period). A rejected write
        comes back as an error, so set the mode in the same call as the
        parameters that depend on it.

        clear_totalize=true clears the totalized count. It is sent after the
        settings, so a single call can switch to totalize and start counting
        from zero. It is a counter-only item and the instrument accepts it in
        totalize mode only.

        Specify at least one item to change. The device may snap values, so
        trust applied (the read-back value), not requested.
        """
        return control.configure_meter(
            manager.require_scope(),
            kind,
            enabled=enabled,
            source=source,
            mode=mode,
            digits=digits,
            totalize_enabled=totalize_enabled,
            clear_totalize=clear_totalize,
        )

    @_register
    def get_meter_value(kind: str) -> dict:
        """Read the current frequency counter or digital voltmeter value with its unit.

        kind is "counter" or "dvm". The unit depends on the mode, so value is
        returned together with the mode that produced it and the matching unit:
        Hz for frequency, s for period, counts for totalize, and V for every
        dvm mode. A reading the instrument cannot produce is returned as null.

        The meter's settings come back alongside the value: value is null while
        enabled is false, because a meter that is off has no reading to give,
        and source says what is being measured. Turn the meter on with
        configure_meter first.

        The counter needs a few seconds to settle after it is enabled: it reads
        0 or null for roughly the first three seconds even on a live signal,
        and only then starts returning the frequency. Wait about three seconds
        after enabling before trusting the reading, and treat a null or 0 right
        after configure_meter as "not settled yet" rather than as no signal.
        """
        return service.get_meter_value(manager.require_scope(), kind)

    @_register
    def configure_histogram(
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
        """Configure the waveform histogram. Omitted items are left unchanged.

        The histogram is a statistics display the instrument computes from the
        trace it is already acquiring: the acquisition is untouched and no
        output is driven. Read the statistics with get_histogram_result.

        type is horizontal (a histogram over time) or vertical (over voltage).
        source is an analog channel "CH1"-"CH4". height is the display height
        in divisions (1-4).

        left_s and right_s bound the histogram window in seconds, bottom_v and
        top_v in volts. left_s must be smaller than right_s, and bottom_v
        smaller than top_v. That is checked host-side only when both bounds of
        a pair are given in the same call; moving one bound alone past the
        current opposite bound is rejected by the instrument as an error, and
        the remedy is to send both bounds of the pair in one call.

        reset=true restarts the statistics. It is sent after the settings, so a
        single call can change the source and start collecting again.

        Specify at least one item to change. The device may snap values, so
        trust applied (the read-back value), not requested.
        """
        return control.configure_histogram(
            manager.require_scope(),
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

    @_register
    def get_histogram_result() -> dict:
        """Read the histogram statistics.

        raw is always present: the response line exactly as the instrument sent
        it, e.g. "[Sum:30.37khits, Max:1.562V, Min:-999.9mV, ...]". stats holds
        the same values parsed, keyed by the instrument's own labels in
        snake_case: sum, peaks, max, min, pk_pk, mean, median, mode, bin_width,
        sigma, mean_plus_sigma, mean_plus2_sigma, mean_plus3_sigma. Every value
        is a number in base units - SI prefixes are already applied, so
        "30.37khits" comes back as 30370.0 - and the unit of a value that has
        one is in the matching <key>_unit key ("hits", "V"); the sigma-multiple
        values are unitless and have no _unit key. warnings says so when part
        of the response could not be interpreted, and when the histogram is
        disabled: nothing is read in that case and raw comes back empty.

        Enable the histogram with configure_histogram first, and stop the
        acquisition (stop) before reading if you need a stable snapshot.
        """
        return manager.require_scope().get_histogram_result()

    # -- リファレンス波形(tools.md、Phase M3)------------------------------

    @_register
    def configure_reference(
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
        """Configure a reference waveform slot. Omitted items are left unchanged.

        A reference waveform is a copy of a trace stored inside the instrument
        and drawn over the live one, so a signal can be compared against a
        known-good capture. This only changes what the instrument displays and
        computes: the acquisition is untouched and no output is driven. ref is
        the slot 1-10 (see get_capabilities ref_channels). Read the result back
        with get_reference_state.

        source is what the slot shows and saves: "CH1"-"CH4", a math trace
        "MATH1"-"MATH4", or a digital channel "D0"-"D15". The programming
        guide says only a channel that is currently displayed may be selected,
        but this firmware accepts a channel whose display is off as well
        (measured), so the source is not restricted here.

        scale is the vertical scale per division and offset_v the vertical
        offset in volts, both of the stored trace. color is gray / green /
        blue / red / orange. label is the text drawn next to the trace
        (letters, digits, '_', '.', '+' and '-'; no spaces).

        label_display turns the labels on or off for EVERY reference waveform
        at once - it is a single global switch on the instrument, not a
        per-slot setting, so it is reported identically for every slot.

        save=true stores the current waveform of the source into this slot. It
        is sent last, after the settings in the same call, so the source is
        already selected. IT IS IRREVERSIBLE: whatever that slot held before is
        overwritten and lost, there is no undo, and there is no way to check
        beforehand whether the slot already holds a capture. Ask the human user
        before overwriting a slot they may still need.

        reset=true restores the slot's default vertical scale and offset. It is
        sent first, before the settings in the same call, so scale and offset_v
        given together with it survive. It does not erase a stored waveform.

        Specify at least one item to change. The device may snap values, so
        trust applied (the read-back value), not requested.

        Reference waveforms cannot be downloaded: :WAVeform:SOURce does not
        accept them. To compare numerically on the host, subtract with
        configure_math(operator="subtract", source1="CH1", source2="REF1") and
        fetch the result with capture_waveform(channel="MATH1").
        """
        return control.configure_reference(
            manager.require_scope(),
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

    @_register
    def get_reference_state(ref: int | None = None) -> dict:
        """Return the reference waveform settings (source, scale, offset, color, label).

        With ref given (1-10), that slot's settings are returned flat. With ref
        omitted, every slot is returned under channels, keyed by the slot
        number as a string: {"channels": {"1": {...}, ..., "10": {...}}}.

        label_display is the instrument's single global label switch, so it has
        the same value in every slot. Whether a slot actually holds a stored
        waveform cannot be read: the instrument has no query for it.

        This is read-only and never changes the display. It costs six queries
        per slot.
        """
        driver = manager.require_scope()
        if ref is not None:
            return driver.get_reference_config(ref)
        # 非対応機では ref_channels が 0。1枠だけ問い合わせて
        # UNSUPPORTED_FEATURE を返させる(空dictを「正常」に見せない)
        count = driver.ref_channels or 1
        return {
            "channels": {
                str(n): driver.get_reference_config(n) for n in range(1, count + 1)
            }
        }

    # -- Acquisition(tools.md 4章)-----------------------------------------

    @_register
    def run() -> dict:
        """Start waveform acquisition (continuous run)."""
        return control.run(manager.require_scope())

    @_register
    def stop() -> dict:
        """Stop waveform acquisition (freezes the waveform on screen)."""
        return control.stop(manager.require_scope())

    @_register
    def single(wait_s: float | None = None) -> dict:
        """Perform a single-shot acquisition (triggers once, then stops).

        Without wait_s this returns immediately, usually with trigger_status
        "WAIT" (armed, waiting for a trigger). Pass wait_s (seconds, up to 60)
        to wait until the capture finishes: completed is true once the scope
        reports "STOP", false if wait_s ran out first (not an error). If it
        never triggers, call force_trigger to capture anyway.
        Other calls (stop, force_trigger, reads) can run while this waits; if
        one of them stops or restarts the acquisition, the wait ends with
        interrupted=true and completed=false (the STOP, if any, is not this
        capture's own trigger).
        """
        return control.single(manager.require_scope(), wait_s)

    @_register
    def force_trigger(wait_s: float | None = None) -> dict:
        """Force one trigger now, even if the trigger condition is not met.

        Use it to finish a single capture that is stuck waiting ("WAIT"), or to
        check that the channels show anything at all. The scope takes a moment
        to stop, so pass wait_s (e.g. 1.0) to wait for "STOP"; completed tells
        whether it did. In continuous run it only captures one extra frame.
        """
        return control.force_trigger(manager.require_scope(), wait_s)

    @_register
    def configure_autoset(
        peak_priority: bool | None = None,
        enabled_channels_only: bool | None = None,
        overlay: bool | None = None,
        keep_coupling: bool | None = None,
    ) -> dict:
        """Set how Auto Setup behaves, without running it. Omitted items are left
        unchanged. Set these before calling autoset to avoid surprises:
        enabled_channels_only=true keeps autoset from turning off channels that
        show no signal; keep_coupling=true keeps each channel's coupling instead
        of resetting it to DC; overlay=false stacks channels top to bottom instead
        of overlaying them; peak_priority favours the peak-to-peak range for
        offset signals. Read the current values in get_capabilities (hardware).
        """
        return control.configure_autoset(
            manager.require_scope(),
            peak_priority=peak_priority,
            enabled_channels_only=enabled_channels_only,
            overlay=overlay,
            keep_coupling=keep_coupling,
        )

    @_register
    def configure_display(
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
        """Change how waveforms are drawn on the screen. Omitted items are left
        unchanged. persistence keeps old traces on screen: "min", "0.1", "0.2",
        "0.5", "1", "2", "5", "10" (seconds) or "infinite" (glitches stay visible
        for a later capture_screenshot; pass clear=true to start over).
        wave_brightness is 1-100, grid "full" / "half" / "none", grid_brightness
        and cursor_brightness 0-100. color_grade colours traces by how often they
        occur; freeze holds the displayed waveform; rulers and ruler_tracking show
        the scale rulers and make them follow the waveform. clear=true erases the
        traces after the settings. Read the current values with get_display.
        """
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
        return control.configure_display(manager.require_scope(), clear=clear, **settings)

    @_register
    def get_display() -> dict:
        """Read the display settings (persistence, brightness, grid, rulers,
        colour grade, freeze)."""
        return manager.require_scope().get_display()

    @_register
    def configure_bode_plot(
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
        """Set up a bode plot (frequency response measured with the built-in
        generator) without running it. Omitted items are left unchanged.
        sweep_type "log" / "linear"; input_channel / output_channel are the
        channels on the circuit's input and output (they must differ); start_hz
        10 Hz-3 MHz, stop_hz 100 Hz-30 MHz (stop_hz at least 10x start_hz);
        points_per_decade 10-100; amplitude_v 0.02-10 V (sweep amplitude);
        gain_curve / phase_curve show the curves. Nothing can change while the
        sweep runs (stop_bode_plot first). Then run_bode_plot.
        """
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
        return control.configure_bode_plot(manager.require_scope(), **settings)

    @_register
    def get_bode_plot() -> dict:
        """Read the bode plot settings and whether it is enabled / sweeping. The
        gain and phase results are only drawn on the screen (capture_screenshot)."""
        return manager.require_scope().get_bode_plot()

    @_register
    def run_bode_plot(confirm_token: str | None = None) -> dict:
        """Start the bode plot sweep. The built-in generator drives a swept sine
        into whatever is connected to the AFG output, and the scope changes the
        channel scales/coupling, timebase and memory depth and turns the AFG
        outputs off. Call save_setup first to bring settings back later.

        It needs the confirmation flow: the first call does not execute and
        returns a confirm_token, so ask the human user (is the circuit wired and
        safe for the signal?) and then call again with that confirm_token. The
        sweep takes about 1.5 s per point; look at the result with
        capture_screenshot and finish with stop_bode_plot.
        """
        return control.run_bode_plot(manager.require_scope(), manager.generation, confirm_token)

    @_register
    def stop_bode_plot() -> dict:
        """Stop the bode plot sweep and turn the bode plot off. Settings changed by
        the bode plot stay changed (use restore_setup) and the AFG outputs stay off."""
        return control.stop_bode_plot(manager.require_scope())

    @_register
    def configure_recording(
        enabled: bool | None = None,
        frames: int | str | None = None,
        interval_s: float | None = None,
        completion_beep: bool | None = None,
    ) -> dict:
        """Set up waveform recording (the scope keeps a history of captured frames
        that can be read back later). Omitted items are left unchanged. frames is
        how many triggered frames to keep (1 up to max_frames from get_recording,
        which depends on the memory depth) or "max"; interval_s is the gap between
        frames (10e-9 to 1 s). Turning recording on again discards the frames
        recorded before. completion_beep turns the beep at the end of a recording
        on or off. Then call record(action="start").
        """
        return control.configure_recording(
            manager.require_scope(),
            enabled=enabled,
            frames=frames,
            interval_s=interval_s,
            completion_beep=completion_beep,
        )

    @_register
    def configure_beeper(enabled: bool) -> dict:
        """Turn the instrument's beeper (key and alert sounds) on or off. The beep
        at the end of a recording is set separately with
        configure_recording(completion_beep=...). The current state is in
        get_capabilities (hardware.beeper)."""
        return control.configure_beeper(manager.require_scope(), enabled)

    @_register
    def record(action: str, wait_s: float | None = None) -> dict:
        """Start or stop waveform recording (action "start" or "stop"). Recording
        must be enabled first (configure_recording). Pass wait_s to wait until all
        frames are recorded; completed tells whether it finished. When recording
        ends the acquisition stops; call run to resume live capture. Read a
        recorded frame with select_recorded_frame, then capture_waveform or
        analyze_waveform.
        """
        return control.record(manager.require_scope(), action, wait_s)

    @_register
    def get_recording() -> dict:
        """Read the recording state: whether it is enabled or running, the frame
        count and interval settings, completion_beep, max_frames (what fits in memory),
        recorded_frames, and the selected frame with its time stamp in seconds
        (relative to the first frame).
        """
        return manager.require_scope().get_recording()

    @_register
    def select_recorded_frame(frame: int) -> dict:
        """Select a recorded frame (1 to recorded_frames). After this,
        capture_waveform and analyze_waveform read that frame instead of the live
        waveform, so you can look back at what happened earlier. Returns the frame
        and its time stamp in seconds from the first frame. Call run to go back to
        live capture.
        """
        return control.select_recorded_frame(manager.require_scope(), frame)

    @_register
    def configure_logic_analyzer(
        enabled: bool | None = None,
        pods: dict | None = None,
        channels: dict | None = None,
        active: str | None = None,
        autosort: str | None = None,
        size: str | None = None,
    ) -> dict:
        """Set up the logic analyzer (digital channels D0-D15). Omitted items are
        left unchanged. pods sets each channel group: {"1": {"enabled": true,
        "threshold_v": 1.65}} (POD1 = D0-D7, POD2 = D8-D15; threshold -15 to 15 V,
        use about half the logic supply, e.g. 1.65 for 3.3 V logic). Turning a pod
        on or off turns all its 8 channels on or off. channels sets single
        channels after the pods: {"D3": {"enabled": false, "label": "SDA"}}
        (label: letters, digits, _ . + -). active picks the highlighted channel,
        autosort is "d0_d15" or "d15_d0" (top to bottom), size is "small",
        "medium" or "large" (large needs 8 or fewer enabled channels). The
        digital waveform data itself cannot be downloaded; observe it with
        configure_decode (sources D0-D15), triggers, the counter or a screenshot.
        """
        return control.configure_logic_analyzer(
            manager.require_scope(),
            enabled=enabled,
            pods=pods,
            channels=channels,
            active=active,
            autosort=autosort,
            size=size,
        )

    @_register
    def get_logic_analyzer() -> dict:
        """Read the logic analyzer setup: whether it is on, each pod's on/off and
        threshold, each channel's on/off and label, the active channel, the order
        and the size. While the logic analyzer is off, every pod and channel
        reads as off (they come back when it is turned on again).
        """
        return manager.require_scope().get_logic_analyzer()

    @_register
    def save_setup(path: str | None = None) -> dict:
        """Save the whole instrument setup to a file on the host (default name
        scope_setup_<time with milliseconds>.stp in the default directory). Use it before changing
        many settings, so restore_setup can bring them back. The file is a binary
        blob specific to this model; it is not human readable.
        """
        driver = manager.require_scope()
        # ミリ秒まで含める(同じ秒に続けて保存しても上書きしない。スクリーンショットと同じ)
        stem = "scope_setup_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        target = service.resolve_write_path(path, resolved_config, stem, "stp")
        data = driver.read_setup()
        target.write_bytes(data)
        return {"saved_path": str(target), "size_bytes": len(data)}

    @_register
    def restore_setup(path: str, confirm_token: str | None = None) -> dict:
        """Restore the whole instrument setup from a file saved with save_setup.

        This replaces every current setting, so it needs the confirmation flow:
        the first call does not execute and returns a confirm_token, so ask the
        human user whether to proceed and then call again with the same path plus
        that confirm_token. Before anything is sent, the file's header (length and
        CRC32) is checked, which rejects other kinds of files and damaged ones.
        The check cannot tell which model saved the file, so only restore files
        that save_setup wrote from this instrument.
        """
        driver = manager.require_scope()
        source = service.resolve_read_path(path, resolved_config)
        # 上限+1バイトまでしか読まない(stat→readの間にファイルが伸びても巨大な読込をしない)
        with source.open("rb") as f:
            data = f.read(SETUP_MAX_BYTES + 1)
        if len(data) > SETUP_MAX_BYTES:
            raise ScopeError(
                ErrorCode.INVALID_PARAMETER,
                f"the file is too large to be a setup file (more than {SETUP_MAX_BYTES} bytes)",
                {"path": str(source), "max": SETUP_MAX_BYTES},
            )
        return control.restore_setup(
            driver, manager.generation, str(source), data, confirm_token
        )

    @_register
    def set_device_clock(
        time: str | None = None,
        utc_offset: str | None = None,
        confirm_token: str | None = None,
    ) -> dict:
        """Set the instrument's date and time (it has no timezone; it keeps a
        wall-clock time). By default it is synced to the host clock while keeping
        the instrument's current timezone (inferred from the present offset; check
        get_capabilities clock first). Pass utc_offset ("+09:00") to set that
        timezone, or time ("2026-01-31T12:00:00") to set an exact wall-clock time.

        This changes a global setting, so it needs the confirmation flow: the
        first call does not execute and returns a confirm_token, so ask the human
        user whether to proceed and then call again with the same arguments plus
        that confirm_token.
        """
        return control.set_device_clock(
            manager.require_scope(),
            manager.generation,
            time=time,
            utc_offset=utc_offset,
            confirm_token=confirm_token,
        )

    @_register
    def autoset(confirm_token: str | None = None) -> dict:
        """Run Auto Setup (autoscale).

        This changes the current settings substantially (vertical scale,
        timebase and trigger are auto-adjusted and the previous settings are
        lost), so it needs the confirmation flow: the first call does not
        execute and returns a confirm_token, so ask the human user whether to
        proceed and then call again with that confirm_token.
        After execution the changed main settings are returned in state.
        """
        return control.autoset(
            manager.require_scope(), manager.generation, confirm_token
        )

    return server


# --------------------------------------------------------------------------
# エントリポイント
# --------------------------------------------------------------------------


def main() -> int:
    """stdioでサーバーを起動する。設定エラーは stderr へ出して終了する。"""
    try:
        server = create_server()
    except ScopeError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
        return 1
    server.run()
    return 0
