"""記事ごとに 1 回だけ外部 API を呼ぶための同時実行の管理(要点・本文の翻訳)。

- 同じ記事の要求が同時に来たら、最初の 1 件(lead)だけが API を呼び、残り(wait)はその完了を待って
  保存済みの結果を使う(API を二重に呼ばず、待った側の上限にも数えない)。
- 1 人あたりの同時実行数(待っている分を含む)を per_user までにする。API の応答待ちで
  asyncio.to_thread の共有スレッドを 1 人が使い切らないようにするため。
- 1 プロセスの中でだけ有効(このアプリは 1 プロセスで動かす)。
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator

BUSY = "busy"
WAIT = "wait"
LEAD = "lead"


class Gate:
    def __init__(self, per_user: int = 2, wait_seconds: float = 900):
        self.per_user = per_user
        self.wait_seconds = wait_seconds
        # 上限の確認と記録(予約)を不可分に行うときにも使う
        self.limit_lock = threading.Lock()
        self._lock = threading.Lock()
        self._events: dict[int, threading.Event] = {}
        self._users: dict[int, int] = {}

    @contextmanager
    def enter(self, key: int, user_id: int) -> Iterator[str]:
        """BUSY(同時実行数の上限)・WAIT(ほかの要求の完了を待った後)・LEAD(自分が API を呼ぶ)のどれかを返す。"""
        with self._lock:
            if self._users.get(user_id, 0) >= self.per_user:
                state, ev = BUSY, None
            elif key in self._events:
                state, ev = WAIT, self._events[key]
            else:
                state, ev = LEAD, threading.Event()
                self._events[key] = ev
            if state != BUSY:
                self._users[user_id] = self._users.get(user_id, 0) + 1
        try:
            if state == WAIT:
                ev.wait(self.wait_seconds)
            yield state
        finally:
            if state != BUSY:
                with self._lock:
                    n = self._users.get(user_id, 0) - 1
                    if n > 0:
                        self._users[user_id] = n
                    else:
                        self._users.pop(user_id, None)
                    if state == LEAD:
                        self._events.pop(key, None)
                        ev.set()

    def active(self, user_id: int) -> int:
        with self._lock:
            return self._users.get(user_id, 0)
