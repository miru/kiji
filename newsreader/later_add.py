"""任意の URL を「あとで読む」に入れる(ブックマークレット・Android の共有・URL の貼り付け)。

購読していないサイトの記事でも、URL を渡せば記事のページを取得して本文を抜き出し、「あとで読む」に入れる。

利用者ごとの記事: URL を指定して入れた記事は、入れた利用者だけの記事の行(articles.owner_id = 利用者、
url_key = "u<利用者 ID>:" + article_key)として保存する。同じ URL の記事がほかの利用者のフィードにあっても、
ほかの利用者が同じ URL を入れていても、その行は使わない(フィードの要約・AI の出力・本文を見せないため。
また、応答の内容・時間が「だれかがその URL の記事を持っているか」で変わらないようにするため)。
すでに見える記事(購読しているフィードの記事か、前に自分で入れた記事)なら、取得せずに入れるだけにする。
この判定はこの利用者のデータだけを使う。フィードの取得(fetcher.store_entries)はフィードの記事の行
(owner_id が NULL、url_base が入っている)だけを使うので、利用者ごとの行に紐付くことはない。

見える範囲: URL を指定して入れた記事は、入れた利用者(user_articles.url_added_at が入っていて、
articles.owner_id がその利用者)にだけ見える。記事の一覧・記事画面・API は購読(article_feeds + subscriptions)か
この条件で見える記事だけを扱う(app.py の external_query・later_rows・mark-read)。
おすすめの候補(recommend._candidates)は購読しているフィードの記事だけなので、ほかの利用者のおすすめには混ざらない。

保存期間: 既存の purge_old と同じく、「あとで読む」に入れている(starred = 1)間は消さない。
外すと、公開日時(ページから分からなければ追加した時刻)から保存期間を過ぎた時点で消える。
利用者を削除すると、その利用者の記事の行も消える(owner_id の ON DELETE CASCADE)。
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlparse

import httpx
import trafilatura

from . import adfilter, netguard
from .config import Settings
from .db import Database, now_iso
from .urls import article_key, base_key, clean_article_url

log = logging.getLogger(__name__)

MAX_BYTES = 5 * 1024 * 1024       # 取得するページの大きさの上限(超えた分は切り捨てる)
MAX_URL_LEN = 2048
MAX_TITLE_LEN = 300               # 確認画面に出す見出し(ブックマークレット・共有から渡されたもの)の長さ
RATE_PER_HOUR = 60                # 1 人あたり 1 時間にページを取得して追加できる回数
TIMEOUT = httpx.Timeout(20.0, connect=10.0)
TOTAL_TIMEOUT = 45.0              # ページの取得全体にかける時間の上限(秒)
MAX_REDIRECTS = 5

# 共有された文章の中の URL(ASCII の文字だけ。日本語の句読点や括弧の手前で切る)
_URL_IN_TEXT = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&*+,;=%]+", re.IGNORECASE)
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def clean_url(raw: str | None) -> str | None:
    """http(s) の URL として受け付けられる形なら前後の空白を除いて返す。だめなら None。

    ユーザー名・パスワード入りの URL(https://user:pass@host/)や、制御文字・空白を含む URL は受け付けない。
    """
    url = (raw or "").strip()
    if not url or len(url) > MAX_URL_LEN or _CTRL.search(url) or " " in url:
        return None
    try:
        p = urlparse(url)
        port = p.port  # 不正なポート番号は ValueError
    except ValueError:
        return None
    if p.scheme.lower() not in ("http", "https") or not p.hostname or "@" in p.netloc:
        return None
    if port is not None and not (0 < port < 65536):
        return None
    return url


def clean_title(raw: str | None) -> str:
    return _CTRL.sub(" ", (raw or "")).strip()[:MAX_TITLE_LEN]


def pick_shared_url(url: str | None, text: str | None, title: str | None = None) -> str | None:
    """Android の共有(share_target)で渡された値から記事の URL を選ぶ。

    アプリによっては url が空で、text(や title)の中に URL が入っている。
    """
    if clean_url(url):
        return clean_url(url)
    for s in (text, title):
        for m in _URL_IN_TEXT.finditer(s or ""):
            u = clean_url(m.group(0).rstrip(".,、。!?!?"))
            if u:
                return u
    return None


def own_key(user_id: int, key: str) -> str:
    """利用者が URL を指定して入れた記事の url_key。

    フィードの記事の url_key("f<フィード ID>:" で始まる。以前の版は article_key そのもので "//" で始まる)とは
    重ならない。
    """
    return f"u{int(user_id)}:{key}"


# URL を指定して入れた記事が、その利用者に見える条件(a = articles、ua = その利用者の user_articles)
OWN_SQL = "(ua.url_added_at IS NOT NULL AND a.owner_id = ua.user_id)"


def _find(db: Database, user_id: int, key: str) -> tuple[int, bool] | None:
    """url_key の記事のうち、この利用者に見える記事の (ID, 自分で入れた記事か)。

    自分で入れた記事(owner_id がこの利用者)を先に探し、無ければ購読しているフィードの記事を探す。
    この利用者のデータ(自分の記事の行・購読)だけで決まる。ほかの利用者のフィードや記事の有無では変わらない。
    """
    row = db.one("SELECT id FROM articles WHERE url_key = ? AND owner_id = ?", (own_key(user_id, key), user_id))
    if row:
        return row["id"], True
    ids = feed_articles(db, user_id, key)
    return (ids[0], False) if ids else None


def feed_articles(db: Database, user_id: int, key: str) -> list[int]:
    """この URL(article_key)の記事のうち、この利用者が購読しているフィードの記事の ID(古い順)。

    同じ URL の記事でも、フィードによって内容が違えば別の行になっている(fetcher.store_entries)ので、
    複数のフィードが配信していれば複数になることがある。
    """
    rows = db.query(
        """SELECT a.id FROM articles a
           WHERE a.url_base = ? AND a.owner_id IS NULL AND EXISTS (
               SELECT 1 FROM article_feeds af JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
               WHERE af.article_id = a.id)
           ORDER BY a.id""",
        (key, user_id),
    )
    return [r["id"] for r in rows]


def same_url_articles(db: Database, user_id: int, article_id: int) -> list[int]:
    """記事と同じ URL の、この利用者が購読しているほかのフィードの記事の ID。

    同じ記事を複数のフィードが配信しているとき、1 件を読めばほかも既読にするために使う。フィードの記事で
    なければ(利用者が URL で入れた記事など)空。同じ記事でも、フィードによって内容(要約など)が違えば別の行に
    なっている(fetcher.store_entries)。
    """
    row = db.one("SELECT url_base FROM articles WHERE id = ? AND owner_id IS NULL", (article_id,))
    if row is None or not row["url_base"]:
        return []
    return [i for i in feed_articles(db, user_id, row["url_base"]) if i != article_id]


def visible_article(db: Database, user_id: int, key: str) -> int | None:
    """url_key の記事のうち、この利用者に見える記事(購読しているフィードの記事か、自分で URL から入れた記事)の ID。"""
    found = _find(db, user_id, key)
    return found[0] if found else None


def is_visible(db: Database, user_id: int, article_id: int) -> bool:
    """記事がこの利用者に見えるか(購読しているフィードの記事か、自分で URL から入れた記事)。"""
    return db.one(
        f"""SELECT 1 WHERE EXISTS (SELECT 1 FROM article_feeds af
                                   JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
                                   WHERE af.article_id = ?)
                       OR EXISTS (SELECT 1 FROM user_articles ua JOIN articles a ON a.id = ua.article_id
                                  WHERE ua.user_id = ? AND ua.article_id = ? AND {OWN_SQL})""",
        (user_id, article_id, user_id, article_id),
    ) is not None


def in_later(db: Database, user_id: int, article_id: int) -> bool:
    row = db.one("SELECT starred, later_done_at FROM user_articles WHERE user_id = ? AND article_id = ?",
                 (user_id, article_id))
    return bool(row and row["starred"] and row["later_done_at"] is None)


def _star(db: Database, user_id: int, article_id: int, external: bool) -> None:
    """「あとで読む」(これから読む)に入れる。external なら、この利用者に記事を見せる目印も付ける。"""
    ts = now_iso()
    db.execute(
        """INSERT INTO user_articles(user_id, article_id, starred, starred_at, url_added_at) VALUES (?,?,1,?,?)
           ON CONFLICT(user_id, article_id) DO UPDATE SET
               starred_at = CASE WHEN starred = 1 AND later_done_at IS NULL THEN starred_at ELSE excluded.starred_at END,
               starred = 1, later_done_at = NULL,
               url_added_at = COALESCE(url_added_at, excluded.url_added_at)""",
        (user_id, article_id, ts, ts if external else None),
    )


def rate_limited(db: Database, user_id: int) -> bool:
    hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0).isoformat()
    n = db.one("SELECT COUNT(*) AS n FROM later_add_log WHERE user_id = ? AND at >= ?", (user_id, hour_ago))["n"]
    return n >= RATE_PER_HOUR


def _reserve_attempt(db: Database, user_id: int) -> bool:
    """回数上限の確認と記録を 1 つの書き込みトランザクションで行い、同時追加で上限を超えないようにする。"""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    hour_ago = (now - timedelta(hours=1)).isoformat()
    day_ago = (now - timedelta(days=1)).isoformat()
    with db.connect() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM later_add_log WHERE at < ?", (day_ago,))
        n = conn.execute("SELECT COUNT(*) AS n FROM later_add_log WHERE user_id = ? AND at >= ?",
                         (user_id, hour_ago)).fetchone()["n"]
        if n >= RATE_PER_HOUR:
            return False
        conn.execute("INSERT INTO later_add_log(user_id, at) VALUES (?,?)", (user_id, now.isoformat()))
        return True


# --- ページの取得 ---------------------------------------------------------------

@dataclass
class Page:
    final_url: str
    status: int = 0                  # HTTP の状態コード(取得できなかったときは 0)
    title: str = ""
    author: str = ""
    published: str | None = None
    image: str | None = None
    html: str = ""                   # 抜き出して無害化した本文
    error: str = ""                  # 取得・抽出できなかった理由(利用者向け)
    fatal: bool = False              # 追加しない(名前解決できない URL など)


class Blocked(Exception):
    """内部ネットワークのアドレスなど、取得してはいけない URL。"""


async def fetch_page(url: str, settings: Settings) -> Page:
    """記事のページを取得し、見出しと本文を抜き出す。

    内部アドレス(リダイレクト先を含む)は Blocked を送出する。そのほかの失敗は Page.error に理由を入れて返す。
    """
    allow_private = settings.allow_private_fetch
    if not allow_private:
        result = await asyncio.to_thread(netguard.check_host, url)
        if result == "blocked":
            raise Blocked("内部ネットワークのアドレスは追加できません。")
        if result == "unresolved":
            return Page(url, error="ホスト名を名前解決できませんでした。URL を確かめてください。", fatal=True)
    try:
        # 少しずつ送ってくるサーバーで待たされ続けないよう、全体の時間も区切る
        got = await asyncio.wait_for(_download(url, settings), TOTAL_TIMEOUT)
    except asyncio.TimeoutError:
        return Page(url, error="ページの取得に時間がかかりすぎました。")
    if isinstance(got, Page):
        return got
    body, final_url, status = got
    from . import extract
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(extract._extract_pool, _parse, body, final_url, status)


async def _download(url: str, settings: Settings) -> Page | tuple[bytes, str, int]:
    allow_private = settings.allow_private_fetch
    try:
        # リダイレクト先も含めて内部アドレスへのアクセスを拒否する(接続時にも確かめる)
        async with netguard.client(
            allow_private,
            follow_redirects=True, max_redirects=MAX_REDIRECTS, timeout=TIMEOUT,
            headers={"User-Agent": settings.user_agent, "Accept": "text/html,application/xhtml+xml"},
        ) as client:
            async with client.stream("GET", url) as resp:
                final_url = str(resp.url)
                if resp.status_code in (404, 410):
                    return Page(final_url, status=resp.status_code, fatal=True,
                                error=f"ページが見つかりません(HTTP {resp.status_code})。URL を確かめてください。")
                if resp.status_code >= 400:
                    return Page(final_url, status=resp.status_code,
                                error=f"ページを取得できませんでした(HTTP {resp.status_code})。")
                if not is_html_type(resp.headers.get("content-type", "")):
                    return Page(final_url, status=resp.status_code, error="HTML のページではないため、本文を取り出せません。")
                body = await netguard.read_limited(resp, MAX_BYTES, truncate=True)
    except netguard.BlockedAddress:
        raise Blocked("内部ネットワークのアドレスは追加できません。") from None
    except httpx.TimeoutException:
        return Page(url, error="ページの取得に時間がかかりすぎました。")
    except httpx.HTTPError as e:
        log.info("later add fetch failed: %s", type(e).__name__)
        return Page(url, error="ページを取得できませんでした。")
    return body, final_url, resp.status_code


_HTML_TYPES = ("text/html", "application/xhtml+xml")


def is_html_type(value: str) -> bool:
    """Content-Type が HTML か(空なら HTML とみなす)。

    同じヘッダーが重なって "text/html, text/html; charset=utf-8" のように届くことがあるので、
    "," で区切ったそれぞれの値の ";" より前を見る。どれかが HTML なら HTML とする。
    """
    types = [part.split(";", 1)[0].strip().lower() for part in (value or "").split(",")]
    types = [t for t in types if t]
    return not types or any(t in _HTML_TYPES for t in types)


def _parse(body: bytes, final_url: str, status: int) -> Page:
    page = Page(final_url, status=status)
    try:
        tree = trafilatura.load_html(body)
        meta = trafilatura.extract_metadata(tree, default_url=final_url) if tree is not None else None
    except Exception:  # 壊れた HTML など
        log.info("later add metadata failed", exc_info=True)
        meta = None
    if meta is not None:
        page.title = _CTRL.sub(" ", meta.title or "").strip()[:500]
        page.author = _CTRL.sub(" ", meta.author or "").strip()[:200]
        page.published = _date_iso(meta.date)
        if meta.image and str(meta.image).startswith(("https://", "http://")):
            page.image = str(meta.image)[:2000]
    try:
        extracted = trafilatura.extract(
            body, url=final_url, output_format="html", include_images=True, include_links=True,
            include_tables=True, include_comments=False, favor_precision=True,
        )
    except Exception:
        log.info("later add extract failed", exc_info=True)
        extracted = None
    if extracted:
        page.html = adfilter.clean_html(extracted, base_url=final_url)
    else:
        page.error = "本文を取り出せませんでした。"
    return page


def _date_iso(value: str | None) -> str | None:
    """ページの公開日(YYYY-MM-DD、時刻・時差付きの ISO 8601 など)を ISO 形式の UTC にする。未来・極端に古い日付は使わない。

    全体を読んでから UTC に直す(途中で切ると、小数秒の後ろの時差を落としたり、読めなくなったりする)。
    Python 3.10 の fromisoformat は "Z"・3 桁/6 桁以外の小数秒・コロンの無い時差を読めないので、よくある形は
    ここで分解する(秒より細かい部分は使わない)。時差の無いものは UTC とみなす。
    """
    if not value:
        return None
    text = str(value).strip()
    if not text or len(text) > 64:
        return None
    m = re.fullmatch(
        r"(\d{4})-(\d{2})-(\d{2})"
        r"(?:[Tt ](\d{2}):(\d{2})(?::(\d{2})(?:[.,]\d+)?)?"
        r"\s?([Zz]|[+-]\d{2}(?::?\d{2})?)?)?", text, re.ASCII)
    try:
        if m is not None:
            year, month, day, hour, minute, second, zone = m.groups()
            tz = timezone.utc
            if zone and zone not in ("Z", "z"):
                digits = zone[1:].replace(":", "")
                if int(digits[2:] or 0) > 59:
                    raise ValueError("時差の分が範囲外")
                offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:] or 0))
                tz = timezone(-offset if zone[0] == "-" else offset)
            dt = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0),
                          tzinfo=tz)
        else:
            # それ以外の形は、Python が読めるものだけ使う
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc).replace(microsecond=0)
    except (ValueError, OverflowError):  # 存在しない日時・時差、UTC に直すと範囲を外れる日時
        return None
    if dt > datetime.now(timezone.utc) or dt.year < 1990:
        return None
    return dt.isoformat()


def _title_from_url(url: str) -> str:
    p = urlparse(url)
    host = (p.hostname or "").removeprefix("www.")
    path = unquote(p.path or "").rstrip("/")
    return (host + path)[:300] or url[:300]


# --- 追加 ---------------------------------------------------------------------

@dataclass
class Result:
    ok: bool
    article_id: int | None = None
    message: str = ""
    status: int = 200               # 失敗したときの HTTP 状態コード


async def add(db: Database, settings: Settings, user_id: int, url: str) -> Result:
    """URL の記事をこの利用者の「あとで読む」に入れる。"""
    url = clean_url(url) or ""
    if not url:
        return Result(False, message="http:// または https:// で始まる URL を入力してください。", status=400)
    # すでに見える記事(購読しているフィードの記事・前に自分で入れた記事)なら、取得せずに入れるだけ。
    # ほかの利用者のフィードの記事や、ほかの利用者が入れた記事は使わない(この利用者のデータだけで判定する)
    found = _find(db, user_id, article_key(url))
    if found is not None:
        aid, own = found
        already = in_later(db, user_id, aid)
        _star(db, user_id, aid, external=own)
        return Result(True, aid, "すでにあとで読むに入っています。" if already else "あとで読むに追加しました。")
    if not _reserve_attempt(db, user_id):
        return Result(False, message=f"追加できるのは 1 時間に {RATE_PER_HOUR} 件までです。しばらくしてからお試しください。",
                      status=429)
    try:
        page = await fetch_page(url, settings)
    except Blocked as e:
        return Result(False, message=str(e), status=400)
    if page.fatal:
        return Result(False, message=page.error, status=400)
    final = clean_url(page.final_url) or url
    key = article_key(final)
    found = _find(db, user_id, key)
    if found is not None:  # リダイレクト先が見える記事だった
        aid, own = found
        _star(db, user_id, aid, external=own)
        return Result(True, aid, "あとで読むに追加しました。")
    aid = _create_article(db, user_id, final, key, page)
    if aid is None:
        return Result(False, message="追加できませんでした。", status=500)
    _star(db, user_id, aid, external=True)
    msg = "あとで読むに追加しました。"
    if not page.html:
        msg += f"({page.error or '本文を取り出せませんでした。'}元記事のリンクとして保存しました)"
    return Result(True, aid, msg)


def _create_article(db: Database, user_id: int, url: str, key: str, page: Page) -> int | None:
    """この利用者だけの記事の行を作る(owner_id = user_id、url_key = own_key)。

    ほかの利用者のフィードの記事や、ほかの利用者が入れた記事の行は使わない。同時に 2 回追加したときなど、
    この利用者の行がすでにあればそれを使い、本文が未取得なら取得した本文を入れる。
    """
    title = page.title or _title_from_url(url)
    ad_reason = adfilter.detect_ad(title, url, [])
    html = page.html
    ts = now_iso()
    okey = own_key(user_id, key)
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO articles(url_key, url, title, author, published_at, fetched_at, summary_html,
                   text_snippet, image_url, is_ad, ad_reason, full_html, full_status, full_fetched_at, owner_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(url_key) DO NOTHING""",
            (okey, clean_article_url(url), title[:500], page.author, page.published or ts, ts, "",
             adfilter.html_to_text(html, 300) if html else "", page.image or (adfilter.first_image(html) if html else None),
             1 if ad_reason else 0, ad_reason, html or None, "ok" if html else None, ts if html else None, user_id),
        )
        row = conn.execute("SELECT id, owner_id FROM articles WHERE url_key = ?", (okey,)).fetchone()
        if row is None or row["owner_id"] != user_id:  # 起こらないはず(フィードの url_key とは重ならない)
            log.error("later add: own article key conflict")
            return None
        aid = row["id"]
        if html:
            conn.execute("""UPDATE articles SET full_html = ?, full_status = 'ok', full_fetched_at = ?
                            WHERE id = ? AND (full_status IS NULL OR full_status != 'ok' OR full_html IS NULL)""",
                         (html, ts, aid))
        return aid


