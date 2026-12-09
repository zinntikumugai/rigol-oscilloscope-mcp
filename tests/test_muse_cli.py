"""muse_cli / cli_dispatch のテスト(FakeScope のみ、実機不要)。

CLI は「1実行 = 1セッション」で、注入した ConnectionManager(FakeTransport)
に対して接続 → 操作 → 切断までを行う。返却は (終了コード, 結果 dict) で、
stdout には触らない execute() を通して検証する。
"""

import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from rigol_oscilloscope_mcp.config import Config
from rigol_oscilloscope_mcp.muse_cli import execute
from rigol_oscilloscope_mcp.service import ConnectionManager
from rigol_oscilloscope_mcp.testing import FakeScope, FakeTransport

ADDRESS = "192.0.2.10"  # TEST-NET-1(実接続は FakeTransport が肩代わりする)
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@pytest.fixture
def config(tmp_path: Path) -> Config:
    root = tmp_path.resolve()
    return Config(screenshot_dir=root, allowed_dirs=(root,), audit_log=None)


@pytest.fixture
def manager(config: Config) -> ConnectionManager:
    scope = FakeScope()

    def factory(transport: str, address: str, port: int, timeout_s: float) -> FakeTransport:
        return FakeTransport(scope)

    return ConnectionManager(config, transport_factory=factory)


def lock_path(config: Config) -> Path:
    """テスト用のロックファイル(テストごとに tmp_path 配下へ隔離する)。"""
    return config.screenshot_dir / "rigol-muse-test.lock"


def run_cli(manager: ConnectionManager, config: Config, *argv: str) -> tuple[int, dict]:
    return execute(
        ["--address", ADDRESS, *argv],
        config=config,
        manager=manager,
        lock_path=lock_path(config),
    )


# --------------------------------------------------------------------------
# call(汎用 dispatch)
# --------------------------------------------------------------------------


def test_call_scope_identify(manager: ConnectionManager, config: Config) -> None:
    code, result = run_cli(manager, config, "call", "scope_identify")
    assert code == 0
    assert result["connected"] is True
    assert result["idn"]["model"] == "MHO98"
    assert result["profile"] == {"name": "mho98", "confidence": "verified"}


def test_call_get_state_sections(manager: ConnectionManager, config: Config) -> None:
    code, result = run_cli(
        manager, config, "call", "get_state", "--args", '{"sections": ["trigger"]}'
    )
    assert code == 0
    assert "trigger" in result
    assert "channels" not in result


def test_call_measure(manager: ConnectionManager, config: Config) -> None:
    code, result = run_cli(
        manager,
        config,
        "call",
        "measure",
        "--args",
        '{"channel": "CH1", "measurements": ["frequency", "vpp"]}',
    )
    assert code == 0
    assert result["channel"] == "CH1"
    assert "frequency_hz" in result["values"]


def test_call_unknown_tool(manager: ConnectionManager, config: Config) -> None:
    code, result = run_cli(manager, config, "call", "no_such_tool")
    assert code == 1
    assert result["error"] is True
    assert result["code"] == "INVALID_PARAMETER"


def test_call_restricted_tool_requires_approval(
    manager: ConnectionManager, config: Config
) -> None:
    """RESTRICTED Tool は承認フラグなしでは終了コード 2 で拒否する。"""
    code, result = run_cli(
        manager,
        config,
        "call",
        "restore_setup",
        "--args",
        '{"path": "scope_setup.stp"}',
    )
    assert code == 2
    assert result["error"] is True
    assert result["code"] == "APPROVAL_REQUIRED"
    assert result["detail"]["required_flag"] == "--allow-restricted"
    assert result["detail"]["scpi_sent"] is False
    assert manager.status().connected is False


def test_call_bad_json_args(manager: ConnectionManager, config: Config) -> None:
    code, result = run_cli(manager, config, "call", "get_state", "--args", "{oops")
    assert code == 1
    assert result["code"] == "INVALID_PARAMETER"


def test_call_dangerous_tool_bad_json_still_approval_required(
    manager: ConnectionManager, config: Config
) -> None:
    """DANGEROUS 固定 Tool は --args の JSON が壊れていても承認不足が先。

    enable_afg は引数に依存せず DANGEROUS 固定クラスなので、Tool 名
    だけで承認判定できる。JSON パースエラー(INVALID_PARAMETER)では
    なく APPROVAL_REQUIRED(終了コード 2)を返し、接続もしない。
    """
    code, result = run_cli(manager, config, "call", "enable_afg", "--args", "{oops")
    assert code == 2
    assert result["error"] is True
    assert result["code"] == "APPROVAL_REQUIRED"
    assert result["detail"]["required_flag"] == "--allow-dangerous"
    assert result["detail"]["scpi_sent"] is False
    assert manager.status().connected is False


def test_call_restricted_tool_bad_json_still_approval_required(
    manager: ConnectionManager, config: Config
) -> None:
    """RESTRICTED 固定 Tool でも、壊れた JSON より承認不足が先に返る。"""
    code, result = run_cli(manager, config, "call", "restore_setup", "--args", "{oops")
    assert code == 2
    assert result["error"] is True
    assert result["code"] == "APPROVAL_REQUIRED"
    assert result["detail"]["required_flag"] == "--allow-restricted"
    assert result["detail"]["scpi_sent"] is False
    assert manager.status().connected is False


@pytest.mark.parametrize("raw", ["[]", "null", "false", "0", '"text"', "[1]"])
def test_call_non_object_args_rejected(
    manager: ConnectionManager, config: Config, raw: str
) -> None:
    """--args は JSON オブジェクト必須。falsey な非オブジェクトも拒否する。"""
    code, result = run_cli(
        manager, config, "call", "scope_identify", "--args", raw
    )
    assert code == 1
    assert result["error"] is True
    assert result["code"] == "INVALID_PARAMETER"


