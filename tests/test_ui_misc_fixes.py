"""監査(fix-U)の修正のテスト: Discord に送る URL のエスケープ、「すべて既読」の戻り先のクエリ、
注目語・表示しない語の保存の回数制限と小分けの作り直し。"""
import re
from urllib.parse import parse_qs, unquote, urlsplit

from fastapi.testclient import TestClient

from newsreader import mute, share, watch
from newsreader.app import _next_with_query, create_app

from .test_flow import _csrf, _login
from .test_history import _setup
from .test_watch_related import _article, _world

# --- U10: Discord・Slack に送る記事の URL ---------------------------------------------

_UNSAFE = re.compile(r"[\s\[\]()<>`|]")


def test_safe_url_encodes_markdown_chars():
    evil = "https://example.jp/a b)[公式](https://evil.example)<x>`c`||s||\t"
    out = share.safe_url(evil)
    assert not _UNSAFE.search(out)
    assert out == ("https://example.jp/a%20b%29%5B公式%5D%28https://evil.example%29%3Cx%3E%60c%60%7C%7Cs%7C%7C%09")
    # ふつうの URL・すでにエンコード済みの URL は変えない
    for url in ("https://example.jp/a?x=1&y=2#frag", "https://example.jp/%E3%81%82?q=%20"):
        assert share.safe_url(url) == url
    # IPv6 アドレスのホストの角かっこは残し、それより後ろだけをエンコードする
    assert share.safe_url("http://[2001:db8::1]:8080/a(b)") == "http://[2001:db8::1]:8080/a%28b%29"
    # 全角の空白などもエンコードする
    assert share.safe_url("https://example.jp/a\u3000b") == "https://example.jp/a%E3%80%80b"


def test_discord_payload_url_cannot_make_masked_link():
    url = "https://example.jp/x)[公式サイト](https://evil.example/login) `code` <https://evil.example>"
    p = share.build_payload("discord", "見出し", url, "ひとこと")
    last = p["content"].splitlines()[-1]
    assert last == share.safe_url(url)
    assert not _UNSAFE.search(last)
    assert "](" not in p["content"] and "<https://evil" not in p["content"]
    # Slack も同じ URL を送る(< > はもともとエスケープされる)
    t = share.build_payload("slack", "見出し", url)["text"]
    assert t.splitlines()[-1] == share.safe_url(url)


def test_discord_payload_within_2000_with_long_comment_and_url():
    url = "https://example.jp/" + "a" * (share.MAX_ARTICLE_URL - 19)
    p = share.build_payload("discord", "見出し", url, "c" * share.MAX_COMMENT)
    assert len(p["content"]) <= 2000 and p["content"].endswith(url)


def test_send_rejects_url_too_long_after_encoding(db, settings):
    import asyncio
    url = "https://example.jp/" + " " * 600  # エンコードすると 3 倍の長さになる
    r = asyncio.run(share.send(db, settings, 1, 1, 1, "t", url))
    assert r["ok"] is False and r["status"] == 400


# --- U11: 戻り先のクエリとフラグメント ---------------------------------------------------

def test_next_with_query_keeps_fragment_and_replaces_params():
    assert _next_with_query("/?view=all#list", {"msg": "済み"}) == "/?view=all&msg=%E6%B8%88%E3%81%BF#list"
    assert _next_with_query("/vuln?view=all&msg=old&undo=3", {"msg": "x", "undo": "9"}) == "/vuln?view=all&msg=x&undo=9"
    assert _next_with_query("/", {"msg": "x"}) == "/?msg=x"
    # アプリの外へは転送しない
    for bad in ("//evil.example/#a", "https://evil.example/", "/\\evil.example", ""):
        assert _next_with_query(bad, {"msg": "x"}) == "/?msg=x"


