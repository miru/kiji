"""4 周目の改善: 記事の保存と削除、書き込みの待ち、サムネイルの取り直し、広告リンクの文字。"""
import asyncio
import errno
import io
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import feedparser
import httpx
import pytest

from newsreader import adfilter, db as dbmod, extract, fetcher, jobs, pagefeed, thumbs
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import make_user
from .test_cycle1_isolation import _feed, _sub
from .test_thumbs import FakeNet, _article as _thumb_article, _png, _run

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _parsed(*items):
    xml = "<rss version='2.0'><channel><title>t</title><link>https://ex.example/</link>"
    for guid, when, extra in items:
        date = f"<pubDate>{format_datetime(when)}</pubDate>" if when else ""
        xml += (f"<item><title>記事 {guid}</title><link>https://ex.example/{guid}</link><guid>{guid}</guid>{date}"
                f"<description>{extra}</description></item>")
    return feedparser.parse(io.BytesIO((xml + "</channel></rss>").encode()))


def _age(db, days=61):
    db.execute("UPDATE articles SET published_at = ?", ((NOW - timedelta(days=days)).isoformat(),))


# --- 保持日数を過ぎて消した記事 ---------------------------------------------------------

def test_purged_undated_articles_do_not_come_back(db):
    fid = _feed(db, "undated")
    feed = _parsed(("a", None, "x"), ("b", NOW + timedelta(days=40), "x"))
    assert fetcher.store_entries(db, fid, feed, 60) == 2
    _age(db)
    assert fetcher.purge_old(db, 60) == 2
    for _ in range(2):
        assert fetcher.store_entries(db, fid, feed, 60) == 0
    # 新しく載った記事は、これまでどおり取り込む
    assert fetcher.store_entries(db, fid, _parsed(("a", None, "x"), ("c", None, "x")), 60) == 1


def test_future_dated_article_does_not_come_back_when_its_day_comes(db):
    fid = _feed(db, "future")
    when = NOW + timedelta(days=40)
    fetcher.store_entries(db, fid, _parsed(("a", when, "x")), 60)
    _age(db)
    fetcher.purge_old(db, 60)
    assert fetcher.store_entries(db, fid, _parsed(("a", when, "x")), 60) == 0
    # その日が来て、同じ日時が未来ではなくなった
    db.execute("UPDATE purged_entries SET entry_date = ?", ((NOW - timedelta(days=1)).isoformat(),))
    assert fetcher.store_entries(db, fid, _parsed(("a", NOW - timedelta(days=1), "x")), 60) == 0


def test_republished_article_with_a_new_date_is_taken(db):
    """サイトが日付を新しくして出し直した記事は、消した後でも新着として取り込む(これまでと同じ)。"""
    fid = _feed(db, "redated")
    fetcher.store_entries(db, fid, _parsed(("a", NOW - timedelta(days=59), "x")), 60)
    _age(db)
    fetcher.purge_old(db, 60)
    assert fetcher.store_entries(db, fid, _parsed(("a", NOW - timedelta(hours=1), "x")), 60) == 1


def test_purged_page_items_do_not_come_back(db):
    fid = _feed(db, "page")
    items = [pagefeed.Item(link=f"https://ex.example/p{i}", title=f"お知らせ {i}") for i in range(5)]
    entries = lambda: pagefeed.to_entries(items, "https://ex.example/")
    assert fetcher.store_entries(db, fid, entries(), 60) == 5
    _age(db)
    assert fetcher.purge_old(db, 60) == 5
    assert fetcher.store_entries(db, fid, entries(), 60) == 0


def test_purge_records_are_dropped_when_the_feed_stops_listing_them(db):
    fid = _feed(db, "gone")
    fetcher.store_entries(db, fid, _parsed(("a", None, "x"), ("b", None, "x")), 60)
    _age(db)
    fetcher.purge_old(db, 60)
    old = (NOW - timedelta(days=fetcher.PURGED_KEEP_DAYS + 1)).isoformat()
    db.execute("UPDATE purged_entries SET last_seen_at = ?", (old,))
    # 長く 304(変更なし)が続いた後でも、まだ載っている a の記録は残り、載らなくなった b だけを忘れる
    assert fetcher.store_entries(db, fid, _parsed(("a", None, "x")), 60) == 0
    assert [r["guid"] for r in db.query("SELECT guid FROM purged_entries")] == ["a"]
    db.execute("DELETE FROM feeds WHERE id = ?", (fid,))
    assert db.query("SELECT 1 FROM purged_entries") == []


