"""不正な入力・表示の重複などの修正の回帰試験(サイクル 1)。

- SQLite の整数に入らない番号、JSON でない本文、型の違う値を送っても 500 にしない。
- 購読を追加するときに入力した表示名を、同じフィードを購読するほかの利用者に見せない。
- ログインした利用者への応答に Cache-Control を付ける。
- 「あとで読む」に URL で入れたページの公開日を、時差を落とさずに読む。
- おすすめに出した記事を、2 ページ目以降の一覧にもう一度出さない。
Service Worker(セッションが無いときに保存したページを消す)の試験は tests/test_offline_sw.py にある。
"""
import logging
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from newsreader import discover, history, jobs
from newsreader.app import MAX_PAGE, PAGE_SIZE, create_app
from newsreader.db import now_iso
from newsreader.later_add import _date_iso

from .conftest import make_user
from .test_flow import _csrf, _login

HUGE = 10 ** 20          # SQLite の整数(符号付き 64 ビット)に入らない
JSON = {"Content-Type": "application/json"}


def _feed(db, uid, name="f", folder="x", title="フィード"):
    fid = db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?,?,?)",
                     (f"https://{name}.example/feed", title, now_iso()))
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, title, created_at) VALUES (?,?,?,?,?)",
               (uid, fid, folder, "", now_iso()))
    return fid


def _article(db, fid, n, minutes_ago=0):
    pub = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).replace(microsecond=0).isoformat()
    aid = db.execute("INSERT INTO articles(url_key, url, title, published_at, fetched_at) VALUES (?,?,?,?,?)",
                     (f"//robust.example/{fid}/{n}", f"https://robust.example/{fid}/{n}", f"記事 {n}", pub, now_iso()))
    db.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)", (aid, fid, f"g{fid}-{n}"))
    return aid


@pytest.fixture
def client(db, settings):
    """ログイン済みの利用者(記事 1 件を購読)。c.uid・c.aid・c.token を持つ。"""
    uid = make_user(db, admin=False)
    aid = _article(db, _feed(db, uid), 1)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        c.uid, c.aid = uid, aid
        c.token = _csrf(c)
        c.h = {"X-CSRF-Token": c.token}
        yield c


# --- 1. SQLite の整数に入らない番号 ------------------------------------------------

def test_huge_numbers_are_not_server_errors(client, db, caplog):
    c, tok = client, client.token
    gets = [f"/?feed={HUGE}", f"/a/{HUGE}", f"/digest?id={HUGE}", f"/api/digest/{HUGE}/status", f"/a/-{HUGE}"]
    posts = [(f"/api/articles/{HUGE}/opened", None), (f"/api/articles/{HUGE}/state", {"read": True}),
             (f"/api/articles/{HUGE}/share", {"destination": 1}), (f"/api/articles/{c.aid}/share", {"destination": HUGE}),
             (f"/api/web-picks/{HUGE}/open", None), (f"/api/web-picks/{HUGE}/dismiss", None)]
    forms = [("/mark-all-read", {"upto": str(HUGE)}), ("/mark-all-read", {"upto": "1", "feed": str(HUGE)}),
             (f"/digest/{HUGE}/mark-read", {}), (f"/settings/subscriptions/{HUGE}/update", {}),
             (f"/settings/subscriptions/{HUGE}/delete", {}), (f"/settings/subscriptions/{HUGE}/keep", {}),
             (f"/settings/share/{HUGE}/delete", {})]
    with caplog.at_level(logging.WARNING, logger="newsreader.app"):
        # TestClient は処理されなかった例外をそのまま投げるので、500 になる経路があればここで失敗する
        for path in gets:
            r = c.get(path)
            assert r.status_code == 404, path
        for path, body in posts:
            r = c.post(path, json=body if body is not None else {}, headers=c.h)
            assert r.status_code == 404, path
            assert r.headers["content-type"].startswith("application/json") and "detail" in r.json(), path
        for path, data in forms:
            r = c.post(path, data={**data, "csrf": tok}, follow_redirects=False)
            assert r.status_code == 404, path
    # 不具合が埋もれないよう、どの要求で起きたかを警告に残す(クエリは残さない)
    logged = [rec.getMessage() for rec in caplog.records if "OverflowError" in rec.getMessage()]
    assert any(f"GET '/a/{HUGE}'" in m for m in logged), logged
    assert any("POST '/mark-all-read'" in m for m in logged), logged
    assert all(f"feed={HUGE}" not in m and "upto" not in m for m in logged)
    # 既読などの状態は変わっていない
    assert db.one("SELECT COUNT(*) AS n FROM user_articles WHERE read_at IS NOT NULL")["n"] == 0


