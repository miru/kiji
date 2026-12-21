"""セキュリティ監査(v0.1.16)で直した点のテスト。"""
import asyncio
import dataclasses
import ipaddress
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import feedparser
import pytest
from fastapi.testclient import TestClient

from newsreader import auth, extract, fetcher, jobs, netguard, opml
from newsreader.app import create_app

from .conftest import make_user


# --- テスト用の HTTP サーバー --------------------------------------------------

RSS_JS_LINK = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title><link>https://example.jp/</link>
<item><title>js</title><link>javascript:alert(document.domain)</link><guid>1</guid><description>x</description></item>
<item><title>data</title><link>data:text/html,x</link><guid>2</guid><description>x</description></item>
<item><title>ok</title><link>https://example.jp/ok</link><guid>3</guid><description>x</description></item>
</channel></rss>"""

INTERNAL_RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>INTERNAL</title>
<item><title>secret</title><link>https://example.jp/secret</link><guid>s</guid></item></channel></rss>"""


class _Handler(BaseHTTPRequestHandler):
    hits: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        _Handler.hits.append(self.path)
        if self.path.startswith("/redir"):
            self.send_response(302)
            self.send_header("Location", "/internal")
            self.end_headers()
            return
        body = INTERNAL_RSS if self.path.startswith("/internal") else RSS_JS_LINK
        if self.path.startswith("/big"):
            body = b"<rss>" + b" " * 4096 + b"</rss>"
        self.send_response(200)
        self.send_header("Content-Type", "application/xml")
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def local_server():
    _Handler.hits = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _subscribe(db, uid, url):
    fid = db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?, '', '2026-01-01T00:00:00+00:00')", (url,))
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, title, created_at) VALUES (?,?,'','',"
               "'2026-01-01T00:00:00+00:00')", (uid, fid))
    return fid


def _login(client, username="sato", password="correct-horse-1"):
    r = client.post("/login", data={"username": username, "password": password}, follow_redirects=False)
    assert r.status_code == 303
    return re.search(r'name="csrf-token" content="([^"]+)"', client.get("/settings").text).group(1)


# --- SSRF ---------------------------------------------------------------------

@pytest.mark.parametrize("addr, public", [
    ("8.8.8.8", True),
    ("2001:4860:4860::8888", True),
    ("127.0.0.1", False),
    ("10.1.2.3", False),
    ("192.168.1.1", False),
    ("169.254.169.254", False),
    ("100.64.0.1", False),         # Tailscale・CGNAT
    ("100.100.100.100", False),    # Tailscale の内部サービス
    ("fd7a:115c:a1e0::1", False),  # Tailscale の IPv6
    ("::ffff:127.0.0.1", False),
    ("::1", False),
    ("0.0.0.0", False),
    ("224.0.0.1", False),
])
def test_is_public_ip(addr, public):
    assert netguard.is_public_ip(ipaddress.ip_address(addr)) is public


def test_full_text_rejects_tailscale_address(monkeypatch):
    monkeypatch.setattr(netguard.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("100.101.102.103", 0))])
    assert extract._is_public_host("https://nas.example.ts.net/") is False
    monkeypatch.setattr(netguard.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("93.184.215.14", 0))])
    assert extract._is_public_host("https://example.com/") is True
    assert extract._is_public_host("file:///etc/passwd") is False


def test_feed_fetch_blocks_internal_address(db, settings, local_server):
    s = dataclasses.replace(settings, allow_private_fetch=False)
    uid = make_user(db, admin=False)
    _subscribe(db, uid, local_server + "/internal")
    asyncio.run(jobs.run_cycle(db, s, force=True))
    assert _Handler.hits == []  # 接続していない
    feed = db.one("SELECT status, last_error FROM feeds")
    assert feed["status"] == "error" and "内部ネットワーク" in feed["last_error"]
    assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == 0


def test_feed_fetch_blocks_redirect_to_internal(db, settings, local_server, monkeypatch):
    # /redir だけを「公開アドレス」とみなし、そこから内部(/internal)へのリダイレクトを止められるか
    monkeypatch.setattr(netguard, "check_host", lambda url: "ok" if "/redir" in url else "blocked")
    # 接続時の確認(netguard.GuardedBackend)では、試験用のサーバー(127.0.0.1)を公開アドレスとみなす。
    # リダイレクト先を止めるのは、上の check_host を使う request フック
    monkeypatch.setattr(netguard, "is_public_ip", lambda ip: True)
    s = dataclasses.replace(settings, allow_private_fetch=False)
    uid = make_user(db, admin=False)
    _subscribe(db, uid, local_server + "/redir")
    asyncio.run(jobs.run_cycle(db, s, force=True))
    assert _Handler.hits == ["/redir"]
    assert "内部ネットワーク" in db.one("SELECT last_error FROM feeds")["last_error"]