def test_purge_deletes_in_batches_and_keeps_read_later(db, monkeypatch):
    monkeypatch.setattr(fetcher, "PURGE_BATCH", 7)
    uid, fid = make_user(db), _feed(db, "many")
    _sub(db, uid, fid)
    fetcher.store_entries(db, fid, _parsed(*[(f"g{i}", None, "x") for i in range(30)]), 60)
    keep = db.one("SELECT MIN(id) AS i FROM articles")["i"]
    db.execute("INSERT INTO user_articles(user_id, article_id, starred) VALUES (?,?,1)", (uid, keep))
    _age(db)
    assert fetcher.purge_old(db, 60) == 29
    assert [r["id"] for r in db.query("SELECT id FROM articles")] == [keep]


# --- 書き込みの待ち ------------------------------------------------------------------

def test_entries_are_cleaned_before_the_write_lock(db, monkeypatch):
    """記事の HTML の掃除(大きなフィードでは数秒)の間、ほかの書き込みを待たせない。"""
    fid = _feed(db, "slow")
    real, waits = adfilter.clean_html, []

    def slow(raw, base_url=None):
        def write():
            t = time.monotonic()
            dbmod.Database.execute(db, "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('probe', ?)", (now_iso(),))
            waits.append(time.monotonic() - t)
        th = threading.Thread(target=write)
        th.start()
        th.join(2)
        assert not th.is_alive(), "掃除の間に書き込みのロックを持っている"
        return real(raw, base_url)

    monkeypatch.setattr(adfilter, "clean_html", slow)
    assert fetcher.store_entries(db, fid, _parsed(("a", None, "x"), ("b", None, "y")), 60) == 2
    assert len(waits) == 2


async def _loop_gap(coro):
    """coro の実行中に、イベントループが止まった最長の時間(秒)。"""
    worst, stop = 0.0, False

    async def beat():
        nonlocal worst
        while not stop:
            t = time.monotonic()
            await asyncio.sleep(0.01)
            worst = max(worst, time.monotonic() - t)
    b = asyncio.create_task(beat())
    await asyncio.sleep(0.02)
    result = await coro
    stop = True
    await b
    return worst, result


@pytest.fixture
def held_lock(db):
    """別の処理が 0.8 秒、書き込みのロックを持ったままにする。"""
    started = threading.Event()

    def hold():
        with db.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO app_settings(key, value) VALUES ('hold', '1')")
            started.set()
            time.sleep(0.8)
    th = threading.Thread(target=hold)
    yield lambda: (th.start(), started.wait())
    th.join()


@pytest.mark.parametrize("path, body", [
    ("/api/articles/{id}/state", {"feedback": 1}),
    ("/api/articles/{id}/opened", {}),
    ("/api/mark-read", {"ids": [1]}),
])
def test_waiting_for_the_lock_does_not_stop_other_requests(db, settings, held_lock, path, body):
    uid, fid = make_user(db), _feed(db, "f")
    _sub(db, uid, fid)
    fetcher.store_entries(db, fid, _parsed(("a", None, "x")), 60)
    aid = db.one("SELECT id FROM articles")["id"]
    app = create_app(settings, db)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
            await c.post("/login", data={"username": "sato", "password": "correct-horse-1"})
            token = db.one("SELECT csrf FROM sessions")["csrf"]
            held_lock()
            return await _loop_gap(c.post(path.format(id=aid), json=body, headers={"X-CSRF-Token": token}))
    gap, r = asyncio.run(go())
    assert r.status_code == 200
    assert gap < 0.4, f"{path}: イベントループが {gap:.2f} 秒止まった"


def test_recording_a_thumbnail_or_full_text_does_not_stop_the_loop(db, settings, held_lock):
    aid = _thumb_article(db, image="https://cdn.example.org/none.png")

    async def go():
        held_lock()
        return await _loop_gap(asyncio.gather(
            thumbs.ensure(db, settings, aid, fetch=FakeNet({})),
            extract._fetch(db, aid, "http://127.0.0.1:9/x", settings)))
    gap, _ = asyncio.run(go())
    assert gap < 0.4


