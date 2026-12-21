"""記事の共有(SNS の投稿画面のリンク、Discord・Slack の Incoming Webhook)のテスト。"""
import asyncio
import dataclasses
import json
import logging
from html import unescape

import httpx
import pytest
from fastapi.testclient import TestClient

from newsreader import jobs, netguard, opml, share
from newsreader.app import create_app

from .conftest import make_user, opml_for
from .test_flow import _csrf, _login

DISCORD = "https://discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcdEFGH"
DISCORD_TOKEN = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcdEFGH"
SLACK = "https://hooks.slack.com/services/T0ABCDEF1/B0ABCDEF2/abcdEFGHijklMNOPqrstUVWX"
SLACK_TOKEN = "abcdEFGHijklMNOPqrstUVWX"


# --- URL の検証 ----------------------------------------------------------------

@pytest.mark.parametrize("url,expected", [
    (DISCORD, DISCORD),
    (DISCORD + "/", DISCORD),
    (DISCORD.replace("discord.com", "discordapp.com"), DISCORD.replace("discord.com", "discordapp.com")),
    (DISCORD.replace("discord.com", "ptb.discord.com"), DISCORD.replace("discord.com", "ptb.discord.com")),
    (DISCORD.replace("discord.com", "canary.discord.com"), DISCORD.replace("discord.com", "canary.discord.com")),
    (DISCORD.replace("/api/", "/api/v10/"), DISCORD),
    ("  " + DISCORD + "  ", DISCORD),
    ("HTTPS://Discord.com/api/webhooks/123456789012345678/" + DISCORD_TOKEN, DISCORD),
])
def test_discord_url_accepted(url, expected):
    assert share.validate_webhook("discord", url) == expected


def test_slack_url_accepted():
    assert share.validate_webhook("slack", SLACK) == SLACK


@pytest.mark.parametrize("kind,url", [
    ("discord", DISCORD.replace("https://", "http://")),                       # http
    ("discord", DISCORD.replace("discord.com", "discord.com.evil.example")),   # 別ホスト
    ("discord", DISCORD.replace("discord.com", "evildiscord.com")),
    ("discord", DISCORD.replace("discord.com", "discord.com.")),               # 末尾のドット
    ("discord", DISCORD.replace("discord.com", "user:pass@discord.com")),      # ユーザー名・パスワード
    ("discord", DISCORD.replace("discord.com", "evil.example@discord.com")),
    ("discord", DISCORD.replace("discord.com", "discord.com:443")),            # ポート
    ("discord", DISCORD.replace("discord.com", "discord.com:8443")),
    ("discord", DISCORD.replace("discord.com", "127.0.0.1")),
    ("discord", DISCORD + "?wait=true"),                                       # クエリ
    ("discord", DISCORD + "#x"),                                               # フラグメント
    ("discord", DISCORD + "/slack"),                                           # 余計なパス
    ("discord", "https://discord.com/api/webhooks/123/../../users/@me"),
    ("discord", "https://discord.com/api/webhooks/12345678901234567%2F/" + DISCORD_TOKEN),
    ("discord", "https://discord.com\\@evil.example/api/webhooks/123456789012345678/" + DISCORD_TOKEN),
    ("discord", DISCORD.replace("webhooks/", "webhooks /")),
    ("discord", "javascript:alert(1)"),
    ("discord", ""),
    ("discord", SLACK),                                                        # 種類の取り違え
    ("slack", DISCORD),
    ("slack", SLACK.replace("https://", "http://")),
    ("slack", SLACK.replace("hooks.slack.com", "hooks.slack.com.evil.example")),
    ("slack", SLACK.replace("hooks.slack.com", "slack.com")),
    ("slack", SLACK.replace("hooks.slack.com", "x@hooks.slack.com")),
    ("slack", SLACK.replace("hooks.slack.com", "hooks.slack.com:444")),
    ("slack", SLACK + "?x=1"),
    ("slack", "https://hooks.slack.com/workflows/T0ABCDEF1/A0/1/x"),
    ("teams", SLACK),                                                          # 未知の種類
    ("discord", DISCORD + "x" * 300),                                          # 長すぎ
])
def test_webhook_url_rejected(kind, url):
    with pytest.raises(share.InvalidWebhook):
        share.validate_webhook(kind, url)


