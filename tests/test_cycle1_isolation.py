"""フィードの記事の行の分離(同じ URL でも、内容が違うフィードの記事は別の行にする)。

あるフィードが名乗った URL で、ほかのフィードの記事の内容が見えたり(漏えい)、先に偽の内容で登録して
本物のフィードの購読者に見せたり(書き換え)できないことを確かめる。あわせて、同じ記事が複数の行に
分かれたときの見え方(一覧でのまとめ・既読の連動)を確かめる。URL・見出しはすべて架空のもの。
"""
import io
import sqlite3
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import feedparser
import pytest
from fastapi.testclient import TestClient

from newsreader import cluster, fetcher, later_add
from newsreader.app import create_app
from newsreader.db import Database, now_iso
from newsreader.urls import article_key, base_key, feed_article_key

from .conftest import make_user
from .test_flow import _csrf, _login

WHEN = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=2)
SECRET_URL = "https://intra.example.com/private/issue/42"
NEWS_URL = "https://news.example.org/2026/12/20/story.html"


def _feed(db, name):
    return db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?,?,?)",
                      (f"https://feeds.example.net/{name}.xml", name, now_iso()))


def _sub(db, uid, fid, folder="f"):
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, title, created_at) VALUES (?,?,?,'',?)",
               (uid, fid, folder, now_iso()))


def _item(title, link, desc, guid=None, when=WHEN, author="", image=""):
    out = f"<item><title>{title}</title><link>{link}</link><guid>{guid or link}</guid>"
    if when is not None:
        out += f"<pubDate>{format_datetime(when)}</pubDate>"
    if author:
        out += f"<author>{author}</author>"
    if image:
        out += f'<media:thumbnail url="{image}"/>'
    return out + f"<description><![CDATA[{desc}]]></description></item>"


def _store(db, fid, *items):
    xml = ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel><title>t</title>'
           "<link>https://example.net/</link>" + "".join(items) + "</channel></rss>")
    return fetcher.store_entries(db, fid, feedparser.parse(io.BytesIO(xml.encode())), 60)


def _rows(db, url):
    return db.query("SELECT * FROM articles WHERE url = ? ORDER BY id", (url,))


def _links(db, aid):
    return [r["feed_id"] for r in db.query("SELECT feed_id FROM article_feeds WHERE article_id = ? ORDER BY feed_id", (aid,))]


# --- 漏えいと書き換え ---------------------------------------------------------------

def test_feed_claiming_a_url_does_not_see_another_feeds_article(db, settings):
    """B のフィードが A の非公開フィードの記事と同じ URL を名乗っても、A の記事の内容は見えない。"""
    a, b = make_user(db), make_user(db, "suzuki", admin=False)
    fa, fb = _feed(db, "private-token"), _feed(db, "probe")
    _sub(db, a, fa), _sub(db, b, fb)
    assert _store(db, fa, _item("Q3 の計画(社外秘)", SECRET_URL, "<p>SECRET-SUMMARY だれにも見せない要約</p>")) == 1
    assert _store(db, fb, _item("probe", SECRET_URL, "<p>nothing</p>")) == 1
    rows = _rows(db, SECRET_URL)
    assert len(rows) == 2
    mine, theirs = rows
    assert _links(db, mine["id"]) == [fa] and _links(db, theirs["id"]) == [fb]
    assert mine["url_key"] == feed_article_key(fa, article_key(SECRET_URL))
    assert theirs["url_key"] == feed_article_key(fb, article_key(SECRET_URL))
    assert mine["url_base"] == theirs["url_base"] == article_key(SECRET_URL)
    assert "SECRET-SUMMARY" in mine["summary_html"] and "SECRET-SUMMARY" not in theirs["summary_html"]
    # 派生した内容(訳・本文)が付いた後でも、B からは見えない
    db.execute("UPDATE articles SET trans_html = '<p>SECRET-TRANS</p>', full_html = '<p>SECRET-FULL</p>', "
               "full_status = 'ok', title_ja = 'SECRET-JA' WHERE id = ?", (mine["id"],))
    with TestClient(create_app(settings, db)) as c:
        _login(c, "suzuki")
        assert c.get(f"/a/{mine['id']}").status_code == 404
        page = c.get(f"/a/{theirs['id']}")
        assert page.status_code == 200 and "SECRET" not in page.text and "Q3" not in page.text
        for q in ("SECRET-SUMMARY", "社外秘", "計画"):
            assert f"/a/{mine['id']}" not in c.get("/search", params={"q": q}).text
        home = c.get("/?view=all").text
        assert "SECRET" not in home and "社外秘" not in home
        token = _csrf(c)
        for path in ("state", "full", "summary", "translate", "opened"):
            r = c.post(f"/api/articles/{mine['id']}/{path}", json={"read": True}, headers={"X-CSRF-Token": token})
            assert r.status_code == 404, path
    # 「あとで読む」に URL を入れても、見えるのは自分のフィードの記事
    assert later_add.visible_article(db, b, article_key(SECRET_URL)) == theirs["id"]
    assert later_add.visible_article(db, a, article_key(SECRET_URL)) == mine["id"]


