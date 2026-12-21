"""読んでいないフィードの整理の提案(feedcleanup.py)と「開いた」記録。"""
import asyncio
import re
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from newsreader import feedcleanup, jobs, opml
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import make_user, opml_for
from .test_flow import _csrf, _login

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _iso(delta: timedelta) -> str:
    return (NOW + delta).isoformat()


def _track_since(db, days_ago: int) -> None:
    db.execute("UPDATE app_settings SET value = ? WHERE key = 'open_tracking_since'", (_iso(-timedelta(days=days_ago)),))


def _feed(db, uid, name, status="ok", last_ok_days=0, last_entry_days=1, sub_days=60, folder="F"):
    fid = db.execute(
        "INSERT INTO feeds(url, title, status, last_success_at, last_entry_at, created_at) VALUES (?,?,?,?,?,?)",
        (f"https://example.jp/{name}.xml", name, status,
         _iso(-timedelta(days=last_ok_days)) if last_ok_days is not None else None,
         _iso(-timedelta(days=last_entry_days)) if last_entry_days is not None else None, now_iso()))
    sid = db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, title, created_at) VALUES (?,?,?,?,?)",
                     (uid, fid, folder, "", _iso(-timedelta(days=sub_days))))
    return fid, sid


def _articles(db, fid, n, days_ago=2, prefix=None, cluster=None):
    ids = []
    for i in range(n):
        key = f"{prefix or fid}-{i}"
        aid = db.execute(
            "INSERT INTO articles(url_key, url, title, published_at, fetched_at, cluster_id) VALUES (?,?,?,?,?,?)",
            (f"https://example.jp/a/{key}", f"https://example.jp/a/{key}", f"記事 {key}",
             _iso(-timedelta(days=days_ago, minutes=i)), now_iso(), cluster))
        db.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)", (aid, fid, key))
        ids.append(aid)
    return ids


def _kinds(db, uid, settings):
    return {c["title"]: c["kind"] for c in feedcleanup.candidates(db, uid, settings.retention_days)}


def test_candidates_rules(db, settings):
    uid = make_user(db)
    _track_since(db, 40)
    _feed(db, uid, "dead", status="dead", last_ok_days=20)
    _feed(db, uid, "err-long", status="error", last_ok_days=20)
    _feed(db, uid, "err-new", status="error", last_ok_days=3)
    _feed(db, uid, "never", status="error", last_ok_days=None, last_entry_days=None, sub_days=30)
    _feed(db, uid, "stale", last_entry_days=120)
    _feed(db, uid, "empty", last_entry_days=None, sub_days=40)
    _feed(db, uid, "empty-new", last_entry_days=None, sub_days=5)
    f_unread, _ = _feed(db, uid, "unread")
    _articles(db, f_unread, 12)
    f_opened, _ = _feed(db, uid, "opened")
    ids = _articles(db, f_opened, 12)
    db.execute("INSERT INTO user_articles(user_id, article_id, read_at, opened_at) VALUES (?,?,?,?)",
               (uid, ids[3], now_iso(), now_iso()))
    f_orig, _ = _feed(db, uid, "orig-opened")
    ids = _articles(db, f_orig, 12, prefix="o")
    db.execute("INSERT INTO user_articles(user_id, article_id, orig_opened_at) VALUES (?,?,?)",
               (uid, ids[0], now_iso()))
    f_star, _ = _feed(db, uid, "starred")
    ids = _articles(db, f_star, 12)
    db.execute("INSERT INTO user_articles(user_id, article_id, starred) VALUES (?,?,1)", (uid, ids[0]))
    f_like, _ = _feed(db, uid, "liked")
    ids = _articles(db, f_like, 12)
    db.execute("INSERT INTO user_articles(user_id, article_id, feedback) VALUES (?,?,1)", (uid, ids[0]))
    f_few, _ = _feed(db, uid, "few")
    _articles(db, f_few, feedcleanup.MIN_ARTICLES - 1)
    f_newsub, _ = _feed(db, uid, "newsub", sub_days=10)
    _articles(db, f_newsub, 12)
    f_old, _ = _feed(db, uid, "old-articles")
    _articles(db, f_old, 12, days_ago=45)  # 期間(30 日)より前の記事は数えない
    # スクロールや「すべて既読」で既読にしただけ(read_at だけ)の記事は、読んだと数えない
    f_scrolled, _ = _feed(db, uid, "scrolled")
    for aid in _articles(db, f_scrolled, 12):
        db.execute("INSERT INTO user_articles(user_id, article_id, read_at) VALUES (?,?,?)", (uid, aid, now_iso()))

    kinds = _kinds(db, uid, settings)
    assert kinds == {"dead": "stopped", "err-long": "stopped", "never": "stopped", "stale": "stale",
                     "empty": "stale", "unread": "unread", "scrolled": "unread"}
    cands = feedcleanup.candidates(db, uid, settings.retention_days)
    assert [c["kind"] for c in cands] == ["stopped"] * 3 + ["stale"] * 2 + ["unread"] * 2  # 並び順
    unread = next(c for c in cands if c["title"] == "unread")
    assert "12 件" in unread["reason"] and unread["detail"] == ""
    assert "一度も取得できていません" in next(c for c in cands if c["title"] == "never")["reason"]
    # 他の利用者には関係しない
    other = make_user(db, "suzuki")
    assert feedcleanup.candidates(db, other, settings.retention_days) == []