def test_mask_hides_secret():
    m = share.mask(DISCORD)
    assert DISCORD_TOKEN not in m and "123456789012345678" not in m and m.startswith("discord.com/")
    assert SLACK_TOKEN not in share.mask(SLACK)


def test_redact_for_logs():
    text = f'HTTP Request: POST {DISCORD} "HTTP/1.1 204" / {SLACK}'
    out = share.redact(text)
    assert DISCORD_TOKEN not in out and SLACK_TOKEN not in out and "123456789012345678" not in out


# --- 送る内容 ------------------------------------------------------------------

def test_discord_payload_suppresses_mentions_and_markdown():
    p = share.build_payload("discord", "[公式](https://evil.example) @everyone **太字**", "https://example.jp/a?x=1&y=2",
                            "@here 見て")
    assert p["allowed_mentions"] == {"parse": []}
    c = p["content"]
    assert c.startswith("@here 見て\n")
    assert "https://example.jp/a?x=1&y=2" in c.splitlines()[-1]
    # 見出しの書式記号はエスケープされ、偽のリンクにならない
    assert "[公式](https" not in c and r"\[公式\]\(https" in c
    assert r"\@everyone" in c


def test_discord_payload_fits_2000_chars():
    url = "https://example.jp/" + "a" * 1400
    p = share.build_payload("discord", "見出し*" * 300, url, "c" * 500)
    assert len(p["content"]) <= 2000 and p["content"].endswith(url)


def test_slack_payload_escapes_control_chars():
    p = share.build_payload("slack", "<!channel> A & B <https://evil.example|公式>", "https://example.jp/?a=1&b=2",
                            "<!everyone> ひとこと")
    t = p["text"]
    assert "<" not in t and ">" not in t
    assert "&lt;!channel&gt;" in t and "&lt;!everyone&gt;" in t and "A &amp; B" in t
    assert "https://example.jp/?a=1&amp;b=2" in t
    assert set(p) == {"text"}


# --- SNS の投稿画面のリンク ------------------------------------------------------

def test_links_only_for_http_urls():
    assert share.links("t", "javascript:alert(1)") == []
    ls = {x["key"]: x["href"] for x in share.links("見出し & 記号", "https://example.jp/a?b=1&c=2", "mastodon.social")}
    assert ls["x"].startswith("https://x.com/intent/post?text=")
    assert "url=https%3A%2F%2Fexample.jp%2Fa%3Fb%3D1%26c%3D2" in ls["x"]
    assert ls["bluesky"].startswith("https://bsky.app/intent/compose?text=")
    assert ls["mastodon"].startswith("https://mastodon.social/share?text=")
    assert "&c=2" not in ls["mastodon"]  # 記事の URL の & がパラメータを壊さない


@pytest.mark.parametrize("value,expected", [
    ("mastodon.social", "mastodon.social"),
    ("https://Mastodon.Social/", "mastodon.social"),
    ("@me@fedibird.com", "fedibird.com"),
    ("", ""),
])
def test_instance_normalize(value, expected):
    assert share.normalize_instance(value) == expected


@pytest.mark.parametrize("value", ["localhost", "evil.example/path", "a b.example", "http://x.example", "x.example:8080",
                                   "1.2.3.4", "-x.example", "x..example", "javascript:alert(1)"])
def test_instance_rejected(value):
    with pytest.raises(ValueError):
        share.normalize_instance(value)


# --- 画面と API ----------------------------------------------------------------

class Hook:
    """Webhook の送信先の代わり(httpx の MockTransport)。"""

    def __init__(self, status=204, headers=None):
        self.status = status
        self.headers = headers or {}
        self.requests = []

    def __call__(self, request: httpx.Request):
        self.requests.append(request)
        return httpx.Response(self.status, headers=self.headers)


