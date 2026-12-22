"""tools/check_docs.py(文書の整合チェック)の試験。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location("check_docs", ROOT / "tools" / "check_docs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


check_docs = _load()


def test_repository_docs_are_consistent():
    assert check_docs.run() == []


def test_structure_counts_headings_tables_and_code_blocks():
    text = "# A\n\n## B\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```bash\n# not a heading\n```\n\n### C\n"
    s = check_docs.structure(text)
    assert s == {"headings": [1, 2, 3], "tables": 1, "code_blocks": 1}


def test_github_slug_keeps_japanese_and_drops_punctuation():
    assert check_docs.github_slug("待ち受けアドレスを変える") == "待ち受けアドレスを変える"
    assert check_docs.github_slug("Changing the listen address") == "changing-the-listen-address"
    assert check_docs.github_slug("Reverse proxy (nginx, Caddy, etc.)") == "reverse-proxy-nginx-caddy-etc"
    assert check_docs.github_slug("`kiji-admin`") == "kiji-admin"


def test_duplicate_headings_get_numbered_anchors():
    assert check_docs.anchors("## kiji-admin\n\n## kiji-admin\n") == {"kiji-admin", "kiji-admin-1"}


def test_env_vars_include_settings_and_api_keys():
    names = check_docs.env_vars_in_sources()
    assert {"NEWS_DATA_DIR", "NEWS_ROOT_PATH", "ANTHROPIC_API_KEY", "GOOGLE_TRANSLATE_API_KEY"} <= names


def test_deny_reports_without_echoing_the_word(tmp_path, monkeypatch):
    (tmp_path / "x.md").write_text("hello SecretName here\n", encoding="utf-8")
    monkeypatch.setattr(check_docs, "ROOT", tmp_path)
    problems: list[str] = []
    check_docs.check_deny(["secretname"], problems)
    assert problems == ["x.md: --deny の 1 番目の語が含まれています"]
    assert "secretname" not in problems[0].lower()


def test_env_value_rules():
    v = check_docs._env_value_problem
    assert v("160.79.104.0/21") is None
    assert v('"160.79.104.0/21 153.61.208.0/20"') is None
    assert "ダブルクォート" in v("160.79.104.0/21 153.61.208.0/20")
    assert "コメント" in v("false   # comment")
    assert v('"a"b"') is not None


def test_env_example_parses_the_same_in_bash(tmp_path):
    """kiji.env.example の例をすべて有効にしても、bash で誤りなく読め、値が書いたとおりになること。"""
    import shutil
    import subprocess
    if not shutil.which("bash"):
        import pytest
        pytest.skip("bash がありません")
    lines = check_docs.env_example_lines()
    example = [(n, val) for rel, _, n, val in lines if rel == "deploy/kiji.env.example"]
    assert any(n == "NEWS_PUBLIC_ALLOW_IPS" for n, _ in example)
    env_file = tmp_path / "kiji.env"
    env_file.write_text("".join(f"{n}={val}\n" for n, val in example), encoding="utf-8")
    names = sorted({n for n, _ in example})
    script = "set -eu; set -a; . \"$1\"; set +a; " + "; ".join(f'printf "%s\\0" "${{{n}-}}"' for n in names)
    r = subprocess.run(["bash", "-c", script, "bash", str(env_file)], capture_output=True, env={"PATH": "/usr/bin:/bin"})
    assert r.returncode == 0 and r.stderr == b"", r.stderr.decode()
    got = dict(zip(names, r.stdout.decode().split("\0")))
    last = {}
    for n, val in example:
        val = val.strip()
        last[n] = val[1:-1] if len(val) >= 2 and val[0] == val[-1] == '"' else val
    assert got == last


def test_repository_has_apache_license():
    problems: list[str] = []
    check_docs.check_license(problems)
    assert problems == []


def test_license_check_reports_missing_or_other_license(tmp_path, monkeypatch):
    monkeypatch.setattr(check_docs, "ROOT", tmp_path)
    problems: list[str] = []
    check_docs.check_license(problems)
    assert problems == ["LICENSE: ファイルがありません"]
    (tmp_path / "LICENSE").write_text("MIT License\n", encoding="utf-8")
    problems = []
    check_docs.check_license(problems)
    assert problems == ["LICENSE: Apache License 2.0 の本文ではありません"]