def test_call_bad_argument_name(manager: ConnectionManager, config: Config) -> None:
    code, result = run_cli(
        manager, config, "call", "get_channel", "--args", '{"ch": "CH1"}'
    )
    assert code == 1
    assert result["code"] == "INVALID_PARAMETER"


# --------------------------------------------------------------------------
# 複合コマンド
# --------------------------------------------------------------------------


def test_inspect(manager: ConnectionManager, config: Config) -> None:
    code, result = run_cli(manager, config, "inspect")
    assert code == 0
    assert result["connection"]["connected"] is True
    assert result["capabilities"]["profile"]["name"] == "mho98"
    assert "channels" in result["state"]


def test_inspect_sections_with_spaces(
    manager: ConnectionManager, config: Config
) -> None:
    """--sections は他のカンマ区切りオプション同様に空白を許容する。"""
    code, result = run_cli(
        manager, config, "inspect", "--sections", "channels, trigger"
    )
    assert code == 0
    assert "trigger" in result["state"]
    assert "timebase" not in result["state"]


def test_measure_command(manager: ConnectionManager, config: Config) -> None:
    code, result = run_cli(
        manager,
        config,
        "measure",
        "--channel",
        "CH1",
        "--measurements",
        "frequency,vpp",
    )
    assert code == 0
    assert "measurement" in result


def test_capture_command(
    manager: ConnectionManager, config: Config, tmp_path: Path
) -> None:
    code, result = run_cli(
        manager, config, "capture", "--channel", "CH1", "--analyses", "stats"
    )
    assert code == 0
    saved = Path(result["screenshot"]["saved_path"])
    assert saved.is_file()
    assert saved.read_bytes().startswith(PNG_MAGIC)
    assert "waveform" in result
    assert "analysis" in result


def test_disconnect_after_run(manager: ConnectionManager, config: Config) -> None:
    code, _ = run_cli(manager, config, "call", "scope_identify")
    assert code == 0
    assert manager.status().connected is False


# --------------------------------------------------------------------------
# CLI 枠組み(引数パース・設定解決のエラーも JSON 契約を守る)
# --------------------------------------------------------------------------


def test_help_is_not_an_error_and_stdout_stays_json(capsys) -> None:
    """--help はエラー扱いにせず、stdout は JSON 1つだけ(ヘルプ本文は stderr)。"""
    from rigol_oscilloscope_mcp.muse_cli import main

    code = main(["--help"])
    captured = capsys.readouterr()
    assert code == 0
    payload = json.loads(captured.out)
    assert payload.get("error") is not True
    assert "usage" in captured.err.lower()


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "0", "-1"])
def test_timeout_s_must_be_finite_positive(
    manager: ConnectionManager, config: Config, value: str
) -> None:
    """--timeout-s の非有限・非正の値は INTERNAL_ERROR でなく INVALID_PARAMETER。"""
    code, result = execute(
        ["--timeout-s", value, "--address", ADDRESS, "call", "scope_identify"],
        config=config,
        manager=manager,
        lock_path=lock_path(config),
    )
    assert code == 1
    assert result["error"] is True
    assert result["code"] == "INVALID_PARAMETER"
    assert manager.status().connected is False


@pytest.mark.parametrize("value", ["0", "-1", "65536", "70000"])
def test_port_must_be_in_range(
    manager: ConnectionManager, config: Config, value: str
) -> None:
    """--port の範囲外は接続段の DEVICE 系でなく INVALID_PARAMETER。

    config 由来のポートは load_config が 1-65535 を検証するが、CLI 引数は
    そちらを通らないため、execute() の入口でも検証する。
    """
    code, result = execute(
        ["--port", value, "--address", ADDRESS, "call", "scope_identify"],
        config=config,
        manager=manager,
        lock_path=lock_path(config),
    )
    assert code == 1
    assert result["error"] is True
    assert result["code"] == "INVALID_PARAMETER"
    assert manager.status().connected is False


def test_port_in_range_is_accepted(
    manager: ConnectionManager, config: Config
) -> None:
    code, result = run_cli(
        manager, config, "--port", "5555", "call", "scope_identify"
    )
    assert code == 0
    assert result["connected"] is True


def test_capture_analysis_note(
    manager: ConnectionManager, config: Config
) -> None:
    """--analyses 付き capture は解析が別アクイジションの注記を返す。"""
    code, result = run_cli(
        manager, config, "capture", "--channel", "CH1", "--analyses", "stats"
    )
    assert code == 0
    assert "separate acquisition" in result["analysis_note"]

    code, result = run_cli(manager, config, "capture", "--channel", "CH1")
    assert code == 0
    assert "analysis_note" not in result


def test_invalid_env_config_returns_json_error(monkeypatch) -> None:
    """環境変数の設定値が不正でも traceback でなく機械可読エラーを返す。"""
    monkeypatch.setenv("RIGOL_MCP_TIMEOUT_S", "not-a-number")
    code, result = execute(["--address", ADDRESS, "call", "scope_identify"])
    assert code == 1
    assert result["error"] is True
    assert result["code"] == "INVALID_PARAMETER"


# --------------------------------------------------------------------------
# プロセスとしての起動(FakeScope 環境変数)
# --------------------------------------------------------------------------


