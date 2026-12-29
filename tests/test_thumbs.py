"""記事一覧のサムネイル画像(thumbs.py・thumbwork.py)の試験。

- 画像の候補の選び方(フィードの画像 → 取得済みの本文の画像 → 元記事の og:image)
- 縮小(別のプロセスで Pillow を使い、WebP にする)と、画像でないもの・小さすぎるもの・大きすぎるものを断ること
- 保存・再利用・取得できなかったときの記録、内部ネットワークへの取得を止めること
- 配信(/thumb/{id})の認可(見えない記事は 404)と応答ヘッダー、一覧の表示と設定のオン・オフ
- 使われなくなった画像の削除と、置き場所の容量の上限
URL・見出しはすべて架空のもの。
"""
import asyncio
import dataclasses
import io
import os
import re
import struct
import threading
import time
import xml.etree.ElementTree as ET
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import feedparser
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from newsreader import fetcher, thumbs
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import make_user
from .test_cycle1_isolation import _feed, _item, _store, _sub
from .test_flow import _csrf, _login

STATIC = Path(__file__).resolve().parent.parent / "newsreader" / "static"


def _png(w=800, h=500, color=(46, 139, 98)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


def _jpeg_with_gps(w=900, h=600) -> bytes:
    im = Image.new("RGB", (w, h), (232, 69, 60))
    exif = Image.Exif()
    exif[0x010F] = "ExampleCam"           # Make
    exif[0x8825] = {1: "N", 2: (35.0, 41.0, 22.0)}  # GPSInfo
    buf = io.BytesIO()
    im.save(buf, "JPEG", exif=exif)
    return buf.getvalue()


def _gif(w=1, h=1) -> bytes:
    buf = io.BytesIO()
    Image.new("P", (w, h)).save(buf, "GIF")
    return buf.getvalue()


def _png_header_only(w: int, h: int) -> bytes:
    """幅・高さだけを大きく名乗る PNG(画素のデータはほとんど無い)。"""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\x00" * 16)) + chunk(b"IEND", b"")


def _run(coro):
    return asyncio.run(coro)


# --- 候補の選び方 -------------------------------------------------------------

def _entry(xml_item: str):
    xml = ('<?xml version="1.0"?><rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel><title>t</title>'
           + xml_item + "</channel></rss>")
    return feedparser.parse(io.BytesIO(xml.encode())).entries[0]


def test_entry_image_reads_enclosure_and_http_and_skips_video_and_trackers():
    e = _entry('<item><title>a</title><link>https://news.example.org/a</link>'
               '<enclosure url="http://img.example.org/a.jpg" type="image/jpeg" length="1"/></item>')
    assert fetcher._entry_image(e, "") == "http://img.example.org/a.jpg"
    e = _entry('<item><title>a</title><link>https://news.example.org/a</link>'
               '<media:content url="https://cdn.example.org/clip.mp4" type="video/mp4" medium="video"/>'
               '<media:content url="https://cdn.example.org/still.jpg" medium="image"/></item>')
    assert fetcher._entry_image(e, "") == "https://cdn.example.org/still.jpg"
    e = _entry('<item><title>a</title><link>https://news.example.org/a</link>'
               '<media:thumbnail url="https://stats.wordpress.com/b.gif"/></item>')
    assert fetcher._entry_image(e, "") is None
    # 画像でない enclosure(音声)は使わない
    e = _entry('<item><title>a</title><link>https://news.example.org/a</link>'
               '<enclosure url="https://cdn.example.org/ep1.mp3" type="audio/mpeg" length="1"/></item>')
    assert fetcher._entry_image(e, "") is None


def test_og_image_parsing():
    html = b'<html><head><meta property="og:image" content="/img/cover.jpg"></head><body></body></html>'
    assert thumbs.og_image(html, "https://news.example.org/2026/12/a.html") == "https://news.example.org/img/cover.jpg"
    html = b'<html><head><meta name="twitter:image" content="https://cdn.example.org/t.png"></head></html>'
    assert thumbs.og_image(html, "https://news.example.org/a") == "https://cdn.example.org/t.png"
    html = b'<html><head><link rel="image_src" href="https://cdn.example.org/s.png"></head></html>'
    assert thumbs.og_image(html, "https://news.example.org/a") == "https://cdn.example.org/s.png"
    for bad in (b'<meta property="og:image" content="javascript:alert(1)">',
                b'<meta property="og:image" content="data:image/png;base64,AAAA">',
                b'<meta property="og:image" content="https://pixel.wp.com/g.gif">',
                b"<html><head></head></html>", b"", b"\x00\xff\xfe"):
        assert thumbs.og_image(bad, "https://news.example.org/a") is None


def test_candidate_ok():
    assert thumbs.candidate_ok("https://cdn.example.org/a.jpg")
    assert thumbs.candidate_ok("http://cdn.example.org/a.jpg")
    for bad in ("", "ftp://cdn.example.org/a.jpg", "javascript:alert(1)", "https:///nohost.jpg",
                "https://feeds.feedburner.com/~r/x/~4/abc", "https://px.a8.net/b.gif",
                "https://cdn.example.org/" + "a" * 3000):
        assert not thumbs.candidate_ok(bad), bad


# --- 縮小 -----------------------------------------------------------------------

def test_shrink_makes_small_webp_without_metadata():
    out = _run(thumbs.shrink(_png(2400, 1200)))
    assert out is not None and out[:4] == b"RIFF" and out[8:12] == b"WEBP"
    im = Image.open(io.BytesIO(out))
    assert im.format == "WEBP" and max(im.size) <= thumbs.THUMB_MAX_SIDE and im.size[0] / im.size[1] == pytest.approx(2, rel=0.02)
    # 位置情報などの EXIF は残さない
    out = _run(thumbs.shrink(_jpeg_with_gps()))
    im = Image.open(io.BytesIO(out))
    assert not im.getexif() and "exif" not in im.info and "icc_profile" not in im.info


@pytest.mark.parametrize("data", [
    _gif(1, 1),                                    # 1px のトラッキング画像
    _png(30, 30),                                  # 小さすぎるアイコン
    _png(2000, 100),                               # 細長すぎる(バナー)
    _png_header_only(40000, 40000),               # 画素数が多すぎる(展開しない)
    b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
    b"<!DOCTYPE html><html><body>not an image</body></html>",
    _png(800, 500)[:60],                           # 途中で切れた画像
    b"",
])
def test_shrink_rejects(data):
    assert _run(thumbs.shrink(data)) is None


def test_shrink_rejects_unlisted_formats():
    buf = io.BytesIO()
    Image.new("RGB", (400, 300)).save(buf, "BMP")
    assert _run(thumbs.shrink(buf.getvalue())) is None
    buf = io.BytesIO()
    Image.new("RGB", (400, 300)).save(buf, "TIFF")
    assert _run(thumbs.shrink(buf.getvalue())) is None


# --- 取得・保存 ----------------------------------------------------------------

class FakeNet:
    """thumbs.ensure に渡す取得の代わり。URL ごとに (本文, 最終 URL) か例外を返す。"""

    def __init__(self, table):
        self.table = table
        self.calls = []

    async def __call__(self, url, limit, *, page):
        self.calls.append(url)
        v = self.table.get(url)
        if v is None:
            raise thumbs.Unavailable("404")
        if isinstance(v, Exception):
            raise v
        return v, url


def _article(db, uid=None, url="https://news.example.org/a", image=None, sub=True):
    fid = _feed(db, f"f{time.monotonic_ns()}")
    if uid is not None and sub:
        _sub(db, uid, fid)
    _store(db, fid, _item("見出し", url, "<p>本文</p>", image=image or ""))
    return db.one("SELECT id FROM articles WHERE url = ? ORDER BY id DESC", (url,))["id"]


def test_ensure_uses_feed_image_and_caches(db, settings):
    aid = _article(db, image="https://cdn.example.org/a.png")
    net = FakeNet({"https://cdn.example.org/a.png": _png()})
    out = _run(thumbs.ensure(db, settings, aid, fetch=net))
    assert out is not None and out[8:12] == b"WEBP"
    row = db.one("SELECT thumb_state, thumb_key FROM articles WHERE id = ?", (aid,))
    assert row["thumb_state"] == "ok" and re.fullmatch(r"[0-9a-f]{64}", row["thumb_key"])
    path = thumbs.path_for(settings, row["thumb_key"])
    assert path.is_file() and path.read_bytes() == out
    assert path.resolve().is_relative_to((settings.data_dir / "thumbs").resolve())
    # 2 回目は取りに行かない
    assert _run(thumbs.ensure(db, settings, aid, fetch=net)) == out
    assert net.calls == ["https://cdn.example.org/a.png"]


def test_ensure_shares_file_for_same_image(db, settings):
    a1 = _article(db, url="https://news.example.org/1", image="https://cdn.example.org/logo.png")
    a2 = _article(db, url="https://news.example.org/2", image="https://cdn.example.org/logo.png")
    net = FakeNet({"https://cdn.example.org/logo.png": _png()})
    assert _run(thumbs.ensure(db, settings, a1, fetch=net))
    assert _run(thumbs.ensure(db, settings, a2, fetch=net))
    assert net.calls == ["https://cdn.example.org/logo.png"]


def test_ensure_falls_back_to_og_image(db, settings):
    aid = _article(db, url="https://news.example.org/og")
    page = b'<html><head><meta property="og:image" content="/cover.jpg"></head><body>x</body></html>'
    net = FakeNet({"https://news.example.org/og": page, "https://news.example.org/cover.jpg": _jpeg_with_gps()})
    assert _run(thumbs.ensure(db, settings, aid, fetch=net))
    assert net.calls == ["https://news.example.org/og", "https://news.example.org/cover.jpg"]


def test_ensure_skips_bad_feed_image_and_uses_og_image(db, settings):
    aid = _article(db, url="https://news.example.org/b", image="https://cdn.example.org/pixel.gif")
    page = b'<meta property="og:image" content="https://cdn.example.org/real.png">'
    net = FakeNet({"https://cdn.example.org/pixel.gif": _gif(1, 1), "https://news.example.org/b": page,
                   "https://cdn.example.org/real.png": _png()})
    assert _run(thumbs.ensure(db, settings, aid, fetch=net))
    assert db.one("SELECT thumb_state FROM articles WHERE id = ?", (aid,))["thumb_state"] == "ok"


def test_ensure_uses_image_in_fetched_body(db, settings):
    aid = _article(db, url="https://news.example.org/body")
    db.execute("UPDATE articles SET full_html = ?, full_status = 'ok' WHERE id = ?",
               ('<p>x</p><img src="https://cdn.example.org/in-body.png">', aid))
    net = FakeNet({"https://cdn.example.org/in-body.png": _png()})
    assert _run(thumbs.ensure(db, settings, aid, fetch=net))
    assert net.calls == ["https://cdn.example.org/in-body.png"]


def test_ensure_records_none_and_does_not_retry(db, settings):
    aid = _article(db, url="https://news.example.org/plain")
    net = FakeNet({"https://news.example.org/plain": b"<html><head><title>t</title></head></html>"})
    assert _run(thumbs.ensure(db, settings, aid, fetch=net)) is None
    assert db.one("SELECT thumb_state FROM articles WHERE id = ?", (aid,))["thumb_state"] == "none"
    assert _run(thumbs.ensure(db, settings, aid, fetch=net)) is None
    assert len(net.calls) == 1


def test_ensure_records_failure_and_waits_before_retry(db, settings):
    aid = _article(db, url="https://news.example.org/slow", image="https://cdn.example.org/slow.png")
    net = FakeNet({"https://cdn.example.org/slow.png": thumbs.Retry("timeout"),
                   "https://news.example.org/slow": thumbs.Retry("timeout")})
    assert _run(thumbs.ensure(db, settings, aid, fetch=net)) is None
    assert db.one("SELECT thumb_state FROM articles WHERE id = ?", (aid,))["thumb_state"] == "failed"
    n = len(net.calls)
    assert _run(thumbs.ensure(db, settings, aid, fetch=net)) is None
    assert len(net.calls) == n  # しばらくは取りに行かない
    # 時間がたてば取り直す
    db.execute("UPDATE articles SET thumb_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (aid,))
    net.table["https://cdn.example.org/slow.png"] = _png()
    assert _run(thumbs.ensure(db, settings, aid, fetch=net))


def test_ensure_refetches_when_file_was_removed(db, settings):
    aid = _article(db, image="https://cdn.example.org/gone.png")
    net = FakeNet({"https://cdn.example.org/gone.png": _png()})
    assert _run(thumbs.ensure(db, settings, aid, fetch=net))
    key = db.one("SELECT thumb_key FROM articles WHERE id = ?", (aid,))["thumb_key"]
    thumbs.path_for(settings, key).unlink()
    assert _run(thumbs.ensure(db, settings, aid, fetch=net))
    assert len(net.calls) == 2


def test_path_for_rejects_non_hex_keys(settings):
    for bad in ("../../etc/passwd", "ab", "g" * 64, "A" * 64, "0" * 63 + "/"):
        with pytest.raises(ValueError):
            thumbs.path_for(settings, bad)


class _Counter(BaseHTTPRequestHandler):
    hits: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        type(self).hits.append(self.path)
        body = _png()
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def local_server():
    _Counter.hits = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Counter)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_default_fetch_downloads_when_private_allowed(db, settings, local_server):
    aid = _article(db, image=f"{local_server}/img.png")
    assert _run(thumbs.ensure(db, settings, aid))
    assert _Counter.hits == ["/img.png"]


def test_default_fetch_blocks_internal_addresses(db, settings, local_server):
    strict = dataclasses.replace(settings, allow_private_fetch=False)
    aid = _article(db, url=f"{local_server}/page.html", image=f"{local_server}/img.png")
    assert _run(thumbs.ensure(db, strict, aid)) is None
    assert _Counter.hits == []


# --- 配信と画面 -----------------------------------------------------------------

def _client(db, settings):
    return TestClient(create_app(settings, db))


def test_thumb_endpoint_serves_image_only_to_subscribers(db, settings, monkeypatch):
    uid = make_user(db)
    other = make_user(db, "suzuki", admin=False)
    aid = _article(db, uid, image="https://cdn.example.org/a.png")
    hidden = _article(db, other, url="https://news.example.org/secret", image="https://cdn.example.org/s.png")

    async def fake_fetch(url, limit, *, page):
        return _png(), url
    monkeypatch.setattr(thumbs, "default_fetch", lambda settings: fake_fetch)

    c = _client(db, settings)
    r = c.get(f"/thumb/{aid}", follow_redirects=False)
    assert r.status_code in (303, 401) and not r.content.startswith(b"RIFF")  # ログインしていない
    _login(c)
    r = c.get(f"/thumb/{aid}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp" and r.content[8:12] == b"WEBP"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]
    assert r.headers["cache-control"].startswith("private")
    # 購読していないフィードの記事は、画像があっても 404(取りにも行かない)
    assert c.get(f"/thumb/{hidden}").status_code == 404
    assert db.one("SELECT thumb_state FROM articles WHERE id = ?", (hidden,))["thumb_state"] is None
    assert c.get("/thumb/999999").status_code == 404


def test_thumb_endpoint_redirects_to_noimage(db, settings, monkeypatch):
    uid = make_user(db)
    aid = _article(db, uid, url="https://news.example.org/noimg")

    async def fake_fetch(url, limit, *, page):
        return b"<html></html>", url
    monkeypatch.setattr(thumbs, "default_fetch", lambda settings: fake_fetch)
    c = _client(db, settings)
    _login(c)
    r = c.get(f"/thumb/{aid}", follow_redirects=False)
    assert r.status_code == 302 and re.search(r"/static/noimage\.svg\?v=\d+$", r.headers["location"])


@pytest.mark.parametrize("prefix", ["/kiji", ""])   # プロキシが接頭辞を付けたままでも、外していても
def test_thumb_noimage_redirect_under_root_path(db, settings, monkeypatch, prefix):
    """サブパス(NEWS_ROOT_PATH)の下でも、NO IMAGE の転送先の接頭辞は 1 つだけ(/kiji/kiji/… にならない)。"""
    uid = make_user(db)
    aid = _article(db, uid, url="https://news.example.org/noimg")

    async def fake_fetch(url, limit, *, page):
        return b"<html></html>", url
    monkeypatch.setattr(thumbs, "default_fetch", lambda settings: fake_fetch)
    c = _client(db, dataclasses.replace(settings, root_path="/kiji"))
    c.post("/kiji/login", data={"username": "sato", "password": "correct-horse-1", "next": "/"})
    # ブラウザは /kiji/… を開くので、プロキシが接頭辞を外しても Cookie(Path=/kiji/)は届く
    cookie = {"Cookie": f"kiji_session={c.cookies['kiji_session']}"}
    r = c.get(f"{prefix}/thumb/{aid}", headers=cookie, follow_redirects=False)
    assert r.status_code == 302
    assert re.fullmatch(r"/kiji/static/noimage\.svg\?v=\d+", r.headers["location"])
    # 転送先をたどると画像が届き、一覧が直接使うパスとも同じ
    img = c.get(r.headers["location"])
    assert img.status_code == 200 and img.headers["content-type"].startswith("image/svg+xml")
    assert f'src="{r.headers["location"]}"' in c.get("/kiji/?view=all").text


def test_list_shows_thumbnails_and_setting_turns_them_off(db, settings):
    uid = make_user(db)
    a_img = _article(db, uid, url="https://news.example.org/x1", image="https://cdn.example.org/x1.png")
    a_none = _article(db, uid, url="https://news.example.org/x2")
    db.execute("UPDATE articles SET thumb_state = 'none' WHERE id = ?", (a_none,))
    c = _client(db, settings)
    _login(c)
    html = c.get("/?view=all").text
    assert f'src="/thumb/{a_img}"' in html
    assert re.search(rf'data-id="{a_none}"[\s\S]*?/static/noimage\.svg\?v=\d+', html)
    # 外部の画像の URL を直接は出さない(閲覧時に外部へ接続しない)
    assert "cdn.example.org" not in html
    # 設定でオフにすると、画像も NO IMAGE も出さない
    token = _csrf(c, "/settings")
    r = c.post("/settings/reading", data={"csrf": token, "scroll_read": "1", "list_order": "new"}, follow_redirects=False)
    assert r.status_code == 303
    assert db.one("SELECT show_thumbs FROM users WHERE id = ?", (uid,))["show_thumbs"] == 0
    html = c.get("/?view=all").text
    assert "/thumb/" not in html and "noimage.svg" not in html
    c.post("/settings/reading", data={"csrf": token, "show_thumbs": "1", "list_order": "new"})
    assert db.one("SELECT show_thumbs FROM users WHERE id = ?", (uid,))["show_thumbs"] == 1
    assert 'name="show_thumbs"' in c.get("/settings").text


def test_list_adds_key_to_url_once_known(db, settings):
    uid = make_user(db)
    aid = _article(db, uid, image="https://cdn.example.org/k.png")
    db.execute("UPDATE articles SET thumb_state = 'ok', thumb_key = ? WHERE id = ?", ("ab" * 32, aid))
    c = _client(db, settings)
    _login(c)
    assert f'src="/thumb/{aid}?k={"ab" * 8}"' in c.get("/?view=all").text


# --- 削除と容量 ---------------------------------------------------------------------

def _put_file(settings, key, size, age=0):
    p = thumbs.path_for(settings, key)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * size)
    if age:
        t = time.time() - age
        os.utime(p, (t, t))
    return p