def test_home_page_number_is_clamped(client, db):
    c = client
    fid = db.one("SELECT id FROM feeds")["id"]
    for n in range(2, PAGE_SIZE + 3):   # 2 ページ目がある件数にする
        _article(db, fid, n, minutes_ago=n)
    for page in (HUGE, 2 ** 63, 10 ** 18):   # 10**18 は整数に入るが、OFFSET(×40)が入らない
        r = c.get(f"/?view=all&page={page}")
        assert r.status_code == 200, page
        # 上限のページとして表示し、その先への「次へ」は出さない
        assert f"page={MAX_PAGE + 1}" not in r.text
    assert c.get("/?view=all&page=-5").status_code == 200
    r = c.get("/?view=all")
    assert "page=2" in r.text and c.get("/?view=all&page=2").status_code == 200


def test_undo_parameter_out_of_range(client, db):
    c = client
    for path in ("/", "/settings", "/vuln", "/digest"):
        for value in (HUGE, -HUGE, 2 ** 63, 0):
            assert c.get(f"{path}?undo={value}").status_code == 200, (path, value)
    for value in (HUGE, -HUGE, 2 ** 63, 0, -1, "1e5", None, float("inf")):
        assert history._undoable(db, c.uid, value) is None
        assert history.undo_offer(db, c.uid, value) is None
        assert history.undo(db, c.uid, value) is None
    # 「元に戻す」に大きすぎる番号を送っても、取り消せなかったという案内に戻る
    r = c.post("/mark-all-read/undo", data={"batch": str(HUGE), "csrf": c.token}, follow_redirects=False)
    assert r.status_code == 303
    # 範囲内の番号はこれまでどおり使える
    batch = history.record_batch(db, c.uid, [c.aid])
    db.execute("INSERT INTO user_articles(user_id, article_id, read_at) VALUES (?,?,?)", (c.uid, c.aid, now_iso()))
    assert history.undo_offer(db, c.uid, str(batch)) == {"id": batch, "count": 1}
    assert history.undo(db, c.uid, batch) == 1


# --- 1. JSON の本文 ----------------------------------------------------------------

def _state(db, uid, aid):
    row = db.one("SELECT starred, feedback, read_at, hidden FROM user_articles WHERE user_id = ? AND article_id = ?",
                 (uid, aid))
    return dict(row) if row else None


def test_article_state_rejects_malformed_bodies(client, db):
    c = client
    url = f"/api/articles/{c.aid}/state"
    bad = ["not json", "", "5", "[1]", '"read"', "null", b"\xff\xfe{", "[" * 100000,
           '{"feedback":"abc"}', '{"feedback":null}', '{"feedback":1e400}', '{"feedback":2}', '{"feedback":1.0}',
           '{"feedback":true}', '{"feedback":"1"}', '{"feedback":[1]}',
           '{"read":"false"}', '{"read":0}', '{"read":null}', '{"starred":1}', '{"starred":"true"}',
           '{"later_done":"no"}', '{"hidden":1}', '{"starred":true,"read":"false"}']
    for body in bad:
        r = c.post(url, content=body, headers={**c.h, **JSON})
        assert r.status_code == 400, body[:40]
        assert "detail" in r.json()
    # どれも状態を変えていない("false" という文字列で既読にしない、など)
    assert _state(db, c.uid, c.aid) is None

    # 画面(static/app.js)が送る形はこれまでどおり通る
    r = c.post(url, json={"read": True}, headers=c.h)
    assert r.status_code == 200 and r.json()["read"] is True
    r = c.post(url, json={"read": False}, headers=c.h)
    assert r.json()["read"] is False
    for fb in (1, -1, 0):
        assert c.post(url, json={"feedback": fb}, headers=c.h).json()["feedback"] == fb
    r = c.post(url, json={"starred": True}, headers=c.h)
    assert r.json()["starred"] is True and r.json()["later_count"] == 1
    assert c.post(url, json={"later_done": True}, headers=c.h).json()["later_done"] is True
    assert c.post(url, json={"starred": False, "hidden": True}, headers=c.h).json()["hidden"] is True
    assert c.post(url, json={}, headers=c.h).status_code == 200
    # 記事が無ければ 404(形の正しい本文のとき)
    assert c.post("/api/articles/99999/state", json={"read": True}, headers=c.h).status_code == 404


