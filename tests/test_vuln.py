"""脆弱性ニュースのまとめ。"""
import asyncio
import dataclasses
import json
import re
from types import SimpleNamespace

from fastapi.testclient import TestClient

from newsreader import jobs, opml, vuln
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import give_key, make_user, opml_for
from .test_flow import _csrf, _login

APACHE = "Apache の脆弱性 CVE-2026-0001 に関する注意喚起"


def test_classify():
    yes = [
        ("Apache の脆弱性 CVE-2026-0001 に関する注意喚起", ""),
        ("Critical Fortinet FortiOS flaw exploited in attacks", ""),
        ("Google fixes actively exploited Chrome zero-day", ""),
        ("Microsoft December 2026 Patch Tuesday fixes 60 bugs", ""),
        ("CISA adds two flaws to KEV catalog", ""),
        ("WordPress プラグインにリモートコード実行の問題", ""),
        ("「Chrome 143」のセキュリティアップデートが公開", ""),
        ("JVN#12345678: 製品Xにおけるクロスサイトスクリプティング", ""),
        ("OpenSSL 3.6.1 fixes two issues", "This release fixes CVE-2026-1234 (high severity)."),
        ("ＣＶＥ－２０２６－１２３４５の詳細", ""),  # 全角
        ("Chromeのzero-dayを修正", ""),
        ("「Chrome 143」を公開", "Googleは最新版をリリースし、脆弱性CVE-2026-1301などを修正した。"),
    ]
    no = [
        ("ランサムウェア攻撃で国内企業のサーバが暗号化、JPCERTが注意喚起", "脆弱性を悪用したランサムウェア攻撃が相次いでいる。"),
        ("RTX 5090 レビュー:4K ゲーミング性能を検証", ""),
        ("Bug fixes and performance improvements in Firefox 140", ""),
        ("新型EV「サンプルカーX」発表、航続距離600km", ""),
        ("Python 3.15 released", "New features include CVE-free better typing."),
    ]
    for title, snip in yes:
        assert vuln.classify(title, snip), title
    for title, snip in no:
        assert not vuln.classify(title, snip), title


def test_local_info():
    info = vuln.local_info("Critical flaw CVE-2026-1111 in Foo exploited in the wild", "CVSS v3.1 score: 9.8. Also CVE-2026-2222.")
    assert info["cves"] == ["CVE-2026-1111", "CVE-2026-2222"]
    assert info["cvss"] == 9.8 and info["severity"] == "critical" and info["exploited"]
    assert vuln.local_info("Foo bug", "CVSS 10.0")["cvss"] == 10.0
    assert vuln.cves("脆弱性CVE-2026-24858が判明、ＣＶＥ－２０２６－０００１も") == ["CVE-2026-24858", "CVE-2026-0001"]
    info = vuln.local_info("製品Yに脆弱性", "悪用されるおそれがある。CVSSv3 基本値 7.5")
    assert info["severity"] == "high" and not info["exploited"] and info["cves"] == []


def _row(id, title, published_at, snippet="", read=False, title_ja=None, lang="ja", feed="F", vuln_ai=None):
    return {"id": id, "title": title, "title_ja": title_ja, "lang": lang, "published_at": published_at,
            "text_snippet": snippet, "read_at": now_iso() if read else None, "feed_title": feed, "feed_id": 1,
            "url": f"https://example.jp/{id}", "starred": 0, "vuln_ai": vuln_ai}


class _Row(dict):
    def keys(self):  # sqlite3.Row と同じように使えるように
        return super().keys()


def test_build_digest_groups_by_day_and_cve():
    rows = [_Row(r) for r in [
        _row(1, "Foo に脆弱性 CVE-2026-1111", "2026-12-17T03:00:00+00:00", feed="A"),
        _row(2, "Critical Foo bug CVE-2026-1111 exploited in the wild", "2026-12-17T05:00:00+00:00", lang="foreign",
             title_ja="Foo の重大なバグ CVE-2026-1111 が悪用", feed="B"),
        _row(3, "Bar に脆弱性", "2026-12-17T06:00:00+00:00", feed="C", read=True),
        # 日本時間では 12/18 になる
        _row(4, "Foo に脆弱性 CVE-2026-1111(続報)", "2026-12-17T16:00:00+00:00", feed="A"),
    ]]
    days = vuln.build_digest(rows)
    assert [d["day"] for d in days] == ["2026-12-18", "2026-12-17"]
    d17 = days[1]
    assert len(d17["topics"]) == 2 and d17["unread"] == 2
    foo = d17["topics"][0]  # 未読・悪用ありが先
    assert foo["ids"] == [1, 2] and foo["exploited"] and foo["severity"] == "critical"
    assert foo["cves"] == ["CVE-2026-1111"] and foo["title"] == "Foo に脆弱性 CVE-2026-1111"  # 日本語の記事が代表
    assert d17["topics"][1]["read"]
    st = vuln.stats(days)
    assert st["topics"] == 3 and st["unread"] == 3 and st["exploited"] == 1
    assert vuln.highlights(days, 1)[0]["exploited"]
    # AI の製品名が同じなら、CVE 番号がなくてもまとめる
    ai = json.dumps({"is_vuln": True, "summary": "要約", "product": "Example Router", "severity": "high", "exploited": False})
    rows = [_Row(_row(5, "Router A に脆弱性", "2026-12-17T03:00:00+00:00", vuln_ai=ai)),
            _Row(_row(6, "Router A の脆弱性に修正版", "2026-12-17T04:00:00+00:00",
                      vuln_ai=ai.replace("Example Router", "example-router")))]
    t = vuln.build_digest(rows)[0]["topics"]
    assert len(t) == 1 and t[0]["summary"] == "要約" and t[0]["severity"] == "high" and t[0]["product"] == "Example Router"


