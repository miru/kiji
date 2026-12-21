"""未読の一覧のページ送り(読んで減った分を飛ばさない)と、一覧の並び順の設定。"""
import html
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from newsreader import app as app_module
from newsreader.app import PAGE_SIZE, create_app
from newsreader.db import now_iso

from .conftest import make_user
from .test_flow import _csrf, _login

BASE = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)


def _feed(db, uid, name="paging", folder="F"):
    fid = db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?,?,?)",
                     (f"https://paging.example/{name}.xml", name, now_iso()))
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, title, created_at) VALUES (?,?,?,'',?)",
               (uid, fid, folder, now_iso()))
    return fid


def _articles(db, fid, n, same_time=False):
    """n 件の記事。番号が大きいほど新しい(same_time なら公開日時がすべて同じ)。ID を古い順で返す。"""
    ids = []
    for i in range(n):
        pub = (BASE if same_time else BASE - timedelta(minutes=n - i)).isoformat()
        aid = db.execute("INSERT INTO articles(url_key, url, title, published_at, fetched_at) VALUES (?,?,?,?,?)",
                         (f"//paging.example/{fid}/{i}", f"https://paging.example/{fid}/{i}", f"記事 {i:03d}", pub, now_iso()))
        db.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)", (aid, fid, f"g{fid}-{i}"))
        ids.append(aid)
    return ids


def _rows(text):
    return [int(i) for i in re.findall(r'<article class="row[^"]*"[^>]*data-id="(\d+)"', text)]


def _next(text):
    m = re.search(r'<a class="btn ghost" href="([^"]+)">次へ</a>', text)
    return html.unescape(m.group(1)) if m else None


@pytest.fixture
def reader(db, settings):
    uid = make_user(db)
    db.execute("UPDATE users SET interest_profile = '' WHERE id = ?", (uid,))
    fid = _feed(db, uid)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        c.uid, c.fid, c.db = uid, fid, db
        yield c


@pytest.mark.parametrize("same_time", [False, True], ids=["distinct", "same-time"])
def test_next_page_does_not_skip_after_reading(reader, same_time):
    """1 ページ目を読み終えて(スクロール既読)から「次へ」を押しても、続きの記事が出る。"""
    ids = _articles(reader.db, reader.fid, 100, same_time)
    newest_first = ids[::-1]
    page1 = reader.get("/?view=unread").text
    assert _rows(page1) == newest_first[:PAGE_SIZE]
    nxt = _next(page1)
    assert nxt and "after=" in nxt and "page=2" in nxt
    # 「次のページへ」(スクロール既読のときの一覧の下)も同じ行き先
    assert html.unescape(re.search(r'href="([^"]+)">次のページへ</a>', page1).group(1)) == nxt
    # このページの記事をすべて既読にする
    r = reader.post("/api/mark-read", json={"ids": newest_first[:PAGE_SIZE]}, headers={"X-CSRF-Token": _csrf(reader)})
    assert r.status_code == 200
    page2 = reader.get(nxt).text
    assert _rows(page2) == newest_first[PAGE_SIZE:PAGE_SIZE * 2]
    assert "最初のページへ" in page2 and ">前へ<" not in page2
    # 読まずに進んでも同じ(続きが出る)。最後のページには「次へ」が無い
    page3 = reader.get(_next(page2)).text
    assert _rows(page3) == newest_first[PAGE_SIZE * 2:] and _next(page3) is None
    # 以前の形(page だけ)の URL も、これまでどおり件数で数える
    assert _rows(reader.get("/?view=unread&page=2").text) == newest_first[PAGE_SIZE * 2:]


