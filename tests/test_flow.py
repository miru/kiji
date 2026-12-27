import asyncio
import json
import re
from types import SimpleNamespace

from fastapi.testclient import TestClient

from newsreader import adfilter, jobs, opml, recommend
from newsreader.app import create_app

from .conftest import give_key, make_user, opml_for


# --- 単体 ---------------------------------------------------------------------

def test_detect_ad():
    assert adfilter.detect_ad("【PR】お得なキャンペーン", "https://example.jp/a")
    assert adfilter.detect_ad("PR: 新サービスのご案内", "https://example.jp/a")
    assert adfilter.detect_ad("［広告］夏のセール", "https://example.jp/a")
    assert adfilter.detect_ad("普通の記事", "https://example.jp/a", ["Sponsored"])
    assert adfilter.detect_ad("普通の記事", "https://px.a8.net/svt/ejp?x=1")
    assert adfilter.detect_ad("PRESSの新製品", "https://example.jp/a") is None
    assert adfilter.detect_ad("PR TIMES が新機能を発表", "https://example.jp/a") is None
    assert adfilter.detect_ad("iPhone 18 Pro レビュー", "https://example.jp/a") is None


def test_clean_html_removes_ads_and_scripts():
    raw = """<p>本文<script>alert(1)</script></p>
    <img src="http://feeds.feedburner.com/~r/x/~4/abc" width="1" height="1">
    <div class="ad-box"><a href="https://px.a8.net/x"><img src="https://a8.net/b.gif"></a></div>
    <a href="https://example.jp/x" onclick="evil()">リンク</a>
    <img src="https://example.jp/photo.jpg" onerror="evil()">
    <iframe src="https://ads.example.com"></iframe>"""
    out = adfilter.clean_html(raw, "https://example.jp/")
    assert "script" not in out and "alert" not in out
    assert "feedburner" not in out and "a8.net" not in out and "iframe" not in out
    assert "onclick" not in out and "onerror" not in out
    assert 'href="https://example.jp/x"' in out and "photo.jpg" in out
    assert 'rel="noopener noreferrer nofollow"' in out


def test_opml_parse_dedup_and_skip(db, feed_server):
    uid = make_user(db)
    res = opml.import_opml(db, uid, opml_for(feed_server))
    assert len(res.added) == 4
    assert len(res.duplicates) == 1
    assert any("メシウマ" in s for s in res.skipped)
    again = opml.import_opml(db, uid, opml_for(feed_server))
    assert len(again.added) == 0 and len(again.already) == 4
    exported = opml.export_opml(db, uid, "sato")
    assert "security.xml" in exported and "IT Security" in exported


def test_opml_rejects_entities(db):
    uid = make_user(db)
    evil = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><opml><body/></opml>'
    try:
        opml.import_opml(db, uid, evil)
    except ValueError:
        return
    raise AssertionError("should reject DOCTYPE")


# --- 取得からおすすめ・閲覧まで -------------------------------------------------

