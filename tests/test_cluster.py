"""同じニュースのまとめ。見出しはすべて架空のもの。"""
import re
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from newsreader import cluster
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import make_user
from .test_flow import _csrf, _login


def test_same_story_japanese():
    pairs = [
        ("政府、2027年度予算案を閣議決定 一般会計は120兆円", "2027年度予算案を閣議決定、一般会計120兆円で過去最大"),
        ("架空電機、新型スマートフォン「ミライフォン5」を発表", "架空電機が「ミライフォン5」発表 カメラを大幅強化"),
        ("サンプル自動車、EV新工場を愛知県に建設へ 投資額3000億円", "サンプル自動車が愛知にEV新工場、3000億円投資"),
        ("政府が予算案を閣議決定、防衛費は過去最大に", "予算案を閣議決定 防衛費が過去最大となる見通し"),
        # 末尾のサイト名や【速報】は見ない
        ("【速報】架空電機が「ミライフォン5」発表 カメラを大幅強化 | 架空ニュース", "架空電機、新型スマートフォン「ミライフォン5」を発表"),
    ]
    for a, b in pairs:
        assert cluster.similar_titles(a, b), (a, b)
        assert cluster.similar_titles(b, a), (b, a)


def test_same_story_english():
    pairs = [
        ("Examplesoft unveils Nimbus 3 AI model with longer context", "Examplesoft launches Nimbus 3, its latest AI model"),
        ("FooCorp to acquire BarSoft for $2.1 billion", "FooCorp agrees to buy BarSoft in $2.1 billion deal"),
        ("Heavy snow disrupts flights across northern Japan", "Flights cancelled as heavy snow hits northern Japan"),
    ]
    for a, b in pairs:
        assert cluster.similar_titles(a, b), (a, b)


def test_different_story_same_company():
    pairs = [
        ("架空電機、新型スマートフォン「ミライフォン5」を発表", "架空電機、2026年4〜9月期決算を発表 純利益は過去最高"),
        ("Examplesoft unveils Nimbus 3 AI model", "Examplesoft reports record quarterly revenue"),
        ("Examplesoft unveils Nimbus 3 AI model", "Examplesoft unveils new Cirrus tablet"),
        ("Examplesoft Nimbus 3 review: fast but pricey", "Examplesoft unveils Nimbus 3 AI model"),
        ("サンプル自動車、EV新工場を愛知県に建設へ", "サンプル自動車、社長交代を発表"),
    ]
    for a, b in pairs:
        assert not cluster.similar_titles(a, b), (a, b)


def test_numbers_differ():
    pairs = [
        ("架空電機、「ミライフォン5」を発表", "架空電機、「ミライフォン6」を発表"),
        ("Examplesoft releases Nimbus 3 model", "Examplesoft releases Nimbus 4 model"),
        ("日経平均、大幅反発 終値は4万2000円台", "日経平均、大幅反落 終値は4万1000円台"),
        ("台風10号が九州に接近、交通機関に影響", "台風11号が九州に接近、交通機関に影響"),
    ]
    for a, b in pairs:
        assert not cluster.similar_titles(a, b), (a, b)
    # 片方にしか数字が無いのは食い違いとみなさない
    assert cluster.similar_titles("政府、2027年度予算案を閣議決定 一般会計は過去最大",
                                  "2027年度予算案を閣議決定、一般会計は過去最大の120兆円")


def test_short_titles_need_clues():
    # 語の少ない見出しは、地名などの違いが効きにくいので語の一致だけではまとめない
    assert not cluster.similar_titles("東京で初雪 平年より5日早く", "大阪で初雪 平年より5日早く")
    assert not cluster.similar_titles("速報", "速報")


def test_foreign_title_ja():
    # 外国語の記事は、日本語訳の見出しでも比べる
    en = cluster.article_features("Cabinet approves record 120 trillion yen budget for fiscal 2027",
                                  "閣議、2027年度予算案を決定 過去最大の120兆円", "foreign")
    ja = cluster.article_features("2027年度予算案を閣議決定、一般会計120兆円で過去最大", None, "ja")
    assert cluster.same_story(en, ja) > 0
    # 日本語訳が無ければまとめない
    assert cluster.same_story(en[:1], ja) == 0
    # 原題どうしでも比べる
    en2 = cluster.article_features("Cabinet OKs record 120 trillion yen budget for fiscal 2027", None, "foreign")
    assert cluster.same_story(en, en2) > 0


# --- 判定と保存 -------------------------------------------------------------------