def test_unread_waits_for_tracking(db, settings):
    """「開いた」記録を始めてから期間がたつまでは「読んでいない」の候補を出さない。"""
    uid = make_user(db)
    fid, _ = _feed(db, uid, "unread")
    _articles(db, fid, 12)
    _track_since(db, 10)
    assert _kinds(db, uid, settings) == {}
    ready = feedcleanup.unread_ready_at(db, settings.retention_days)
    assert ready.date() == (NOW + timedelta(days=20)).date()
    _track_since(db, 31)
    assert _kinds(db, uid, settings) == {"unread": "unread"}
    # 保持期間が短ければ、期間もそれに合わせる
    assert feedcleanup.window_days(7) == 7


def test_unread_counts_mute_and_duplicates(db, settings):
    uid = make_user(db)
    _track_since(db, 40)
    a, _ = _feed(db, uid, "A")
    b, _ = _feed(db, uid, "B")
    ids_a = _articles(db, a, 12, prefix="a")
    # B の記事は A の記事と同じニュース(cluster_id が同じで、見出しも似ている)。A の記事を開いている
    for i, aid in enumerate(_articles(db, b, 12, prefix="b")):
        db.execute("UPDATE articles SET cluster_id = ?, title = title || ? WHERE id = ?",
                   (ids_a[i], f" 架空電機が第 {i} 世代のプロセッサーを発表", aid))
        db.execute("UPDATE articles SET cluster_id = ?, title = title || ? WHERE id = ?",
                   (ids_a[i], f" 架空電機が第 {i} 世代のプロセッサーを発表", ids_a[i]))
    for aid in ids_a[:3]:
        db.execute("INSERT INTO user_articles(user_id, article_id, opened_at) VALUES (?,?,?)", (uid, aid, now_iso()))
    cands = feedcleanup.candidates(db, uid, settings.retention_days)
    assert [c["title"] for c in cands] == ["B"]
    assert "3 件は、同じニュースを別のフィードの記事で読んでいます" in cands[0]["detail"]
    # ミュート語で隠れた記事は数えない(10 件未満になれば候補にしない)
    db.execute("UPDATE users SET mute_words = 'b-1' WHERE id = ?", (uid,))  # 「記事 b-1」「b-10」「b-11」の 3 件
    assert feedcleanup.candidates(db, uid, settings.retention_days) == []


def test_keep(db, settings):
    uid = make_user(db)
    _, sid = _feed(db, uid, "dead", status="dead", last_ok_days=20)
    assert _kinds(db, uid, settings) == {"dead": "stopped"}
    other = make_user(db, "suzuki")
    assert not feedcleanup.keep(db, other, sid)  # 他人の購読は変えられない
    assert feedcleanup.keep(db, uid, sid)
    assert _kinds(db, uid, settings) == {}
    # 期限を過ぎたらまた出る
    assert _kinds(db, uid, settings) == {} and feedcleanup.candidates(
        db, uid, settings.retention_days, now=NOW + timedelta(days=feedcleanup.KEEP_DAYS + 1))