def _login(client, username="sato", password="correct-horse-1"):
    r = client.post("/login", data={"username": username, "password": password, "next": "/"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return r


def _csrf(client, path="/"):
    html = client.get(path).text
    return re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)


def test_full_flow(db, settings, feed_server):
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    db.execute("UPDATE users SET interest_profile = ? WHERE id = ?",
               ("情報セキュリティ(脆弱性、ランサムウェア、注意喚起)、PCパーツ(GPU、レビュー)、電気自動車", uid))
    detail = asyncio.run(jobs.run_cycle(db, settings, force=True))
    assert detail["feeds"] == 4 and detail["failed"] == 1

    gone = db.one("SELECT status, last_error FROM feeds WHERE url LIKE '%gone.xml'")
    assert gone["status"] == "error" and "404" in gone["last_error"]

    arts = {r["title"]: r for r in db.query("SELECT * FROM articles")}
    assert len(arts) == 7  # sec2 は 2 フィードに出るが 1 件にまとまる
    sec2 = [a for t, a in arts.items() if "Apache" in t][0]
    assert db.one("SELECT COUNT(*) AS n FROM article_feeds WHERE article_id = ?", (sec2["id"],))["n"] == 2
    assert "utm_source" not in sec2["url"]
    assert arts["【PR】今だけ半額!最強セキュリティソフトのご案内"]["is_ad"] == 1
    assert [a for t, a in arts.items() if t.startswith("Sponsored by")][0]["is_ad"] == 1
    for a in arts.values():
        assert "<script" not in a["summary_html"] and "a8.net" not in a["summary_html"] and "feedburner" not in a["summary_html"]

    scores = {r["title"]: r["score"] for r in db.query(
        "SELECT a.title, ua.score FROM user_articles ua JOIN articles a ON a.id = ua.article_id WHERE ua.user_id = ? AND a.is_ad = 0", (uid,))}
    # 脆弱性ニュースは「脆弱性まとめ」に回すので(既定)、おすすめの採点をしない
    assert all(v is not None for t, v in scores.items() if "脆弱性" not in t)
    assert scores["Apache の脆弱性 CVE-2026-0001 に関する注意喚起"] is None
    food = scores["料理レシピ特集:冬の鍋料理10選"]
    assert scores["ランサムウェア攻撃で国内企業のサーバが暗号化、JPCERTが注意喚起"] > food
    assert scores["RTX 5090 レビュー:4K ゲーミング性能を検証"] > food

    app = create_app(settings, db)
    with TestClient(app) as client:
        assert client.get("/", follow_redirects=False).status_code == 303  # 未ログイン
        _login(client)
        home = client.get("/").text
        assert "あなたへのおすすめ" in home
        assert "ランサムウェア" in home
        assert "今だけ半額" not in home  # 広告は一覧に出ない
        assert "広告と判定して非表示にした記事が 2 件" in home
        assert "今だけ半額" in client.get("/?view=ads").text

        token = _csrf(client)
        aid = sec2["id"]
        # CSRF なしは拒否
        assert client.post(f"/api/articles/{aid}/state", json={"starred": True}).status_code == 403
        r = client.post(f"/api/articles/{aid}/state", json={"starred": True, "feedback": 1}, headers={"X-CSRF-Token": token})
        assert r.json() == {"starred": True, "later_done": False, "feedback": 1, "read": False, "hidden": False,
                            "later_count": 1}
        assert "Apache" in client.get("/?view=starred").text

        # 記事を開くと既読になり、本文取得で広告・ナビが除かれる
        page = client.get(f"/a/{aid}")
        assert page.status_code == 200 and "Apache" in page.text
        assert 'class="back-fab js-back"' in page.text  # 常に表示する「一覧に戻る」ボタン
        # 上部には「一覧に戻る」ボタンと「元記事を開く」ボタン(下部の「元記事を開く」も残す)
        top = page.text.split('<nav class="reader-top"', 1)[1].split("</nav>", 1)[0]
        assert 'class="btn small js-back"' in top and "一覧に戻る" in top
        assert 'class="btn small reader-top-open"' in top and "元記事を開く" in top
        assert 'target="_blank" rel="noopener noreferrer"' in top
        assert 'class="reader-foot"' in page.text and "元記事を開く(" in page.text.split('class="reader-foot"', 1)[1]  # 下部も残す
        assert db.one("SELECT read_at FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, aid))["read_at"]
        full = client.post(f"/api/articles/{aid}/full", headers={"X-CSRF-Token": token}).json()
        assert full["ok"], full
        assert "本文の段落" in full["html"]
        assert "広告枠" not in full["html"] and "スポンサーリンク" not in full["html"] and "メニュー" not in full["html"]

        # 設定・管理画面
        assert "購読フィード" in client.get("/settings").text
        admin = client.get("/admin").text
        assert "フィードの状態" in admin and "HTTP 404" in admin
        exported = client.get("/settings/opml/export")
        assert exported.status_code == 200 and "car.xml" in exported.text


def test_user_isolation_and_admin_issue(db, settings, feed_server):
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    app = create_app(settings, db)
    with TestClient(app) as admin:
        _login(admin)
        token = _csrf(admin, "/admin")
        r = admin.post("/admin/users/create", data={"username": "taro", "display_name": "太郎", "password": "correct-horse-1",
                                                    "csrf": token})
        temp = re.search(r'<code class="temp">([^<]+)</code>', r.text).group(1)

    with TestClient(app) as user:
        _login(user, "taro", temp)
        # 初回はパスワード変更を強制
        assert user.get("/", follow_redirects=False).headers["location"] == "/password"
        token = _csrf(user, "/password")
        r = user.post("/password", data={"current": temp, "new": "taro-new-password", "confirm": "taro-new-password", "csrf": token},
                      follow_redirects=False)
        assert r.status_code == 303
        home = user.get("/").text
        assert "まだ購読しているフィードがありません" in home
        # 他の利用者の記事は読めない
        aid = db.one("SELECT id FROM articles LIMIT 1")["id"]
        assert user.get(f"/a/{aid}").status_code == 404
        # 管理画面には入れない
        assert user.get("/admin").status_code == 403


def test_login_lockout(db, settings):
    make_user(db)
    app = create_app(settings, db)
    with TestClient(app) as c:
        for _ in range(5):
            c.post("/login", data={"username": "sato", "password": "wrong"})
        r = c.post("/login", data={"username": "sato", "password": "correct-horse-1"})
        assert "しばらく待って" in r.text


class _FakeMessages:
    def __init__(self):
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        payload = json.loads("[" + ",".join(
            line for line in kw["messages"][0]["content"].splitlines() if line.startswith("{")) + "]")
        items = [{"id": p["id"], "score": 90 if ("脆弱性" in p["title"] or "ランサム" in p["title"]) else 10,
                  "reason": "テスト理由"} for p in payload]
        return SimpleNamespace(stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=json.dumps({"items": items}, ensure_ascii=False))])


