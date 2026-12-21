"""注目語(見逃したくない語)。

利用者ごとに登録した語を、見出し(原題・訳)と本文冒頭(text_snippet)に含む記事に「注目」の印を付け、
トップページの「あなたへのおすすめ」の先頭に出す。ミュート(mute.py)と対になる機能で、語の扱いは同じ:

- 入力(1 行 1 語)の整え方・上限・正規化(NFKC + casefold、連続する空白を 1 つに)は mute.clean / mute.word_map を使う。
- 判定は mute.py が作る articles.norm_text への部分文字列検索。語を含む記事は利用者ごとに watch_hits に持つ。
  新しい記事・見出しが変わった記事は、mute._refresh が norm_text を作るときに watch_hits も作り直す
  (mute._refresh の「--- watch ---」の部分)。語を変えたときは set_words() がその利用者の分を作り直す。
- ミュートが優先する: ミュート語も含む記事は、一覧にもおすすめにも出さず、注目の印も付けない。
- おすすめの先頭に出すのは PICKS_MAX 件まで(注目語が広すぎても、ほかのおすすめが消えないように)。
  既読・非表示・「興味なし」・広告の記事は出さない(ふだんのおすすめと同じ条件)。
"""
from __future__ import annotations

import sqlite3

from . import mute

MAX_WORDS = mute.MAX_WORDS
MAX_LEN = mute.MAX_LEN
# おすすめの先頭に出す注目語の記事の上限
PICKS_MAX = 6

clean = mute.clean


def users(conn: sqlite3.Connection) -> list[tuple[int, list[str]]]:
    """注目語を登録している利用者と、その正規化した語。"""
    out = []
    for r in conn.execute("SELECT id, watch_words FROM users WHERE watch_words != ''"):
        words = mute.words_from(r["watch_words"])
        if words:
            out.append((r["id"], words))
    return out


def apply(conn: sqlite3.Connection, watchers: list[tuple[int, list[str]]], article_id: int, norm: str) -> None:
    """norm_text を作り直した記事 1 件の watch_hits を作り直す(mute._refresh から呼ぶ)。"""
    conn.execute("DELETE FROM watch_hits WHERE article_id = ?", (article_id,))
    for uid, words in watchers:
        if any(w in norm for w in words):
            conn.execute("INSERT OR IGNORE INTO watch_hits(user_id, article_id) VALUES (?,?)", (uid, article_id))


def set_words(db, user_id: int, words: list[str]) -> None:
    """利用者の注目語を保存し、その利用者の watch_hits を作り直す。"""
    # 語を保存して norm_text の無い記事を埋め(watch_hits もそこで作られる)、全記事の照合は小分けに行う
    mute.save_words(db, user_id, "watch_words", words)


def user_words(db, user_id: int) -> dict[str, str]:
    """利用者の注目語(正規化した語 → 登録したときの表記)。"""
    row = db.one("SELECT watch_words FROM users WHERE id = ?", (user_id,))
    return mute.word_map(row["watch_words"] if row else "")


def active(db, user_id: int) -> bool:
    """利用者が注目語を登録しているか。登録していれば、新しい記事の判定を済ませておく。"""
    row = db.one("SELECT watch_words != '' AS on_ FROM users WHERE id = ?", (user_id,))
    if not (row and row["on_"]):
        return False
    mute.refresh_quietly(db)
    return True


def condition(user_id: int) -> tuple[str, list]:
    """article_query の WHERE に足す条件(注目語を含む記事)。"""
    return "a.id IN (SELECT article_id FROM watch_hits WHERE user_id = ?)", [user_id]


def pin(watched: list, rows: list, limit: int = PICKS_MAX) -> list:
    """おすすめの候補(rows、スコア順)の先頭に、注目語の記事(watched)を limit 件まで置く。"""
    head = list(watched[:limit])
    ids = {r["id"] for r in head}
    return head + [r for r in rows if r["id"] not in ids]


def marked_ids(db, user_id: int, *groups) -> set[int]:
    """表示する記事の行(title・title_ja・text_snippet を持つ)のうち、注目の印を付ける記事の ID。

    groups は行のリストか、{代表の id: 行のリスト}(同じニュースのまとめ)。ミュート語を含む記事には付けない。
    """
    words = user_words(db, user_id)
    if not words:
        return set()
    muted = mute.user_words(db, user_id)
    out: set[int] = set()
    for g in groups:
        rows = [r for v in g.values() for r in v] if isinstance(g, dict) else (g or [])
        for r in rows:
            texts = (r["title"], r["title_ja"], r["text_snippet"])
            if mute.matched(words, *texts) and not mute.matched(muted, *texts):
                out.add(r["id"])
    return out
