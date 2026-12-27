"""元記事ページから本文だけを抜き出す(広告・ナビゲーションを除く)。

- 取得は netguard の SSRF 対策(接続時の確認とフック)を通し、全体で TOTAL_TIMEOUT 秒まで。
- 本文の抽出(trafilatura)と HTML の掃除は重いので、専用のスレッド(同時に EXTRACT_WORKERS 件まで)で行う
  (イベントループを止めず、ほかの処理が使うスレッドも使い切らない)。
- 取得に失敗した記事は RETRY_FAILED_SECONDS 秒のあいだ取得し直さない(同じ記事への要求を繰り返して、
  サーバーに何度も外部へ取りに行かせることができないように)。同じ記事を取得している最中の要求は、
  その取得が終わるのを待って結果だけを使う。
"""
from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import httpx
import trafilatura
from starlette.concurrency import run_in_threadpool

from . import adfilter, netguard
from .config import Settings
from .db import Database, now_iso

log = logging.getLogger(__name__)

MAX_BYTES = 5 * 1024 * 1024
TOTAL_TIMEOUT = 45.0          # ページの取得全体(接続から読み終えるまで)にかける時間の上限(秒)
RETRY_FAILED_SECONDS = 600    # 取得に失敗した記事を、次に取得し直すまで空ける時間(秒)

EXTRACT_WORKERS = 2           # 本文の抽出を同時に行う数(大きなページの抽出は数秒かかる。ほかの処理のスレッドを使い切らない)

# 本文の抽出専用のスレッド(asyncio の既定のスレッドは、データベースを使うほかの処理と共用なので使わない)
_extract_pool = ThreadPoolExecutor(max_workers=EXTRACT_WORKERS, thread_name_prefix="kiji-extract")

# 取得中の記事((イベントループ, データベース, 記事 id) → 終わったら完了する Future)
_inflight: dict[tuple[int, str, int], asyncio.Future] = {}


def _is_public_host(url: str) -> bool:
    """サーバ内部や LAN・Tailscale のネットワークへのアクセスを防ぐ(SSRF 対策)。"""
    return netguard.is_public_host(url)


def _failed_recently(row) -> bool:
    """前回の取得が失敗で、それから RETRY_FAILED_SECONDS 秒たっていないか。"""
    if row["full_status"] != "failed" or not row["full_fetched_at"]:
        return False
    try:
        at = datetime.fromisoformat(row["full_fetched_at"])
    except (TypeError, ValueError):
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    # 時計が戻って記録が未来の時刻になっていても、取得し直せなくなることがないように絶対値で比べる
    return abs((datetime.now(timezone.utc) - at).total_seconds()) < RETRY_FAILED_SECONDS


def _mark_failed(db: Database, article_id: int) -> None:
    db.execute("UPDATE articles SET full_status = 'failed', full_fetched_at = ? WHERE id = ?", (now_iso(), article_id))


def _extract(body: bytes, final_url: str) -> str | None:
    """HTML から本文を抜き出して掃除する(重いのでスレッドで呼ぶ)。本文が無ければ None。"""
    extracted = trafilatura.extract(
        body, url=final_url, output_format="html", include_images=True, include_links=True,
        include_tables=True, include_comments=False, favor_precision=True,
    )
    if not extracted:
        return None
    return adfilter.clean_html(extracted, base_url=final_url)


async def _download(url: str, settings: Settings) -> tuple[bytes, str]:
    # リダイレクト先も含めて内部アドレスへのアクセスを拒否する(接続時にも確かめる)
    async with netguard.client(
        settings.allow_private_fetch,
        follow_redirects=True, timeout=httpx.Timeout(20.0, connect=10.0),
        headers={"User-Agent": settings.user_agent, "Accept": "text/html,application/xhtml+xml"},
    ) as client:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            # 大きすぎるページは先頭だけを使う(展開後の大きさで数える)
            body = await netguard.read_limited(resp, MAX_BYTES, truncate=True)
            return body, str(resp.url)


async def fetch_full_text(db: Database, article_id: int, settings: Settings) -> str | None:
    row = db.one("SELECT id, url, full_html, full_status, full_fetched_at FROM articles WHERE id = ?", (article_id,))
    if row is None:
        return None
    if row["full_status"] == "ok" and row["full_html"]:
        return row["full_html"]
    if _failed_recently(row):
        return None
    loop = asyncio.get_running_loop()
    key = (id(loop), db.path, article_id)
    running = _inflight.get(key)
    if running is not None:
        # 同じ記事を取得中なら、もう一度取りに行かずに、その結果を待って使う
        await asyncio.shield(running)
        row = db.one("SELECT full_html, full_status FROM articles WHERE id = ?", (article_id,))
        return row["full_html"] if row is not None and row["full_status"] == "ok" and row["full_html"] else None
    done = loop.create_future()
    _inflight[key] = done
    try:
        return await _fetch(db, article_id, row["url"], settings)
    finally:
        _inflight.pop(key, None)
        if not done.done():
            done.set_result(None)


async def _fetch(db: Database, article_id: int, url: str, settings: Settings) -> str | None:
    if not settings.allow_private_fetch and not await asyncio.to_thread(_is_public_host, url):
        await run_in_threadpool(_mark_failed, db, article_id)
        return None
    try:
        # 少しずつ送ってくるサーバーで待たされ続けないよう、全体の時間も区切る
        body, final_url = await asyncio.wait_for(_download(url, settings), TOTAL_TIMEOUT)
    except asyncio.TimeoutError:
        log.info("full text fetch timed out %s", url)
        await run_in_threadpool(_mark_failed, db, article_id)
        return None
    except httpx.HTTPError as e:
        log.info("full text fetch failed %s: %s", url, e)
        await run_in_threadpool(_mark_failed, db, article_id)
        return None
    try:
        cleaned = await asyncio.get_running_loop().run_in_executor(_extract_pool, _extract, body, final_url)
    except Exception:  # 抽出の失敗も「失敗」と記録する(記録しないと、要求のたびに取りに行くことになる)
        log.exception("full text extraction failed %s", url)
        cleaned = None
    if not cleaned:
        await run_in_threadpool(_mark_failed, db, article_id)
        return None
    # 書き込みの順番待ちで画面全体を止めないよう、スレッドで書く
    await run_in_threadpool(
        db.execute, "UPDATE articles SET full_html = ?, full_status = 'ok', full_fetched_at = ? WHERE id = ?",
        (cleaned, now_iso(), article_id),
    )
    return cleaned