def test_feed_claiming_a_url_first_cannot_forge_another_feeds_article(db, settings):
    """B のフィードが先に偽の内容で URL を名乗っても、あとから来た本物のフィードの購読者には本物の内容を見せる。"""
    a, b = make_user(db), make_user(db, "suzuki", admin=False)
    fb, fa = _feed(db, "evil"), _feed(db, "legit")
    _sub(db, b, fb), _sub(db, a, fa)
    assert _store(db, fb, _item("FAKE 銀行が破綻", NEWS_URL, '<p>FORGED <a href="https://phish.example/">login</a></p>')) == 1
    assert _store(db, fa, _item("架空銀行が最高益", NEWS_URL, "<p>REAL-STORY 本物の要約</p>")) == 1
    fake, real = _rows(db, NEWS_URL)
    assert _links(db, fake["id"]) == [fb] and _links(db, real["id"]) == [fa]
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        page = c.get(f"/a/{real['id']}").text
        assert "REAL-STORY" in page and "架空銀行が最高益" in page and "FORGED" not in page and "FAKE" not in page
        assert c.get(f"/a/{fake['id']}").status_code == 404
        home = c.get("/?view=all").text
        assert "架空銀行が最高益" in home and "FAKE" not in home and "ほか 1 件" not in home
    # 同じ話題の判定(cluster_id は全員共通)は URL ではつながない
    cluster.assign(db)
    ids = {r["id"]: r["cluster_id"] for r in _rows(db, NEWS_URL)}
    assert ids[fake["id"]] is None and ids[real["id"]] is None


def test_same_content_from_two_feeds_shares_one_row(db):
    """別のフィードが同じ URL の記事を、同じ内容で配信したときは 1 件の行を共有する(以前と同じ)。"""
    f1, f2 = _feed(db, "main"), _feed(db, "category")
    item = dict(title="架空電機が新製品を発表", link=NEWS_URL + "?utm_source=rss", desc="<p>要約です。</p>", author="taro@example.org (Taro)")
    assert _store(db, f1, _item(guid="main-1", **item)) == 1
    assert _store(db, f2, _item(guid="cat-1", **item)) == 0  # 行は増えない(紐付けだけ)
    (row,) = db.query("SELECT * FROM articles")
    assert _links(db, row["id"]) == [f1, f2]
    assert row["url_key"] == feed_article_key(f1, article_key(NEWS_URL)) and "utm_source" not in row["url"]
    # 取り直しても増えない
    assert _store(db, f2, _item(guid="cat-1", **item)) == 0 and _store(db, f1, _item(guid="main-1", **item)) == 0
    assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == 1


