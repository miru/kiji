#!/usr/bin/env python3
"""文書の整合チェック。

確かめること:
- 必要な文書があること
- 日本語版と英語版(README・仕様書)で、見出しの階層の並び・表の数・コードブロックの数が同じこと
- 文書の中の相対リンクの行き先と、見出しへのリンク(#...)があること
- コードと deploy/kiji.env.example に出てくる環境変数が、仕様書の日英両方に載っていること
- kiji.env の書き方の例(deploy/kiji.env.example と、文書の代入だけのコードブロック)で、値に空白があれば
  ダブルクォートで囲んでいること(install.sh などが bash で読み込むため。systemd の EnvironmentFile も同じ書き方を読める)
- changelog.md に今の版(newsreader/__init__.py の __version__)の項目があること
- --deny で渡した語が、文書とコードに含まれていないこと(語そのものはリポジトリに書かない)

使い方: python tools/check_docs.py [--deny 語 ...]
問題があれば一覧を出して終了コード 1、なければ 0 で終わります。標準ライブラリだけで動きます。
"""
from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

REQUIRED = [
    "README.md",
    "README_ja.md",
    "README_en.md",
    "docs/SPEC_ja.md",
    "docs/SPEC_en.md",
    "changelog.md",
    "AGENTS.md",
    "AGENTS-miru.md",
    "CLAUDE.md",
]
LICENSE_FILE = "LICENSE"
# Apache License 2.0 の本文(https://www.apache.org/licenses/LICENSE-2.0.txt)にある行
LICENSE_MARKERS = ("Apache License", "Version 2.0, January 2004",
                   "TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION")
PAIRS = [("README_ja.md", "README_en.md"), ("docs/SPEC_ja.md", "docs/SPEC_en.md")]
SPECS = ["docs/SPEC_ja.md", "docs/SPEC_en.md"]
ENV_SOURCES = ["newsreader", "deploy/kiji.env.example"]
ENV_RE = re.compile(r"\b(NEWS_[A-Z0-9_]+|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_API_KEY)\b")
# --deny で調べるファイル
DENY_SUFFIXES = {".md", ".py", ".sh", ".html", ".js", ".css", ".txt", ".example", ".service", ".webmanifest", ".svg"}
DENY_SKIP_DIRS = {".git", "__pycache__", "venv", ".venv", "data", "node_modules"}

FENCE_RE = re.compile(r"^\s*(```|~~~)")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}")
LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def split_lines(text: str) -> list[tuple[str, bool]]:
    """各行と、それがコードブロックの中かどうか。"""
    out = []
    in_code = False
    for line in text.splitlines():
        if FENCE_RE.match(line):
            out.append((line, True))
            in_code = not in_code
            continue
        out.append((line, in_code))
    return out


