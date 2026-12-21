"""フィードの取得と記事の保存。"""
from __future__ import annotations

import asyncio
import calendar
import hashlib
import io
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import feedparser
import httpx

from . import adfilter, netguard
from .config import Settings
from .db import Database, now_iso
from .urls import article_key, clean_article_url, feed_article_key, normalize_feed_url

log = logging.getLogger(__name__)

MAX_ENTRIES_PER_FETCH = 100
# 1 回に受け取るフィードの大きさの上限(バイト)
MAX_FEED_BYTES = 10 * 1024 * 1024
# フィード 1 件の取得(接続から本文を読み終えるまで)にかける時間の上限(秒)。httpx のタイムアウトは
# 1 回の読み取りごとなので、少しずつ送ってくる相手に待たされ続けないよう、全体の時間も区切る
FEED_TIMEOUT = 60.0
MAX_FEED_TITLE = 200
DEAD_AFTER_ERRORS = 10
MAX_BACKOFF = timedelta(hours=24)


@dataclass
class FetchResult:
    feed_id: int
    ok: bool
    new_articles: int = 0
    message: str = ""


def _ts_to_iso(struct) -> str | None:
    if not struct:
        return None
    try:
        dt = datetime.fromtimestamp(calendar.timegm(struct), tz=timezone.utc)
    except (OverflowError, ValueError, TypeError):
        return None
    # 未来日付はフィードの誤りなので取得時刻に丸める
    now = datetime.now(timezone.utc)
    if dt > now + timedelta(hours=1):
        dt = now
    return dt.replace(microsecond=0).isoformat()


def _is_http_url(url: str) -> bool:
    """http(s) でホスト名のある URL か(ホスト名の無い "http:foo" などは記事のリンクにならない)。

    --- later_add --- フィードの記事の url_key は "f<フィード ID>:"(以前の版は "//")で始まるので、利用者が
    URL で入れた記事の url_key("u<ID>:" で始まる。later_add.own_key)とは重ならない。
    """
    try:
        p = urlparse(url)
        return p.scheme.lower() in ("http", "https") and bool(p.hostname)
    except ValueError:
        return False


def _entry_image(entry, summary: str) -> str | None:
    """フィードの記事の画像(一覧のサムネイルの元。thumbs.py)。

    media:thumbnail → 画像の media:content → 画像の enclosure → 要約の最初の画像の順。画像はサーバーが
    取ってきて縮小して配信する(ブラウザは直接読み込まない)ので、http の画像も使う。動画・音声と、
    広告・トラッキングのホストの画像は使わない。
    """
    from . import thumbs

    def is_image(m) -> bool:
        kind = (m.get("type") or "").lower()
        medium = (m.get("medium") or "").lower()
        if kind:
            return kind.startswith("image/")
        return medium in ("", "image")

    cands = [m.get("url") for m in (entry.get("media_thumbnail") or [])]
    cands += [m.get("url") for m in (entry.get("media_content") or []) if is_image(m)]
    cands += [m.get("href") or m.get("url") for m in (entry.get("enclosures") or [])
              if (m.get("type") or "").lower().startswith("image/")]
    for u in cands:
        u = (u or "").strip()
        if thumbs.candidate_ok(u):
            return u
    return adfilter.first_image(summary)


def _entry_html(entry) -> str:
    contents = entry.get("content") or []
    best = ""
    for c in contents:
        v = c.get("value") or ""
        if len(v) > len(best):
            best = v
    summary = entry.get("summary") or ""
    return best if len(best) >= len(summary) else summary


def _entry_categories(entry) -> list[str]:
    return [t.get("term") or "" for t in (entry.get("tags") or [])]


def _inherit_read(conn, article_id: int, feed_id: int, base: str) -> None:
    """新しい記事の行に、同じ URL の記事の既読を引き継ぐ。

    同じ URL の記事を、別のフィードが違う内容で配信すると行が分かれる。このフィードの購読者が、購読している
    ほかのフィードの同じ URL の記事をすでに読んでいたら、新しい行も既読にする(読んだ記事が未読として
    もう一度出ないように)。使うのはその利用者自身の既読と購読だけなので、ほかの利用者には影響しない。
    """
    conn.execute(
        """INSERT OR IGNORE INTO user_articles(user_id, article_id, read_at)
           SELECT s.user_id, ?, MIN(ua.read_at)
           FROM subscriptions s
           JOIN articles t ON t.url_base = ? AND t.owner_id IS NULL AND t.id != ?
           JOIN user_articles ua ON ua.article_id = t.id AND ua.user_id = s.user_id AND ua.read_at IS NOT NULL
           WHERE s.feed_id = ? AND EXISTS (
               SELECT 1 FROM article_feeds af JOIN subscriptions s2 ON s2.feed_id = af.feed_id AND s2.user_id = s.user_id
               WHERE af.article_id = t.id)
           GROUP BY s.user_id""",
        (article_id, base, article_id, feed_id),
    )


