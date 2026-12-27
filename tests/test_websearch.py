"""Web 検索でおすすめ記事を集める機能(Claude API は偽物に差し替えて試す)。"""
import asyncio
import dataclasses
import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from newsreader import jobs, opml, websearch
from newsreader.app import create_app
from newsreader.db import Database, now_iso

from .conftest import give_key, make_user, opml_for
from .test_flow import _csrf, _login

A = "https://news.example.org/2026/12/gpu-launch"
B = "https://blog.example.net/ev-battery-study"


def _usage(n):
    return SimpleNamespace(server_tool_use=SimpleNamespace(web_search_requests=n))


def _results(*urls):
    return SimpleNamespace(
        type="web_search_tool_result", tool_use_id="srvtoolu_1",
        content=[SimpleNamespace(type="web_search_result", url=u, title=f"title of {u}", page_age="2 days ago",
                                 encrypted_content="x") for u in urls])


class _FakeMessages:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        return self.responses.pop(0)


def _fake(responses):
    m = _FakeMessages(responses)
    return SimpleNamespace(messages=m, beta=SimpleNamespace(messages=m)), m


def _standard_responses(feed_article_url):
    paused = SimpleNamespace(
        stop_reason="pause_turn", usage=_usage(2),
        content=[SimpleNamespace(type="server_tool_use", id="srvtoolu_1", name="web_search", input={"query": "GPU"}),
                 _results(A, B, feed_article_url)])
    picks = [
        {"url": A + "?utm_source=x", "title": "New GPU launched", "title_ja": "新しい GPU が発売", "source": "Example News",
         "summary": "架空の新型 GPU の発表", "reason": "関心の高い GPU の新製品"},
        {"url": "https://made-up.example.com/fake", "title": "作り話", "reason": "検索結果に無い URL"},
        {"url": feed_article_url, "title": "購読フィードの記事", "reason": "購読済み"},
        {"url": "javascript:alert(1)", "title": "x", "reason": "x"},
        {"url": B, "title": "EV 電池の研究", "reason": "電気自動車の新技術"},
    ]
    done = SimpleNamespace(
        stop_reason="tool_use", usage=_usage(1),
        content=[_results(B),
                 SimpleNamespace(type="tool_use", id="toolu_1", name="submit_picks", input={"picks": picks})])
    return [paused, done]


def _setup(db, settings, feed_server, **user_cols):
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, dataclasses.replace(settings, ai_enabled=False), force=True))
    if user_cols:
        sets = ", ".join(f"{k} = ?" for k in user_cols)
        db.execute(f"UPDATE users SET {sets} WHERE id = ?", (*user_cols.values(), uid))
    return uid


def _on(settings, **kw):
    return dataclasses.replace(settings, ai_enabled=True, anthropic_model="claude-opus-5-5",
                               web_search_model="claude-opus-5-5", has_anthropic_key=True, **kw)


def _user(db, uid):
    return db.one("SELECT * FROM users WHERE id = ?", (uid,))


@pytest.fixture
def inline(monkeypatch):
    """裏のスレッドを使わず、その場で実行する。"""
    monkeypatch.setattr(websearch, "_spawn", lambda target, *args: target(*args))


def test_search_keeps_only_urls_from_search_results(db, settings, feed_server, inline):
    s = _on(settings)
    uid = _setup(db, s, feed_server, web_search=1)
    feed_url = db.one("SELECT url FROM articles LIMIT 1")["url"]
    fake, msgs = _fake(_standard_responses(feed_url))
    assert websearch.maybe_start(db, s, _user(db, uid), client=fake) == "started"

    rows = db.query("SELECT * FROM web_picks WHERE user_id = ? ORDER BY id", (uid,))
    # 検索結果に無い URL・購読フィードの記事・http(s) 以外は採らない。追跡用パラメータは外す
    assert [r["url"] for r in rows] == [A, B]
    assert rows[0]["title_ja"] == "新しい GPU が発売" and rows[0]["source"] == "Example News"
    assert rows[0]["page_age"] == "2 days ago" and rows[1]["source"] == "blog.example.net"
    run = db.one("SELECT * FROM web_search_runs WHERE user_id = ?", (uid,))
    assert run["status"] == "ok" and run["searches"] == 3 and run["found"] == 2 and run["max_uses"] == 3

    # 1 回目: Web 検索ツール(直接呼び出し・回数の上限付き)と提出用のツール。拒否時の切り替えも付ける
    first = msgs.calls[0]
    ws = next(t for t in first["tools"] if t.get("name") == "web_search")
    assert ws == {"type": "web_search_20260318", "name": "web_search", "max_uses": 3, "allowed_callers": ["direct"]}
    assert any(t.get("name") == "submit_picks" for t in first["tools"])
    assert first["model"] == "claude-opus-5-5" and first["fallbacks"] == "default"
    prompt = first["messages"][0]["content"]
    assert "<interest_profile>" in prompt and "<subscribed_sites>" in prompt and "- example.jp" in prompt
    # pause_turn のあとは、応答をそのまま assistant として送り返して続ける(「続けて」などは足さない)
    second = msgs.calls[1]
    assert len(second["messages"]) == 2 and second["messages"][1]["role"] == "assistant"

    # 同じ記事は 2 回目以降に保存しない(次の検索では最近の記事として AI に伝える)
    fake2, msgs2 = _fake(_standard_responses(feed_url))
    assert websearch.maybe_start(db, s, _user(db, uid), force=True, client=fake2) == "started"
    assert db.one("SELECT COUNT(*) AS n FROM web_picks WHERE user_id = ?", (uid,))["n"] == 2
    assert "<recent_web_picks>" in msgs2.calls[0]["messages"][0]["content"]


