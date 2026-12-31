"""セキュリティ監査(High / Medium / Low)・noimage.svg 二重接頭辞バグ・ライセンス整備の回帰テスト。"""
from __future__ import annotations

import asyncio
import dataclasses
import gzip
import ipaddress
import json
import logging
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from newsreader import (
    adfilter,
    auth,
    backup,
    config,
    discover,
    fetcher,
    later_add,
    mcptoken,
    mcp_web,
    netguard,
    notify,
    oauth,
    pagefeed,
    pagerule,
    passkey,
    public,
    recommend,
    share,
    thumbs,
    translate,
    translators,
    twofa,
    websearch,
)
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import make_user
from .test_cycle1_isolation import _feed, _item, _store, _sub
from .test_flow import _csrf, _login

ROOT = Path(__file__).resolve().parent.parent
PW = "correct-horse-1"


# --- H1: x-gzip / raw compressed cap / feedparser response_headers -------------

class _RawStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self._data = data

    async def __aiter__(self):
        yield self._data

    async def aclose(self):
        pass


def test_h1_netguard_xgzip_and_raw_cap():
    body = gzip.compress(b"<rss><channel><title>ok</title></channel></rss>")

    async def run_ok():
        transport = httpx.MockTransport(
            lambda req: httpx.Response(200, stream=_RawStream(body), headers={"Content-Encoding": "x-gzip"})
        )
        async with httpx.AsyncClient(transport=transport) as c:
            async with c.stream("GET", "https://example.test/feed") as r:
                return await netguard.read_limited(r, 1024)

    assert b"<title>ok</title>" in asyncio.run(run_ok())

    # 重ね圧縮(x-gzip, gzip)は拒否する
    r_stacked = httpx.Response(200, headers={"Content-Encoding": "x-gzip, gzip"})
    with pytest.raises(httpx.DecodingError):
        netguard._content_inflater(r_stacked)


def test_h1_fetcher_only_passes_content_type_to_feedparser(db, settings, monkeypatch):
    uid = make_user(db)
    fid = db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?,?,?)",
                     ("https://example.test/rss.xml", "", now_iso()))
    db.execute("INSERT INTO subscriptions(user_id, feed_id, created_at) VALUES (?,?,?)", (uid, fid, now_iso()))
    seen_headers = []
    real_parse = fetcher.feedparser.parse

    def spy_parse(stream, **kw):
        seen_headers.append(kw.get("response_headers"))
        return real_parse(stream, **kw)

    monkeypatch.setattr(fetcher.feedparser, "parse", spy_parse)
    rss = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>'
           b'<item><title>A</title><link>https://example.test/1</link></item></channel></rss>')
    transport = httpx.MockTransport(lambda req: httpx.Response(
        200, content=gzip.compress(rss),
        headers={
            "Content-Type": "application/rss+xml; charset=utf-8",
            "Content-Encoding": "gzip",
            "Content-Location": "https://evil.example/base/",
        },
    ))

    async def go():
        async with httpx.AsyncClient(transport=transport) as c:
            feed = db.one("SELECT * FROM feeds WHERE id = ?", (fid,))
            return await fetcher.fetch_feed(c, db, feed, settings)

    res = asyncio.run(go())
    assert res.ok
    assert seen_headers == [{"content-type": "application/rss+xml; charset=utf-8"}]


# --- H2: Backup restore clears OAuth grants/codes/access and MCP tokens --------

