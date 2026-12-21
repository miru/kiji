"""注目語・ローカル判定の理由・関連記事のテスト。"""
import re
import time
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from newsreader import mute, recommend, related, search, terms, watch
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import make_user
from .test_flow import _csrf, _login


def _iso(hours_ago: float = 1.0) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).replace(microsecond=0).isoformat()


def _feed(db, name: str) -> int:
    return db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?,?,?)",
                      (f"http://example.invalid/{name}.xml", name, now_iso()))


def _sub(db, uid: int, fid: int, folder: str = "") -> None:
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, created_at) VALUES (?,?,?,?)",
               (uid, fid, folder, now_iso()))


_n = [0]


def _article(db, fid: int, title: str, snippet: str = "", hours_ago: float = 1.0, cluster_id=None,
             title_ja=None, lang=None) -> int:
    _n[0] += 1
    aid = db.execute(
        """INSERT INTO articles(url_key, url, title, title_ja, lang, published_at, fetched_at, text_snippet, cluster_id)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (f"k{_n[0]}-{time.time_ns()}", f"https://example.com/{_n[0]}", title, title_ja, lang, _iso(hours_ago), now_iso(),
         snippet, cluster_id))
    db.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)", (aid, fid, f"g{aid}"))
    return aid


def _picks(html: str) -> list[int]:
    return [int(x) for x in re.findall(r'<article class="pick[^"]*" data-id="(\d+)"', html)]


def _watch_tagged(html: str) -> set[int]:
    """「注目」の印が付いた記事の ID(おすすめのカードと一覧の行)。"""
    out = set()
    for m in re.finditer(r'<article class="(?:row|pick)[^"]*" data-id="(\d+)".*?</article>', html, re.S):
        if 'class="watch-tag"' in m.group(0):
            out.add(int(m.group(1)))
    return out


def _world(db):
    """利用者 2 人。sato は tech と car、suzuki は car だけを購読している。"""
    sato = make_user(db)
    suzuki = make_user(db, "suzuki", admin=False)
    tech, car, other = _feed(db, "tech"), _feed(db, "car"), _feed(db, "other")
    _sub(db, sato, tech, "IT")
    _sub(db, sato, car, "car")
    _sub(db, suzuki, car, "car")
    return sato, suzuki, tech, car, other


# --- 注目語 ---------------------------------------------------------------------

def test_watch_words_pin_badge_and_csrf(db, settings):
    sato, suzuki, tech, car, _ = _world(db)
    db.execute("UPDATE users SET interest_profile = ? WHERE id = ?", ("GPU と自作PC のベンチマーク", sato))
    gpu = [_article(db, tech, f"GPU ベンチマーク結果 その{i}", "自作PC 向けの GPU を比べた", hours_ago=i + 1) for i in range(3)]
    ev = _article(db, car, "新型EV「サンプルカーX」発表、航続距離600km", "電気自動車", hours_ago=5)
    recommend.rescore_user(db, sato, settings, use_ai=False)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c, "/settings")
        # CSRF なしは拒否(保存しない)
        assert c.post("/settings/watch", data={"words": "EV"}).status_code == 403
        assert db.one("SELECT watch_words FROM users WHERE id = ?", (sato,))["watch_words"] == ""
        home = c.get("/").text
        assert _watch_tagged(home) == set()

        r = c.post("/settings/watch", data={"csrf": token, "words": "  ｅｖ \n\nｅｖ\n"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].endswith("#watch")
        assert db.one("SELECT watch_words FROM users WHERE id = ?", (sato,))["watch_words"] == "ｅｖ"
        assert 'id="watch"' in c.get("/settings").text
        home = c.get("/").text
        # 全角・小文字で登録しても一致し、おすすめの先頭に出て、印が付く
        assert _picks(home)[0] == ev
        assert _watch_tagged(home) == {ev}
        assert 'class="watch-tag"' in c.get(f"/a/{ev}").text
        assert 'class="watch-tag"' not in c.get(f"/a/{gpu[0]}").text

        # 既読にした記事はおすすめの先頭に出さない
        c.post("/api/articles/%d/state" % ev, json={"read": True}, headers={"X-CSRF-Token": token})
        db.execute("UPDATE user_articles SET read_at = ? WHERE user_id = ? AND article_id = ?", (now_iso(), sato, ev))
        assert ev not in _picks(c.get("/").text)

    # ほかの利用者には印も先頭表示も付かない
    with TestClient(app) as c2:
        _login(c2, "suzuki")
        assert _watch_tagged(c2.get("/?view=all").text) == set()
    assert {r[0] for r in db.query("SELECT user_id FROM watch_hits")} == {sato}


def test_watch_pin_limit_and_unscored_articles(db, settings):
    sato, _, tech, car, _ = _world(db)
    db.execute("UPDATE users SET watch_words = ? WHERE id = ?", ("速報", sato))
    watch.set_words(db, sato, ["速報"])
    # 採点前(user_articles の行が無い)でも先頭に出す。件数は PICKS_MAX まで、フィードごとの上限も守る
    ids = [_article(db, tech if i % 2 else car, f"速報 その{i} の話題", hours_ago=i + 1) for i in range(10)]
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        picks = _picks(c.get("/").text)
    assert picks and set(picks) <= set(ids)
    assert len(picks) <= min(watch.PICKS_MAX, 4)  # 2 フィード × 1 フィード 2 件まで


def test_mute_wins_over_watch(db, settings):
    sato, _, tech, car, _ = _world(db)
    both = _article(db, car, "新型EV セール情報", "値引き")
    only = _article(db, car, "新型EV の試乗記", "走り")
    watch.set_words(db, sato, ["EV"])
    mute.set_words(db, sato, ["セール"])
    recommend.rescore_user(db, sato, settings, use_ai=False)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        home = c.get("/").text
        assert both not in _picks(home) and f'data-id="{both}"' not in home
        assert only in _picks(home)
        assert _watch_tagged(home) == {only}
        # 検索結果ではミュートの記事も出るが、注目の印は付けない
        res = c.get("/search", params={"q": "新型EV"}).text
        tagged = _watch_tagged(res)
        assert only in tagged and both not in tagged
    assert watch.marked_ids(db, sato, [db.one("SELECT * FROM articles WHERE id = ?", (both,))]) == set()


def test_watch_hits_follow_new_and_changed_articles(db, settings):
    sato, _, tech, _, _ = _world(db)
    watch.set_words(db, sato, ["量子"])
    a1 = _article(db, tech, "量子コンピュータの新しい成果")
    a2 = _article(db, tech, "天気の話")
    mute.refresh(db)
    hits = {r[0] for r in db.query("SELECT article_id FROM watch_hits WHERE user_id = ?", (sato,))}
    assert a1 in hits and a2 not in hits
    # 見出しが変わったら(訳が付いたときなど)判定し直す
    db.execute("UPDATE articles SET title_ja = ? WHERE id = ?", ("量子暗号の話", a2))
    db.execute("UPDATE articles SET title = ? WHERE id = ?", ("別の話", a1))
    mute.refresh(db)
    hits = {r[0] for r in db.query("SELECT article_id FROM watch_hits WHERE user_id = ?", (sato,))}
    assert hits == {a2}
    # 語を消すと消える
    watch.set_words(db, sato, [])
    assert db.one("SELECT COUNT(*) AS n FROM watch_hits")["n"] == 0


def test_watch_clean_limits():
    words, cut = watch.clean("\n".join(f"w{i}" for i in range(watch.MAX_WORDS + 5)))
    assert len(words) == watch.MAX_WORDS and cut


# --- ローカル判定の理由 -----------------------------------------------------------------

def test_terms_are_readable_words():
    got = [t[0] for t in terms.terms("ランサムウェア攻撃で国内企業のサーバが暗号化、JPCERTが注意喚起 the 2026 https")]
    assert got == ["ランサムウェア", "攻撃", "国内企業", "サーバ", "暗号化", "JPCERT", "注意喚起"]
    # ひらがな・数字だけの語・ありふれた語・長すぎる漢字の続きは語にしない
    assert terms.terms("これはテストです 12345 発表") == [("テスト", "テスト", ("テス", "スト"))]
    assert terms.terms("非常非常非常非常非常非常に長い") == []


def _reasons(db, settings, uid):
    recommend.rescore_user(db, uid, settings, use_ai=False)
    return {r["article_id"]: r["local_reason"] for r in
            db.query("SELECT article_id, local_reason FROM user_articles WHERE user_id = ?", (uid,))}


def test_local_reason_from_profile(db, settings):
    sato, _, tech, car, _ = _world(db)
    db.execute("UPDATE users SET interest_profile = ? WHERE id = ?",
               ("- ランサムウェアなどのセキュリティ事件\n- GPU と RTX の新製品", sato))
    ransom = _article(db, tech, "ランサムウェア攻撃で国内企業のサーバが暗号化", "VPN機器の脆弱性が侵入経路とみられる。")
    rtx = _article(db, tech, "RTX 5090 レビュー:4K ゲーミング性能を検証", "新しい GPU の性能")
    food = _article(db, car, "料理レシピ特集:冬の鍋料理10選", "白菜と豚肉の鍋")
    reasons = _reasons(db, settings, sato)
    assert reasons[ransom].startswith("一致: ") and "ランサムウェア" in reasons[ransom]
    assert reasons[rtx].startswith("一致: ") and ("RTX" in reasons[rtx] or "GPU" in reasons[rtx])
    assert reasons[food] is None
    for aid in (ransom, rtx):
        words = reasons[aid][len("一致: "):].split("・")
        assert 1 <= len(words) <= recommend.REASON_TERMS
        text = " ".join(db.one("SELECT title, text_snippet FROM articles WHERE id = ?", (aid,)))
        for w in words:  # 記事に実際にある、人が読める語だけ(2-gram の切れ端ではない)
            assert w in text and w in [t[0] for t in terms.terms(text)]

    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        home = c.get("/").text
        assert re.search(r'<span class="badge local">理由</span>一致: [^<]*ランサムウェア', home)
        assert '<span class="badge local">理由</span>' in c.get(f"/a/{ransom}").text
        # AI の理由があれば、そちらを出す
        db.execute("UPDATE user_articles SET ai_reason = ? WHERE user_id = ? AND article_id = ?", ("AIの理由", sato, ransom))
        page = c.get(f"/a/{ransom}").text
        assert '<span class="badge">AI</span>AIの理由' in page and 'badge local' not in page


def test_local_reason_from_liked_articles_and_feed(db, settings):
    sato, _, tech, car, _ = _world(db)
    db.execute("UPDATE users SET interest_profile = ? WHERE id = ?", ("特になし", sato))
    liked = [_article(db, car, f"電気自動車 バッテリー 試験 {i}", hours_ago=30 + i) for i in range(4)]
    for aid in liked:
        db.execute("INSERT INTO user_articles(user_id, article_id, feedback, read_at) VALUES (?,?,1,?)",
                   (sato, aid, now_iso()))
    new = _article(db, car, "バッテリーの寿命を延ばす新技術", "")
    plain = _article(db, car, "交通安全週間の始まり", "")
    reasons = _reasons(db, settings, sato)
    assert "バッテリー" in (reasons[new] or "")
    # 語が一致しなくても、好意的な反応の多いフィードなら理由を付ける
    assert reasons[plain] == "よく読むフィード"


# --- 関連記事 -------------------------------------------------------------------------

def test_related_isolation_cluster_and_mute(db, settings):
    sato, suzuki, tech, car, other = _world(db)
    base = _article(db, car, "トヨタが新型EVのバッテリー技術を発表", "全固体電池を搭載する", cluster_id=None)
    db.execute("UPDATE articles SET cluster_id = ? WHERE id = ?", (base, base))
    same_story = _article(db, tech, "トヨタ、新型EVのバッテリー技術を発表", "全固体電池", cluster_id=base)
    rel1 = _article(db, car, "全固体電池のバッテリー量産へ 新型EV向け", "電池メーカー各社")
    rel2 = _article(db, tech, "EVバッテリーのリサイクル技術", "電池の再利用")
    hidden_feed = _article(db, other, "トヨタ 新型EV バッテリー 全固体電池 技術", "購読していないフィード")
    muted = _article(db, car, "新型EVのバッテリー技術 セール情報", "全固体電池")
    unrelated = _article(db, car, "冬の鍋料理レシピ", "白菜と豚肉")
    ad = _article(db, car, "新型EVのバッテリー技術 広告", "全固体電池")
    db.execute("UPDATE articles SET is_ad = 1 WHERE id = ?", (ad,))
    mute.set_words(db, sato, ["セール"])
    search.refresh(db)
    art = db.one("SELECT * FROM articles WHERE id = ?", (base,))

    got = [r["id"] for r in related.for_article(db, sato, art)]
    assert rel1 in got and rel2 in got
    assert base not in got and same_story not in got  # 自分と同じニュースのまとまりは出さない
    assert hidden_feed not in got  # 購読していないフィードの記事は出さない
    assert muted not in got and unrelated not in got and ad not in got
    assert len(got) <= related.LIMIT

    # suzuki は car だけを購読(tech の記事は出ない)。ミュートは sato のもの
    got2 = [r["id"] for r in related.for_article(db, suzuki, art)]
    assert rel1 in got2 and muted in got2
    assert rel2 not in got2 and same_story not in got2 and hidden_feed not in got2

    # 全文検索の索引が無いときも動く
    orig = search.available
    search.available = lambda _db: False
    try:
        got3 = [r["id"] for r in related.for_article(db, sato, art)]
    finally:
        search.available = orig
    assert set(got3) == set(got)

    # 保持期間より古い記事は出さない
    old = _article(db, car, "新型EVのバッテリー 全固体電池 技術の歴史", "", hours_ago=24 * 90)
    since = _iso(24 * 60)
    assert old in [r["id"] for r in related.for_article(db, sato, art)]
    assert old not in [r["id"] for r in related.for_article(db, sato, art, since=since)]


def test_related_one_per_cluster(db, settings):
    sato, _, tech, car, _ = _world(db)
    base = _article(db, car, "量子コンピュータの誤り訂正で新記録", "量子ビット")
    c1 = _article(db, car, "量子コンピュータ 誤り訂正の新手法", "量子ビット")
    c2 = _article(db, tech, "量子コンピュータの誤り訂正 新手法を発表", "量子ビット", cluster_id=c1)
    db.execute("UPDATE articles SET cluster_id = ? WHERE id = ?", (c1, c1))
    search.refresh(db)
    got = [r["id"] for r in related.for_article(db, sato, db.one("SELECT * FROM articles WHERE id = ?", (base,)))]
    assert len({c1, c2} & set(got)) == 1


def test_related_on_reader_page_and_isolation(db, settings):
    sato, suzuki, tech, car, other = _world(db)
    base = _article(db, car, "量子コンピュータの誤り訂正で新記録", "量子ビット")
    rel = _article(db, tech, "量子コンピュータの誤り訂正 新手法", "量子ビット")
    hidden = _article(db, other, "量子コンピュータの誤り訂正で新記録 続報", "量子ビット")
    db.execute("UPDATE feeds SET title = ? WHERE id = ?", ("<b>tech</b>", tech))
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        page = c.get(f"/a/{base}").text
        assert "関連記事" in page and f'href="/a/{rel}"' in page and f'/a/{hidden}"' not in page
        assert "&lt;b&gt;tech&lt;/b&gt;" in page  # エスケープする
        # 「この端末に保存」の取得では作らない
        assert "関連記事" not in c.get(f"/a/{base}", headers={"x-kiji-offline": "1"}).text
    with TestClient(app) as c2:
        _login(c2, "suzuki")
        page = c2.get(f"/a/{base}").text
        assert f'/a/{rel}"' not in page and f'/a/{hidden}"' not in page


def test_related_is_fast(db, settings):
    sato, _, tech, car, _ = _world(db)
    words = ["量子", "電池", "半導体", "ランサムウェア", "GPU", "クラウド", "スマホ", "AI", "宇宙", "ロケット",
             "EV", "サーバ", "脆弱性", "OSS", "Linux", "Rust", "鉄道", "気象", "地震", "選挙"]
    rows = []
    for i in range(3000):
        rows.append((f"bulk{i}", f"https://example.com/b{i}",
                     f"{words[i % 20]}と{words[(i * 7) % 20]}に関するニュース 第{i}報 {words[(i * 3) % 20]}",
                     _iso(i / 20), now_iso(), f"{words[(i * 11) % 20]} の話題を詳しく伝える記事の冒頭部分です。" * 3))
    with db.connect() as conn:
        conn.executemany("INSERT INTO articles(url_key, url, title, published_at, fetched_at, text_snippet) "
                         "VALUES (?,?,?,?,?,?)", rows)
        conn.execute("INSERT INTO article_feeds(article_id, feed_id, guid) SELECT id, ?, url_key FROM articles", (car,))
    search.refresh(db)
    art = db.one("SELECT * FROM articles WHERE url_key = 'bulk5'")
    related.for_article(db, sato, art)  # 温める
    t = time.perf_counter()
    for _ in range(3):
        got = related.for_article(db, sato, art)
    elapsed = (time.perf_counter() - t) / 3
    assert got
    # 典型的には 100 ms 未満(遅い CI でも落ちないよう、試験の上限は緩めにする)
    assert elapsed < 0.5, elapsed