def test_ai_scoring_with_fake_client(db, settings, feed_server):
    import dataclasses
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    # 脆弱性ニュースも通常どおり採点する設定(まとめない)で確かめる
    db.execute("UPDATE users SET vuln_digest = 0 WHERE id = ?", (uid,))
    fake = SimpleNamespace(messages=_FakeMessages(), beta=SimpleNamespace(messages=_FakeMessages()))
    s = dataclasses.replace(settings, ai_enabled=True, anthropic_model="claude-opus-5-5")
    res = recommend.rescore_user(db, uid, s, client=fake)
    assert res["ai_scored"] == 5
    call = fake.beta.messages.calls[0]
    assert call["fallbacks"] == "default" and call["model"] == "claude-opus-5-5"
    assert call["output_config"]["format"]["type"] == "json_schema"
    rows = {r["title"]: r for r in db.query(
        "SELECT a.title, ua.ai_score, ua.ai_reason, ua.score FROM user_articles ua JOIN articles a ON a.id = ua.article_id WHERE ua.user_id = ? AND a.is_ad = 0", (uid,))}
    assert rows["Apache の脆弱性 CVE-2026-0001 に関する注意喚起"]["ai_score"] == 90
    assert rows["料理レシピ特集:冬の鍋料理10選"]["ai_score"] == 10
    # 2 回目は未判定がないので呼ばない(1 回目はフィードごとに分けて呼ぶので、呼んだ回数は 1 回目のまま)
    first_calls = len(fake.beta.messages.calls)
    recommend.rescore_user(db, uid, s, client=fake)
    assert len(fake.beta.messages.calls) == first_calls


def test_favicon(db, settings):
    app = create_app(settings, db)
    with TestClient(app) as c:
        r = c.get("/favicon.ico")
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/x-icon"
        assert r.content[:4] == b"\x00\x00\x01\x00"
        login = c.get("/login").text
        assert 'href="/favicon.ico"' in login and 'href="/static/icon.svg"' in login