def test_mark_read_rejects_malformed_bodies(client, db):
    c = client
    bad = ["not json", "", "[1,2]", "5", "null", "[" * 100000,
           '{"ids":5}', '{"ids":"12"}', '{"ids":{"1":1}}', '{"ids":null}', '{"ids":[1.5]}', '{"ids":[1.0]}',
           '{"ids":["1"]}', '{"ids":[true]}', '{"ids":[null]}', '{"ids":[[1]]}', '{"ids":[1e400]}',
           '{"ids":[%d]}' % HUGE, '{"ids":[%d]}' % 2 ** 63, '{"ids":[-%d]}' % HUGE, '{"ids":[%d,%d]}' % (c.aid, HUGE)]
    for body in bad:
        r = c.post("/api/mark-read", content=body, headers={**c.h, **JSON})
        assert r.status_code == 400, body[:40]
    assert _state(db, c.uid, c.aid) is None   # 一部だけ正しい ids でも、既読にしていない

    # 画面が送る形(記事 ID の数値の配列)はこれまでどおり通る。見えない記事・無い記事の ID は数えない
    r = c.post("/api/mark-read", json={"ids": [c.aid, c.aid, 99999, -1, 2 ** 63 - 1], "counts": True}, headers=c.h)
    assert r.status_code == 200 and r.json()["count"] == 1 and r.json()["unread"] == {"x": 0}
    assert c.post("/api/mark-read", json={}, headers=c.h).json()["count"] == 0
    assert c.post("/api/mark-read", json={"ids": []}, headers=c.h).json()["count"] == 0


def test_mark_read_keeps_the_500_cap(client, db):
    c = client
    fid = db.one("SELECT id FROM feeds")["id"]
    ids = [c.aid] + [_article(db, fid, n) for n in range(2, 520)]
    r = c.post("/api/mark-read", json={"ids": ids}, headers=c.h)
    assert r.status_code == 200 and r.json()["count"] == 500   # 1 回 500 件まで(小さい ID から)
    assert db.one("SELECT MAX(article_id) AS m FROM user_articles WHERE read_at IS NOT NULL")["m"] == sorted(ids)[499]


def test_share_and_passkey_reject_malformed_json(client):
    c = client
    url = f"/api/articles/{c.aid}/share"
    for body in ("not json", "[1]", "[" * 100000, '{"destination":1e400}', '{"destination":"x"}', "{}"):
        assert c.post(url, content=body, headers={**c.h, **JSON}).status_code == 400, body[:40]
    # 無い共有先は 404(これまでどおり)
    assert c.post(url, json={"destination": 12345}, headers=c.h).status_code == 404
    # パスキーのログイン(未ログインで送れる)も、入れ子が深すぎる JSON を 400 にする
    for path in ("/login/passkey/options", "/login/passkey"):
        r = c.post(path, content="[" * 20000, headers=JSON)
        assert r.status_code == 400, path
        r = c.post(path, content='{"a":' * 12000, headers=JSON)   # 60KB(64KB の上限の内側)
        assert r.status_code == 400, path


# --- 2. 購読の表示名 ---------------------------------------------------------------

LABEL = "山田の個人メモ: 通院の予定"


