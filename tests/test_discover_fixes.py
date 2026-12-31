"""discover.py と購読の追加の不具合修正の回帰テスト。

- 先頭だけでは判定できないフィード(後ろに version がある JSON Feed、長いコメントや DOCTYPE の内部サブセットのある RSS)
- フィードとも Web ページとも判定できない内容は、入力された URL をそのまま登録する
- 全体の時間の上限(少しずつ送り続けるサーバ)
- 形式の正しくない URL・リダイレクト先で 500 にならず、形式の正しくない URL は登録しない
- feedparser に本文を bytes のまま渡さない(ローカルのファイルを開かせない)
"""
import asyncio
import json

import httpx
import pytest

from newsreader import discover

from .test_discover import RSS, _add, _subs, client, page, run, site  # noqa: F401(fixture)

JSON_FEED_LATE = json.dumps({
    "title": "後ろに version がある JSON Feed",
    "description": "x" * 6000,
    "items": [{"id": "1", "url": "https://site.example/1", "content_text": "a"}],
    "version": "https://jsonfeed.org/version/1.1",
}).encode()
RSS_LONG_COMMENT = (b'<?xml version="1.0" encoding="UTF-8"?>\n<!-- <html> ' + b"c" * 9000 + b" -->\n"
                    + RSS.split(b"?>", 1)[1])
RSS_DOCTYPE_SUBSET = (b'<?xml version="1.0"?>\n<!DOCTYPE rss [\n<!ENTITY site "kaku">\n]>\n'
                      + RSS.split(b"?>", 1)[1])


# --- 判定できなかったフィード ---------------------------------------------------------------

@pytest.mark.parametrize("ctype, body", [
    ("application/json", JSON_FEED_LATE),
    ("application/xml", RSS_LONG_COMMENT),
    ("text/xml", RSS_DOCTYPE_SUBSET),
    ("", RSS_LONG_COMMENT),
])
def test_feed_sniffed_by_parsing(settings, site, ctype, body):
    site.routes["https://site.example/feed"] = (200, ctype, body)
    r = run("https://site.example/feed", settings)
    assert r.kind == "feed" and r.url == "https://site.example/feed"
    # よくある場所は試さない
    assert site.hits == ["https://site.example/feed"]


def test_sniff_feed():
    assert discover.sniff_feed(JSON_FEED_LATE)
    assert discover.sniff_feed(RSS_LONG_COMMENT)
    assert not discover.sniff_feed(b'{"version": "1", "items": []}')
    assert not discover.sniff_feed(b'{"version": "https://jsonfeed.org/version/1.1", "items": [')  # 途中で切れた JSON
    assert not discover.sniff_feed(b"[" * 100000)
    assert not discover.sniff_feed(b"hello")
    assert not discover.sniff_feed(page())


def test_parser_does_not_open_local_file(tmp_path):
    # 本文がローカルのファイル名だけのとき、feedparser がそのファイルを開いてはいけない
    local = tmp_path / "local.xml"
    local.write_bytes(RSS)
    body = str(local).encode()
    assert not discover.sniff_feed(body)
    assert discover._feed_title(body)[0] == ""


def test_unknown_content_kept_as_is(settings, site):
    site.routes["https://site.example/data"] = (200, "text/plain", b"hello")
    r = run("https://site.example/data", settings)
    assert r.kind == "unknown" and r.url == "https://site.example/data"


def test_add_unknown_content_registers_url_with_note(client, db, site):
    site.routes["https://site.example/data"] = (200, "application/octet-stream", b"\x00\x01binary")
    r = _add(client, "https://site.example/data")
    assert "msg=" in r.headers["location"]
    assert "判定できなかった" in client.get(r.headers["location"]).text
    assert _subs(db) == [("https://site.example/data", "")]


