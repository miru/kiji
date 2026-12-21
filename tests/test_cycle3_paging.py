"""「あとで読む」と読んだ記事の履歴の「次へ」(一覧の途中で記事が増減しても、飛ばさない・重ねない)。"""
from datetime import timedelta

import pytest

from newsreader import app as app_module
from newsreader.app import PAGE_SIZE

from .test_cycle2_paging import BASE, _articles, _next, _rows, reader  # noqa: F401  (reader は fixture)
from .test_flow import _csrf


def _ts(minutes):
    return (BASE + timedelta(minutes=minutes)).isoformat()


def test_read_later_next_page_after_finishing_some(reader):
    ids = _articles(reader.db, reader.fid, 50)
    for n, aid in enumerate(ids):   # あとで読むに入れた順 = ids の順(後のものほど新しい)
        reader.db.execute("INSERT INTO user_articles(user_id, article_id, starred, starred_at) VALUES (?,?,1,?)",
                          (reader.uid, aid, _ts(n)))
    newest_first = ids[::-1]
    page1 = reader.get("/?view=later").text
    assert _rows(page1) == newest_first[:PAGE_SIZE]
    nxt = _next(page1)
    assert "after=" in nxt
    # 1 ページ目の 5 件を読み終える(「これから読む」の一覧から外れる)
    token = _csrf(reader)
    for aid in newest_first[:5]:
        r = reader.post(f"/api/articles/{aid}/state", json={"later_done": True}, headers={"X-CSRF-Token": token})
        assert r.status_code == 200
    page2 = reader.get(nxt).text
    assert _rows(page2) == newest_first[PAGE_SIZE:]          # 続きの 10 件(5 件を飛ばさない)
    assert "最初のページへ" in page2 and _next(page2) is None
    # 読み終えた一覧も、位置で続ける
    for n, aid in enumerate(ids):
        reader.db.execute("UPDATE user_articles SET later_done_at = ? WHERE user_id = ? AND article_id = ?",
                          (_ts(100 + n), reader.uid, aid))
    done1 = reader.get("/?view=later_done").text
    assert _rows(done1) == newest_first[:PAGE_SIZE]
    assert _rows(reader.get(_next(done1)).text) == newest_first[PAGE_SIZE:]


@pytest.mark.parametrize("view,col", [("history", "read_at"), ("history_opened", "opened_at")])
def test_history_next_page_after_reading_more(reader, view, col):
    ids = _articles(reader.db, reader.fid, 55)
    for n, aid in enumerate(ids[:50]):
        reader.db.execute(f"INSERT INTO user_articles(user_id, article_id, read_at, {col}) VALUES (?,?,?,?)",
                          (reader.uid, aid, _ts(n), _ts(n)))
    newest_first = ids[:50][::-1]
    page1 = reader.get(f"/?view={view}").text
    assert _rows(page1) == newest_first[:PAGE_SIZE]
    # 1 ページ目を見たあとで、さらに 5 件を読む(履歴の先頭に増える)
    for n, aid in enumerate(ids[50:]):
        reader.db.execute(f"INSERT INTO user_articles(user_id, article_id, read_at, {col}) VALUES (?,?,?,?)",
                          (reader.uid, aid, _ts(200 + n), _ts(200 + n)))
    page2 = reader.get(_next(page1)).text
    assert _rows(page2) == newest_first[PAGE_SIZE:]          # 1 ページ目の記事がもう一度出ない


def test_rows_without_a_time_come_last_and_are_not_lost(reader):
    """入れた日時の無い「あとで読む」(以前の版のスター)は最後に並び、ページをまたいでも抜けない。"""
    ids = _articles(reader.db, reader.fid, 45)
    for n, aid in enumerate(ids):
        reader.db.execute("INSERT INTO user_articles(user_id, article_id, starred, starred_at) VALUES (?,?,1,?)",
                          (reader.uid, aid, None if n < 10 else _ts(n)))
    page1 = reader.get("/?view=later").text
    page2 = reader.get(_next(page1)).text
    rows = _rows(page1) + _rows(page2)
    assert sorted(rows) == sorted(ids) and len(set(rows)) == 45
    assert set(_rows(page2)) >= set(ids[:5])
    assert app_module._list_cursor("~7") == ("", 7)


@pytest.mark.parametrize("view", ["all", "ads"])
def test_all_and_ad_lists_continue_from_the_last_row(reader, view):
    """「すべて」・広告の一覧も、v0.1.37 から最後の記事の位置で続ける(無限スクロールの読み込みの合間に
    新しい記事が届いても、読み込んだ記事を重ねて出さない)。以前の形の page だけの URL は件数で数える。"""
    ids = _articles(reader.db, reader.fid, 50)
    if view == "ads":
        reader.db.execute("UPDATE articles SET is_ad = 1, ad_reason = 'test'")
    page1 = reader.get(f"/?view={view}").text
    nxt = _next(page1)
    assert "after=" in nxt and "page=2" in nxt
    page2 = reader.get(nxt).text
    assert _rows(page2) == ids[::-1][PAGE_SIZE:] and "最初のページへ" in page2
    assert _rows(reader.get(f"/?view={view}&page=2").text) == ids[::-1][PAGE_SIZE:]
