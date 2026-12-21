"""統合時に見つけた不具合の試験: Database.execute が DELETE で消した件数を返すこと。"""
from newsreader import fetcher
from newsreader.db import now_iso


def _article(db, n, published):
    return db.execute(
        "INSERT INTO articles(url_key, url, title, published_at, fetched_at) VALUES (?,?,?,?,?)",
        (f"example.com/{n}", f"https://example.com/{n}", f"記事 {n}", published, now_iso()))


def test_execute_returns_rowcount_for_delete(db):
    # 直前に INSERT した行の id ではなく、実際に消した件数を返す
    _article(db, 1, "2000-01-01T00:00:00+00:00")
    _article(db, 2, now_iso())
    assert fetcher.purge_old(db, 30) == 1
    assert fetcher.purge_old(db, 30) == 0


def test_execute_returns_rowid_for_insert(db):
    first = _article(db, 1, now_iso())
    assert _article(db, 2, now_iso()) == first + 1