def _feed(db, title):
    return db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?,?,?)",
                      (f"http://example.jp/{title}.xml", title, now_iso()))


def _sub(db, uid, fid, folder=""):
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, created_at) VALUES (?,?,?,?)",
               (uid, fid, folder, now_iso()))


def _article(db, fid, title, hours_ago=1.0, title_ja=None, lang="ja"):
    pub = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).replace(microsecond=0).isoformat()
    n = db.one("SELECT COUNT(*) AS n FROM articles")["n"] + 1
    aid = db.execute(
        "INSERT INTO articles(url_key, url, title, title_ja, lang, published_at, fetched_at) VALUES (?,?,?,?,?,?,?)",
        (f"example.jp/a{n}", f"https://example.jp/a{n}", title, title_ja, lang, pub, now_iso()))
    db.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)", (aid, fid, f"g{n}"))
    return aid


def _cid(db, aid):
    return db.one("SELECT cluster_id FROM articles WHERE id = ?", (aid,))["cluster_id"]


BUDGET_A = "政府、2027年度予算案を閣議決定 一般会計は120兆円"
BUDGET_B = "2027年度予算案を閣議決定、一般会計120兆円で過去最大"
BUDGET_C = "来年度予算案を閣議決定 一般会計120兆円、2027年度は過去最大"


def test_assign(db):
    f1, f2, f3 = _feed(db, "news1"), _feed(db, "news2"), _feed(db, "news3")
    a = _article(db, f1, BUDGET_A, 5)
    b = _article(db, f2, BUDGET_B, 3)
    other = _article(db, f2, "架空電機、新型スマートフォン「ミライフォン5」を発表", 2)
    same_feed = _article(db, f1, BUDGET_C, 1)        # a と同じフィード(続報など)
    old = _article(db, f3, BUDGET_C, 60)             # 48 時間より前
    assert cluster.assign(db) == 5
    assert _cid(db, a) == a and _cid(db, b) == a
    assert _cid(db, other) is None
    assert _cid(db, same_feed) is None               # 同じフィードの記事があるまとまりには入れない
    assert _cid(db, old) is None
    assert cluster.assign(db) == 0                   # 判定済みの記事は判定し直さない
    # 後から来た新着も、既存のまとまりに入る
    c = _article(db, f3, BUDGET_A, 0.5)
    assert cluster.assign(db) == 1
    assert _cid(db, c) == a


def test_assign_skips_vuln_and_ads(db):
    f1, f2 = _feed(db, "sec1"), _feed(db, "sec2")
    v1 = _article(db, f1, "架空ソフトに脆弱性 CVE-2026-0001、修正版を公開", 2)
    v2 = _article(db, f2, "架空ソフトの脆弱性 CVE-2026-0001 を修正、更新を", 1)
    ad1 = _article(db, f1, BUDGET_A, 2)
    db.execute("UPDATE articles SET is_ad = 1 WHERE id = ?", (ad1,))
    ok = _article(db, f2, BUDGET_B, 1)
    cluster.assign(db)
    assert _cid(db, v1) is None and _cid(db, v2) is None
    assert _cid(db, ad1) is None and _cid(db, ok) is None


# --- 一覧での表示 -------------------------------------------------------------------

def _setup_two_users(db):
    alice = make_user(db, "alice")
    bob = make_user(db, "bob", admin=False)
    f1, f2 = _feed(db, "news1"), _feed(db, "news2")
    _sub(db, alice, f1, "ニュース")
    _sub(db, alice, f2, "ニュース")
    _sub(db, bob, f1, "ニュース")
    a = _article(db, f1, BUDGET_A, 5)
    b = _article(db, f2, BUDGET_B, 3)
    x = _article(db, f1, "架空電機、新型スマートフォン「ミライフォン5」を発表", 2)
    cluster.assign(db)
    db.execute("UPDATE feeds SET title = ? WHERE id = ?", ("架空通信", f1))
    db.execute("UPDATE feeds SET title = ? WHERE id = ?", ("サンプル新聞", f2))
    return alice, bob, a, b, x


def _rows(html):
    return re.findall(r'<article class="(?:row|pick)[^"]*" data-id="(\d+)"', html)


