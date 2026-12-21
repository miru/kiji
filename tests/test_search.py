"""記事の検索(FTS5 trigram)のテスト。"""
import asyncio
import re
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from newsreader import fetcher, jobs, opml, search
from newsreader.app import create_app
from newsreader.db import Database, now_iso

from .conftest import make_user, opml_for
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


def _ids(html):
    return [int(x) for x in re.findall(r'<article class="row[^"]*" data-id="(\d+)"', html)]


def _search(c, q, **params):
    r = c.get("/search", params={"q": q, **params})
    assert r.status_code == 200, r.text
    return r.text


def test_search_titles_body_and_short_words(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    assert search.pending_count(db) == 0  # 定期ジョブで索引に反映済み
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        page = _search(c, "ランサムウェア")
        assert _ids(page) == [ids[RANSOM]]
        assert "「ランサムウェア」の検索結果 1 件" in page
        assert 'data-scroll-read="0"' in page  # 検索結果ではスクロールで既読にしない
        # 2 文字の日本語(trigram の MATCH が効かない長さ)も見つかる
        assert _ids(_search(c, "鍋料")) == [ids[FOOD]]
        assert _ids(_search(c, "白菜")) == [ids[FOOD]]  # 本文(フィードの要約)
        # 1 文字でも探せる
        assert ids[FOOD] in _ids(_search(c, "鍋"))
        # 複数語は AND(長い語と短い語の組み合わせも)
        assert _ids(_search(c, "注意喚起 Apache")) == [ids[APACHE]]
        assert _ids(_search(c, "注意喚起 VPN")) == [ids[RANSOM]]
        assert _ids(_search(c, "鍋 キムチ")) == [ids[FOOD]]
        assert _ids(_search(c, "鍋料 Apache")) == []
        # 大文字小文字・全角半角の違いは無視する
        assert _ids(_search(c, "rtx")) == [ids[RTX]]
        assert _ids(_search(c, "ＲＴＸ　５０９０")) == [ids[RTX]]
        # 別フィードでも配信された記事は 1 件にまとめる
        assert _ids(_search(c, "CVE-2026-0001")) == [ids[APACHE]]
        # 広告と判定した記事は出さない
        assert _ids(_search(c, "半額")) == [] and _ids(_search(c, "Sponsored")) == []
        # 非表示にした記事は出さない
        db.execute("INSERT INTO user_articles(user_id, article_id, hidden) VALUES (?,?,1) "
                   "ON CONFLICT(user_id, article_id) DO UPDATE SET hidden = 1", (uid, ids[EV]))
        assert _ids(_search(c, "サンプルカー")) == []
        # フォルダで絞る
        assert _ids(_search(c, "注意喚起", scope="f:car")) == [ids[APACHE]]
        assert sorted(_ids(_search(c, "注意喚起"))) == sorted([ids[APACHE], ids[RANSOM]])
        # 空の検索
        page = _search(c, "   ")
        assert "記事の検索" in page and _ids(page) == []
        # 他のページの上部にも検索窓がある
        assert 'action="/search"' in c.get("/").text


def test_search_special_characters(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        for q in ['"', '""', '"Apache', "Apache\"", "*", "Apa*", "AND", "OR NOT", "NEAR(a b)", "(", ")", "^",
                  "-x", "a:b", "title:Apache", "{a}", "[", "'", "\\", "%", "_", "%%%", "__", "\x00", "鍋'", "😀",
                  "a" * 500, " ".join(["語"] * 50)]:
            page = _search(c, q)
            # LIKE のワイルドカード・FTS の構文として扱わない(すべての記事に一致したりしない)
            assert _ids(page) == [], q
        # 記号を含む語も、その文字列として探す
        assert _ids(_search(c, "CVE-2026")) == [ids[APACHE]]
        assert _ids(_search(c, "「サンプルカーX」")) == [ids[EV]]
        assert _ids(_search(c, "Apache の")) == [ids[APACHE]]


def test_search_is_per_user(db, settings, feed_server):
    """他の利用者が購読しているだけのフィードの記事は、検索に出ない。"""
    uid, ids = _setup(db, settings, feed_server)
    other = make_user(db, "taro", admin=False)
    car = db.one("SELECT id FROM feeds WHERE url LIKE '%car.xml'")["id"]
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, created_at) VALUES (?,?,?,?)",
               (other, car, "くるま", now_iso()))
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c, "taro")
        assert _ids(_search(c, "ランサムウェア")) == []
        assert _ids(_search(c, "RTX")) == []
        assert _ids(_search(c, "鍋")) == []
        assert _ids(_search(c, "サンプルカー")) == [ids[EV]]
        assert _ids(_search(c, "Apache")) == [ids[APACHE]]  # 自分も購読しているフィードにある記事
        # 他人のフォルダ名を指定しても他人の記事は出ない
        assert _ids(_search(c, "ランサムウェア", scope="f:IT Security")) == []


