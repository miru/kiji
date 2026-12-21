"""検索・ミュートの不具合修正のテスト(大文字小文字の同一視、索引の大きさ、FTS5 が使えない SQLite、
ロック中の表示、ミュートした記事の数、空白の連続、AI 採点の対象、語数の上限の表示)。"""
import asyncio
import dataclasses
import re
import sqlite3
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from newsreader import fetcher, jobs, mute, opml, recommend, search, vuln
from newsreader.app import create_app
from newsreader.db import Database, now_iso

from .conftest import make_user, opml_for
from .test_flow import _FakeMessages, _csrf, _login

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


def _shown(html):
    return {int(x) for x in re.findall(r'<article class="(?:row|pick)[^"]*" data-id="(\d+)"', html)}


def _search(c, q, **params):
    r = c.get("/search", params={"q": q, **params})
    assert r.status_code == 200, r.text
    return r.text


def _add_article(db, title, snippet="本文", feed_like="%car.xml", **cols):
    feed = db.one("SELECT id FROM feeds WHERE url LIKE ?", (feed_like,))["id"]
    names = ["url_key", "url", "title", "published_at", "fetched_at", "text_snippet", "vuln", "vuln_ver", *cols]
    key = f"https://example.jp/{abs(hash(title))}"
    values = [key, key, title, now_iso(), now_iso(), snippet, 0, vuln.VERSION, *cols.values()]
    with db.connect() as conn:
        aid = conn.execute(f"INSERT INTO articles({','.join(names)}) VALUES ({','.join('?' * len(names))})", values).lastrowid
        conn.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)", (aid, feed, key))
    return aid


# --- 1. 大文字小文字・全角半角(英字以外、3 文字未満の語、簡易検索) ---------------------------------

def test_search_folds_case_for_non_ascii_and_short_terms(db, settings, feed_server, monkeypatch):
    uid, ids = _setup(db, settings, feed_server)
    greek = _add_article(db, "ΑΘΗΝΑ ニュース", "ΣΟΦΙΑ の話題")
    wide = _add_article(db, "ＡＢ社の新製品", "Straße の記事")
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        # 2 文字の語(LIKE で探す)でも、ギリシャ文字の大文字小文字を区別しない
        assert _ids(_search(c, "θη")) == [greek]
        assert _ids(_search(c, "σο")) == [greek]  # 本文
        assert _ids(_search(c, "αθηνα")) == [greek]  # 3 文字以上(MATCH)
        # 全角の英字の見出しも、半角・小文字の 2 文字で見つかる
        assert _ids(_search(c, "ab社")) == [wide] and _ids(_search(c, "ab")) == [wide]
        assert _ids(_search(c, "STRASSE")) == [wide]  # casefold(ß → ss)
        # 簡易検索(FTS5 なし)でも同じく区別しない(norm_text を探す)
        monkeypatch.setattr(search, "available", lambda db: False)
        assert _ids(_search(c, "θη")) == [greek]
        assert _ids(_search(c, "ａｂ")) == [wide]
        assert _ids(_search(c, "rtx")) == [ids[RTX]]
        # norm_text がまだ無い記事も、元の見出しで探せる
        db.execute("UPDATE articles SET norm_text = NULL WHERE id = ?", (ids[RTX],))
        monkeypatch.setattr(mute, "refresh_quietly", lambda db: None)
        assert _ids(_search(c, "RTX")) == [ids[RTX]]
        assert _ids(_search(c, "%")) == [] and _ids(_search(c, "_")) == []


