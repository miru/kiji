"""最近読んだ記事(既読の履歴)と「すべて既読にする」の取り消しのテスト。"""
import asyncio
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlparse

from fastapi.testclient import TestClient

from newsreader import auth, history, jobs, opml
from newsreader.app import create_app

from .conftest import make_user, opml_for
from .test_flow import _csrf, _login


def _setup(db, settings, feed_server):
    a = make_user(db)
    b = make_user(db, "suzuki", admin=False)
    opml.import_opml(db, a, opml_for(feed_server))
    opml.import_opml(db, b, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    ids = {r["title"]: r["id"] for r in db.query("SELECT id, title FROM articles WHERE is_ad = 0")}
    return a, b, ids


def _list_ids(html):
    return [int(x) for x in re.findall(r'<article class="row[^"]*" data-id="(\d+)"', html)]


def _read_ids(db, uid):
    return {r[0] for r in db.query("SELECT article_id FROM user_articles WHERE user_id = ? AND read_at IS NOT NULL", (uid,))}


def _ts(hours_ago):
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).replace(microsecond=0).isoformat()


def test_history_shows_only_own_reads_newest_first(db, settings, feed_server):
    a, b, ids = _setup(db, settings, feed_server)
    ev = ids["新型EV「サンプルカーX」発表、航続距離600km"]
    rtx = ids["RTX 5090 レビュー:4K ゲーミング性能を検証"]
    food = ids["料理レシピ特集:冬の鍋料理10選"]
    app = create_app(settings, db)
    with TestClient(app) as ca, TestClient(app) as cb:
        _login(ca)
        _login(cb, "suzuki")
        ta = _csrf(ca)
        assert "最近読んだ" in ca.get("/").text  # サイドバー
        assert _list_ids(ca.get("/?view=history").text) == []
        assert "既読にした記事はまだありません" in ca.get("/?view=history").text

        ca.get(f"/a/{ev}")  # 開いた
        r = ca.post("/api/mark-read", json={"ids": [rtx]}, headers={"X-CSRF-Token": ta})  # スクロールで既読
        assert r.status_code == 200
        cb.get(f"/a/{food}")  # 別の利用者が読んだ記事
        db.execute("UPDATE user_articles SET read_at = ? WHERE user_id = ? AND article_id = ?", (_ts(2), a, ev))
        db.execute("UPDATE user_articles SET read_at = ? WHERE user_id = ? AND article_id = ?", (_ts(1), a, rtx))

        page = ca.get("/?view=history").text
        assert _list_ids(page) == [rtx, ev]  # 既読にした順(新しい順)。他人の既読は出ない
        assert food not in _list_ids(page)
        assert "最近読んだ記事" in page and "未読に戻す" in page
        assert 'data-scroll-read="0"' in page  # 履歴ではスクロールで既読にしない
        assert "is-read" not in page  # 薄く表示しない
        assert "/mark-all-read" not in page
        # 開いた記事だけ
        assert _list_ids(ca.get("/?view=history_opened").text) == [ev]
        assert _list_ids(cb.get("/?view=history").text) == [food]
        assert _list_ids(cb.get("/?view=history_opened").text) == [food]

        # 未読に戻す(既存の状態 API)。他人の履歴には影響しない
        r = ca.post(f"/api/articles/{rtx}/state", json={"read": False}, headers={"X-CSRF-Token": ta})
        assert r.status_code == 200 and r.json()["read"] is False
        assert _list_ids(ca.get("/?view=history").text) == [ev]
        assert _list_ids(cb.get("/?view=history").text) == [food]
        # CSRF なしは拒否
        assert ca.post(f"/api/articles/{ev}/state", json={"read": False}).status_code == 403

        # 購読を解除したフィードの記事は(既読でも)出ない
        db.execute("""DELETE FROM subscriptions WHERE user_id = ? AND feed_id IN
                      (SELECT feed_id FROM article_feeds WHERE article_id = ?)""", (a, ev))
        assert ev not in _list_ids(ca.get("/?view=history").text)


def test_history_pagination(db, settings, feed_server, monkeypatch):
    a, _b, ids = _setup(db, settings, feed_server)
    import newsreader.app as appmod
    monkeypatch.setattr(appmod, "PAGE_SIZE", 2)
    order = sorted(ids.values())
    for i, aid in enumerate(order):
        db.execute("INSERT OR REPLACE INTO user_articles(user_id, article_id, read_at) VALUES (?,?,?)", (a, aid, _ts(i + 1)))
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        p1 = c.get("/?view=history").text
        p2 = c.get("/?view=history&page=2").text
        assert _list_ids(p1) == order[:2] and _list_ids(p2) == order[2:4]
        # 「次へ」は、このページの最後の記事の位置から続ける(読んで履歴が増えても、同じ記事を重ねない)
        nxt = re.search(r'href="(/\?view=history&page=2&after=[^"]+)">次へ', p1).group(1)
        assert _list_ids(c.get(nxt).text) == order[2:4]