def test_index_follows_updates_and_purge(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c)
        # 元記事から取得した本文も検索の対象になる
        assert _ids(_search(c, "本文の段落")) == []
        r = c.post(f"/api/articles/{ids[RTX]}/full", headers={"X-CSRF-Token": token})
        assert r.json()["ok"]
        assert _ids(_search(c, "本文の段落")) == [ids[RTX]]
        assert _ids(_search(c, "段落")) == [ids[RTX]]
        # 見出しの訳・本文の訳も対象になる
        db.execute("UPDATE articles SET title_ja = ? WHERE id = ?", ("架空の電気自動車の発表", ids[EV]))
        db.execute("UPDATE articles SET trans_html = ? WHERE id = ?", ("<p>訳文にだけある言葉 ふわふわ</p>", ids[FOOD]))
        assert _ids(_search(c, "架空の電気自動車")) == [ids[EV]]
        assert _ids(_search(c, "ふわふわ")) == [ids[FOOD]]
        # HTML のタグや属性は索引に入れない
        assert _ids(_search(c, "<p>")) == []
        # 保持期間を過ぎた記事を消すと、索引からも消える
        old = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat()
        db.execute("UPDATE articles SET published_at = ? WHERE id = ?", (old, ids[FOOD]))
        assert fetcher.purge_old(db, settings.retention_days) >= 1
        assert db.one("SELECT 1 FROM article_fts WHERE rowid = ?", (ids[FOOD],)) is None
        assert _ids(_search(c, "ふわふわ")) == [] and _ids(_search(c, "鍋")) == []


def test_search_paging(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    car = db.one("SELECT id FROM feeds WHERE url LIKE '%car.xml'")["id"]
    base = datetime.now(timezone.utc)
    with db.connect() as conn:
        for i in range(45):
            cur = conn.execute(
                "INSERT INTO articles(url_key, url, title, published_at, fetched_at, text_snippet) VALUES (?,?,?,?,?,?)",
                (f"https://example.jp/n{i}", f"https://example.jp/n{i}", f"連番の記事 {i}",
                 (base - timedelta(minutes=i)).isoformat(), now_iso(), "本文"))
            conn.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)", (cur.lastrowid, car, f"n{i}"))
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        p1 = _search(c, "連番の記事")
        assert "の検索結果 45 件" in p1 and len(_ids(p1)) == 40 and "page=2" in p1
        titles = re.findall(r'>連番の記事 (\d+)<', p1)
        assert titles[:3] == ["0", "1", "2"]  # 新しい順
        p2 = _search(c, "連番の記事", page=2)
        assert len(_ids(p2)) == 5 and "page=3" not in p2


def test_existing_articles_are_indexed_after_upgrade(tmp_path):
    """索引の無い以前のデータベースでは、移行で既存の記事を積み、あとで索引に入れる。"""
    path = tmp_path / "old.db"
    db = Database(path)
    with db.connect() as conn:
        conn.executescript("DROP TRIGGER article_fts_ins; DROP TRIGGER article_fts_upd; DROP TRIGGER article_fts_del;"
                           "DROP TABLE article_fts; DROP TABLE search_pending;")
        conn.execute("INSERT INTO articles(url_key, url, title, published_at, fetched_at, summary_html) "
                     "VALUES ('k', 'https://example.jp/', '古い記事', ?, ?, '<p>以前からある本文</p>')", (now_iso(), now_iso()))
    db = Database(path)
    assert search.pending_count(db) == 1
    assert search.refresh(db) == 1 and search.pending_count(db) == 0
    assert db.one("SELECT rowid FROM article_fts WHERE article_fts MATCH '\"からある\"'")
    Database(path)  # 2 回目は積み直さない
    assert search.pending_count(db) == 0


def test_like_fallback_without_fts(db, settings, feed_server, monkeypatch):
    """FTS5 が使えないときは、見出しと本文冒頭の LIKE 検索で代用する。"""
    uid, ids = _setup(db, settings, feed_server)
    monkeypatch.setattr(search, "available", lambda db: False)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        page = _search(c, "ランサムウェア 注意喚起")
        assert _ids(page) == [ids[RANSOM]] and "FTS5" in page
        assert _ids(_search(c, "鍋料")) == [ids[FOOD]]
        assert _ids(_search(c, "%")) == [] and _ids(_search(c, "_")) == []


def test_parse_terms():
    assert search.parse_terms("  ｱﾊﾟｯﾁ　脆弱性  脆弱性 ") == ["アパッチ", "脆弱性"]
    assert len(search.parse_terms(" ".join(str(i) for i in range(30)))) == search.MAX_TERMS
    where, params = search.conditions(['a"b'], True)
    assert params == ['"a""b"']
    assert search.conditions([], True) == (["0"], [])
