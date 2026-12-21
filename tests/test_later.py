"""「あとで読む」(気になる記事を入れておき、あとでまとめて読む)のテスト。"""
import asyncio
import re
from urllib.parse import unquote

from fastapi.testclient import TestClient

from newsreader import fetcher, jobs, opml
from newsreader.app import create_app

from .conftest import make_user, opml_for
from .test_flow import _csrf, _login


def _setup(db, settings, feed_server):
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    ids = {r["title"]: r["id"] for r in db.query("SELECT id, title FROM articles WHERE is_ad = 0")}
    return uid, ids


def _save(c, token, aid, **kw):
    r = c.post(f"/api/articles/{aid}/state", json=kw or {"starred": True}, headers={"X-CSRF-Token": token})
    assert r.status_code == 200, r.text
    return r.json()


def _set_saved_at(db, uid, order):
    """入れた時刻を 1 分ずつずらす(order の先頭がいちばん新しい)。"""
    for i, aid in enumerate(order):
        db.execute("UPDATE user_articles SET starred_at = ? WHERE user_id = ? AND article_id = ?",
                   (f"2026-12-18T00:{59 - i:02d}:00+00:00", uid, aid))


def _list_ids(html):
    return [int(x) for x in re.findall(r'<article class="row[^"]*" data-id="(\d+)"', html)]


