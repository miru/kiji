"""攻撃手法の確認(v0.1.35)で見つけた問題の試験: 悪意あるフィードによる長時間の処理、大きすぎる送信、
Cookie の名前、HSTS、別サイトからの既読、アクセスログ、500 の応答のヘッダー、購読数の上限など。"""
import time

from newsreader import adfilter


# --- 悪意あるフィード: 制御文字 + 深い入れ子 ------------------------------------------------------


def test_control_char_with_deep_nesting_is_cleaned_quickly():
    # 制御文字があると lxml が ValueError を出し、以前は生の入力をそのまま nh3 に渡していた(入れ子の深さに対して
    # 二乗より悪い時間がかかり、取得の書き込みトランザクションを握ったまま数十分止まった)
    n = 40000
    raw = "\x01<p>本文</p>" + "<div>" * n + "x" + "</div>" * n
    start = time.monotonic()
    out = adfilter.clean_html(raw)
    assert time.monotonic() - start < 2.0
    assert "本文" in out and "\x01" not in out


def test_control_chars_are_removed_but_content_kept():
    out = adfilter.clean_html("<p>a\x01b\x0bc<script>alert(1)</script><a href='javascript:x'>l</a></p>")
    assert "abc" in out and "script" not in out and "javascript" not in out
    assert adfilter.html_to_text("<p>a\x01b</p>") == "ab"
    assert adfilter.first_image('\x01<img src="https://example.com/a.jpg" width="300">') == "https://example.com/a.jpg"


def test_huge_entry_is_truncated():
    raw = "<p>" + "あ" * (adfilter.MAX_HTML_CHARS * 2) + "</p>"
    start = time.monotonic()
    out = adfilter.clean_html(raw)
    assert time.monotonic() - start < 5.0
    assert len(out) <= adfilter.MAX_HTML_CHARS + 100


# --- Web の受け口 -------------------------------------------------------------------------------

import dataclasses  # noqa: E402
import logging  # noqa: E402
import re  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from newsreader import app as app_module  # noqa: E402
from newsreader import netguard, opml, public  # noqa: E402
from newsreader.app import create_app  # noqa: E402
from newsreader.db import now_iso  # noqa: E402

from .conftest import make_user  # noqa: E402


def _login(client, username="sato", password="correct-horse-1"):
    r = client.post("/login", data={"username": username, "password": password}, follow_redirects=False)
    assert r.status_code == 303
    return re.search(r'name="csrf-token" content="([^"]+)"', client.get("/settings").text).group(1)


def test_oversized_body_is_rejected_before_login(db, settings):
    with TestClient(create_app(settings, db)) as client:
        big = b"username=a&password=" + b"x" * (app_module.MAX_REQUEST_BODY + 10)
        r = client.post("/login", content=big, headers={"content-type": "application/x-www-form-urlencoded"})
        assert r.status_code == 413
        assert r.headers.get("x-frame-options") == "DENY"


def test_oversized_streamed_body_without_length_is_cut(db, settings):
    sent = {"n": 0}

    def chunks():
        for _ in range(64):
            sent["n"] += 1
            yield b"x" * (256 * 1024)

    with TestClient(create_app(settings, db)) as client:
        r = client.post("/login", content=chunks(), headers={"content-type": "application/x-www-form-urlencoded"})
        assert r.status_code == 413


def test_normal_forms_and_opml_upload_still_work(db, settings):
    make_user(db)
    with TestClient(create_app(settings, db)) as client:
        csrf = _login(client)
        opml_body = (b'<?xml version="1.0"?><opml version="2.0"><body>'
                     + b'<outline text="x" xmlUrl="https://example.com/feed.xml"/>' * 10 + b"</body></opml>")
        opml_body += b"<!--" + b"p" * (1024 * 1024) + b"-->"  # 1MB を超えても OPML の上限(2MB)までは通る
        r = client.post("/settings/opml/import", data={"csrf": csrf}, files={"file": ("a.opml", opml_body)},
                        follow_redirects=False)
        assert r.status_code == 303


def test_host_prefixed_cookies_and_hsts_over_https(db, settings):
    make_user(db)
    s = dataclasses.replace(settings, cookie_secure=True)
    with TestClient(create_app(s, db), base_url="https://testserver") as client:
        r = client.post("/login", data={"username": "sato", "password": "correct-horse-1"}, follow_redirects=False)
        assert r.status_code == 303
        cookie = r.headers["set-cookie"]
        assert cookie.startswith("__Host-kiji_session=") and "Secure" in cookie and "Path=/" in cookie
        assert "Domain" not in cookie
        page = client.get("/")
        assert page.status_code == 200
        assert page.headers["strict-transport-security"].startswith("max-age=")
        # 名前に __Host- の無い Cookie(同じ親ドメインのほかのホストが送り込めるもの)ではログインにならない
        token = client.cookies.get("__Host-kiji_session")
        client.cookies.clear()
        client.cookies.set("kiji_session", token)
        r = client.get("/", follow_redirects=False)
        assert r.status_code == 303
        # その古い名前の Cookie は、サーバー側のセッションごと消す
        assert 'kiji_session=""' in r.headers.get("set-cookie", "") or "kiji_session=;" in r.headers.get("set-cookie", "")
        assert db.one("SELECT COUNT(*) AS n FROM sessions")["n"] == 0


