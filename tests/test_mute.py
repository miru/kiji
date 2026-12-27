"""ミュート(表示しない語)のテスト。"""
import asyncio
import dataclasses
import re

from fastapi.testclient import TestClient

from newsreader import fetcher, jobs, mute, opml
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import give_key, make_user, opml_for
from .test_flow import _csrf, _login

RANSOM = "ランサムウェア攻撃で国内企業のサーバが暗号化、JPCERTが注意喚起"
APACHE = "Apache の脆弱性 CVE-2026-0001 に関する注意喚起"
FOOD = "料理レシピ特集:冬の鍋料理10選"
EV = "新型EV「サンプルカーX」発表、航続距離600km"
RTX = "RTX 5090 レビュー:4K ゲーミング性能を検証"


def _setup(db, settings, feed_server):
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    ids = {r["title"]: r["id"] for r in db.query("SELECT id, title FROM articles")}
    return uid, ids


def _shown(html):
    """一覧に出ている記事(おすすめのカードと一覧の行)の ID。"""
    return {int(x) for x in re.findall(r'<article class="(?:row|pick)[^"]*" data-id="(\d+)"', html)}


def _save_words(c, token, words):
    r = c.post("/settings/mute", data={"csrf": token, "words": words}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return r


def _unread_counts(c, token):
    return c.post("/api/mark-read", json={"ids": [], "counts": True}, headers={"X-CSRF-Token": token}).json()


def test_mute_hides_from_lists_counts_and_picks(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c, "/settings")
        before = _shown(c.get("/").text)
        assert {ids[FOOD], ids[RTX], ids[EV]} <= before
        counts = _unread_counts(c, token)
        assert counts["unread"]["PC parts"] == 1 and counts["vuln_unread"] == 1

        # CSRF なしは拒否
        assert c.post("/settings/mute", data={"words": "鍋"}).status_code == 403
        # 全角・大文字で登録しても、半角・小文字の見出しに効く。LIKE のワイルドカードは文字として扱う
        _save_words(c, token, "  鍋  \nＲＴＸ\n\n%\n_\n鍋\n")
        assert db.one("SELECT mute_words FROM users WHERE id = ?", (uid,))["mute_words"] == "鍋\nＲＴＸ\n%\n_"
        page = c.get("/settings").text
        assert 'id="mute"' in page and "ＲＴＸ" in page

        home = c.get("/").text
        shown = _shown(home)
        assert ids[FOOD] not in shown and ids[RTX] not in shown  # おすすめにも一覧にも出ない
        assert ids[EV] in shown and ids[RANSOM] in shown  # % や _ ですべてが消えたりしない
        assert "表示しなかった記事が 2 件" in home and 'href="/muted"' in home
        for url in ("/?view=all", "/?folder=PC%20parts", "/?folder=PC%20parts&view=all",
                    f"/?feed={db.one('SELECT feed_id FROM article_feeds WHERE article_id = ?', (ids[RTX],))[0]}&view=all"):
            assert ids[RTX] not in _shown(c.get(url).text), url
        # サイドバーのフォルダの未読数からも外す
        counts = _unread_counts(c, token)
        assert counts["unread"]["PC parts"] == 0
        assert re.search(r'data-folder="PC parts">\s*<span class="fname">PC parts</span>\s*</a>', c.get("/").text)

        # 「すべて既読にする」の対象にもしない(ミュートした記事は未読のまま残る)
        home_all = c.get("/?view=all").text
        n = int(re.search(r"すべて既読にする\((\d+) 件\)", home_all).group(1))
        upto = int(re.search(r'name="upto" value="(\d+)"', home_all).group(1))
        c.post("/mark-all-read", data={"csrf": token, "view": "all", "upto": upto, "next": "/"})
        unread = {r["id"] for r in db.query(
            "SELECT a.id FROM articles a LEFT JOIN user_articles ua ON ua.article_id = a.id AND ua.user_id = ? "
            "WHERE a.is_ad = 0 AND ua.read_at IS NULL", (uid,))}
        # 広告 2 件・ミュート 2 件・脆弱性まとめに回した 1 件を除く
        assert unread == {ids[FOOD], ids[RTX], ids[APACHE]} and n == len(ids) - 2 - 2 - 1

        # 確認用の画面
        muted = c.get("/muted").text
        assert "ミュートで隠した記事 2 件" in muted and _shown(muted) == {ids[FOOD], ids[RTX]}
        assert "ミュートする語「鍋」を含みます" in muted and 'data-scroll-read="0"' in muted

        # 検索結果には出し、印を付ける
        found = c.get("/search", params={"q": "鍋料理"}).text
        assert _shown(found) == {ids[FOOD]} and "ミュートする語「鍋」を含みます" in found
        assert "ミュートする語" not in c.get("/search", params={"q": "サンプルカー"}).text

        # 「あとで読む」に入れた記事には出す
        c.post(f"/api/articles/{ids[FOOD]}/state", json={"starred": True}, headers={"X-CSRF-Token": token})
        assert ids[FOOD] in _shown(c.get("/?view=later").text)

        # 脆弱性まとめ・その未読数にも効く
        assert APACHE in c.get("/vuln").text
        _save_words(c, token, "apache")
        assert APACHE not in c.get("/vuln").text
        assert _unread_counts(c, token)["vuln_unread"] == 0
        assert 'class="vuln-card"' not in c.get("/").text

        # 本文冒頭・訳した見出しに含まれる語にも効く(見出しが変わったら判定し直す)
        _save_words(c, token, "電気自動車")
        assert ids[EV] not in _shown(c.get("/?view=all").text)  # 本文冒頭に「電気自動車」がある
        _save_words(c, token, "架空の車")
        assert ids[EV] in _shown(c.get("/?view=all").text)
        db.execute("UPDATE articles SET title_ja = ? WHERE id = ?", ("架空の車の発表", ids[EV]))
        assert ids[EV] not in _shown(c.get("/?view=all").text)

        # 空にすると元に戻る
        _save_words(c, token, "")
        assert {ids[FOOD], ids[RTX], ids[EV]} <= _shown(c.get("/?view=all").text)
        assert "表示しなかった記事" not in c.get("/").text


def test_mute_is_per_user(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    other = make_user(db, "taro", admin=False)
    car = db.one("SELECT id FROM feeds WHERE url LIKE '%car.xml'")["id"]
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, created_at) VALUES (?,?,?,?)",
               (other, car, "くるま", now_iso()))
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c, "taro")
        _save_words(c, _csrf(c, "/settings"), "サンプルカー")
        assert ids[EV] not in _shown(c.get("/?view=all").text)
    with TestClient(app) as c:
        _login(c)
        # 他の利用者のミュート語は自分に効かない
        assert ids[EV] in _shown(c.get("/?view=all").text)
        assert "表示しなかった記事" not in c.get("/").text
        assert "ミュートで隠した記事 0 件" in c.get("/muted").text


