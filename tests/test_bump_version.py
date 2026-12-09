"""scripts/bump_version.py の単体テスト。

一時ディレクトリにダミーの対象ファイル群を作り、bump で全対象が新版数に
なること、--check の一致/不一致判定、歴史的記述や対象外パターンが
書き換わらないこと、想定外パターンで fail-closed になることを検証する。
"""

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "bump_version.py"

spec = importlib.util.spec_from_file_location("bump_version", SCRIPT)
bump_version = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bump_version)

OLD = "1.2.3"
NEW = "1.3.0"


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def dummy_repo(tmp_path: Path) -> Path:
    _write(
        tmp_path,
        "pyproject.toml",
        '[project]\nname = "rigol-oscilloscope-mcp"\nversion = "1.2.3"\n',
    )
    _write(
        tmp_path,
        "src/rigol_oscilloscope_mcp/__init__.py",
        '__version__ = "1.2.3"\n',
    )
    # 依存パッケージに自パッケージと同版(1.2.3)があっても書き換えないこと
    _write(
        tmp_path,
        "uv.lock",
        "[[package]]\n"
        'name = "some-dependency"\n'
        'version = "1.2.3"\n'
        "\n"
        "[[package]]\n"
        'name = "rigol-oscilloscope-mcp"\n'
        'version = "1.2.3"\n'
        'source = { editable = "." }\n',
    )
    _write(
        tmp_path,
        ".claude-plugin/plugin.json",
        '{\n  "name": "rigol-oscilloscope",\n  "version": "1.2.3",\n'
        '  "args": ["--from", "git+https://example.invalid/repo@v1.2.3", "rigol-oscilloscope-mcp"]\n}\n',
    )
    _write(
        tmp_path,
        ".codex-plugin/plugin.json",
        '{\n  "name": "rigol-oscilloscope",\n  "version": "1.2.3"\n}\n',
    )
    _write(
        tmp_path,
        ".codex-plugin/mcp.json",
        '{\n  "args": ["--from", "git+https://example.invalid/repo@v1.2.3", "rigol-oscilloscope-mcp"]\n}\n',
    )
    # @なしの版数言及と歴史的記述は対象外
    _write(
        tmp_path,
        "README.md",
        "uvx --from git+https://example.invalid/repo@v1.2.3 rigol-oscilloscope-mcp\n"
        "既定でタグ(`@v1.2.3`)にバージョンを固定している。\n"
        "現在の版は v1.2.3 とする。旧版(v0.9.0)の手順は互換のため残す。\n",
    )
    # TEST-NETアドレス(192.0.2.10)は版数と似た文字列だが書き換えないこと
    _write(
        tmp_path,
        "docs/Requirements.md",
        "uvx --from git+https://example.invalid/repo@v1.2.3 rigol-oscilloscope-mcp\n"
        "IPは192.0.2.10。\n",
    )
    return tmp_path


def test_bump_updates_all_targets(dummy_repo: Path):
    summary = bump_version.bump(dummy_repo, NEW)

    assert set(summary) == {
        "pyproject.toml",
        "src/rigol_oscilloscope_mcp/__init__.py",
        "uv.lock",
        ".claude-plugin/plugin.json",
        ".codex-plugin/plugin.json",
        ".codex-plugin/mcp.json",
        "README.md",
        "docs/Requirements.md",
    }
    assert all(count >= 1 for count in summary.values())
    assert bump_version.current_version(dummy_repo) == NEW
    assert '__version__ = "1.3.0"' in (
        dummy_repo / "src/rigol_oscilloscope_mcp/__init__.py"
    ).read_text(encoding="utf-8")
    claude = (dummy_repo / ".claude-plugin/plugin.json").read_text(encoding="utf-8")
    assert '"version": "1.3.0"' in claude
    assert "@v1.3.0" in claude
    readme = (dummy_repo / "README.md").read_text(encoding="utf-8")
    assert readme.count("@v1.3.0") == 2


def test_bump_preserves_non_target_text(dummy_repo: Path):
    bump_version.bump(dummy_repo, NEW)

    lock = (dummy_repo / "uv.lock").read_text(encoding="utf-8")
    # 依存パッケージの同版文字列は残り、自パッケージだけが新版数になる
    assert lock.count('version = "1.2.3"') == 1
    assert lock.count('version = "1.3.0"') == 1
    readme = (dummy_repo / "README.md").read_text(encoding="utf-8")
    assert "現在の版は v1.2.3 とする" in readme  # @なしは対象外
    assert "旧版(v0.9.0)" in readme  # 歴史的記述は対象外
    req = (dummy_repo / "docs/Requirements.md").read_text(encoding="utf-8")
    assert "192.0.2.10" in req


