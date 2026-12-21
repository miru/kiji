"""要注意の脆弱性の通知(notify.py)と CISA KEV の一覧(kev.py)。"""
import asyncio
import dataclasses
import json
import threading
from datetime import datetime, timedelta, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from fastapi.testclient import TestClient

from newsreader import kev, notify, vuln
from newsreader.app import create_app
from newsreader.config import normalize_base_url
from newsreader.db import now_iso

from .conftest import make_user
from .test_flow import _csrf, _login

NTFY = "https://ntfy.sh/kiji-test-topic"
DISCORD = "https://discord.com/api/webhooks/123456/abcDEF_-x"
SLACK = "https://hooks.slack.com/services/T000/B000/xyzXYZ"


class Recorder:
    """送信先の代わり(httpx.MockTransport)。送った内容を覚え、決めた状態コードを返す。"""

    def __init__(self, status=200):
        self.status = status
        self.sent = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append({"url": str(request.url), "headers": dict(request.headers),
                          "json": json.loads(request.content)})
        return httpx.Response(self.status)

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def run(db, settings, rec, now=None):
    async def go():
        async with rec.client() as c:
            return await notify.run(db, settings, now=now, client=c)
    return asyncio.run(go())


# --- 検証と送る内容 ------------------------------------------------------------------

def test_validate():
    ok = [("ntfy", NTFY, ""), ("ntfy", "https://ntfy.example.org/sub/my_topic-1", "tk_abc123"),
          ("discord", DISCORD, ""), ("discord", "https://discordapp.com/api/webhooks/1/x", ""),
          ("slack", SLACK, "")]
    for service, url, token in ok:
        assert notify.validate(service, url, token, False) is None, url
    bad = [
        ("line", NTFY, ""),
        ("ntfy", "", ""),
        ("ntfy", "http://ntfy.sh/topic", ""),             # http は内部向けを許したときだけ
        ("ntfy", "https://ntfy.sh/", ""),                 # トピックがない
        ("ntfy", "https://ntfy.sh/トピック", ""),
        ("ntfy", "https://ntfy.sh/topic?x=1", ""),
        ("ntfy", "https://user:pw@ntfy.sh/topic", ""),
        ("ntfy", "https://ntfy.sh/topic", "tk bad"),       # トークンに空白
        ("ntfy", "https://ntfy.sh/to\npic", ""),
        ("ntfy", "javascript:alert(1)//x", ""),
        ("discord", "https://evil.example/api/webhooks/1/x", ""),
        ("discord", "http://discord.com/api/webhooks/1/x", ""),
        ("discord", "https://discord.com/api/webhooks/1/x", "token"),  # トークンは ntfy だけ
        ("discord", "https://discord.com:8443/api/webhooks/1/x", ""),
        ("discord", "https://discord.com/channels/1/2", ""),
        ("slack", "https://hooks.slack.com.evil.example/services/T/B/x", ""),
        ("slack", "https://hooks.slack.com/workflows/T/B", ""),
        ("slack", "https://hooks.slack.com/services/T/B/x#frag", ""),
        ("ntfy", "https://ntfy.sh/" + "a" * 600, ""),
    ]
    for service, url, token in bad:
        assert notify.validate(service, url, token, False), (service, url, token)
    assert notify.validate("ntfy", "http://100.64.1.2:8080/topic", "", True) is None
    assert notify.mask(DISCORD) == "discord.com/…_-x" or notify.mask(DISCORD).startswith("discord.com/…")
    assert "abcDEF" not in notify.mask(DISCORD)


def test_build_request_escapes():
    topic = {"exploited": True, "severity": "critical", "cves": ["CVE-2026-1111"], "more_cves": 0,
             "title": "[click](https://evil.example) @everyone <@1> *bold* <b>&</b>"}
    title, lines = notify.compose([topic], "https://kiji.example.ts.net/vuln")
    assert title == "要注意の脆弱性 1 件" and lines[0].startswith("【悪用あり・緊急】")
    # Discord: 書式・リンク・メンションにならない
    url, headers, body = notify.build_request("discord", DISCORD, "", title, lines, "https://kiji.example.ts.net/vuln", True)
    assert url == DISCORD and body["allowed_mentions"] == {"parse": []} and body["flags"] == 4
    assert r"\[click\]\(https\://evil.example\)" in body["content"] and r"\@everyone" in body["content"]
    assert r"\<\@1\>" in body["content"] and r"\*bold\*" in body["content"]
    assert "脆弱性まとめ: <https://kiji.example.ts.net/vuln>" in body["content"]
    # Slack: < > & をエスケープ(<!channel> やリンクにならない)
    _, _, body = notify.build_request("slack", SLACK, "", title, lines, "https://kiji.example.ts.net/vuln", True)
    assert "&lt;@1&gt;" in body["text"] and "&lt;b&gt;&amp;&lt;/b&gt;" in body["text"]
    assert "<https://kiji.example.ts.net/vuln|脆弱性まとめを開く>" in body["text"] and body["unfurl_links"] is False
    # ntfy: ルートに JSON で送る。トークンは Authorization
    url, headers, body = notify.build_request("ntfy", "https://ntfy.example.org/sub/topic", "tk_x", title, lines,
                                              None, True)
    assert url == "https://ntfy.example.org/sub/" and body["topic"] == "topic" and body["priority"] == 4
    assert headers == {"Authorization": "Bearer tk_x"} and "click" not in body
    url, headers, body = notify.build_request("ntfy", NTFY, "", title, lines, "https://k/vuln", False)
    assert url == "https://ntfy.sh/" and headers == {} and body["click"] == "https://k/vuln" and body["priority"] == 3
    # 多いときは「ほか N 件」
    _, lines = notify.compose([topic] * 8, None)
    assert lines[-1] == "ほか 3 件" and len(lines) == notify.MAX_LISTED + 1


