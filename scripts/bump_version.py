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
AT_REF_RE = re.compile(rf"@v({SEMVER})")
JSON_VERSION_RE = re.compile(rf'"version"\s*:\s*"({SEMVER})"')
TOML_VERSION_RE = re.compile(rf'(?m)^version\s*=\s*"({SEMVER})"$')
DUNDER_VERSION_RE = re.compile(rf'^__version__\s*=\s*"({SEMVER})"$', re.MULTILINE)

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
        raise BumpError(f"pyproject.toml が見つからない: {pyproject}")
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    return data["project"]["version"]


def _distinct(pattern: re.Pattern[str], text: str) -> list[str]:
    return sorted(set(pattern.findall(text)))


def _replace_field(
    rel: str, pattern: re.Pattern[str], text: str, old: str, new: str
) -> tuple[str, int]:
    """版数フィールドのパターンを検証しつつ置換する。

    パターンに一致する版数は現在の版数だけであること(それ以外は想定外
    としてエラー)、最低1件は存在することを要求する。
    """
    found = _distinct(pattern, text)
    if found != [old]:
        raise BumpError(
            f"{rel}: 版数フィールドの値が想定と異なる: {found} (想定: [{old!r}])"
        )
    count = len(pattern.findall(text))
    return pattern.sub(lambda m: m.group(0).replace(old, new), text), count


def _replace_at_refs(rel: str, text: str, old: str, new: str) -> tuple[str, int]:
    found = _distinct(AT_REF_RE, text)
    if found != [old]:
        raise BumpError(
            f"{rel}: @v 固定参照の版数が想定と異なる: {found} (想定: [{old!r}])"
        )
    count = text.count(f"@v{old}")
    return text.replace(f"@v{old}", f"@v{new}"), count


def _replace_uv_lock(rel: str, text: str, old: str, new: str) -> tuple[str, int]:
    """uv.lock の自パッケージブロック内の version 行だけを書き換える。"""
    chunks = text.split("[[package]]")
    hits = []
    for i, chunk in enumerate(chunks):
        head = chunk.lstrip()
        if head.startswith(f'name = "{PACKAGE_NAME}"'):
            hits.append(i)
    if len(hits) != 1:
        raise BumpError(f"{rel}: 自パッケージ({PACKAGE_NAME})のブロックが {len(hits)} 件ある")
    chunk = chunks[hits[0]]
    found = TOML_VERSION_RE.findall(chunk)
    if found != [old]:
        raise BumpError(
            f"{rel}: 自パッケージの version が想定と異なる: {found} (想定: [{old!r}])"
        )
    chunks[hits[0]] = TOML_VERSION_RE.sub(f'version = "{new}"', chunk, count=1)
    return "[[package]]".join(chunks), 1


def _transform(rel: str, kinds: frozenset[str], text: str, old: str, new: str) -> tuple[str, int]:
    total = 0
    if "toml_version" in kinds:
        text, n = _replace_field(rel, TOML_VERSION_RE, text, old, new)
        total += n
    if "dunder_version" in kinds:
        text, n = _replace_field(rel, DUNDER_VERSION_RE, text, old, new)
        total += n
    if "json_version" in kinds:
        text, n = _replace_field(rel, JSON_VERSION_RE, text, old, new)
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
        raise BumpError(f"版数の形式が不正: {new!r} (X.Y.Z で指定すること)")
    old = current_version(root)
    if new == old:
        raise BumpError(f"現在の版数と同じ: {new}")

    planned: list[tuple[Path, str, str, int]] = []
    for rel, kinds in TARGETS:
        path = root / rel
        if not path.is_file():
            raise BumpError(f"対象ファイルが見つからない: {rel}")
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
            problems.append(f"{rel}: ファイルが見つからない")
            continue
        text = path.read_text(encoding="utf-8")
        if "toml_version" in kinds:
            if _distinct(TOML_VERSION_RE, text) != [current]:
                problems.append(
                    f"{rel}: version フィールドが {current} と一致しない: {_distinct(TOML_VERSION_RE, text)}"
                )
        if "dunder_version" in kinds:
            if _distinct(DUNDER_VERSION_RE, text) != [current]:
                problems.append(
                    f"{rel}: __version__ が {current} と一致しない: {_distinct(DUNDER_VERSION_RE, text)}"
                )
        if "json_version" in kinds:
            if _distinct(JSON_VERSION_RE, text) != [current]:
                problems.append(
                    f"{rel}: version フィールドが {current} と一致しない: {_distinct(JSON_VERSION_RE, text)}"
                )
        if "uv_lock" in kinds:
            chunks = text.split("[[package]]")
            self_chunks = [
                c for c in chunks if c.lstrip().startswith(f'name = "{PACKAGE_NAME}"')
            ]
            found = TOML_VERSION_RE.findall(self_chunks[0]) if len(self_chunks) == 1 else []
            if found != [current]:
                problems.append(
                    f"{rel}: 自パッケージの version が {current} と一致しない: {found}"
                )
        if "at_ref" in kinds:
            if _distinct(AT_REF_RE, text) != [current]:
                problems.append(
                    f"{rel}: @v 固定参照が @v{current} と一致しない: {_distinct(AT_REF_RE, text)}"
                )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="pyproject.toml を正として版数を全対象ファイルへ一括反映する"
    )
    parser.add_argument("version", nargs="?", help="新しい版数 (X.Y.Z)")
    parser.add_argument(
        "--check", action="store_true", help="書き換えず、版数の整合だけを検証する"
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="リポジトリルート (既定: スクリプトの親の親)",
    )
    args = parser.parse_args(argv)

    if args.check:
        problems = check(args.root)
        if problems:
            for problem in problems:
                print(f"不一致: {problem}", file=sys.stderr)
            return 1
        print(f"OK: 全対象が pyproject の版数 ({current_version(args.root)}) と一致")
        return 0

    if args.version is None:
        parser.error("新しい版数か --check のいずれかを指定すること")
    try:
        old = current_version(args.root)
        summary = bump(args.root, args.version)
    except BumpError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    print(f"版数を {old} -> {args.version} に更新した:")
    for rel, count in summary.items():
        print(f"  {rel}: {count} 箇所")
    return 0


if __name__ == "__main__":
    sys.exit(main())
