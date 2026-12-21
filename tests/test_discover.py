"""サイトの URL からフィードを探す(discover.py と購読の追加)のテスト。

外部には接続せず、httpx.MockTransport でサイトのページとフィードを模す。
"""
import asyncio
import dataclasses
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from newsreader import discover, jobs, netguard
from newsreader.app import create_app

from .conftest import make_user

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>架空ブログ</title><link>https://site.example/</link>
<item><title>a</title><link>https://site.example/a</link><guid>a</guid></item></channel></rss>""".encode()
ATOM = """<?xml version="1.0" encoding="utf-8"?>
<!-- generator -->
<feed xmlns="http://www.w3.org/2005/Atom"><title>架空ブログ(Atom)</title></feed>""".encode()
JSON_FEED = b'{"version": "https://jsonfeed.org/version/1.1", "title": "j", "items": []}'


def page(head: str = "", body: str = "<p>本文</p>") -> bytes:
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>架空のサイト</title>{head}</head>
<body>{body}</body></html>""".encode()


class Site:
    """URL → (状態, Content-Type, 本文) の表で応答する模擬サイト。"""

    def __init__(self, routes: dict):
        self.routes = routes
        self.hits: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.hits.append(url)
        if url not in self.routes:
            return httpx.Response(404, text="not found")
        r = self.routes[url]
        if r[0] in (301, 302):
            return httpx.Response(r[0], headers={"Location": r[1]})
        return httpx.Response(r[0], headers={"Content-Type": r[1]}, content=r[2])


@pytest.fixture
def site(monkeypatch):
    s = Site({})
    monkeypatch.setattr(discover, "_transport", httpx.MockTransport(s))
    return s


def run(url, settings):
    return asyncio.run(discover.discover(url, settings))


# --- 判定 -----------------------------------------------------------------------

@pytest.mark.parametrize("ctype, body, expected", [
    ("application/rss+xml", RSS, True),
    ("text/xml", RSS, True),
    ("text/html", RSS, True),            # Content-Type が誤っていても中身がフィードならフィード
    ("application/atom+xml", ATOM, True),
    ("application/xml", b"\xef\xbb\xbf" + ATOM, True),
    ("application/json", JSON_FEED, True),
    ("application/rdf+xml", b'<?xml version="1.0"?><rdf:RDF xmlns:rdf="x"></rdf:RDF>', True),
    ("text/html", page(), False),
    ("application/xml", page(), False),
    ("application/json", b'{"a": 1}', False),
    ("text/plain", b"hello", False),
])
def test_looks_like_feed(ctype, body, expected):
    assert discover.looks_like_feed(ctype, body) is expected


# --- 探す ---------------------------------------------------------------------------

def test_input_is_feed(settings, site):
    site.routes["https://site.example/feed.xml"] = (200, "application/xml; charset=utf-8", RSS)
    r = run("https://site.example/feed.xml", settings)
    assert r.kind == "feed" and r.url == "https://site.example/feed.xml"


def test_link_element(settings, site):
    site.routes["https://site.example/"] = (200, "text/html; charset=utf-8", page(
        '<link rel="stylesheet" href="/s.css">'
        '<link rel="alternate" type="application/rss+xml" title="架空ブログ RSS" href="/feed.xml">'))
    r = run("https://site.example/", settings)
    assert r.kind == "found"
    assert [(c.url, c.title, c.kind) for c in r.candidates] == [
        ("https://site.example/feed.xml", "架空ブログ RSS", "RSS")]
    # <link> で見つかったときは、よくある場所は試さない
    assert site.hits == ["https://site.example/"]


def test_relative_url_and_base_href(settings, site):
    site.routes["https://site.example/blog/post/1"] = (200, "text/html", page(
        '<base href="https://cdn.site.example/blog/">'
        '<link rel="Alternate" type="application/atom+xml; charset=utf-8" href="feed/atom.xml">'))
    r = run("https://site.example/blog/post/1", settings)
    assert [c.url for c in r.candidates] == ["https://cdn.site.example/blog/feed/atom.xml"]
    # タイトルが無い <link> にはページのタイトルを使う
    assert r.candidates[0].title == "架空のサイト"


def test_relative_url_after_redirect(settings, site):
    site.routes["http://site.example/news"] = (301, "https://www.site.example/news/")
    site.routes["https://www.site.example/news/"] = (200, "text/html", page(
        '<link rel="alternate" type="application/rss+xml" href="rss.xml">'))
    r = run("http://site.example/news", settings)
    assert [c.url for c in r.candidates] == ["https://www.site.example/news/rss.xml"]


def test_multiple_candidates(settings, site):
    site.routes["https://site.example/"] = (200, "text/html", page(
        '<link rel="alternate" type="application/rss+xml" title="記事" href="/feed">'
        '<link rel="alternate" type="application/rss+xml" title="コメント" href="/comments/feed">'
        '<link rel="alternate" type="application/feed+json" title="JSON" href="https://site.example/feed.json">'
        '<link rel="alternate" type="application/rss+xml" title="重複" href="https://site.example/feed">'
        '<link rel="alternate" type="text/html" hreflang="en" href="/en/">'
        '<link rel="alternate" type="application/rss+xml" href="javascript:alert(1)">'))
    r = run("https://site.example/", settings)
    assert r.kind == "found"
    assert [(c.title, c.url) for c in r.candidates] == [
        ("記事", "https://site.example/feed"),
        ("コメント", "https://site.example/comments/feed"),
        ("JSON", "https://site.example/feed.json"),
    ]


def test_common_paths(settings, site):
    site.routes["https://site.example/about"] = (200, "text/html", page())
    # /feed は HTML(SPA などで何でも 200 を返すサイト)なので候補にしない
    site.routes["https://site.example/feed"] = (200, "text/html", page())
    site.routes["https://site.example/index.xml"] = (200, "application/rss+xml", RSS)
    r = run("https://site.example/about", settings)
    assert r.kind == "found"
    assert [(c.url, c.title) for c in r.candidates] == [("https://site.example/index.xml", "架空ブログ")]
    probes = [h for h in site.hits if h != "https://site.example/about"]
    assert len(probes) <= 6 and all(h.startswith("https://site.example/") for h in probes)


def test_not_found(settings, site):
    site.routes["https://site.example/"] = (200, "text/html", page())
    r = run("https://site.example/", settings)
    assert r.kind == "none" and r.candidates == []
    assert len(site.hits) == 1 + len(discover.COMMON_PATHS)


def test_http_error(settings, site):
    r = run("https://site.example/missing", settings)
    assert r.kind == "error" and r.status_code == 404


# --- 内部アドレスの拒否 ----------------------------------------------------------------

@pytest.fixture
def dns(monkeypatch):
    table = {"site.example": "93.184.215.14", "www.site.example": "93.184.215.15",
             "intra.example": "10.0.0.5", "nas.example": "100.101.102.103"}

    def fake(host, *a, **k):
        if re.fullmatch(r"[\d.]+", host):  # IP アドレスはそのまま
            return [(2, 1, 6, "", (host, 0))]
        if host not in table:
            raise netguard.socket.gaierror("unknown")
        return [(2, 1, 6, "", (table[host], 0))]
    monkeypatch.setattr(netguard.socket, "getaddrinfo", fake)


def test_internal_address_rejected(settings, site, dns):
    s = dataclasses.replace(settings, allow_private_fetch=False)
    site.routes["http://intra.example/"] = (200, "application/rss+xml", RSS)
    r = run("http://intra.example/", s)
    assert r.kind == "blocked" and "内部ネットワーク" in r.message
    assert site.hits == []  # 接続していない
    assert run("http://127.0.0.1:8080/", s).kind == "blocked"


def test_redirect_to_internal_rejected(settings, site, dns):
    s = dataclasses.replace(settings, allow_private_fetch=False)
    site.routes["https://site.example/"] = (302, "http://nas.example/feed")
    site.routes["http://nas.example/feed"] = (200, "application/rss+xml", RSS)
    r = run("https://site.example/", s)
    assert r.kind == "blocked"
    assert site.hits == ["https://site.example/"]


def test_internal_candidates_dropped(settings, site, dns):
    s = dataclasses.replace(settings, allow_private_fetch=False)
    site.routes["https://site.example/"] = (200, "text/html", page(
        '<link rel="alternate" type="application/rss+xml" title="内部" href="http://intra.example/feed">'
        '<link rel="alternate" type="application/rss+xml" title="公開" href="https://www.site.example/feed">'))
    r = run("https://site.example/", s)
    assert [c.title for c in r.candidates] == ["公開"]


def test_common_path_redirect_to_internal_is_ignored(settings, site, dns):
    s = dataclasses.replace(settings, allow_private_fetch=False)
    site.routes["https://site.example/"] = (200, "text/html", page())
    site.routes["https://site.example/feed"] = (302, "http://intra.example/feed")
    site.routes["http://intra.example/feed"] = (200, "application/rss+xml", RSS)
    r = run("https://site.example/", s)
    assert r.kind == "none"
    assert "http://intra.example/feed" not in site.hits


def test_page_size_limit(settings, site, monkeypatch):
    # 大きなページは先頭だけを読む(<head> にある <link> は見つかる)
    monkeypatch.setattr(discover, "MAX_PAGE_BYTES", 4096)
    site.routes["https://site.example/"] = (200, "text/html", page(
        '<link rel="alternate" type="application/rss+xml" href="/feed">', body="<p>" + "あ" * 100000 + "</p>"))
    r = run("https://site.example/", settings)
    assert [c.url for c in r.candidates] == ["https://site.example/feed"]


# --- 購読の追加(画面) ----------------------------------------------------------------

@pytest.fixture
def client(db, settings, monkeypatch):
    async def no_fetch(*a, **k):
        return {}
    monkeypatch.setattr(jobs, "run_cycle", no_fetch)
    make_user(db, "yamada", admin=False)
    with TestClient(create_app(settings, db)) as c:
        c.post("/login", data={"username": "yamada", "password": "correct-horse-1"})
        c.csrf = re.search(r'name="csrf-token" content="([^"]+)"', c.get("/settings").text).group(1)
        yield c


def _add(client, url, **extra):
    return client.post("/settings/subscriptions/add", data={"url": url, "csrf": client.csrf, **extra},
                       follow_redirects=False)


def _subs(db):
    return [(r["url"], r["folder"]) for r in db.query(
        "SELECT f.url, s.folder FROM subscriptions s JOIN feeds f ON f.id = s.feed_id ORDER BY s.id")]


def test_add_site_with_single_feed(client, db, site):
    site.routes["https://site.example/"] = (200, "text/html", page(
        '<link rel="alternate" type="application/rss+xml" title="架空ブログ" href="/feed.xml">'))
    r = _add(client, "https://site.example/", folder="ブログ")
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    assert _subs(db) == [("https://site.example/feed.xml", "ブログ")]
    # ページの <link title> は全員に見える feeds.title には入れない(フィードを取得したときに、フィード自身の名前が入る)
    assert db.one("SELECT title FROM feeds")["title"] == ""
    # もう一度追加しても重複しない
    r = _add(client, "https://site.example/")
    assert "%E3%81%99%E3%81%A7%E3%81%AB" in r.headers["location"]  # 「すでに」
    assert len(_subs(db)) == 1


def test_add_feed_url_as_before(client, db, site):
    site.routes["https://site.example/feed.xml"] = (200, "application/rss+xml", RSS)
    _add(client, "https://site.example/feed.xml")
    assert _subs(db) == [("https://site.example/feed.xml", "")]


def test_add_site_with_multiple_feeds_shows_choices(client, db, site):
    site.routes["https://site.example/"] = (200, "text/html", page(
        '<link rel="alternate" type="application/rss+xml" title="記事" href="/feed">'
        '<link rel="alternate" type="application/atom+xml" title="コメント" href="/comments.atom">'))
    r = _add(client, "https://site.example/", folder="ニュース")
    assert r.status_code == 200
    assert "購読するフィードを選ぶ" in r.text
    assert 'value="https://site.example/feed"' in r.text and 'value="https://site.example/comments.atom"' in r.text
    assert "記事" in r.text and "コメント" in r.text and 'value="ニュース"' in r.text
    assert _subs(db) == []
    # 選んだ候補を送ると購読する
    site.routes["https://site.example/comments.atom"] = (200, "application/atom+xml", ATOM)
    _add(client, "https://site.example/comments.atom", folder="ニュース")
    assert _subs(db) == [("https://site.example/comments.atom", "ニュース")]


def test_add_site_without_feed(client, db, site):
    site.routes["https://site.example/"] = (200, "text/html", page())
    r = _add(client, "https://site.example/")
    # フィードが無いサイトは、ページを監視して購読するかを尋ねる(まだ登録はしない。pagefeed)
    assert r.status_code == 200
    assert "フィードが見つかりませんでした" in r.text and "このページを監視して購読する" in r.text
    assert _subs(db) == []


def test_add_internal_address_rejected(client, db, site, settings, dns):
    s = dataclasses.replace(settings, allow_private_fetch=False)
    # アプリの設定を差し替えずに、discover に渡る設定だけを変える
    orig = discover.discover

    async def strict(url, _settings):
        return await orig(url, s)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(discover, "discover", strict)
        r = _add(client, "http://intra.example/")
    assert "error=" in r.headers["location"]
    assert "内部ネットワーク" in client.get(r.headers["location"]).text
    assert _subs(db) == [] and site.hits == []


def test_add_unreachable_falls_back_to_saving_url(client, db, site):
    def boom(request):
        raise httpx.ConnectTimeout("timeout", request=request)
    site_transport = httpx.MockTransport(boom)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(discover, "_transport", site_transport)
        r = _add(client, "https://site.example/feed")
    assert "msg=" in r.headers["location"]
    assert _subs(db) == [("https://site.example/feed", "")]


def test_add_form_has_busy_label(client):
    html = client.get("/settings").text
    assert 'class="add-feed js-busy" data-busy="探しています…"' in html