def structure(text: str) -> dict:
    headings = []
    tables = 0
    fences = 0
    for line, in_code in split_lines(text):
        if FENCE_RE.match(line):
            fences += 1
            continue
        if in_code:
            continue
        m = HEADING_RE.match(line)
        if m:
            headings.append(len(m.group(1)))
        elif TABLE_SEP_RE.match(line) and "|" in line:
            tables += 1
    return {"headings": headings, "tables": tables, "code_blocks": fences // 2}


def github_slug(heading: str) -> str:
    """GitHub が見出しに付けるアンカー名(重複時の -1 などは anchors() で付ける)。"""
    s = re.sub(r"`|\*\*|__", "", heading)
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = s.strip().lower()
    kept = []
    for ch in s:
        cat = unicodedata.category(ch)
        if ch in "-_" or cat[0] in ("L", "N", "M"):
            kept.append(ch)
        elif ch == " ":
            kept.append("-")
    return "".join(kept)


def anchors(text: str) -> set[str]:
    seen: dict[str, int] = {}
    result = set()
    for line, in_code in split_lines(text):
        if in_code:
            continue
        m = HEADING_RE.match(line)
        if not m:
            continue
        slug = github_slug(m.group(2))
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        result.add(slug if n == 0 else f"{slug}-{n}")
    return result


def check_required(problems: list[str]) -> None:
    for rel in REQUIRED:
        if not (ROOT / rel).is_file():
            problems.append(f"{rel}: ファイルがありません")


def check_license(problems: list[str]) -> None:
    path = ROOT / LICENSE_FILE
    if not path.is_file():
        problems.append(f"{LICENSE_FILE}: ファイルがありません")
        return
    text = path.read_text(encoding="utf-8")
    if not all(m in text for m in LICENSE_MARKERS):
        problems.append(f"{LICENSE_FILE}: Apache License 2.0 の本文ではありません")


def check_pairs(problems: list[str]) -> None:
    for ja, en in PAIRS:
        if not ((ROOT / ja).is_file() and (ROOT / en).is_file()):
            continue
        a, b = structure(read(ja)), structure(read(en))
        if a["headings"] != b["headings"]:
            problems.append(
                f"{ja} と {en}: 見出しの階層の並びが違います"
                f"({len(a['headings'])} 個と {len(b['headings'])} 個。{first_diff(a['headings'], b['headings'])})"
            )
        for key, label in (("tables", "表"), ("code_blocks", "コードブロック")):
            if a[key] != b[key]:
                problems.append(f"{ja} と {en}: {label}の数が違います({a[key]} と {b[key]})")


def first_diff(a: list[int], b: list[int]) -> str:
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return f"{i + 1} 個目が {'#' * x} と {'#' * y}"
    return f"{min(len(a), len(b)) + 1} 個目から片方にしかありません"


def markdown_files() -> list[Path]:
    files = [ROOT / rel for rel in REQUIRED if (ROOT / rel).is_file()]
    for p in sorted((ROOT / "docs").glob("*.md")) if (ROOT / "docs").is_dir() else []:
        if p not in files:
            files.append(p)
    return files


def check_links(problems: list[str]) -> None:
    anchor_cache: dict[Path, set[str]] = {}

    def anchors_of(path: Path) -> set[str]:
        if path not in anchor_cache:
            anchor_cache[path] = anchors(path.read_text(encoding="utf-8"))
        return anchor_cache[path]

    for path in markdown_files():
        rel = path.relative_to(ROOT).as_posix()
        for line, in_code in split_lines(path.read_text(encoding="utf-8")):
            if in_code:
                continue
            # インラインコードの中はリンクとして扱わない
            line = re.sub(r"`[^`]*`", "", line)
            for target in LINK_RE.findall(line):
                if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I):
                    continue  # http: や mailto: など外部
                file_part, _, frag = target.partition("#")
                dest = (path.parent / file_part).resolve() if file_part else path
                if not dest.exists():
                    problems.append(f"{rel}: リンク先がありません: {target}")
                    continue
                if frag and dest.suffix == ".md" and frag not in anchors_of(dest):
                    problems.append(f"{rel}: 見出しへのリンク先がありません: {target}")


def env_vars_in_sources() -> set[str]:
    names: set[str] = set()
    for rel in ENV_SOURCES:
        p = ROOT / rel
        files = sorted(p.rglob("*.py")) if p.is_dir() else [p]
        for f in files:
            names.update(ENV_RE.findall(f.read_text(encoding="utf-8")))
    return names


def check_env(problems: list[str]) -> None:
    names = env_vars_in_sources()
    for spec in SPECS:
        if not (ROOT / spec).is_file():
            continue
        text = read(spec)
        missing = sorted(n for n in names if not re.search(rf"`{re.escape(n)}`", text))
        if missing:
            problems.append(f"{spec}: 環境変数が載っていません: {', '.join(missing)}")


ASSIGN_RE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")