def test_base_url():
    assert normalize_base_url("https://kiji.example.ts.net/") == "https://kiji.example.ts.net"
    assert normalize_base_url("https://example.jp/kiji") == "https://example.jp/kiji"
    for bad in ("kiji.example", "ftp://x", "https://x/?a=1", "https://u:p@x", "https://x/<a>", "https://x:99999"):
        assert normalize_base_url(bad) == "", bad


# --- 対象の選び方と送信 ---------------------------------------------------------------

def _setup(db, uid, service="discord", url=DISCORD, level="critical", since_hours=1):
    db.execute("UPDATE users SET notify_service = ?, notify_url = ?, notify_level = ?, notify_since = ? WHERE id = ?",
               (service, url, level, (datetime.now(timezone.utc) - timedelta(hours=since_hours)).replace(
                   microsecond=0).isoformat(), uid))
    fid = db.execute("INSERT INTO feeds(url, title, status, created_at) VALUES (?,?,?,?)",
                     (f"https://example.jp/f{uid}.xml", "Sec", "ok", now_iso()))
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, title, created_at) VALUES (?,?,?,?,?)",
               (uid, fid, "", "", now_iso()))
    return fid


def _article(db, fid, title, snippet="", fetched=None, key=None):
    key = key or title
    aid = db.execute(
        "INSERT INTO articles(url_key, url, title, published_at, fetched_at, text_snippet) VALUES (?,?,?,?,?,?)",
        (f"https://example.jp/{key}", f"https://example.jp/{key}", title, fetched or now_iso(), fetched or now_iso(),
         snippet))
    db.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)", (aid, fid, key))
    vuln.ensure_classified(db)
    return aid


def test_run_sends_once_and_filters(db, settings):
    uid = make_user(db)
    fid = _setup(db, uid)
    a1 = _article(db, fid, "Google fixes actively exploited Chrome zero-day CVE-2026-1111")
    _article(db, fid, "Chrome 0-day CVE-2026-1111: exploited in the wild", key="dup")  # 同じ CVE
    _article(db, fid, "Critical flaw CVE-2026-2222 in Foo", "CVSS 9.8")
    _article(db, fid, "Foo に脆弱性 CVE-2026-3333", "CVSS 7.5")              # 重要(high)は送らない
    _article(db, fid, "RTX 5090 レビュー")                                    # 脆弱性ではない
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).replace(microsecond=0).isoformat()
    _article(db, fid, "Critical bug CVE-2026-4444 exploited in the wild", fetched=old)  # 通知を始める前に取得
    rec = Recorder()
    res = run(db, settings, rec)
    assert res == {"users": 1, "sent": 1, "topics": 2, "failed": 0}
    body = rec.sent[0]["json"]["content"]
    assert "要注意の脆弱性 2 件" in body and r"CVE\-2026\-1111" not in body and "CVE-2026-1111" in body
    assert "CVE-2026-2222" in body and "3333" not in body and "4444" not in body
    assert body.index("1111") < body.index("2222")  # 悪用ありが先
    user = db.one("SELECT * FROM users WHERE id = ?", (uid,))
    assert user["notify_last_error"] is None and user["notify_last_at"]
    # 二度目は送らない。同じ CVE の続報も送らない
    _article(db, fid, "More on exploited CVE-2026-1111", key="more")
    assert run(db, settings, rec)["sent"] == 0 and len(rec.sent) == 1
    assert notify.used_today(db, uid) == 2
    # 既読にした記事・ミュート語を含む記事は送らない
    a5 = _article(db, fid, "Zero-day in Bar exploited CVE-2026-5555")
    db.execute("INSERT INTO user_articles(user_id, article_id, read_at) VALUES (?,?,?)", (uid, a5, now_iso()))
    db.execute("UPDATE users SET mute_words = 'Baz' WHERE id = ?", (uid,))
    _article(db, fid, "Zero-day in Baz exploited CVE-2026-6666")
    assert run(db, settings, rec)["sent"] == 0
    assert a1