def test_mark_all_read_undo(db, settings, feed_server):
    a, b, ids = _setup(db, settings, feed_server)
    ev = ids["新型EV「サンプルカーX」発表、航続距離600km"]
    food = ids["料理レシピ特集:冬の鍋料理10選"]
    app = create_app(settings, db)
    with TestClient(app) as ca, TestClient(app) as cb:
        _login(ca)
        _login(cb, "suzuki")
        ta, tb = _csrf(ca), _csrf(cb)
        ca.get(f"/a/{ev}")  # 「すべて既読」より前に読んだ記事
        cb.get(f"/a/{food}")  # 別の利用者の既読
        before_b = _read_ids(db, b)

        home = ca.get("/?view=all").text
        upto = int(re.search(r'name="upto" value="(\d+)"', home).group(1))
        r = ca.post("/mark-all-read", data={"csrf": ta, "view": "all", "upto": upto, "next": "/?view=all"},
                    follow_redirects=False)
        assert r.status_code == 303
        loc = r.headers["location"]
        batch = int(parse_qs(urlparse(loc).query)["undo"][0])
        stored = history._undoable(db, a, batch)["ids"]
        assert ev not in stored and food in stored  # 実際に既読にした記事だけを記録
        assert set(stored) <= _read_ids(db, a)

        page = ca.get(loc).text
        assert "既読にしました" in page and "元に戻す" in page
        assert f'name="batch" value="{batch}"' in page
        assert 'name="next" value="/?view=all"' in page

        # 他人のバッチは表示も取り消しもできない
        # (お知らせの欄そのものは出るよう、cb のセッション用に署名したお知らせを付ける)
        page_b = cb.get(auth.flash_url(tb, f"/?view=all&undo={batch}", msg="他人のバッチ")).text
        assert '<div class="flash">他人のバッチ' in page_b and "元に戻す" not in page_b
        r = cb.post("/mark-all-read/undo", data={"csrf": tb, "batch": batch, "next": "/"}, follow_redirects=False)
        assert "元に戻せません" in unquote(r.headers["location"])
        assert set(stored) <= _read_ids(db, a)
        # CSRF なしは拒否
        assert ca.post("/mark-all-read/undo", data={"batch": batch}).status_code == 403
        assert ca.post("/mark-all-read/undo", data={"csrf": "x", "batch": batch}).status_code == 403
        assert set(stored) <= _read_ids(db, a)

        # 外部への転送はしない
        r = ca.post("/mark-all-read/undo", data={"csrf": ta, "batch": batch, "next": "//evil.example/"},
                    follow_redirects=False)
        assert r.headers["location"].startswith("/?msg=")
        assert f"{len(stored)} 件を未読に戻しました" in unquote(r.headers["location"])
        after = _read_ids(db, a)
        assert not (set(stored) & after)  # バッチの記事は未読に戻る
        assert ev in after  # その前に読んだ記事は既読のまま
        assert _read_ids(db, b) == before_b  # 別の利用者の既読は変わらない

        # 2 回目は取り消せない(表示もしない)
        r = ca.post("/mark-all-read/undo", data={"csrf": ta, "batch": batch}, follow_redirects=False)
        assert "元に戻せません" in unquote(r.headers["location"])
        assert "元に戻す</button>" not in ca.get(loc).text


def test_undo_only_restores_still_read_and_expires(db, settings, feed_server):
    a, _b, ids = _setup(db, settings, feed_server)
    ev = ids["新型EV「サンプルカーX」発表、航続距離600km"]
    rtx = ids["RTX 5090 レビュー:4K ゲーミング性能を検証"]
    for aid in (ev, rtx):
        db.execute("INSERT OR REPLACE INTO user_articles(user_id, article_id, read_at) VALUES (?,?,?)", (a, aid, _ts(0)))
    batch = history.record_batch(db, a, [ev, rtx])
    # 片方は利用者がすでに未読に戻した
    db.execute("UPDATE user_articles SET read_at = NULL WHERE user_id = ? AND article_id = ?", (a, rtx))
    assert history.undo_offer(db, a, batch)["count"] == 1
    assert history.undo_offer(db, a, "abc") is None
    # 24 時間を過ぎたものは取り消せない
    db.execute("UPDATE read_batches SET created_at = ? WHERE id = ?", (_ts(25), batch))
    assert history.undo_offer(db, a, batch) is None
    assert history.undo(db, a, batch) is None
    db.execute("UPDATE read_batches SET created_at = ? WHERE id = ?", (_ts(1), batch))
    assert history.undo(db, a, batch) == 1
    assert history.record_batch(db, a, []) is None


def test_batches_kept_per_user_and_purged(db, settings, feed_server):
    a, b, ids = _setup(db, settings, feed_server)
    aid = next(iter(ids.values()))
    for _ in range(history.KEEP_PER_USER + 5):
        history.record_batch(db, a, [aid])
    history.record_batch(db, b, [aid])
    assert db.one("SELECT COUNT(*) AS n FROM read_batches WHERE user_id = ?", (a,))["n"] == history.KEEP_PER_USER
    assert db.one("SELECT COUNT(*) AS n FROM read_batches WHERE user_id = ?", (b,))["n"] == 1
    old = history.record_batch(db, b, [aid])
    db.execute("UPDATE read_batches SET created_at = ? WHERE id = ?", (_ts(24 * 8), old))
    asyncio.run(jobs.run_cycle(db, settings))  # 定期処理で 7 日より古い記録を消す
    assert db.one("SELECT 1 FROM read_batches WHERE id = ?", (old,)) is None
    assert db.one("SELECT COUNT(*) AS n FROM read_batches WHERE user_id = ?", (b,))["n"] == 1
