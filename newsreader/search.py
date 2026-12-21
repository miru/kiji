"""記事の全文検索(SQLite FTS5 の trigram トークナイザ)。

- 索引 article_fts は記事 ID を rowid にし、見出し(原題・訳)と本文のテキストを正規化(NFKC + casefold)して持つ。
  trigram なので日本語も分かち書きなしで部分一致検索できる。検索語も同じく正規化するので、大文字小文字・
  全角半角の違いは、3 文字未満の語(LIKE で探す)でも、英字以外(ギリシャ文字など)でも区別しない。
- 本文は、元記事から取得した本文があればその冒頭、無ければフィードの要約(または本文冒頭)を BODY_LIMIT 文字まで、
  本文の訳文を TRANS_LIMIT 文字まで入れる(要約と取得した本文は重なることが多いので両方は入れない。
  索引の大きさを抑えるため。以前は要約・本文・訳文をそれぞれ 8000 文字まで入れていて、データベースが約 3 倍になった)。
- 記事の追加・更新はトリガーで search_pending に積み、refresh() がまとめて索引に反映する
  (HTML からテキストを抜く処理は Python で行うため。トリガーは SQL だけで書き、古い版に戻しても動くようにする)。
  記事の削除(保持期間による purge など)はトリガーで索引からすぐに消す。
- refresh() は定期ジョブの最後と検索の直前に呼ぶ。既存の記事は移行時に積むだけにして、起動を遅くしない。
  索引の作り方を変えたとき(INDEX_VERSION)も、既存の記事を積み直すだけにする(作り直すまでは古い索引で探せる)。
- SQLite が FTS5 / trigram に対応していないとき(対応した SQLite で作ったデータベースを、対応していない SQLite で
  開いたときを含む)は、トリガーを外し、見出しと本文冒頭(mute.py の norm_text)への LIKE 検索で代用する。
"""
from __future__ import annotations

import html
import logging
import re
import sqlite3
import time
import unicodedata

from . import mute

log = logging.getLogger(__name__)

MAX_QUERY = 200        # 検索語全体の長さの上限
MAX_TERMS = 8          # 語数の上限(AND)
TITLE_LIMIT = 1000     # 索引に入れる見出し(原題と訳)の長さの上限
BODY_LIMIT = 2000      # 索引に入れる本文(取得した本文、無ければフィードの要約)の長さの上限
TRANS_LIMIT = 1000     # 索引に入れる本文の訳文の長さの上限
BATCH = 300
# 索引の作り方の版。変えたら移行時に既存の記事をすべて積み直す
# (2: 正規化に casefold を加え、本文の重複を除いて短くした)
INDEX_VERSION = 2
_VERSION_KEY = "search_index_ver"

_TRIGGER_NAMES = ("article_fts_ins", "article_fts_upd", "article_fts_del")
_TRIGGERS = [
    # 追加・更新された記事は search_pending に積む(索引への反映は refresh() で)
    """CREATE TRIGGER IF NOT EXISTS article_fts_ins AFTER INSERT ON articles BEGIN
         INSERT OR IGNORE INTO search_pending(article_id) VALUES (new.id);
       END""",
    """CREATE TRIGGER IF NOT EXISTS article_fts_upd
         AFTER UPDATE OF title, title_ja, text_snippet, summary_html, full_html, trans_html ON articles BEGIN
         INSERT OR IGNORE INTO search_pending(article_id) VALUES (new.id);
       END""",
    # 削除された記事はすぐに索引から消す
    """CREATE TRIGGER IF NOT EXISTS article_fts_del AFTER DELETE ON articles BEGIN
         DELETE FROM article_fts WHERE rowid = old.id;
         DELETE FROM search_pending WHERE article_id = old.id;
       END""",
]

_TAG = re.compile(r"<(script|style)\b.*?</\1\s*>|<[^>]*>", re.S | re.I)
_SPACE = re.compile(r"\s+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]")


def normalize(s: str | None) -> str:
    """全角・半角、大文字・小文字などの違いをそろえる(索引と検索語の両方に使う。mute.normalize と同じ)。"""
    return unicodedata.normalize("NFKC", s or "").casefold()


def html_text(raw: str | None, limit: int = BODY_LIMIT) -> str:
    """HTML からテキストを抜く(索引用。速さを優先して正規表現で済ませる)。"""
    if not raw:
        return ""
    text = html.unescape(_TAG.sub(" ", raw[: limit * 4]))
    return _SPACE.sub(" ", text).strip()[:limit]