def test_module_main_with_fake_scope(tmp_path: Path) -> None:
    env = {
        "RIGOL_MCP_FAKE": "1",
        "RIGOL_MCP_SCREENSHOT_DIR": str(tmp_path),
        "RIGOL_MCP_AUDIT_LOG": "off",
        "PATH": "/usr/bin:/bin",
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "rigol_oscilloscope_mcp.muse_cli",
            "--address",
            ADDRESS,
            "call",
            "scope_identify",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["connected"] is True
    assert payload["idn"]["model"] == "MHO98"


# --------------------------------------------------------------------------
# SAFE_WRITE dispatch(PR-2)
# --------------------------------------------------------------------------


def call_json(
    manager: ConnectionManager, config: Config, tool: str, args: dict
) -> tuple[int, dict]:
    return run_cli(manager, config, "call", tool, "--args", json.dumps(args))


def test_call_configure_channel(manager: ConnectionManager, config: Config) -> None:
    code, result = call_json(
        manager,
        config,
        "configure_channel",
        {"channel": "CH1", "enabled": True, "scale_v_per_div": 2.0},
    )
    assert code == 0
    assert result["applied"]["scale_v_per_div"] == 2.0

    code, result = call_json(manager, config, "get_channel", {"channel": "CH1"})
    assert code == 0
    assert result["scale_v_per_div"] == 2.0


def test_call_configure_channel_impedance_1m_is_safe_write(
    manager: ConnectionManager, config: Config
) -> None:
    code, result = call_json(
        manager, config, "configure_channel", {"channel": "CH1", "impedance": "1M"}
    )
    assert code == 0
    assert result["applied"]["impedance"] == "1M"


@pytest.mark.parametrize("impedance", ["50", " 50 "])
def test_call_configure_channel_impedance_50_rejected(
    manager: ConnectionManager, config: Config, impedance: str
) -> None:
    """impedance="50" は RESTRICTED_WRITE へ昇格するので承認が要る。

    承認フラグなしでは SCPI を送らず、終了コード 2 で弾く。表記ゆれ
    (前後空白)も ControlService と同じ判定で昇格として扱う。
    拒否の前後で機器のインピーダンスが変わっていないことも確認する。
    """
    code, before = call_json(manager, config, "get_channel", {"channel": "CH1"})
    assert code == 0

    code, result = call_json(
        manager,
        config,
        "configure_channel",
        {"channel": "CH1", "impedance": impedance},
    )
    assert code == 2
    assert result["error"] is True
    assert result["code"] == "APPROVAL_REQUIRED"
    assert result["detail"]["escalated_to"] == "RESTRICTED_WRITE"
    assert result["detail"]["scpi_sent"] is False

    code, after = call_json(manager, config, "get_channel", {"channel": "CH1"})
    assert code == 0
    assert after["impedance"] == before["impedance"]


@pytest.mark.parametrize("impedance", [50, 50.0, True])
def test_call_configure_channel_impedance_non_string_rejected(
    manager: ConnectionManager, config: Config, impedance: object
) -> None:
    """文字列でない impedance は型として弾く。

    数値の 50 は `_is_restricted_impedance` では false になる一方、
    ControlService の setter が `str(v)` 変換して 50Ω 設定を送ってしまう
    (承認なしの昇格迂回)。昇格ではなく型エラーとして拒否し、機器の
    インピーダンスが変わっていないことも確認する。
    """
    code, before = call_json(manager, config, "get_channel", {"channel": "CH1"})
    assert code == 0

    code, result = call_json(
        manager,
        config,
        "configure_channel",
        {"channel": "CH1", "impedance": impedance},
    )
    assert code == 1
    assert result["error"] is True
    assert result["code"] == "INVALID_PARAMETER"
    assert "escalated_to" not in result["detail"]

    code, after = call_json(manager, config, "get_channel", {"channel": "CH1"})
    assert code == 0
    assert after["impedance"] == before["impedance"]


def test_call_configure_channel_impedance_50ohm_suffix_rejected(
    manager: ConnectionManager, config: Config
) -> None:
    """ "50Ω" 表記は driver の選択肢("1M" / "50")に無いので弾かれる。

    静的検証は素通しでも、driver の選択肢検証が送信前に止めること
    (解釈が共通層と一致すること)を確認する。
    """
    code, before = call_json(manager, config, "get_channel", {"channel": "CH1"})
    assert code == 0

    code, result = call_json(
        manager,
        config,
        "configure_channel",
        {"channel": "CH1", "impedance": "50Ω"},
    )
    assert code == 1
    assert result["code"] == "INVALID_PARAMETER"

    code, after = call_json(manager, config, "get_channel", {"channel": "CH1"})
    assert code == 0
    assert after["impedance"] == before["impedance"]


def test_call_missing_required_argument_rejected_before_connect(
    manager: ConnectionManager, config: Config
) -> None:
    """必須引数の欠落は、接続する前に静的検証で弾く。"""
    code, result = call_json(
        manager, config, "configure_channel", {"enabled": True}
    )
    assert code == 1
    assert result["code"] == "INVALID_PARAMETER"
    assert manager.status().connected is False


def test_call_wrong_type_argument_rejected_before_connect(
    manager: ConnectionManager, config: Config
) -> None:
    """型注釈に合わない値(数値引数へ文字列)は、接続する前に弾く。"""
    code, result = call_json(
        manager,
        config,
        "configure_channel",
        {"channel": "CH1", "scale_v_per_div": "2"},
    )
    assert code == 1
    assert result["code"] == "INVALID_PARAMETER"
    assert manager.status().connected is False


def test_call_configure_channel_confirm_token_rejected(
    manager: ConnectionManager, config: Config
) -> None:
    """CLI は confirm トークンを受け付けない(承認は PR-3 のフラグ方式)。"""
    code, result = call_json(
        manager,
        config,
        "configure_channel",
        {"channel": "CH1", "enabled": True, "confirm_token": "anything"},
    )
    assert code == 1
    assert result["code"] == "INVALID_PARAMETER"


#: SAFE_WRITE の代表ケース(最小引数で成功するもの)。全 Tool の対応自体は
#: test_cli_parity.py が機械検出するので、ここは実行経路のスモークに絞る
SAFE_WRITE_SMOKE: list[tuple[str, dict]] = [
    ("configure_timebase", {"scale_s_per_div": 0.001}),
    ("configure_trigger", {"type": "edge", "source": "CH1", "level_v": 1.0}),
    ("configure_acquisition", {"mode": "normal"}),
    ("configure_measurement", {"source": "CH1", "statistics_enabled": True}),
    ("clear_measurements", {}),
    ("run", {}),
    ("stop", {}),
    ("single", {"wait_s": 0.2}),
    ("force_trigger", {"wait_s": 0.2}),
    ("configure_search", {"enabled": False}),
    ("configure_mask", {"enabled": False}),
    ("configure_autoset", {"peak_priority": True}),
    ("configure_display", {"grid": "full"}),
    ("configure_bode_plot", {"start_hz": 100.0, "stop_hz": 10000.0}),
    ("stop_bode_plot", {}),
    ("configure_recording", {"enabled": False}),
    ("configure_beeper", {"enabled": True}),
    ("configure_logic_analyzer", {"enabled": False}),
    (
        "configure_decode",
        {"protocol": "uart", "settings": {"tx_source": "CH1", "baud_bps": 115200}},
    ),
    ("configure_afg", {"channel": 1, "waveform": "sine", "frequency_hz": 1000.0}),
    ("disable_afg", {"channel": 1}),
    ("sync_afg_phase", {"channel": 1}),
    (
        "configure_math",
        {"channel": 1, "operator": "add", "source1": "CH1", "source2": "CH2"},
    ),
    (
        "configure_cursor",
        {"mode": "manual", "type": "time", "source": "CH1", "ax": 0.0, "bx": 0.001},
    ),
    ("configure_meter", {"kind": "dvm", "enabled": True, "source": "CH1"}),
    ("configure_histogram", {"enabled": False}),
    ("configure_reference", {"ref": 1, "source": "CH1"}),
]


@pytest.mark.parametrize(("tool", "args"), SAFE_WRITE_SMOKE)
def test_call_safe_write_smoke(
    manager: ConnectionManager, config: Config, tool: str, args: dict
) -> None:
    code, result = call_json(manager, config, tool, args)
    assert code == 0, f"{tool}: {result}"
    assert result.get("error") is not True


def test_recording_sequence(manager: ConnectionManager, config: Config) -> None:
    """record は有効化が前提、select は録画済みフレームが前提(順序のある経路)。"""
    code, _ = call_json(
        manager, config, "configure_recording", {"enabled": True, "frames": 2}
    )
    assert code == 0
    code, result = call_json(
        manager, config, "record", {"action": "start", "wait_s": 5}
    )
    assert code == 0, result
    code, result = call_json(
        manager, config, "select_recorded_frame", {"frame": 1}
    )
    assert code == 0, result


@pytest.mark.parametrize(
    "tool",
    [
        "restore_setup",
        "autoset",
        "set_device_clock",
        "enable_afg",
        "run_bode_plot",
    ],
)
def test_call_approval_tools_require_approval(
    manager: ConnectionManager, config: Config, tool: str
) -> None:
    """RESTRICTED / DANGEROUS は承認フラグなしでは終了コード 2 で弾く。

    承認判定は引数検証より先(引数が空でも承認不足が返る)で、接続もしない。
    """
    code, result = call_json(manager, config, tool, {})
    assert code == 2
    assert result["error"] is True
    assert result["code"] == "APPROVAL_REQUIRED"
    assert result["detail"]["scpi_sent"] is False
    assert manager.status().connected is False


def test_call_raw_scpi_permanently_disabled(
    manager: ConnectionManager, config: Config
) -> None:
    """raw_scpi は承認フラグでも開かない(CLI では恒久的に無効)。"""
    code, result = run_cli(
        manager,
        config,
        "--allow-dangerous",
        "call",
        "raw_scpi",
        "--args",
        '{"command": "*IDN?"}',
    )
    assert code == 1
    assert result["error"] is True
    assert result["code"] == "INVALID_PARAMETER"
    assert result["detail"]["permanently_disabled"] is True
    assert manager.status().connected is False


# --------------------------------------------------------------------------
# 複合コマンド setup / acquire / restore-point(PR-2)
# --------------------------------------------------------------------------


def test_restore_point_command(manager: ConnectionManager, config: Config) -> None:
    code, result = run_cli(manager, config, "restore-point")
    assert code == 0
    saved = Path(result["restore_point"]["saved_path"])
    assert saved.is_file()
    assert result["restore_point"]["size_bytes"] > 0


def test_setup_command(manager: ConnectionManager, config: Config) -> None:
    spec = {
        "channel": {"channel": "CH1", "scale_v_per_div": 2.0},
        "timebase": {"scale_s_per_div": 0.002},
        "trigger": {"type": "edge", "source": "CH1", "level_v": 0.5},
        "acquisition": {"mode": "normal"},
    }
    code, result = run_cli(manager, config, "setup", "--set", json.dumps(spec))
    assert code == 0, result
    assert set(result["applied"]) == {
        "configure_channel",
        "configure_timebase",
        "configure_trigger",
        "configure_acquisition",
    }
    # 退避が既定で取られ、結果にパスが含まれる
    assert Path(result["restore_point"]["saved_path"]).is_file()
    # 変更前後が両方返り、変更後には適用値が反映されている
    assert result["before"]["channels"]["CH1"]["scale_v_per_div"] != 2.0
    assert result["after"]["channels"]["CH1"]["scale_v_per_div"] == 2.0


def test_setup_no_restore_point(manager: ConnectionManager, config: Config) -> None:
    spec = {"timebase": {"scale_s_per_div": 0.005}}
    code, result = run_cli(
        manager, config, "setup", "--set", json.dumps(spec), "--no-restore-point"
    )
    assert code == 0, result
    assert "restore_point" not in result
    assert list(config.screenshot_dir.glob("*.stp")) == []


def test_setup_escalated_section_rejected_before_any_change(
    manager: ConnectionManager, config: Config
) -> None:
    """昇格するセクションが混ざる setup は、検証段で全体を弾く。

    timebase の変更も含む指定で、channel の impedance="50" があるために
    拒否された場合、timebase も退避ファイルも作られていないこと。
    """
    code, before = run_cli(manager, config, "call", "get_timebase")
    assert code == 0

    spec = {
        "channel": {"channel": "CH1", "impedance": "50"},
        "timebase": {"scale_s_per_div": 0.007},
    }
    code, result = run_cli(manager, config, "setup", "--set", json.dumps(spec))
    assert code == 2
    assert result["code"] == "APPROVAL_REQUIRED"
    assert result["detail"]["scpi_sent"] is False

    code, after = run_cli(manager, config, "call", "get_timebase")
    assert code == 0
    assert after["scale_s_per_div"] == before["scale_s_per_div"]
    assert list(config.screenshot_dir.glob("*.stp")) == []


def test_setup_invalid_trigger_value_rejected_before_any_change(
    manager: ConnectionManager, config: Config
) -> None:
    """後段 trigger の enum 不正で、先行 channel も含め一切変更されない。

    値の検証は静的検査では見えない(driver のプロファイル enum 依存)ため、
    接続後に全セクション分を先行させる。退避ファイルも作られない。
    """
    code, before = call_json(manager, config, "get_channel", {"channel": "CH1"})
    assert code == 0

    spec = {
        "channel": {"channel": "CH1", "scale_v_per_div": 3.0},
        "trigger": {"type": "edge", "slope": "bogus"},
    }
    code, result = run_cli(manager, config, "setup", "--set", json.dumps(spec))
    assert code == 1
    assert result["code"] == "INVALID_PARAMETER"

    code, after = call_json(manager, config, "get_channel", {"channel": "CH1"})
    assert code == 0
    assert after["scale_v_per_div"] == before["scale_v_per_div"]
    assert list(config.screenshot_dir.glob("*.stp")) == []


def test_setup_empty_trigger_settings_rejected_before_any_change(
    manager: ConnectionManager, config: Config
) -> None:
    """`trigger.settings` が空 dict だけの setup は「変更項目なし」。

    共通層の _specified は actions キー(settings)の空の値を指定扱い
    しない。静的検証の意味論がずれると、検証を通過して退避まで作った
    後に configure_trigger で失敗する。退避ファイルが作られず、トリガ
    状態も変わらないこと。
    """
    code, before = run_cli(manager, config, "call", "get_trigger")
    assert code == 0

    spec = {"trigger": {"settings": {}}}
    code, result = run_cli(manager, config, "setup", "--set", json.dumps(spec))
    assert code == 1
    assert result["code"] == "INVALID_PARAMETER"

    code, after = run_cli(manager, config, "call", "get_trigger")
    assert code == 0
    assert after == before
    assert list(config.screenshot_dir.glob("*.stp")) == []


def test_setup_trigger_with_empty_settings_and_real_item_applies(
    manager: ConnectionManager, config: Config
) -> None:
    """空の settings があっても、実項目があれば setup は通常どおり適用する。

    空 settings は「指定なし」として落ちるだけで、セクション全体が
    弾かれるわけではない(共通層の _specified と同じ意味論)。
    """
    spec = {"trigger": {"type": "edge", "settings": {}, "level_v": 0.25}}
    code, result = run_cli(manager, config, "setup", "--set", json.dumps(spec))
    assert code == 0, result
    assert result["after"]["trigger"]["level_v"] == 0.25


def test_setup_invalid_channel_value_rejected_before_any_change(
    manager: ConnectionManager, config: Config
) -> None:
    """channel 内の値不正(coupling)も、同一セクションの先行項目を適用しない。"""
    code, before_ch = call_json(manager, config, "get_channel", {"channel": "CH1"})
    assert code == 0
    code, before_tb = run_cli(manager, config, "call", "get_timebase")
    assert code == 0

    spec = {
        "channel": {
            "channel": "CH1",
            "scale_v_per_div": 3.0,
            "coupling": "BOGUS",
        },
        "timebase": {"scale_s_per_div": 0.007},
    }
    code, result = run_cli(manager, config, "setup", "--set", json.dumps(spec))
    assert code == 1
    assert result["code"] == "INVALID_PARAMETER"

    code, after_ch = call_json(manager, config, "get_channel", {"channel": "CH1"})
    assert code == 0
    assert after_ch["scale_v_per_div"] == before_ch["scale_v_per_div"]
    code, after_tb = run_cli(manager, config, "call", "get_timebase")
    assert code == 0
    assert after_tb["scale_s_per_div"] == before_tb["scale_s_per_div"]
    assert list(config.screenshot_dir.glob("*.stp")) == []


def test_setup_invalid_acquisition_value_rejected_before_any_change(
    manager: ConnectionManager, config: Config
) -> None:
    """最終段 acquisition の enum 不正でも、先行 timebase は変更されない。"""
    code, before = run_cli(manager, config, "call", "get_timebase")
    assert code == 0

    spec = {
        "timebase": {"scale_s_per_div": 0.007},
        "acquisition": {"mode": "bogus"},
    }
    code, result = run_cli(manager, config, "setup", "--set", json.dumps(spec))
    assert code == 1
    assert result["code"] == "INVALID_PARAMETER"

    code, after = run_cli(manager, config, "call", "get_timebase")
    assert code == 0
    assert after["scale_s_per_div"] == before["scale_s_per_div"]
    assert list(config.screenshot_dir.glob("*.stp")) == []


def test_setup_unknown_section_rejected(
    manager: ConnectionManager, config: Config
) -> None:
    code, result = run_cli(
        manager, config, "setup", "--set", json.dumps({"bogus": {}})
    )
    assert code == 1
    assert result["code"] == "INVALID_PARAMETER"


def test_acquire_stop_and_run(manager: ConnectionManager, config: Config) -> None:
    code, result = run_cli(manager, config, "acquire", "--action", "stop")
    assert code == 0
    assert result["acquisition"]["running"] is False

    code, result = run_cli(manager, config, "acquire", "--action", "run")
    assert code == 0
    assert result["acquisition"]["running"] is True


def test_acquire_single(manager: ConnectionManager, config: Config) -> None:
    """FakeScope では信号源が無いため single は WAIT のまま(完了はしない)。

    完了待ちの合否ではなく、コマンドが実行されて取り込み状態が返ることを見る
    (完了する経路は ControlService 側のテストが force_trigger との組合せで担保)。
    """
    code, result = run_cli(manager, config, "acquire", "--action", "single")
    assert code == 0, result
    assert result["action"] == "single"
    assert result["result"]["result"] == "ok"
    assert result["result"]["trigger_status"] == "WAIT"
    assert "running" in result["acquisition"]


# --------------------------------------------------------------------------
# flock による直列化(PR-2)
# --------------------------------------------------------------------------


def test_busy_lock_returns_scope_busy(
    manager: ConnectionManager, config: Config
) -> None:
    """ロックを他者が保持している間は待たずに SCOPE_BUSY を返し、接続しない。"""
    path = lock_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, result = run_cli(manager, config, "call", "scope_identify")
    finally:
        os.close(fd)
    assert code == 1
    assert result["error"] is True
    assert result["code"] == "SCOPE_BUSY"
    assert manager.status().connected is False


def test_invalid_call_rejected_before_lock(
    manager: ConnectionManager, config: Config
) -> None:
    """ロック保持中でも、不正な call は SCOPE_BUSY でなく INVALID_PARAMETER。

    静的検証はロック取得・接続より前に済ませるため、機器を掴んでから
    失敗することも、BUSY に化けることもない。
    """
    path = lock_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, result = call_json(
            manager,
            config,
            "configure_channel",
            {"channel": "CH1", "impedance": 50},
        )
        assert code == 1
        assert result["code"] == "INVALID_PARAMETER"

        code, result = call_json(manager, config, "no_such_tool", {})
        assert code == 1
        assert result["code"] == "INVALID_PARAMETER"
    finally:
        os.close(fd)
    assert manager.status().connected is False


def test_invalid_setup_rejected_before_lock(
    manager: ConnectionManager, config: Config
) -> None:
    """ロック保持中でも、静的に不正な setup は INVALID_PARAMETER を返す。"""
    path = lock_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        spec = {"channel": {"channel": "CH1", "impedance": "50"}}
        code, result = run_cli(manager, config, "setup", "--set", json.dumps(spec))
    finally:
        os.close(fd)
    # 承認判定も静的検証の一部なので、BUSY でなく承認不足が返る
    assert code == 2
    assert result["code"] == "APPROVAL_REQUIRED"
    assert manager.status().connected is False


def test_lock_is_released_between_runs(
    manager: ConnectionManager, config: Config
) -> None:
    """実行が終わればロックは解放され、次の実行が SCOPE_BUSY にならない。"""
    for _ in range(2):
        code, result = run_cli(manager, config, "call", "scope_identify")
        assert code == 0
        assert result["connected"] is True


# --------------------------------------------------------------------------
# 承認フラグ(PR-3): RESTRICTED / DANGEROUS と複合コマンド afg
# --------------------------------------------------------------------------


@pytest.fixture
def scope_manager(config: Config) -> tuple[ConnectionManager, FakeScope]:
    """FakeScope 本体も見える manager(SCPI 送信の有無を数えるため)。"""
    scope = FakeScope()

    def factory(transport: str, address: str, port: int, timeout_s: float) -> FakeTransport:
        return FakeTransport(scope)

    return ConnectionManager(config, transport_factory=factory), scope


def test_approval_denied_sends_no_scpi(
    scope_manager: tuple[ConnectionManager, FakeScope], config: Config
) -> None:
    """承認フラグなしの autoset は、接続すらせず SCPI を1バイトも送らない。"""
    manager, scope = scope_manager
    code, result = run_cli(manager, config, "call", "autoset")
    assert code == 2
    assert result["code"] == "APPROVAL_REQUIRED"
    assert result["detail"]["scpi_sent"] is False
    assert scope.command_log == []
    assert manager.status().connected is False


def test_call_autoset_with_allow_restricted(
    scope_manager: tuple[ConnectionManager, FakeScope], config: Config
) -> None:
    manager, scope = scope_manager
    code, result = run_cli(manager, config, "--allow-restricted", "call", "autoset")
    assert code == 0, result
    assert result["result"] == "ok"
    assert any("AUTOSET" in command.upper() for command in scope.command_log)


def test_call_enable_afg_flag_matrix(
    scope_manager: tuple[ConnectionManager, FakeScope], config: Config
) -> None:
    """DANGEROUS は --allow-dangerous でのみ開く(restricted では代用できない)。"""
    manager, scope = scope_manager

    code, result = run_cli(manager, config, "call", "enable_afg")
    assert code == 2
    assert result["detail"]["required_flag"] == "--allow-dangerous"
    assert scope.command_log == []

    code, result = run_cli(
        manager, config, "--allow-restricted", "call", "enable_afg"
    )
    assert code == 2
    assert result["code"] == "APPROVAL_REQUIRED"
    assert scope.command_log == []

    code, result = run_cli(
        manager, config, "--allow-dangerous", "call", "enable_afg"
    )
    assert code == 0, result
    assert result["state"]["output"] is True


def test_call_run_bode_plot_with_allow_dangerous(
    manager: ConnectionManager, config: Config
) -> None:
    code, result = run_cli(
        manager, config, "--allow-dangerous", "call", "run_bode_plot"
    )
    assert code == 0, result
    assert result["result"] == "ok"

    code, result = run_cli(manager, config, "call", "stop_bode_plot")
    assert code == 0, result


def test_call_set_device_clock_with_allow_restricted(
    manager: ConnectionManager, config: Config
) -> None:
    code, result = run_cli(
        manager,
        config,
        "--allow-restricted",
        "call",
        "set_device_clock",
        "--args",
        '{"time": "2026-01-31T12:00:00"}',
    )
    assert code == 0, result
    assert result["applied"] == "2026-01-31T12:00:00"


def test_restore_setup_roundtrip_with_approval(
    manager: ConnectionManager, config: Config
) -> None:
    """退避 → 復元。復元は承認なしでは拒否され、フラグがあれば実行される。"""
    code, saved = run_cli(manager, config, "restore-point")
    assert code == 0
    path = saved["restore_point"]["saved_path"]

    code, result = call_json(manager, config, "restore_setup", {"path": path})
    assert code == 2
    assert result["code"] == "APPROVAL_REQUIRED"

    code, result = run_cli(
        manager,
        config,
        "--allow-restricted",
        "call",
        "restore_setup",
        "--args",
        json.dumps({"path": path}),
    )
    assert code == 0, result
    assert result["result"] == "ok"


def test_call_configure_channel_impedance_50_with_allow_restricted(
    manager: ConnectionManager, config: Config
) -> None:
    """昇格する呼び方も、--allow-restricted があれば実行できる。"""
    code, result = run_cli(
        manager,
        config,
        "--allow-restricted",
        "call",
        "configure_channel",
        "--args",
        '{"channel": "CH1", "impedance": "50"}',
    )
    assert code == 0, result
    assert result["applied"]["impedance"] == "50"

    code, after = call_json(manager, config, "get_channel", {"channel": "CH1"})
    assert code == 0
    assert after["impedance"] == "50"


def test_setup_escalated_section_with_allow_restricted(
    manager: ConnectionManager, config: Config
) -> None:
    """setup に昇格セクションが混ざる場合、フラグがあれば全体が適用される。"""
    spec = {
        "channel": {"channel": "CH1", "impedance": "50"},
        "timebase": {"scale_s_per_div": 0.007},
    }
    code, result = run_cli(
        manager,
        config,
        "--allow-restricted",
        "setup",
        "--set",
        json.dumps(spec),
    )
    assert code == 0, result
    assert result["after"]["channels"]["CH1"]["impedance"] == "50"
    assert Path(result["restore_point"]["saved_path"]).is_file()


def test_setup_escalated_section_bad_args_still_approval_required(
    scope_manager: tuple[ConnectionManager, FakeScope], config: Config
) -> None:
    """昇格セクションに不正引数があっても、未承認なら承認不足が先に返る。

    承認判定は引数検証より先(未承認の呼び出しに検証の詳細を返さない)。
    引数エラーの詳細ではなく APPROVAL_REQUIRED(終了コード 2)になり、
    SCPI は1バイトも送らない。
    """
    manager, scope = scope_manager
    spec = {"channel": {"channel": "CH1", "impedance": "50", "unexpected": 1}}
    code, result = run_cli(manager, config, "setup", "--set", json.dumps(spec))
    assert code == 2
    assert result["error"] is True
    assert result["code"] == "APPROVAL_REQUIRED"
    assert result["detail"]["escalated_to"] == "RESTRICTED_WRITE"
    assert result["detail"]["scpi_sent"] is False
    assert scope.command_log == []
    assert manager.status().connected is False


def test_setup_escalated_section_bad_args_with_flag_is_invalid_parameter(
    manager: ConnectionManager, config: Config
) -> None:
    """フラグがあれば承認は通過し、今度は引数検証が不正を弾く。"""
    spec = {"channel": {"channel": "CH1", "impedance": "50", "unexpected": 1}}
    code, result = run_cli(
        manager,
        config,
        "--allow-restricted",
        "setup",
        "--set",
        json.dumps(spec),
    )
    assert code == 1
    assert result["code"] == "INVALID_PARAMETER"
    assert result["detail"]["unknown"] == ["unexpected"]
    assert manager.status().connected is False


def test_validate_tool_args_checks_approval_before_argument_errors() -> None:
    """validate_tool_args 自体が「承認判定は引数検証より先」を満たす。

    昇格する引数(impedance="50")と不正引数(unknown)を同時に渡しても、
    未承認なら APPROVAL_REQUIRED が先に返る。呼び出し側(setup の
    _parse_setup_plan)の前段チェックに頼らず、関数レベルの不変条件と
    して固定する。
    """
    from rigol_oscilloscope_mcp.cli_dispatch import (
        APPROVAL_REQUIRED,
        validate_tool_args,
    )
    from rigol_oscilloscope_mcp.errors import ScopeError

    with pytest.raises(ScopeError) as excinfo:
        validate_tool_args(
            None,
            "configure_channel",
            {"channel": "CH1", "impedance": "50", "unexpected": 1},
        )
    assert excinfo.value.code == APPROVAL_REQUIRED


def test_afg_configure_only(manager: ConnectionManager, config: Config) -> None:
    code, result = run_cli(
        manager,
        config,
        "afg",
        "--waveform",
        "sine",
        "--frequency-hz",
        "2000",
    )
    assert code == 0, result
    assert result["state"]["frequency_hz"] == 2000.0
    assert result["state"]["output"] is False
    assert "output" not in result  # 出力操作はしていない


def test_afg_output_on_requires_dangerous(
    scope_manager: tuple[ConnectionManager, FakeScope], config: Config
) -> None:
    """afg の出力 ON は接続前に承認判定され、フラグなしでは何も送らない。"""
    manager, scope = scope_manager
    code, result = run_cli(manager, config, "afg", "--output", "on")
    assert code == 2
    assert result["code"] == "APPROVAL_REQUIRED"
    assert result["detail"]["scpi_sent"] is False
    assert scope.command_log == []


def test_afg_output_on_off_cycle(
    manager: ConnectionManager, config: Config
) -> None:
    """出力 ON は承認つき、OFF は安全方向なので承認なしで実行できる。"""
    code, result = run_cli(
        manager, config, "--allow-dangerous", "afg", "--output", "on"
    )
    assert code == 0, result
    assert result["state"]["output"] is True

    code, result = run_cli(manager, config, "afg", "--output", "off")
    assert code == 0, result
    assert result["state"]["output"] is False


def test_afg_arb_file(manager: ConnectionManager, config: Config) -> None:
    """afg 複合コマンドから ARB ファイルも選択できる。"""
    code, result = run_cli(manager, config, "afg", "--arb-file", "D:/test.csv")
    assert code == 0, result
    assert result["configure"]["requested"] == {"arb_file": "D:/test.csv"}
    assert result["configure"]["applied"]["arb_file"] == "D:/test.csv"
    assert result["state"]["output"] is False


def test_afg_modulation(manager: ConnectionManager, config: Config) -> None:
    """afg 複合コマンドから変調(AM/FM/PM)も設定できる。

    変調は出力状態に触れないため、承認フラグなし(SAFE_WRITE のまま)で
    実行でき、出力も ON にならない。
    """
    modulation = {"enabled": True, "type": "am", "am_depth_percent": 50.0}
    code, result = run_cli(
        manager, config, "afg", "--modulation", json.dumps(modulation)
    )
    assert code == 0, result
    assert result["configure"]["requested"] == {"modulation": modulation}
    state_modulation = result["state"]["modulation"]
    assert state_modulation["enabled"] is True
    assert state_modulation["type"] == "am"
    assert state_modulation["am_depth_percent"] == 50.0
    assert result["state"]["output"] is False
    assert "output" not in result  # 出力操作はしていない


def test_afg_modulation_bad_json_rejected_before_connect(
    scope_manager: tuple[ConnectionManager, FakeScope], config: Config
) -> None:
    """--modulation の JSON 不正は接続前に INVALID_PARAMETER で弾く。"""
    manager, scope = scope_manager
    for raw in ("{oops", "[1]"):
        code, result = run_cli(manager, config, "afg", "--modulation", raw)
        assert code == 1
        assert result["code"] == "INVALID_PARAMETER"
    assert scope.command_log == []
    assert manager.status().connected is False


def test_afg_output_on_unapproved_bad_modulation_is_approval_required(
    scope_manager: tuple[ConnectionManager, FakeScope], config: Config
) -> None:
    """出力 ON の承認判定は --modulation のパースより先に立つ。

    未承認 + 不正な modulation JSON でも、引数エラーの詳細ではなく
    APPROVAL_REQUIRED(終了コード 2)が返り、SCPI は送らない。
    """
    manager, scope = scope_manager
    code, result = run_cli(
        manager, config, "afg", "--output", "on", "--modulation", "{oops"
    )
    assert code == 2
    assert result["code"] == "APPROVAL_REQUIRED"
    assert result["detail"]["scpi_sent"] is False
    assert scope.command_log == []
    assert manager.status().connected is False


def test_afg_output_on_unapproved_does_not_consume_stdin(
    scope_manager: tuple[ConnectionManager, FakeScope],
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未承認の afg --output on は --modulation - の stdin を読まない。"""
    import io

    manager, scope = scope_manager
    stdin = io.StringIO('{"enabled": true}')
    monkeypatch.setattr("sys.stdin", stdin)
    code, result = run_cli(
        manager, config, "afg", "--output", "on", "--modulation", "-"
    )
    assert code == 2
    assert result["code"] == "APPROVAL_REQUIRED"
    assert stdin.tell() == 0
    assert scope.command_log == []
    assert manager.status().connected is False


def test_afg_waveform_help_has_no_pulse() -> None:
    """--waveform のヘルプは、profile が拒否する pulse を案内しない。"""
    import argparse

    from rigol_oscilloscope_mcp.muse_cli import _build_parser

    parser = _build_parser()
    subparsers = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    help_text = subparsers.choices["afg"].format_help()
    assert "pulse" not in help_text


def test_audit_log_records_via_and_approval(tmp_path: Path) -> None:
    """承認を経た実行は監査に via: muse-cli とフラグ使用の事実が残る。"""
    root = tmp_path.resolve()
    audit_path = root / "audit.jsonl"
    audit_config = Config(
        screenshot_dir=root, allowed_dirs=(root,), audit_log=audit_path
    )
    scope = FakeScope()

    def factory(transport: str, address: str, port: int, timeout_s: float) -> FakeTransport:
        return FakeTransport(scope)

    manager = ConnectionManager(audit_config, transport_factory=factory)

    code, result = run_cli(
        manager, audit_config, "--allow-dangerous", "call", "enable_afg"
    )
    assert code == 0, result
    code, result = run_cli(manager, audit_config, "call", "configure_beeper",
                           "--args", '{"enabled": true}')
    assert code == 0, result

    entries = [
        json.loads(line) for line in audit_path.read_text().splitlines() if line
    ]
    afg_entries = [e for e in entries if e.get("tool") == "enable_afg"]
    assert afg_entries, entries
    assert afg_entries[-1]["detail"]["via"] == "muse-cli"
    assert afg_entries[-1]["detail"]["allow_dangerous"] is True

    confirm_events = [e for e in entries if e.get("event") in ("issued", "consumed")]
    assert confirm_events, entries
    assert all(
        e["detail"]["via"] == "muse-cli" for e in confirm_events
    )

    beeper_entries = [e for e in entries if e.get("tool") == "configure_beeper"]
    assert beeper_entries, entries
    assert beeper_entries[-1]["detail"]["via"] == "muse-cli"
    assert "allow_dangerous" not in beeper_entries[-1]["detail"]
