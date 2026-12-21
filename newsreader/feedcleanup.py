"""読んでいないフィードの整理の提案(設定画面の「整理の候補」)。

購読しているフィードのうち、次のものを候補として理由と一緒に返す。提案だけで、自動では解除しない。
AI は使わず、データベースの記録だけで判断する。

- stopped: 取得できない状態が続いている(status が dead、または error が ERROR_DAYS 日以上)
- stale:   長く更新がない(最新の記事が STALE_DAYS 日より前、または保持期間内の記事が 1 件もない)
- unread:  記事は多いのに読まれていない(直近 WINDOW_DAYS 日の記事が MIN_ARTICLES 件以上あり、
           開いた記事・あとで読む・興味ありが 1 件もない)

「読んだ」の判断には user_articles.opened_at(記事画面で開いた時刻)と orig_opened_at(一覧の
「元記事を開く」で元記事を開いた時刻)を使う。read_at はスクロールや「すべて既読」でも入るので使わない。
orig_opened_at は v0.1.23 から記録するので、
記録を始めてから WINDOW_DAYS 日たつまでは unread の候補を出さない(app_settings の open_tracking_since)。
「残す」を選んだフィードは subscriptions.keep_until(KEEP_DAYS 日後)まで候補に出さない。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import cluster, mute
from .db import Database

WINDOW_DAYS = 30      # 読まれているかを見る期間(日)
MIN_ARTICLES = 10     # この期間の記事がこれより少ないフィードは「読まれていない」の候補にしない
STALE_DAYS = 90       # 最新の記事がこれより古ければ「長く更新がない」
ERROR_DAYS = 14       # 取得エラーがこれより長く続いていれば「取得できない」
KEEP_DAYS = 90        # 「残す」を選んだら、この日数は候補に出さない

KINDS = ("stopped", "stale", "unread")


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def _parse(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def tracking_since(db: Database) -> datetime | None:
    row = db.one("SELECT value FROM app_settings WHERE key = 'open_tracking_since'")
    return _parse(row["value"]) if row else None


def window_days(retention_days: int) -> int:
    """記事は保持期間を過ぎると消える(開いた記録も一緒に消える)ので、期間は保持日数を超えない。"""
    return max(1, min(WINDOW_DAYS, retention_days))


def unread_ready_at(db: Database, retention_days: int) -> datetime | None:
    """「読まれていない」の候補を出せるようになる時刻(記録を始めてから期間がたった時刻)。"""
    since = tracking_since(db)
    return since + timedelta(days=window_days(retention_days)) if since else None


def _engaged_sql(alias: str) -> str:
    """利用者がその記事に関心を示したか(開いた・あとで読むに入れた・興味あり)。"""
    return (f"({alias}.opened_at IS NOT NULL OR {alias}.orig_opened_at IS NOT NULL "
            f"OR COALESCE({alias}.starred, 0) = 1 "
            f"OR COALESCE({alias}.feedback, 0) = 1)")


def _feed_stats(db: Database, user_id: int, since_iso: str) -> dict[int, dict]:
    """購読フィードごとの、期間内の記事数・関心を示した記事数・他のフィードの同じニュースで読んだ記事数。"""
    where = ["a.is_ad = 0", "a.published_at >= ?"]
    params: list = [user_id, user_id, user_id, since_iso]   # seen_url、subscriptions、user_articles、期間
    if mute.active(db, user_id):  # ミュートで隠した記事は利用者に見えないので数えない
        cond, mparams = mute.condition(user_id)
        where.append(cond)
        params += mparams
    engaged = f"({_engaged_sql('ua')} OR a.url_base IN (SELECT url_base FROM seen_url))"
    # 関心を示した記事の URL。同じ URL の記事は、フィードによって内容が違うと行が分かれるので、
    # 別の行で関心を示していれば、このフィードの記事にも関心を示したと数える
    seen_url = f"""seen_url AS (
                SELECT DISTINCT a3.url_base FROM user_articles u3 JOIN articles a3 ON a3.id = u3.article_id
                WHERE u3.user_id = ? AND a3.url_base IS NOT NULL AND a3.owner_id IS NULL AND {_engaged_sql('u3')})"""
    joins = """FROM article_feeds af
            JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
            JOIN articles a ON a.id = af.article_id
            LEFT JOIN user_articles ua ON ua.article_id = a.id AND ua.user_id = ?"""
    rows = db.query(
        f"""WITH {seen_url}
            SELECT af.feed_id, COUNT(DISTINCT a.id) AS n, COUNT(DISTINCT CASE WHEN {engaged} THEN a.id END) AS engaged
            {joins}
            WHERE {' AND '.join(where)}
            GROUP BY af.feed_id""",
        tuple(params),
    )
    out = {r["feed_id"]: {"n": r["n"], "engaged": r["engaged"], "dup_read": 0} for r in rows}
    # 同じニュースを別のフィードの記事で読んだ件数: 関心を示していない記事のうち、関心を示した記事と同じ話題のもの。
    # 同じ話題かどうかは、cluster_id(全員共通の値)が同じで、かつこの利用者の記事どうしで見出しが似ていること
    # (cluster.story_keys)。記事ごとに探すと遅いので、関心を示した記事のまとまりを先に求める
    seen = db.query(
        f"""SELECT a2.id, a2.title, a2.title_ja, a2.lang, a2.cluster_id
            FROM user_articles u2 JOIN articles a2 ON a2.id = u2.article_id
            WHERE u2.user_id = ? AND a2.cluster_id IS NOT NULL AND {_engaged_sql('u2')}""", (user_id,))
    if not seen:
        return out
    cands = db.query(
        f"""WITH {seen_url},
            seen AS (
                SELECT DISTINCT a2.cluster_id FROM user_articles u2 JOIN articles a2 ON a2.id = u2.article_id
                WHERE u2.user_id = ? AND a2.cluster_id IS NOT NULL AND {_engaged_sql('u2')})
            SELECT DISTINCT af.feed_id, a.id, a.title, a.title_ja, a.lang, a.cluster_id
            {joins}
            WHERE {' AND '.join(where)} AND NOT {engaged} AND a.cluster_id IN (SELECT cluster_id FROM seen)""",
        (params[0], user_id, *params[1:]),
    )
    if not cands:
        return out
    seen_ids = {r["id"] for r in seen}
    merged = {r["id"]: r for r in [*seen, *cands]}
    pool = list(merged.values())
    keys = cluster.story_keys(pool, cluster.visible_members(db, user_id, cluster.shared_cluster_ids(pool)))
    read_stories = {keys[i] for i in seen_ids if keys[i][0] == "s"}
    dup: dict[int, set[int]] = {}
    for r in cands:
        if keys[r["id"]] in read_stories:
            dup.setdefault(r["feed_id"], set()).add(r["id"])
    for fid, ids in dup.items():
        if fid in out:
            out[fid]["dup_read"] = len(ids)
    return out


def candidates(db: Database, user_id: int, retention_days: int, now: datetime | None = None) -> list[dict]:
    """整理の候補。[{"sub_id", "feed_id", "title", "folder", "url", "kind", "reason", "detail"}, ...]

    並びは stopped → stale → unread(unread は記事の多い順)。
    """
    now = now or datetime.now(timezone.utc)
    days = window_days(retention_days)
    cutoff = now - timedelta(days=days)
    since = tracking_since(db)
    unread_ok = since is not None and since <= cutoff
    subs = db.query(
        """SELECT s.id AS sub_id, s.feed_id, s.folder, s.created_at AS sub_created, s.keep_until,
                  COALESCE(NULLIF(s.title, ''), f.title) AS title, f.url, f.status, f.last_error,
                  f.last_success_at, f.last_entry_at
           FROM subscriptions s JOIN feeds f ON f.id = s.feed_id
           WHERE s.user_id = ?""",
        (user_id,),
    )
    stats = _feed_stats(db, user_id, _iso(cutoff)) if unread_ok else {}
    out: list[dict] = []
    for s in subs:
        keep = _parse(s["keep_until"])
        if keep and keep > now:
            continue
        sub_created = _parse(s["sub_created"]) or now
        last_ok = _parse(s["last_success_at"])
        last_entry = _parse(s["last_entry_at"])
        item = {"sub_id": s["sub_id"], "feed_id": s["feed_id"], "title": s["title"] or s["url"],
                "folder": s["folder"], "url": s["url"]}
        # 取得できない状態が続いている
        if s["status"] == "dead" or (
                s["status"] == "error" and (last_ok or sub_created) <= now - timedelta(days=ERROR_DAYS)):
            if last_ok:
                reason = f"取得できない状態が続いています(最後に取得できたのは {(now - last_ok).days} 日前)。"
            else:
                reason = "一度も取得できていません。"
            out.append({**item, "kind": "stopped", "reason": reason, "detail": s["last_error"] or ""})
            continue
        if s["status"] != "ok" or last_ok is None:
            continue
        # 長く更新がない
        if last_entry and last_entry <= now - timedelta(days=STALE_DAYS):
            out.append({**item, "kind": "stale", "detail": "",
                        "reason": f"最新の記事が {(now - last_entry).days} 日前で、長く更新がありません。"})
            continue
        if last_entry is None and sub_created <= cutoff:
            out.append({**item, "kind": "stale", "detail": "",
                        "reason": f"過去 {retention_days} 日の記事が 1 件も届いていません。"})
            continue
        # 記事は多いのに読まれていない
        st = stats.get(s["feed_id"])
        if unread_ok and st and sub_created <= cutoff and st["n"] >= MIN_ARTICLES and st["engaged"] == 0:
            detail = (f"このうち {st['dup_read']} 件は、同じニュースを別のフィードの記事で読んでいます。"
                      if st["dup_read"] else "")
            out.append({**item, "kind": "unread", "n": st["n"], "detail": detail,
                        "reason": f"過去 {days} 日の記事 {st['n']} 件のうち、開いた記事・あとで読む・興味ありが 1 件もありません。"})
    order = {k: i for i, k in enumerate(KINDS)}
    out.sort(key=lambda c: (order[c["kind"]], -c.get("n", 0), c["title"]))
    return out


def keep(db: Database, user_id: int, sub_id: int, now: datetime | None = None) -> bool:
    """「残す」: KEEP_DAYS 日は候補に出さない。自分の購読でなければ False。"""
    until = _iso((now or datetime.now(timezone.utc)) + timedelta(days=KEEP_DAYS))
    return db.execute("UPDATE subscriptions SET keep_until = ? WHERE id = ? AND user_id = ?",
                      (until, sub_id, user_id)) > 0
