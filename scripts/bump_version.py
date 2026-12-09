#!/usr/bin/env python3
"""バージョン一括更新スクリプト。

pyproject.toml の version を正として、リリース時に版数を同期すべき
ファイル群(プラグインマニフェスト、起動列の @v<semver> 固定参照、
uv.lock の自パッケージ行)を一括で書き換える。

書き換え対象は「version フィールド」と「@v<現在の版数>」のパターンだけに
限定する。検証記録や旧版への言及などの歴史的記述、対象ファイル外の
ファイルは書き換えない。対象ファイル内に現在の版数と異なる版数文字列が
パターンとして現れた場合は、想定外として黙って進めずエラーで止める
(fail-closed)。書き換えは全ファイル分を先に計算し、全て成功した場合に
だけ書き込む。

使い方:
    python scripts/bump_version.py X.Y.Z   # 一括更新し、差分サマリを表示
    python scripts/bump_version.py --check # pyproject と全対象の一致を検証
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

SEMVER = r"\d+\.\d+\.\d+"
SEMVER_RE = re.compile(rf"^{SEMVER}$")
# 版数の直後に版数を延長する文字(数字、ピリオド、プレリリース/ビルドの
# サフィックスを開始・継続する - + _ 英数字)が続く場合は一致させない境界。
# @v1.2.3.5 のような長い版数や @v1.2.3-rc1 / @v1.2.3+build /
# @v1.2.3_beta のようなサフィックス付き参照を現在版 1.2.3 と部分一致
# させて書き換えてしまう(存在しないタグ参照に化ける)のを防ぐ。
# 検出側は各 LOOSE パターンでサフィックス込みの値を広く拾い、想定外
# として fail-closed にする。@v 参照の LOOSE は、サフィックスマーカー
# (- + _)の後に何も続かない「ぶら下がり」(例: @v1.2.3-)もマーカー込み
# で拾う。拾い漏らすと bump は正常な参照だけ書き換えて残し、--check は
# 一致扱いで通過してしまうため、両者で対称に想定外として扱う。
# さらに区切りなしで英字が続く @v1.2.3rc1 / @v1.2.3beta のような参照も
# 取りこぼさないよう、@v の直後に続く版数らしい連続(数字・ドット・
# 英数字・-+_)を丸ごと1つの値として拾う。マーカー開始を要求する形だと
# rc1 を現在版 1.2.3 に切り詰めて検出してしまい、bump は紛らわしい
# エラー表示に、--check は検出漏れで通過になってしまう。
SEMVER_END = r"(?![\d.+\-A-Za-z_])"
AT_REF_RE = re.compile(rf"@v({SEMVER}){SEMVER_END}")
AT_REF_LOOSE_RE = re.compile(r"@v(\d[0-9A-Za-z.+\-_]*)")
JSON_VERSION_RE = re.compile(rf'"version"\s*:\s*"({SEMVER}){SEMVER_END}"')
JSON_VERSION_LOOSE_RE = re.compile(r'"version"\s*:\s*"([^"]*)"')
TOML_VERSION_RE = re.compile(rf'(?m)^version\s*=\s*"({SEMVER}){SEMVER_END}"$')
TOML_VERSION_LOOSE_RE = re.compile(r'(?m)^version\s*=\s*"([^"]*)"')
DUNDER_VERSION_RE = re.compile(
    rf'^__version__\s*=\s*"({SEMVER}){SEMVER_END}"$', re.MULTILINE
)
DUNDER_VERSION_LOOSE_RE = re.compile(r'^__version__\s*=\s*"([^"]*)"', re.MULTILINE)

PACKAGE_NAME = "rigol-oscilloscope-mcp"

# (相対パス, 書き換え種別の集合)
# 種別: toml_version / dunder_version / json_version / at_ref / uv_lock
TARGETS: list[tuple[str, frozenset[str]]] = [
    ("pyproject.toml", frozenset({"toml_version"})),
    ("src/rigol_oscilloscope_mcp/__init__.py", frozenset({"dunder_version"})),
    ("uv.lock", frozenset({"uv_lock"})),
    (".claude-plugin/plugin.json", frozenset({"json_version", "at_ref"})),
    (".codex-plugin/plugin.json", frozenset({"json_version"})),
    (".codex-plugin/mcp.json", frozenset({"at_ref"})),
    ("README.md", frozenset({"at_ref"})),
    ("docs/Requirements.md", frozenset({"at_ref"})),
]


class BumpError(Exception):
    """想定外のパターン等で一括更新を中止するエラー。"""


def current_version(root: Path) -> str:
    """pyproject.toml の project.version を正として現在の版数を返す。"""
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        raise BumpError(f"pyproject.toml not found: {pyproject}")
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    version = data["project"]["version"]
    if not SEMVER_RE.match(version):
        raise BumpError(
            f"invalid current version in pyproject.toml: {version!r} (expected X.Y.Z)"
        )
    return version


def _distinct(pattern: re.Pattern[str], text: str) -> list[str]:
    return sorted(set(pattern.findall(text)))


def _replace_field(
    rel: str,
    pattern: re.Pattern[str],
    loose: re.Pattern[str],
    text: str,
    old: str,
    new: str,
) -> tuple[str, int]:
    """版数フィールドのパターンを検証しつつ置換する。

    パターンに一致する版数は現在の版数だけであること(それ以外は想定外
    としてエラー)、最低1件は存在することを要求する。
    """
    found = _distinct(pattern, text)
    if found != [old]:
        raise BumpError(
            f"{rel}: unexpected version field value(s): {_distinct(loose, text)} "
            f"(expected: [{old!r}])"
        )
    count = len(pattern.findall(text))
    return pattern.sub(lambda m: m.group(0).replace(old, new), text), count


def _replace_at_refs(rel: str, text: str, old: str, new: str) -> tuple[str, int]:
    found = _distinct(AT_REF_RE, text)
    loose = _distinct(AT_REF_LOOSE_RE, text)
    if found != [old] or loose != [old]:
        # 値だけでは期待値と同形に見える場合(ぶら下がり等)があるため、
        # 検出した参照を @v 付きの実表記のまま示す
        raw = sorted({m.group(0) for m in AT_REF_LOOSE_RE.finditer(text)})
        raise BumpError(
            f"{rel}: unexpected @v pinned reference(s): {raw} "
            f"(expected only: '@v{old}')"
        )
    count = len(AT_REF_RE.findall(text))
    return AT_REF_RE.sub(f"@v{new}", text), count


def _replace_uv_lock(rel: str, text: str, old: str, new: str) -> tuple[str, int]:
    """uv.lock の自パッケージブロック内の version 行だけを書き換える。"""
    chunks = text.split("[[package]]")
    hits = []
    for i, chunk in enumerate(chunks):
        head = chunk.lstrip()
        if head.startswith(f'name = "{PACKAGE_NAME}"'):
            hits.append(i)
    if len(hits) != 1:
        raise BumpError(
            f"{rel}: expected exactly one package block for {PACKAGE_NAME}, "
            f"found {len(hits)}"
        )
    chunk = chunks[hits[0]]
    found = TOML_VERSION_RE.findall(chunk)
    if found != [old]:
        raise BumpError(
            f"{rel}: unexpected version for package {PACKAGE_NAME}: "
            f"{TOML_VERSION_LOOSE_RE.findall(chunk)} (expected: [{old!r}])"
        )
    chunks[hits[0]] = TOML_VERSION_RE.sub(f'version = "{new}"', chunk, count=1)
    return "[[package]]".join(chunks), 1


def _transform(rel: str, kinds: frozenset[str], text: str, old: str, new: str) -> tuple[str, int]:
    total = 0
    if "toml_version" in kinds:
        text, n = _replace_field(rel, TOML_VERSION_RE, TOML_VERSION_LOOSE_RE, text, old, new)
        total += n
    if "dunder_version" in kinds:
        text, n = _replace_field(
            rel, DUNDER_VERSION_RE, DUNDER_VERSION_LOOSE_RE, text, old, new
        )
        total += n
    if "json_version" in kinds:
        text, n = _replace_field(rel, JSON_VERSION_RE, JSON_VERSION_LOOSE_RE, text, old, new)
        total += n
    if "uv_lock" in kinds:
        text, n = _replace_uv_lock(rel, text, old, new)
        total += n
    if "at_ref" in kinds:
        text, n = _replace_at_refs(rel, text, old, new)
        total += n
    return text, total


def bump(root: Path, new: str) -> dict[str, int]:
    """全対象を新版数へ書き換え、ファイルごとの変更箇所数を返す。

    全ファイル分の変換を先に計算し、1件でも想定外があれば何も書き込ま
    ずに BumpError を送出する。
    """
    if not SEMVER_RE.match(new):
        raise BumpError(f"invalid version format: {new!r} (expected X.Y.Z)")
    old = current_version(root)
    if new == old:
        raise BumpError(f"new version equals the current version: {new}")

    planned: list[tuple[Path, str, str, int]] = []
    for rel, kinds in TARGETS:
        path = root / rel
        if not path.is_file():
            raise BumpError(f"target file not found: {rel}")
        text = path.read_text(encoding="utf-8")
        new_text, count = _transform(rel, kinds, text, old, new)
        planned.append((path, rel, new_text, count))

    summary: dict[str, int] = {}
    for path, rel, new_text, count in planned:
        path.write_text(new_text, encoding="utf-8")
        summary[rel] = count
    return summary


def check(root: Path) -> list[str]:
    """pyproject の版数と全対象の一致を検証し、不一致の説明リストを返す。"""
    try:
        current = current_version(root)
    except BumpError as e:
        return [str(e)]

    problems: list[str] = []
    for rel, kinds in TARGETS:
        path = root / rel
        if not path.is_file():
            problems.append(f"{rel}: file not found")
            continue
        text = path.read_text(encoding="utf-8")
        if "toml_version" in kinds:
            if _distinct(TOML_VERSION_RE, text) != [current]:
                problems.append(
                    f"{rel}: version field does not match {current}: {_distinct(TOML_VERSION_LOOSE_RE, text)}"
                )
        if "dunder_version" in kinds:
            if _distinct(DUNDER_VERSION_RE, text) != [current]:
                problems.append(
                    f"{rel}: __version__ does not match {current}: {_distinct(DUNDER_VERSION_LOOSE_RE, text)}"
                )
        if "json_version" in kinds:
            if _distinct(JSON_VERSION_RE, text) != [current]:
                problems.append(
                    f"{rel}: version field does not match {current}: {_distinct(JSON_VERSION_LOOSE_RE, text)}"
                )
        if "uv_lock" in kinds:
            chunks = text.split("[[package]]")
            self_chunks = [
                c for c in chunks if c.lstrip().startswith(f'name = "{PACKAGE_NAME}"')
            ]
            found = TOML_VERSION_RE.findall(self_chunks[0]) if len(self_chunks) == 1 else []
            if found != [current]:
                loose = (
                    TOML_VERSION_LOOSE_RE.findall(self_chunks[0])
                    if len(self_chunks) == 1
                    else []
                )
                problems.append(
                    f"{rel}: package version does not match {current}: {loose}"
                )
        if "at_ref" in kinds:
            if _distinct(AT_REF_LOOSE_RE, text) != [current]:
                # 値だけでは期待値と同形に見える場合があるため、検出した
                # 参照を @v 付きの実表記のまま示す(bump 側と揃える)
                raw = sorted({m.group(0) for m in AT_REF_LOOSE_RE.finditer(text)})
                problems.append(
                    f"{rel}: @v pinned reference does not match @v{current}: {raw}"
                )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Propagate the version in pyproject.toml to all release-synced files"
    )
    parser.add_argument("version", nargs="?", help="new version (X.Y.Z)")
    parser.add_argument(
        "--check", action="store_true", help="verify version consistency without rewriting"
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="repository root (default: two levels above this script)",
    )
    args = parser.parse_args(argv)

    if args.check:
        problems = check(args.root)
        if problems:
            for problem in problems:
                print(f"MISMATCH: {problem}", file=sys.stderr)
            return 1
        print(f"OK: all targets match the pyproject version ({current_version(args.root)})")
        return 0

    if args.version is None:
        parser.error("specify a new version or --check")
    try:
        old = current_version(args.root)
        summary = bump(args.root, args.version)
    except BumpError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"Updated version {old} -> {args.version}:")
    for rel, count in summary.items():
        print(f"  {rel}: {count} replacement(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
