"""0.1.44 の監査修正で壊れた動作の回帰テスト(0.1.45)。守りを残したまま、元の動作が戻っていることを確かめる。"""
from __future__ import annotations

import asyncio
import dataclasses
import re
import threading
from urllib.parse import urlencode

import httpx
import pytest
from fastapi.testclient import TestClient

from newsreader import adfilter, aikeys, discover, fetcher, mcptoken, oauth, public, recommend, translate, twofa, websearch
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import make_user
from .test_cycle1_isolation import _feed, _item, _store, _sub
from .test_flow import _csrf, _login

PW = "correct-horse-1"


# --- Service Worker を通った画面の移動 ----------------------------------------------------

# static/sw.js は画面の移動を fetch(event.request) で取り直す。このときブラウザは Sec-Fetch-Dest を empty にする
SW_NAVIGATE = {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "empty"}


@pytest.fixture
def reader(db, settings, monkeypatch):
    uid = make_user(db)
    fid = _feed(db, "sw")
    _sub(db, uid, fid)
    _store(db, fid, _item("記事1", "https://news.example.org/1", "<p>本文</p>"))
    db.execute("UPDATE users SET web_search = 1 WHERE id = ?", (uid,))
    aikeys.save(db, settings, uid, "claude", "sk-ant-test-12345678")
    started = []
    monkeypatch.setattr(websearch, "maybe_start", lambda *a, **kw: started.append(1) or "started")
    with TestClient(create_app(dataclasses.replace(settings, ai_enabled=True), db)) as c:
        _login(c)
        c.aid = db.one("SELECT id FROM articles")["id"]
        c.uid, c.started = uid, started
        yield c


def _read_at(db, c):
    row = db.one("SELECT read_at FROM user_articles WHERE user_id = ? AND article_id = ?", (c.uid, c.aid))
    return row and row["read_at"]


def test_navigation_through_service_worker_marks_read_and_starts_search(reader, db):
    reader.get(f"/a/{reader.aid}", headers=SW_NAVIGATE)
    assert _read_at(db, reader)
    reader.get("/", headers=SW_NAVIGATE)
    assert reader.started == [1]


@pytest.mark.parametrize("site, mode, dest", [
    ("same-origin", "no-cors", "image"),     # 記事の中の <img src="/a/1">
    ("same-origin", "cors", "empty"),        # fetch()
    ("same-origin", "same-origin", "empty"),
    ("same-origin", "navigate", "iframe"),
    ("cross-site", "navigate", "document"),
    ("cross-site", "navigate", "empty"),
])
def test_other_requests_still_have_no_side_effects(reader, db, site, mode, dest):
    headers = {"Sec-Fetch-Site": site, "Sec-Fetch-Mode": mode, "Sec-Fetch-Dest": dest}
    reader.get(f"/a/{reader.aid}", headers=headers)
    reader.get("/", headers=headers)
    assert not _read_at(db, reader) and reader.started == []


# --- 興味プロファイルの更新・再計算(画面と API を通して) ---------------------------------------

def test_profile_refine_button_saves_profile(reader, db, monkeypatch):
    monkeypatch.setattr(recommend, "ai_refine_profile", lambda *a, **k: "- 新しい興味")
    r = reader.post("/settings/profile/ai", data={"csrf": _csrf(reader, "/settings")}, follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    assert db.one("SELECT interest_profile FROM users WHERE id = ?", (reader.uid,))["interest_profile"] == "- 新しい興味"


def test_rescore_api_runs_and_refuses_parallel_calls(reader, monkeypatch):
    csrf = _csrf(reader, "/settings")
    entered, release = threading.Event(), threading.Event()

    def slow(*a, **k):
        entered.set()
        assert release.wait(10)
        return {"scored": 3}

    monkeypatch.setattr(recommend, "rescore_user", slow)
    out = []
    t = threading.Thread(target=lambda: out.append(reader.post("/api/rescore", headers={"X-CSRF-Token": csrf})))
    t.start()
    assert entered.wait(10)
    try:
        assert reader.post("/api/rescore", headers={"X-CSRF-Token": csrf}).status_code == 429
    finally:
        release.set()
        t.join(10)
    assert out[0].status_code == 200 and out[0].json() == {"scored": 3}


# --- XML の実体(ENTITY)宣言 ---------------------------------------------------------------

BODY = ('<rss version="2.0"><channel><title>T</title><item><title>A&site;B</title><link>https://example.test/1</link>'
        '<description>%s</description></item></channel></rss>')
PLAIN = BODY.replace("&site;", " ")


def _fetch(db, settings, body: bytes, ctype="application/rss+xml"):
    uid = make_user(db)
    fid = db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?,?,?)", ("https://example.test/r", "", now_iso()))
    _sub(db, uid, fid)

    async def go():
        transport = httpx.MockTransport(lambda q: httpx.Response(200, content=body, headers={"Content-Type": ctype}))
        async with httpx.AsyncClient(transport=transport) as c:
            return await fetcher.fetch_feed(c, db, db.one("SELECT * FROM feeds WHERE id = ?", (fid,)), settings)
    return asyncio.run(go())