def _add_feed(db, settings, monkeypatch, found, username, title):
    """購読を追加する(フィードの確認と取得は行わない)。"""
    async def fake_discover(url, s):
        return found

    async def no_fetch(*a, **k):
        return {}
    monkeypatch.setattr(discover, "discover", fake_discover)
    monkeypatch.setattr(jobs, "run_cycle", no_fetch)
    with TestClient(create_app(settings, db)) as c:
        _login(c, username)
        r = c.post("/settings/subscriptions/add",
                   data={"url": "https://label.example/feed.xml", "folder": "f", "title": title, "csrf": _csrf(c)},
                   follow_redirects=False)
        assert r.status_code == 303
        return c.get("/settings").text


@pytest.mark.parametrize("found", [
    discover.Result("feed", url="https://label.example/feed.xml"),
    discover.Result("unknown", url="https://label.example/feed.xml", message="?"),
    discover.Result("error", message="HTTP 503", status_code=503),
    discover.Result("found", url="https://label.example/",
                    candidates=[discover.Candidate("https://label.example/feed.xml", "サイトのフィード", "RSS")]),
], ids=["feed", "unknown", "error", "found"])
def test_subscription_label_is_not_written_to_shared_feed_title(db, settings, monkeypatch, found):
    a = make_user(db, "yamada", admin=False)
    b = make_user(db, "suzuki", admin=False)
    page_a = _add_feed(db, settings, monkeypatch, found, "yamada", LABEL)
    # 入力した表示名は、その利用者の購読にだけ入る。全員に見える feeds.title は空のまま(ページの <link title> も
    # 入れない。ページを用意した人が、購読する全員に好きな名前を見せられるため)。取得したときにフィード自身の名前が入る
    feed = db.one("SELECT id, title FROM feeds")
    assert feed["title"] == ""
    assert db.one("SELECT title FROM subscriptions WHERE user_id = ?", (a,))["title"] == LABEL
    assert LABEL in page_a.replace("&#39;", "'")
    # 同じフィードを別の利用者が(表示名なしで)購読しても、最初の利用者の表示名は見えない
    page_b = _add_feed(db, settings, monkeypatch, found, "suzuki", "")
    assert db.one("SELECT COUNT(*) AS n FROM feeds")["n"] == 1
    assert db.one("SELECT title FROM subscriptions WHERE user_id = ?", (b,))["title"] == ""
    assert "通院" not in page_b
    _article(db, feed["id"], 1)
    with TestClient(create_app(settings, db)) as c:
        _login(c, "suzuki")
        assert "通院" not in c.get("/?view=all").text
    with TestClient(create_app(settings, db)) as c:
        _login(c, "yamada")
        assert "通院" in c.get("/?view=all").text   # 本人には自分の表示名で出る


# --- 3. Cache-Control -----------------------------------------------------------

def test_authenticated_responses_get_cache_control(client, db):
    c = client
    for path in ("/", f"/a/{c.aid}", "/?view=later", "/search?q=x", "/digest", "/vuln", "/muted",
                 "/password", "/web-picks/section"):
        r = c.get(path)
        assert r.status_code == 200, path
        assert r.headers["cache-control"] == "private, no-cache", path
    # 設定・管理画面は no-store
    assert c.get("/settings").headers["cache-control"] == "no-store"
    # 画面以外(API・エラー・転送)でも、ログインした利用者への応答には付ける
    assert c.get("/api/web-picks/status").headers["cache-control"] == "private, no-cache"
    assert c.get("/a/99999").headers["cache-control"] == "private, no-cache"
    r = c.post(f"/api/articles/{c.aid}/state", json={"read": True}, headers=c.h)
    assert r.headers["cache-control"] == "private, no-cache"
    r = c.get("/login", follow_redirects=False)   # ログイン中は一覧へ転送
    assert r.status_code == 303 and r.headers["cache-control"] == "private, no-cache"
    # ハンドラーが自分で付けた値は変えない
    assert c.get("/later/add").headers["cache-control"] == "no-store"
    assert c.get("/api/offline/later").headers["cache-control"] == "no-store"
    assert c.get("/later/export").headers["cache-control"] == "no-store"
    assert c.get("/settings/opml/export").headers["cache-control"] == "no-store"
    assert c.get("/sw.js").headers["cache-control"] == "no-cache"
    assert c.get("/favicon.ico").headers["cache-control"] == "public, max-age=604800"
    # 静的ファイルには付けない(ログインしていても)
    for path in ("/static/app.js", "/static/style.css", "/static/offline.js", "/static/manifest.webmanifest",
                 "/static/no-such-file.js"):
        assert "cache-control" not in c.get(path).headers, path


