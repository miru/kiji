"""リバースプロキシ配下(ルート・サブパス)での動作。"""
import asyncio
import dataclasses
import re

import pytest
from fastapi.testclient import TestClient

from newsreader import jobs, opml
from newsreader.app import _safe_next, create_app
from newsreader.config import normalize_root_path

from .conftest import make_user, opml_for

# 接頭辞の付いていないアプリ内リンク(href="/settings" など)。外部 URL(https://…)は対象外
UNPREFIXED = re.compile(r'(?:href|action|src)="/(?!kiji/)')


def test_normalize_root_path():
    assert normalize_root_path("") == ""
    assert normalize_root_path("/") == ""
    assert normalize_root_path("kiji") == "/kiji"
    assert normalize_root_path("/kiji/") == "/kiji"
    assert normalize_root_path(" /apps/kiji ") == "/apps/kiji"
    for bad in ("/ki ji", "/kiji?x", "/../etc", "/a//b", '/"x'):
        with pytest.raises(ValueError):
            normalize_root_path(bad)


def test_root_path_must_not_clash_with_app_paths(db, settings):
    # /a/1(記事)や /static と区別できなくなる接頭辞は使えない
    for bad in ("/a", "/static", "/settings/x"):
        with pytest.raises(ValueError):
            create_app(dataclasses.replace(settings, root_path=bad), db)


def test_safe_next_rejects_other_sites():
    assert _safe_next("/settings") == "/settings"
    for bad in ("//evil.example", "/\\evil.example", "https://evil.example", ""):
        assert _safe_next(bad) == "/"