def _env_value_problem(value: str) -> str | None:
    """kiji.env の 1 行の値が bash でそのまま読めるか。読めなければ理由を返す。"""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return None if '"' not in value[1:-1] else "値の中にダブルクォートがあります"
    if re.search(r"\s#", value):
        return "値の後ろにコメントがあります(systemd の EnvironmentFile は行の途中の # をコメントとみなさず、値に含める)"
    if re.search(r"\s", value):
        return "値に空白があるのにダブルクォートで囲んでいません(bash で読むと空白の後ろがコマンドになる)"
    return None


def env_example_lines() -> list[tuple[str, int, str, str]]:
    """(ファイル, 行番号, 名前, 値)。kiji.env.example の「# NAME=値」と、文書の代入だけのコードブロックの行。"""
    out = []
    rel = "deploy/kiji.env.example"
    if (ROOT / rel).is_file():
        for no, line in enumerate(read(rel).splitlines(), 1):
            m = ASSIGN_RE.match(re.sub(r"^#\s?", "", line))
            if m and (ENV_RE.fullmatch(m.group(1)) or not line.startswith("#")):
                out.append((rel, no, m.group(1), m.group(2)))
    for path in markdown_files():
        rel = path.relative_to(ROOT).as_posix()
        block: list[tuple[int, str]] = []
        in_code = False
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if FENCE_RE.match(line):
                if in_code and block and all(ASSIGN_RE.match(t) for _, t in block):
                    out.extend((rel, n, ASSIGN_RE.match(t).group(1), ASSIGN_RE.match(t).group(2)) for n, t in block)
                in_code, block = not in_code, []
                continue
            if in_code and line.strip() and not line.lstrip().startswith("#"):
                block.append((no, line))
    return out


def check_env_examples(problems: list[str]) -> None:
    for rel, no, name, value in env_example_lines():
        why = _env_value_problem(value)
        if why:
            problems.append(f"{rel}:{no}: {name}: {why}")


def current_version() -> str:
    m = re.search(r'__version__\s*=\s*"([^"]+)"', read("newsreader/__init__.py"))
    if not m:
        raise SystemExit("newsreader/__init__.py に __version__ がありません")
    return m.group(1)


def check_changelog(problems: list[str]) -> None:
    if not (ROOT / "changelog.md").is_file():
        return
    version = current_version()
    if not re.search(rf"^##\s+v?{re.escape(version)}\b", read("changelog.md"), re.M):
        problems.append(f"changelog.md: 今の版 {version} の項目(## {version} ...)がありません")


def check_deny(words: list[str], problems: list[str]) -> None:
    words = [w for w in words if w.strip()]
    if not words:
        return
    for p in sorted(ROOT.rglob("*")):
        if not p.is_file() or any(part in DENY_SKIP_DIRS for part in p.relative_to(ROOT).parts):
            continue
        if p.suffix not in DENY_SUFFIXES and p.name not in ("AGENTS.md", "AGENTS-miru.md"):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        low = text.lower()
        for i, w in enumerate(words, 1):
            if w.lower() in low:
                # 語そのものは出力しない(ログに残さないため)
                problems.append(f"{p.relative_to(ROOT).as_posix()}: --deny の {i} 番目の語が含まれています")


def run(deny: list[str] | None = None) -> list[str]:
    problems: list[str] = []
    check_required(problems)
    check_license(problems)
    check_pairs(problems)
    check_links(problems)
    check_env(problems)
    check_env_examples(problems)
    check_changelog(problems)
    check_deny(deny or [], problems)
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="文書の整合チェック")
    ap.add_argument("--deny", action="append", default=[], metavar="語",
                    help="文書とコードに含まれていてはいけない語(複数指定可、大文字小文字を区別しない)")
    args = ap.parse_args(argv)
    problems = run(args.deny)
    if problems:
        print(f"問題が {len(problems)} 件あります:")
        for p in problems:
            print(f"- {p}")
        return 1
    print("文書の整合チェック: 問題はありません")
    return 0


if __name__ == "__main__":
    sys.exit(main())
