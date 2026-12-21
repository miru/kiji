"""MCP(Claude などの AI アプリからの接続)のアクセストークン。

- トークンは `kiji_mcp_` + 32 バイトの乱数(base64url)。発行したときに 1 度だけ画面に出し、データベースには
  SHA-256 のハッシュだけを保存する(乱数が十分に長いので、総当たりで元に戻せない)。
- トークンは発行した利用者として動き、その利用者に見える記事だけを扱う。利用者が無効(is_active = 0)のとき、
  パスワードの変更が必要なとき(must_change_password)、期限が切れたとき、失効させたときは使えない。
- can_write = 0 のトークンは読むだけ(「あとで読む」への追加などの書き込みのツールを出さない・受け付けない)。
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from .db import Database, now_iso

PREFIX = "kiji_mcp_"
MAX_PER_USER = 10
NAME_MAX = 60
# 発行するときに選べる有効期限(日。0 は無期限)
EXPIRY_CHOICES = (30, 90, 365, 0)
DEFAULT_EXPIRY = 90
# 最後に使った時刻(last_used_at)を書き込む間隔(要求のたびに書き込まない)
TOUCH_INTERVAL = timedelta(minutes=1)
# 期限が切れてからこの日数がたったトークンは消す(それまでは設定画面に「期限切れ」と出す)
PURGE_AFTER = timedelta(days=30)
# 1 つのトークンで 1 分間に受け付ける要求の数
RATE_PER_MINUTE = 120

# テーブル(mcp_tokens)は db.py の SCHEMA にある


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def clean_name(raw: str | None) -> str:
    name = " ".join((raw or "").split())  # 改行・制御文字の空白をまとめる
    name = "".join(c for c in name if c.isprintable())
    return name[:NAME_MAX] or "MCP クライアント"


def normalize_expiry(value) -> int:
    try:
        days = int(value)
    except (TypeError, ValueError):
        return DEFAULT_EXPIRY
    return days if days in EXPIRY_CHOICES else DEFAULT_EXPIRY


def count_for_user(db: Database, user_id: int) -> int:
    return db.one("SELECT COUNT(*) AS n FROM mcp_tokens WHERE user_id = ?", (user_id,))["n"]


def list_for_user(db: Database, user_id: int) -> list[dict]:
    now = now_iso()
    rows = db.query("""SELECT id, name, hint, can_write, created_at, expires_at, last_used_at FROM mcp_tokens
                       WHERE user_id = ? ORDER BY id DESC""", (user_id,))
    return [{**dict(r), "expired": r["expires_at"] is not None and r["expires_at"] <= now} for r in rows]


def create(db: Database, user_id: int, name: str, expiry_days: int, can_write: bool) -> str | None:
    """トークンを発行して、その文字列を返す(画面に 1 度だけ出す)。上限に達していれば None。"""
    token = PREFIX + secrets.token_urlsafe(32)
    expires = None
    if expiry_days:
        expires = (datetime.now(timezone.utc) + timedelta(days=expiry_days)).replace(microsecond=0).isoformat()
    with db.connect() as conn:
        if not conn.in_transaction:  # 同時に発行しても上限を超えないように
            conn.execute("BEGIN IMMEDIATE")
        n = conn.execute("SELECT COUNT(*) FROM mcp_tokens WHERE user_id = ?", (user_id,)).fetchone()[0]
        if n >= MAX_PER_USER:
            return None
        conn.execute(
            """INSERT INTO mcp_tokens(user_id, name, token_hash, hint, can_write, created_at, expires_at)
               VALUES (?,?,?,?,?,?,?)""",
            (user_id, clean_name(name), _digest(token), token[-4:], 1 if can_write else 0, now_iso(), expires))
    return token


def revoke(db: Database, user_id: int, token_id: int) -> bool:
    """利用者が自分のトークンを失効させる(行を消す)。他人のトークンの ID なら何もしない。"""
    return db.execute("DELETE FROM mcp_tokens WHERE id = ? AND user_id = ?", (token_id, user_id)) > 0


def revoke_all(db: Database, user_id: int) -> int:
    return db.execute("DELETE FROM mcp_tokens WHERE user_id = ?", (user_id,))


def looks_like_token(value: str | None) -> bool:
    return bool(value) and value.startswith(PREFIX) and 20 <= len(value) <= 200 and value.isascii()


def verify(db: Database, token: str | None):
    """トークンを確かめ、使えるなら (トークンの行, 利用者の行) を返す。使えなければ None。"""
    if not looks_like_token(token):
        return None
    row = db.one("SELECT * FROM mcp_tokens WHERE token_hash = ?", (_digest(token),))
    if row is None:
        return None
    now = now_iso()
    if row["expires_at"] is not None and row["expires_at"] <= now:
        return None
    user = db.one("SELECT * FROM users WHERE id = ?", (row["user_id"],))
    if user is None or not user["is_active"] or user["must_change_password"]:
        return None
    last = row["last_used_at"]
    if last is None or last < (datetime.now(timezone.utc) - TOUCH_INTERVAL).replace(microsecond=0).isoformat():
        db.execute("UPDATE mcp_tokens SET last_used_at = ? WHERE id = ?", (now, row["id"]))
    return row, user


def purge(db: Database) -> int:
    """期限が切れてから PURGE_AFTER たったトークンを消す。"""
    cutoff = (datetime.now(timezone.utc) - PURGE_AFTER).replace(microsecond=0).isoformat()
    return db.execute("DELETE FROM mcp_tokens WHERE expires_at IS NOT NULL AND expires_at < ?", (cutoff,))


class RateLimiter:
    """トークンごとの、1 分間の要求の数の上限(プロセス内で数える)。"""

    def __init__(self, per_minute: int | None = None, window: float = 60.0):
        self.per_minute, self.window = per_minute or RATE_PER_MINUTE, window
        self._lock = threading.Lock()
        self._hits: dict[int, deque] = {}

    def allow(self, key: int) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= now - self.window:
                hits.popleft()
            if len(hits) >= self.per_minute:
                return False
            hits.append(now)
            if len(self._hits) > 10000:  # 使われなくなったトークンの記録を捨てる
                for k in [k for k, v in self._hits.items() if not v or v[-1] <= now - self.window]:
                    del self._hits[k]
            return True