def test_start_conditions_interval_and_daily_limit(db, settings, feed_server, inline):
    s = _on(settings, web_search_daily_limit=10, web_search_per_run=3, web_search_interval_hours=6)
    uid = _setup(db, s, feed_server)
    feed_url = db.one("SELECT url FROM articles LIMIT 1")["url"]
    # 設定でオフ(既定)、キーなし、サーバーの上限 0 のときは検索しない
    assert websearch.maybe_start(db, s, _user(db, uid)) == "disabled"
    db.execute("UPDATE users SET web_search = 1 WHERE id = ?", (uid,))
    assert websearch.maybe_start(db, settings, _user(db, uid)) == "unavailable"
    assert websearch.maybe_start(db, dataclasses.replace(s, web_search_daily_limit=0), _user(db, uid)) == "unavailable"

    fake, _ = _fake(_standard_responses(feed_url))
    assert websearch.maybe_start(db, s, _user(db, uid), client=fake) == "started"
    # 前回から 6 時間は自動では検索しない
    assert websearch.maybe_start(db, s, _user(db, uid)) == "interval"
    # 利用者の上限 4 回: 3 回使ったので残り 1 回。「今すぐ探す」は間隔を無視するが、回数は残りに合わせる
    db.execute("UPDATE users SET web_search_daily = 4 WHERE id = ?", (uid,))
    one = SimpleNamespace(stop_reason="tool_use", usage=_usage(1),
                          content=[SimpleNamespace(type="tool_use", id="t", name="submit_picks", input={"picks": []})])
    fake2, msgs2 = _fake([one])
    assert websearch.maybe_start(db, s, _user(db, uid), force=True, client=fake2) == "started"
    assert next(t for t in msgs2.calls[0]["tools"] if t.get("name") == "web_search")["max_uses"] == 1
    assert websearch.used_24h(db, uid) == 4
    assert websearch.maybe_start(db, s, _user(db, uid), force=True) == "limit"
    # 利用者の値はサーバーの上限を超えない
    db.execute("UPDATE users SET web_search_daily = 99 WHERE id = ?", (uid,))
    assert websearch.user_daily_limit(s, _user(db, uid)) == 10
    # 24 時間より前の検索は数えない
    db.execute("UPDATE web_search_runs SET started_at = '2000-01-01T00:00:00+00:00'")
    assert websearch.used_24h(db, uid) == 0


def test_failure_is_recorded_and_retried_later(db, settings, feed_server, inline):
    s = _on(settings)
    uid = _setup(db, s, feed_server, web_search=1)

    class Boom:
        def create(self, **kw):
            raise RuntimeError("network down")

    fake = SimpleNamespace(messages=Boom(), beta=SimpleNamespace(messages=Boom()))
    assert websearch.maybe_start(db, s, _user(db, uid), client=fake) == "started"
    run = websearch.last_run(db, uid)
    assert run["status"] == "error" and "RuntimeError" in run["error"] and run["searches"] == 0
    # 失敗したときは 1 時間後に再試行する(設定の間隔 6 時間より短く)
    nxt = websearch.next_allowed_at(db, s, uid)
    assert websearch._parse(run["started_at"]) + websearch.RETRY_AFTER == nxt
    # 拒否されたときも失敗として記録する
    refused = SimpleNamespace(stop_reason="refusal", usage=_usage(0), content=[])
    fake2, _ = _fake([refused])
    assert websearch.maybe_start(db, s, _user(db, uid), force=True, client=fake2) == "started"
    assert websearch.last_run(db, uid)["error"] == "AI が応答を拒否しました"


def test_interrupted_runs_are_closed(db, settings, feed_server):
    s = _on(settings)
    uid = _setup(db, s, feed_server, web_search=1)
    db.execute("INSERT INTO web_search_runs(user_id, started_at, status, max_uses) VALUES (?, ?, 'running', 3)",
               (uid, now_iso()))
    assert websearch.is_running(db, uid)
    assert websearch.maybe_start(db, s, _user(db, uid)) == "running"  # 同じ利用者の検索は同時に 1 つだけ
    websearch.interrupt_all(db)
    assert not websearch.is_running(db, uid)
    assert websearch.last_run(db, uid)["status"] == "error"