def test_purge_removes_unreferenced_files(db, settings):
    aid = _article(db)
    keep = _put_file(settings, "a" * 64, 100, age=7200)
    db.execute("UPDATE articles SET thumb_state = 'ok', thumb_key = ? WHERE id = ?", ("a" * 64, aid))
    orphan = _put_file(settings, "b" * 64, 100, age=7200)
    fresh = _put_file(settings, "c" * 64, 100)  # 書いた直後(まだ記事の行に記録されていないかもしれない)
    stray = settings.data_dir / "thumbs" / "aa" / "tmp-leftover"
    stray.write_bytes(b"x")
    t = time.time() - 7200
    os.utime(stray, (t, t))
    out = thumbs.purge(db, settings)
    assert keep.exists() and fresh.exists() and not orphan.exists() and not stray.exists()
    assert out["removed"] >= 2


def test_purge_enforces_cache_limit(db, settings):
    small = dataclasses.replace(settings, thumb_cache_mb=1)
    old_key, new_key = "d" * 64, "e" * 64
    a_old, a_new = _article(db, url="https://news.example.org/o"), _article(db, url="https://news.example.org/n")
    _put_file(settings, old_key, 700_000, age=7200)
    _put_file(settings, new_key, 700_000, age=3600)
    db.execute("UPDATE articles SET thumb_state = 'ok', thumb_key = ? WHERE id = ?", (old_key, a_old))
    db.execute("UPDATE articles SET thumb_state = 'ok', thumb_key = ? WHERE id = ?", (new_key, a_new))
    thumbs.purge(db, small)
    assert not thumbs.path_for(settings, old_key).exists() and thumbs.path_for(settings, new_key).exists()
    # 消した画像の記事は、次に表示したときに取り直す
    row = db.one("SELECT thumb_state, thumb_key FROM articles WHERE id = ?", (a_old,))
    assert row["thumb_state"] is None and row["thumb_key"] is None