@pytest.mark.parametrize("change", [
    {"title": "架空電機が新製品を発表(更新)"},
    {"desc": "<p>要約です。追記あり。</p>"},
    {"author": "hanako@example.org (Hanako)"},
    {"when": WHEN - timedelta(days=30)},
    {"when": None},  # 日時が無い(取得した時刻になる)
    {"image": "https://img.example.org/other.png"},
    {"title": "【PR】架空電機が新製品を発表"},  # 広告の判定が変わる
    {"link": NEWS_URL.replace("https://", "http://")},  # 表示用の URL(スキーム)が違う
], ids=["title", "summary", "author", "date", "nodate", "image", "ad", "scheme"])
def test_any_difference_in_content_makes_a_separate_row(db, change):
    """内容のどれか 1 つでも違えば共有しない(日時や著者を偽って本物の記事を埋もれさせることもできない)。"""
    f1, f2 = _feed(db, "main"), _feed(db, "other")
    item = dict(title="架空電機が新製品を発表", link=NEWS_URL, desc="<p>要約です。</p>",
                author="taro@example.org (Taro)", image="https://img.example.org/a.png")
    assert _store(db, f1, _item(guid="g1", **item)) == 1
    before = dict(_rows(db, NEWS_URL)[0])
    assert _store(db, f2, _item(guid="g2", **{**item, **change})) == 1
    rows = db.query("SELECT * FROM articles ORDER BY id")
    assert len(rows) == 2 and _links(db, rows[0]["id"]) == [f1] and _links(db, rows[1]["id"]) == [f2]
    assert dict(rows[0]) == before  # 先の行は変わらない
    assert rows[0]["url_base"] == rows[1]["url_base"]


def test_same_feed_same_url_stays_one_row(db):
    """同じフィードの中では、同じ URL の記事は 1 件(guid や内容が毎回変わるフィードで行が増え続けない)。"""
    f1 = _feed(db, "unstable")
    assert _store(db, f1, _item("見出し", NEWS_URL, "<p>v1</p>", guid="g-1")) == 1
    for i in range(2, 6):
        assert _store(db, f1, _item(f"見出し {i}", NEWS_URL + f"?utm_source=r{i}", f"<p>v{i}</p>", guid=f"g-{i}",
                                    when=WHEN + timedelta(minutes=i))) == 0
    (row,) = db.query("SELECT * FROM articles")
    assert row["title"] == "見出し" and _links(db, row["id"]) == [f1]
    # 別のフィードと共有している行でも同じ
    f2 = _feed(db, "second")
    assert _store(db, f2, _item("見出し", NEWS_URL, "<p>v1</p>", guid="s-1")) == 0
    assert _store(db, f2, _item("見出し(変更)", NEWS_URL, "<p>changed</p>", guid="s-2")) == 0
    assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == 1


def test_url_added_articles_are_never_shared_with_feeds(db):
    """利用者が URL で入れた記事(その利用者だけの行)は、同じ URL・同じ内容のフィードの記事が来ても使わない。"""
    uid = make_user(db)
    key = article_key(NEWS_URL)
    own = db.execute(
        """INSERT INTO articles(url_key, url, title, author, published_at, fetched_at, summary_html, owner_id)
           VALUES (?,?,?,?,?,?,?,?)""",
        (later_add.own_key(uid, key), NEWS_URL, "見出し", "", WHEN.isoformat(), now_iso(), "<p>要約です。</p>", uid))
    f1 = _feed(db, "main")
    assert _store(db, f1, _item("見出し", NEWS_URL, "<p>要約です。</p>")) == 1
    rows = _rows(db, NEWS_URL)
    assert [r["id"] for r in rows if r["owner_id"] == uid] == [own] and len(rows) == 2
    assert _links(db, own) == []


# --- 以前の版のデータ ---------------------------------------------------------------

