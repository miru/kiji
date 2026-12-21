"""監査の指摘(fix-C)のテスト。

C1: URL で「あとで読む」に入れた記事は利用者ごとの行にし、ほかの利用者のフィードの記事(要約・AI の出力)を
    見せない。応答・取得の有無が「ほかの利用者がその URL の記事を持っているか」で変わらない。
C2: どのフィードにも紐付いていない記事の行にフィードが初めて紐付くとき、内容をフィードの記事で置き換える。
C3: netguard: 実際に接続した相手のアドレスも確かめる(DNS rebinding 対策)。外部へ接続するクライアントすべて。
C4: Content-Type が重なって届いても HTML と判定する。
"""
import asyncio
import dataclasses
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest
from fastapi.testclient import TestClient

from newsreader import discover, extract, fetcher, jobs, later_add, netguard, opml, pagefeed
from newsreader.app import create_app
from newsreader.db import Database, now_iso
from newsreader.urls import article_key

from .conftest import make_user, opml_for
from .test_flow import _csrf, _login

SENTINELS = ("フィードだけの秘密の要約", "AI がフィードの記事に付けた注釈", "フィードの見出しの訳")


def _add(c, token, url):
    return c.post("/later/add", data={"url": url, "csrf": token}, follow_redirects=False)


def _feed_article(db, slug):
    return db.one("""SELECT a.* FROM articles a JOIN article_feeds af ON af.article_id = a.id
                     WHERE a.url LIKE ? GROUP BY a.id""", (f"%/articles/{slug}.html",))


# --- C1 ------------------------------------------------------------------------

def test_url_in_other_users_feed_is_not_reused(db, settings, feed_server):
    """ほかの利用者が購読しているフィードの記事の URL を入れても、その行は使わず、要約・AI の出力も見えない。"""
    a = make_user(db)
    b = make_user(db, "suzuki", admin=False)
    opml.import_opml(db, b, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    feed_row = _feed_article(db, "car1")
    db.execute("""UPDATE articles SET summary_html = ?, text_snippet = ?, vuln_ai = ?, title_ja = ?,
                      trans_html = ?, full_html = ?, full_status = 'ok' WHERE id = ?""",
               (f"<p>{SENTINELS[0]}</p>", SENTINELS[0], f'{{"summary": "{SENTINELS[1]}"}}', SENTINELS[2],
                f"<p>{SENTINELS[2]}</p>", f"<p>{SENTINELS[0]}</p>", feed_row["id"]))
    n_articles = db.one("SELECT COUNT(*) AS n FROM articles")["n"]
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c)
        # 確認画面: 購読しているフィードの記事・すでに入れた記事のどちらにも当たらない(何も持っていない URL と同じ)
        shown = c.get("/later/add", params={"url": feed_row["url"]}).text
        fresh = c.get("/later/add", params={"url": f"{feed_server}/articles/food1.html"}).text
        assert "購読しているフィードの記事です" not in shown and "すでに" not in shown
        assert shown.replace(feed_row["url"], "X") == fresh.replace(f"{feed_server}/articles/food1.html", "X")
        r1 = _add(c, token, feed_row["url"])
        # フィードに無い URL を入れたときと同じ応答・同じ処理(ページを取得する)
        r2 = _add(c, token, f"{feed_server}/articles/pc2.html")
        assert r1.status_code == r2.status_code == 303
        assert unquote(r1.headers["location"]) == unquote(r2.headers["location"])
        assert db.one("SELECT COUNT(*) AS n FROM later_add_log WHERE user_id = ?", (a,))["n"] == 2
        assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == n_articles + 2
        own = db.one("SELECT * FROM articles WHERE owner_id = ? AND url = ?", (a, feed_row["url"]))
        assert own["id"] != feed_row["id"] and own["url_key"] == later_add.own_key(a, article_key(feed_row["url"]))
        assert own["summary_html"] == "" and own["vuln_ai"] is None and own["title_ja"] is None
        assert "新型EV" in own["full_html"]  # 自分で取得した本文
        # 元の行(フィード B の記事)には A の印が付かない
        assert not db.one("SELECT 1 FROM user_articles WHERE user_id = ? AND article_id = ?", (a, feed_row["id"]))
        # A に見えるのは自分の行だけ
        assert c.get(f"/a/{feed_row['id']}").status_code == 404
        for path in (f"/a/{own['id']}", "/?view=later", "/later/export"):
            html = c.get(path).text
            assert not any(x in html for x in SENTINELS), path
        offline = c.get("/api/offline/later").text
        assert not any(x in offline for x in SENTINELS)
        assert own["id"] in [i["id"] for i in c.get("/api/offline/later").json()["items"]]
        # もう一度入れても自分の行を使う(取得しない)
        r = _add(c, token, feed_row["url"] + "?utm_source=x")
        assert "すでにあとで読むに入っています" in unquote(r.headers["location"])
        assert db.one("SELECT COUNT(*) AS n FROM later_add_log WHERE user_id = ?", (a,))["n"] == 2
    # B(フィードの購読者)は A の行を見られない
    with TestClient(app) as c2:
        _login(c2, "suzuki")
        assert c2.get(f"/a/{own['id']}").status_code == 404
        assert c2.get(f"/a/{feed_row['id']}").status_code == 200


