"""記事一覧の無限スクロール(下までスクロールすると続きを読み込む)。

続きは「最後に表示した記事の位置」(カーソル)から取るので、読み込みの合間に記事を読んで一覧から減っても、
新しい記事が届いて一覧の先頭に増えても、続きの記事がずれたり(飛んだり)重なったりしない。
JavaScript が無効なときのために、従来の「次へ」のリンクも残す。
"""
import html
import re
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from newsreader import websearch
from newsreader.app import PAGE_SIZE, create_app
from newsreader.db import now_iso

from .conftest import make_user
from .test_cycle2_paging import BASE, _articles, _feed, _next, _rows, reader  # noqa: F401  (reader は fixture)
from .test_flow import _csrf, _login


def _more(text):
    """一覧(または続きの断片)が持つ「続きを読み込む URL」。無ければ None。"""
    m = re.search(r'<div class="pager"[^>]*\sdata-more="([^"]+)"', text)
    return html.unescape(m.group(1)) if m else None


def _chunk(client, url):
    r = client.get(url)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert 'class="more-chunk"' in r.text
    return r.text


def _scroll_all(client, first):
    """1 ページ目から、続きを最後まで読み込んだときに並ぶ記事の id(読み込んだ順)。"""
    text = client.get(first).text
    got = _rows(text)
    url = _more(text)
    for _ in range(50):
        if url is None:
            return got
        text = _chunk(client, url)
        got += _rows(text)
        url = _more(text)
    raise AssertionError("続きの読み込みが終わらない")


def _set_order(client, order):
    token = _csrf(client, "/settings")
    r = client.post("/settings/reading", data={"csrf": token, "list_order": order, "scroll_read": "1",
                                                "cluster_news": "1", "vuln_digest": "1"}, follow_redirects=False)
    assert r.status_code == 303


@pytest.mark.parametrize("view", ["unread", "all"])
@pytest.mark.parametrize("order", ["new", "old"])
def test_scrolling_to_the_end_shows_every_article_once(reader, view, order):
    ids = _articles(reader.db, reader.fid, PAGE_SIZE * 3 + 7)
    _set_order(reader, order)
    expected = ids[::-1] if order == "new" else ids
    page1 = reader.get(f"/?view={view}").text
    assert _rows(page1) == expected[:PAGE_SIZE]
    more = _more(page1)
    assert more and "after=" in more and "fragment=1" in more
    assert _scroll_all(reader, f"/?view={view}") == expected


@pytest.mark.parametrize("same_time", [False, True], ids=["distinct", "same-time"])
def test_reading_while_scrolling_does_not_skip(reader, same_time):
    """読み込んだ記事をスクロールで既読にしてから続きを読み込んでも、続きの記事が飛ばない。"""
    ids = _articles(reader.db, reader.fid, PAGE_SIZE * 3, same_time)
    newest_first = ids[::-1]
    token = _csrf(reader)
    text = reader.get("/?view=unread").text
    got = _rows(text)
    url = _more(text)
    while url:
        # ここまでに読み込んだ記事を、すべてスクロールで既読にする(未読の一覧から減る)
        r = reader.post("/api/mark-read", json={"ids": _rows(text)}, headers={"X-CSRF-Token": token})
        assert r.status_code == 200
        text = _chunk(reader, url)
        got += _rows(text)
        url = _more(text)
    assert got == newest_first


@pytest.mark.parametrize("view", ["unread", "all"])
def test_new_articles_while_scrolling_are_not_repeated(reader, view):
    """読み込みの合間に新しい記事が届いても(一覧の先頭に増える)、読み込んだ記事がもう一度出ない。"""
    ids = _articles(reader.db, reader.fid, PAGE_SIZE * 2 + 5)
    page1 = reader.get(f"/?view={view}").text
    url = _more(page1)
    # 新しい記事が 10 件届く(既存のどの記事よりも新しい)
    other = _feed(reader.db, reader.uid, name="late", folder="F")
    for i in range(10):
        aid = reader.db.execute(
            "INSERT INTO articles(url_key, url, title, published_at, fetched_at) VALUES (?,?,?,?,?)",
            (f"//late.example/{i}", f"https://late.example/{i}", f"新着 {i}",
             (BASE + timedelta(minutes=i + 1)).isoformat(), now_iso()))
        reader.db.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)", (aid, other, f"late-{i}"))
    got = _rows(page1)
    while url:
        text = _chunk(reader, url)
        got += _rows(text)
        url = _more(text)
    assert got == ids[::-1]