def test_legacy_rows_get_url_base_and_are_not_duplicated(tmp_path):
    """以前の版の記事(url_key が URL そのもの)は、起動時に url_base が入り、取り直しても増えない。"""
    path = tmp_path / "legacy.db"
    db = Database(path)
    uid = make_user(db)
    f1 = _feed(db, "main")
    key = article_key(NEWS_URL)
    conn = sqlite3.connect(path)
    cur = conn.execute(
        """INSERT INTO articles(url_key, url, title, author, published_at, fetched_at, summary_html)
           VALUES (?,?,?,?,?,?,?)""", (key, NEWS_URL, "以前の見出し", "", WHEN.isoformat(), now_iso(), "<div><p>以前の要約</p></div>"))
    legacy = cur.lastrowid
    conn.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)", (legacy, f1, "old-guid"))
    conn.execute(
        """INSERT INTO articles(url_key, url, title, author, published_at, fetched_at, summary_html, owner_id)
           VALUES (?,?,?,?,?,?,?,?)""",
        (later_add.own_key(uid, key), NEWS_URL, "自分で入れた記事", "", WHEN.isoformat(), now_iso(), "", uid))
    conn.commit()
    conn.close()
    db = Database(path)  # 起動時の移行
    rows = {r["title"]: r for r in db.query("SELECT * FROM articles")}
    assert rows["以前の見出し"]["url_base"] == key and rows["自分で入れた記事"]["url_base"] is None
    # このフィードが同じ URL を別の guid・別の内容で配信し直しても増えない
    assert _store(db, f1, _item("新しい見出し", NEWS_URL, "<p>新しい要約</p>", guid="new-guid")) == 0
    assert db.one("SELECT COUNT(*) AS n FROM articles WHERE owner_id IS NULL")["n"] == 1
    # 別のフィードが違う内容で名乗れば別の行、同じ内容なら以前の行を共有する
    f2, f3 = _feed(db, "other"), _feed(db, "same")
    assert _store(db, f2, _item("偽の見出し", NEWS_URL, "<p>偽</p>")) == 1
    assert _store(db, f3, _item("以前の見出し", NEWS_URL, "<p>以前の要約</p>")) == 0
    assert _links(db, legacy) == [f1, f3]
    assert later_add.feed_articles(db, uid, key) == []  # 購読していなければ見えない
    _sub(db, uid, f1)
    assert later_add.feed_articles(db, uid, key) == [legacy]


def test_key_helpers():
    key = article_key("https://www.example.org/a/?utm_source=x&b=1")
    assert key == "//example.org/a?b=1"
    assert feed_article_key(12, key) == "f12://example.org/a?b=1"
    assert base_key(feed_article_key(12, key)) == key and base_key(key) == key
    assert base_key("u3:" + key) == "u3:" + key  # 利用者が入れた記事のキーは変えない


# --- 同じ記事が複数の行に分かれたときの見え方 ------------------------------------------

def _two_copies(db, uid, folder2="f"):
    """同じ URL の記事を、2 つのフィードが違う内容(要約)で配信している。どちらも購読。"""
    f1, f2 = _feed(db, "origin"), _feed(db, "aggregator")
    _sub(db, uid, f1), _sub(db, uid, f2, folder2)
    _store(db, f1, _item("架空電機が新製品を発表", NEWS_URL, "<p>配信元の要約</p>"),
           _item("別の記事", "https://news.example.org/other.html", "<p>別</p>"))
    _store(db, f2, _item("架空電機が新製品を発表 - まとめサイト", NEWS_URL, "<p>まとめサイトの要約</p>",
                         when=WHEN + timedelta(minutes=30)))
    a1, a2 = [r["id"] for r in _rows(db, NEWS_URL)]
    return f1, f2, a1, a2


def _read(db, uid):
    return {r["article_id"] for r in db.query(
        "SELECT article_id FROM user_articles WHERE user_id = ? AND read_at IS NOT NULL", (uid,))}