def test_subscriber_adding_url_stars_feed_article(db, settings, feed_server):
    """自分が購読しているフィードの記事なら、取得せずにフィードの記事を入れる(従来どおり)。"""
    a = make_user(db)
    opml.import_opml(db, a, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    row = _feed_article(db, "car1")
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        _add(c, _csrf(c), row["url"])
    assert db.one("SELECT starred FROM user_articles WHERE user_id = ? AND article_id = ?", (a, row["id"]))["starred"] == 1
    assert db.one("SELECT COUNT(*) AS n FROM articles WHERE owner_id IS NOT NULL")["n"] == 0
    assert db.one("SELECT COUNT(*) AS n FROM later_add_log")["n"] == 0


def test_url_added_mark_on_shared_row_does_not_grant_access(db, settings, feed_server):
    """以前の版のように、フィードの記事の行に url_added_at が付いていても、購読していなければ見えない。"""
    a = make_user(db)
    b = make_user(db, "suzuki", admin=False)
    opml.import_opml(db, b, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    row = _feed_article(db, "car1")
    db.execute("INSERT INTO user_articles(user_id, article_id, starred, starred_at, url_added_at) VALUES (?,?,1,?,?)",
               (a, row["id"], now_iso(), now_iso()))
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        token = _csrf(c)
        assert c.get(f"/a/{row['id']}").status_code == 404
        assert f'data-id="{row["id"]}"' not in c.get("/?view=later").text
        assert row["url"] not in c.get("/later/export").text
        assert c.post("/api/mark-read", json={"ids": [row["id"]]}, headers={"X-CSRF-Token": token}).json()["count"] == 0
        assert not later_add.is_visible(db, a, row["id"])
        assert later_add.visible_article(db, a, article_key(row["url"])) is None


def test_migrate_legacy_rows(tmp_path):
    """以前の版で入れた記事を利用者ごとの行に移す。"""
    db = Database(tmp_path / "m.db")
    ts = now_iso()
    u1 = make_user(db, "u1")
    u2 = make_user(db, "u2", admin=False)
    u3 = make_user(db, "u3", admin=False)
    feed = db.execute("INSERT INTO feeds(url, title, created_at) VALUES ('http://f.example/rss', 'F', ?)", (ts,))
    db.execute("INSERT INTO subscriptions(user_id, feed_id, created_at) VALUES (?,?,?)", (u3, feed, ts))

    def art(key, title, html=None):
        return db.execute(
            """INSERT INTO articles(url_key, url, title, published_at, fetched_at, summary_html, full_html, full_status)
               VALUES (?,?,?,?,?,?,?,?)""",
            (key, "https:" + key, title, ts, ts, "<p>feed summary</p>", html, "ok" if html else None))

    solo = art("//x.example/solo", "solo", "<p>solo body</p>")       # 1 人だけが入れた(フィード無し)
    shared = art("//x.example/shared", "shared", "<p>shared body</p>")  # 2 人が入れた(フィード無し)
    fed = art("//x.example/fed", "feed title", "<p>feed-fetched</p>")  # フィードの記事に入れた
    db.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?, 'g')", (fed, feed))
    for uid, aid in ((u1, solo), (u1, shared), (u2, shared), (u1, fed), (u3, fed)):
        db.execute("""INSERT INTO user_articles(user_id, article_id, starred, starred_at, url_added_at, ai_reason)
                      VALUES (?,?,1,?,?, 'r')""", (uid, aid, ts, ts))
    db.execute("DELETE FROM app_settings WHERE key = ?", (later_add._MIGRATED_KEY,))
    with db.connect() as conn:
        later_add.migrate(conn)
    # solo: その利用者の行になる
    r = db.one("SELECT * FROM articles WHERE id = ?", (solo,))
    assert r["owner_id"] == u1 and r["url_key"] == later_add.own_key(u1, "//x.example/solo")
    # shared: 2 人ともそれぞれの行(本文は写す。要約は写さない)
    for uid in (u1, u2):
        own = db.one("SELECT * FROM articles WHERE owner_id = ? AND url_key LIKE '%shared'", (uid,))
        assert own and own["full_html"] == "<p>shared body</p>" and own["summary_html"] == ""
        ua = db.one("SELECT * FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, own["id"]))
        assert ua["starred"] == 1 and ua["url_added_at"] and ua["ai_reason"] is None
        assert not db.one("SELECT 1 FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, shared))
    # fed: 購読していない u1 には見出し・本文を写さない行。購読している u3 は印を外すだけ
    own = db.one("SELECT * FROM articles WHERE owner_id = ? AND url_key LIKE '%fed'", (u1,))
    assert own["title"] == "x.example/fed" and own["full_html"] is None and own["summary_html"] == ""
    assert db.one("SELECT url_added_at FROM user_articles WHERE user_id = ? AND article_id = ?", (u3, fed))[0] is None
    assert db.one("SELECT 1 FROM user_articles WHERE user_id = ? AND article_id = ?", (u3, fed))
    # 移行後は、どの url_added_at も自分の行にだけ付いている
    assert db.one("""SELECT COUNT(*) AS n FROM user_articles ua JOIN articles a ON a.id = ua.article_id
                     WHERE ua.url_added_at IS NOT NULL AND (a.owner_id IS NULL OR a.owner_id != ua.user_id)""")["n"] == 0
    # 2 回目は何もしない
    with db.connect() as conn:
        later_add.migrate(conn)


def test_owner_deletion_removes_own_articles(db, settings, feed_server):
    a = make_user(db)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        _add(c, _csrf(c), f"{feed_server}/articles/pc1.html")
    assert db.one("SELECT COUNT(*) AS n FROM articles WHERE owner_id = ?", (a,))["n"] == 1
    db.execute("DELETE FROM users WHERE id = ?", (a,))
    assert db.one("SELECT COUNT(*) AS n FROM articles WHERE owner_id = ?", (a,))["n"] == 0


# --- C2 ------------------------------------------------------------------------

def test_orphan_row_is_not_reused_by_feed(db, settings, feed_server):
    """どのフィードにも紐付いていない記事の行(紐付けが消えた行)は、フィードの記事として使い回さない。
    フィードの記事は新しい行に入れ、前の行の内容(見出し・訳など)をフィードの購読者に見せない。"""
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    row = _feed_article(db, "car1")
    db.execute("DELETE FROM article_feeds WHERE article_id = ?", (row["id"],))
    db.execute("""UPDATE articles SET title = '古い見出し', summary_html = '<p>古い要約</p>', text_snippet = '',
                      title_ja = '古い訳', title_ja_at = ?, vuln = 0, vuln_ver = 99 WHERE id = ?""",
               (now_iso(), row["id"]))
    db.execute("UPDATE feeds SET etag = NULL, last_modified = NULL")  # 304 にしない
    asyncio.run(fetcher.fetch_due_feeds(db, settings, force=True))
    # 前の行はそのまま残り、どのフィードにも紐付かない(キーは空けてある)
    old = db.one("SELECT * FROM articles WHERE id = ?", (row["id"],))
    assert old["title"] == "古い見出し" and old["url_base"] is None and old["url_key"].startswith(f"x{row['id']}:")
    assert db.one("SELECT 1 FROM article_feeds WHERE article_id = ?", (row["id"],)) is None
    # フィードの記事は新しい行(内容はフィードのもの。前の行の訳は引き継がない)
    new = db.one("""SELECT a.* FROM articles a JOIN article_feeds af ON af.article_id = a.id
                    WHERE a.url = ? AND a.id != ?""", (row["url"], row["id"]))
    assert new["title"] == row["title"] and "架空の自動車メーカー" in new["summary_html"]
    assert new["title_ja"] is None and new["url_base"] == row["url_base"]
    # もう一度取得しても増えない
    db.execute("UPDATE feeds SET etag = NULL, last_modified = NULL")
    asyncio.run(fetcher.fetch_due_feeds(db, settings, force=True))
    assert db.one("SELECT COUNT(*) AS n FROM articles WHERE url = ?", (row["url"],))["n"] == 2
    # すでにフィードに紐付いている記事は、同じ内容で配信する別のフィードが紐付いても変えない
    apache = _feed_article(db, "sec2")
    assert db.one("SELECT COUNT(*) AS n FROM article_feeds WHERE article_id = ?", (apache["id"],))["n"] == 2


def test_feed_links_without_host_are_ignored():
    assert fetcher._is_http_url("https://example.com/a")
    for bad in ("http:u1://example.com/a", "https:/path", "javascript:alert(1)", "http://"):
        assert not fetcher._is_http_url(bad)
    # ホスト名のある URL の url_key は、利用者の行の url_key と重ならない
    assert article_key("http://u1:80/x").startswith("//")
    assert not later_add.own_key(1, article_key("http://example.com/x")).startswith("//")


# --- C3 ------------------------------------------------------------------------

class _Big(BaseHTTPRequestHandler):
    served = 0

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = (b"<html><head><title>t</title></head><body>" + b"<p>internal secret data</p>" * 200
                + b"</body></html>")
        type(self).served += 1
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET


@pytest.fixture(scope="module")
def local():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Big)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def rebinding(monkeypatch):
    """事前の名前解決の確認は「インターネット上のアドレス」と答えるが、実際の接続先は 127.0.0.1(DNS rebinding)。"""
    monkeypatch.setattr(netguard, "check_host", lambda url: "ok")
    monkeypatch.setattr(netguard, "_via_env_proxy", lambda url: False)


def test_peer_check_blocks_rebinding(local, rebinding):
    async def go(allow_private):
        async with httpx.AsyncClient(event_hooks=netguard.event_hooks(allow_private), trust_env=False) as client:
            async with client.stream("GET", local + "/x") as resp:
                return await netguard.read_limited(resp, 1 << 20)

    with pytest.raises(netguard.BlockedAddress):
        asyncio.run(go(False))
    assert b"internal secret data" in asyncio.run(go(True))  # allow_private_fetch なら許す


def test_peer_check_allows_public_peer(local, rebinding, monkeypatch):
    real = netguard.is_public_ip
    monkeypatch.setattr(netguard, "is_public_ip", lambda ip: str(ip) == "127.0.0.1" or real(ip))

    async def go():
        async with httpx.AsyncClient(event_hooks=netguard.event_hooks(False), trust_env=False) as client:
            return (await client.get(local + "/x")).status_code

    assert asyncio.run(go()) == 200


def test_peer_check_unknown_address_is_blocked():
    class Stream:
        def get_extra_info(self, name):
            return None

    req = httpx.Request("GET", "http://example.com/")
    resp = httpx.Response(200, request=req, extensions={"network_stream": Stream()})
    with pytest.raises(netguard.BlockedAddress):
        netguard.check_peer(resp)
    # ネットワークを通らない応答(MockTransport など)は確かめようがないので通す
    netguard.check_peer(httpx.Response(200, request=req))


def test_via_env_proxy(monkeypatch):
    for k in ("http_proxy", "https_proxy", "all_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(k, raising=False)
    assert not netguard._via_env_proxy("https://example.com/")
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.1:3128")
    monkeypatch.setenv("NO_PROXY", "localhost,.internal.example")
    assert netguard._via_env_proxy("https://example.com/")
    assert not netguard._via_env_proxy("http://example.com/")
    assert not netguard._via_env_proxy("https://a.internal.example/")


@pytest.mark.parametrize("env", [
    {},
    {"HTTPS_PROXY": "http://10.0.0.1:3128"},
    {"HTTP_PROXY": "http://10.0.0.1:3128", "NO_PROXY": "example.com"},
    {"ALL_PROXY": "http://10.0.0.1:3128", "NO_PROXY": ".internal.example,192.168.1.10,::1,localhost"},
    {"ALL_PROXY": "http://10.0.0.1:3128", "HTTPS_PROXY": "http://10.0.0.2:3128", "NO_PROXY": "*"},
    {"HTTPS_PROXY": "10.0.0.1:3128", "NO_PROXY": "https://secure.example.org"},
    {"ALL_PROXY": "http://10.0.0.1:3128", "NO_PROXY": "internal.example:8443"},
])
def test_via_env_proxy_matches_httpx(monkeypatch, env):
    """監査 2 回目 R5: 接続先の確認を飛ばすのは、httpx が実際にプロキシを使うときだけ(httpx 自身の判定と一致)。"""
    for k in ("http_proxy", "https_proxy", "all_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    urls = ["https://example.com/", "http://example.com/", "https://www.example.com/x", "https://wwwexample.com/",
            "https://a.internal.example/", "https://internal.example/", "https://internal.example:8443/",
            "http://192.168.1.10/", "http://[::1]/", "http://localhost/", "https://secure.example.org/",
            "http://secure.example.org/"]
    client = httpx.Client()
    try:
        for u in urls:
            url = httpx.URL(u)
            expected = client._transport_for_url(url) is not client._transport
            assert netguard._via_env_proxy(url) is expected, (env, u)
            assert netguard._via_env_proxy(u) is expected, (env, u)
    finally:
        client.close()


def test_all_outbound_clients_use_peer_check(settings):
    """外部の URL に接続するクライアントは、どれも接続先の確認(response フック)を持つ。"""
    s = dataclasses.replace(settings, allow_private_fetch=False)

    async def hooks():
        out = []
        for make in (fetcher.make_client, discover.make_client, pagefeed.make_client):
            async with make(s) as client:
                out.append(client.event_hooks["response"])
        return out

    for h in asyncio.run(hooks()):
        assert len(h) == 1
    # その場で作るクライアント(本文の取得・URL の追加・共有)も event_hooks() を使う
    src = Path(netguard.__file__).parent
    for name in ("extract.py", "later_add.py", "share.py", "fetcher.py", "discover.py", "pagefeed.py"):
        text = (src / name).read_text(encoding="utf-8")
        assert "request_guard(" not in text, name
        assert text.count("httpx.AsyncClient(") == text.count("netguard.event_hooks("), name


def test_rebinding_blocked_in_fetchers(db, settings, local, rebinding, monkeypatch):
    """フィードの取得・本文の取得・URL の追加で、実際の接続先が内部アドレスなら本文を読まない。"""
    monkeypatch.setattr(extract, "_is_public_host", lambda url: True)
    s = dataclasses.replace(settings, allow_private_fetch=False)
    uid = make_user(db)
    ts = now_iso()
    fid = db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?, 'x', ?)", (local + "/feed.xml", ts))
    db.execute("INSERT INTO subscriptions(user_id, feed_id, created_at) VALUES (?,?,?)", (uid, fid, ts))
    res = asyncio.run(fetcher.fetch_due_feeds(db, s, force=True))
    assert not res[0].ok and "内部ネットワーク" in res[0].message
    aid = db.execute("""INSERT INTO articles(url_key, url, title, published_at, fetched_at)
                        VALUES ('//127.0.0.1/a', ?, 'a', ?, ?)""", (local + "/a", ts, ts))
    assert asyncio.run(extract.fetch_full_text(db, aid, s)) is None
    assert db.one("SELECT full_status FROM articles WHERE id = ?", (aid,))["full_status"] == "failed"
    with pytest.raises(later_add.Blocked):
        asyncio.run(later_add.fetch_page(local + "/page.html", s))


# --- C4 ------------------------------------------------------------------------

def test_is_html_type():
    for v in ("text/html", "text/html; charset=utf-8", "text/html, text/html; charset=utf-8",
              "TEXT/HTML ,text/html", "application/xhtml+xml", "", " ; charset=utf-8"):
        assert later_add.is_html_type(v), v
    for v in ("application/pdf", "image/png, image/png", "text/plain; charset=utf-8"):
        assert not later_add.is_html_type(v), v


class _DupType(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = ("<!DOCTYPE html><html><head><meta charset='utf-8'><title>重なったヘッダーの記事</title></head><body>"
                "<article><h1>重なったヘッダーの記事</h1>"
                + "".join(f"<p>本文の段落 {i}。Content-Type が重なって届くページでも本文を取り出せることを確かめる。</p>"
                          for i in range(8))
                + "</article></body></html>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_duplicated_content_type_header(settings):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _DupType)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        page = asyncio.run(later_add.fetch_page(f"http://127.0.0.1:{server.server_address[1]}/a.html", settings))
    finally:
        server.shutdown()
    assert page.html and "本文の段落" in page.html and not page.error