def test_mark_read_on_scroll(db, settings, feed_server):
    uid = make_user(db)
    other = make_user(db, "hanako", admin=False)
    opml.import_opml(db, uid, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    ids = [r["id"] for r in db.query("SELECT id FROM articles WHERE is_ad = 0 ORDER BY id")]
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        home = c.get("/").text
        assert 'data-scroll-read="1"' in home  # 既定はオン
        assert "scroll-read-spacer" in home  # 最後の記事まで送れるように一覧の下に空白を置く
        assert 'data-folder="IT Security"' in home
        token = _csrf(c)
        assert c.post("/api/mark-read", json={"ids": ids[:2]}).status_code == 403  # CSRF なしは拒否
        # 存在しない記事 ID は無視し、既読にした件数とフォルダごとの未読数を返す
        r = c.post("/api/mark-read", json={"ids": [ids[0], ids[1], 999999], "counts": True},
                   headers={"X-CSRF-Token": token}).json()
        assert r["count"] == 2
        assert isinstance(r["unread"], dict) and "IT Security" in r["unread"]
        read = {x["article_id"]: x["read_at"] for x in db.query(
            "SELECT article_id, read_at FROM user_articles WHERE user_id = ? AND read_at IS NOT NULL", (uid,))}
        assert set(read) == {ids[0], ids[1]}
        # すでに既読の記事は数えず、既読にした時刻も変えない
        r = c.post("/api/mark-read", json={"ids": [ids[0], ids[2]]}, headers={"X-CSRF-Token": token}).json()
        assert r["count"] == 1 and r["unread"] is None
        assert db.one("SELECT read_at FROM user_articles WHERE user_id = ? AND article_id = ?",
                      (uid, ids[0]))["read_at"] == read[ids[0]]
        assert c.post("/api/mark-read", json={"ids": ["x"]}, headers={"X-CSRF-Token": token}).status_code == 400

        # 設定でオフにできる
        assert 'name="scroll_read"' in c.get("/settings").text
        stoken = _csrf(c, "/settings")
        assert c.post("/settings/reading", data={"csrf": stoken}, follow_redirects=False).status_code == 303
        off = c.get("/").text
        assert 'data-scroll-read="0"' in off and "scroll-read-spacer" not in off
        c.post("/settings/reading", data={"csrf": stoken, "scroll_read": "1"})
        assert 'data-scroll-read="1"' in c.get("/").text

    # 購読していない利用者からは既読にできない
    db.execute("UPDATE users SET must_change_password = 0 WHERE id = ?", (other,))
    with TestClient(app) as c2:
        _login(c2, "hanako")
        r = c2.post("/api/mark-read", json={"ids": ids}, headers={"X-CSRF-Token": _csrf(c2)}).json()
        assert r["count"] == 0
        assert db.one("SELECT COUNT(*) AS n FROM user_articles WHERE user_id = ?", (other,))["n"] == 0


def test_migration_adds_scroll_read_column(tmp_path):
    import sqlite3
    from newsreader.db import Database
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE,
        display_name TEXT NOT NULL DEFAULT '', password_hash TEXT NOT NULL, is_admin INTEGER NOT NULL DEFAULT 0,
        is_active INTEGER NOT NULL DEFAULT 1, must_change_password INTEGER NOT NULL DEFAULT 0,
        interest_profile TEXT NOT NULL DEFAULT '', profile_updated_at TEXT, created_at TEXT NOT NULL)""")
    conn.execute("INSERT INTO users(username, password_hash, created_at) VALUES ('old', 'x', '2026-01-01')")
    conn.commit()
    conn.close()
    db = Database(path)
    row = db.one("SELECT mark_read_on_scroll, translate_titles, translate_body_auto FROM users WHERE username = 'old'")
    assert (row["mark_read_on_scroll"], row["translate_titles"], row["translate_body_auto"]) == (1, 1, 0)
    Database(path)  # 2 回目は何もしない


# --- 日本語翻訳 -----------------------------------------------------------------

def test_detect_lang():
    from newsreader.translate import detect_lang
    assert detect_lang("Apple announces new MacBook Pro with M6 chip") == "foreign"
    assert detect_lang("アップルが M6 搭載の新型 MacBook Pro を発表") == "ja"
    assert detect_lang("RTX 5090 レビュー:4K ゲーミング性能を検証") == "ja"
    assert detect_lang("苹果发布新款笔记本电脑") == "foreign"  # 仮名のない中国語
    assert detect_lang("CVE-2026-0001") == "ja"  # 文字が少ないものは訳さない


class _FakeStream:
    def __init__(self, resp):
        self.resp = resp

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get_final_message(self):
        return self.resp


class _FakeTranslator:
    """見出しは messages.create、本文は messages.stream で呼ばれる。"""

    def __init__(self):
        self.create_calls, self.stream_calls = [], []
        self.messages = self
        self.beta = SimpleNamespace(messages=self)

    def create(self, **kw):
        self.create_calls.append(kw)
        text = kw["messages"][0]["content"]
        items = [{"id": json.loads(l)["id"], "title_ja": "訳:" + json.loads(l)["title"]}
                 for l in text.splitlines() if l.startswith("{")]
        return SimpleNamespace(stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=json.dumps({"items": items}, ensure_ascii=False))])

    def stream(self, **kw):
        self.stream_calls.append(kw)
        out = {"title_ja": "本文から訳した見出し",
               "html": '<p>翻訳された本文<script>alert(1)</script></p><p><a href="https://example.com/x" onclick="evil()">リンク</a></p>'}
        return _FakeStream(SimpleNamespace(stop_reason="end_turn",
                                           content=[SimpleNamespace(type="text", text=json.dumps(out, ensure_ascii=False))]))


def _foreign_setup(db):
    from newsreader.db import now_iso
    uid = make_user(db)
    fid = db.execute("INSERT INTO feeds(url, title, status, created_at) VALUES (?,?,?,?)",
                     ("https://example.com/en.xml", "English News", "ok", now_iso()))
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, title, created_at) VALUES (?,?,?,?,?)",
               (uid, fid, "World", "", now_iso()))
    ids = {}
    for key, title, snippet in [
        ("en", "Apple announces new MacBook Pro with M6 chip", "Apple today announced a new laptop."),
        ("ja", "国内のニュース記事です", "日本語の本文です。"),
    ]:
        aid = db.execute(
            "INSERT INTO articles(url, url_key, title, published_at, fetched_at, summary_html, text_snippet) VALUES (?,?,?,?,?,?,?)",
            (f"https://example.com/{key}", f"example.com/{key}", title, now_iso(), now_iso(), f"<p>{snippet}</p>", snippet))
        db.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)", (aid, fid, key))
        ids[key] = aid
    return uid, ids


def test_translate_titles_and_body(db, settings, monkeypatch):
    import dataclasses
    from newsreader import translate
    uid, ids = _foreign_setup(db)
    s = dataclasses.replace(settings, ai_enabled=True, anthropic_model="claude-opus-5-5")
    fake = _FakeTranslator()
    assert translate.translate_titles(db, s, client=fake) == 1  # 日本語の記事は訳さない
    assert fake.create_calls[0]["fallbacks"] == "default"
    row = db.one("SELECT lang, title_ja FROM articles WHERE id = ?", (ids["en"],))
    assert row["lang"] == "foreign" and row["title_ja"] == "訳:Apple announces new MacBook Pro with M6 chip"
    assert db.one("SELECT lang, title_ja FROM articles WHERE id = ?", (ids["ja"],))["title_ja"] is None
    assert translate.translate_titles(db, s, client=fake) == 0  # 翻訳済みは再度訳さない
    assert len(fake.create_calls) == 1

    r = translate.translate_article(db, ids["en"], uid, s, client=fake)
    assert r["ok"] and not r["cached"]
    assert "翻訳された本文" in r["html"] and "<script" not in r["html"] and "onclick" not in r["html"]
    assert fake.stream_calls[0]["output_config"]["format"]["type"] == "json_schema"
    again = translate.translate_article(db, ids["en"], uid, s, client=fake)
    assert again["cached"] and len(fake.stream_calls) == 1  # 保存した翻訳を再利用する
    # 本文が変わったら訳し直す
    db.execute("UPDATE articles SET full_html = '<p>Full text</p>', full_status = 'ok' WHERE id = ?", (ids["en"],))
    assert translate.cached_translation(db, ids["en"]) is None
    assert not translate.translate_article(db, ids["en"], uid, s, client=fake)["cached"]
    assert len(fake.stream_calls) == 2
    # 1 日の上限
    s1 = dataclasses.replace(s, translate_daily_limit=2)
    db.execute("UPDATE articles SET full_html = '<p>Changed</p>' WHERE id = ?", (ids["en"],))
    assert "24 時間" in translate.translate_article(db, ids["en"], uid, s1, client=fake)["message"]

    # 画面: 一覧は訳した見出しと原題、記事画面は翻訳ボタン(日本語の記事には出さない)
    monkeypatch.setattr(translate.recommend, "_client", lambda settings: fake)
    give_key(db, s, uid)
    app = create_app(s, db)
    with TestClient(app) as c:
        _login(c)
        home = c.get("/?view=all").text
        assert "訳:Apple announces" in home and 'class="orig-title"' in home
        page = c.get(f"/a/{ids['en']}").text
        assert "js-translate" in page and "原題: Apple announces" in page
        assert "js-translate" not in c.get(f"/a/{ids['ja']}").text
        token = _csrf(c)
        assert c.post(f"/api/articles/{ids['en']}/translate").status_code == 403  # CSRF なし
        db.execute("DELETE FROM translation_log")
        r = c.post(f"/api/articles/{ids['en']}/translate", headers={"X-CSRF-Token": token}).json()
        assert r["ok"] and "翻訳された本文" in r["html"]
        # 設定で見出しの翻訳をオフにすると原文の見出しに戻る
        st = _csrf(c, "/settings")
        c.post("/settings/reading", data={"csrf": st, "scroll_read": "1"})
        home = c.get("/?view=all").text
        assert "訳:Apple" not in home and "Apple announces new MacBook Pro" in home
        c.post("/settings/reading", data={"csrf": st, "scroll_read": "1", "translate_titles": "1", "translate_body_auto": "1"})
        assert 'data-auto-translate="1"' in c.get(f"/a/{ids['en']}").text


def test_translate_without_api_key(db, settings):
    from newsreader import translate
    uid, ids = _foreign_setup(db)
    assert translate.translate_titles(db, settings) == 0  # API キーなしでは何もしない
    r = translate.translate_article(db, ids["en"], uid, settings)
    assert not r["ok"] and "API キー" in r["message"]
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        page = c.get(f"/a/{ids['en']}").text
        assert "js-translate" in page and "disabled" in page.split("js-translate", 1)[1].split(">", 1)[0]


def test_mark_all_read(db, settings, feed_server):
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    app = create_app(settings, db)

    def unread(folder=None):
        sql = """SELECT COUNT(DISTINCT a.id) AS n FROM articles a JOIN article_feeds af ON af.article_id = a.id
                 JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
                 LEFT JOIN user_articles ua ON ua.article_id = a.id AND ua.user_id = ?
                 WHERE a.is_ad = 0 AND ua.read_at IS NULL
                   AND COALESCE(a.vuln, 0) = 0""" + (" AND s.folder = ?" if folder else "")  # 脆弱性はまとめに回る
        return db.one(sql, (uid, uid, folder) if folder else (uid, uid))["n"]

    with TestClient(app) as c:
        _login(c)
        sec = unread("IT Security")
        total = unread()
        assert 0 < sec < total
        page = c.get("/?folder=IT%20Security").text
        assert f"すべて既読にする({sec} 件)" in page and "IT Security" in page
        # フォルダの一覧では、見出しの横(おすすめより上)に 1 つだけ出す
        assert page.count("すべて既読にする(") == 1
        head = page.split('class="page-head"', 1)[1].split("</h1>", 1)[1].split("<section", 1)[0]
        assert f"すべて既読にする({sec} 件)" in head
        home = c.get("/").text  # 全体の一覧では、これまでどおり記事一覧の見出しの横
        assert home.count("すべて既読にする(") == 1
        assert "すべて既読にする(" not in home.split('class="page-head"', 1)[1].split("<section", 1)[0]
        feed_id = db.one("SELECT id FROM feeds WHERE url LIKE '%security.xml'")["id"]
        fpage = c.get(f"/?feed={feed_id}").text  # フィードの一覧も見出しの横
        assert fpage.count("すべて既読にする(") == 1
        assert "すべて既読にする(" in fpage.split('class="page-head"', 1)[1].split("<section", 1)[0]
        token = _csrf(c)
        upto = int(re.search(r'name="upto" value="(\d+)"', page).group(1))
        # CSRF なしは拒否
        assert c.post("/mark-all-read", data={"view": "unread", "has_folder": "1", "folder": "IT Security",
                                              "upto": upto}).status_code == 403
        r = c.post("/mark-all-read", data={"csrf": token, "view": "unread", "has_folder": "1", "folder": "IT Security",
                                           "upto": upto, "next": "/?folder=IT%20Security&view=unread"},
                   follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/?folder=IT%20Security&view=unread&msg=")
        assert unread("IT Security") == 0 and unread() == total - sec  # 他のフォルダは既読にしない
        assert "すべて既読にする" not in c.get("/?folder=IT%20Security").text
        # 表示した後に取得した記事は対象にしない
        r = c.post("/mark-all-read", data={"csrf": token, "view": "unread", "upto": 0, "next": "/"},
                   follow_redirects=False)
        assert unread() == total - sec
        # 外部サイトへは戻さない
        r = c.post("/mark-all-read", data={"csrf": token, "view": "unread", "upto": upto, "next": "https://evil.example/"},
                   follow_redirects=False)
        assert r.headers["location"].startswith("/?msg=") and unread() == 0


def test_rename_user_cli(db, settings, monkeypatch, capsys):
    import pytest
    from newsreader import __main__ as cli
    monkeypatch.setattr(cli, "settings", settings)
    uid = make_user(db)
    make_user(db, "taro", admin=False)
    cli.main(["rename-user", "sato", "admin"])
    assert db.one("SELECT username, is_admin FROM users WHERE id = ?", (uid,))["username"] == "admin"
    with pytest.raises(SystemExit):
        cli.main(["rename-user", "admin", "taro"])  # 既存の名前には変えられない
    with pytest.raises(SystemExit):
        cli.main(["rename-user", "nobody", "x"])
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c, "admin")
        assert c.get("/admin").status_code == 200