def index_text(r) -> tuple[str, str]:
    """記事の行(title, title_ja, text_snippet, summary_html, full_html, trans_html)から、索引に入れる見出しと本文。"""
    title = normalize(f"{r['title'] or ''}\n{r['title_ja'] or ''}"[:TITLE_LIMIT])
    # 取得した本文はフィードの要約を含むことが多いので、あれば本文だけにする
    main = (html_text(r["full_html"]) or html_text(r["summary_html"])
            or _SPACE.sub(" ", r["text_snippet"] or "").strip()[:BODY_LIMIT])
    body = normalize("\n".join(p for p in (main, html_text(r["trans_html"], TRANS_LIMIT)) if p))
    return title, body


def _is_transient(e: sqlite3.OperationalError) -> bool:
    """ロック待ちの時間切れなど、一時的なエラーか(FTS5 が使えないこととは区別する)。"""
    msg = str(e).lower()
    return "locked" in msg or "busy" in msg


def _probe(conn: sqlite3.Connection) -> bool:
    """索引の仮想テーブルが、この SQLite で使えるか。"""
    try:
        conn.execute("SELECT 1 FROM article_fts LIMIT 0").fetchall()
        return True
    except sqlite3.OperationalError as e:
        if _is_transient(e):
            raise
        return False


def _disable(conn: sqlite3.Connection) -> None:
    """索引が使えないときは、トリガーを外す(残すと記事の削除がすべて失敗する)。

    索引の版も消しておき、FTS5 に対応した SQLite でまた開いたときに、既存の記事をすべて積み直させる
    (トリガーが無い間に追加・更新・削除された記事を索引に反映するため)。
    """
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name IN (%s)" % ",".join("?" * len(_TRIGGER_NAMES)),
        _TRIGGER_NAMES)}
    for name in _TRIGGER_NAMES:
        if name in names:
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    if conn.execute("SELECT 1 FROM app_settings WHERE key = ?", (_VERSION_KEY,)).fetchone():
        conn.execute("DELETE FROM app_settings WHERE key = ?", (_VERSION_KEY,))
    if names:
        log.warning("この SQLite では記事の検索の索引(FTS5 の trigram)を使えないため、索引の更新を止め、"
                    "簡易検索(LIKE)にします")


_CREATE = "CREATE VIRTUAL TABLE IF NOT EXISTS article_fts USING fts5(title, body, tokenize = 'trigram')"


def setup(conn: sqlite3.Connection) -> bool:
    """索引の仮想テーブルとトリガーを作る(db._migrate から呼ぶ)。FTS5 / trigram が使えなければ False。"""
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'article_fts'").fetchone()
    if not exists:
        try:
            # 同時に起動した別のプロセスが先に作っていても失敗しないように IF NOT EXISTS を付ける
            conn.execute(_CREATE)
        except sqlite3.OperationalError as e:
            if _is_transient(e):
                raise
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'article_fts'").fetchone():
                log.warning("FTS5 の trigram が使えないため、記事の検索は簡易検索(LIKE)になります: %s", e)
                _disable(conn)
                return False
    if not _probe(conn):
        _disable(conn)
        return False
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (_VERSION_KEY,)).fetchone()
    stale = exists and (row is None or row[0] != str(INDEX_VERSION))
    if stale:
        # 作り方の古い索引(または FTS5 の無い SQLite で使っていた間に古くなった索引)は捨てて作り直す。
        # 1 件ずつ置き換えると、古い索引の削除の記録が溜まってかえって大きくなるため
        # (空いたページは再利用される。ファイル自体を小さくするには VACUUM が要る)
        conn.execute("DROP TABLE article_fts")
        conn.execute(_CREATE)
    for sql in _TRIGGERS:
        conn.execute(sql)
    if not exists or stale:
        # 既存の記事は積むだけにする(索引の作成は定期ジョブと検索のときに少しずつ。作り終えるまでは一部の記事が
        # 検索に出ない)
        conn.execute("INSERT OR IGNORE INTO search_pending(article_id) SELECT id FROM articles")
        conn.execute("INSERT INTO app_settings(key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (_VERSION_KEY, str(INDEX_VERSION)))
    return True


def available(db) -> bool:
    """索引で検索できるか。索引があってもこの SQLite で使えなければ、トリガーを外して False を返す。"""
    with db.connect() as conn:
        if _probe(conn):
            return True
        _disable(conn)
        return False


def pending_count(db) -> int:
    return db.one("SELECT COUNT(*) AS n FROM search_pending")["n"]


def refresh(db, budget: float | None = None, busy_ms: int | None = None) -> int:
    """search_pending に積まれた記事を索引に反映する。budget 秒を超えたら途中でやめる。反映した件数を返す。

    busy_ms を渡すと、書き込みのロックを待つのをその時間までにする(時間切れは sqlite3.OperationalError)。
    """
    if not available(db):
        return 0
    done = 0
    start = time.monotonic()
    while True:
        with db.connect() as conn, mute.short_busy(conn, busy_ms):
            # 読み取りから書き込みまでを 1 つのトランザクションにする(途中で記事が更新されても古い内容で索引を上書きしない)
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """SELECT p.article_id AS id, a.title, a.title_ja, a.text_snippet, a.summary_html, a.full_html, a.trans_html
                   FROM search_pending p LEFT JOIN articles a ON a.id = p.article_id
                   ORDER BY p.article_id DESC LIMIT ?""", (BATCH,)).fetchall()
            if not rows:
                return done
            for r in rows:
                conn.execute("DELETE FROM article_fts WHERE rowid = ?", (r["id"],))
                if r["title"] is not None:  # 記事が消えていれば索引にも入れない
                    title, body = index_text(r)
                    conn.execute("INSERT INTO article_fts(rowid, title, body) VALUES (?,?,?)", (r["id"], title, body))
                conn.execute("DELETE FROM search_pending WHERE article_id = ?", (r["id"],))
            done += len(rows)
        if budget is not None and time.monotonic() - start > budget:
            return done


