"""Muse CLI 用の Tool ディスパッチ(読み取り専用 Tool のみ)。

MCP サーバー(server.py)の Tool 本体は service / driver 層への薄い委譲なので、
本モジュールは同じ委譲を CLI から呼べる形に写した対応表を持つ。MCP SDK には
依存しない(server.py の関数を import しない。設計: docs/muse-integration.md)。

対応範囲は段階的に広げる:
- 本モジュール(PR-1): READ_ONLY Tool のみ
- SAFE_WRITE 以降は後続 PR で追加し、未対応 Tool は `call_tool` が
  INVALID_PARAMETER で明示する(黙って成功扱いにしない)。
  対応漏れの検出は tests/test_cli_parity.py が担う
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import Any

from . import service
from .config import Config
from .errors import ErrorCode, ScopeError
from .service import ConnectionManager, ConnectionStatus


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


class CliSession:
    """1回の CLI 実行が保持する接続セッション。

    `manager` は接続の生存管理、`config` は保存先などの解決に使う。
    Tool 本体は `require_scope()` でドライバを得る(server.py と同じ規約)。
    """

    def __init__(self, config: Config, manager: ConnectionManager) -> None:
        self.config = config
        self.manager = manager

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

#: 現時点で CLI が対応する Tool 名の集合(後続 PR で広げる)
DISPATCH: dict[str, str] = dict(READ_ONLY_DISPATCH)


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
    method = getattr(session, method_name)
    try:
        return method(**args)
    except TypeError as exc:
        raise ScopeError(
            ErrorCode.INVALID_PARAMETER,
            f"Invalid arguments for tool {tool!r}: {exc}",
            {"tool": tool},
        ) from exc