def test_check_passes_when_consistent(dummy_repo: Path):
    assert bump_version.check(dummy_repo) == []
    bump_version.bump(dummy_repo, NEW)
    assert bump_version.check(dummy_repo) == []


def test_check_detects_mismatch(dummy_repo: Path):
    path = dummy_repo / ".codex-plugin/plugin.json"
    path.write_text(path.read_text(encoding="utf-8").replace(OLD, "9.9.9"), encoding="utf-8")

    problems = bump_version.check(dummy_repo)
    assert problems
    assert any(".codex-plugin/plugin.json" in p for p in problems)


def test_check_detects_stale_at_ref(dummy_repo: Path):
    path = dummy_repo / "README.md"
    path.write_text(path.read_text(encoding="utf-8").replace("@v1.2.3", "@v1.2.2", 1), encoding="utf-8")

    problems = bump_version.check(dummy_repo)
    assert any("README.md" in p for p in problems)


def test_bump_fails_closed_on_unexpected_ref(dummy_repo: Path):
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8") + "uvx --from git+https://example.invalid/repo@v9.9.9\n",
        encoding="utf-8",
    )

    with pytest.raises(bump_version.BumpError):
        bump_version.bump(dummy_repo, NEW)
    # 失敗時にどのファイルも書き換わっていないこと
    assert bump_version.current_version(dummy_repo) == OLD
    assert "@v1.2.3" in (dummy_repo / "README.md").read_text(encoding="utf-8")


def test_bump_rejects_invalid_or_same_version(dummy_repo: Path):
    with pytest.raises(bump_version.BumpError):
        bump_version.bump(dummy_repo, "1.2")
    with pytest.raises(bump_version.BumpError):
        bump_version.bump(dummy_repo, OLD)


def test_main_check_exit_codes(dummy_repo: Path):
    assert bump_version.main(["--root", str(dummy_repo), "--check"]) == 0
    assert bump_version.main(["--root", str(dummy_repo), NEW]) == 0
    assert bump_version.main(["--root", str(dummy_repo), "--check"]) == 0


def test_bump_fails_closed_on_longer_version_ref(dummy_repo: Path):
    # 現在の版数(1.2.3)を前方一致で含む長い版数 @v1.2.30 は、部分一致で
    # 書き換えず、想定外として検出すること
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "uvx --from git+https://example.invalid/repo@v1.2.30\n",
        encoding="utf-8",
    )

    with pytest.raises(bump_version.BumpError):
        bump_version.bump(dummy_repo, NEW)
    # 失敗時にどのファイルも書き換わっていないこと
    assert bump_version.current_version(dummy_repo) == OLD
    assert "@v1.2.30" in (dummy_repo / "README.md").read_text(encoding="utf-8")


def test_bump_fails_closed_on_extra_component_ref(dummy_repo: Path):
    # 4要素の @v1.2.3.5 は、境界がないと現在版 1.2.3 の前方一致で一致扱いされ
    # @v1.3.0.5 に化ける。部分一致で書き換えず想定外として検出すること
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "uvx --from git+https://example.invalid/repo@v1.2.3.5\n",
        encoding="utf-8",
    )

    with pytest.raises(bump_version.BumpError):
        bump_version.bump(dummy_repo, NEW)
    assert bump_version.current_version(dummy_repo) == OLD
    assert "@v1.2.3.5" in (dummy_repo / "README.md").read_text(encoding="utf-8")


def test_check_detects_longer_version_ref(dummy_repo: Path):
    # --check 側も同じ境界条件で、長い版数を現在版と一致扱いしないこと
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("@v1.2.3", "@v1.2.30", 1),
        encoding="utf-8",
    )

    problems = bump_version.check(dummy_repo)
    assert any("README.md" in p for p in problems)


def test_check_detects_extra_component_ref(dummy_repo: Path):
    # --check 側も、4要素の参照を現在版の前方一致で一致扱いしないこと
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("@v1.2.3", "@v1.2.3.5", 1),
        encoding="utf-8",
    )

    problems = bump_version.check(dummy_repo)
    assert any("README.md" in p for p in problems)