# --- サムネイル: この端末の都合の失敗は、後で取り直す ---------------------------------------

def _state(db, aid):
    return db.one("SELECT thumb_state FROM articles WHERE id = ?", (aid,))["thumb_state"]


@pytest.mark.parametrize("broken", ["disk", "spawn", "timeout"])
def test_local_trouble_is_retried_later(db, settings, monkeypatch, broken):
    url = "https://cdn.example.org/a.png"
    aid = _thumb_article(db, image=url)
    net = lambda: FakeNet({url: _png()})
    with monkeypatch.context() as m:
        if broken == "disk":
            def full(*a):
                raise OSError(errno.ENOSPC, "no space")
            m.setattr(thumbs, "_write", full)
        elif broken == "spawn":
            async def nope(*a, **k):
                raise OSError(errno.EAGAIN, "cannot fork")
            m.setattr(thumbs.asyncio, "create_subprocess_exec", nope)
        else:
            m.setattr(thumbs, "SHRINK_TIMEOUT", 0.0)
        assert _run(thumbs.ensure(db, settings, aid, fetch=net())) is None
    assert _state(db, aid) == "failed"
    db.execute("UPDATE articles SET thumb_at = ?", ((NOW - timedelta(days=1)).isoformat(),))
    assert _run(thumbs.ensure(db, settings, aid, fetch=net()))
    assert _state(db, aid) == "ok"


# --- 広告リンクの中の文字 --------------------------------------------------------------

def test_text_of_affiliate_link_with_tracking_pixel_is_kept():
    """アフィリエイトのリンクは、計測用の画像を文字と一緒に入れていることが多い。文まで消すと文章が欠ける。"""
    raw = ('<p>架空ストアで<a href="https://h.accesstrade.net/sp/cc?rk=1">作品の特価セール'
           '<img src="https://h.accesstrade.net/sp/rr?rk=1" width="1" height="1"></a>が実施されています。</p>')
    out = adfilter.clean_html(raw, "https://ex.example/")
    assert "架空ストアで作品の特価セールが実施されています。" in out
    assert "accesstrade" not in out and "<img" not in out
    # 大きさの指定が無い計測用の画像でも同じ
    assert "作品の特価セール" in adfilter.clean_html(raw.replace(' width="1" height="1"', ""))


def test_banner_ads_are_still_removed():
    for inner in ('<img src="https://img.example/banner.png">', '<img src="https://img.example/b.png">今すぐ申し込む', " "):
        out = adfilter.clean_html(f'<p>本文</p><p><a href="https://px.a8.net/x">{inner}</a></p>')
        assert "<p>本文</p>" in out and "<img" not in out and "申し込む" not in out and "a8.net" not in out


# --- 索引と統計 --------------------------------------------------------------------

def test_deleting_an_article_uses_an_index(db):
    plan = " ".join(r["detail"] for r in db.query("EXPLAIN QUERY PLAN DELETE FROM user_articles WHERE article_id = 1"))
    assert "SCAN" not in plan and "idx_user_articles_article" in plan


def test_planner_statistics_are_refreshed_once_a_day(db, monkeypatch):
    assert db.analyze() is False          # 記事が少ないうちは取らない
    monkeypatch.setattr(dbmod, "ANALYZE_MIN_ARTICLES", 1)
    fetcher.store_entries(db, _feed(db, "f"), _parsed(("a", None, "x")), 60)
    assert db.analyze() is True
    assert db.query("SELECT 1 FROM sqlite_stat1 WHERE tbl = 'articles'")
    assert db.analyze() is False
    db.execute("UPDATE app_settings SET value = ? WHERE key = 'analyzed_at'", ((NOW - timedelta(days=2)).isoformat(),))
    assert db.analyze() is True


def test_cycle_refreshes_statistics(db, settings, monkeypatch):
    called = []
    monkeypatch.setattr(dbmod.Database, "analyze", lambda self: called.append(1))
    asyncio.run(jobs.run_cycle(db, settings))
    assert called
