"""定期ジョブ(フィード取得 → おすすめ再計算 → 古い記事の削除)。"""
from __future__ import annotations

import asyncio
import json
import logging

from . import auth, cluster, fetcher, kev, mute, notify, recommend, search, summarize, translate, usage, vuln, websearch
from . import history  # --- read-history ---
from . import mcptoken, oauth  # --- mcp ---
from . import thumbs  # --- thumbs ---
from .config import Settings
from .db import Database, now_iso

log = logging.getLogger(__name__)

_run_lock = asyncio.Lock()


async def run_cycle(db: Database, settings: Settings, force: bool = False, feed_ids: list[int] | None = None) -> dict:
    """1 回分の取得とスコアリング。同時に 2 つ走らないようにする。"""
    async with _run_lock:
        job_id = db.execute("INSERT INTO job_log(kind, started_at) VALUES ('cycle', ?)", (now_iso(),))
        results = await fetcher.fetch_due_feeds(db, settings, force=force, feed_ids=feed_ids)
        new_total = sum(r.new_articles for r in results)
        failed = sum(1 for r in results if not r.ok)
        try:
            titles = await asyncio.to_thread(translate.translate_titles_all, db, settings)
        except Exception:
            log.exception("title translation failed")
            titles = 0
        # 脆弱性関連の判別(おすすめの計算より前に。まとめる設定の利用者は脆弱性記事を AI 採点しない)
        await asyncio.to_thread(vuln.ensure_classified, db)
        try:
            vuln_ai = await asyncio.to_thread(vuln.ai_annotate_all, db, settings, settings.vuln_digest_days)
        except Exception:
            log.exception("vuln annotation failed")
            vuln_ai = 0
        # CISA KEV の一覧(1 日 1 回)と、要注意の脆弱性の通知(判別と AI の補足の後に)
        try:
            await kev.refresh(db, settings)
        except Exception:
            log.exception("KEV refresh failed")
        try:
            notified = await notify.run(db, settings)
        except Exception:
            log.exception("vuln notify failed")
            notified = {}
        # 同じニュースのまとめ(見出しの翻訳と脆弱性の判別の後に、新着記事だけ)
        try:
            clustered = await asyncio.to_thread(cluster.assign, db)
        except Exception:
            log.exception("clustering failed")
            clustered = 0
        scores = await asyncio.to_thread(recommend.rescore_all, db, settings)
        purged = await asyncio.to_thread(fetcher.purge_old, db, settings.retention_days)
        await asyncio.to_thread(websearch.purge, db, settings.retention_days)
        try:  # --- thumbs --- 消えた記事のサムネイルと、置き場所の上限を超えた分を消す
            await asyncio.to_thread(thumbs.purge, db, settings)
        except Exception:
            log.exception("thumbnail purge failed")
        try:  # 新しい記事・取得した本文・訳文を検索の索引に反映する
            await asyncio.to_thread(search.refresh, db)
        except Exception:
            log.exception("search index refresh failed")
        try:  # 新しい記事・訳した見出しをミュート(表示しない語)で判定しておく
            await asyncio.to_thread(mute.refresh, db)
        except Exception:
            log.exception("mute refresh failed")
        await asyncio.to_thread(usage.purge, db)
        await asyncio.to_thread(summarize.purge_log, db)
        await asyncio.to_thread(history.purge, db)  # --- read-history --- 「すべて既読」の取り消し用の古い記録
        from . import digest
        await asyncio.to_thread(digest.purge, db)  # --- digest --- 古い未読ダイジェスト
        # --- pagefeed --- 待機中に終了していたページ解析用の子プロセスを回収する(ゾンビを残さない)
        from . import pagerule
        await asyncio.to_thread(pagerule.reap_idle)
        expired = await asyncio.to_thread(_purge_records, db)
        try:  # 問い合わせの計画に使う統計(1 日 1 回)
            await asyncio.to_thread(db.analyze)
        except Exception:
            log.exception("analyze failed")
        detail = {"feeds": len(results), "failed": failed, "new_articles": new_total,
                  "scores": scores, "purged": purged, "titles_translated": titles, "vuln_annotated": vuln_ai,
                  "clustered": clustered, "expired": expired, "notified": notified.get("topics", 0)}
        db.execute("UPDATE job_log SET finished_at = ?, detail = ? WHERE id = ?",
                   (now_iso(), json.dumps(detail, ensure_ascii=False), job_id))
        # 更新処理の記録だけを古い順に消す(バックアップの記録は backup.py が 30 件まで残す)
        db.execute("DELETE FROM job_log WHERE kind = 'cycle' AND id < ?", (job_id - 500,))
        log.info("cycle done: %s", detail)
        return detail


def _purge_records(db: Database) -> dict:
    """期限切れのセッション、古いログイン失敗・本文翻訳の記録を消す(表が増え続けないように)。"""
    detail = auth.purge_expired(db)
    detail["translation_log"] = translate.purge_log(db)
    detail["vuln_notified"] = notify.purge(db)
    detail["mcp_tokens"] = mcptoken.purge(db)  # --- mcp --- 期限切れから 30 日たったトークン
    detail["oauth"] = oauth.purge(db)  # --- oauth --- 期限切れの認可コード・アクセストークン・接続
    return detail


def is_running() -> bool:
    return _run_lock.locked()


async def scheduler(db: Database, settings: Settings) -> None:
    # 起動直後は少し待ってから開始する
    await asyncio.sleep(5)
    while True:
        try:
            await run_cycle(db, settings)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("scheduled cycle failed")
        # 各フィードの次回取得時刻はフィードごとに管理しているので、ここは短めの間隔で回す
        await asyncio.sleep(max(60, settings.fetch_interval_min * 60 // 3))