def test_mute_web_picks(db, settings, feed_server):
    s = dataclasses.replace(settings, ai_enabled=True, has_anthropic_key=True)
    uid, ids = _setup(db, settings, feed_server)
    db.execute("UPDATE users SET web_search = 1 WHERE id = ?", (uid,))
    for i, (title, title_ja) in enumerate([("Weekly sale roundup", "今週のセール情報"), ("New GPU launched", "新しい GPU")]):
        db.execute("INSERT INTO web_picks(user_id, url, url_key, title, title_ja, found_at) VALUES (?,?,?,?,?,?)",
                   (uid, f"https://example.com/w{i}", f"example.com/w{i}", title, title_ja, now_iso()))
    give_key(db, s, uid)
    app = create_app(s, db)
    with TestClient(app) as c:
        _login(c)
        assert "今週のセール情報" in c.get("/web-picks/section").text
        _save_words(c, _csrf(c, "/settings"), "セール")
        section = c.get("/web-picks/section").text
        assert "今週のセール情報" not in section and "新しい GPU" in section


def test_clean_limits_and_condition():
    words, cut = mute.clean("\n".join(f"語{i}" for i in range(250)))
    assert len(words) == mute.MAX_WORDS and cut
    words, cut = mute.clean("あ" * 150 + "\nＡＢＣ\nabc\n")
    assert words == ["あ" * mute.MAX_LEN, "ＡＢＣ"] and cut  # 正規化して同じ語は 1 つに
    assert mute.words_from("ＡＢＣ\n  Foo　Bar \n") == ["abc", "foo bar"]
    assert mute.matched(["abc"], "xxABCxx") == "abc" and mute.matched(["abc"], "ab c") is None
    assert mute.matched(["%"], "100%") == "%" and mute.matched(["_"], "abc") is None


def test_hits_follow_new_articles_and_purge(db, settings, feed_server):
    """語を登録した後に取得した記事も判定し、記事を消すと判定の記録も消える。"""
    uid, ids = _setup(db, settings, feed_server)
    mute.set_words(db, uid, ["新着の語"])
    assert db.one("SELECT COUNT(*) AS n FROM mute_hits")["n"] == 0
    db.execute("INSERT INTO articles(url_key, url, title, published_at, fetched_at) VALUES (?,?,?,?,?)",
               ("https://example.jp/x", "https://example.jp/x", "新着の語を含む記事", "2000-01-01T00:00:00+00:00", now_iso()))
    aid = db.one("SELECT id FROM articles WHERE url_key = 'https://example.jp/x'")["id"]
    assert mute.refresh(db) == 1
    assert [tuple(r) for r in db.query("SELECT user_id, article_id FROM mute_hits")] == [(uid, aid)]
    assert mute.refresh(db) == 0
    fetcher.purge_old(db, settings.retention_days)
    assert db.one("SELECT COUNT(*) AS n FROM mute_hits")["n"] == 0
    # 利用者を消すと、その利用者の記録も消える
    mute.set_words(db, uid, ["鍋"])
    assert db.one("SELECT COUNT(*) AS n FROM mute_hits")["n"] == 1
    db.execute("DELETE FROM users WHERE id = ?", (uid,))
    assert db.one("SELECT COUNT(*) AS n FROM mute_hits")["n"] == 0
