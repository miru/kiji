"""ユーザー名の確認、未ログイン時の API の応答、裏の処理の参照、古い記録の削除。"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from newsreader import auth, jobs, translate
from newsreader import __main__ as cli
from newsreader.app import _finish_background_task, create_app, is_api_path
from newsreader.db import now_iso

from .conftest import make_user


def _login(client, username="sato", password="correct-horse-1"):
    r = client.post("/login", data={"username": username, "password": password, "next": "/"}, follow_redirects=False)
    assert r.status_code == 303, r.text


def _csrf(client, path):
    return re.search(r'name="csrf-token" content="([^"]+)"', client.get(path).text).group(1)


def _iso(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).replace(microsecond=0).isoformat()


# --- ユーザー名 -----------------------------------------------------------------

@pytest.mark.parametrize("name", ["taro", "Taro.K-1_x", "a", "x" * 40])
def test_validate_username_accepts_ascii(name):
    assert auth.validate_username(name) is None


@pytest.mark.parametrize("name", ["", "山田", "たろう", "ｔａｒｏ", "taro²", "ta ro", "taro/x", "x" * 41, "tarō"])
def test_validate_username_rejects_others(name):
    assert auth.validate_username(name) == auth.USERNAME_RULE


def test_admin_cannot_issue_non_ascii_username(db, settings):
    make_user(db)
    app = create_app(settings, db)
    with TestClient(app) as admin:
        _login(admin)
        token = _csrf(admin, "/admin")
        # 画面の入力欄の pattern を通さずに送っても、サーバー側で断る
        r = admin.post("/admin/users/create", data={"username": "山田", "csrf": token}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/admin?error=")
        assert db.one("SELECT 1 FROM users WHERE username = '山田'") is None
        r = admin.post("/admin/users/create", data={"username": "yamada.t", "password": "correct-horse-1", "csrf": token})
        assert r.status_code == 200 and db.one("SELECT 1 FROM users WHERE username = 'yamada.t'")


def test_cli_create_and_rename_check_username(db, settings, monkeypatch):
    monkeypatch.setattr(cli, "settings", settings)
    make_user(db)
    with pytest.raises(SystemExit):
        cli.main(["create-user", "山田"])
    assert db.one("SELECT 1 FROM users WHERE username = '山田'") is None
    with pytest.raises(SystemExit):
        cli.main(["rename-user", "sato", "佐藤"])
    assert db.one("SELECT 1 FROM users WHERE username = 'sato'")


def test_existing_non_ascii_user_can_still_log_in(db, settings):
    # 以前の版で作った日本語のユーザー名は、そのままログインできる
    make_user(db, username="山田", admin=False)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c, "山田")
        assert c.get("/").status_code == 200


# --- 未ログイン時の API ------------------------------------------------------

def test_is_api_path():
    assert is_api_path("/api/mark-read") and is_api_path("/web-picks/section")
    assert not is_api_path("/") and not is_api_path("/settings") and not is_api_path("/web-picks/search")


def test_api_returns_401_when_logged_out(db, settings):
    app = create_app(settings, db)
    with TestClient(app) as c:
        r = c.post("/api/mark-read", json={"ids": [1]}, follow_redirects=False)
        assert r.status_code == 401 and "ログイン" in r.json()["detail"]
        assert c.get("/api/web-picks/status", follow_redirects=False).status_code == 401
        # JS が欄を差し替える HTML もログイン画面を返さない
        assert c.get("/web-picks/section", follow_redirects=False).status_code == 401
        # 画面は従来どおりログイン画面へ
        r = c.get("/settings", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login?next=/settings"


def test_api_returns_403_when_password_change_required(db, settings):
    make_user(db, must_change=True)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        assert c.get("/api/web-picks/status", follow_redirects=False).status_code == 403
        assert c.get("/", follow_redirects=False).headers["location"] == "/password"


def test_api_401_under_sub_path(db, settings):
    import dataclasses
    s = dataclasses.replace(settings, root_path="/kiji")
    app = create_app(s, db)
    with TestClient(app) as c:
        assert c.get("/kiji/api/web-picks/status", follow_redirects=False).status_code == 401
        assert c.get("/api/web-picks/status", follow_redirects=False).status_code == 401


# --- 裏の処理の参照 ----------------------------------------------------------

def test_background_tasks_are_held_until_done(caplog):
    async def main():
        tasks: set = set()

        async def ok():
            await asyncio.sleep(0)

        async def bad():
            raise RuntimeError("boom")

        for coro in (ok(), bad()):
            t = asyncio.create_task(coro)
            tasks.add(t)
            t.add_done_callback(_finish_background_task(tasks))
        assert len(tasks) == 2
        await asyncio.sleep(0.01)
        return tasks

    with caplog.at_level(logging.ERROR, logger="newsreader.app"):
        tasks = asyncio.run(main())
    assert tasks == set()
    assert any("background task failed" in r.message for r in caplog.records)


def test_add_subscription_keeps_task_reference(db, settings, feed_server, monkeypatch):
    started = []

    async def fake_cycle(db_, settings_, **kw):
        started.append(kw)

    monkeypatch.setattr(jobs, "run_cycle", fake_cycle)
    make_user(db)
    # 追加時にフィードかどうかを確かめに行くので、テスト用のローカルのサーバへの接続を許可する
    settings = dataclasses.replace(settings, allow_private_fetch=True)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c, "/settings")
        r = c.post("/settings/subscriptions/add", data={"url": f"{feed_server}/feeds/security.xml", "csrf": token},
                   follow_redirects=False)
        assert r.status_code == 303
    assert len(started) == 1 and "feed_ids" in started[0]
    assert app.state.background_tasks == set()  # 終わったタスクは手放す


# --- 古い記録の削除 ----------------------------------------------------------

def test_purge_expired_records(db, settings):
    uid = make_user(db)
    with db.connect() as conn:
        conn.execute("INSERT INTO sessions(token, user_id, csrf, created_at, expires_at) VALUES (?,?,?,?,?)",
                     ("old", uid, "c", now_iso(), _iso(-timedelta(minutes=1))))
        conn.execute("INSERT INTO sessions(token, user_id, csrf, created_at, expires_at) VALUES (?,?,?,?,?)",
                     ("live", uid, "c", now_iso(), _iso(timedelta(days=1))))
        conn.execute("INSERT INTO login_failures(username, count, last_at) VALUES (?,?,?)",
                     ("old-user", 5, _iso(-timedelta(days=2))))
        conn.execute("INSERT INTO login_failures(username, count, last_at) VALUES (?,?,?)",
                     ("recent-user", 5, _iso(-timedelta(minutes=5))))
        conn.execute("INSERT INTO translation_log(user_id, article_id, at) VALUES (?,?,?)",
                     (uid, 1, _iso(-timedelta(days=3))))
        conn.execute("INSERT INTO translation_log(user_id, article_id, at) VALUES (?,?,?)",
                     (uid, 2, _iso(-timedelta(hours=1))))

    assert auth.purge_expired(db) == {"sessions": 1, "login_failures": 1}
    assert translate.purge_log(db) == 1
    assert [r["token"] for r in db.query("SELECT token FROM sessions")] == ["live"]
    assert [r["username"] for r in db.query("SELECT username FROM login_failures")] == ["recent-user"]
    # ロック中の利用者はロックされたまま、24 時間の翻訳回数も変わらない
    assert auth.is_locked(db, "recent-user")
    assert translate.used_today(db, uid) == 1


def test_run_cycle_purges_records(db, settings):
    uid = make_user(db)
    with db.connect() as conn:
        conn.execute("INSERT INTO sessions(token, user_id, csrf, created_at, expires_at) VALUES (?,?,?,?,?)",
                     ("old", uid, "c", now_iso(), _iso(-timedelta(days=1))))
    detail = asyncio.run(jobs.run_cycle(db, settings))
    assert detail["expired"] == {"sessions": 1, "login_failures": 0, "translation_log": 0,
                                 "vuln_notified": 0, "mcp_tokens": 0, "oauth": 0}
    assert db.one("SELECT COUNT(*) AS n FROM sessions")["n"] == 0