# --- 以前の版で入れた記事の移行 ---------------------------------------------------

_MIGRATED_KEY = "later_add_owner_v1"


def migrate(conn) -> None:
    """owner_id を使う前の版で URL から入れた記事(user_articles.url_added_at)を、利用者ごとの行に移す(1 回だけ)。

    以前の版は同じ URL の既存の記事(ほかの利用者のフィードの記事や、ほかの利用者が入れた記事)をそのまま使っていた。
    - フィードに紐付かず、入れた利用者が 1 人だけの記事: その利用者の行にする(owner_id と url_key を変える)。
    - それ以外: 購読で見える利用者は url_added_at を外すだけ。見えない利用者には、その利用者だけの行を作って
      user_articles を移す(元の行の要約・翻訳・AI の出力は写さない。フィードの記事だったときは見出し・本文も
      写さない)。
    db._migrate から呼ぶ(列を足した後)。
    """
    if conn.execute("SELECT 1 FROM app_settings WHERE key = ?", (_MIGRATED_KEY,)).fetchone():
        return
    rows = conn.execute(
        """SELECT ua.user_id, a.id, a.url_key, a.owner_id,
                  (SELECT COUNT(*) FROM article_feeds af WHERE af.article_id = a.id) AS nfeeds,
                  (SELECT COUNT(*) FROM user_articles u2 WHERE u2.article_id = a.id
                   AND u2.url_added_at IS NOT NULL) AS nadders,
                  EXISTS (SELECT 1 FROM article_feeds af JOIN subscriptions s ON s.feed_id = af.feed_id
                          AND s.user_id = ua.user_id WHERE af.article_id = a.id) AS subscribed
           FROM user_articles ua JOIN articles a ON a.id = ua.article_id
           WHERE ua.url_added_at IS NOT NULL AND (a.owner_id IS NULL OR a.owner_id != ua.user_id)"""
    ).fetchall()
    for r in rows:
        uid, aid = r["user_id"], r["id"]
        key = base_key(r["url_key"])
        okey = own_key(uid, key)
        if r["subscribed"]:
            conn.execute("UPDATE user_articles SET url_added_at = NULL WHERE user_id = ? AND article_id = ?", (uid, aid))
            continue
        if r["owner_id"] is None and r["nfeeds"] == 0 and r["nadders"] == 1 and not conn.execute(
                "SELECT 1 FROM articles WHERE url_key = ?", (okey,)).fetchone():
            conn.execute("UPDATE articles SET owner_id = ?, url_key = ? WHERE id = ?", (uid, okey, aid))
            continue
        src = conn.execute("SELECT * FROM articles WHERE id = ?", (aid,)).fetchone()
        # フィードの記事なら見出し・著者・本文も写さない(見出しは URL から作る。本文は記事画面で取得し直せる)
        from_feed = r["nfeeds"] > 0
        html = src["full_html"] if src["full_status"] == "ok" and not from_feed else None
        title = _title_from_url(src["url"]) if from_feed else src["title"]
        author = "" if from_feed else src["author"]
        conn.execute(
            """INSERT INTO articles(url_key, url, title, author, published_at, fetched_at, summary_html, text_snippet,
                   full_html, full_status, full_fetched_at, is_ad, ad_reason, owner_id)
               VALUES (?,?,?,?,?,?,'',?,?,?,?,?,?,?) ON CONFLICT(url_key) DO NOTHING""",
            (okey, src["url"], title, author, src["published_at"], src["fetched_at"],
             adfilter.html_to_text(html, 300) if html else "", html, "ok" if html else None,
             src["full_fetched_at"] if html else None, src["is_ad"], src["ad_reason"], uid),
        )
        new = conn.execute("SELECT id FROM articles WHERE url_key = ? AND owner_id = ?", (okey, uid)).fetchone()
        if new is None:  # 起こらないはず。見せないようにだけする
            conn.execute("UPDATE user_articles SET url_added_at = NULL WHERE user_id = ? AND article_id = ?", (uid, aid))
            continue
        if conn.execute("SELECT 1 FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, new["id"])).fetchone():
            conn.execute("DELETE FROM user_articles WHERE user_id = ? AND article_id = ?", (uid, aid))
        else:
            # 元の行のおすすめの点数・理由はフィードの内容から作ったものなので消す
            conn.execute("""UPDATE user_articles SET article_id = ?, ai_score = NULL, ai_reason = NULL, ai_scored_at = NULL,
                                local_score = NULL, score = NULL, local_reason = NULL
                            WHERE user_id = ? AND article_id = ?""", (new["id"], uid, aid))
    conn.execute("INSERT OR REPLACE INTO app_settings(key, value) VALUES (?, ?)", (_MIGRATED_KEY, now_iso()))