def test_oldest_first_setting(reader):
    ids = _articles(reader.db, reader.fid, 90)
    token = _csrf(reader, "/settings")
    assert 'name="list_order"' in reader.get("/settings").text
    r = reader.post("/settings/reading", data={"csrf": token, "list_order": "old", "scroll_read": "1", "cluster_news": "1", "vuln_digest": "1"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert reader.db.one("SELECT list_order FROM users WHERE id = ?", (reader.uid,))["list_order"] == "old"
    assert '<option value="old" selected>' in reader.get("/settings").text
    page1 = reader.get("/?view=unread").text
    assert _rows(page1) == ids[:PAGE_SIZE]
    reader.post("/api/mark-read", json={"ids": ids[:PAGE_SIZE]}, headers={"X-CSRF-Token": _csrf(reader)})
    page2 = reader.get(_next(page1)).text
    assert _rows(page2) == ids[PAGE_SIZE:PAGE_SIZE * 2]
    # すべての記事・フォルダ・フィードの一覧も古い順(v0.1.37 から、続きは件数ではなく最後の記事の位置から。
    # 無限スクロールで読み込みの合間に記事が増えても重ねないため。以前の形の page だけの URL は件数で数える)
    for url in ("/?view=all", "/?folder=F&view=all", f"/?feed={reader.fid}&view=all"):
        assert _rows(reader.get(url).text) == ids[:PAGE_SIZE], url
    all1 = reader.get("/?view=all").text
    p2 = reader.get(_next(all1)).text
    assert _rows(p2) == ids[PAGE_SIZE:PAGE_SIZE * 2] and "最初のページへ" in p2 and "after=" in _next(all1)
    assert _rows(reader.get("/?view=all&page=2").text) == ids[PAGE_SIZE:PAGE_SIZE * 2]
    # 知らない値や、欄の無い送信では変えない
    for data in ({"list_order": "random"}, {}):
        reader.post("/settings/reading", data={"csrf": token, "vuln_digest": "1", **data}, follow_redirects=False)
        assert reader.db.one("SELECT list_order FROM users WHERE id = ?", (reader.uid,))["list_order"] == "old"
    reader.post("/settings/reading", data={"csrf": token, "list_order": "new", "vuln_digest": "1"}, follow_redirects=False)
    assert _rows(reader.get("/?view=unread").text) == ids[::-1][:PAGE_SIZE]   # 未読は新しい 50 件


def test_recommended_cards_only_on_the_first_page(db, settings):
    uid = make_user(db)
    fid = _feed(db, uid)
    ids = _articles(db, fid, 60)
    for aid in ids[:3]:
        db.execute("INSERT INTO user_articles(user_id, article_id, score) VALUES (?,?,?)", (uid, aid, 0.9))
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        page1 = c.get("/?view=unread").text
        picks = {int(i) for i in re.findall(r'class="pick[^"]*"[^>]*data-id="(\d+)"', page1)}
        assert picks and picks <= set(ids[:3])
        page2 = c.get(_next(page1)).text
        assert 'class="pick' not in page2
        # おすすめに出した記事は、続きのページの一覧にも出ない。ほかの記事は、2 ページでちょうど 1 回ずつ出る
        rows = _rows(page1) + _rows(page2)
        assert not set(rows) & picks
        assert sorted(rows) == sorted(set(ids) - picks)


@pytest.mark.parametrize("value", [
    "", "~", "2026-12-20T00:00:00+00:00", "2026-12-20T00:00:00+00:00~", "x~y", "2026~-1",
    "2026-12-20T00:00:00+00:00~" + "9" * 30, "2026' OR 1=1 --~5", "a" * 200 + "~1", "２０２６~１",
])
def test_bad_cursor_is_ignored(reader, value):
    ids = _articles(reader.db, reader.fid, 3)
    assert app_module._list_cursor(value) is None
    r = reader.get("/", params={"view": "unread", "after": value})
    assert r.status_code == 200 and _rows(r.text) == ids[::-1]


def test_cursor_is_used_for_lists_that_continue_from_the_last_row(reader):
    """位置(after)で続けるのは CURSOR_COLUMNS の一覧(v0.1.37 から「すべて」・広告も)。ほかの値の view では使わない。"""
    ids = _articles(reader.db, reader.fid, 5)
    cur = f"{BASE.isoformat()}~0"   # どの記事よりも新しい位置
    assert app_module._list_cursor(cur) == (BASE.isoformat(), 0)
    old = f"{(BASE - timedelta(days=1)).isoformat()}~0"   # どの記事よりも古い位置
    assert _rows(reader.get("/", params={"view": "unread", "after": old}).text) == []
    assert _rows(reader.get("/", params={"view": "all", "after": old}).text) == []
    assert _rows(reader.get("/", params={"view": "all", "after": cur}).text) == ids[::-1]
    assert "xyz" not in app_module.CURSOR_COLUMNS