def test_read_later_and_history_lists_also_continue(reader):
    ids = _articles(reader.db, reader.fid, PAGE_SIZE + 9)
    for n, aid in enumerate(ids):
        ts = (BASE + timedelta(minutes=n)).isoformat()
        reader.db.execute("INSERT INTO user_articles(user_id, article_id, starred, starred_at, read_at) VALUES (?,?,1,?,?)",
                          (reader.uid, aid, ts, ts))
    assert _scroll_all(reader, "/?view=later") == ids[::-1]
    assert _scroll_all(reader, "/?view=history") == ids[::-1]


def test_folder_and_feed_lists_keep_their_filter(reader):
    ids = _articles(reader.db, reader.fid, PAGE_SIZE + 3)
    other = _feed(reader.db, reader.uid, name="other", folder="G")
    _articles(reader.db, other, 5)
    for first in ("/?folder=F&view=unread", f"/?feed={reader.fid}&view=all"):
        assert _scroll_all(reader, first) == ids[::-1], first
        assert "folder=F" in _more(reader.get("/?folder=F&view=unread").text)


def test_chunk_is_only_the_rows(reader, monkeypatch):
    """続きの断片には記事の行と次の位置だけを入れる(画面の枠・おすすめ・脆弱性カード・件数は入れない)。"""
    ids = _articles(reader.db, reader.fid, PAGE_SIZE * 2)
    for aid in ids[-3:]:
        reader.db.execute("INSERT INTO user_articles(user_id, article_id, score) VALUES (?,?,?)", (reader.uid, aid, 0.9))
    started = []
    monkeypatch.setattr(websearch, "maybe_start", lambda *a, **k: started.append(1))
    page1 = reader.get("/?view=unread").text
    picks = {int(i) for i in re.findall(r'class="pick[^"]*"[^>]*data-id="(\d+)"', page1)}
    assert picks
    started.clear()
    text = _chunk(reader, _more(page1))
    assert "<html" not in text and "sidebar" not in text and "picks-section" not in text
    assert "vuln-card" not in text and "すべて既読にする" not in text and "<form" not in text
    assert not started
    assert not set(_rows(text)) & picks            # おすすめに出した記事は続きにも出ない
    assert len(_rows(text)) > 0


def test_chunk_needs_login(db, settings):
    uid = make_user(db)
    fid = _feed(db, uid)
    _articles(db, fid, PAGE_SIZE + 5)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        url = _more(c.get("/?view=unread").text)
        c.cookies.clear()
        r = c.get(url, follow_redirects=False)
        assert r.status_code in (303, 401) and 'class="more-chunk"' not in r.text


def test_next_link_is_kept_for_no_javascript(reader):
    """JavaScript が無効でも読めるよう、「次へ」のリンクは残す(続きの位置は読み込みと同じ)。"""
    _articles(reader.db, reader.fid, PAGE_SIZE + 5)
    page1 = reader.get("/?view=unread").text
    nxt = _next(page1)
    assert nxt and "after=" in nxt
    more = parse_qs(urlsplit(_more(page1)).query)
    assert more["after"] == parse_qs(urlsplit(nxt).query)["after"] and more["fragment"] == ["1"]


def test_last_page_has_no_more_url(reader):
    _articles(reader.db, reader.fid, 5)
    page = reader.get("/?view=unread").text
    assert _more(page) is None and _next(page) is None
