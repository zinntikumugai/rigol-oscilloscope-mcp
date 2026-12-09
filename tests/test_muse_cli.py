"""muse_cli / cli_dispatch のテスト(FakeScope のみ、実機不要)。

CLI は「1実行 = 1セッション」で、注入した ConnectionManager(FakeTransport)
に対して接続 → 操作 → 切断までを行う。返却は (終了コード, 結果 dict) で、
stdout には触らない execute() を通して検証する。
"""

import json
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


def run_cli(manager: ConnectionManager, config: Config, *argv: str) -> tuple[int, dict]:
    return execute(
        ["--address", ADDRESS, *argv], config=config, manager=manager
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


def test_call_write_tool_not_yet_available(
    manager: ConnectionManager, config: Config
) -> None:
    """PR-1 の範囲では書き込み Tool は未対応として明示的に拒否する。"""
    code, result = run_cli(
        manager,
        config,
        "call",
        "configure_channel",
        "--args",
        '{"channel": "CH1", "enabled": true}',
    )
    assert code == 1
    assert result["error"] is True
    assert result["code"] == "INVALID_PARAMETER"


def test_call_bad_json_args(manager: ConnectionManager, config: Config) -> None:
    code, result = run_cli(manager, config, "call", "get_state", "--args", "{oops")
    assert code == 1
    assert result["code"] == "INVALID_PARAMETER"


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