def test_home_indicator_section_and_actions(db, settings, feed_server, monkeypatch):
    s = _on(settings)
    uid = _setup(db, s, feed_server)
    feed_url = db.one("SELECT url FROM articles LIMIT 1")["url"]
    started = []
    monkeypatch.setattr(websearch, "_spawn", lambda target, *args: started.append(args))
    give_key(db, s, uid)
    app = create_app(s, db)
    with TestClient(app) as c:
        _login(c)
        assert 'id="web-picks"' not in c.get("/").text  # 既定はオフ
        token = _csrf(c, "/settings")
        settings_page = c.get("/settings").text
        assert 'id="websearch"' in settings_page and "1,000 回あたり 10 ドル" in settings_page
        r = c.post("/settings/web-search", data={"csrf": token, "enabled": "1", "daily": "5"}, follow_redirects=False)
        assert r.status_code == 303
        assert dict(db.one("SELECT web_search, web_search_daily FROM users WHERE id = ?", (uid,))) == \
            {"web_search": 1, "web_search_daily": 5}

        # トップページを開くと裏で検索が始まり、ページはすぐ表示されて「検索中」を出す
        home = c.get("/").text
        assert len(started) == 1
        assert 'data-running="1"' in home and "Web で検索中" in home
        assert c.get("/api/web-picks/status").json() == {"running": True}
        # フォルダの画面では検索しない。検索中にトップを開き直しても重ねて検索しない
        c.get("/?folder=car")
        c.get("/")
        assert len(started) == 1

        # 裏の検索が終わると、欄だけを差し替えられる
        db_, s_, uid_, run_id, max_uses, _ = started[0]
        fake, _ = _fake(_standard_responses(feed_url))
        websearch.run(db_, s_, uid_, run_id, max_uses, client=fake)
        assert c.get("/api/web-picks/status").json() == {"running": False}
        section = c.get("/web-picks/section").text
        assert 'data-running="0"' in section and "新しい GPU が発売" in section and "New GPU launched" in section
        assert f'href="{A}"' in section and 'rel="noopener noreferrer"' in section and "badge web" in section
        assert "data-id=" not in section  # スクロールで既読・キー操作の対象(購読記事)と混ぜない
        assert "24 時間で 3/5 回" in section
        home = c.get("/").text
        assert "新しい GPU が発売" in home and len(started) == 1  # 間隔内なので再検索しない

        # 開いた記事は薄く、× で表示しない。他人の記事は操作できない
        pid = db.one("SELECT id FROM web_picks WHERE url = ?", (A,))["id"]
        h = {"X-CSRF-Token": token}
        assert c.post(f"/api/web-picks/{pid}/open", headers=h).json() == {"ok": True}
        assert re.search(rf'class="wpick is-read" data-wid="{pid}"', c.get("/web-picks/section").text)
        assert c.post(f"/api/web-picks/{pid}/dismiss", headers=h).status_code == 200
        assert "新しい GPU が発売" not in c.get("/web-picks/section").text
        assert c.post(f"/api/web-picks/{pid}/dismiss").status_code == 403  # CSRF
        assert c.post(f"/api/web-picks/{pid}/delete", headers=h).status_code == 404
        other = make_user(db, "suzuki", admin=False)
        db.execute("INSERT INTO web_picks(user_id, url, url_key, title, found_at) VALUES (?,?,?,?,?)",
                   (other, B, "x", "他人の記事", now_iso()))
        oid = db.one("SELECT id FROM web_picks WHERE user_id = ?", (other,))["id"]
        assert c.post(f"/api/web-picks/{oid}/open", headers=h).status_code == 404

        # 「今すぐ探す」は間隔を待たずに始める(上限内)
        r = c.post("/web-picks/search", data={"csrf": token}, follow_redirects=False)
        assert r.status_code == 303 and len(started) == 2


def test_disabled_without_api_key(db, settings, feed_server):
    uid = _setup(db, settings, feed_server, web_search=1)
    app = create_app(settings, db)  # ai_enabled=False(キーなし)
    with TestClient(app) as c:
        _login(c)
        assert 'id="web-picks"' not in c.get("/").text
        assert c.get("/web-picks/section").text == ""
        page = c.get("/settings").text
        assert "この機能は使えません" in page
        assert db.one("SELECT COUNT(*) AS n FROM web_search_runs")["n"] == 0
    assert uid


def test_migration_adds_web_search_columns(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL DEFAULT '',
                    password_hash TEXT NOT NULL, is_admin INTEGER NOT NULL DEFAULT 0, is_active INTEGER NOT NULL DEFAULT 1,
                    must_change_password INTEGER NOT NULL DEFAULT 0, interest_profile TEXT NOT NULL DEFAULT '',
                    profile_updated_at TEXT, created_at TEXT NOT NULL)""")
    conn.execute("INSERT INTO users(username, password_hash, created_at) VALUES ('a', 'x', '2026-01-01')")
    conn.commit()
    conn.close()
    db = Database(path)
    row = db.one("SELECT web_search, web_search_daily FROM users")
    assert row["web_search"] == 0 and row["web_search_daily"] is None