def test_index_rebuilt_once_after_upgrade(tmp_path):
    """索引の作り方の版が古い(以前の版で作った)データベースでは、既存の記事を一度だけ積み直す。"""
    path = tmp_path / "old.db"
    db = Database(path)
    with db.connect() as conn:
        conn.execute("INSERT INTO articles(url_key, url, title, published_at, fetched_at, summary_html) "
                     "VALUES ('k', 'https://example.jp/', 'ΑΘΗΝΑ', ?, ?, '<p>本文</p>')", (now_iso(), now_iso()))
    search.refresh(db)
    # 以前の版の索引(正規化に casefold なし)を再現する
    with db.connect() as conn:
        conn.execute("DELETE FROM article_fts")
        conn.execute("INSERT INTO article_fts(rowid, title, body) VALUES (1, 'ΑΘΗΝΑ', '本文')")
        conn.execute("INSERT INTO article_fts(rowid, title, body) VALUES (99, '消えた記事', '')")  # 索引にだけ残った記事
        conn.execute("DELETE FROM app_settings WHERE key = 'search_index_ver'")
    db = Database(path)
    # 古い索引は捨てて作り直す
    assert search.pending_count(db) == 1 and db.one("SELECT COUNT(*) FROM article_fts")[0] == 0
    assert db.one("SELECT value FROM app_settings WHERE key = 'search_index_ver'")["value"] == str(search.INDEX_VERSION)
    search.refresh(db)
    assert [tuple(r) for r in db.query("SELECT rowid, title FROM article_fts")] == [(1, "αθηνα\n")]
    Database(path)  # 2 回目は積み直さない
    assert search.pending_count(db) == 0


# --- 2. 索引の大きさ ---------------------------------------------------------------------

def test_index_text_avoids_duplicates_and_caps_length():
    row = {"title": "Title", "title_ja": "見出し", "text_snippet": "snippet",
           "summary_html": "<p>要約だけにある語</p>", "full_html": "<p>" + "本文" * 5000 + "</p>",
           "trans_html": "<p>" + "訳文" * 5000 + "</p>"}
    title, body = search.index_text(row)
    assert title == "title\n見出し"
    assert "要約だけにある語" not in body  # 取得した本文があれば要約は入れない
    main, trans = body.split("\n")
    assert len(main) == search.BODY_LIMIT and len(trans) == search.TRANS_LIMIT
    # 本文を取得していなければ要約、要約も無ければ本文冒頭
    assert search.index_text({**row, "full_html": None, "trans_html": None})[1] == "要約だけにある語"
    assert search.index_text({**row, "full_html": None, "summary_html": "", "trans_html": None})[1] == "snippet"


# --- 3. FTS5 / trigram の無い SQLite で開いたとき -----------------------------------------------

def _break_fts(path):
    """FTS5 に対応していない SQLite で開いたときと同じく、article_fts を使えなくする(モジュール名を変える)。"""
    conn = sqlite3.connect(path)
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
    ver = conn.execute("PRAGMA schema_version").fetchone()[0]
    conn.execute("PRAGMA writable_schema = ON")
    conn.execute("UPDATE sqlite_master SET sql = replace(sql, 'USING fts5(', 'USING kiji_no_fts5(') "
                 "WHERE name = 'article_fts'")
    conn.execute(f"PRAGMA schema_version = {ver + 1}")
    conn.commit()
    conn.close()