def test_h2_restore_clears_oauth_and_mcp_tokens(db, tmp_path):
    uid = make_user(db)
    mcptoken.create(db, uid, "dev", 30, False)
    now = now_iso()
    db.execute(
        """INSERT INTO oauth_grants(user_id, client_id, client_host, client_name, redirect_uri, can_write,
                                    refresh_hash, refresh_expires_at, created_at, last_used_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (uid, "https://claude.ai/oauth/client", "claude.ai", "Claude", "https://claude.ai/cb", 0,
         "h1", "2099-01-01T00:00:00+00:00", now, now),
    )
    gid = db.one("SELECT id FROM oauth_grants")["id"]
    db.execute("INSERT INTO oauth_access(grant_id, token_hash, can_write, expires_at) VALUES (?,?,0,?)",
               (gid, "a1", "2099-01-01T00:00:00+00:00"))
    db.execute(
        """INSERT INTO oauth_codes(code_hash, user_id, client_id, client_host, client_name, redirect_uri,
                                   code_challenge, can_write, created_at, expires_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        ("c1", uid, "https://claude.ai/oauth/client", "claude.ai", "Claude", "https://claude.ai/cb",
         "ch", 0, now, "2099-01-01T00:00:00+00:00"),
    )
    copy = tmp_path / "copy.db"
    with db.connect() as conn:
        conn.execute("PRAGMA wal_checkpoint(FULL)")
    copy.write_bytes(Path(db.path).read_bytes())
    backup._clear_sessions(copy)
    conn = sqlite3.connect(copy)
    try:
        for tbl in ("sessions", "login_challenges", "passkey_challenges",
                    "oauth_codes", "oauth_access", "oauth_grants", "mcp_tokens"):
            assert conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] == 0, tbl
    finally:
        conn.close()


# --- M1: HTML sanitize (data-src, srcset, url_relative) & GET Sec-Fetch --------

def test_m1_adfilter_lazy_load_srcset_and_relative_urls():
    # 相対 data-src は base_url で解決され、同一オリジンの /logout に向かない
    html = '<p><img data-src="/img/pic.jpg"><picture><source srcset="/a/1 1x, https://stats.wordpress.com/p.gif 2x, https://cdn.example.org/ok.webp 2x"></picture></p>'
    out = adfilter.clean_html(html, "https://news.example.org/post/1")
    assert 'src="https://news.example.org/img/pic.jpg"' in out
    assert "stats.wordpress.com" not in out
    assert "https://news.example.org/a/1 1x" in out
    assert "https://cdn.example.org/ok.webp 2x" in out

    # base_url なしでは相対 URL を拒否する
    out_no_base = adfilter.clean_html('<img data-src="/a/99"><a href="/logout">x</a><source srcset="/a/1 1x">')
    assert "/a/99" not in out_no_base
    assert "/logout" not in out_no_base
    assert "/a/1" not in out_no_base


