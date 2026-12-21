"""ミュート(表示しない語)。

利用者ごとに登録した語を、見出し(原題・訳)と本文冒頭(text_snippet)に含む記事を一覧から外す。
大文字小文字・全角半角の違いは無視する(NFKC + casefold)。

- 記事ごとに、見出し・訳・本文冒頭を正規化した文字列を articles.norm_text に持つ。記事の追加時は NULL で、
  見出し・訳・本文冒頭が変わったらトリガーで NULL に戻す(トリガーは SQL だけで書く)。
- 語を含む記事は利用者ごとに mute_hits に持ち、一覧の WHERE では「mute_hits に無い記事」で絞る
  (ページ送りや件数が SQL のまま正しくなり、語が多くても一覧の速さが変わらない)。
- refresh() が norm_text の無い記事を埋め、語を登録している利用者の mute_hits を更新する(定期ジョブと、
  ミュートを使う画面の表示前に呼ぶ)。語を変えたときは set_words() がその利用者の分を作り直す。
- 判定は Python の部分文字列検索なので、LIKE のワイルドカード(% _)もただの文字として扱う。
- 連続する空白は、語(保存時)と同じく記事側(norm_text)でも 1 つにまとめる(「foo  bar」のような記事にも
  「foo bar」が一致するように)。まとめ方を変えたときは NORM_VERSION を上げ、移行で norm_text を作り直させる。
- 一覧の表示(GET)の前に呼ぶ refresh は、書き込みのロックを短い時間だけ待ち、取れなければ既存の mute_hits のまま
  表示する(refresh_quietly)。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections import deque
import unicodedata
from contextlib import contextmanager

log = logging.getLogger(__name__)

MAX_WORDS = 200
MAX_LEN = 100
# norm_text の作り方の版(2: 連続する空白を 1 つにまとめた)
NORM_VERSION = 2
_VERSION_KEY = "mute_norm_ver"
# 一覧の表示の前に呼ぶ refresh で、書き込みのロックを待つ時間(ミリ秒)
QUIET_BUSY_MS = 2000
# refresh_quietly がロックを取れなかったとき、次に試すまで空ける時間(秒。1 回の表示で何度も待たないように)
QUIET_BACKOFF = 10.0
_quiet_skip_until = 0.0
# 語を保存したときの作り直し(rebuild_hits)で、1 回の書き込みトランザクションで調べる記事の数
REBUILD_CHUNK = 2000
# 語の保存の回数制限(利用者ごと・種類ごと。保存のたびに全記事を調べ直すので、連打で DB の書き込みを占有させない)
SAVE_LIMIT = 10
SAVE_WINDOW = 60.0
_saves: dict[tuple[str, int], deque] = {}
_saves_lock = threading.Lock()

_TRIGGER = """CREATE TRIGGER IF NOT EXISTS article_norm_upd AFTER UPDATE OF title, title_ja, text_snippet ON articles BEGIN
    UPDATE articles SET norm_text = NULL WHERE id = new.id;