def test_plain_http_keeps_old_cookie_name_and_no_hsts(db, settings):
    make_user(db)
    with TestClient(create_app(settings, db)) as client:
        r = client.post("/login", data={"username": "sato", "password": "correct-horse-1"}, follow_redirects=False)
        assert r.headers["set-cookie"].startswith("kiji_session=")
        assert "strict-transport-security" not in client.get("/").headers


def _article(db, uid):
    fid = db.execute("INSERT INTO feeds(url, title, created_at) VALUES ('https://example.com/f', 'f', ?)", (now_iso(),))
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, title, created_at) VALUES (?,?,'','',?)",
               (uid, fid, now_iso()))
    aid = db.execute("""INSERT INTO articles(url, url_key, title, published_at, fetched_at, summary_html, text_snippet)
                        VALUES ('https://example.com/a', 'k-a', '見出し', ?, ?, '<p>x</p>', 'x')""",
                     (now_iso(), now_iso()))
    db.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)", (aid, fid, "g-a"))
    return aid


@pytest.mark.parametrize("site, read", [("cross-site", False), ("same-site", False), ("same-origin", True),
                                        ("none", True), (None, True)])
def test_opening_article_from_another_site_does_not_mark_read(db, settings, site, read):
    uid = make_user(db)
    aid = _article(db, uid)
    with TestClient(create_app(settings, db)) as client:
        _login(client)
        headers = {"sec-fetch-site": site} if site else {}
        r = client.get(f"/a/{aid}", headers=headers)
        assert r.status_code == 200  # 記事は表示する
    row = db.one("SELECT read_at FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, aid))
    assert bool(row and row["read_at"]) is read


def test_unhandled_error_response_has_security_headers(db, settings, monkeypatch):
    make_user(db)
    app = create_app(settings, db)

    @app.get("/boom-test")
    def boom():
        raise RuntimeError("内部の情報")

    with TestClient(app, raise_server_exceptions=False) as client:
        r = client.get("/boom-test")
        assert r.status_code == 500
        assert r.text == "Internal Server Error"
        assert r.headers.get("x-frame-options") == "DENY"
        assert "frame-ancestors 'none'" in r.headers.get("content-security-policy", "")


def test_manual_subscription_respects_per_user_limit(db, settings, monkeypatch):
    uid = make_user(db)
    monkeypatch.setattr(opml, "MAX_SUBSCRIPTIONS_PER_USER", 2)
    for i in range(2):
        fid = db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?, '', ?)",
                         (f"https://example.com/{i}", now_iso()))
        db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, title, created_at) VALUES (?,?,'','',?)",
                   (uid, fid, now_iso()))
    with TestClient(create_app(settings, db)) as client:
        csrf = _login(client)
        r = client.post("/settings/subscriptions/add", data={"csrf": csrf, "url": "https://example.org/feed"},
                        follow_redirects=True)
        assert "2 件まで" in r.text
        r = client.post("/settings/subscriptions/page", data={"csrf": csrf, "url": "https://example.org/page"},
                        follow_redirects=True)
        assert "2 件まで" in r.text
    assert db.one("SELECT COUNT(*) AS n FROM subscriptions WHERE user_id = ?", (uid,))["n"] == 2


def test_access_log_drops_query_strings():
    netguard.install_access_log_filter()
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                            ("127.0.0.1:1", "GET", "/later/add?url=https%3A%2F%2Fsecret.example%2F&title=x", "1.1", 303),
                            None)
    for f in logging.getLogger("uvicorn.access").filters:
        f.filter(rec)
    msg = rec.getMessage()
    assert "secret.example" not in msg and "/later/add?…" in msg and "303" in msg


def test_public_listener_limits_concurrency(monkeypatch, settings):
    seen = {}

    class FakeServer:
        def __init__(self, config):
            seen.setdefault("configs", []).append(config)
            self.should_exit = False

        async def serve(self):
            return None

    import uvicorn
    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    s = dataclasses.replace(settings, public_port=18999)
    public.run(object(), s, host="127.0.0.1", port=18998, proxy_headers=False, forwarded_allow_ips="")
    pub = [c for c in seen["configs"] if c.port == 18999][0]
    assert pub.limit_concurrency == public.PUBLIC_MAX_CONCURRENCY