def test_feed_too_large(db, settings, local_server, monkeypatch):
    monkeypatch.setattr(fetcher, "MAX_FEED_BYTES", 1024)
    uid = make_user(db, admin=False)
    _subscribe(db, uid, local_server + "/big")
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    feed = db.one("SELECT status, last_error FROM feeds")
    assert feed["status"] == "error" and "大きすぎ" in feed["last_error"]


# --- XSS(javascript: リンク) -------------------------------------------------

def test_non_http_links_are_not_stored(db):
    uid = make_user(db, admin=False)
    fid = _subscribe(db, uid, "https://example.jp/feed")
    assert fetcher.store_entries(db, fid, feedparser.parse(RSS_JS_LINK), 60) == 1
    assert [r["url"] for r in db.query("SELECT url FROM articles")] == ["https://example.jp/ok"]


def test_http_url_filter_in_templates(db, settings):
    uid = make_user(db, admin=False)
    fid = _subscribe(db, uid, "https://example.jp/feed")
    # 以前の版で保存されたかもしれない javascript: の記事
    aid = db.execute(
        "INSERT INTO articles(url_key, url, title, published_at, fetched_at, summary_html) "
        "VALUES ('k', 'javascript:alert(1)', 'old', '2026-12-19T00:00:00+00:00', '2026-12-19T00:00:00+00:00', '')")
    db.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,'g')", (aid, fid))
    with TestClient(create_app(settings, db)) as client:
        _login(client)
        for path in ("/?view=all", f"/a/{aid}"):
            assert "javascript:" not in client.get(path).text


# --- 認証・CSRF -----------------------------------------------------------------

def test_password_change_logs_out_other_sessions(db, settings):
    make_user(db, admin=False)
    app = create_app(settings, db)
    with TestClient(app) as a, TestClient(app) as b:
        tok = _login(a)
        _login(b)
        r = a.post("/password", data={"current": "correct-horse-1", "new": "another-pass-22",
                                      "confirm": "another-pass-22", "csrf": tok}, follow_redirects=False)
        assert r.status_code == 303
        assert a.get("/settings", follow_redirects=False).status_code == 200  # 変更した端末は残る
        assert b.get("/settings", follow_redirects=False).status_code == 303  # 他の端末はログアウト


def test_csrf_token_check():
    assert auth.check_csrf_token("abc", "abc")
    assert not auth.check_csrf_token("abc", "abd")
    assert not auth.check_csrf_token("abc", None)
    assert not auth.check_csrf_token("abc", "")
    assert not auth.check_csrf_token("abc", "あいう")


def test_login_unknown_user_still_hashes(db, settings, monkeypatch):
    calls = []
    orig = auth.verify_password
    monkeypatch.setattr(auth, "verify_password", lambda p, s: calls.append(s) or orig(p, s))
    make_user(db, admin=False)
    with TestClient(create_app(settings, db)) as client:
        r = client.post("/login", data={"username": "nobody", "password": "x" * 12})
        assert "違います" in r.text
    assert len(calls) == 1  # 存在しないユーザーでもパスワードの照合を 1 回行う


# --- OPML -----------------------------------------------------------------------

def test_opml_rejects_doctype_in_utf16(db):
    uid = make_user(db)
    evil = ('<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE opml [<!ENTITY a "aaaa">]>'
            '<opml><body><outline xmlUrl="https://example.jp/&a;"/></body></opml>').encode("utf-16")
    assert b"<!DOCTYPE" not in evil
    with pytest.raises(ValueError):
        opml.import_opml(db, uid, evil)


def test_opml_utf16_without_doctype_is_ok(db):
    uid = make_user(db)
    data = ('<?xml version="1.0" encoding="UTF-16"?><opml><body>'
            '<outline text="f" xmlUrl="https://example.jp/feed"/></body></opml>').encode("utf-16")
    assert len(opml.import_opml(db, uid, data).added) == 1


def test_unresolvable_host_is_connect_error(db, settings, monkeypatch):
    # 名前解決できないときは「内部アドレス」ではなく接続エラーとして記録する
    monkeypatch.setattr(netguard, "check_host", lambda url: "unresolved")
    s = dataclasses.replace(settings, allow_private_fetch=False)
    uid = make_user(db, admin=False)
    _subscribe(db, uid, "https://no-such-host.invalid/feed")
    asyncio.run(jobs.run_cycle(db, s, force=True))
    err = db.one("SELECT last_error FROM feeds")["last_error"]
    assert "ConnectError" in err and "内部ネットワーク" not in err