def test_purge_without_directory(db, settings):
    assert thumbs.purge(db, settings)["removed"] == 0


# --- NO IMAGE の画像 -------------------------------------------------------------------

def test_noimage_svg_is_static_and_safe():
    raw = (STATIC / "noimage.svg").read_text(encoding="utf-8")
    root = ET.fromstring(raw)
    assert root.tag.endswith("svg") and root.get("viewBox")
    for el in root.iter():
        tag = el.tag.split("}")[-1]
        assert tag not in ("script", "foreignObject", "image", "use", "a", "style")
        for name, value in el.attrib.items():
            assert not name.split("}")[-1].lower().startswith("on")
            assert "href" not in name and "url(" not in value and "http" not in value.replace("http://www.w3.org/2000/svg", "")
    assert "NO IMAGE" in raw
    # 配色は雉のアイコンと同じ 5 色の中から
    colors = {c.upper() for c in re.findall(r"#[0-9A-Fa-f]{6}", raw)}
    assert colors <= {"#2E8B62", "#E8453C", "#1F2A44", "#F2B33D", "#FFF3DC"}


def test_shrink_stops_a_worker_that_hangs(monkeypatch):
    # 縮小の子プロセスが返ってこなければ、時間で止める(サーバーが混んでいるだけのこともあるので、後で取り直す)
    monkeypatch.setattr(thumbs, "_BOOT", "import time; time.sleep(30)")
    monkeypatch.setattr(thumbs, "SHRINK_TIMEOUT", 0.5)
    started = time.monotonic()
    with pytest.raises(thumbs.Retry):
        _run(thumbs.shrink(_png()))
    assert time.monotonic() - started < 10


def test_worker_limits_memory():
    # 子プロセスは使えるメモリを絞ってから画像を解析する
    import subprocess
    import sys
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from newsreader import thumbwork; thumbwork._limit();"
            "import resource; print(resource.getrlimit(resource.RLIMIT_AS)[0], resource.getrlimit(resource.RLIMIT_CPU)[0])")
    out = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(STATIC.parent.parent)], capture_output=True, text=True,
                         check=True).stdout.split()
    from newsreader import thumbwork
    assert int(out[0]) == thumbwork.MEMORY_LIMIT and int(out[1]) == thumbwork.CPU_SECONDS