def test_save_and_read_later_in_order(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    ev = ids["新型EV「サンプルカーX」発表、航続距離600km"]
    rtx = ids["RTX 5090 レビュー:4K ゲーミング性能を検証"]
    food = ids["料理レシピ特集:冬の鍋料理10選"]
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c)
        assert "あとで読む" in c.get("/").text  # サイドバー
        # CSRF なしは拒否
        assert c.post(f"/api/articles/{ev}/state", json={"starred": True}).status_code == 403
        for aid in (food, ev, rtx):
            st = _save(c, token, aid)
        assert st["starred"] and not st["later_done"] and st["later_count"] == 3
        _set_saved_at(db, uid, [rtx, ev, food])  # rtx を最後に入れた

        page = c.get("/?view=later").text
        assert _list_ids(page) == [rtx, ev, food]  # 新しく入れた順
        assert 'data-scroll-read="0"' in page  # あとで読むではスクロールで既読にしない
        assert "すべて既読にする" not in page and "js-later-done" in page
        assert re.search(r'data-later class="active">.*?<span class="count">3</span>', page, re.S)
        # 以前の「スター」の URL でも開ける
        assert _list_ids(c.get("/?view=starred").text) == [rtx, ev, food]

        # 一覧で既読になっても(スクロールでの既読・すべて既読にする)残り、薄く表示しない
        c.post("/api/mark-read", json={"ids": [ev]}, headers={"X-CSRF-Token": token})
        home = c.get("/?view=all").text
        upto = int(re.search(r'name="upto" value="(\d+)"', home).group(1))
        c.post("/mark-all-read", data={"csrf": token, "view": "all", "upto": upto, "next": "/"})
        assert db.one("SELECT COUNT(*) AS n FROM user_articles WHERE user_id = ? AND read_at IS NULL "
                      "AND article_id IN (?,?,?)", (uid, rtx, ev, food))["n"] == 0
        page = c.get("/?view=later").text
        assert _list_ids(page) == [rtx, ev, food]
        assert "is-read" not in page

        # 記事画面: 位置と「読み終えて次へ」
        art = c.get(f"/a/{rtx}").text
        assert "あとで読む <b>1</b> / 3" in art and f'href="/a/{ev}">読まずに次へ' in art
        assert "読み終えて次へ" in art
        # CSRF なしは拒否
        assert c.post(f"/later/{rtx}/done", data={}, follow_redirects=False).status_code == 403
        r = c.post(f"/later/{rtx}/done", data={"csrf": token}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == f"/a/{ev}"
        art = c.get(f"/a/{ev}").text
        assert "あとで読む <b>1</b> / 2" in art  # 読み終えた記事は列から外れる
        r = c.post(f"/later/{ev}/done", data={"csrf": token}, follow_redirects=False)
        assert r.headers["location"] == f"/a/{food}"
        art = c.get(f"/a/{food}").text
        assert "あとで読む <b>1</b> / 1" in art and "読まずに次へ" not in art
        assert ">読み終えた</button>" in art
        r = c.post(f"/later/{food}/done", data={"csrf": token}, follow_redirects=False)
        assert r.headers["location"].startswith("/?view=later&msg=")
        assert "すべて読み終えました" in unquote(r.headers["location"])

        page = c.get("/?view=later").text
        assert _list_ids(page) == [] and "これから読む記事はありません" in page
        assert not re.search(r'data-later[^>]*>.*?<span class="count">', page.split("</a>", 3)[2], re.S)
        done = c.get("/?view=later_done").text
        assert set(_list_ids(done)) == {rtx, ev, food} and "読み終えた 3" in done
        # 読み終えた記事の記事画面には、まとめ読みの案内を出さない
        assert "later-bar" not in c.get(f"/a/{rtx}").text


def test_done_toggle_unsave_and_resave(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    ev = ids["新型EV「サンプルカーX」発表、航続距離600km"]
    rtx = ids["RTX 5090 レビュー:4K ゲーミング性能を検証"]
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c)
        _save(c, token, ev)
        _save(c, token, rtx)
        # 一覧の ✓ で読み終えた記事へ / 押し直してこれから読むへ戻す
        st = _save(c, token, ev, later_done=True)
        assert st["later_done"] and st["starred"] and st["later_count"] == 1
        assert _list_ids(c.get("/?view=later").text) == [rtx]
        assert _list_ids(c.get("/?view=later_done").text) == [ev]
        st = _save(c, token, ev, later_done=False)
        assert not st["later_done"] and st["later_count"] == 2
        # 外すと、どちらの一覧からも消える
        st = _save(c, token, ev, later_done=True)
        st = _save(c, token, ev, starred=False)
        assert not st["starred"] and not st["later_done"] and st["later_count"] == 1
        assert ev not in _list_ids(c.get("/?view=later").text) + _list_ids(c.get("/?view=later_done").text)
        row = db.one("SELECT starred_at, later_done_at FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, ev))
        assert row["starred_at"] is None and row["later_done_at"] is None
        # 入っていない記事は読み終えにできない
        assert not _save(c, token, ev, later_done=True)["later_done"]
        r = c.post(f"/later/{ev}/done", data={"csrf": token}, follow_redirects=False)
        assert "入っていません" in unquote(r.headers["location"])
        # 入れ直すと、これから読むの先頭に戻る
        _set_saved_at(db, uid, [rtx])
        _save(c, token, ev)
        assert _list_ids(c.get("/?view=later").text) == [ev, rtx]
        # すでに入っている記事を入れ直しても、順番は変わらない
        _save(c, token, rtx)
        assert _list_ids(c.get("/?view=later").text) == [ev, rtx]


def test_later_is_per_user_and_kept_on_purge(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    ev = ids["新型EV「サンプルカーX」発表、航続距離600km"]
    taro = make_user(db, "taro", admin=False)
    opml.import_opml(db, taro, opml_for(feed_server))
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        _save(c, _csrf(c), ev)
    with TestClient(app) as t:
        _login(t, "taro")
        assert _list_ids(t.get("/?view=later").text) == []
        token = _csrf(t)
        assert t.post(f"/later/{ev}/done", data={"csrf": token}, follow_redirects=False).status_code == 303
    row = db.one("SELECT later_done_at FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, ev))
    assert row["later_done_at"] is None  # 他の人の操作では変わらない
    # 保持期間を過ぎても、あとで読むに入れた記事は消さない
    db.execute("UPDATE articles SET published_at = '2000-01-01T00:00:00+00:00'")
    fetcher.purge_old(db, 30)
    assert [r["id"] for r in db.query("SELECT id FROM articles")] == [ev]


def test_migration_fills_saved_at_for_old_stars(tmp_path):
    import sqlite3
    from newsreader.db import Database
    path = tmp_path / "old.db"
    Database(path)
    conn = sqlite3.connect(path)
    # 以前の版の user_articles(starred_at / later_done_at が無い)を再現する
    conn.executescript("""
        DROP TABLE user_articles;
        CREATE TABLE user_articles (user_id INTEGER NOT NULL, article_id INTEGER NOT NULL, ai_score REAL, ai_reason TEXT,
            ai_scored_at TEXT, local_score REAL, score REAL, read_at TEXT, starred INTEGER NOT NULL DEFAULT 0,
            feedback INTEGER NOT NULL DEFAULT 0, hidden INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (user_id, article_id));
        INSERT INTO user_articles(user_id, article_id, starred) VALUES (1, 1, 1), (1, 2, 0);
    """)
    conn.commit()
    conn.close()
    db = Database(path)
    rows = {r["article_id"]: r for r in db.query("SELECT * FROM user_articles")}
    assert rows[1]["starred_at"] and rows[1]["later_done_at"] is None
    assert rows[2]["starred_at"] is None
    Database(path)  # 2 回目は何もしない


def test_export_and_clear_later(db, settings, feed_server):
    """あとで読むの URL 一覧を書き出し、一覧ごとにまとめて削除する。"""
    uid, ids = _setup(db, settings, feed_server)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c)
        aids = sorted(ids.values())[:3]
        for aid in aids:
            _save(c, token, aid)
        _set_saved_at(db, uid, aids)
        _save(c, token, aids[2], later_done=True)
        urls = {r["id"]: r["url"] for r in db.query("SELECT id, url FROM articles")}

        page = c.get("/?view=later").text
        assert "/later/export?view=later" in page and "すべて削除(2 件)" in page
        assert "すべて削除" not in c.get("/").text

        # 書き出し: 1 行 1 URL、一覧と同じ順(新しく入れた順)
        r = c.get("/later/export?view=later")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
        assert re.match(r'attachment; filename="kiji-later-\d{8}\.txt"', r.headers["content-disposition"])
        assert r.text == f"{urls[aids[0]]}\n{urls[aids[1]]}\n"
        r = c.get("/later/export?view=later_done")
        assert 'kiji-later-done-' in r.headers["content-disposition"] and r.text == f"{urls[aids[2]]}\n"
        assert c.get("/later/export?view=all").status_code == 400

        # 一括削除: CSRF が必要。画面を表示した時刻より後に入れた記事は残す
        upto = re.search(r'name="upto" value="([^"]+)"', page).group(1)
        assert c.post("/later/clear", data={"view": "later", "upto": upto},
                      follow_redirects=False).status_code == 403
        extra = sorted(ids.values())[3]
        _save(c, token, extra)
        db.execute("UPDATE user_articles SET starred_at = '2999-01-01T00:00:00+00:00' WHERE user_id = ? AND article_id = ?",
                   (uid, extra))
        r = c.post("/later/clear", data={"view": "later", "upto": upto, "csrf": token}, follow_redirects=False)
        assert r.status_code == 303 and "2 件" in unquote(r.headers["location"])
        assert _list_ids(c.get("/?view=later").text) == [extra]
        # 読み終えた一覧は別に残り、記事そのものと既読などの記録は消えない
        assert _list_ids(c.get("/?view=later_done").text) == [aids[2]]
        row = db.one("SELECT starred, starred_at FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, aids[0]))
        assert row["starred"] == 0 and row["starred_at"] is None
        assert db.one("SELECT 1 FROM articles WHERE id = ?", (aids[0],))
        r = c.post("/later/clear", data={"view": "later_done", "upto": upto, "csrf": token}, follow_redirects=False)
        assert "1 件" in unquote(r.headers["location"])
        assert _list_ids(c.get("/?view=later_done").text) == []
        assert c.get("/later/export?view=later_done").text == ""