@pytest.mark.parametrize("body", [
    '<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY site "kaku">]>' + BODY % "x",
    '<?xml version="1.0"?>\n<!DOCTYPE rss [\n<!ENTITY site "&#160;">\n<!ENTITY euro \'&#x20AC;\'>\n]>\n' + BODY % "x",
    '<!-- <!ENTITY a SYSTEM "x"> --><!DOCTYPE rss [<!-- <!ENTITY b "&a;"> --><!ENTITY site "k">]>' + BODY % "x",
    PLAIN % '<![CDATA[<pre><!ENTITY xxe SYSTEM "file:///etc/passwd"></pre>]]>',
    PLAIN % "&lt;!ENTITY xxe SYSTEM &quot;file:///etc/passwd&quot;&gt;",
])
def test_feed_with_harmless_entity_text_is_read(db, settings, body):
    r = _fetch(db, settings, body.encode())
    assert r.ok and r.new_articles == 1
    assert discover.sniff_feed(body.encode())


BILLION = "".join(f'<!ENTITY e{i} "{f"&e{i - 1};" * 10}">' for i in range(1, 9))
UNSAFE = {
    "nested": f'<!DOCTYPE rss [<!ENTITY e0 "aaaaaaaaaa">{BILLION}]>' + BODY.replace("&site;", "&e8;") % "x",
    "nested-by-charref": '<!DOCTYPE rss [<!ENTITY a "aaaa"><!ENTITY site "&#38;a;&#x26;a;">]>' + BODY % "x",
    "external": '<!DOCTYPE rss [<!ENTITY site SYSTEM "file:///etc/passwd">]>' + BODY % "x",
    "public": '<!DOCTYPE rss [<!ENTITY site PUBLIC "p" "http://127.0.0.1/">]>' + BODY % "x",
    "parameter": '<!DOCTYPE rss [<!ENTITY % p SYSTEM "http://127.0.0.1/x.dtd"> %p;]>' + BODY % "x",
    # 中身の無い宣言どうしでも、長い値を何度も参照すれば大きく膨らむ
    "repeated": f'<!DOCTYPE rss [<!ENTITY site "{"a" * 100_000}">]>' + BODY % ("&site;" * 200),
    # コメントや引用符の中身で、宣言を読み飛ばさせない
    "hidden-in-quotes": '<!DOCTYPE rss [<!ENTITY a "<!--"><!ENTITY site SYSTEM "file:///x"><!ENTITY c "-->">]>' + BODY % "x",
    "after-comment-with-tag": '<!-- <rss> --><!DOCTYPE rss [<!ENTITY site SYSTEM "file:///x">]>' + BODY % "x",
}


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("name", UNSAFE)
def test_dangerous_entities_are_refused(name, encoding):
    body = ('<?xml version="1.0"?>' + UNSAFE[name]).encode(encoding)
    assert fetcher.unsafe_xml_entity(body)
    assert not discover.sniff_feed(body)


def test_dangerous_entity_feed_is_not_stored(db, settings):
    r = _fetch(db, settings, UNSAFE["nested"].encode())
    assert not r.ok and "エンティティ" in r.message
    assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == 0