def test_root_deploy_is_unchanged(db, settings):
    make_user(db)
    with TestClient(create_app(settings, db)) as c:
        r = c.get("/settings", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login?next=/settings"
        r = c.post("/login", data={"username": "sato", "password": "correct-horse-1", "next": "/settings"},
                   follow_redirects=False)
        assert r.headers["location"] == "/settings"
        assert "Path=/;" in r.headers["set-cookie"] or r.headers["set-cookie"].endswith("Path=/")
        html = c.get("/settings").text
        assert 'href="/static/style.css' in html and 'action="/settings/reading"' in html
        assert '<meta name="kiji-root" content="">' in html


@pytest.mark.parametrize("strip", [True, False], ids=["prefix-stripped", "prefix-kept"])
def test_sub_path_deploy(db, settings, feed_server, strip):
    """/kiji の下に置いたとき。プロキシが接頭辞を外す設定でも、付けたまま渡す設定でも動く。"""
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    app = create_app(dataclasses.replace(settings, root_path="/kiji"), db)
    # ブラウザから見た URL は常に /kiji/…。プロキシが外す場合、アプリには /… で届く
    up = (lambda p: p) if strip else (lambda p: "/kiji" + p)

    with TestClient(app) as c:
        # 接頭辞だけ → 末尾にスラッシュを付けて転送
        if not strip:
            r = c.get("/kiji?view=all", follow_redirects=False)
            assert r.status_code == 307 and r.headers["location"] == "/kiji/?view=all"

        # 未ログイン → 接頭辞付きのログイン画面へ。next= はアプリ内のパス
        r = c.get(up("/settings"), follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/kiji/login?next=/settings"
        login = c.get(up("/login")).text
        assert 'action="/kiji/login"' in login and 'src="/kiji/static/icon.svg"' in login
        assert not UNPREFIXED.search(login)

        r = c.post(up("/login"), data={"username": "sato", "password": "correct-horse-1", "next": "/settings"},
                   follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/kiji/settings"
        cookie = r.headers["set-cookie"]
        assert "Path=/kiji/" in cookie
        token = re.search(r"kiji_session=([^;]+)", cookie).group(1)
        c.cookies.clear()
        c.cookies.set("kiji_session", token)  # どちらの経路でも送るように(実際のブラウザは /kiji/ 配下にだけ送る)

        for page in ("/", "/settings", "/vuln", "/admin", "/?view=all"):
            r = c.get(up(page))
            assert r.status_code == 200, page
            assert '<meta name="kiji-root" content="/kiji">' in r.text
            assert 'href="/kiji/static/style.css' in r.text
            bad = UNPREFIXED.findall(r.text)
            assert not bad, (page, bad)
        home = c.get(up("/?view=all")).text
        csrf = re.search(r'name="csrf-token" content="([^"]+)"', home).group(1)
        art_id = int(re.search(r'href="/kiji/a/(\d+)"', home).group(1))
        # 現在地の表示(サイドバー・ヘッダー)は接頭辞を除いたパスで判定する
        assert re.search(r'<a href="/kiji/settings" class="active"', c.get(up("/settings")).text)

        assert c.get(up(f"/a/{art_id}")).status_code == 200
        r = c.post(up("/api/mark-read"), json={"ids": [art_id]}, headers={"X-CSRF-Token": csrf})
        assert r.status_code == 200 and r.json()["ok"]

        # あとで読む: 一覧・記事画面のリンクと「読み終えて次へ」のリダイレクト
        r = c.post(up(f"/api/articles/{art_id}/state"), json={"starred": True}, headers={"X-CSRF-Token": csrf})
        assert r.status_code == 200 and r.json()["later_count"] == 1
        for page in ("/?view=later", "/?view=later_done", f"/a/{art_id}"):
            html = c.get(up(page)).text
            bad = UNPREFIXED.findall(html)
            assert not bad, (page, bad)
        assert f'action="/kiji/later/{art_id}/done"' in c.get(up(f"/a/{art_id}")).text
        r = c.post(up(f"/later/{art_id}/done"), data={"csrf": csrf}, follow_redirects=False)
        assert r.headers["location"].startswith("/kiji/?view=later&msg=")

        # フォームの送信後のリダイレクトにも接頭辞が付く
        r = c.post(up("/settings/reading"), data={"csrf": csrf, "scroll_read": "1"}, follow_redirects=False)
        assert r.headers["location"].startswith("/kiji/settings?msg=")
        r = c.post(up("/mark-all-read"), data={"csrf": csrf, "view": "unread", "upto": "999999", "next": "/vuln?view=all"},
                   follow_redirects=False)
        assert r.headers["location"].startswith("/kiji/vuln?view=all&msg=")

        # 静的ファイルと manifest(アイコンは manifest からの相対パス)
        assert c.get(up("/static/app.js")).status_code == 200
        manifest = c.get(up("/static/manifest.webmanifest")).json()
        assert manifest["start_url"] == "../" and all("/" not in i["src"] for i in manifest["icons"])
        assert c.get(up("/favicon.ico")).status_code == 200
        assert c.get(up("/healthz")).text == "ok"

        r = c.post(up("/logout"), data={"csrf": csrf}, follow_redirects=False)
        assert r.headers["location"] == "/kiji/login"
        assert "Path=/kiji/" in r.headers["set-cookie"]


# --- 待ち受けアドレス -----------------------------------------------------------

def test_listen_address_from_env(tmp_path, monkeypatch):
    from newsreader.config import load_settings

    monkeypatch.setenv("NEWS_DATA_DIR", str(tmp_path))
    for k in ("NEWS_HOST", "NEWS_PORT", "NEWS_FORWARDED_ALLOW_IPS"):
        monkeypatch.delenv(k, raising=False)
    s = load_settings()
    assert (s.listen_host, s.listen_port, s.forwarded_allow_ips) == ("127.0.0.1", 8000, "127.0.0.1")

    monkeypatch.setenv("NEWS_HOST", " 0.0.0.0 ")
    monkeypatch.setenv("NEWS_PORT", "8080")
    monkeypatch.setenv("NEWS_FORWARDED_ALLOW_IPS", "10.0.0.5,10.0.0.6")
    s = load_settings()
    assert (s.listen_host, s.listen_port, s.forwarded_allow_ips) == ("0.0.0.0", 8080, "10.0.0.5,10.0.0.6")

    for bad in ("0", "65536", "http", "-1"):
        monkeypatch.setenv("NEWS_PORT", bad)
        with pytest.raises(ValueError):
            load_settings()


def test_serve_uses_settings_and_cli_overrides(settings, monkeypatch):
    import uvicorn

    from newsreader import __main__ as cli

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))
    monkeypatch.setattr(cli, "settings", dataclasses.replace(
        settings, listen_host="0.0.0.0", listen_port=8080, forwarded_allow_ips="10.0.0.5"))
    monkeypatch.setattr("newsreader.app.create_app", lambda: object())
    cli.main(["serve"])
    cli.main(["serve", "--host", "127.0.0.1", "--port", "9000"])
    assert [(c["host"], c["port"], c["forwarded_allow_ips"]) for c in calls] == [
        ("0.0.0.0", 8080, "10.0.0.5"), ("127.0.0.1", 9000, "10.0.0.5")]