@pytest.mark.parametrize("cluster_news", [1, 0])
def test_same_url_rows_are_grouped_in_lists(db, settings, cluster_news):
    """同じ URL の記事は、「同じニュースをまとめる」の設定に関係なく一覧で 1 件にまとめる。"""
    uid = make_user(db)
    _, _, a1, a2 = _two_copies(db, uid)
    db.execute("UPDATE users SET cluster_news = ? WHERE id = ?", (cluster_news, uid))
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        home = c.get("/?view=all").text
    assert "ほか 1 件" in home
    assert f'data-id="{a1}" data-ids="{a1},{a2}"' in home and f'data-id="{a2}"' not in home


def test_group_rows_by_url_and_story():
    def row(i, url, cid=None, feed=1, vuln=None, at="2026-12-20T00:00:00+00:00"):
        return {"id": i, "url": url, "cluster_id": cid, "feed_id": feed, "vuln": vuln, "published_at": at,
                "title": f"話題 {cid} 架空電機が新型プロセッサーを発表"}
    rows = [row(1, "https://a.example/x"), row(2, "http://www.a.example/x/?utm_source=q", feed=2),
            row(3, "https://b.example/y", cid=3), row(4, "https://c.example/z", cid=3, feed=2),
            row(5, "https://a.example/x", feed=None),             # 利用者が URL で入れた記事はまとめない
            row(6, "https://d.example/v", cid=9, vuln=1), row(7, "https://d.example/v", cid=9, vuln=1, feed=2),
            row(8, "https://e.example/w", cid=3, vuln=1)]
    reps, others = cluster.group_rows(rows)
    assert [r["id"] for r in reps] == [1, 3, 5, 6, 8]
    assert {k: [o["id"] for o in v] for k, v in others.items()} == {1: [2], 3: [4], 6: [7]}
    # by_story=False: 同じ話題(cluster_id)ではまとめず、同じ URL だけをまとめる
    reps, others = cluster.group_rows(rows, by_story=False)
    assert [r["id"] for r in reps] == [1, 3, 4, 5, 6, 8]
    assert {k: [o["id"] for o in v] for k, v in others.items()} == {1: [2], 6: [7]}
    # 同じ URL と同じ話題でつながる記事は 1 つにまとまる
    chain = [row(1, "https://a.example/x"), row(2, "https://a.example/x", cid=7, feed=2), row(3, "https://z.example/q", cid=7, feed=3)]
    reps, others = cluster.group_rows(chain)
    assert [r["id"] for r in reps] == [1] and [o["id"] for o in others[1]] == [2, 3]
    picks, items, clusters = cluster.group_page([chain[2]], chain[:2], by_story=False)
    assert [p["id"] for p in picks] == [3] and [i["id"] for i in items] == [1] and [o["id"] for o in clusters[1]] == [2]


def test_assign_does_not_cluster_by_url(db):
    """cluster_id(全員共通)は見出しだけで決める。同じ URL でも見出しが似ていなければ別のまま。"""
    uid = make_user(db)
    f1, f2 = _feed(db, "origin"), _feed(db, "aggregator")
    _sub(db, uid, f1), _sub(db, uid, f2)
    _store(db, f1, _item("速報", NEWS_URL, "<p>a</p>"))
    _store(db, f2, _item("ぜんぜん違う題名", NEWS_URL, "<p>b</p>"))
    cluster.assign(db)
    a1, a2 = _rows(db, NEWS_URL)
    assert a1["cluster_id"] is None and a2["cluster_id"] is None
    # 両方を購読している利用者の一覧では、表示のときに同じ URL として 1 件にまとめる
    rows = db.query(
        """SELECT a.id, a.url, a.title, a.cluster_id, a.vuln, a.published_at, af.feed_id
           FROM articles a JOIN article_feeds af ON af.article_id = a.id ORDER BY a.id""")
    reps, others = cluster.group_rows(rows)
    assert [r["id"] for r in reps] == [a1["id"]] and [o["id"] for o in others[a1["id"]]] == [a2["id"]]