def test_level_limit_and_failure(db, settings):
    uid = make_user(db)
    fid = _setup(db, uid, service="ntfy", url=NTFY, level="exploited")
    _article(db, fid, "Critical flaw CVE-2026-2222 in Foo", "CVSS 9.8")  # 緊急だが悪用の記載なし
    rec = Recorder()
    assert run(db, settings, rec)["sent"] == 0
    db.execute("UPDATE users SET notify_level = 'critical' WHERE id = ?", (uid,))
    for i in range(5):
        _article(db, fid, f"Zero-day CVE-2026-90{i:02d} exploited in the wild")
    # 失敗したら記録せず、少し待ってから送り直す
    rec.status = 500
    res = run(db, settings, rec)
    assert res["failed"] == 1 and notify.used_today(db, uid) == 0
    user = db.one("SELECT notify_last_error FROM users WHERE id = ?", (uid,))
    assert "HTTP 500" in user["notify_last_error"] and NTFY not in user["notify_last_error"]
    rec.status = 200
    assert run(db, settings, rec)["sent"] == 0  # 待つ
    later = datetime.now(timezone.utc) + timedelta(minutes=notify.RETRY_MINUTES + 1)
    s3 = dataclasses.replace(settings, vuln_notify_daily_limit=3)
    res = run(db, s3, rec, now=later)
    assert res["topics"] == 3 and rec.sent[-1]["url"] == "https://ntfy.sh/"
    assert rec.sent[-1]["json"]["topic"] == "kiji-test-topic"
    # 24 時間の上限に達したら送らない。上限 0 なら機能ごと止まる
    assert run(db, s3, rec, now=later)["sent"] == 0
    assert run(db, dataclasses.replace(settings, vuln_notify_daily_limit=0), rec, now=later)["users"] == 0


def test_kev_marks_exploited(db, settings):
    uid = make_user(db)
    fid = _setup(db, uid, level="exploited")
    _article(db, fid, "Foo に脆弱性 CVE-2026-7777")
    rec = Recorder()
    assert run(db, settings, rec)["sent"] == 0
    db.execute("INSERT INTO kev(cve, vendor, product, name, date_added) VALUES ('CVE-2026-7777','V','P','N','2026-12-01')")
    assert run(db, settings, rec)["topics"] == 1
    rows = [dict(r) for r in db.query("SELECT id, url, title, title_ja, lang, published_at, text_snippet, vuln_ai, "
                                       "NULL AS read_at, 0 AS starred, 'F' AS feed_title, 1 AS feed_id FROM articles")]
    t = vuln.build_digest(rows, True, kev.cve_set(db))[0]["topics"][0]
    assert t["kev"] and t["exploited"]


def test_send_blocks_internal_address(db, settings):
    """送信も SSRF 対策を通す(内部アドレスへは送らない)。リダイレクトはたどらない。"""
    s = dataclasses.replace(settings, allow_private_fetch=False)
    err = asyncio.run(notify.send(s, "ntfy", "https://127.0.0.1/topic", "", "t", ["x"]))
    assert err and "内部ネットワーク" in err


# --- KEV の取得 ------------------------------------------------------------------------

@pytest.fixture
def kev_server(tmp_path):
    (tmp_path / "kev.json").write_text(json.dumps({"vulnerabilities": [
        {"cveID": "cve-2026-0001", "vendorProject": "Apache", "product": "HTTP Server", "vulnerabilityName": "x",
         "dateAdded": "2026-12-01"},
        {"cveID": "not-a-cve"},
        {"cveID": "CVE-2026-152070", "vendorProject": "A", "product": "B", "dateAdded": "2026-12-18"},
    ]}), encoding="utf-8")
    (tmp_path / "bad.json").write_text("{}", encoding="utf-8")
    handler = partial(SimpleHTTPRequestHandler, directory=str(tmp_path))
    handler.log_message = lambda *a: None
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_kev_refresh(db, settings, kev_server):
    s = dataclasses.replace(settings, kev_url=kev_server + "/kev.json")
    assert asyncio.run(kev.refresh(db, s)) == 2
    assert kev.cve_set(db) == {"CVE-2026-0001", "CVE-2026-152070"}
    assert asyncio.run(kev.refresh(db, s)) is None  # 1 日 1 回
    assert not kev.due(db)
    # 壊れた一覧や取得の失敗では、前回の一覧を残す
    bad = dataclasses.replace(settings, kev_url=kev_server + "/bad.json")
    assert asyncio.run(kev.refresh(db, bad, force=True)) is None
    assert len(kev.cve_set(db)) == 2
    assert kev.due(db, now=datetime.now(timezone.utc) + timedelta(hours=kev.RETRY_HOURS, minutes=1))
    # 内部アドレスへの取得は止める(NEWS_ALLOW_PRIVATE_FETCH=false のとき)
    blocked = dataclasses.replace(s, allow_private_fetch=False)
    assert asyncio.run(kev.refresh(db, blocked, force=True)) is None
    # URL が空なら取得しない
    assert asyncio.run(kev.refresh(db, dataclasses.replace(s, kev_url=""), force=True)) is None


