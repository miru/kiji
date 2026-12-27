"""4 周目の改善: 一覧の続き(おすすめの除外)、同じ記事への「興味なし」、画面の JS・CSS。"""
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from newsreader import recommend
from newsreader.app import PAGE_SIZE, PICKS
from newsreader.db import now_iso

from .test_cycle2_paging import _articles, _feed, _next, _rows, reader  # noqa: F401  (reader は fixture)
from .test_flow import _csrf
from .test_infinite_scroll import _chunk, _more

STATIC = Path(__file__).resolve().parent.parent / "newsreader" / "static"


def _picks(text):
    return [int(i) for i in re.findall(r'class="pick[^"]*"[^>]*data-id="(\d+)"', text)]


def _scored(reader, n):
    """どの記事にもおすすめの点数がある未読の記事(1 フィード 2 件までなので、フィードを分ける)。"""
    ids = []
    for f in range(n // 10):
        fid = _feed(reader.db, reader.uid, name=f"s{f}", folder="F")
        ids += _articles(reader.db, fid, 10)
    for i, aid in enumerate(ids):
        reader.db.execute("INSERT INTO user_articles(user_id, article_id, score) VALUES (?,?,?)",
                          (reader.uid, aid, 0.2 + 0.6 * (i % 97) / 97))
    return ids


def _read_everything(reader, step):
    """表示した記事をすべて既読にしながら最後まで進み、画面に出た記事の id を返す。"""
    token = _csrf(reader)
    text = reader.get("/?view=unread").text
    shown = _picks(text) + _rows(text)
    batch = list(shown)
    while url := step(text):
        assert reader.post("/api/mark-read", json={"ids": batch}, headers={"X-CSRF-Token": token}).status_code == 200
        text = reader.get(url).text
        batch = _picks(text) + _rows(text)
        shown += batch
    return shown


def test_scrolling_past_picks_does_not_hide_the_next_best(reader):
    """おすすめを既読にすると次点の記事が新しいおすすめになる。画面に出していないその記事を、続きから外さない。"""
    ids = _scored(reader, PAGE_SIZE * 4)
    assert len(_picks(reader.get("/?view=unread").text)) == PICKS
    shown = _read_everything(reader, _more)
    assert sorted(shown) == sorted(ids)      # どの記事もちょうど 1 回ずつ出る


def test_next_link_does_not_hide_the_next_best(reader):
    ids = _scored(reader, PAGE_SIZE * 4)
    assert sorted(_read_everything(reader, _next)) == sorted(ids)


def test_continuation_carries_the_picks_that_were_shown(reader):
    _scored(reader, PAGE_SIZE * 3)
    page1 = reader.get("/?view=unread").text
    picks = _picks(page1)
    url = _more(page1)
    for _ in range(2):
        assert sorted(int(i) for i in parse_qs(urlsplit(url).query)["picked"][0].split(",")) == sorted(picks)
        text = _chunk(reader, url)
        assert not set(_rows(text)) & set(picks)
        url = _more(text) or url


def test_bad_picked_values_are_ignored(reader):
    _articles(reader.db, reader.fid, PAGE_SIZE + 5)
    url = _more(reader.get("/?view=unread").text)
    expected = _rows(_chunk(reader, url))
    for bad in ("x", "1;drop", "-1", "9" * 40, ",".join(str(i) for i in range(5000)), "1%00"):
        assert _rows(_chunk(reader, f"{url}&picked={bad}")) == expected, bad


# --- 同じ URL の記事への「興味なし」 ---------------------------------------------------

def _twins(reader):
    a, b = (_feed(reader.db, reader.uid, name=n, folder="F") for n in ("ta", "tb"))
    ids = []
    for fid in (a, b):
        aid = reader.db.execute(
            "INSERT INTO articles(url_key, url_base, url, title, published_at, fetched_at) VALUES (?,?,?,?,?,?)",
            (f"f{fid}://twin.example/1", "//twin.example/1", "https://twin.example/1", f"架空の話題 {fid}", now_iso(), now_iso()))
        reader.db.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)", (aid, fid, "g"))
        reader.db.execute("INSERT INTO user_articles(user_id, article_id, score) VALUES (?,?,0.9)", (reader.uid, aid))
        ids.append(aid)
    return ids


def test_not_interested_covers_the_copy_from_another_feed(reader):
    x, y = _twins(reader)
    assert set(_picks(reader.get("/").text)) & {x, y}
    head = {"X-CSRF-Token": _csrf(reader)}
    assert reader.post(f"/api/articles/{x}/state", json={"feedback": -1}, headers=head).json()["feedback"] == -1
    assert not set(_picks(reader.get("/").text)) & {x, y}
    # 取り消せば両方とも戻る
    reader.post(f"/api/articles/{x}/state", json={"feedback": 0}, headers=head)
    assert set(_picks(reader.get("/").text)) & {x, y}
    # あとで読むは、押した記事だけに付く
    reader.post(f"/api/articles/{x}/state", json={"starred": True}, headers=head)
    assert reader.db.one("SELECT starred FROM user_articles WHERE article_id = ?", (y,))["starred"] == 0


def test_feedback_on_copies_is_learned_once(reader):
    x, y = _twins(reader)
    head = {"X-CSRF-Token": _csrf(reader)}
    reader.post(f"/api/articles/{x}/state", json={"feedback": 1}, headers=head)
    weights = [s["feedback"] for s in recommend._signals(reader.db, reader.uid) if s["id"] in (x, y)]
    assert sorted(weights) in ([1], [0, 1])


# --- 画面(動きは Chromium で確かめる。ここでは、直した作りが残っていることを確かめる) ---------------

def test_buttons_work_on_rows_added_later():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    # 続きの読み込みで足した行のボタンにも効くよう、document でまとめて受ける
    assert 'closest(".js-mark-ids")' in js and 'querySelectorAll(".js-mark-ids")' not in js
    # 1 回 500 件の上限があるので、どちらのボタンも分けて送る
    assert js.count('post("/api/mark-read"') == 1


def test_keyboard_focus_is_visible():
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert re.search(r"\.pick\.is-focused\s*\{", css)
    assert re.search(r"\.row, \.pick \{ scroll-margin-top:", css)