def test_anonymous_responses_are_unchanged(db, settings):
    make_user(db)
    with TestClient(create_app(settings, db)) as c:
        r = c.get("/login")
        assert r.status_code == 200 and "x-kiji-user" not in r.headers
        assert r.headers["cache-control"] == "no-store"
        assert "cache-control" not in c.get("/healthz").headers
        assert "cache-control" not in c.get("/static/app.js").headers
        assert c.get("/sw.js").headers["cache-control"] == "no-cache"


def test_cache_control_under_sub_path(db, settings):
    import dataclasses
    make_user(db)
    with TestClient(create_app(dataclasses.replace(settings, root_path="/kiji"), db)) as c:
        c.post("/kiji/login", data={"username": "sato", "password": "correct-horse-1", "next": "/"})
        for prefix in ("/kiji", ""):   # プロキシが接頭辞を付けたままでも、外していても
            assert c.get(prefix + "/?view=all").headers["cache-control"] == "private, no-cache"
            assert "cache-control" not in c.get(prefix + "/static/app.js").headers


# --- 5. URL で入れたページの公開日 --------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    # 小数秒の後ろの時差を落とさない(以前は先頭 25 文字で切っていた)
    ("2024-05-01T10:00:00.123456+09:00", "2024-05-01T01:00:00+00:00"),
    ("2024-05-01T23:30:00.000+09:00", "2024-05-01T14:30:00+00:00"),
    ("2024-05-01T23:30:00.000Z", "2024-05-01T23:30:00+00:00"),
    ("2024-05-01T10:00:00.123456789-05:00", "2024-05-01T15:00:00+00:00"),
    ("2024-05-01T10:00:00.5+0900", "2024-05-01T01:00:00+00:00"),
    ("2024-05-01T10:00:00,5 +09:00", "2024-05-01T01:00:00+00:00"),
    # これまでも読めた形
    ("2024-05-01", "2024-05-01T00:00:00+00:00"),
    (" 2024-05-01 ", "2024-05-01T00:00:00+00:00"),
    ("2024-05-01T10:00:00", "2024-05-01T10:00:00+00:00"),
    ("2024-05-01 10:00", "2024-05-01T10:00:00+00:00"),
    ("2024-05-01T10:00:00+09:00", "2024-05-01T01:00:00+00:00"),
    ("2024-05-01T10:00:00Z", "2024-05-01T10:00:00+00:00"),
    ("2024-05-01t10:00:00z", "2024-05-01T10:00:00+00:00"),
    ("2024-05-01T10:00:00-05", "2024-05-01T15:00:00+00:00"),
    # 読めないもの・使わないもの
    ("2024-05-01T10:00:00.123456+09:00 (JST)", None),
    ("2024-05-01T10:00:00+09:0", None),
    ("2024-05-01T10:00:00+09:75", None),
    ("2024-05-01T10:00:00+24:00", None),
    ("2024-13-01", None), ("2024-02-30", None), ("2024-05-01T25:00:00", None),
    ("0001-01-01T00:00:00+09:00", None), ("9999-12-31T23:59:59-23:59", None),
    ("1989-12-31", None), ("2999-01-01", None),
    ("２０２４-05-01", None), ("yesterday", None), ("", None), (None, None), ("2024-05-01" + " " * 100 + "x", None),
])
def test_date_iso(value, expected):
    assert _date_iso(value) == expected