def _triggers(db):
    return {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'article_fts%'")}


def test_unusable_fts_drops_triggers_and_falls_back(tmp_path, settings, feed_server):
    path = tmp_path / "news.db"
    db = Database(path)
    uid, ids = _setup(db, settings, feed_server)
    assert _triggers(db) == {"article_fts_ins", "article_fts_upd", "article_fts_del"}
    _break_fts(path)
    db = Database(path)  # 起動時の移行でトリガーを外す
    assert _triggers(db) == set() and not search.available(db)
    assert db.one("SELECT 1 FROM app_settings WHERE key = 'search_index_ver'") is None
    # 記事の削除(保持期間による purge)が失敗しない
    db.execute("UPDATE articles SET published_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (ids[FOOD],))
    assert fetcher.purge_old(db, settings.retention_days) >= 1
    assert search.refresh(db) == 0
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        page = _search(c, "rtx")  # 簡易検索で探す
        assert _ids(page) == [ids[RTX]] and "FTS5" in page


def test_fts_broken_while_running(tmp_path, settings, feed_server):
    """起動後に使えなくなった(別の SQLite で開いた)ときも、検索の時に気づいてトリガーを外す。"""
    path = tmp_path / "news.db"
    db = Database(path)
    uid, ids = _setup(db, settings, feed_server)
    _break_fts(path)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        assert _ids(_search(c, "サンプルカー")) == [ids[EV]]
    assert _triggers(db) == set()
    db.execute("DELETE FROM articles WHERE id = ?", (ids[EV],))  # 削除が失敗しない


def test_fts_restored_requeues_everything(tmp_path, settings, feed_server):
    """FTS5 の無い SQLite で使った後に対応した SQLite でまた開くと、すべての記事を積み直す。"""
    path = tmp_path / "news.db"
    db = Database(path)
    uid, ids = _setup(db, settings, feed_server)
    _break_fts(path)
    db = Database(path)
    _add_article(db, "トリガーが無い間に追加した記事")
    # 元に戻す
    conn = sqlite3.connect(path)
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
    ver = conn.execute("PRAGMA schema_version").fetchone()[0]
    conn.execute("PRAGMA writable_schema = ON")
    conn.execute("UPDATE sqlite_master SET sql = replace(sql, 'kiji_no_fts5(', 'fts5(') WHERE name = 'article_fts'")
    conn.execute(f"PRAGMA schema_version = {ver + 1}")
    conn.commit()
    conn.close()
    db = Database(path)
    assert _triggers(db) == {"article_fts_ins", "article_fts_upd", "article_fts_del"}
    assert search.pending_count(db) >= db.one("SELECT COUNT(*) AS n FROM articles")["n"]
    search.refresh(db)
    assert db.one("SELECT rowid FROM article_fts WHERE article_fts MATCH '\"トリガーが無い間\"'")


class _ConnWrapper:
    """CREATE VIRTUAL TABLE の直前に別のプロセスが表を作った(already exists で失敗した)ことを再現する。"""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, *args):
        if sql.startswith("CREATE VIRTUAL TABLE"):
            self._conn.execute("CREATE VIRTUAL TABLE article_fts USING fts5(title, body, tokenize = 'trigram')")
            raise sqlite3.OperationalError("table article_fts already exists")
        return self._conn.execute(sql, *args)


def test_setup_concurrent_create_is_not_reported_as_unavailable(tmp_path):
    db = Database(tmp_path / "news.db")
    with db.connect() as conn:
        conn.executescript("DROP TRIGGER article_fts_ins; DROP TRIGGER article_fts_upd; DROP TRIGGER article_fts_del;"
                           "DROP TABLE article_fts;")
        assert search.setup(_ConnWrapper(conn)) is True
    assert _triggers(db) == {"article_fts_ins", "article_fts_upd", "article_fts_del"}
    assert search.available(db)


# --- 4. 表示の前のミュートの判定がロックを取れないとき -------------------------------------------

def test_mute_refresh_lock_does_not_break_pages(tmp_path, settings, feed_server, monkeypatch):
    path = tmp_path / "news.db"
    db = Database(path)
    uid, ids = _setup(db, settings, feed_server)
    mute.set_words(db, uid, ["ロック中の語"])
    aid = _add_article(db, "ロック中の語を含む記事", feed_like="%pc.xml")
    monkeypatch.setattr(mute, "QUIET_BUSY_MS", 100)
    monkeypatch.setattr(mute, "_quiet_skip_until", 0.0)
    app = create_app(settings, db)
    other = sqlite3.connect(path, isolation_level=None)
    with TestClient(app) as c:
        _login(c)
        other.execute("BEGIN IMMEDIATE")  # 定期ジョブなどが書き込み中
        try:
            for url in ("/", "/?view=all", "/muted", "/search?q=%E8%A8%98%E4%BA%8B"):
                t0 = time.monotonic()
                r = c.get(url)
                assert r.status_code == 200, url
                assert time.monotonic() - t0 < 10, url  # ロックを 30 秒待たない
            assert aid in _shown(c.get("/?view=all").text)  # 判定はまだ(今の mute_hits のまま表示する)
            # 待つ時間は、その間だけ短くする
            with pytest.raises(sqlite3.OperationalError):
                mute.refresh(db, busy_ms=50)
            assert db.one("PRAGMA busy_timeout")[0] == 30000
        finally:
            other.execute("ROLLBACK")
            other.close()
        monkeypatch.setattr(mute, "_quiet_skip_until", 0.0)
        assert aid not in _shown(c.get("/?view=all").text)  # ロックが空けば判定する


# --- 5. 一覧の下に出す「ミュートで表示しなかった記事」の数 -----------------------------------------

def test_muted_count_matches_the_view(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c, "/settings")
        # Apache の記事は脆弱性まとめに回して一覧に出ないので数えない
        c.post("/settings/mute", data={"csrf": token, "words": "鍋\nApache\nRTX"})
        assert "表示しなかった記事が 2 件" in c.get("/").text
        c.post(f"/api/articles/{ids[FOOD]}/state", json={"read": True}, headers={"X-CSRF-Token": token})
        assert db.one("SELECT read_at FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, ids[FOOD]))[0]
        # 未読の一覧では既読の記事を数えない。すべての記事の一覧では数える
        assert "表示しなかった記事が 1 件" in c.get("/").text
        assert "表示しなかった記事が 2 件" in c.get("/?view=all").text
        # 脆弱性ニュースをまとめない利用者は、脆弱性ニュースも数える
        db.execute("UPDATE users SET vuln_digest = 0 WHERE id = ?", (uid,))
        assert "表示しなかった記事が 3 件" in c.get("/?view=all").text
        # 確認用の画面はこれまでどおりすべて(既読も)
        assert "ミュートで隠した記事 3 件" in c.get("/muted").text


# --- 6. 空白の連続 -----------------------------------------------------------------------

def test_phrase_word_matches_runs_of_spaces(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    a1 = _add_article(db, "Big   Sale  today")
    a2 = _add_article(db, "見出し", "お知らせ:\n大 \u3000 セール の予定")
    a3 = _add_article(db, "Big\nSale は見出しと本文をまたがない", "")
    mute.set_words(db, uid, ["big sale", "大 セール"])
    hits = {r[0] for r in db.query("SELECT article_id FROM mute_hits WHERE user_id = ?", (uid,))}
    assert {a1, a2} <= hits
    assert mute.matched(mute.words_from("big sale"), "Big \t Sale") == "big sale"
    assert a3 in hits  # 見出しの中の改行も空白として扱う
    # 本文冒頭と見出しはまたがない
    assert mute.matched(["a b"], "xa", "b") is None


def test_norm_text_rebuilt_once_after_upgrade(tmp_path):
    path = tmp_path / "old.db"
    db = Database(path)
    with db.connect() as conn:
        for i, (title, norm) in enumerate([("Big  Sale", "big  sale\n\n"), ("ふつう", "ふつう\n\n本文"),
                                           ("multi\nline", "multi\nline\n\n")]):
            conn.execute("INSERT INTO articles(url_key, url, title, published_at, fetched_at, text_snippet, norm_text) "
                         "VALUES (?,?,?,?,?,?,?)", (f"k{i}", f"https://example.jp/{i}", title, now_iso(), now_iso(),
                                                    "本文" if i == 1 else "", norm))
        conn.execute("DELETE FROM app_settings WHERE key = 'mute_norm_ver'")
    db = Database(path)
    norm = {r["title"]: r["norm_text"] for r in db.query("SELECT title, norm_text FROM articles")}
    # 作り方が変わる記事だけ作り直す
    assert norm == {"Big  Sale": None, "ふつう": "ふつう\n\n本文", "multi\nline": None}
    assert mute.refresh(db) == 2
    assert db.one("SELECT norm_text FROM articles WHERE title = 'Big  Sale'")[0] == "big sale\n\n"
    db.execute("UPDATE articles SET norm_text = 'x  y\n\n' WHERE title = 'ふつう'")
    Database(path)  # 2 回目は作り直さない
    assert db.one("SELECT norm_text FROM articles WHERE title = 'ふつう'")[0] == "x  y\n\n"


# --- 7. ミュートした記事は AI で採点しない -----------------------------------------------------

def test_muted_articles_are_not_ai_scored(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    db.execute("UPDATE users SET vuln_digest = 0 WHERE id = ?", (uid,))
    mute.set_words(db, uid, ["鍋"])
    late = _add_article(db, "あとから来た鍋の記事")  # まだミュートの判定をしていない記事
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, created_at) SELECT ?, id, 'x', ? FROM feeds "
               "WHERE url LIKE '%car.xml' AND id NOT IN (SELECT feed_id FROM subscriptions WHERE user_id = ?)",
               (uid, now_iso(), uid))
    fake = SimpleNamespace(messages=_FakeMessages(), beta=SimpleNamespace(messages=_FakeMessages()))
    s = dataclasses.replace(settings, ai_enabled=True)
    res = recommend.rescore_user(db, uid, s, client=fake)
    sent = {int(x) for call in fake.beta.messages.calls for x in re.findall(r'"id": (\d+)', call["messages"][0]["content"])}
    assert ids[FOOD] not in sent and late not in sent and ids[RTX] in sent
    assert res["ai_scored"] == len(sent)
    # ローカル判定のスコアは付ける
    row = db.one("SELECT score, ai_scored_at FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, ids[FOOD]))
    assert row["score"] is not None and row["ai_scored_at"] is None


# --- 8. 語数の上限・ミュートの印の表記 --------------------------------------------------------

def test_too_many_terms_notice_and_marker_spelling(db, settings, feed_server):
    uid, ids = _setup(db, settings, feed_server)
    assert search.split_terms(" ".join(f"w{i}" for i in range(9))) == ([f"w{i}" for i in range(8)], True)
    assert search.split_terms(" ".join(f"w{i}" for i in range(8)))[1] is False
    assert search.split_terms("a a a a a a a a a")[1] is False  # 重なった語は数えない
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        page = _search(c, " ".join(["RTX"] + [f"x{i}" for i in range(8)]))
        assert "最初の 8 語で検索しました" in page
        assert "最初の 8 語" not in _search(c, "RTX 5090")
        mute.set_words(db, uid, ["ＲＴＸ　5090"])
        page = _search(c, "rtx")
        assert "ミュートする語「ＲＴＸ 5090」を含みます" in page


# --- 画面を開いたときの脆弱性の判定も、ロック待ちで画面をエラーにしない ------------------------------

def test_vuln_classify_lock_does_not_break_pages(tmp_path, settings, feed_server):
    path = tmp_path / "news.db"
    db = Database(path)
    _setup(db, settings, feed_server)
    aid = _add_article(db, "Apache の脆弱性 CVE-2026-9999 に関する注意喚起", feed_like="%pc.xml")
    db.execute("UPDATE articles SET vuln = NULL, vuln_ver = NULL WHERE id = ?", (aid,))  # 未判定
    app = create_app(settings, db)
    other = sqlite3.connect(path, isolation_level=None)
    with TestClient(app) as c:
        _login(c)
        other.execute("BEGIN IMMEDIATE")  # 定期ジョブなどが書き込み中
        try:
            for url in ("/", "/vuln"):
                t0 = time.monotonic()
                r = c.get(url)
                assert r.status_code == 200, url
                assert time.monotonic() - t0 < 10, url  # ロックを 30 秒待たない
            assert db.one("PRAGMA busy_timeout")[0] == 30000
        finally:
            other.execute("ROLLBACK")
            other.close()
        assert c.get("/").status_code == 200
    assert db.one("SELECT vuln FROM articles WHERE id = ?", (aid,))["vuln"] == 1  # ロックが空けば判定する