def test_opened_recording(db, settings, feed_server):
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c)
        ids = [r["id"] for r in db.query("SELECT id FROM articles WHERE is_ad = 0 ORDER BY id")]
        a1, a2, a3, a4 = ids[:4]

        def row(aid):
            return db.one("SELECT read_at, opened_at, orig_opened_at FROM user_articles"
                          " WHERE user_id = ? AND article_id = ?", (uid, aid))

        # 記事画面を開くと、既読と「開いた」の両方
        assert c.get(f"/a/{a1}").status_code == 200
        assert row(a1)["read_at"] and row(a1)["opened_at"]
        # 「この端末に保存」での取得は、どちらも記録しない
        c.get(f"/a/{a2}", headers={"x-kiji-offline": "1"})
        assert row(a2) is None or (row(a2)["read_at"] is None and row(a2)["opened_at"] is None)
        # スクロールでの既読は「開いた」にならない
        r = c.post("/api/mark-read", json={"ids": [a2]}, headers={"X-CSRF-Token": token})
        assert r.status_code == 200 and row(a2)["read_at"] and row(a2)["opened_at"] is None
        # 一覧の「元記事を開く」: orig_opened_at だけ(既読にせず、「最近読んだ」の「開いた記事」にも入れない)
        r = c.post(f"/api/articles/{a3}/opened", json={}, headers={"X-CSRF-Token": token})
        assert r.status_code == 200 and row(a3)["orig_opened_at"]
        assert row(a3)["read_at"] is None and row(a3)["opened_at"] is None
        first = row(a3)["orig_opened_at"]
        c.post(f"/api/articles/{a3}/opened", json={}, headers={"X-CSRF-Token": token})
        assert row(a3)["orig_opened_at"] == first  # 最初に開いた時刻のまま
        # CSRF トークンがなければ拒否、購読していない記事は 404
        assert c.post(f"/api/articles/{a4}/opened", json={}).status_code == 403
        assert row(a4) is None or row(a4)["orig_opened_at"] is None
        assert c.post("/api/articles/999999/opened", json={}, headers={"X-CSRF-Token": token}).status_code == 404
        # 一覧の「元記事を開く」に印が付いている
        assert "js-open-original" in c.get("/?view=all").text
    with TestClient(app) as anon:
        assert anon.post(f"/api/articles/{a4}/opened", json={}).status_code == 401


def test_settings_page_and_keep_route(db, settings):
    uid = make_user(db)
    _, sid = _feed(db, uid, "停止したフィード", status="dead", last_ok_days=20)
    other = make_user(db, "suzuki")
    _, other_sid = _feed(db, other, "other", status="dead", last_ok_days=20)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c, "/settings")
        html = c.get("/settings").text
        assert 'id="cleanup"' in html and "停止したフィード" in html and "取得できない" in html
        assert f'/settings/subscriptions/{sid}/keep' in html
        # 「開いた」記録を始めたばかりなので、判定を始める日を案内する
        assert "それから判定を始めます" in html
        assert c.post(f"/settings/subscriptions/{sid}/keep", data={}, follow_redirects=False).status_code == 403
        assert c.post(f"/settings/subscriptions/{other_sid}/keep", data={"csrf": token},
                      follow_redirects=False).status_code == 404
        r = c.post(f"/settings/subscriptions/{sid}/keep", data={"csrf": token}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].endswith("#cleanup")
        assert "今は候補がありません" in c.get("/settings").text
        # 「整理の候補」から解除したら、そこへ戻る
        db.execute("UPDATE subscriptions SET keep_until = NULL WHERE id = ?", (sid,))
        r = c.post(f"/settings/subscriptions/{sid}/delete", data={"csrf": token, "back": "cleanup"},
                   follow_redirects=False)
        assert r.headers["location"].endswith("#cleanup")
        assert db.one("SELECT 1 FROM subscriptions WHERE id = ?", (sid,)) is None
        assert db.one("SELECT 1 FROM subscriptions WHERE id = ?", (other_sid,)) is not None
        assert re.search(r'id="cleanup"', c.get("/settings").text)
