"""CISA の「悪用が確認された脆弱性」(Known Exploited Vulnerabilities、KEV)の一覧。

- 取得: 定期処理で 1 日 1 回(REFRESH_HOURS)、NEWS_KEV_URL(既定は CISA の JSON)を取得して kev 表を入れ替える。
  取得はフィードと同じく SSRF 対策(netguard)と受信サイズの上限を通す。失敗したら前回の一覧を使い続ける。
- 使い方: 脆弱性まとめのトピックの CVE 番号が一覧にあれば「悪用あり」とし、「CISA KEV」の印を付ける
  (vuln.build_digest の kev 引数)。要注意の脆弱性の通知でも同じ判定を使う。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone

import httpx

from . import netguard
from .config import Settings
from .db import Database, now_iso

log = logging.getLogger(__name__)

REFRESH_HOURS = 24
RETRY_HOURS = 3           # 失敗したときに次に試すまでの間隔
MAX_BYTES = 20 * 1024 * 1024
TIMEOUT = 30.0
TOTAL_TIMEOUT = 60.0      # 取得全体(接続から読み終えるまで)にかける時間の上限(秒)
_CVE = re.compile(r"^CVE-\d{4}-\d{4,7}$")


def _get(db: Database, key: str) -> str | None:
    row = db.one("SELECT value FROM app_settings WHERE key = ?", (key,))
    return row["value"] if row else None


def _set(db: Database, key: str, value: str) -> None:
    db.execute("INSERT INTO app_settings(key, value) VALUES (?, ?) "
               "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def due(db: Database, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    last = _get(db, "kev_tried_at")
    if not last:
        return True
    try:
        tried = datetime.fromisoformat(last)
    except ValueError:
        return True
    ok = _get(db, "kev_last_ok") == "1"
    return now - tried >= timedelta(hours=REFRESH_HOURS if ok else RETRY_HOURS)


def parse(data: bytes) -> list[tuple[str, str, str, str, str]]:
    """KEV の JSON から (cve, vendor, product, name, date_added) の一覧を作る。形式が違えば ValueError。"""
    doc = json.loads(data)
    items = doc.get("vulnerabilities") if isinstance(doc, dict) else None
    if not isinstance(items, list):
        raise ValueError("vulnerabilities がありません")
    out = {}
    for v in items:
        if not isinstance(v, dict):
            continue
        cve = str(v.get("cveID") or "").strip().upper()
        if not _CVE.match(cve):
            continue
        out[cve] = (cve, str(v.get("vendorProject") or "")[:200], str(v.get("product") or "")[:200],
                    str(v.get("vulnerabilityName") or "")[:300], str(v.get("dateAdded") or "")[:10])
    if not out:
        raise ValueError("CVE 番号が 1 件もありません")
    return list(out.values())


async def _download(settings: Settings) -> bytes:
    # フィードと同じ SSRF 対策(接続時の確認とフック)を通す
    async with netguard.client(
        settings.allow_private_fetch,
        timeout=TIMEOUT, follow_redirects=True, max_redirects=3,
        headers={"User-Agent": settings.user_agent},
    ) as client:
        async with client.stream("GET", settings.kev_url) as resp:
            if resp.status_code != 200:
                raise httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp)
            return await netguard.read_limited(resp, MAX_BYTES)


async def refresh(db: Database, settings: Settings, force: bool = False) -> int | None:
    """一覧を取得して入れ替え、件数を返す。取得しなかった・失敗したときは None。"""
    if not settings.kev_url or not (force or due(db)):
        return None
    tried = now_iso()
    _set(db, "kev_tried_at", tried)
    _set(db, "kev_last_ok", "0")
    try:
        # 少しずつ送ってくる相手に待たされ続けないよう、全体の時間も区切る
        data = await asyncio.wait_for(_download(settings), TOTAL_TIMEOUT)
        rows = await asyncio.to_thread(parse, data)  # 大きな JSON の解析でイベントループを止めない
    except asyncio.TimeoutError:
        log.warning("KEV の一覧を取得できませんでした: 時間がかかりすぎました(%d 秒)", int(TOTAL_TIMEOUT))
        return None
    except (httpx.HTTPError, ValueError) as e:
        log.warning("KEV の一覧を取得できませんでした: %s", e)
        return None
    with db.connect() as conn:
        conn.execute("DELETE FROM kev")
        conn.executemany("INSERT INTO kev(cve, vendor, product, name, date_added) VALUES (?,?,?,?,?)", rows)
    _set(db, "kev_fetched_at", tried)
    _set(db, "kev_last_ok", "1")
    return len(rows)


def cve_set(db: Database) -> set[str]:
    """一覧にある CVE 番号(大文字)。一覧が無ければ空。"""
    return {r["cve"] for r in db.query("SELECT cve FROM kev")}


def status(db: Database) -> dict:
    n = db.one("SELECT COUNT(*) AS n FROM kev")["n"]
    return {"count": n, "fetched_at": _get(db, "kev_fetched_at")}