def test_main_messages_are_english(dummy_repo: Path, capsys: pytest.CaptureFixture):
    # AGENTS.md の言語規則: 実行時に外部へ出る文字列は英語
    assert bump_version.main(["--root", str(dummy_repo), "--check"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("OK:")
    assert captured.out.isascii()
    assert captured.err.isascii()


def test_bump_fails_closed_on_prerelease_ref(dummy_repo: Path):
    # プレリリース付き @v1.2.3-rc1 は現在版として扱わず、@v1.3.0-rc1 の
    # ような存在しないタグ参照に書き換えず想定外として検出すること
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "uvx --from git+https://example.invalid/repo@v1.2.3-rc1\n",
        encoding="utf-8",
    )

    with pytest.raises(bump_version.BumpError):
        bump_version.bump(dummy_repo, NEW)
    assert bump_version.current_version(dummy_repo) == OLD
    assert "@v1.2.3-rc1" in (dummy_repo / "README.md").read_text(encoding="utf-8")


def test_bump_fails_closed_on_build_ref(dummy_repo: Path):
    # ビルドメタデータ付き @v1.2.3+build も同様に想定外として検出すること
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "uvx --from git+https://example.invalid/repo@v1.2.3+build\n",
        encoding="utf-8",
    )

    with pytest.raises(bump_version.BumpError):
        bump_version.bump(dummy_repo, NEW)
    assert bump_version.current_version(dummy_repo) == OLD
    assert "@v1.2.3+build" in (dummy_repo / "README.md").read_text(encoding="utf-8")


def test_check_detects_prerelease_ref(dummy_repo: Path):
    # --check 側もプレリリース付き参照を現在版と一致扱いしないこと
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("@v1.2.3", "@v1.2.3-rc1", 1),
        encoding="utf-8",
    )

    problems = bump_version.check(dummy_repo)
    assert any("README.md" in p for p in problems)


def test_check_detects_build_ref(dummy_repo: Path):
    # --check 側もビルドメタデータ付き参照を現在版と一致扱いしないこと
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("@v1.2.3", "@v1.2.3+build", 1),
        encoding="utf-8",
    )

    problems = bump_version.check(dummy_repo)
    assert any("README.md" in p for p in problems)


def test_bump_fails_closed_on_suffixed_version_field(dummy_repo: Path):
    # version フィールドの値そのものが 1.2.3-rc1 の場合は、現在の版数と
    # して不正であり fail-closed にエラーにすること
    path = dummy_repo / ".codex-plugin/plugin.json"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            '"version": "1.2.3"', '"version": "1.2.3-rc1"'
        ),
        encoding="utf-8",
    )

    with pytest.raises(bump_version.BumpError):
        bump_version.bump(dummy_repo, NEW)
    assert bump_version.current_version(dummy_repo) == OLD


def test_check_detects_suffixed_version_field(dummy_repo: Path):
    path = dummy_repo / ".codex-plugin/plugin.json"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            '"version": "1.2.3"', '"version": "1.2.3+build"'
        ),
        encoding="utf-8",
    )

    problems = bump_version.check(dummy_repo)
    assert any(".codex-plugin/plugin.json" in p for p in problems)


def test_suffixed_pyproject_version_is_invalid(dummy_repo: Path):
    # pyproject の版数自体が 1.2.3-rc1 なら現在の版数として不正とし、
    # bump はエラー、--check は不一致として報告すること
    path = dummy_repo / "pyproject.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            'version = "1.2.3"', 'version = "1.2.3-rc1"'
        ),
        encoding="utf-8",
    )

    with pytest.raises(bump_version.BumpError):
        bump_version.bump(dummy_repo, NEW)
    assert bump_version.check(dummy_repo)


def test_bump_fails_closed_on_underscore_ref(dummy_repo: Path):
    # アンダースコア接尾辞付き @v1.2.3_beta は現在版として扱わず、
    # @v1.3.0_beta のような存在しないタグ参照に書き換えず想定外として
    # 検出すること(境界に _ を含めないと前方一致で書き換わってしまう)
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "uvx --from git+https://example.invalid/repo@v1.2.3_beta\n",
        encoding="utf-8",
    )

    with pytest.raises(bump_version.BumpError):
        bump_version.bump(dummy_repo, NEW)
    assert bump_version.current_version(dummy_repo) == OLD
    assert "@v1.2.3_beta" in (dummy_repo / "README.md").read_text(encoding="utf-8")


def test_check_detects_underscore_ref(dummy_repo: Path):
    # --check 側もアンダースコア接尾辞付き参照を現在版と一致扱いしないこと
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("@v1.2.3", "@v1.2.3_beta", 1),
        encoding="utf-8",
    )

    problems = bump_version.check(dummy_repo)
    assert any("README.md" in p for p in problems)