def test_mark_all_read_and_undo_redirect_with_fragment(db, settings, feed_server):
    _setup(db, settings, feed_server)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c)
        home = c.get("/?view=all").text
        upto = int(re.search(r'name="upto" value="(\d+)"', home).group(1))
        r = c.post("/mark-all-read", data={"csrf": token, "view": "all", "upto": upto,
                                           "next": "/?view=all&msg=old#list"}, follow_redirects=False)
        loc = urlsplit(r.headers["location"])
        assert loc.fragment == "list"
        q = parse_qs(loc.query)
        assert q["view"] == ["all"] and len(q["msg"]) == 1 and "既読にしました" in q["msg"][0]
        batch = q["undo"][0]
        page = c.get(r.headers["location"]).text  # 取り消しの案内が出る(クエリとして届いている)
        assert f'name="batch" value="{batch}"' in page
        r = c.post("/mark-all-read/undo", data={"csrf": token, "batch": batch, "next": "/?view=all#list"},
                   follow_redirects=False)
        loc = urlsplit(r.headers["location"])
        assert loc.fragment == "list" and "未読に戻しました" in unquote(parse_qs(loc.query)["msg"][0])


# --- U12: 語の保存の回数制限と、小分けの作り直し ----------------------------------------------

def test_save_words_rate_limited(db, settings):
    sato, suzuki, *_ = _world(db)
    app = create_app(settings, db)
    with TestClient(app) as c, TestClient(app) as c2:
        _login(c)
        _login(c2, "suzuki")
        token, token2 = _csrf(c, "/settings"), _csrf(c2, "/settings")
        # CSRF なしは回数に数えない
        for _ in range(3):
            assert c.post("/settings/watch", data={"words": "x"}).status_code == 403
        for i in range(mute.SAVE_LIMIT):
            r = c.post("/settings/watch", data={"csrf": token, "words": f"語{i}"}, follow_redirects=False)
            assert "msg=" in r.headers["location"]
        r = c.post("/settings/watch", data={"csrf": token, "words": "あふれ"}, follow_redirects=False)
        assert r.status_code == 303 and "error=" in r.headers["location"] and r.headers["location"].endswith("#watch")
        assert db.one("SELECT watch_words FROM users WHERE id = ?", (sato,))["watch_words"] == f"語{mute.SAVE_LIMIT - 1}"
        assert "何度も保存した" in c.get(r.headers["location"]).text
        # 種類ごと・利用者ごとに数える
        r = c.post("/settings/mute", data={"csrf": token, "words": "ネタバレ"}, follow_redirects=False)
        assert "msg=" in r.headers["location"]
        r = c2.post("/settings/watch", data={"csrf": token2, "words": "EV"}, follow_redirects=False)
        assert "msg=" in r.headers["location"]
        for _ in range(mute.SAVE_LIMIT):
            c.post("/settings/mute", data={"csrf": token, "words": "ネタバレ"}, follow_redirects=False)
        r = c.post("/settings/mute", data={"csrf": token, "words": "別の語"}, follow_redirects=False)
        assert "error=" in r.headers["location"] and r.headers["location"].endswith("#mute")
        assert db.one("SELECT mute_words FROM users WHERE id = ?", (sato,))["mute_words"] == "ネタバレ"


def test_save_allowed_window():
    assert all(mute.save_allowed("watch", 99, now=100.0 + i) for i in range(mute.SAVE_LIMIT))
    assert not mute.save_allowed("watch", 99, now=100.0 + mute.SAVE_LIMIT)
    assert mute.save_allowed("watch", 99, now=100.0 + mute.SAVE_WINDOW)  # 最初の保存から 1 分たてば受け付ける
    assert mute.save_allowed("mute", 99, now=100.0 + mute.SAVE_LIMIT)


def _hits(db, table, uid):
    return {r[0] for r in db.query(f"SELECT article_id FROM {table} WHERE user_id = ?", (uid,))}