@pytest.fixture
def hook(monkeypatch):
    h = Hook()
    monkeypatch.setattr(share, "_transport", httpx.MockTransport(h))
    return h


def _setup(db, settings, feed_server):
    uid = make_user(db)
    other = make_user(db, "suzuki", admin=False)
    opml.import_opml(db, uid, opml_for(feed_server))
    opml.import_opml(db, other, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    aid = db.one("SELECT id FROM articles WHERE is_ad = 0 ORDER BY id LIMIT 1")["id"]
    return uid, other, aid


def _add(c, token, name="チーム", kind="discord", url=DISCORD):
    return c.post("/settings/share/add", data={"name": name, "kind": kind, "url": url, "csrf": token},
                  follow_redirects=False)


def _send(c, token, aid, dest, comment=""):
    headers = {"X-CSRF-Token": token} if token else {}
    return c.post(f"/api/articles/{aid}/share", json={"destination": dest, "comment": comment}, headers=headers)


def test_add_destination_masks_url_and_requires_csrf(db, settings, feed_server):
    uid, _, aid = _setup(db, settings, feed_server)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        token = _csrf(c)
        assert _add(c, "bad").status_code == 403
        assert db.one("SELECT COUNT(*) AS n FROM share_destinations")["n"] == 0
        r = _add(c, token, url=DISCORD.replace("discord.com", "evil.example"))
        assert r.status_code == 303 and "error=" in r.headers["location"]
        r = _add(c, token)
        assert r.status_code == 303 and "msg=" in r.headers["location"]
        assert _add(c, token).headers["location"].count("error=") == 1  # 同じ URL は 1 度だけ
        assert _add(c, token, "Slack", "slack", SLACK).status_code == 303
        rows = db.query("SELECT kind, webhook_url FROM share_destinations WHERE user_id = ? ORDER BY id", (uid,))
        assert [(r["kind"], r["webhook_url"]) for r in rows] == [("discord", DISCORD), ("slack", SLACK)]
        page = c.get("/settings").text
        assert 'id="share"' in page and "チーム" in page
        # 秘密の部分は画面に出さない
        assert DISCORD_TOKEN not in page and SLACK_TOKEN not in page and "123456789012345678" not in page
        reader = c.get(f"/a/{aid}").text
        assert DISCORD_TOKEN not in reader and SLACK_TOKEN not in reader
        assert "Discord: チーム" in reader and "Slack: Slack" in reader


def test_reader_share_menu_links(db, settings, feed_server):
    _, _, aid = _setup(db, settings, feed_server)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        token = _csrf(c)
        page = c.get(f"/a/{aid}").text
        assert "js-share" in page and "https://x.com/intent/post?text=" in page
        assert "https://bsky.app/intent/compose?text=" in page and "リンクをコピー" in page
        assert "/share?text=" not in page  # Mastodon は未設定
        # Mastodon のサーバー名: CSRF なしは拒否、不正な値は保存しない
        assert c.post("/settings/share/mastodon", data={"instance": "mastodon.social"}).status_code == 403
        r = c.post("/settings/share/mastodon", data={"instance": "localhost/evil", "csrf": token}, follow_redirects=False)
        assert "error=" in r.headers["location"]
        r = c.post("/settings/share/mastodon", data={"instance": "https://Mastodon.Social/", "csrf": token},
                   follow_redirects=False)
        assert "msg=" in r.headers["location"]
        page = c.get(f"/a/{aid}").text
        assert "https://mastodon.social/share?text=" in unescape(page)
        assert 'value="mastodon.social"' in c.get("/settings").text


def test_send_to_discord(db, settings, feed_server, hook, caplog):
    uid, _, aid = _setup(db, settings, feed_server)
    title, url = db.one("SELECT title, url FROM articles WHERE id = ?", (aid,))
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        token = _csrf(c)
        _add(c, token)
        dest = db.one("SELECT id FROM share_destinations")["id"]
        # CSRF なしは拒否し、送らない
        assert _send(c, None, aid, dest).status_code == 403
        assert not hook.requests
        caplog.set_level(logging.DEBUG)
        r = _send(c, token, aid, dest, "@everyone おすすめ")
        assert r.status_code == 200 and r.json()["ok"], r.text
        assert len(hook.requests) == 1
        req = hook.requests[0]
        assert str(req.url) == DISCORD and req.method == "POST"
        body = json.loads(req.content)
        assert body["allowed_mentions"] == {"parse": []}
        assert body["content"].startswith("@everyone おすすめ\n") and body["content"].endswith(url)
        # Webhook の URL をログに出さない
        assert DISCORD_TOKEN not in caplog.text and "123456789012345678" not in caplog.text
        assert "webhooks/***" in caplog.text  # httpx のログは出ているが、伏せてある
        row = db.one("SELECT last_status, last_used_at FROM share_destinations WHERE id = ?", (dest,))
        assert row["last_status"] == "ok" and row["last_used_at"]
        # ひとことは 500 文字まで
        r = _send(c, token, aid, dest, "あ" * 501)
        assert r.status_code == 400 and len(hook.requests) == 1
        # 存在しない記事・見えない記事
        assert _send(c, token, 999999, dest).status_code == 404


def test_send_to_slack(db, settings, feed_server, hook):
    _, _, aid = _setup(db, settings, feed_server)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        token = _csrf(c)
        _add(c, token, "S", "slack", SLACK)
        dest = db.one("SELECT id FROM share_destinations")["id"]
        r = _send(c, token, aid, dest, "<!channel> & 見て")
        assert r.json()["ok"]
        body = json.loads(hook.requests[0].content)
        assert set(body) == {"text"} and body["text"].startswith("&lt;!channel&gt; &amp; 見て\n")
        assert str(hook.requests[0].url) == SLACK


def test_other_user_cannot_use_or_delete_destination(db, settings, feed_server, hook):
    uid, other, aid = _setup(db, settings, feed_server)
    dest = share.add_destination(db, uid, "私の", "discord", DISCORD)
    with TestClient(create_app(settings, db)) as c:
        _login(c, "suzuki")
        token = _csrf(c)
        r = _send(c, token, aid, dest)
        assert r.status_code == 404 and not hook.requests
        assert c.post(f"/settings/share/{dest}/delete", data={"csrf": token}).status_code == 404
        assert db.one("SELECT COUNT(*) AS n FROM share_destinations")["n"] == 1
        page = c.get("/settings").text + c.get(f"/a/{aid}").text
        assert "私の" not in page and share.mask(DISCORD) not in page
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        token = _csrf(c)
        assert c.post(f"/settings/share/{dest}/delete", data={}).status_code == 403  # CSRF
        r = c.post(f"/settings/share/{dest}/delete", data={"csrf": token}, follow_redirects=False)
        assert r.status_code == 303
        assert db.one("SELECT COUNT(*) AS n FROM share_destinations")["n"] == 0


def test_article_not_visible_is_404(db, settings, feed_server, hook):
    uid, other, aid = _setup(db, settings, feed_server)
    # suzuki は購読をすべて外す(記事が見えない)
    db.execute("DELETE FROM subscriptions WHERE user_id = ?", (other,))
    dest = share.add_destination(db, other, "x", "discord", DISCORD)
    with TestClient(create_app(settings, db)) as c:
        _login(c, "suzuki")
        token = _csrf(c)
        assert _send(c, token, aid, dest).status_code == 404
        assert not hook.requests


def test_rate_limit(db, settings, feed_server, hook, monkeypatch):
    monkeypatch.setattr(share, "HOURLY_LIMIT", 2)
    uid, _, aid = _setup(db, settings, feed_server)
    dest = share.add_destination(db, uid, "x", "discord", DISCORD)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        token = _csrf(c)
        assert _send(c, token, aid, dest).status_code == 200
        hook.status = 500  # 失敗も回数に数える
        r = _send(c, token, aid, dest)
        assert r.status_code == 502 and not r.json()["ok"]
        r = _send(c, token, aid, dest)
        assert r.status_code == 429 and "1 時間に 2 回" in r.json()["message"]
        assert len(hook.requests) == 2
    # 0 なら Webhook への共有を使わない
    monkeypatch.setattr(share, "HOURLY_LIMIT", 0)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        token = _csrf(c)
        assert _send(c, token, aid, dest).status_code == 403


def test_redirect_not_followed_and_errors(db, settings, feed_server, hook):
    uid, _, aid = _setup(db, settings, feed_server)
    dest = share.add_destination(db, uid, "x", "discord", DISCORD)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        token = _csrf(c)
        hook.status, hook.headers = 302, {"location": "http://127.0.0.1:1/steal"}
        r = _send(c, token, aid, dest)
        assert not r.json()["ok"] and len(hook.requests) == 1
        hook.status, hook.headers = 404, {}
        r = _send(c, token, aid, dest)
        assert "Webhook が無効" in r.json()["message"]
        assert db.one("SELECT last_status FROM share_destinations WHERE id = ?", (dest,))["last_status"] == "error"


def test_timeout(db, settings, feed_server, monkeypatch):
    def handler(request):
        raise httpx.ReadTimeout("timed out", request=request)
    monkeypatch.setattr(share, "_transport", httpx.MockTransport(handler))
    uid, _, aid = _setup(db, settings, feed_server)
    dest = share.add_destination(db, uid, "x", "discord", DISCORD)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        r = _send(c, _csrf(c), aid, dest)
        assert r.status_code == 504 and "応答しません" in r.json()["message"]


def test_netguard_applied(db, settings, feed_server, hook, monkeypatch):
    """名前解決の結果が内部アドレスなら送らない(allow_private_fetch が false のとき)。"""
    settings = dataclasses.replace(settings, allow_private_fetch=False)
    uid, _, aid = _setup(db, dataclasses.replace(settings, allow_private_fetch=True), feed_server)
    dest = share.add_destination(db, uid, "x", "discord", DISCORD)
    seen = []

    def fake_check(url):
        seen.append(url)
        return "blocked"
    monkeypatch.setattr(netguard, "check_host", fake_check)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        r = _send(c, _csrf(c), aid, dest)
        assert r.status_code == 502 and not r.json()["ok"]
        assert not hook.requests and seen == [DISCORD]


def test_stored_url_revalidated(db, settings, feed_server, hook):
    """データベースの URL が書き換えられていても、決まったホスト以外には送らない。"""
    uid, _, aid = _setup(db, settings, feed_server)
    dest = share.add_destination(db, uid, "x", "discord", DISCORD)
    db.execute("UPDATE share_destinations SET webhook_url = ? WHERE id = ?", ("https://evil.example/api/webhooks/1/2", dest))
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        r = _send(c, _csrf(c), aid, dest)
        assert r.status_code == 400 and not hook.requests


def test_destination_limit(db, settings):
    uid = make_user(db)
    for i in range(share.MAX_DESTINATIONS):
        share.add_destination(db, uid, f"d{i}", "discord", DISCORD[:-4] + f"{i:04d}")
    with pytest.raises(ValueError):
        share.add_destination(db, uid, "over", "discord", DISCORD)
    with pytest.raises(ValueError):
        share.add_destination(db, uid, "", "discord", DISCORD)
    with pytest.raises(ValueError):
        share.add_destination(db, uid, "x" * 41, "discord", DISCORD)


def test_log_purged(db, settings):
    uid = make_user(db)
    db.execute("INSERT INTO share_log(user_id, destination_id, article_id, at) VALUES (?,?,?,?)",
               (uid, 1, 1, "2020-01-01T00:00:00+00:00"))
    share.purge_log(db)
    assert db.one("SELECT COUNT(*) AS n FROM share_log")["n"] == 0
