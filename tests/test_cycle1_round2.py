"""0.1.26 の再監査で見つかった点の回帰試験(同じ URL の記事が複数の行に分かれたときの見え方、ほか)。

URL・見出しはすべて架空のもの。
"""
import errno
import json
import re
from datetime import timedelta

import httpcore
import pytest
from fastapi.testclient import TestClient

from newsreader import app as app_module
from newsreader import feedcleanup, netguard, related
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import make_user
from .test_cycle1_isolation import NEWS_URL, WHEN, _feed, _item, _read, _rows, _store, _sub, _two_copies
from .test_flow import _csrf, _login


# --- 既読の引き継ぎ ------------------------------------------------------------------

def test_new_copy_of_a_read_article_starts_read(db):
    """読んだ記事と同じ URL の記事を、別のフィードがあとから違う内容で配信しても、未読として出直さない。"""
    uid, only2, both_unread = make_user(db), make_user(db, "suzuki", admin=False), make_user(db, "tanaka", admin=False)
    f1, f2 = _feed(db, "origin"), _feed(db, "aggregator")
    for u in (uid, both_unread):
        _sub(db, u, f1), _sub(db, u, f2)
    _sub(db, only2, f2)
    _store(db, f1, _item("架空電機が新製品を発表", NEWS_URL, "<p>配信元の要約</p>"))
    (a1,) = [r["id"] for r in _rows(db, NEWS_URL)]
    read_at = now_iso()
    db.execute("INSERT INTO user_articles(user_id, article_id, read_at) VALUES (?,?,?)", (uid, a1, read_at))
    # f1 を購読していない利用者が a1 を既読にしていても(購読をやめた後など)、引き継がない
    db.execute("INSERT INTO user_articles(user_id, article_id, read_at) VALUES (?,?,?)", (only2, a1, read_at))
    _store(db, f2, _item("架空電機が新製品を発表 - まとめサイト", NEWS_URL, "<p>まとめサイトの要約</p>",
                         when=WHEN + timedelta(minutes=30)))
    a2 = _rows(db, NEWS_URL)[1]["id"]
    assert _read(db, uid) == {a1, a2}
    assert db.one("SELECT read_at FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, a2))["read_at"] == read_at
    assert _read(db, only2) == {a1}        # 見えない行の既読は使わない
    assert _read(db, both_unread) == set()  # 読んでいない利用者は未読のまま
    # 「開いた」などの記録は引き継がない(既読だけ)
    row = db.one("SELECT * FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, a2))
    assert row["opened_at"] is None and not row["starred"]


def test_unread_copy_is_not_marked_read_by_a_new_copy(db):
    """まだ読んでいない記事は、同じ URL の記事が増えても未読のまま。"""
    uid = make_user(db)
    _two_copies(db, uid)
    assert _read(db, uid) == set()


# --- ダイジェストの「すべて既読」 -----------------------------------------------------

def test_digest_mark_read_covers_copies(db, settings):
    from newsreader import digest
    uid, other = make_user(db), make_user(db, "suzuki", admin=False)
    f1, f2, a1, a2 = _two_copies(db, uid)
    _sub(db, other, f2)
    # ダイジェストに入った記事は a1 だけ
    did = db.execute(
        "INSERT INTO digests(user_id, created_at, finished_at, status, hours, upto, article_count, sections) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (uid, now_iso(), now_iso(), "ok", 72, a2, 1, json.dumps([{"article_ids": [a1]}])))
    assert digest.digest_article_ids(db, uid, did) == [a1]
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        r = c.post(f"/digest/{did}/mark-read", data={"csrf": _csrf(c, "/digest")}, follow_redirects=False)
        assert r.status_code == 303
    assert _read(db, uid) == {a1, a2}
    assert _read(db, other) == set()


# --- 検索・ミュートした記事・読んだ記事 -------------------------------------------------

def _row_ids(html):
    return [int(i) for i in re.findall(r'<article class="row[^"]*"[^>]*data-id="(\d+)"', html)]


def test_search_muted_and_history_show_copies_once(db, settings):
    uid = make_user(db)
    _, _, a1, a2 = _two_copies(db, uid)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        html = c.get("/search", params={"q": "架空電機"}).text
        assert f"/a/{a1}" in html and "ほか 1 件" in html and html.count("架空電機が新製品を発表 - まとめサイト") == 1
        ids = _row_ids(html)
        assert a1 in ids and a2 not in ids
        # ミュートした記事
        db.execute("UPDATE users SET mute_words = '架空電機' WHERE id = ?", (uid,))
        html = c.get("/muted").text
        ids = _row_ids(html)
        assert a1 in ids and a2 not in ids and "ほか 1 件" in html
        db.execute("UPDATE users SET mute_words = '' WHERE id = ?", (uid,))
        # 読んだ記事(開くと両方の行が既読になる。履歴には 1 件で出る)
        assert c.get(f"/a/{a1}").status_code == 200
        html = c.get("/?view=history").text
        ids = _row_ids(html)
        assert len([i for i in ids if i in (a1, a2)]) == 1 and "ほか 1 件" in html


# --- 関連記事 ------------------------------------------------------------------------

def test_related_does_not_list_the_same_url(db):
    uid = make_user(db)
    f1, f2, a1, a2 = _two_copies(db, uid)
    f3 = _feed(db, "third")
    _sub(db, uid, f3)
    _store(db, f3, _item("架空電機が新製品の発表会を開催", "https://third.example.org/event.html", "<p>架空電機 新製品 発表</p>"))
    (a3,) = [r["id"] for r in _rows(db, "https://third.example.org/event.html")]
    article = db.one("SELECT * FROM articles WHERE id = ?", (a1,))
    got = [r["id"] for r in related.for_article(db, uid, article)]
    assert a2 not in got and a3 in got


# --- フィード整理の候補 ---------------------------------------------------------------

def test_feedcleanup_counts_engagement_on_another_copy(db):
    """別のフィードの行で開いた記事は、同じ URL のこのフィードの記事にも関心を示したと数える。"""
    uid = make_user(db)
    f1, f2, a1, a2 = _two_copies(db, uid)
    since = (WHEN - timedelta(days=1)).isoformat()
    stats = feedcleanup._feed_stats(db, uid, since)
    assert stats[f2] == {"n": 1, "engaged": 0, "dup_read": 0}
    db.execute("INSERT INTO user_articles(user_id, article_id, opened_at) VALUES (?,?,?)", (uid, a1, now_iso()))
    stats = feedcleanup._feed_stats(db, uid, since)
    assert stats[f1]["engaged"] == 1 and stats[f2] == {"n": 1, "engaged": 1, "dup_read": 0}
    # ほかの利用者の記録は数えない
    other = make_user(db, "suzuki", admin=False)
    _sub(db, other, f2)
    assert feedcleanup._feed_stats(db, other, since)[f2] == {"n": 1, "engaged": 0, "dup_read": 0}


# --- すべて既読にする: 件数 ------------------------------------------------------------

def test_mark_all_read_reports_the_number_actually_marked(db, settings):
    uid = make_user(db)
    f1, f2, a1, a2 = _two_copies(db, uid, folder2="g")
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        token = _csrf(c)
        upto = db.one("SELECT MAX(id) AS m FROM articles")["m"]
        # フォルダ g には 1 件(a2)。同じ URL の a1(フォルダ f)も既読になるので、知らせる件数は 2 件
        r = c.post("/mark-all-read", data={"view": "unread", "folder": "g", "has_folder": "1", "upto": upto,
                                           "next": "/", "csrf": token}, follow_redirects=False)
        assert r.status_code == 303 and _read(db, uid) == {a1, a2}
        page = c.get(r.headers["location"]).text
        assert "2 件を既読にしました。" in page
        # 「元に戻す」で戻る件数も同じ 2 件
        batch = db.one("SELECT MAX(id) AS m FROM read_batches")["m"]
        r = c.post("/mark-all-read/undo", data={"batch": batch, "next": "/", "csrf": token}, follow_redirects=False)
        assert _read(db, uid) == set()


# --- 接続先のアドレス ------------------------------------------------------------------

def test_interleave_keeps_both_address_families():
    v6 = [f"2001:db8::{i}" for i in range(1, 6)]
    v4 = [f"192.0.2.{i}" for i in range(1, 4)]
    out = netguard._interleave(v6 + v4)
    assert out[:6] == [v6[0], v4[0], v6[1], v4[1], v6[2], v4[2]] and sorted(out) == sorted(v6 + v4)
    # 上限まで試す中に、両方の種類が入る
    head = out[:netguard.MAX_CONNECT_ADDRESSES]
    assert any(":" in a for a in head) and any(":" not in a for a in head)
    # 先頭の種類(名前解決の答えの順)を保つ
    assert netguard._interleave(v4 + v6)[:2] == [v4[0], v6[0]]
    assert netguard._interleave(v4) == v4 and netguard._interleave([]) == []


@pytest.mark.parametrize("exc", [OSError(errno.EMFILE, "Too many open files"), OSError(errno.ENOMEM, "x")])
def test_resolver_resource_errors_become_connect_errors(monkeypatch, exc):
    def boom(*a, **kw):
        raise exc
    monkeypatch.setattr(netguard.socket, "getaddrinfo", boom)
    with pytest.raises(httpcore.ConnectError):
        netguard.resolve_public("feeds.example.net", 443)


# --- 別のサイトからの送信を断るときの返事 ------------------------------------------------

def test_cross_site_form_post_gets_a_readable_page(db, settings):
    make_user(db)
    with TestClient(create_app(settings, db)) as c:
        r = c.post("/login", data={"username": "sato", "password": "x"},
                   headers={"Origin": "https://evil.example", "Accept": "text/html,application/xhtml+xml"})
        assert r.status_code == 403 and r.headers["content-type"].startswith("text/html")
        assert app_module.CROSS_SITE_MSG in r.text and "sato" not in r.text
        # 画面からの API(JSON)には、これまでどおり JSON で返す
        r = c.post("/api/mark-read", json={"ids": [1]}, headers={"Origin": "https://evil.example"})
        assert r.status_code == 403 and r.json() == {"detail": app_module.CROSS_SITE_MSG}


# --- 戻り先(next) -------------------------------------------------------------------

def test_safe_next_length_and_surrogates():
    long_ok = "/later/add?url=" + "a" * 7900
    assert len(long_ok) <= app_module.MAX_NEXT_LEN and app_module._safe_next(long_ok) == long_ok
    assert app_module._safe_next("/" + "a" * app_module.MAX_NEXT_LEN) == "/"
    assert app_module._safe_next("/x?q=\ud800") == "/"