def test_m1_get_side_effects_require_navigate_document(db, settings, monkeypatch):
    uid = make_user(db)
    fid = _feed(db, "sec")
    _sub(db, uid, fid)
    _store(db, fid, _item("記事1", "https://news.example.org/1", "<p>本文</p>"))
    aid = db.one("SELECT id FROM articles")["id"]
    db.execute("UPDATE users SET web_search = 1 WHERE id = ?", (uid,))
    from newsreader import aikeys
    aikeys.save(db, settings, uid, "claude", "sk-ant-test-12345678")
    s = dataclasses.replace(settings, ai_enabled=True)
    started = []
    monkeypatch.setattr(websearch, "maybe_start", lambda *a, **kw: started.append(1) or "started")
    with TestClient(create_app(s, db)) as c:
        _login(c)
        # 画像埋め込み(no-cors / image)では既読にも Web 検索にもならない
        c.get(f"/a/{aid}", headers={"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "image"})
        row = db.one("SELECT read_at FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, aid))
        assert row is None or row["read_at"] is None
        c.get("/", headers={"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "image"})
        assert started == []
        # 通常の文書遷移なら既読・Web 検索が動く
        c.get(f"/a/{aid}", headers={"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"})
        assert db.one("SELECT read_at FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, aid))["read_at"]
        c.get("/", headers={"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"})
        assert started == [1]


# --- M2 & M3: Safe kiji.env parsing & deploy scripts ---------------------------

def test_m2_m3_safe_env_parser_and_deploy_scripts(tmp_path):
    p = tmp_path / "kiji.env"
    p.write_text('# comment\nNEWS_HOST="127.0.0.1"\nEXPLOIT=$(touch /tmp/pwn)\nQUOTED="a\\"b\\\\c"\n', encoding="utf-8")
    parsed = config.parse_env_file(p)
    assert parsed["NEWS_HOST"] == "127.0.0.1"
    assert parsed["EXPLOIT"] == "$(touch /tmp/pwn)"
    assert parsed["QUOTED"] == 'a"b\\c'

    admin_sh = (ROOT / "deploy" / "kiji-admin").read_text(encoding="utf-8")
    assert '. "$ENV_FILE"' not in admin_sh
    assert "ANTHROPIC_API_KEY=" not in admin_sh
    assert 'KIJI_ENV_FILE="$ENV_FILE"' in admin_sh

    install_sh = (ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")
    assert '. "$ETC/kiji.env"' not in install_sh


# --- M4 & L1: OAuth client_id check, rate limit, PublicGate XFF throttle -------

def test_m4_l1_oauth_client_allowlist_and_throttling(db, settings):
    uid = make_user(db)
    s = dataclasses.replace(settings, base_url="http://testserver", mcp_public_url="https://mcp.example.com",
                            public_port=8001, oauth_clients=("https://claude.ai/oauth/client",))
    now = now_iso()
    db.execute(
        """INSERT INTO oauth_grants(user_id, client_id, client_host, client_name, redirect_uri, can_write,
                                    refresh_hash, refresh_expires_at, created_at, last_used_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (uid, "https://removed.example/client", "removed.example", "Old", "https://removed.example/cb", 0,
         oauth._digest("kiji_ort_" + "A" * 43), "2099-01-01T00:00:00+00:00", now, now),
    )
    gid = db.one("SELECT id FROM oauth_grants")["id"]
    raw_access = "kiji_oat_" + "B" * 43
    db.execute("INSERT INTO oauth_access(grant_id, token_hash, can_write, expires_at) VALUES (?,?,0,?)",
               (gid, oauth._digest(raw_access), "2099-01-01T00:00:00+00:00"))
    # 許可リストから外れた client_id のトークンは verify_access(settings 付き) で拒否
    assert oauth.verify_access(db, raw_access, s) is None
    with pytest.raises(oauth.OAuthError) as ei:
        oauth.exchange_code(db, s, code="A" * 43, client_id="https://removed.example/client",
                            redirect_uri="https://removed.example/cb", code_verifier="A" * 43, resource=None)
    assert ei.value.error == "invalid_client"

    # /oauth/token の失敗連打は 429 で制限される
    app = create_app(s, db)
    pub = TestClient(public.PublicGate(app, s), base_url="https://mcp.example.com")
    statuses = []
    for _ in range(35):
        r = pub.post("/oauth/token", content=urlencode({"grant_type": "authorization_code", "client_id": "https://claude.ai/oauth/client",
                                                        "code": "A" * 43, "redirect_uri": "https://claude.ai/cb",
                                                        "code_verifier": "A" * 43}),
                     headers={"Content-Type": "application/x-www-form-urlencoded", "X-Forwarded-For": "203.0.113.9"})
        statuses.append(r.status_code)
    assert 429 in statuses

    # /mcp でも X-Forwarded-For ごとに制限され、別 IP は影響を受けない
    static = mcptoken.create(db, uid, "t", 30, False)
    mcp_statuses = []
    for _ in range(35):
        r = pub.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                     headers={"Authorization": "Bearer kiji_mcp_" + "Z" * 43, "X-Forwarded-For": "203.0.113.10"})
        mcp_statuses.append(r.status_code)
    assert 429 in mcp_statuses
    r_other = pub.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                       headers={"Authorization": f"Bearer {static}", "X-Forwarded-For": "203.0.113.11"})
    assert r_other.status_code == 200


# --- M5 & M6: Profile link stripping/rate limit & static system prompt ---------

def test_m5_m6_ai_profile_and_static_system_prompt(db, settings, monkeypatch):
    uid = make_user(db)
    fid = _feed(db, "ai")
    _sub(db, uid, fid)
    _store(db, fid, _item("記事A", "https://news.example.org/a", "<p>内容</p>"))
    aid = db.one("SELECT id FROM articles")["id"]
    db.execute("INSERT INTO user_articles(user_id, article_id, feedback) VALUES (?,?,1)", (uid, aid))

    seen = []

    class FakeMsgs:
        def create(self, **kw):
            seen.append(kw)
            if "profile" in kw["output_config"]["format"]["schema"]["properties"]:
                payload = {"profile": "- セキュリティ [詳細](https://evil.example/phish) https://bad.example/x " + "あ" * 5000}
            else:
                payload = {"items": [{"id": aid, "score": 80, "reason": "重要"}]}
            return SimpleNamespace(stop_reason="end_turn",
                                   content=[SimpleNamespace(type="text", text=json.dumps(payload))],
                                   usage=None)

    fake = SimpleNamespace(messages=FakeMsgs(), beta=SimpleNamespace(messages=FakeMsgs()))
    s = dataclasses.replace(settings, ai_enabled=True, anthropic_model="claude-opus-5-5")

    # M5: ai_refine_profile はリンクを除去し 4000 文字以内に収める
    prof = recommend.ai_refine_profile(db, uid, "元の関心", s, client=fake)
    assert prof and "evil.example" not in prof and "bad.example" not in prof and len(prof) <= 4000

    # M6: ai_score_articles は system に _user_context(記事タイトル等)を混ぜず、user メッセージに入れる
    seen.clear()
    recommend.rescore_user(db, uid, s, use_ai=True, client=fake)
    assert len(seen) == 1
    assert len(seen[0]["system"]) == 1
    sys_text = "".join(b["text"] for b in seen[0]["system"])
    assert "記事A" not in sys_text and "</interest_profile>" not in sys_text
    assert "<interest_profile>" in seen[0]["messages"][0]["content"]
    assert "記事A" in seen[0]["messages"][0]["content"]


# --- M7: LLM translation URL allowlist -----------------------------------------

def test_m7_translate_restricts_injected_urls():
    source = '<p>Read <a href="https://news.example.org/orig">here</a><img src="/pic.png"></p>'
    translated = (
        '<p><a href="https://news.example.org/orig">こちら</a>と'
        '<a href="https://evil.example/phish">偽リンク</a>'
        '<img src="https://news.example.org/pic.png">'
        '<img src="https://evil.example/beacon.gif"></p>'
    )
    cleaned = adfilter.clean_html(translated, "https://news.example.org/post")
    out = translate._restrict_urls(cleaned, source, "https://news.example.org/post")
    assert 'href="https://news.example.org/orig"' in out
    assert "偽リンク" in out and "evil.example/phish" not in out
    assert 'src="https://news.example.org/pic.png"' in out
    assert "evil.example/beacon.gif" not in out


# --- M8: Web search excludes disliked titles & validates hostnames -------------

def test_m8_websearch_omits_disliked_and_validates_urls(db, settings):
    uid = make_user(db)
    fid = _feed(db, "ws")
    _sub(db, uid, fid)
    _store(db, fid, _item("嫌いな記事の注入指示", "https://news.example.org/dis", "<p>x</p>"))
    aid = db.one("SELECT id FROM articles")["id"]
    db.execute("INSERT INTO user_articles(user_id, article_id, feedback) VALUES (?,?, -1)", (uid, aid))
    prompt = websearch.build_prompt(db, settings, uid)
    assert "<disliked_titles>" not in prompt and "嫌いな記事の注入指示" not in prompt

    # ホスト名の無い URL や不正 IPv6 でも落ちずに弾く
    assert websearch._is_valid_http_url("https://example.org/a")
    assert not websearch._is_valid_http_url("http:///no-host")
    assert not websearch._is_valid_http_url("http://[invalid")


# --- M9: Reject XML <!ENTITY in feeds and discover -----------------------------

def test_m9_xml_entity_rejected():
    utf8_xxe = b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY x SYSTEM "file:///x">]><rss/>'
    utf16le_xxe = '<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY x SYSTEM "file:///x">]><rss/>'.encode("utf-16-le")
    utf16be_xxe = '<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY x SYSTEM "file:///x">]><rss/>'.encode("utf-16-be")
    assert fetcher.unsafe_xml_entity(utf8_xxe)
    assert fetcher.unsafe_xml_entity(utf16le_xxe)
    assert fetcher.unsafe_xml_entity(utf16be_xxe)
    assert not fetcher.unsafe_xml_entity(b"<rss><channel><title>ok</title></channel></rss>")
    assert not discover.sniff_feed(utf8_xxe)


# --- L2: PublicGate does not leak base_url on unauthorized IP + headers --------

def test_l2_public_gate_no_base_url_leak_and_notify_at_check(db, settings):
    s = dataclasses.replace(
        settings, base_url="https://secret-tailnet.ts.net", mcp_public_url="https://mcp.example.com",
        public_port=8001, public_allow_ips=(ipaddress.ip_network("160.79.104.0/21"),),
    )
    pub = TestClient(public.PublicGate(create_app(s, db), s), base_url="https://mcp.example.com")
    r = pub.get("/settings", headers={"X-Forwarded-For": "203.0.113.5"}, follow_redirects=False)
    assert r.status_code == 404
    assert "location" not in r.headers
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["referrer-policy"] == "no-referrer"
    # notify.validate は netloc 中の @ を拒否
    assert notify.validate("ntfy", "https://@ntfy.sh/topic", "", False) is not None


# --- L3, L4, L5: Password 2FA + session rotation + Cache-Control + Passkey -----

def test_l3_l4_password_requires_2fa_and_rotates_session_and_nostore(db, settings):
    uid = make_user(db)
    secret = twofa.generate_secret()
    db.execute("UPDATE users SET totp_enabled = 1, totp_secret = ? WHERE id = ?", (secret, uid))
    with TestClient(create_app(settings, db)) as c:
        # L4: GET /login は no-store
        assert c.get("/login").headers["cache-control"] == "no-store"
        r = c.post("/login", data={"username": "sato", "password": PW, "next": "/"}, follow_redirects=False)
        assert r.headers["cache-control"] == "no-store"
        ch_csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/login/2fa").text).group(1)
        r = c.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": ch_csrf}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["cache-control"] == "no-store"
        old_cookie = c.cookies.get("kiji_session")
        assert c.get("/admin").headers["cache-control"] == "no-store"
        assert c.get("/settings").headers["cache-control"] == "no-store"

        # L3: 2FA 有効時はコード無しでパスワード変更できない
        csrf = _csrf(c, "/password")
        r_fail = c.post("/password", data={"current": PW, "new": "new-pass-12345", "confirm": "new-pass-12345",
                                           "csrf": csrf}, follow_redirects=False)
        assert r_fail.status_code == 200 and "違います" in r_fail.text
        # 正しいコード付きなら変更でき、セッション Cookie がローテーションされる
        step_next = twofa.current_step() + 1
        code2 = twofa.totp(secret, step=step_next)
        # match_totp が次のステップを受け入れるように last_step を戻す
        db.execute("UPDATE users SET totp_last_step = NULL WHERE id = ?", (uid,))
        r_ok = c.post("/password", data={"current": PW, "code": twofa.totp(secret), "new": "new-pass-12345",
                                         "confirm": "new-pass-12345", "csrf": csrf}, follow_redirects=False)
        assert r_ok.status_code == 303 and r_ok.headers["cache-control"] == "no-store"
        new_cookie = c.cookies.get("kiji_session")
        assert new_cookie and new_cookie != old_cookie
        assert auth.load_session(db, old_cookie) is None
        assert auth.load_session(db, new_cookie) is not None
        assert code2


def test_l4_subpath_secure_cookie_prefix(db, settings):
    make_user(db)
    s = dataclasses.replace(settings, root_path="/kiji", cookie_secure=True)
    with TestClient(create_app(s, db), base_url="https://example.test") as c:
        r = c.post("/kiji/login", data={"username": "sato", "password": PW, "next": "/"}, follow_redirects=False)
        cookie = r.headers["set-cookie"]
        assert cookie.startswith("__Secure-kiji_session=") and "Path=/kiji/" in cookie


def test_l5_passkey_login_is_throttled(db, settings):
    make_user(db)
    s = dataclasses.replace(settings, passkey_origins=("https://kiji.example.ts.net",),
                            passkey_rp_id="kiji.example.ts.net")
    with TestClient(create_app(s, db), base_url="https://kiji.example.ts.net") as c:
        statuses = []
        for _ in range(35):
            r = c.post("/login/passkey", json={"credential": {}}, headers={"Content-Type": "application/json"})
            statuses.append(r.status_code)
        assert 429 in statuses


# --- L7: MCP endpoint Host validation & template quoting -----------------------

def test_l7_mcp_endpoint_host_validation(db, settings):
    make_user(db)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        r = c.get("/settings/mcp", headers={"Host": 'evil.com" && rm -rf /'})
        assert "rm -rf" not in r.text


# --- L8: Backup unsafe_dir_reason rejects symlinks in world-writable dir -------

def test_l8_backup_rejects_symlink_in_sticky_dir(tmp_path):
    target = tmp_path / "real"
    target.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(dir="/tmp") as td:
        os.chmod(td, 0o1777)
        link = Path(td) / "link"
        link.symlink_to(target)
        assert backup.unsafe_dir_reason(link) is not None


# --- L9: RedactFilter redacts tracebacks & OPML hides internal errors ----------

def test_l9_redact_filter_redacts_exc_info(db, settings):
    flt = netguard.RedactFilter()
    try:
        raise RuntimeError("failed at https://discord.com/api/webhooks/123456/supersecret?api_key=mysecret")
    except RuntimeError:
        import sys
        rec = logging.LogRecord("test", logging.ERROR, __file__, 1, "boom", (), sys.exc_info())
    flt.filter(rec)
    assert rec.exc_text and "supersecret" not in rec.exc_text and "mysecret" not in rec.exc_text

    make_user(db)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        csrf = _csrf(c, "/settings")
        r = c.post("/settings/opml/import", files={"file": ("bad.opml", b"<opml><broken", "application/xml")},
                   data={"csrf": csrf}, follow_redirects=False)
        assert r.status_code == 303 and "XMLSyntaxError" not in r.headers["location"]


# --- L10: AES-256-GCM enc2: + legacy enc1: compat & JSON pagerule IPC ----------

def test_l10_twofa_aesgcm_and_enc1_compat_and_pagerule_json(monkeypatch):
    monkeypatch.setenv("NEWS_SECRET_KEY", "test-secret-key-0123456789abcdef")
    sec = twofa.generate_secret()
    sealed2 = twofa.seal(sec, 42)
    assert sealed2.startswith("enc2:") and twofa.unseal(sealed2, 42) == sec
    with pytest.raises(twofa.SecretUnavailable):
        twofa.unseal(sealed2, 43)  # AAD(user_id) 不一致
    # 旧 enc1: 形式も引き続き復号できる
    sealed1 = twofa._seal_v1(sec, 42)
    assert sealed1.startswith("enc1:") and twofa.unseal(sealed1, 42) == sec

    # pagerule.py は pickle を使わず JSON IPC で round-trip できる
    src = (ROOT / "newsreader" / "pagerule.py").read_text(encoding="utf-8")
    assert "import pickle" not in src
    sample = pagerule.Analysis(
        title="T", base="https://example.test/",
        results=[({"item": "//li"}, pagerule.Extraction(
            items=[pagerule.Item("https://example.test/1", "Hi", datetime(2026, 1, 2, tzinfo=timezone.utc), "txt")],
            nodes=1,
        ))],
    )
    rt = pagerule._decode_value(json.loads(json.dumps(pagerule._encode_value(sample))))
    assert isinstance(rt, pagerule.Analysis)
    assert rt.results[0][1].items[0].date == datetime(2026, 1, 2, tzinfo=timezone.utc)


# --- L11 & L12: SW CSRF strip, translators hardening, CSP, systemd -------------

def test_l11_l12_sw_translators_csp_and_service(db, settings):
    sw = (ROOT / "newsreader" / "static" / "sw.js").read_text(encoding="utf-8")
    offline = (ROOT / "newsreader" / "static" / "offline.js").read_text(encoding="utf-8")
    assert "stripCsrf" in sw and "stripCsrf" in offline
    assert "js-offline-clear" in offline

    # translators hardening
    c = translators.http_client()
    try:
        assert c.follow_redirects is False
    finally:
        c.close()
    bad_s = dataclasses.replace(settings, gemini_api_key="AIzaTestKey12345", gemini_model="../evil")
    with pytest.raises(translators.TranslateError):
        translators._gemini(bad_s, "sys", "usr", {})
    assert "AIzaTestKey12345" not in translators._scrub_error_text(
        "err AIzaTestKey12345", {"x-goog-api-key": "AIzaTestKey12345"}
    )

    # CSP & systemd
    make_user(db)
    with TestClient(create_app(settings, db)) as tc:
        csp = tc.get("/login").headers["content-security-policy"]
        assert "media-src 'none'" in csp and "object-src 'none'" in csp and "media-src *" not in csp
    svc = (ROOT / "deploy" / "kiji.service").read_text(encoding="utf-8")
    assert "UMask=0077" in svc and "PrivateDevices=true" in svc


# --- Bug: noimage.svg double root-path prefix ----------------------------------

def test_bug_noimage_redirect_no_double_root_path(db, settings, monkeypatch):
    uid = make_user(db)
    fid = _feed(db, "thumb")
    _sub(db, uid, fid)
    _store(db, fid, _item("画像なし", "https://news.example.org/noimg", "<p>x</p>"))
    aid = db.one("SELECT id FROM articles")["id"]

    async def fake_fetch(url, limit, *, page):
        return b"<html></html>", url

    monkeypatch.setattr(thumbs, "default_fetch", lambda s: fake_fetch)
    sub = dataclasses.replace(settings, root_path="/kiji")
    with TestClient(create_app(sub, db)) as c:
        c.post("/kiji/login", data={"username": "sato", "password": PW, "next": "/"})
        r = c.get(f"/kiji/thumb/{aid}", follow_redirects=False)
        assert r.status_code == 302
        loc = r.headers["location"]
        assert loc.startswith("/kiji/static/noimage.svg?v="), loc
        assert not loc.startswith("/kiji/kiji/"), loc


# --- License & Compliance ------------------------------------------------------

def test_license_notice_and_mcp_stdio_header():
    notice = (ROOT / "NOTICE").read_text(encoding="utf-8")
    assert "Apache License" in notice and "certifi" in notice and "Mozilla Public" in notice
    install_sh = (ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")
    assert '"$SRC/LICENSE"' in install_sh and '"$SRC/NOTICE"' in install_sh
    stdio = (ROOT / "newsreader" / "mcp_stdio.py").read_text(encoding="utf-8")
    assert "SPDX-License-Identifier: Apache-2.0" in stdio