def store_entries(db: Database, feed_id: int, parsed, retention_days: int) -> int:
    """パース済みフィードの記事を保存し、新規件数を返す。"""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    new_count = 0
    newest: str | None = None
    feed_link = parsed.feed.get("link") or ""
    with db.connect() as conn:
        for entry in parsed.entries[:MAX_ENTRIES_PER_FETCH]:
            link = (entry.get("link") or "").strip()
            title = (entry.get("title") or "").strip() or "(無題)"
            # javascript: などのリンクは画面に出すと危険なので、http(s) の記事だけを取り込む
            if not _is_http_url(link):
                continue
            guid = (entry.get("id") or link or hashlib.sha1(title.encode()).hexdigest())[:500]
            if conn.execute(
                "SELECT 1 FROM article_feeds WHERE feed_id = ? AND guid = ?", (feed_id, guid)
            ).fetchone():
                continue
            published = (
                _ts_to_iso(entry.get("published_parsed"))
                or _ts_to_iso(entry.get("updated_parsed"))
                or now_iso()
            )
            if published < cutoff:
                continue
            newest = max(newest or published, published)
            # 同じフィードの中で同じ URL の記事(guid だけが変わったもの)は 1 件にまとめる
            base = article_key(link)
            if conn.execute(
                """SELECT 1 FROM articles a JOIN article_feeds af ON af.article_id = a.id AND af.feed_id = ?
                   WHERE a.url_base = ? AND a.owner_id IS NULL""",
                (feed_id, base),
            ).fetchone():
                continue
            raw_html = _entry_html(entry)
            ad_reason = adfilter.detect_ad(title, link, _entry_categories(entry))
            summary = adfilter.clean_html(raw_html, base_url=link or feed_link)
            image = _entry_image(entry, summary)
            url, title, author = clean_article_url(link), title[:500], (entry.get("author") or "")[:200]
            # ほかのフィードが同じ URL の記事を配信済みでも、その行を使うのは、このフィードの記事と内容
            # (URL・見出し・著者・日時・要約・画像・広告の判定)がすべて同じときだけにする。URL が同じという
            # だけで行を共有すると、フィードが名乗った URL で、ほかのフィードの記事の内容(見出し・要約と、
            # そこから作った翻訳や要点)が見えたり、先に偽の内容で登録して本物のフィードの購読者に見せたりできる
            same = conn.execute(
                """SELECT a.id FROM articles a
                   WHERE a.url_base = ? AND a.owner_id IS NULL AND a.url = ? AND a.title = ? AND a.author = ?
                     AND a.published_at = ? AND a.summary_html = ? AND COALESCE(a.image_url, '') = ? AND a.is_ad = ?
                     AND EXISTS (SELECT 1 FROM article_feeds af WHERE af.article_id = a.id)
                   ORDER BY a.id LIMIT 1""",
                (base, url, title, author, published, summary, image or "", 1 if ad_reason else 0),
            ).fetchone()
            if same:
                conn.execute(
                    "INSERT OR IGNORE INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)",
                    (same["id"], feed_id, guid),
                )
                continue
            key = feed_article_key(feed_id, base)
            stale = conn.execute("SELECT id FROM articles WHERE url_key = ?", (key,)).fetchone()
            if stale:
                # このフィードに紐付いていない行が同じキーを持っている(紐付けが消えた行など。通常は起こらない)。
                # 内容を引き継がないよう、その行のキーを空けて新しい行を作る
                conn.execute("UPDATE articles SET url_key = ?, url_base = NULL WHERE id = ?",
                             (f"x{stale['id']}:{key}", stale["id"]))
            cur = conn.execute(
                """INSERT INTO articles(url_key, url_base, url, title, author, published_at, fetched_at,
                       summary_html, text_snippet, image_url, is_ad, ad_reason)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    key, base, url, title, author,
                    published, now_iso(), summary, adfilter.html_to_text(summary, 300), image,
                    1 if ad_reason else 0, ad_reason,
                ),
            )
            conn.execute(
                "INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)",
                (cur.lastrowid, feed_id, guid),
            )
            _inherit_read(conn, cur.lastrowid, feed_id, base)
            new_count += 1
        if newest:
            conn.execute(
                "UPDATE feeds SET last_entry_at = MAX(COALESCE(last_entry_at, ''), ?) WHERE id = ?",
                (newest, feed_id),
            )
    return new_count


def _mark_error(db: Database, feed, message: str, interval_min: int, dead: bool = False) -> None:
    count = (feed["error_count"] or 0) + 1
    backoff = min(timedelta(minutes=interval_min) * (2 ** min(count, 10)), MAX_BACKOFF)
    status = "dead" if dead or count >= DEAD_AFTER_ERRORS else "error"
    db.execute(
        """UPDATE feeds SET status = ?, last_error = ?, error_count = ?, last_fetched_at = ?,
               next_fetch_at = ? WHERE id = ?""",
        (status, message[:500], count, now_iso(),
         (datetime.now(timezone.utc) + backoff).replace(microsecond=0).isoformat(), feed["id"]),
    )


async def _download(client: httpx.AsyncClient, url: str, headers: dict) -> tuple[httpx.Response, bytes]:
    async with client.stream("GET", url, headers=headers) as resp:
        # 本文は成功したときだけ読む。大きすぎるフィードは取り込まない(展開後の大きさで数える)
        content = (await netguard.read_limited(resp, MAX_FEED_BYTES)
                   if resp.status_code < 400 and resp.status_code != 304 else b"")
    return resp, content


async def fetch_feed(client: httpx.AsyncClient, db: Database, feed, settings: Settings) -> FetchResult:
    headers = {}
    if feed["etag"]:
        headers["If-None-Match"] = feed["etag"]
    if feed["last_modified"]:
        headers["If-Modified-Since"] = feed["last_modified"]
    next_fetch = (datetime.now(timezone.utc) + timedelta(minutes=settings.fetch_interval_min)).replace(microsecond=0).isoformat()
    try:
        resp, content = await asyncio.wait_for(_download(client, feed["url"], headers), FEED_TIMEOUT)
    except asyncio.TimeoutError:
        # 時間切れは通常の取得の失敗として記録する(次回は間隔を空けて試す)
        msg = f"取得エラー: 時間がかかりすぎました({int(FEED_TIMEOUT)} 秒)"
        _mark_error(db, feed, msg, settings.fetch_interval_min)
        return FetchResult(feed["id"], False, message=msg)
    except netguard.BlockedAddress:
        msg = "接続エラー: 内部ネットワークのアドレスへの接続は許可されていません"
        _mark_error(db, feed, msg, settings.fetch_interval_min)
        return FetchResult(feed["id"], False, message=msg)
    except netguard.TooLarge as e:
        msg = f"取得エラー: {e}"
        _mark_error(db, feed, msg, settings.fetch_interval_min)
        return FetchResult(feed["id"], False, message=msg)
    except httpx.HTTPError as e:
        msg = f"接続エラー: {type(e).__name__} {e}".strip()
        _mark_error(db, feed, msg, settings.fetch_interval_min)
        return FetchResult(feed["id"], False, message=msg)

    if resp.status_code == 304:
        db.execute(
            """UPDATE feeds SET status = 'ok', last_error = NULL, error_count = 0, last_fetched_at = ?,
                   last_success_at = ?, next_fetch_at = ? WHERE id = ?""",
            (now_iso(), now_iso(), next_fetch, feed["id"]),
        )
        return FetchResult(feed["id"], True, message="変更なし")
    if resp.status_code in (404, 410):
        msg = f"HTTP {resp.status_code}(フィードが存在しません)"
        _mark_error(db, feed, msg, settings.fetch_interval_min, dead=resp.status_code == 410)
        return FetchResult(feed["id"], False, message=msg)
    if resp.status_code >= 400:
        msg = f"HTTP {resp.status_code}"
        _mark_error(db, feed, msg, settings.fetch_interval_min)
        return FetchResult(feed["id"], False, message=msg)

    # feedparser.parse は bytes や文字列を「ファイル名」としても開こうとする(本文がパスだけのフィードで
    # サーバ上のファイルを読んでしまう)ので、必ずファイルのようなオブジェクトとして渡す
    parsed = await asyncio.to_thread(
        feedparser.parse, io.BytesIO(content),
        response_headers={k.lower(): v for k, v in resp.headers.items()},
    )
    if parsed.bozo and not parsed.entries:
        msg = f"フィードとして解析できません: {type(parsed.get('bozo_exception')).__name__}"
        _mark_error(db, feed, msg, settings.fetch_interval_min)
        return FetchResult(feed["id"], False, message=msg)

    new_count = await asyncio.to_thread(store_entries, db, feed["id"], parsed, settings.retention_days)

    # 恒久リダイレクトなら URL を更新する(他のフィードと衝突しない場合のみ)
    final_url = normalize_feed_url(str(resp.url))
    permanent = any(r.status_code in (301, 308) for r in resp.history)
    new_url = feed["url"]
    if permanent and final_url != feed["url"]:
        if db.one("SELECT 1 FROM feeds WHERE url = ?", (final_url,)) is None:
            new_url = final_url
    # feeds.title はフィード自身の題名(購読者が付けた名前は subscriptions.title にある)。フィードに題名が
    # 無ければ前回の値を残す(登録したばかりなら空で、画面では購読者の付けた名前か URL が出る)
    title = (parsed.feed.get("title") or "").strip()[:MAX_FEED_TITLE] or feed["title"]
    site = (parsed.feed.get("link") or "").strip()
    if not _is_http_url(site):  # http(s) 以外(javascript: など)のリンクはサイトの URL にしない
        site = feed["site_url"]
    db.execute(
        """UPDATE feeds SET url = ?, title = ?, site_url = ?, etag = ?, last_modified = ?, status = 'ok',
               last_error = NULL, error_count = 0, last_fetched_at = ?, last_success_at = ?,
               next_fetch_at = ? WHERE id = ?""",
        (new_url, title, site, resp.headers.get("etag"), resp.headers.get("last-modified"),
         now_iso(), now_iso(), next_fetch, feed["id"]),
    )
    return FetchResult(feed["id"], True, new_count, f"新着 {new_count} 件")


def make_client(settings: Settings) -> httpx.AsyncClient:
    # サーバー自身・LAN・Tailscale のネットワークへの取得を止める(リダイレクト先も含む。接続時にも確かめる)
    return netguard.client(
        settings.allow_private_fetch,
        follow_redirects=True,
        timeout=httpx.Timeout(20.0, connect=10.0),
        headers={"User-Agent": settings.user_agent, "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.8"},
        limits=httpx.Limits(max_connections=settings.fetch_concurrency * 2),
    )


async def fetch_due_feeds(db: Database, settings: Settings, force: bool = False, feed_ids: list[int] | None = None) -> list[FetchResult]:
    """取得時刻を過ぎたフィード(force なら全件)を取得する。購読者のいないフィードは対象外。"""
    where = ["status != 'disabled'", "EXISTS (SELECT 1 FROM subscriptions s WHERE s.feed_id = feeds.id)"]
    params: list = []
    if feed_ids:
        where.append(f"id IN ({','.join('?' * len(feed_ids))})")
        params += feed_ids
    elif not force:
        where.append("(next_fetch_at IS NULL OR next_fetch_at <= ?)")
        params.append(now_iso())
    feeds = db.query(f"SELECT * FROM feeds WHERE {' AND '.join(where)}", tuple(params))
    if not feeds:
        return []
    sem = asyncio.Semaphore(settings.fetch_concurrency)
    async with make_client(settings) as client:
        async def run(feed):
            async with sem:
                try:
                    # --- pagefeed ---
                    if feed["kind"] == "page":
                        from . import pagefeed
                        return await pagefeed.fetch_page_feed(client, db, feed, settings)
                    # --- /pagefeed ---
                    return await fetch_feed(client, db, feed, settings)
                except Exception as e:  # 1 フィードの失敗で全体を止めない
                    log.exception("feed fetch failed: %s", feed["url"])
                    _mark_error(db, feed, f"内部エラー: {type(e).__name__}", settings.fetch_interval_min)
                    return FetchResult(feed["id"], False, message=str(e))
        return await asyncio.gather(*(run(f) for f in feeds))


def purge_old(db: Database, retention_days: int) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    return db.execute(
        """DELETE FROM articles WHERE published_at < ?
           AND id NOT IN (SELECT article_id FROM user_articles WHERE starred = 1)""",
        (cutoff,),
    )