def test_other_users_feed_cannot_fold_two_stories_by_claiming_a_url(db, settings):
    """ほかの利用者のフィードが、記事 X の URL を、別の話題 Y の見出しで先に名乗っても、X と Y は 1 件にまとまらない。"""
    a, b = make_user(db), make_user(db, "suzuki", admin=False)
    db.execute("UPDATE users SET cluster_news = 1")
    fy, fx, fb = _feed(db, "y"), _feed(db, "x"), _feed(db, "evil")
    _sub(db, a, fy), _sub(db, a, fx), _sub(db, b, fb)
    y_title = "Massive earthquake strikes northern coastal region overnight"
    x_title = "Product recall notice for kitchen appliances issued"
    x_url = "https://corp.example.org/x-recall"
    _store(db, fy, _item(y_title, "https://news.example.org/y-earthquake", "<p>y</p>"))
    cluster.assign(db)
    _store(db, fb, _item(y_title, x_url, "<p>junk</p>"))   # Y の見出しで X の URL を名乗る
    cluster.assign(db)
    _store(db, fx, _item(x_title, x_url, "<p>x</p>"))
    cluster.assign(db)
    by_feed = {r["feed_id"]: r["cluster_id"] for r in db.query(
        "SELECT af.feed_id, a.cluster_id FROM articles a JOIN article_feeds af ON af.article_id = a.id")}
    assert by_feed[fx] is None                      # 本物の X は、どのまとまりにも入らない
    assert by_feed[fy] == by_feed[fb] is not None   # 見出しが同じ 2 件は、これまでどおり同じ話題
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        home = c.get("/?view=all").text
        assert y_title in home and x_title in home and "ほか 1 件" not in home


def test_claiming_a_url_does_not_reveal_another_users_title(db):
    """見えない記事の URL を名乗っても、その記事と同じまとまりにはならない(見出しを当てる手がかりにならない)。"""
    a, b = make_user(db), make_user(db, "suzuki", admin=False)
    fa, f1, f2 = _feed(db, "private"), _feed(db, "probe1"), _feed(db, "probe2")
    _sub(db, a, fa), _sub(db, b, f1), _sub(db, b, f2)
    secret_url = "https://intra.example.com/private/issue/42"
    secret = "Globex board approves secret acquisition of Initech for 4.2 billion dollars in March"
    assert cluster.similar_titles(secret, secret)
    _store(db, fa, _item(secret, secret_url, "<p>secret</p>"))
    cluster.assign(db)
    _store(db, f1, _item("zzzz qqqq", secret_url, "<p>junk</p>"))
    cluster.assign(db)
    _store(db, f2, _item(secret, "https://probe.example/1", "<p>junk</p>"))   # 見出しを当てた場合
    cluster.assign(db)
    rows = db.query(
        """SELECT a.id, a.url, a.title, a.cluster_id, a.vuln, a.published_at, af.feed_id
           FROM articles a JOIN article_feeds af ON af.article_id = a.id WHERE af.feed_id IN (?,?)""", (f1, f2))
    reps, others = cluster.group_rows(rows)
    assert len(reps) == 2 and not others   # B の 2 件は、当たっても外れても別々に見える


def test_opening_one_copy_marks_the_other_read(db, settings):
    uid, other = make_user(db), make_user(db, "suzuki", admin=False)
    f1, f2, a1, a2 = _two_copies(db, uid)
    _sub(db, other, f2)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        assert c.get(f"/a/{a2}").status_code == 200
        assert _read(db, uid) == {a1, a2}
        # 「開いた」記録は開いた記事だけ
        opened = {r["article_id"] for r in db.query(
            "SELECT article_id FROM user_articles WHERE user_id = ? AND opened_at IS NOT NULL", (uid,))}
        assert opened == {a2}
        # 未読に戻す・既読にする操作もそろえる
        token = _csrf(c)
        r = c.post(f"/api/articles/{a1}/state", json={"read": False}, headers={"X-CSRF-Token": token})
        assert r.status_code == 200 and _read(db, uid) == set()
        r = c.post(f"/api/articles/{a1}/state", json={"read": True}, headers={"X-CSRF-Token": token})
        assert r.status_code == 200 and _read(db, uid) == {a1, a2}
        # あとで読む(スター)は連動しない
        c.post(f"/api/articles/{a1}/state", json={"starred": True}, headers={"X-CSRF-Token": token})
        assert [r["article_id"] for r in db.query("SELECT article_id FROM user_articles WHERE starred = 1")] == [a1]
    assert _read(db, other) == set()  # ほかの利用者の既読は変わらない