def test_add_json_feed_with_late_version(client, db, site):
    site.routes["https://site.example/feed.json"] = (200, "application/json", JSON_FEED_LATE)
    r = _add(client, "https://site.example/feed.json")
    assert "msg=" in r.headers["location"]
    assert _subs(db) == [("https://site.example/feed.json", "")]


# --- 時間の上限 --------------------------------------------------------------------------

def _slow_transport():
    async def handler(request):
        async def drip():
            for _ in range(100):
                await asyncio.sleep(0.05)
                yield b" "
        return httpx.Response(200, headers={"Content-Type": "text/html"}, content=drip())
    return httpx.MockTransport(handler)


def test_page_deadline(settings, monkeypatch):
    # 1 バイトずつ送り続けるサーバでも、決まった時間で打ち切る
    monkeypatch.setattr(discover, "_transport", _slow_transport())
    monkeypatch.setattr(discover, "PAGE_TOTAL_SECONDS", 0.3)
    r = run("https://site.example/", settings)
    assert r.kind == "error" and "タイムアウト" in r.message


def test_overall_deadline(settings, monkeypatch):
    async def slow(url, s):
        await asyncio.sleep(5)
    monkeypatch.setattr(discover, "_discover", slow)
    monkeypatch.setattr(discover, "DISCOVER_TOTAL_SECONDS", 0.2)
    r = run("https://site.example/", settings)
    assert r.kind == "error" and "タイムアウト" in r.message


# --- 形式の正しくない URL ------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://xn--zz.example/",          # 不正な A-label
    "https://\u00df\u200d.example/",    # IDNA で使えない文字
    "https://[::1/",                    # 閉じていない IPv6
    "https://site.example:99999/",      # 範囲外のポート
    "https://site.example/a\x00b",      # 制御文字
    "https://exa%00mple.example/",      # ホスト名に %
    "https://exa mple.example/",        # ホスト名に空白
    "https:///feed",                    # ホストが無い
])
def test_invalid_url(settings, site, url):
    r = run(url, settings)
    assert r.kind == "invalid" and r.message
    assert site.hits == []


def test_valid_urls_still_accepted():
    for url in ["https://site.example/feed?a=1#x", "http://例え.テスト/rss", "https://[2001:db8::1]:8443/feed",
                "https://my_host.example/feed", "https://site.example/a b"]:
        assert discover.valid_url(url), url


def test_redirect_to_invalid_location(settings, site):
    site.routes["https://site.example/"] = (302, "https://xn--zz.example/feed")
    r = run("https://site.example/", settings)
    assert r.kind == "error"


def test_common_path_redirect_to_invalid_is_ignored(settings, site):
    site.routes["https://site.example/"] = (200, "text/html", page())
    site.routes["https://site.example/feed"] = (302, "https://xn--zz.example/feed")
    site.routes["https://site.example/rss"] = (200, "application/rss+xml", RSS)
    r = run("https://site.example/", settings)
    assert r.kind == "found" and [c.url for c in r.candidates] == ["https://site.example/rss"]


def test_invalid_link_candidates_dropped(settings, site):
    site.routes["https://site.example/"] = (200, "text/html", page(
        '<link rel="alternate" type="application/rss+xml" title="不正" href="https://xn--zz.example/feed">'
        '<link rel="alternate" type="application/rss+xml" title="正しい" href="/feed">'))
    r = run("https://site.example/", settings)
    assert [c.title for c in r.candidates] == ["正しい"]


def test_add_invalid_url_rejected(client, db, site):
    r = _add(client, "https://xn--zz.example/feed")
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert "URL の形式が正しくありません" in client.get(r.headers["location"]).text
    assert _subs(db) == [] and site.hits == []


def test_add_redirect_to_invalid_location_keeps_input(client, db, site):
    # 入力された URL は正しいので、これまでどおりそのまま登録する(500 にしない)
    site.routes["https://site.example/feed"] = (302, "https://xn--zz.example/feed")
    r = _add(client, "https://site.example/feed")
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    assert _subs(db) == [("https://site.example/feed", "")]