def _setup(db, settings, feed_server):
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    return uid


def test_vuln_digest_flow(db, settings, feed_server):
    uid = _setup(db, settings, feed_server)
    apache = db.one("SELECT id, vuln, vuln_ver FROM articles WHERE title = ?", (APACHE,))
    assert apache["vuln"] == 1 and apache["vuln_ver"] == vuln.VERSION
    assert db.one("SELECT COUNT(*) AS n FROM articles WHERE vuln = 1")["n"] == 1  # ランサムウェアの事件報道は対象外
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        home = c.get("/").text
        # 一覧とおすすめからは外れ、まとめのカードに出る
        main_list = home.split('class="list-section"', 1)[1]
        assert APACHE not in main_list and "ランサムウェア" in home
        assert 'class="vuln-card"' in home and "脆弱性ニュース" in home and "/vuln#t-" in home
        assert re.search(r'data-vuln[^>]*>.*?<span class="count">1</span>', home, re.S)  # サイドバーの未読数
        # フォルダの未読数にも数えない(IT Security はランサムウェアと料理の 2 件)
        assert re.search(r'data-folder="IT Security">\s*<span class="fname">IT Security</span>\s*<span class="count">2</span>', home)
        # フォルダの一覧でも外れ、フォルダのカードに出る
        folder = c.get("/?folder=car").text
        assert APACHE not in folder.split('class="list-section"', 1)[1]
        assert 'class="vuln-card"' not in folder  # まとめはフォルダの中には出さない
        # サイドバーではフォルダと同じ並び(フォルダ一覧の中)に置く
        side = home.split('class="side-folders"', 1)[1].split("</nav>", 1)[0]
        assert 'href="/vuln" data-vuln' in side and "data-vuln" not in home.split('class="side-folders"', 1)[0]
        # フィードを選んだ一覧には残る
        feed_id = db.one("SELECT id FROM feeds WHERE url LIKE '%security.xml'")["id"]
        assert APACHE in c.get(f"/?feed={feed_id}").text

        page = c.get("/vuln").text
        assert APACHE in page and "CVE-2026-0001" in page and "すべて既読にする(1 件)" in page
        assert page.count('class="vuln-item') == 1  # 2 フィードに出た同じ記事は 1 トピック
        assert "セキュリティニュース" in page or "クルマニュース" in page  # 先に取得したフィード
        assert "を有効にすると、記事ごと" in page  # AI なしの案内
        assert c.get("/vuln?days=30&view=all").status_code == 200

        # スクロール既読(まとめのトピック)で未読数が返る
        token = _csrf(c)
        r = c.post("/api/mark-read", json={"ids": [apache["id"]], "counts": True}, headers={"X-CSRF-Token": token})
        assert r.json()["vuln_unread"] == 0 and r.json()["count"] == 1
        page = c.get("/vuln").text
        assert "未読の脆弱性ニュースはありません" in page
        assert APACHE in c.get("/vuln?view=all").text
        assert 'class="vuln-card"' not in c.get("/").text

        # 「すべて既読にする」(view=vuln)は脆弱性の記事だけを既読にする
        db.execute("UPDATE user_articles SET read_at = NULL WHERE user_id = ?", (uid,))
        upto = db.one("SELECT MAX(id) AS m FROM articles")["m"]
        r = c.post("/mark-all-read", data={"csrf": token, "view": "vuln", "upto": upto, "next": "/vuln"},
                   follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/vuln?msg=")
        read = {row["title"] for row in db.query(
            "SELECT a.title FROM user_articles ua JOIN articles a ON a.id = ua.article_id "
            "WHERE ua.user_id = ? AND ua.read_at IS NOT NULL", (uid,))}
        assert read == {APACHE}

        # 設定でまとめをやめると、通常の一覧に戻る
        stoken = _csrf(c, "/settings")
        assert 'name="vuln_digest"' in c.get("/settings").text
        c.post("/settings/reading", data={"csrf": stoken, "scroll_read": "1", "translate_titles": "1"})
        assert db.one("SELECT vuln_digest FROM users WHERE id = ?", (uid,))["vuln_digest"] == 0
        home = c.get("/?view=all").text
        assert APACHE in home.split('class="list-section"', 1)[1] and 'class="vuln-card"' not in home
        assert "data-vuln" not in home
        # おすすめの候補にも戻る(ローカル判定で再計算)
        assert db.one("SELECT score FROM user_articles WHERE user_id = ? AND article_id = ?",
                      (uid, apache["id"]))["score"] is not None


class _FakeVulnMessages:
    def __init__(self):
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        payload = [json.loads(line) for line in kw["messages"][0]["content"].splitlines() if line.startswith("{")]
        items = [{"id": p["id"], "is_vuln": True, "summary": "Apache HTTP Server に深刻な脆弱性。修正版へ更新を",
                  "product": "Apache HTTP Server", "severity": "critical", "exploited": False} for p in payload]
        return SimpleNamespace(stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=json.dumps({"items": items}, ensure_ascii=False))])