# --- 設定画面 ------------------------------------------------------------------------

def test_settings_routes(db, settings):
    uid = make_user(db)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c, "/settings")
        html = c.get("/settings").text
        assert 'id="notify"' in html and "テスト送信" not in html
        # CSRF がなければ拒否
        assert c.post("/settings/notify", data={"service": "discord", "url": DISCORD},
                      follow_redirects=False).status_code == 403
        r = c.post("/settings/notify", data={"csrf": token, "service": "discord", "url": "https://evil.example/x"},
                   follow_redirects=False)
        assert "error=" in r.headers["location"]
        r = c.post("/settings/notify", data={"csrf": token, "service": "discord", "url": DISCORD, "level": "exploited"},
                   follow_redirects=False)
        assert "msg=" in r.headers["location"]
        u = db.one("SELECT * FROM users WHERE id = ?", (uid,))
        assert u["notify_service"] == "discord" and u["notify_url"] == DISCORD and u["notify_level"] == "exploited"
        since = u["notify_since"]
        assert since
        html = c.get("/settings").text
        assert "abcDEF" not in html and "テスト送信" in html  # URL の全体は画面に出さない
        # URL を空欄で保存すると今の値のまま。開始時刻も変えない
        c.post("/settings/notify", data={"csrf": token, "service": "discord", "url": "", "level": "critical"})
        u = db.one("SELECT * FROM users WHERE id = ?", (uid,))
        assert u["notify_url"] == DISCORD and u["notify_level"] == "critical" and u["notify_since"] == since
        # 種類を変えたら URL も必要
        r = c.post("/settings/notify", data={"csrf": token, "service": "slack", "url": ""}, follow_redirects=False)
        assert "error=" in r.headers["location"]
        # ntfy のトークン: 保存・そのまま・消す。他の種類に変えたら消える
        c.post("/settings/notify", data={"csrf": token, "service": "ntfy", "url": NTFY, "token": "tk_secret"})
        assert db.one("SELECT notify_token FROM users WHERE id = ?", (uid,))["notify_token"] == "tk_secret"
        assert "tk_secret" not in c.get("/settings").text
        c.post("/settings/notify", data={"csrf": token, "service": "ntfy", "url": ""})
        assert db.one("SELECT notify_token FROM users WHERE id = ?", (uid,))["notify_token"] == "tk_secret"
        c.post("/settings/notify", data={"csrf": token, "service": "ntfy", "url": "", "clear_token": "1"})
        assert db.one("SELECT notify_token FROM users WHERE id = ?", (uid,))["notify_token"] == ""
        # テスト送信(送信先は差し替える)。続けて押すと待たせる
        rec = Recorder()
        real_send = notify.send

        async def fake_send(*a, **kw):
            async with rec.client() as cl:
                kw["client"] = cl
                return await real_send(*a, **kw)
        notify.send = fake_send
        try:
            r = c.post("/settings/notify/test", data={"csrf": token}, follow_redirects=False)
            assert "msg=" in r.headers["location"] and rec.sent[0]["json"]["title"] == "kiji のテスト通知"
            r = c.post("/settings/notify/test", data={"csrf": token}, follow_redirects=False)
            assert "error=" in r.headers["location"] and len(rec.sent) == 1
        finally:
            notify.send = real_send
            notify._last_test.clear()
        # 通知しない: URL とトークンも消す
        c.post("/settings/notify", data={"csrf": token, "service": ""})
        u = db.one("SELECT * FROM users WHERE id = ?", (uid,))
        assert u["notify_service"] == "" and u["notify_url"] == "" and u["notify_since"] is None
    # 機能を止めたサーバーでは欄も出さず、保存もできない
    off = dataclasses.replace(settings, vuln_notify_daily_limit=0)
    with TestClient(create_app(off, db)) as c:
        _login(c)
        token = _csrf(c, "/settings")
        assert 'id="notify"' not in c.get("/settings").text
        assert c.post("/settings/notify", data={"csrf": token, "service": "ntfy", "url": NTFY},
                      follow_redirects=False).status_code == 404
