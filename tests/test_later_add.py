"""URL を指定して「あとで読む」に入れる機能(later_add.py)のテスト。

確認画面(GET は状態を変えない)・CSRF・SSRF・重複排除・利用者ごとの見える範囲・保存期間を確かめる。
"""
import asyncio
import dataclasses
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from fastapi.testclient import TestClient

from newsreader import fetcher, jobs, later_add, opml, recommend
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import make_user, opml_for
from .test_flow import _csrf, _login

BODY = "".join(f"<p>外部サイトの記事の本文の段落 {i}。購読していないサイトの記事を、あとで読むに入れて読む。"
               f"本文の抽出がうまくいくよう、十分な長さの文章をここに置いておく。</p>" for i in range(8))
PAGE = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>外部の記事の見出し - Example</title>
<meta property="og:title" content="外部の記事の見出し">
<meta property="article:published_time" content="2026-12-01T09:00:00+09:00"></head><body>
<header><nav>メニュー</nav></header><main><article><h1>外部の記事の見出し</h1>{BODY}
<script>alert(1)</script><a href="javascript:alert(2)">x</a></article></main><footer>Copyright</footer></body></html>"""


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        path = urlparse(self.path).path
        if path.startswith("/page") and path.endswith(".html"):
            self._send(200, "text/html; charset=utf-8", PAGE.encode())
        elif path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/page-r.html?utm_source=x")
            self.end_headers()
        elif path == "/file.pdf":
            self._send(200, "application/pdf", b"%PDF-1.4")
        elif path == "/slow":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            for _ in range(20):  # 少しずつ送り続ける
                try:
                    self.wfile.write(b"<p>x</p>")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.1)
        elif path == "/error":
            self._send(503, "text/html", b"busy")
        else:
            self._send(404, "text/html", b"not found")

    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _later_ids(html):
    return [int(x) for x in re.findall(r'<article class="row[^"]*" data-id="(\d+)"', html)]


def _add(c, token, url, **kw):
    return c.post("/later/add", data={"url": url, "csrf": token}, follow_redirects=False, **kw)


def _counts(db):
    return (db.one("SELECT COUNT(*) AS n FROM articles")["n"], db.one("SELECT COUNT(*) AS n FROM user_articles")["n"],
            db.one("SELECT COUNT(*) AS n FROM later_add_log")["n"])


def test_get_shows_confirm_without_changing_state(db, settings, site):
    make_user(db)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        before = _counts(db)
        r = c.get("/later/add", params={"url": f"{site}/page1.html", "title": "<b>見出し</b>"})
        assert r.status_code == 200
        assert _counts(db) == before  # GET では何も変わらない(ページの取得もしない)
        html = r.text
        assert 'action="/later/add"' in html and 'name="csrf"' in html
        assert f'name="url" value="{site}/page1.html"' in html
        assert "&lt;b&gt;見出し&lt;/b&gt;" in html and "<b>見出し</b>" not in html  # エスケープ
        assert r.headers["cache-control"] == "no-store"
        # URL が無ければ貼り付け欄と案内だけ
        html = c.get("/later/add").text
        assert "この記事を追加しますか" not in html and "URL を貼り付けて追加" in html and "js-bookmarklet" in html
        # http(s) 以外は確認画面を出さない
        html = c.get("/later/add", params={"url": "javascript:alert(1)"}).text
        assert "この記事を追加しますか" not in html and "追加できる URL が見つかりませんでした" in html
        assert 'value="javascript:' not in html


def test_login_redirect_keeps_url(db, settings, site):
    make_user(db)
    app = create_app(settings, db)
    with TestClient(app) as c:
        r = c.get("/later/add", params={"url": f"{site}/page1.html", "title": "T"}, follow_redirects=False)
        assert r.status_code == 303
        loc = r.headers["location"]
        assert loc.startswith("/login?next=")
        nxt = parse_qs(urlparse(loc).query)["next"][0]
        assert nxt.startswith("/later/add?") and parse_qs(urlparse(nxt).query)["url"] == [f"{site}/page1.html"]
        r = c.post("/login", data={"username": "sato", "password": "correct-horse-1", "next": nxt}, follow_redirects=False)
        assert r.headers["location"] == nxt
        assert "この記事を追加しますか" in c.get(nxt).text
        # POST は未ログインならログイン画面へ(何も追加しない)
    with TestClient(app) as c2:
        r = c2.post("/later/add", data={"url": f"{site}/page1.html"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == 0


def test_add_requires_csrf(db, settings, site):
    make_user(db)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        before = _counts(db)
        assert c.post("/later/add", data={"url": f"{site}/page1.html"}).status_code == 403
        assert c.post("/later/add", data={"url": f"{site}/page1.html", "csrf": "bad"}).status_code == 403
        assert _counts(db) == before


def test_add_fetches_and_stars_for_owner_only(db, settings, site, feed_server):
    """URL から入れた記事は入れた人だけに見え、ほかの利用者の一覧・検索・おすすめには出ない。"""
    owner = make_user(db)
    other = make_user(db, "suzuki", admin=False)
    opml.import_opml(db, owner, opml_for(feed_server))
    opml.import_opml(db, other, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    app = create_app(settings, db)
    with TestClient(app) as c, TestClient(app) as c2:
        _login(c)
        token = _csrf(c)
        r = _add(c, token, f"{site}/page1.html?utm_source=bookmarklet")
        assert r.status_code == 303 and r.headers["location"].startswith("/?view=later&msg=")
        assert "追加しました" in unquote(r.headers["location"])
        art = db.one("SELECT * FROM articles WHERE url LIKE ?", (f"{site}/page1.html%",))
        aid = art["id"]
        assert art["title"] == "外部の記事の見出し"
        assert art["url"] == f"{site}/page1.html"  # 追跡用パラメータは除く
        assert art["full_status"] == "ok" and "外部サイトの記事の本文" in art["full_html"]
        assert "<script" not in art["full_html"] and "javascript:" not in art["full_html"]  # 無害化
        assert art["published_at"].startswith("2026-12-01")
        assert not db.one("SELECT 1 FROM article_feeds WHERE article_id = ?", (aid,))
        ua = db.one("SELECT * FROM user_articles WHERE user_id = ? AND article_id = ?", (owner, aid))
        assert ua["starred"] == 1 and ua["starred_at"] and ua["url_added_at"] and ua["later_done_at"] is None

        # 入れた人: あとで読む・記事画面・操作の API・書き出し・オフライン保存の対象
        later = c.get("/?view=later").text
        assert aid in _later_ids(later) and "URL を指定して追加した記事" in later
        page = c.get(f"/a/{aid}")
        assert page.status_code == 200 and "外部サイトの記事の本文" in page.text
        assert c.post(f"/api/articles/{aid}/state", json={"feedback": 1},
                      headers={"X-CSRF-Token": token}).json()["feedback"] == 1
        assert c.post(f"/api/articles/{aid}/full", headers={"X-CSRF-Token": token}).json()["ok"]
        assert f"{site}/page1.html" in c.get("/later/export").text
        assert aid in [i["id"] for i in c.get("/api/offline/later").json()["items"]]
        # 未読・すべての一覧やおすすめには出さない(フィードの記事ではない)
        assert f'data-id="{aid}"' not in c.get("/?view=all").text
        assert f'data-id="{aid}"' not in c.get("/").text
        # 読み終えた → 読み終えた一覧へ
        r = c.post(f"/later/{aid}/done", data={"csrf": token}, follow_redirects=False)
        assert r.status_code == 303
        assert aid in _later_ids(c.get("/?view=later_done").text)

        # ほかの利用者からは見えない
        _login(c2, "suzuki")
        t2 = _csrf(c2)
        assert c2.get(f"/a/{aid}").status_code == 404
        for action in ("state", "full", "translate", "summary"):
            body = {"json": {"starred": True}} if action == "state" else {}
            assert c2.post(f"/api/articles/{aid}/{action}", headers={"X-CSRF-Token": t2}, **body).status_code == 404
        assert c2.post(f"/later/{aid}/done", data={"csrf": t2}, follow_redirects=False).status_code == 303
        r = c2.post("/api/mark-read", json={"ids": [aid]}, headers={"X-CSRF-Token": t2})
        assert r.json()["count"] == 0
        for path in ("/?view=later", "/?view=later_done", "/?view=all", "/", f"/search?q=外部の記事"):
            assert f'data-id="{aid}"' not in c2.get(path).text, path
        assert site not in c2.get("/later/export").text
        assert aid not in [i["id"] for i in c2.get("/api/offline/later").json()["items"]]
        assert not db.one("SELECT 1 FROM user_articles WHERE user_id = ? AND article_id = ?", (other, aid))
        # おすすめの計算でも、ほかの利用者の候補には入らない
        recommend.rescore_user(db, other, settings, use_ai=False)
        recommend.rescore_user(db, owner, settings, use_ai=False)
        assert not db.one("SELECT 1 FROM user_articles WHERE user_id = ? AND article_id = ?", (other, aid))
        assert aid not in [r["id"] for r in recommend._candidates(db, other, "2000-01-01")]
        assert aid not in [r["id"] for r in recommend._candidates(db, owner, "2000-01-01")]


def test_dedupe_and_second_user(db, settings, site):
    a = make_user(db)
    b = make_user(db, "suzuki", admin=False)
    app = create_app(settings, db)
    with TestClient(app) as c, TestClient(app) as c2:
        _login(c)
        token = _csrf(c)
        _add(c, token, f"{site}/page2.html")
        n = db.one("SELECT COUNT(*) AS n FROM articles")["n"]
        r = _add(c, token, f"{site}/page2.html?utm_source=x&fbclid=1")  # 同じ記事(追跡用パラメータの違い)
        assert "すでにあとで読むに入っています" in unquote(r.headers["location"])
        assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == n
        assert db.one("SELECT COUNT(*) AS n FROM later_add_log")["n"] == 1  # 見える記事は取得しない
        aid = db.one("SELECT id FROM articles WHERE url = ?", (f"{site}/page2.html",))["id"]
        # 別の利用者が同じ URL を入れると、その人だけの記事の行を作る(ほかの利用者の行は使わない・見せない)
        _login(c2, "suzuki")
        assert c2.get(f"/a/{aid}").status_code == 404
        _add(c2, _csrf(c2), f"{site}/page2.html")
        assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == n + 1
        assert db.one("SELECT COUNT(*) AS n FROM later_add_log")["n"] == 2  # 2 人目もページを取得する
        bid = db.one("SELECT id FROM articles WHERE url = ? AND owner_id = ?", (f"{site}/page2.html", b))["id"]
        assert bid != aid
        assert db.one("SELECT owner_id FROM articles WHERE id = ?", (aid,))["owner_id"] == a
        assert c2.get(f"/a/{aid}").status_code == 404 and c2.get(f"/a/{bid}").status_code == 200
        assert c.get(f"/a/{bid}").status_code == 404
        assert {r["user_id"] for r in db.query("SELECT user_id FROM user_articles WHERE article_id = ? "
                                               "AND url_added_at IS NOT NULL", (aid,))} == {a}
        # リダイレクトの後の URL で重複を判定する
        _add(c, token, f"{site}/redirect")
        rid = db.one("SELECT id FROM articles WHERE url = ?", (f"{site}/page-r.html",))["id"]
        r = _add(c, token, f"{site}/page-r.html")
        assert "すでにあとで読むに入っています" in unquote(r.headers["location"])
        assert db.one("SELECT COUNT(*) AS n FROM articles WHERE url_key LIKE '%page-r%'")["n"] == 1
        assert rid in _later_ids(c.get("/?view=later").text)


def test_subscribed_article_is_only_starred(db, settings, feed_server):
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    row = db.one("SELECT id, url FROM articles WHERE title LIKE '新型EV%'")
    n = db.one("SELECT COUNT(*) AS n FROM articles")["n"]
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c)
        html = c.get("/later/add", params={"url": row["url"]}).text
        assert "購読しているフィードの記事です" in html
        r = _add(c, token, row["url"] + "?utm_medium=share")
        assert r.status_code == 303
        assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == n
        ua = db.one("SELECT starred, url_added_at FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, row["id"]))
        assert ua["starred"] == 1 and ua["url_added_at"] is None
        assert db.one("SELECT COUNT(*) AS n FROM later_add_log")["n"] == 0
        assert row["id"] in _later_ids(c.get("/?view=later").text)


def test_external_article_later_published_by_feed(db, settings, feed_server):
    """URL から入れた記事を、後からフィードが配信した: そのフィードの購読者には見え、ほかの人には見えない。"""
    a = make_user(db)
    b = make_user(db, "suzuki", admin=False)
    make_user(db, "tanaka", admin=False)
    url = f"{feed_server}/articles/car1.html"
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        _add(c, _csrf(c), url)
    aid = db.one("SELECT id FROM articles WHERE url = ?", (url,))["id"]
    db.execute("UPDATE articles SET title = '利用者 A が付けた見出し' WHERE id = ?", (aid,))
    opml.import_opml(db, b, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    # フィードは利用者の記事の行に紐付かず、自分の記事の行を作る(見出し・要約・URL はフィードのもの)
    assert not db.one("SELECT 1 FROM article_feeds WHERE article_id = ?", (aid,))
    fid = db.one("""SELECT a.id FROM articles a JOIN article_feeds af ON af.article_id = a.id
                    WHERE a.url = ?""", (url,))["id"]
    feed_row = db.one("SELECT * FROM articles WHERE id = ?", (fid,))
    assert feed_row["owner_id"] is None and feed_row["title"] != "利用者 A が付けた見出し" and feed_row["summary_html"]
    with TestClient(app) as c2, TestClient(app) as c3:
        _login(c2, "suzuki")
        assert c2.get(f"/a/{fid}").status_code == 200
        assert c2.get(f"/a/{aid}").status_code == 404
        _login(c3, "tanaka")
        assert c3.get(f"/a/{fid}").status_code == 404 and c3.get(f"/a/{aid}").status_code == 404
    with TestClient(app) as c:
        _login(c)
        assert c.get(f"/a/{aid}").status_code == 200
        assert c.get(f"/a/{fid}").status_code == 404  # A はフィードを購読していない
        assert aid in _later_ids(c.get("/?view=later").text)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://localhost:8080/x", "http://[::1]/", "http://10.0.0.1/a", "http://192.168.1.1/",
    "http://100.100.100.100/", "http://169.254.169.254/latest/meta-data/",
])
def test_ssrf_blocked(db, settings, url):
    s = dataclasses.replace(settings, allow_private_fetch=False)
    make_user(db)
    app = create_app(s, db)
    with TestClient(app) as c:
        _login(c)
        r = _add(c, _csrf(c), url)
        assert r.status_code == 400 and "内部ネットワーク" in r.text
    assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == 0


def test_ssrf_blocked_redirect(db, settings, site, monkeypatch):
    """最初の URL が公開アドレスでも、リダイレクト先が内部アドレスなら取得しない。"""
    s = dataclasses.replace(settings, allow_private_fetch=False)
    real = later_add.netguard.check_host
    # テスト用サーバー(127.0.0.1)の /redirect だけを「公開アドレス」とみなす
    monkeypatch.setattr(later_add.netguard, "check_host",
                        lambda u: "ok" if u == f"{site}/redirect" else real(u))
    make_user(db)
    app = create_app(s, db)
    with TestClient(app) as c:
        _login(c)
        r = _add(c, _csrf(c), f"{site}/redirect")
        assert r.status_code == 400 and "内部ネットワーク" in r.text
    assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == 0


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "ftp://example.com/x", "file:///etc/passwd", "https://user:pass@example.com/",
    "example.com/no-scheme", "https://", "https://exa mple.com/", "https://example.com/a\nb", "\t", "",
    "https://example.com/" + "a" * 2100,
])
def test_invalid_urls_rejected(db, settings, url):
    make_user(db)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        r = _add(c, _csrf(c), url)
        assert r.status_code in (400, 422)
    assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == 0
    assert db.one("SELECT COUNT(*) AS n FROM later_add_log")["n"] == 0


def test_not_found_and_link_only(db, settings, site):
    uid = make_user(db)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c)
        r = _add(c, token, f"{site}/missing.html")
        assert r.status_code == 400 and "ページが見つかりません" in r.text
        assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == 0
        # HTML 以外・一時的なエラーは、リンクだけを保存する
        for path in ("/file.pdf", "/error"):
            r = _add(c, token, f"{site}{path}")
            assert r.status_code == 303 and "リンクとして保存しました" in unquote(r.headers["location"])
            art = db.one("SELECT * FROM articles WHERE url = ?", (f"{site}{path}",))
            assert art["full_status"] is None and art["title"].endswith(path)
            assert c.get(f"/a/{art['id']}").status_code == 200
        assert len(_later_ids(c.get("/?view=later").text)) == 2


def test_rate_limit(db, settings, site):
    uid = make_user(db)
    ts = now_iso()
    for _ in range(later_add.RATE_PER_HOUR):
        db.execute("INSERT INTO later_add_log(user_id, at) VALUES (?,?)", (uid, ts))
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        r = _add(c, _csrf(c), f"{site}/page3.html")
        assert r.status_code == 429 and "1 時間に" in r.text
    assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == 0
    # 1 時間より前の記録は数えない
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(microsecond=0).isoformat()
    db.execute("UPDATE later_add_log SET at = ?", (old,))
    assert not later_add.rate_limited(db, uid)


def test_share_target(db, settings, site):
    make_user(db)
    app = create_app(settings, db)
    with TestClient(app) as c:
        # url が空で text に URL が入っている(Android のアプリによくある)
        r = c.get("/share", params={"title": "記事の見出し", "text": f"これ読んで {site}/page4.html 。"},
                  follow_redirects=False)
        assert r.status_code == 303
        q = parse_qs(urlparse(r.headers["location"]).query)
        assert urlparse(r.headers["location"]).path == "/later/add"
        assert q["url"] == [f"{site}/page4.html"] and q["title"] == ["記事の見出し"]
        r = c.get("/share", params={"url": f"{site}/page5.html", "title": f"{site}/page5.html"}, follow_redirects=False)
        q = parse_qs(urlparse(r.headers["location"]).query)
        assert q["url"] == [f"{site}/page5.html"] and "title" not in q
        # 未ログインなら、ログインの後で確認画面へ戻る
        r = c.get(r.headers["location"], follow_redirects=False)
        assert r.headers["location"].startswith("/login?next=%2Flater%2Fadd%3F")
    assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == 0
    manifest = json.loads((Path(later_add.__file__).parent / "static" / "manifest.webmanifest").read_text("utf-8"))
    assert manifest["share_target"] == {"action": "../share", "method": "GET",
                                        "params": {"title": "title", "text": "text", "url": "url"}}


def test_pick_shared_url():
    assert later_add.pick_shared_url("", "見て https://example.com/a?b=1、すごい") == "https://example.com/a?b=1"
    assert later_add.pick_shared_url("https://example.com/x", "https://other.example/") == "https://example.com/x"
    assert later_add.pick_shared_url("javascript:alert(1)", "なし") is None
    assert later_add.pick_shared_url(None, None, "https://example.com/t") == "https://example.com/t"


def test_sub_path(db, settings, site):
    s = dataclasses.replace(settings, root_path="/kiji")
    make_user(db)
    app = create_app(s, db)
    with TestClient(app) as c:
        r = c.get("/kiji/later/add", params={"url": f"{site}/page6.html"}, follow_redirects=False)
        assert r.headers["location"].startswith("/kiji/login?next=%2Flater%2Fadd%3F")
        c.post("/kiji/login", data={"username": "sato", "password": "correct-horse-1", "next": "/"})
        html = c.get("/kiji/later/add", params={"url": f"{site}/page6.html"}).text
        assert 'action="/kiji/later/add"' in html and 'src="/kiji/static/later_add.js?v=' in html
        assert 'data-root="/kiji"' in html
        token = re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)
        r = c.post("/kiji/later/add", data={"url": f"{site}/page6.html", "csrf": token}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/kiji/?view=later")
        r = c.get("/kiji/share", params={"url": f"{site}/page6.html"}, follow_redirects=False)
        assert r.headers["location"].startswith("/kiji/later/add?")
        later = c.get("/kiji/?view=later").text
        assert 'action="/kiji/later/add"' in later  # 貼り付け欄


def test_later_without_subscriptions(db, settings, site):
    """購読が 1 つも無い利用者でも、URL で入れた記事をあとで読むで読める。"""
    make_user(db)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        assert "まだ購読しているフィードがありません" in c.get("/").text
        _add(c, _csrf(c), f"{site}/page7.html")
        later = c.get("/?view=later").text
        assert "まだ購読しているフィードがありません" not in later and len(_later_ids(later)) == 1
        assert 'class="add-feed later-add-form"' in later


def test_purge_keeps_while_starred(db, settings, site):
    uid = make_user(db)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c)
        _add(c, token, f"{site}/page8.html")
        aid = db.one("SELECT id FROM articles WHERE url = ?", (f"{site}/page8.html",))["id"]
        db.execute("UPDATE articles SET published_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (aid,))
        fetcher.purge_old(db, settings.retention_days)
        assert db.one("SELECT 1 FROM articles WHERE id = ?", (aid,))  # あとで読むに入っている間は消さない
        c.post(f"/later/{aid}/done", data={"csrf": token})
        fetcher.purge_old(db, settings.retention_days)
        assert db.one("SELECT 1 FROM articles WHERE id = ?", (aid,))  # 読み終えた記事も残る
        c.post(f"/api/articles/{aid}/state", json={"starred": False}, headers={"X-CSRF-Token": token})
        fetcher.purge_old(db, settings.retention_days)
        assert not db.one("SELECT 1 FROM articles WHERE id = ?", (aid,))
        assert not db.one("SELECT 1 FROM user_articles WHERE article_id = ?", (aid,))


def test_web_picks_skip_only_articles_visible_to_user(db, settings, site):
    """Web で見つけたおすすめ: ほかの利用者が URL で入れた記事は、この利用者の候補から外さない。"""
    from newsreader import websearch
    make_user(db)
    b = make_user(db, "suzuki", admin=False)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        _add(c, _csrf(c), f"{site}/page9.html")
    url = f"{site}/page9.html"
    from newsreader.urls import article_key
    results = {article_key(url): {"url": url, "title": "外部の記事"}}
    run_id = db.execute("INSERT INTO web_search_runs(user_id, started_at, status) VALUES (?,?, 'running')", (b, now_iso()))
    assert websearch.save_picks(db, settings, b, run_id, [{"url": url, "title": "外部の記事", "reason": "r"}], results) == 1
    # 自分で入れた記事(自分に見える記事)は出さない
    a = db.one("SELECT id FROM users WHERE username = 'sato'")["id"]
    assert websearch.save_picks(db, settings, a, run_id, [{"url": url, "title": "外部の記事", "reason": "r"}], results) == 0


def test_reader_shows_subscribed_feed_of_shared_article(db, settings, feed_server):
    """2 つのフィードが配信する記事を片方だけ購読しているとき、記事画面には購読しているフィードの名前を出す。"""
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    aid = db.one("SELECT id FROM articles WHERE title LIKE 'Apache%'")["id"]
    assert db.one("SELECT COUNT(*) AS n FROM article_feeds WHERE article_id = ?", (aid,))["n"] == 2
    db.execute("DELETE FROM subscriptions WHERE user_id = ? AND feed_id = (SELECT id FROM feeds WHERE url LIKE '%security.xml')",
               (uid,))
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        html = c.get(f"/a/{aid}").text
        assert "クルマニュース" in html and "セキュリティニュース" not in html
        car = db.one("SELECT id FROM feeds WHERE url LIKE '%car.xml'")["id"]
        assert f'href="/?feed={car}&amp;view=all"' in html or f'href="/?feed={car}&view=all"' in html
        # 購読をすべてやめると見えなくなる
        db.execute("DELETE FROM subscriptions WHERE user_id = ?", (uid,))
        assert c.get(f"/a/{aid}").status_code == 404


def test_total_timeout(db, settings, site, monkeypatch):
    monkeypatch.setattr(later_add, "TOTAL_TIMEOUT", 0.5)
    make_user(db)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        r = _add(c, _csrf(c), f"{site}/slow")
        assert r.status_code == 303 and "時間がかかりすぎ" in unquote(r.headers["location"])
    assert db.one("SELECT full_status FROM articles WHERE url = ?", (f"{site}/slow",))["full_status"] is None