def split_terms(q: str | None) -> tuple[list[str], bool]:
    """検索語を空白(全角を含む)で分ける。正規化し、重複を除き、数と長さを制限する。

    語が MAX_TERMS を超えて切り捨てたときは 2 つ目が True。
    """
    terms: list[str] = []
    # 制御文字(NUL など。LIKE のパターンがそこで切れてしまう)は空白として扱う
    q = _CONTROL.sub(" ", normalize((q or "")[:MAX_QUERY]))
    for t in q.split():
        t = t[:100]
        if t and t not in terms:
            terms.append(t)
    return terms[:MAX_TERMS], len(terms) > MAX_TERMS


def parse_terms(q: str | None) -> list[str]:
    return split_terms(q)[0]


def _like(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def conditions(terms: list[str], fts: bool) -> tuple[list[str], list]:
    """article_query の WHERE に足す条件(すべての語を含む記事)。terms は parse_terms() で正規化したもの。

    3 文字以上の語は FTS の MATCH(各語をダブルクォートでくくった文字列リテラルにするので、記号や
    FTS の構文は効かない)、3 文字未満の語(日本語の 2 文字語など)は trigram の MATCH が効かないので LIKE で探す
    (LIKE は英字の大文字小文字しか同一視しないが、索引も検索語も正規化してあるので問題ない)。
    FTS が使えないときは、正規化した見出しと本文冒頭(articles.norm_text、mute.py が埋める)を LIKE で探す
    (まだ埋まっていない記事は元の見出しと本文冒頭で探す)。
    """
    if not terms:
        return ["0"], []
    if not fts:
        where, params = [], []
        for t in terms:
            where.append("(a.norm_text LIKE ? ESCAPE '\\' OR (a.norm_text IS NULL AND (a.title LIKE ? ESCAPE '\\' "
                         "OR COALESCE(a.title_ja, '') LIKE ? ESCAPE '\\' OR COALESCE(a.text_snippet, '') LIKE ? ESCAPE '\\')))")
            params += [_like(t)] * 4
        return where, params
    sub, params = [], []
    long_terms = [t for t in terms if len(t) >= 3]
    if long_terms:
        sub.append("article_fts MATCH ?")
        params.append(" ".join('"' + t.replace('"', '""') + '"' for t in long_terms))
    for t in terms:
        if len(t) < 3:
            sub.append("(article_fts.title LIKE ? ESCAPE '\\' OR article_fts.body LIKE ? ESCAPE '\\')")
            params += [_like(t)] * 2
    return [f"a.id IN (SELECT rowid FROM article_fts WHERE {' AND '.join(sub)})"], params