def test_home_groups_only_when_both_subscribed(db, settings):
    alice, bob, a, b, x = _setup_two_users(db)
    app = create_app(settings, db)
    with TestClient(app) as client:
        _login(client, "alice")
        html = client.get("/").text
        assert _rows(html) == [str(x), str(a)]       # b は a(最初に報じた記事)にまとまる
        assert "ほか 1 件" in html and "サンプル新聞" in html
        assert f'href="/a/{b}"' in html
        assert f'data-ids="{a},{b}"' in html          # まとめて既読にする
        # 未読数は記事単位のまま
        assert "すべて既読にする(3 件)" in html
        # フォルダの一覧でもまとめる
        html = client.get("/?folder=" + "ニュース").text
        assert _rows(html) == [str(x), str(a)] and "ほか 1 件" in html
        # 代表を開いて既読にしても、まとめた記事は未読のまま
        client.get(f"/a/{a}")
        st = db.one("SELECT read_at FROM user_articles WHERE user_id = ? AND article_id = ?", (alice, b))
        assert st is None or st["read_at"] is None
        html = client.get("/").text
        assert _rows(html) == [str(x), str(b)] and "ほか" not in html
        # すべての一覧では、既読になった代表の下に出る
        html = client.get("/?view=all").text
        assert _rows(html) == [str(x), str(a)] and f'class="row is-read" data-id="{a}"' in html
        assert "ほか 1 件" in html

    with TestClient(app) as client:
        _login(client, "bob")
        html = client.get("/").text
        assert _rows(html) == [str(x), str(a)]
        assert "ほか" not in html and "サンプル新聞" not in html


def test_home_setting_off(db, settings):
    alice, bob, a, b, x = _setup_two_users(db)
    app = create_app(settings, db)
    with TestClient(app) as client:
        _login(client, "alice")
        assert "同じニュースをまとめる" in client.get("/settings").text
        csrf = _csrf(client, "/settings")
        r = client.post("/settings/reading", data={"csrf": csrf, "scroll_read": "1", "translate_titles": "1",
                                                   "vuln_digest": "1"}, follow_redirects=False)
        assert r.status_code == 303
        assert db.one("SELECT cluster_news FROM users WHERE id = ?", (alice,))["cluster_news"] == 0
        html = client.get("/").text
        assert _rows(html) == [str(x), str(b), str(a)] and "ほか" not in html
        client.post("/settings/reading", data={"csrf": csrf, "cluster_news": "1"}, follow_redirects=False)
        assert "ほか 1 件" in client.get("/").text


def test_picks_grouped(db, settings):
    alice, bob, a, b, x = _setup_two_users(db)
    for aid, sc in ((a, 0.6), (b, 0.9), (x, 0.5)):
        db.execute("INSERT INTO user_articles(user_id, article_id, score) VALUES (?,?,?)", (alice, aid, sc))
    app = create_app(settings, db)
    with TestClient(app) as client:
        _login(client, "alice")
        html = client.get("/").text
        picks = html[html.index('class="picks"'):html.index('class="list-section"')]
        # おすすめは点数順(b の話題が先)。代表は最初に報じた a
        assert _rows(picks) == [str(a), str(x)]
        assert "ほか 1 件" in picks and f'href="/a/{b}"' in picks
        assert f'data-id="{b}"' not in html


def test_group_page_moves_items_into_picks():
    def r(id, cid, pub, feed="F"):
        # 同じ cluster_id の記事は、見出しも似ている(まとめるのは、見える記事どうしで見出しが似ているときだけ)
        return {"id": id, "cluster_id": cid, "vuln": 0, "published_at": pub, "feed_title": feed,
                "title": f"話題 {cid} 架空電機が新型プロセッサーを発表"}

    class Row(dict):
        pass

    picks = [Row(r(5, 1, "2026-12-19T05:00:00+00:00"))]
    items = [Row(r(6, None, "2026-12-19T06:00:00+00:00")), Row(r(1, 1, "2026-12-19T01:00:00+00:00")),
             Row(r(7, 7, "2026-12-19T03:00:00+00:00")), Row(r(8, 7, "2026-12-19T02:00:00+00:00")),
             Row({**r(9, 7, "2026-12-19T00:00:00+00:00"), "vuln": 1})]
    picks, items, clusters = cluster.group_page(picks, items)
    assert [p["id"] for p in picks] == [5]
    assert [o["id"] for o in clusters[5]] == [1]
    assert [i["id"] for i in items] == [6, 8, 9]       # 7 と 8 は早い 8 が代表。脆弱性の 9 はまとめない
    assert [o["id"] for o in clusters[8]] == [7]