def test_rebuild_hits_in_small_transactions(db, settings, monkeypatch):
    sato, suzuki, tech, car, _ = _world(db)
    ids = [_article(db, tech, f"量子の話 {i}" if i % 3 == 0 else f"天気の話 {i}") for i in range(11)]
    want = {aid for i, aid in enumerate(ids) if i % 3 == 0}
    mute.refresh(db)
    begins = []
    orig = mute._begin
    monkeypatch.setattr(mute, "_begin", lambda conn: (begins.append(1), orig(conn)))
    monkeypatch.setattr(mute, "REBUILD_CHUNK", 3)
    # 古い一致(消えた記事や語に合わない記事)は残らない
    db.execute("INSERT INTO watch_hits(user_id, article_id) VALUES (?,?)", (sato, ids[1]))
    watch.set_words(db, sato, ["量子"])
    assert _hits(db, "watch_hits", sato) == want
    assert len(begins) >= 1 + 11 // 3  # 語の保存と、3 件ずつの照合が別々のトランザクション
    begins.clear()
    mute.set_words(db, sato, ["天気"])
    assert _hits(db, "mute_hits", sato) == set(ids) - want
    assert len(begins) >= 1 + 11 // 3
    # ほかの利用者の一致は変えない
    watch.set_words(db, suzuki, ["話"])
    assert _hits(db, "watch_hits", sato) == want and _hits(db, "watch_hits", suzuki) == set(ids)
    # 語を消すとすべて消える
    watch.set_words(db, sato, [])
    mute.set_words(db, sato, [])
    assert _hits(db, "watch_hits", sato) == set() and _hits(db, "mute_hits", sato) == set()
    assert _hits(db, "watch_hits", suzuki) == set(ids)


def test_rebuild_uses_latest_words_when_changed_midway(db, settings, monkeypatch):
    """小分けごとにその時点の語を読み直す(途中で別の保存が語を変えても、後の範囲は新しい語で照合し、
    語を変えた保存の作り直しが終われば、すべて新しい語の一致にそろう)。"""
    sato, _, tech, _, _ = _world(db)
    ids = [_article(db, tech, "量子の話" if i % 2 else "天気の話") for i in range(8)]
    mute.refresh(db)
    monkeypatch.setattr(mute, "REBUILD_CHUNK", 2)
    db.execute("UPDATE users SET watch_words = ? WHERE id = ?", ("量子", sato))
    seen = []
    orig = mute.words_from

    def words_from(raw):
        seen.append(raw)
        return orig("量子" if len(seen) == 1 else "天気")  # 1 つめの小分けの後で語が「天気」に変わった

    monkeypatch.setattr(mute, "words_from", words_from)
    mute.rebuild_hits(db, sato, "watch_words")
    assert len(seen) >= 4  # 小分けごとに読み直している
    assert _hits(db, "watch_hits", sato) == {ids[1]} | {aid for i, aid in enumerate(ids) if i >= 2 and i % 2 == 0}
    monkeypatch.setattr(mute, "words_from", orig)
    db.execute("UPDATE users SET watch_words = ? WHERE id = ?", ("天気", sato))
    mute.rebuild_hits(db, sato, "watch_words")
    assert _hits(db, "watch_hits", sato) == {aid for i, aid in enumerate(ids) if i % 2 == 0}


# --- U2・U5・U7・U8: 画面の作り ------------------------------------------------------------

def test_settings_nav_order_and_textarea_labels(db, settings):
    _world(db)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        html = c.get("/settings").text
        nav = re.search(r'<nav class="tabs">(.*?)</nav>', html, re.S).group(1)
        links = re.findall(r'href="([^"]+)"', nav)
        sections = re.findall(r'<section id="([^"]+)"', html)
        # 設定の中の見出しへのリンクは、画面の並びと同じ順。パスワード(別の画面)は最後
        assert [h[1:] for h in links if h.startswith("#")] == [s for s in sections if f'href="#{s}"' in nav]
        assert links[-1].endswith("/password")
        for name, h in (("profile", "profile-h"), ("words", "watch-h"), ("words", "mute-h")):
            assert f'id="{h}"' in html
            assert re.search(rf'<textarea name="{name}"[^>]*aria-labelledby="{h}"', html)
        assert "table-scroll" in c.get("/admin").text and "admin-users" in c.get("/admin").text