@pytest.mark.parametrize("unit", [b"<!--", b"<?", b"<!ENTITY ", b'<!ENTITY a "', b"<!ENTITY a 'x'>", b'"', b"<!x "])
def test_entity_check_is_fast_on_hostile_input(unit):
    import time
    body = b"<!DOCTYPE rss [" + unit * (2_000_000 // len(unit))
    t = time.monotonic()
    fetcher.unsafe_xml_entity(body)
    assert time.monotonic() - t < 3


def test_waiting_for_a_parser_is_not_an_error_of_the_feed(db, settings, monkeypatch):
    """ほかのフィードの遅い解析で順番が来なかったフィードを、エラーにしない(次の周回でやり直す)。"""
    monkeypatch.setattr(fetcher, "PARSE_TIMEOUT", 0.3)
    release = threading.Event()
    busy = [fetcher._parse_pool.submit(release.wait, 10) for _ in range(fetcher._parse_pool._max_workers)]
    try:
        r = _fetch(db, settings, (PLAIN % "x").encode())
    finally:
        release.set()
        for f in busy:
            f.result(10)
    assert not r.ok
    row = db.one("SELECT error_count, last_error, next_fetch_at FROM feeds")
    assert not row["error_count"] and not row["last_error"] and not row["next_fetch_at"]


# --- 翻訳の画像(srcset) -------------------------------------------------------------------

def test_translation_keeps_srcset_urls_with_commas():
    base = "https://news.example.org/post"
    src = adfilter.clean_html(
        '<picture><source srcset="https://cdn.test/w_300,h_200/a.webp 1x, https://cdn.test/w_600,h_400/a.webp 2x">'
        '<img src="https://cdn.test/w_300,h_200/a.jpg"></picture>', base)
    out = translate._restrict_urls(src, src, base)
    assert 'srcset="https://cdn.test/w_300,h_200/a.webp 1x, https://cdn.test/w_600,h_400/a.webp 2x"' in out
    evil = src.replace("https://cdn.test/w_600,h_400/a.webp", "https://evil.example/w_600,h_400/a.webp")
    out = translate._restrict_urls(evil, src, base)
    assert "evil.example" not in out and 'srcset="https://cdn.test/w_300,h_200/a.webp 1x"' in out


# --- 公開の受け口の回数制限 --------------------------------------------------------------------

@pytest.fixture
def entrance(db, settings):
    uid = make_user(db)
    s = dataclasses.replace(settings, base_url="http://testserver", mcp_public_url="https://mcp.example.com",
                            public_port=8001, oauth_clients=("https://claude.ai/oauth/client",))
    c = TestClient(public.PublicGate(create_app(s, db), s), base_url="https://mcp.example.com")
    c.uid = uid
    return c


LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
SHARED = {"X-Forwarded-For": "203.0.113.10"}  # 多くの利用者が共有する送信元(AI のサービスなど)


def test_bad_tokens_do_not_lock_out_valid_token_from_same_address(entrance, db):
    token = mcptoken.create(db, entrance.uid, "t", 30, False)
    bad = {**SHARED, "Authorization": "Bearer kiji_mcp_" + "Z" * 43}
    codes = [entrance.post("/mcp", json=LIST, headers=bad).status_code for _ in range(35)]
    assert codes[0] == 401 and codes[-1] == 429
    good = {**SHARED, "Authorization": f"Bearer {token}"}
    assert entrance.post("/mcp", json=LIST, headers=good).status_code == 200
    r = entrance.post("/mcp", json=LIST, headers=bad)  # 正しいトークンが通っても、誤りの制限は続く
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0


def test_bad_token_requests_do_not_stop_refresh_from_same_address(entrance, db):
    client = "https://claude.ai/oauth/client"
    refresh = "kiji_ort_" + "A" * 43
    now = now_iso()
    db.execute(
        """INSERT INTO oauth_grants(user_id, client_id, client_host, client_name, redirect_uri, can_write,
                                    refresh_hash, refresh_expires_at, created_at, last_used_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (entrance.uid, client, "claude.ai", "Claude", "https://claude.ai/cb", 0, oauth._digest(refresh),
         "2099-01-01T00:00:00+00:00", now, now))
    headers = {**SHARED, "Content-Type": "application/x-www-form-urlencoded"}

    def post(value):
        return entrance.post("/oauth/token", headers=headers, content=urlencode(
            {"grant_type": "refresh_token", "client_id": client, "refresh_token": value}))

    codes = [post("kiji_ort_" + "B" * 43).status_code for _ in range(35)]
    assert codes[0] == 400 and codes[-1] == 429
    r = post(refresh)
    assert r.status_code == 200 and r.json()["access_token"]
    assert post("kiji_ort_" + "B" * 43).status_code == 429


# --- 2 段階認証つきのパスワード変更 ---------------------------------------------------------------

def test_invalid_new_password_does_not_use_up_the_code(db, settings):
    uid = make_user(db)
    secret = twofa.generate_secret()
    db.execute("UPDATE users SET totp_enabled = 1, totp_secret = ? WHERE id = ?", (secret, uid))
    code = twofa.replace_recovery_codes(db, uid)[0]
    with TestClient(create_app(settings, db)) as c:
        c.post("/login", data={"username": "sato", "password": PW, "next": "/"})
        ch = re.search(r'name="csrf" value="([^"]+)"', c.get("/login/2fa").text).group(1)
        c.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": ch})
        data = {"current": PW, "code": code, "csrf": _csrf(c, "/password")}

        def change(new, confirm, **kw):
            return c.post("/password", data={**data, "new": new, "confirm": confirm, **kw}, follow_redirects=False)

        assert "一致しません" in change("new-pass-9876", "new-pass-9875").text
        assert change("short", "short").status_code == 200
        # 正しい新パスワードでも、コードが違えば変えない
        assert change("new-pass-9876", "new-pass-9876", code="zzzz-zzzz-zzzz").status_code == 200
        assert change("new-pass-9876", "new-pass-9876").status_code == 303
