"""オフラインで読む(PWA 化)のテスト: Service Worker の配信、ログアウト時の消去、保存対象の API。"""
import asyncio
import dataclasses

import pytest
from fastapi.testclient import TestClient

from newsreader import jobs, opml
from newsreader.app import OFFLINE_LIMIT, create_app
from newsreader.db import now_iso

from .conftest import make_user, opml_for
from .test_flow import _csrf, _login


def test_service_worker_at_root(db, settings):
    with TestClient(create_app(settings, db)) as c:
        r = c.get("/sw.js")  # ログインしていなくても取得できる(ブラウザが登録・更新のために取りにくる)
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/javascript")
        assert r.headers["service-worker-allowed"] == "/"
        assert r.headers["cache-control"] == "no-cache"
        assert "addEventListener(\"fetch\"" in r.text
        assert c.get("/static/offline.js").status_code == 200


@pytest.mark.parametrize("strip", [True, False], ids=["prefix-stripped", "prefix-kept"])
def test_service_worker_under_sub_path(db, settings, strip):
    make_user(db)
    app = create_app(dataclasses.replace(settings, root_path="/kiji"), db)
    with TestClient(app) as c:
        r = c.get("/sw.js" if strip else "/kiji/sw.js")
        assert r.status_code == 200
        assert r.headers["service-worker-allowed"] == "/kiji/"
        assert r.headers["content-type"].startswith("text/javascript")
        c.post("/kiji/login", data={"username": "sato", "password": "correct-horse-1", "next": "/"})
        html = c.get("/kiji/?view=later").text
        assert 'src="/kiji/static/offline.js' in html
        assert '<meta name="kiji-root" content="/kiji">' in html


def test_logout_does_not_send_clear_site_data(db, settings):
    uid = make_user(db)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        r = c.get("/")
        # 保存したページを利用者ごとに分けるための目印
        assert r.headers["x-kiji-user"] == str(uid)
        assert f'<meta name="kiji-user" content="{uid}">' in r.text
        token = _csrf(c)
        r = c.post("/logout", data={"csrf": token}, follow_redirects=False)
        assert r.status_code == 303
        # 保存した記事はページ側(offline.js)と Service Worker が消す。Clear-Site-Data: "cache" は
        # Service Worker のキャッシュを消さず、同じオリジンの別のアプリの HTTP キャッシュまで消すので送らない
        assert "clear-site-data" not in r.headers
        # ログイン画面(未ログイン)には利用者の目印を付けない
        r = c.get("/login")
        assert "x-kiji-user" not in r.headers and 'name="kiji-user"' not in r.text
        # CSRF なしのログアウトは拒否する
        _login(c)
        r = c.post("/logout", data={}, follow_redirects=False)
        assert r.status_code == 403 and "clear-site-data" not in r.headers


def _setup(db, settings, feed_server):
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    ids = [r["id"] for r in db.query("SELECT id FROM articles WHERE is_ad = 0 ORDER BY id")]
    return uid, ids


def test_offline_later_api(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    other = make_user(db, "suzuki", admin=False)
    with TestClient(create_app(settings, db)) as c:
        assert c.get("/api/offline/later", follow_redirects=False).status_code == 401  # 未ログイン(/api/ は 401)
        _login(c)
        token = _csrf(c)
        for aid in ids[:3]:
            c.post(f"/api/articles/{aid}/state", json={"starred": True}, headers={"X-CSRF-Token": token})
        for i, aid in enumerate(ids[:3]):  # ids[0] がいちばん新しく入れた記事
            db.execute("UPDATE user_articles SET starred_at = ? WHERE user_id = ? AND article_id = ?",
                       (f"2026-12-18T00:{59 - i:02d}:00+00:00", uid, aid))
        # 読み終えた記事は対象外
        c.post(f"/api/articles/{ids[2]}/state", json={"later_done": True}, headers={"X-CSRF-Token": token})
        r = c.get("/api/offline/later")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        data = r.json()
        assert data["limit"] == OFFLINE_LIMIT and data["total"] == 2
        assert [i["id"] for i in data["items"]] == ids[:2]
        assert all(isinstance(i["needs_full"], bool) for i in data["items"])
        # 「この端末に保存」の画面部品
        page = c.get("/?view=later").text
        assert "offline-tools" in page and "js-offline-save" in page
        assert "offline-tools" not in c.get("/?view=later_done").text

    # 別の利用者には自分の「あとで読む」だけ
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, created_at) SELECT ?, feed_id, folder, ? "
               "FROM subscriptions WHERE user_id = ?", (other, now_iso(), uid))
    with TestClient(create_app(settings, db)) as c2:
        _login(c2, "suzuki")
        assert c2.get("/api/offline/later").json()["items"] == []


def test_offline_later_api_limit(db, settings, feed_server, monkeypatch):
    uid, ids = _setup(db, settings, feed_server)
    monkeypatch.setattr("newsreader.app.OFFLINE_LIMIT", 2)
    for i, aid in enumerate(ids[:4]):
        db.execute("""INSERT INTO user_articles(user_id, article_id, starred, starred_at) VALUES (?,?,1,?)
                      ON CONFLICT(user_id, article_id) DO UPDATE SET starred = 1, starred_at = excluded.starred_at""",
                   (uid, aid, f"2026-12-18T00:{59 - i:02d}:00+00:00"))
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        data = c.get("/api/offline/later").json()
        assert data["total"] == 4 and data["limit"] == 2
        assert [i["id"] for i in data["items"]] == ids[:2]


def test_offline_download_does_not_mark_read(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    aid = ids[0]
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        r = c.get(f"/a/{aid}", headers={"X-Kiji-Offline": "1"})
        assert r.status_code == 200 and r.headers["x-kiji-user"] == str(uid)
        row = db.one("SELECT read_at FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, aid))
        assert row is None or row["read_at"] is None
        c.get(f"/a/{aid}")  # ふつうに開けば既読
        assert db.one("SELECT read_at FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, aid))["read_at"]
