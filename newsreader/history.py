"""最近読んだ記事(既読の履歴)と、「すべて既読にする」の取り消し。

- 「すべて既読にする」(POST /mark-all-read)で既読にした記事の ID を、1 回分(バッチ)ずつ利用者ごとに記録する。
- 記録は利用者ごとに新しいものから KEEP_PER_USER 件まで残し、PURGE_DAYS 日より古いものは定期処理で消す。
- 取り消し(「元に戻す」)は、自分のバッチで、作ってから UNDO_HOURS 時間以内、まだ取り消していないものだけ。
  そのバッチで既読にした記事のうち、今も既読のものだけを未読に戻す(ほかの記事・ほかの利用者には触れない)。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from .db import Database, now_iso

# 一覧の表示(view): すべての既読(既読にした順)と、記事画面で開いた記事(開いた順)
VIEWS = ("history", "history_opened")
ORDER = {"history": "ua.read_at DESC, a.id DESC", "history_opened": "ua.opened_at DESC, a.id DESC"}
KEEP_PER_USER = 20
PURGE_DAYS = 7
UNDO_HOURS = 24


def where(view: str) -> list[str]:
    """一覧の絞り込み条件(app.list_filter に足す)。"""
    if view == "history_opened":
        return ["ua.opened_at IS NOT NULL"]
    return ["ua.read_at IS NOT NULL"]


def _ago(hours: float = 0, days: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours, days=days)).replace(microsecond=0).isoformat()


def record_batch(db: Database, user_id: int, article_ids: list[int]) -> int | None:
    """「すべて既読にする」で既読にした記事を 1 回分として記録し、その ID を返す(0 件なら記録しない)。"""
    if not article_ids:
        return None
    with db.connect() as conn:
        cur = conn.execute("INSERT INTO read_batches(user_id, created_at, article_ids) VALUES (?,?,?)",
                           (user_id, now_iso(), json.dumps(sorted(set(int(i) for i in article_ids)))))
        batch_id = cur.lastrowid
        # 利用者ごとに新しいものから KEEP_PER_USER 件だけ残す
        conn.execute("""DELETE FROM read_batches WHERE user_id = ? AND id NOT IN
                        (SELECT id FROM read_batches WHERE user_id = ? ORDER BY id DESC LIMIT ?)""",
                     (user_id, user_id, KEEP_PER_USER))
    return batch_id


def _undoable(db: Database, user_id: int, batch_id) -> dict | None:
    try:
        batch_id = int(batch_id)
    except (TypeError, ValueError, OverflowError):
        return None
    # ID は 1 以上で、SQLite の整数(符号付き 64 ビット)に入る値だけ(?undo= に大きすぎる数を付けられても
    # 問い合わせでエラーにしない)
    if not 0 < batch_id < 2**63:
        return None
    row = db.one("""SELECT id, article_ids FROM read_batches
                    WHERE id = ? AND user_id = ? AND undone_at IS NULL AND created_at >= ?""",
                 (batch_id, user_id, _ago(hours=UNDO_HOURS)))
    if row is None:
        return None
    try:
        ids = [int(i) for i in json.loads(row["article_ids"])]
    except (TypeError, ValueError):
        return None
    return {"id": row["id"], "ids": ids}


def undo_offer(db: Database, user_id: int, batch_id) -> dict | None:
    """画面に「元に戻す」を出せるバッチなら {"id", "count"}(count は今も既読の記事の数)。"""
    batch = _undoable(db, user_id, batch_id)
    if batch is None:
        return None
    count = _count_still_read(db, user_id, batch["ids"])
    return {"id": batch["id"], "count": count} if count else None


def _count_still_read(db: Database, user_id: int, ids: list[int]) -> int:
    n = 0
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        n += db.one(f"""SELECT COUNT(*) AS n FROM user_articles WHERE user_id = ? AND read_at IS NOT NULL
                        AND article_id IN ({','.join('?' * len(chunk))})""", (user_id, *chunk))["n"]
    return n


def undo(db: Database, user_id: int, batch_id) -> int | None:
    """バッチの記事のうち今も既読のものを未読に戻し、戻した数を返す。取り消せないバッチなら None。"""
    batch = _undoable(db, user_id, batch_id)
    if batch is None:
        return None
    restored = 0
    with db.connect() as conn:
        # 同時に 2 回押されても 1 回だけ処理する
        if conn.execute("UPDATE read_batches SET undone_at = ? WHERE id = ? AND user_id = ? AND undone_at IS NULL",
                        (now_iso(), batch["id"], user_id)).rowcount != 1:
            return None
        ids = batch["ids"]
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            restored += conn.execute(
                f"""UPDATE user_articles SET read_at = NULL WHERE user_id = ? AND read_at IS NOT NULL
                    AND article_id IN ({','.join('?' * len(chunk))})""", (user_id, *chunk)).rowcount
    return restored


def purge(db: Database) -> int:
    """PURGE_DAYS 日より古い記録を消す(定期処理)。"""
    return db.execute("DELETE FROM read_batches WHERE created_at < ?", (_ago(days=PURGE_DAYS),))
