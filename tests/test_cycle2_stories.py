"""同じ話題のまとめを、その利用者に見える記事どうしで確かめること(cluster_id は全員共通の値なので、そのままは使わない)。

ほかの利用者の(自分には見えない)記事だけを間に挟んでつながる記事は、まとめない。見えない記事の見出しを、
自分の記事がまとまるかどうかで探れないようにするため。見出し・URL はすべて架空のもの。
"""
import re
from datetime import timedelta

from fastapi.testclient import TestClient

from newsreader import cluster, digest, feedcleanup, related
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import make_user
from .test_cycle1_isolation import WHEN, _feed, _item, _store, _sub
from .test_flow import _login

# H は T1・T2 のどちらとも似ているが、T1 と T2 は互いに似ていない
H = "Globex Initech merger talks collapse amid probe, shares tumble and chief executive resigns Friday"
T1 = "Globex Initech merger talks collapse amid probe"
T2 = "Shares tumble and chief executive resigns Friday"


def _id(db, url):
    return db.one("SELECT id FROM articles WHERE url = ?", (url,))["id"]


def _setup(db):
    """alice だけが H(非公開のフィード)を購読。bob は T1・T2 を別々のフィードで購読。"""
    alice, bob = make_user(db), make_user(db, "suzuki", admin=False)
    db.execute("UPDATE users SET cluster_news = 1")
    fh, f1, f2 = _feed(db, "private"), _feed(db, "probe1"), _feed(db, "probe2")
    _sub(db, alice, fh), _sub(db, bob, f1), _sub(db, bob, f2)
    _store(db, fh, _item(H, "https://intra.example.com/h", "<p>secret</p>"))
    cluster.assign(db)
    _store(db, f1, _item(T1, "https://probe.example/1", "<p>one</p>"))
    cluster.assign(db)
    _store(db, f2, _item(T2, "https://probe.example/2", "<p>two</p>", when=WHEN + timedelta(minutes=5)))
    cluster.assign(db)
    h, t1, t2 = (_id(db, u) for u in ("https://intra.example.com/h", "https://probe.example/1", "https://probe.example/2"))
    return alice, bob, (fh, f1, f2), (h, t1, t2)


def test_premise_titles():
    assert cluster.similar_titles(H, T1) and cluster.similar_titles(H, T2) and not cluster.similar_titles(T1, T2)


def test_rows_linked_only_through_a_hidden_article_are_not_grouped(db, settings):
    alice, bob, (fh, f1, f2), (h, t1, t2) = _setup(db)
    cids = {r["id"]: r["cluster_id"] for r in db.query("SELECT id, cluster_id FROM articles")}
    assert cids[h] == cids[t1] == cids[t2] is not None   # 全員共通の判定では 3 件とも同じまとまり
    with TestClient(create_app(settings, db)) as c:
        _login(c, "suzuki")
        page = c.get("/?view=all").text
        assert T1 in page and T2 in page and "ほか 1 件" not in page
    # H も見える利用者(3 つとも購読)には、これまでどおり 1 件にまとまる
    carol = make_user(db, "tanaka", admin=False)
    for f in (fh, f1, f2):
        _sub(db, carol, f)
    with TestClient(create_app(settings, db)) as c:
        _login(c, "tanaka")
        assert "ほか 2 件" in c.get("/?view=all").text


def test_bridge_may_be_a_visible_article_not_on_the_page(db, settings):
    """間をつなぐ記事が、その利用者に見える記事なら(既読で一覧に出ていなくても)まとめる。"""
    alice, bob, (fh, f1, f2), (h, t1, t2) = _setup(db)
    carol = make_user(db, "tanaka", admin=False)
    for f in (fh, f1, f2):
        _sub(db, carol, f)
    db.execute("INSERT INTO user_articles(user_id, article_id, read_at) VALUES (?,?,?)", (carol, h, now_iso()))
    with TestClient(create_app(settings, db)) as c:
        _login(c, "tanaka")
        page = c.get("/?view=unread").text
        assert H not in page and "ほか 1 件" in page


def test_story_keys():
    def row(i, cid, title, vuln=0):
        return {"id": i, "cluster_id": cid, "title": title, "vuln": vuln}
    rows = [row(1, 9, T1), row(2, 9, T2), row(3, None, H), row(4, 9, H, vuln=1)]
    keys = cluster.story_keys(rows)
    assert len({keys[1], keys[2], keys[3], keys[4]}) == 4
    # 見える記事 H(一覧には無い)を挟めば同じ話題。結果に extra の記事は入らない
    keys = cluster.story_keys(rows[:2], extra=[row(5, 9, H)])
    assert keys[1] == keys[2] and set(keys) == {1, 2}
    # 別のまとまりの記事・脆弱性の記事は、間をつながない
    assert len(set(cluster.story_keys(rows[:2], extra=[row(5, 8, H), row(6, 9, H, vuln=1)]).values())) == 2
    assert cluster.shared_cluster_ids(rows) == [9] and cluster.shared_cluster_ids(rows[:1]) == []


def test_digest_related_and_cleanup_use_visible_stories(db, settings, monkeypatch):
    alice, bob, (fh, f1, f2), (h, t1, t2) = _setup(db)
    rows = [{"id": t1, "folder": "f", "cluster_id": h, "title": T1}, {"id": t2, "folder": "f", "cluster_id": h, "title": T2}]
    # ダイジェスト: 別々の話題
    assert [[r["id"] for r in g] for g in digest.select(rows, 10)["f"]] == [[t1], [t2]]
    extra = cluster.visible_members(db, bob, [h])
    assert sorted(r["id"] for r in extra) == [t1, t2]            # bob に見えるのは自分のフィードの記事だけ
    assert sorted(r["id"] for r in cluster.visible_members(db, alice, [h])) == [h]
    assert [[r["id"] for r in g] for g in digest.select(rows, 10, extra)["f"]] == [[t1], [t2]]
    # 関連記事: T1 の画面で、T2 を「同じ話題」として外さない(似ている度合いの下限を外して確かめる)
    monkeypatch.setattr(related, "MIN_SCORE", -1.0)
    art = db.one("SELECT * FROM articles WHERE id = ?", (t1,))
    assert [r["id"] for r in related.for_article(db, bob, art)] == [t2]
    # 整理の候補: T1 を開いていても、T2 を「同じニュースを別のフィードで読んだ」とは数えない
    db.execute("INSERT INTO user_articles(user_id, article_id, opened_at) VALUES (?,?,?)", (bob, t1, now_iso()))
    stats = feedcleanup._feed_stats(db, bob, (WHEN - timedelta(days=1)).isoformat())
    assert stats[f2] == {"n": 1, "engaged": 0, "dup_read": 0}
    # 3 つとも見える利用者が T1 を開いていれば、H・T2 は同じニュースとして数える
    carol = make_user(db, "tanaka", admin=False)
    for f in (fh, f1, f2):
        _sub(db, carol, f)
    db.execute("INSERT INTO user_articles(user_id, article_id, opened_at) VALUES (?,?,?)", (carol, t1, now_iso()))
    stats = feedcleanup._feed_stats(db, carol, (WHEN - timedelta(days=1)).isoformat())
    assert stats[fh]["dup_read"] == 1 and stats[f2]["dup_read"] == 1 and stats[f1]["dup_read"] == 0
    # 関連記事: 3 つとも見える利用者には、同じ話題の H・T2 を出さない
    assert related.for_article(db, carol, art) == []