def test_mark_read_covers_copies_only_in_subscribed_feeds(db, settings):
    uid, other = make_user(db), make_user(db, "suzuki", admin=False)
    f1, f2, a1, a2 = _two_copies(db, uid)
    _sub(db, other, f2)  # other は片方(まとめサイト)だけ購読
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        r = c.post("/api/mark-read", json={"ids": [a1]}, headers={"X-CSRF-Token": _csrf(c)}).json()
        assert r["count"] == 2 and _read(db, uid) == {a1, a2}
    with TestClient(create_app(settings, db)) as c:
        _login(c, "suzuki")
        # 購読していないフィードの行(a1)は対象にならず、連動もしない
        r = c.post("/api/mark-read", json={"ids": [a1]}, headers={"X-CSRF-Token": _csrf(c)}).json()
        assert r["count"] == 0 and _read(db, other) == set()
        r = c.post("/api/mark-read", json={"ids": [a2]}, headers={"X-CSRF-Token": _csrf(c)}).json()
        assert r["count"] == 1 and _read(db, other) == {a2}


def test_mark_all_read_in_folder_covers_copy_in_another_folder(db, settings):
    uid = make_user(db)
    f1, f2, a1, a2 = _two_copies(db, uid, folder2="g")
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        token = _csrf(c)
        upto = db.one("SELECT MAX(id) AS m FROM articles")["m"]
        r = c.post("/mark-all-read", data={"view": "unread", "folder": "g", "has_folder": "1", "upto": upto,
                                           "next": "/", "csrf": token}, follow_redirects=False)
        assert r.status_code == 303
        assert _read(db, uid) == {a1, a2}  # フォルダ f の同じ記事も既読(別の記事は未読のまま)
        # 「元に戻す」で両方とも未読に戻る
        batch = db.one("SELECT MAX(id) AS m FROM read_batches")["m"]
        r = c.post("/mark-all-read/undo", data={"batch": batch, "next": "/", "csrf": token}, follow_redirects=False)
        assert r.status_code == 303 and _read(db, uid) == set()


def test_later_add_and_web_picks_find_per_feed_rows(db, settings):
    """URL から「あとで読む」に入れるとき・Web のおすすめを保存するとき、購読しているフィードの記事を見つける。"""
    from newsreader import websearch
    uid, other = make_user(db), make_user(db, "suzuki", admin=False)
    f1, f2, a1, a2 = _two_copies(db, uid)
    key = article_key(NEWS_URL)
    assert later_add.feed_articles(db, uid, key) == [a1, a2] and later_add.feed_articles(db, other, key) == []
    assert later_add.same_url_articles(db, uid, a1) == [a2] and later_add.same_url_articles(db, other, a1) == []
    assert later_add.visible_article(db, uid, key) == a1 and later_add.visible_article(db, other, key) is None
    results = {key: {"url": NEWS_URL, "title": "架空電機が新製品を発表"}}
    pick = [{"url": NEWS_URL, "title": "架空電機が新製品を発表", "reason": "r"}]
    for user, saved in ((uid, 0), (other, 1)):  # 購読で読める利用者には出さない。読めない利用者には出す
        run = db.execute("INSERT INTO web_search_runs(user_id, started_at, status) VALUES (?,?, 'running')", (user, now_iso()))
        assert websearch.save_picks(db, settings, user, run, pick, results) == saved