def test_vuln_ai_annotation(db, settings, feed_server):
    _setup(db, settings, feed_server)
    fake = SimpleNamespace(messages=_FakeVulnMessages(), beta=SimpleNamespace(messages=_FakeVulnMessages()))
    s = dataclasses.replace(settings, ai_enabled=True, anthropic_model="claude-opus-5-5")
    assert vuln.ai_annotate(db, s, 7, client=fake) == 1
    call = fake.beta.messages.calls[0]
    assert call["output_config"]["format"]["schema"] == vuln.AI_SCHEMA and APACHE in call["messages"][0]["content"]
    assert vuln.ai_annotate(db, s, 7, client=fake) == 0  # 2 回目は呼ばない
    assert len(fake.beta.messages.calls) == 1
    give_key(db, s, db.one("SELECT id FROM users")["id"])
    app = create_app(s, db)
    with TestClient(app) as c:
        _login(c)
        page = c.get("/vuln").text
        assert "修正版へ更新を" in page and "緊急" in page and "Apache HTTP Server" in page
        assert "を有効にすると、記事ごと" not in page

    # AI が脆弱性の記事ではないと判断したものは外し、判定し直しても戻さない
    db.execute("UPDATE articles SET vuln_ai = ?, vuln = 0, vuln_ver = 0 WHERE title = ?",
               (json.dumps({"is_vuln": False}), APACHE))
    vuln.ensure_classified(db)
    assert db.one("SELECT vuln FROM articles WHERE title = ?", (APACHE,))["vuln"] == 0


def test_vuln_ai_skipped_without_key_or_users(db, settings, feed_server):
    uid = _setup(db, settings, feed_server)
    fake = SimpleNamespace(messages=_FakeVulnMessages(), beta=SimpleNamespace(messages=_FakeVulnMessages()))
    assert vuln.ai_annotate(db, settings, 7, client=fake) == 0  # キーなし
    s = dataclasses.replace(settings, ai_enabled=True)
    db.execute("UPDATE users SET vuln_digest = 0 WHERE id = ?", (uid,))
    assert vuln.ai_annotate(db, s, 7, client=fake) == 0  # まとめを使う利用者がいない
    db.execute("UPDATE users SET vuln_digest = 1 WHERE id = ?", (uid,))
    assert vuln.ai_annotate(db, dataclasses.replace(s, vuln_ai_daily_limit=0), 7, client=fake) == 0  # 上限 0
    assert not fake.beta.messages.calls and not fake.messages.calls


def test_migration_adds_vuln_columns(tmp_path):
    import sqlite3
    from newsreader.db import Database
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE articles (id INTEGER PRIMARY KEY, url_key TEXT NOT NULL UNIQUE, url TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '', author TEXT NOT NULL DEFAULT '', published_at TEXT NOT NULL, fetched_at TEXT NOT NULL,
        summary_html TEXT NOT NULL DEFAULT '', text_snippet TEXT NOT NULL DEFAULT '', image_url TEXT, full_html TEXT,
        full_status TEXT, full_fetched_at TEXT, is_ad INTEGER NOT NULL DEFAULT 0, ad_reason TEXT)""")
    conn.execute("""INSERT INTO articles(url_key, url, title, published_at, fetched_at)
                    VALUES ('k', 'https://example.jp/', 'Foo に脆弱性', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00')""")
    conn.commit()
    conn.close()
    db = Database(path)
    assert db.one("SELECT vuln FROM articles")["vuln"] is None
    assert vuln.ensure_classified(db) == 1 and db.one("SELECT vuln FROM articles")["vuln"] == 1
    assert vuln.ensure_classified(db) == 0
    Database(path)