def test_bump_fails_closed_on_underscore_version_field(dummy_repo: Path):
    # version フィールドの値が 1.2.3_beta の場合も、境界で前方一致させず
    # fail-closed にエラーにすること
    path = dummy_repo / ".codex-plugin/plugin.json"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            '"version": "1.2.3"', '"version": "1.2.3_beta"'
        ),
        encoding="utf-8",
    )

    with pytest.raises(bump_version.BumpError):
        bump_version.bump(dummy_repo, NEW)
    assert bump_version.current_version(dummy_repo) == OLD


@pytest.mark.parametrize("marker", ["-", "+", "_"])
def test_bump_fails_closed_on_dangling_suffix_ref(dummy_repo: Path, marker: str):
    # 末尾マーカーのみの @v1.2.3- のような「ぶら下がり」参照は、サフィックス
    # の後に何も続かなくても現在版とは別物として想定外に検出すること
    # (loose パターンがマーカーを取りこぼすと、正常な参照だけ書き換えて
    # ぶら下がり参照を黙って残してしまう)
    dangling = f"@v{OLD}{marker}"
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8")
        + f"uvx --from git+https://example.invalid/repo{dangling}\n",
        encoding="utf-8",
    )

    with pytest.raises(bump_version.BumpError) as excinfo:
        bump_version.bump(dummy_repo, NEW)
    # エラーメッセージに検出した実表記(マーカー込み)が含まれること
    assert f"{OLD}{marker}" in str(excinfo.value)
    # 失敗時にどのファイルも書き換わっていないこと
    assert bump_version.current_version(dummy_repo) == OLD
    assert dangling in (dummy_repo / "README.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("marker", ["-", "+", "_"])
def test_bump_error_shows_dangling_ref_form(dummy_repo: Path, marker: str):
    # 参照がぶら下がりだけの場合も、エラーメッセージは期待値と同じ値では
    # なく検出した実表記(例: 1.2.3-)を示すこと
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("@v1.2.3", f"@v{OLD}{marker}"),
        encoding="utf-8",
    )

    with pytest.raises(bump_version.BumpError) as excinfo:
        bump_version.bump(dummy_repo, NEW)
    assert f"{OLD}{marker}" in str(excinfo.value)
    assert bump_version.current_version(dummy_repo) == OLD


@pytest.mark.parametrize("marker", ["-", "+", "_"])
def test_check_detects_dangling_suffix_ref(dummy_repo: Path, marker: str):
    # --check 側もぶら下がり参照を現在版と一致扱いせず、不一致として
    # 実表記つきで報告すること(bump と check で扱いを対称にする)
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("@v1.2.3", f"@v{OLD}{marker}", 1),
        encoding="utf-8",
    )

    problems = bump_version.check(dummy_repo)
    assert any("README.md" in p for p in problems)
    assert any(f"{OLD}{marker}" in p for p in problems)


@pytest.mark.parametrize("suffix", ["rc1", "beta", "a12"])
def test_bump_fails_closed_on_delimiterless_suffix_ref(dummy_repo: Path, suffix: str):
    # 区切りなしで英字が続く @v1.2.3rc1 / @v1.2.3beta や、英字の後に数字が
    # 続く @v1.2.3a12 は、現在版 1.2.3 とは別物として想定外に検出すること
    # (loose パターンが英字サフィックスを取りこぼすと、bump は検出値を
    # 1.2.3 に切り詰めて紛らわしいエラーを出し、--check は一致扱いで
    # 通過してしまう)
    ref = f"@v{OLD}{suffix}"
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8")
        + f"uvx --from git+https://example.invalid/repo{ref}\n",
        encoding="utf-8",
    )

    with pytest.raises(bump_version.BumpError) as excinfo:
        bump_version.bump(dummy_repo, NEW)
    # エラーメッセージに切り詰めていない実表記(@v付き)が含まれること
    assert ref in str(excinfo.value)
    # 失敗時にどのファイルも書き換わっていないこと
    assert bump_version.current_version(dummy_repo) == OLD
    assert ref in (dummy_repo / "README.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("suffix", ["rc1", "beta", "a12"])
def test_check_detects_delimiterless_suffix_ref(dummy_repo: Path, suffix: str):
    # --check 側も区切りなしサフィックス付き参照を現在版と一致扱いせず、
    # 不一致として実表記つきで報告すること(bump と check で扱いを対称にする)
    ref = f"@v{OLD}{suffix}"
    path = dummy_repo / "README.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("@v1.2.3", ref, 1),
        encoding="utf-8",
    )

    problems = bump_version.check(dummy_repo)
    assert any("README.md" in p for p in problems)
    assert any(ref in p for p in problems)