def test_rows_carry_unread_cluster_ids(db, settings):
    """まとめた行は未読の記事すべての id を data-ids に持つ(「このページを既読にする」・スクロールでの既読用)。"""
    alice, bob, a, b, x = _setup_two_users(db)
    app = create_app(settings, db)
    with TestClient(app) as client:
        _login(client, "alice")
        html = client.get("/").text
        assert f'<article class="row" data-id="{a}" data-ids="{a},{b}">' in html
        assert f'<article class="row" data-id="{x}">' in html      # まとめていない行には付けない
        # 代表を開いて既読にすると、すべての一覧では代表(既読)の行に、ほかの未読の記事だけが残る
        client.get(f"/a/{a}")
        html = client.get("/?view=all").text
        assert f'<article class="row is-read" data-id="{a}" data-ids="{b}">' in html
        # ほかの記事も既読になれば、data-ids は付けない(スクロールでの既読の対象にしない)
        client.post("/api/mark-read", json={"ids": [b]}, headers={"X-CSRF-Token": _csrf(client)})
        html = client.get("/?view=all").text
        assert f'<article class="row is-read" data-id="{a}">' in html and "data-ids=" not in html.split('class="rows"')[1].split("</article>")[0]


def test_pick_card_carries_unread_cluster_ids(db, settings):
    alice, bob, a, b, x = _setup_two_users(db)
    for aid, sc in ((a, 0.6), (b, 0.9), (x, 0.5)):
        db.execute("INSERT INTO user_articles(user_id, article_id, score) VALUES (?,?,?)", (alice, aid, sc))
    with TestClient(create_app(settings, db)) as client:
        _login(client, "alice")
        html = client.get("/").text
        assert f'data-id="{a}" data-ids="{a},{b}">' in html
        assert f'<article class="pick" data-id="{x}">' in html


def test_assign_skips_common_tokens(db, monkeypatch):
    """多くの記事が含む語は候補集めに使わない(新着ごとに総当たりに近くなるのを防ぐ)。"""
    feeds = [_feed(db, f"common{i}") for i in range(2)]
    for i in range(30):
        # 「政府」「発表」を全記事が含む(ほかの語は記事ごとに違う)
        _article(db, feeds[i % 2], f"政府発表 第{i}回 架空項目{chr(0x4e00 + i * 7)}{chr(0x4e10 + i * 7)}について", 2)
    cluster.assign(db)
    calls = []
    real = cluster.same_story
    monkeypatch.setattr(cluster, "same_story", lambda x, y: calls.append(1) or real(x, y))
    f3 = _feed(db, "other")
    _article(db, f3, "政府発表 架空の別件の見出しについて", 1)
    cluster.assign(db)
    assert len(calls) >= 30                    # 上限より少なければ、これまでどおり候補にする
    calls.clear()
    monkeypatch.setattr(cluster, "MAX_POSTING", 10)
    _article(db, f3, "政府発表 架空のさらに別件の見出しについて", 0.5)
    cluster.assign(db)
    assert len(calls) == 0                     # ありふれた語だけを共有する記事は候補にしない
    # 珍しい語を共有する記事は、これまでどおり同じ話題にまとまる
    a = _article(db, feeds[0], BUDGET_A, 0.4)
    cluster.assign(db)
    b = _article(db, feeds[1], BUDGET_B, 0.3)
    cluster.assign(db)
    assert _cid(db, b) == a


def test_dates_are_compared_as_dates():
    """「1月1日」と「1月2日」は別の日付。月・日の数字がほかの数字と偶然一致しても、同じ話題の手がかりにしない。"""
    shop = "架空ショップ、1月1日より「お正月キャンペーン」を開催 「サンプルウォッチ 12」と「サンプルバッズ 3」が2027円オフ"
    maker = "サンプル初売り2027が1月2日から! サンプルウォッチ 12とSE 3は8,000円分のギフトカード"
    assert not cluster.similar_titles(shop, maker)
    # 同じ日付なら手がかりになる
    assert cluster.similar_titles("「架空市場 初売り」1月3日9時から 福袋やポイントアップキャンペーンも",
                                  "年始の買い物、1月3日9時まで待つ? 架空市場 初売りは福袋やPCの特集も")
    # 書き方が違う同じ日付(12/28 と 12月28日、28日)は食い違いにしない
    assert cluster.features("12/28発売").numbers == cluster.features("12月28日発売").numbers
    assert not cluster.features("28日発売").numbers - cluster.features("12月28日発売").numbers
    # 期間(3日間)や分数・比は日付ではない
    assert "#3" in cluster.features("3日間限定のセール").numbers
    assert "#24" in cluster.features("24/7 サポート").numbers