def test_date_iso_future_is_checked_after_converting_to_utc():
    now = datetime.now(timezone.utc).replace(microsecond=0)
    jst = timezone(timedelta(hours=9))
    # 日本時間で書かれた 1 分前の時刻(時差を落とすと 9 時間先の未来になり、捨てられていた)
    recent = (now - timedelta(minutes=1)).astimezone(jst)
    assert _date_iso(recent.isoformat(timespec="milliseconds")) == (now - timedelta(minutes=1)).isoformat()
    ahead = (now + timedelta(hours=1)).astimezone(jst)
    assert _date_iso(ahead.isoformat(timespec="milliseconds")) is None


# --- 6. おすすめに出した記事を 2 ページ目以降の一覧に出さない --------------------------

def _row_ids(html):
    return [int(m) for m in re.findall(r'<article class="row[^"]*" data-id="(\d+)"', html)]


def _pick_ids(html):
    return [int(m) for m in re.findall(r'<article class="pick[^"]*" data-id="(\d+)"', html)]


@pytest.mark.parametrize("view", ["unread", "all"])
def test_pick_is_not_repeated_in_later_pages(db, settings, view):
    uid = make_user(db, admin=False)
    db.execute("UPDATE users SET cluster_news = 0 WHERE id = ?", (uid,))
    fid, fid2 = _feed(db, uid, "one"), _feed(db, uid, "two", folder="y")
    total = PAGE_SIZE * 2 + 10
    ids = [_article(db, fid if n % 2 else fid2, n, minutes_ago=n) for n in range(1, total + 1)]   # 新しい順
    # 新しい順で 1 ページ目・2 ページ目・3 ページ目にあたる記事を 1 件ずつおすすめにする(採点済みはこの 3 件だけ)
    picks = [ids[5], ids[PAGE_SIZE + 6], ids[PAGE_SIZE * 2 + 5]]   # 1 フィード 2 件までなので、フィードを分ける
    for aid in picks:
        db.execute("INSERT INTO user_articles(user_id, article_id, score) VALUES (?,?,?)", (uid, aid, 9.0))
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        pages = [c.get(f"/?view={view}&page={p}").text for p in (1, 2, 3, 4)]
    assert sorted(_pick_ids(pages[0])) == sorted(picks)      # おすすめは 1 ページ目の上にだけ出す
    assert all(_pick_ids(h) == [] for h in pages[1:])
    rows = [_row_ids(h) for h in pages]
    # おすすめの記事は、どのページの一覧にも出ない
    assert not set(picks) & {i for r in rows for i in r}
    # それ以外の記事は、ページをまたいで新しい順に 1 回ずつ出る(抜けも重複も無い)
    rest = [i for i in ids if i not in picks]
    assert rows[0] + rows[1] + rows[2] == rest
    assert [len(r) for r in rows] == [PAGE_SIZE, PAGE_SIZE, total - 3 - PAGE_SIZE * 2, 0]
    # 「次へ」は、一覧に続きがあるときだけ出す
    assert f"view={view}&page=2" in pages[0] and f"view={view}&page=3" in pages[1]
    assert f"view={view}&page=4" not in pages[2]


def test_feed_and_other_lists_still_show_picked_articles(db, settings):
    """おすすめを出さない一覧(フィードを選んだ一覧など)では、おすすめの記事も一覧に出す。"""
    uid = make_user(db, admin=False)
    fid = _feed(db, uid)
    ids = [_article(db, fid, n, minutes_ago=n) for n in range(1, 6)]
    db.execute("INSERT INTO user_articles(user_id, article_id, score, starred, starred_at) VALUES (?,?,?,1,?)",
               (uid, ids[2], 9.0, now_iso()))
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        assert _pick_ids(c.get("/").text) == [ids[2]]
        assert ids[2] not in _row_ids(c.get("/").text)
        assert _row_ids(c.get(f"/?feed={fid}&view=all").text) == ids
        assert _row_ids(c.get("/?view=later").text) == [ids[2]]
        # フォルダの一覧はおすすめを出すので、一覧からは外す
        html = c.get("/?folder=x&view=all").text
        assert _pick_ids(html) == [ids[2]] and _row_ids(html) == [i for i in ids if i != ids[2]]