END"""


def normalize(s: str | None) -> str:
    return unicodedata.normalize("NFKC", s or "").casefold()


def _flat(s: str | None) -> str:
    """正規化し、空白(改行を含む)の連続を 1 つの空白にまとめ、前後の空白を除く。"""
    return " ".join(normalize(s).split())


def _norm_text(title, title_ja, snippet) -> str:
    # 改行で区切る(語は 1 行なので、見出しと本文冒頭をまたいで一致しない)
    return "\n".join(_flat(t) for t in (title, title_ja, snippet))


def _stale(norm: str | None) -> bool:
    """以前の作り方(空白をまとめていない)の norm_text か。作り直しの要らないものは False(移行で使う)。"""
    if norm is None:
        return False
    parts = norm.split("\n")
    return len(parts) != 3 or any(p != " ".join(p.split()) for p in parts)


def setup(conn: sqlite3.Connection) -> None:
    """db._migrate から呼ぶ。"""
    conn.execute("CREATE INDEX IF NOT EXISTS idx_articles_norm_pending ON articles(id) WHERE norm_text IS NULL")
    conn.execute(_TRIGGER)
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (_VERSION_KEY,)).fetchone()
    if row is None or row[0] != str(NORM_VERSION):
        # 作り方が変わった記事だけ NULL に戻す(refresh で作り直す。それまでは今の mute_hits のまま)。
        # すべての行を書き換えると本文ごと書き直しになり時間がかかるので、Python で判定して絞る
        conn.create_function("kiji_mute_stale", 1, lambda v: 1 if _stale(v) else 0, deterministic=True)
        try:
            conn.execute("UPDATE articles SET norm_text = NULL WHERE norm_text IS NOT NULL AND kiji_mute_stale(norm_text)")
        finally:
            conn.create_function("kiji_mute_stale", 1, None)
        conn.execute("INSERT INTO app_settings(key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (_VERSION_KEY, str(NORM_VERSION)))


def clean(text: str | None) -> tuple[list[str], bool]:
    """設定画面の入力(1 行 1 語)を、保存する語の一覧にする。上限を超えて切り詰めたら 2 つ目が True。"""
    words: list[str] = []
    seen: set[str] = set()
    cut = False
    for line in (text or "").splitlines():
        w = " ".join(line.split())  # 前後の空白を除き、連続する空白を 1 つにする
        if not w:
            continue
        if len(w) > MAX_LEN:
            w, cut = w[:MAX_LEN], True
        key = normalize(w)
        if not key.strip() or key in seen:
            continue
        if len(words) >= MAX_WORDS:
            cut = True
            break
        seen.add(key)
        words.append(w)
    return words, cut


def words_from(raw: str | None) -> list[str]:
    """保存してある語(users.mute_words)を、判定に使う正規化した語にする。"""
    return list(word_map(raw))


def word_map(raw: str | None) -> dict[str, str]:
    """保存してある語を、判定に使う正規化した語 → 登録したときの表記 にする(並びは保存した順)。"""
    out: dict[str, str] = {}
    for w in (raw or "").splitlines()[:MAX_WORDS]:
        n = _flat(w)[:MAX_LEN * 2].strip()
        if n and n not in out:
            out[n] = " ".join(w.split())
    return out


def matched(words, *texts: str | None) -> str | None:
    """texts のどれかに含まれるミュート語(最初の 1 つ)。

    words は正規化した語の一覧か、word_map() の辞書。辞書なら登録したときの表記を返す。
    """
    if not words:
        return None
    text = "\n".join(_flat(t) for t in texts)
    w = next((w for w in words if w in text), None)
    return words[w] if w is not None and isinstance(words, dict) else w


def _hit(words: list[str], norm: str) -> bool:
    return any(w in norm for w in words)


def _begin(conn: sqlite3.Connection) -> None:
    # 読み取りから書き込みまでを 1 つのトランザクションにする(途中で記事が更新されても古い内容で上書きしない)
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def _users(conn: sqlite3.Connection) -> list[tuple[int, list[str]]]:
    out = []
    for r in conn.execute("SELECT id, mute_words FROM users WHERE mute_words != ''"):
        words = words_from(r["mute_words"])
        if words:
            out.append((r["id"], words))
    return out


def _refresh(conn: sqlite3.Connection) -> int:
    rows = conn.execute("SELECT id, title, title_ja, text_snippet FROM articles WHERE norm_text IS NULL").fetchall()
    if not rows:
        return 0
    users = _users(conn)
    # --- watch ---
    from . import watch  # 注目語(watch_hits)も、norm_text を作り直す記事について作り直す
    watchers = watch.users(conn)
    # --- /watch ---
    for r in rows:
        norm = _norm_text(r["title"], r["title_ja"], r["text_snippet"])
        conn.execute("UPDATE articles SET norm_text = ? WHERE id = ?", (norm, r["id"]))
        conn.execute("DELETE FROM mute_hits WHERE article_id = ?", (r["id"],))
        for uid, words in users:
            if _hit(words, norm):
                conn.execute("INSERT OR IGNORE INTO mute_hits(user_id, article_id) VALUES (?,?)", (uid, r["id"]))
        watch.apply(conn, watchers, r["id"], norm)  # --- watch ---
    return len(rows)


def refresh(db, busy_ms: int | None = None) -> int:
    """norm_text がまだ無い記事を処理する(無ければ索引を見るだけ)。処理した件数を返す。

    busy_ms を渡すと、書き込みのロックを待つのをその時間までにする(時間切れは sqlite3.OperationalError)。
    """
    if db.one("SELECT 1 FROM articles WHERE norm_text IS NULL LIMIT 1") is None:
        return 0
    with db.connect() as conn, short_busy(conn, busy_ms):
        _begin(conn)
        return _refresh(conn)


@contextmanager
def short_busy(conn: sqlite3.Connection, busy_ms: int | None):
    """ブロックの間だけ、ロックを待つ時間を busy_ms ミリ秒にする(None なら変えない)。

    トランザクションの途中では変えない(すでにロックを持っているか、呼び出し元の待ち方に任せる)。
    """
    old = None
    if busy_ms is not None and not conn.in_transaction:
        old = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        conn.execute(f"PRAGMA busy_timeout = {int(busy_ms)}")
    try:
        yield
    finally:
        if old is not None:
            conn.execute(f"PRAGMA busy_timeout = {int(old)}")


def refresh_quietly(db) -> None:
    """一覧の表示などの前に呼ぶ refresh。定期ジョブの書き込みと重なってロックが取れないときは、記録だけして
    既存の mute_hits のまま続ける(画面の表示を失敗させない。次の表示や定期ジョブで処理する)。"""
    global _quiet_skip_until
    if time.monotonic() < _quiet_skip_until:
        return
    try:
        refresh(db, busy_ms=QUIET_BUSY_MS)
    except sqlite3.OperationalError as e:
        _quiet_skip_until = time.monotonic() + QUIET_BACKOFF
        log.warning("ミュートの判定を後回しにしました: %s", e)


def save_allowed(kind: str, user_id: int, now: float | None = None) -> bool:
    """語の保存を受け付けてよいか(直近 SAVE_WINDOW 秒に SAVE_LIMIT 回まで)。受け付けるときは回数に数える。"""
    now = time.monotonic() if now is None else now
    with _saves_lock:
        q = _saves.setdefault((kind, user_id), deque())
        while q and now - q[0] >= SAVE_WINDOW:
            q.popleft()
        if len(q) >= SAVE_LIMIT:
            return False
        q.append(now)
        # 使われなくなった利用者の記録を残し続けない
        if len(_saves) > 1000:
            for key in [k for k, v in _saves.items() if not v or now - v[-1] >= SAVE_WINDOW]:
                _saves.pop(key, None)
        return True


# rebuild_hits が扱う語の列と、結果を入れる表(SQL に埋め込むので、この組み合わせだけを許す)
_HIT_TABLES = {"mute_words": "mute_hits", "watch_words": "watch_hits"}


def save_words(db, user_id: int, column: str, words: list[str]) -> None:
    """利用者の語(column)を保存し、norm_text の無い記事を埋めてから、その利用者の一致を作り直す。

    語の保存と norm_text の補完は短いトランザクション 1 つで行い、全記事の照合は rebuild_hits が
    小分けのトランザクションで行う(記事が多くても、DB の書き込みのロックを長く持ち続けない)。
    """
    if column not in _HIT_TABLES:
        raise ValueError(column)
    with db.connect() as conn:
        _begin(conn)
        conn.execute(f"UPDATE users SET {column} = ? WHERE id = ?", ("\n".join(words), user_id))
        _refresh(conn)
    rebuild_hits(db, user_id, column)


def rebuild_hits(db, user_id: int, column: str, chunk: int | None = None) -> None:
    """利用者の一致(mute_hits / watch_hits)を、記事 ID の順に REBUILD_CHUNK 件ずつ作り直す。

    小分けの各トランザクションの中で、その時点の利用者の語を読み直して照合する。途中で別の保存が
    語を変えても、後から始まった作り直しがすべての範囲を新しい語で上書きするので、最後は新しい語にそろう。
    norm_text がまだ無い記事(途中で追加・更新された記事)は、_refresh がそのときの語で一致を作る。
    """
    table = _HIT_TABLES[column]
    chunk = chunk or REBUILD_CHUNK
    last = 0
    while True:
        with db.connect() as conn:
            _begin(conn)
            row = conn.execute(f"SELECT {column} FROM users WHERE id = ?", (user_id,)).fetchone()
            norm_words = words_from(row[0] if row else "")
            if not norm_words:  # 語が無ければ、残りの範囲の一致を消して終わり
                conn.execute(f"DELETE FROM {table} WHERE user_id = ? AND article_id > ?", (user_id, last))
                return
            rows = conn.execute("SELECT id, norm_text FROM articles WHERE id > ? ORDER BY id LIMIT ?",
                                (last, chunk)).fetchall()
            if not rows:
                conn.execute(f"DELETE FROM {table} WHERE user_id = ? AND article_id > ?", (user_id, last))
                return
            hi = rows[-1][0]
            conn.execute(f"DELETE FROM {table} WHERE user_id = ? AND article_id > ? AND article_id <= ?",
                         (user_id, last, hi))
            conn.executemany(f"INSERT OR IGNORE INTO {table}(user_id, article_id) VALUES (?,?)",
                             [(user_id, r[0]) for r in rows if _hit(norm_words, r[1] or "")])
            last = hi


def set_words(db, user_id: int, words: list[str]) -> None:
    """利用者の語を保存し、その利用者の mute_hits を作り直す。"""
    save_words(db, user_id, "mute_words", words)


def user_words(db, user_id: int) -> dict[str, str]:
    """利用者のミュート語(正規化した語 → 登録したときの表記)。"""
    row = db.one("SELECT mute_words FROM users WHERE id = ?", (user_id,))
    return word_map(row["mute_words"] if row else "")


def active(db, user_id: int) -> bool:
    """利用者がミュート語を登録しているか。登録していれば、新しい記事の判定を済ませておく。"""
    row = db.one("SELECT mute_words != '' AS on_ FROM users WHERE id = ?", (user_id,))
    if not (row and row["on_"]):
        return False
    refresh_quietly(db)
    return True


def condition(user_id: int, hidden: bool = False) -> tuple[str, list]:
    """article_query の WHERE に足す条件。hidden=False はミュート語を含まない記事、True は含む記事。"""
    op = "IN" if hidden else "NOT IN"
    return f"a.id {op} (SELECT article_id FROM mute_hits WHERE user_id = ?)", [user_id]
