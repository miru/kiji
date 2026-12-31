"""要注意の脆弱性の通知(ntfy・Discord・Slack)。

- 対象: 利用者が購読しているフィードの脆弱性記事(articles.vuln = 1)のうち、通知を始めた後
  (users.notify_since)かつ直近 LOOKBACK_HOURS 時間に取得した、未読・ミュート語を含まない記事。
  脆弱性まとめと同じく CVE 番号などでトピックにまとめ(vuln.build_digest)、
  「悪用あり」(記事の記載・AI の判定・CISA KEV)のもの、設定によっては「緊急」のものも通知する。
- 二度通知しない: 送ったトピックの CVE 番号・記事 id・(CVE 番号が無ければ)製品名を vuln_notified に記録し、
  そのどれかが記録済みのトピックは送らない(製品名は PRODUCT_KEY_DAYS 日だけ見る)。
- 送り方: 定期処理(jobs.run_cycle)の 1 回ごとに、送るトピックをまとめて 1 通にする。
  1 人あたり 24 時間に通知するトピック数は NEWS_VULN_NOTIFY_DAILY_LIMIT まで。
- 送信先の URL とトークンは秘密の値なので、画面には一部だけを出し、ログやエラーには書かない。
  送信は netguard の SSRF 対策(netguard.client。接続時の確認とフック)を通し、リダイレクトはたどらない。
  応答は MAX_RESPONSE_BYTES までしか読まず、送信全体の時間も TOTAL_TIMEOUT 秒で区切る
  (送信先は利用者が決めるので、大きな応答や少しずつ返す応答で定期処理を止められないように)。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx

from . import kev, mute, netguard, vuln
from .config import Settings
from .db import Database, now_iso

log = logging.getLogger(__name__)

SERVICES = {"ntfy": "ntfy", "discord": "Discord", "slack": "Slack"}
LEVELS = {"critical": "悪用ありと緊急", "exploited": "悪用ありだけ"}
LOOKBACK_HOURS = 48         # この時間より前に取得した記事は通知しない(古いニュースを送らない)
MAX_LISTED = 5              # 1 通に並べるトピックの数(残りは「ほか N 件」)
TITLE_CHARS = 150
PRODUCT_KEY_DAYS = 3        # CVE 番号の無いトピックを製品名で重複と見なす期間
KEEP_DAYS = 180             # 通知した記録を残す日数
RETRY_MINUTES = 30          # 送信に失敗したら、次に試すまで待つ時間
TEST_INTERVAL_SECONDS = 20  # 「テスト送信」の間隔
TIMEOUT = 15.0
TOTAL_TIMEOUT = 20.0        # 1 通の送信全体(接続から応答を読み終えるまで)にかける時間の上限(秒)
MAX_RESPONSE_BYTES = 64 * 1024  # 送信先の応答を読む大きさの上限(超えた分は読まない)
MAX_URL_LEN = 500
MAX_TOKEN_LEN = 200

DISCORD_HOSTS = {"discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"}
SLACK_HOSTS = {"hooks.slack.com"}
_TOPIC = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TOKEN = re.compile(r"^[\x21-\x7e]+$")  # 空白・制御文字・非 ASCII を含まない

_last_test: dict[int, float] = {}


# --- 設定の検証 -------------------------------------------------------------------

def validate(service: str, url: str, token: str, allow_private: bool) -> str | None:
    """通知先の設定を確かめ、問題があればその説明(画面に出す文)を返す。"""
    if service not in SERVICES:
        return "通知先の種類が正しくありません。"
    if not url:
        return "通知先の URL を入力してください。"
    if len(url) > MAX_URL_LEN or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7f for c in url):
        return "URL が長すぎるか、使えない文字を含んでいます。"
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        return "URL の形式が正しくありません。"
    host = (p.hostname or "").lower()
    if not host or p.username or p.password or "@" in p.netloc or p.fragment:
        return "URL の形式が正しくありません。"
    if token and (service != "ntfy" or len(token) > MAX_TOKEN_LEN or not _TOKEN.match(token)):
        return "アクセストークンの形式が正しくありません(ntfy のときだけ使えます)。"
    if service == "discord":
        if p.scheme != "https" or host not in DISCORD_HOSTS or port not in (None, 443) or p.query \
                or not re.match(r"^/api/webhooks/\d+/[A-Za-z0-9_-]+/?$", p.path):
            return "Discord の Webhook の URL(https://discord.com/api/webhooks/…)を入力してください。"
    elif service == "slack":
        if p.scheme != "https" or host not in SLACK_HOSTS or port not in (None, 443) or p.query \
                or not re.match(r"^/services/[A-Za-z0-9/_-]+$", p.path):
            return "Slack の Incoming Webhook の URL(https://hooks.slack.com/services/…)を入力してください。"
    else:  # ntfy
        if p.scheme != "https" and not (p.scheme == "http" and allow_private):
            return "ntfy のトピックの URL は https:// で入力してください。"
        segs = p.path.strip("/").split("/") if p.path.strip("/") else []
        if p.query or not segs or not _TOPIC.match(segs[-1]):
            return "ntfy のトピックの URL(例 https://ntfy.sh/トピック名)を入力してください。トピック名は英数字と - _ です。"
    return None


def mask(url: str) -> str:
    """画面に出すための、URL の一部(ホスト名と末尾 4 文字)。"""
    if not url:
        return ""
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        host = ""
    return f"{host}/…{url[-4:]}" if len(url) > 12 else "…"


# --- 送る内容 ----------------------------------------------------------------------

def _escape_discord(text: str) -> str:
    # 見出しの中の記号でリンクや書式、メンションにならないようにする
    # (行の先頭は固定の文字なので、見出しや引用になる # > - は扱わなくてよい)
    return re.sub(r"([\\*_~`|\[\]()<>@:])", r"\\\1", text)


def _escape_slack(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _clean(text: str) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text or "").strip()
    return text if len(text) <= TITLE_CHARS else text[:TITLE_CHARS - 1] + "…"


def topic_label(t: dict) -> str:
    marks = []
    if t["exploited"]:
        marks.append("悪用あり")
    if t["severity"] == "critical":
        marks.append("緊急")
    return "・".join(marks)


def compose(topics: list[dict], link: str | None) -> tuple[str, list[str]]:
    """通知の題と本文の行(書式を付ける前の文字列)。"""
    title = f"要注意の脆弱性 {len(topics)} 件"
    lines = []
    for t in topics[:MAX_LISTED]:
        cves = ", ".join(t["cves"][:2]) + (" ほか" if len(t["cves"]) > 2 or t.get("more_cves") else "")
        line = f"【{topic_label(t)}】{_clean(t['title'])}"
        if cves:
            line += f"({cves})"
        lines.append(line)
    if len(topics) > MAX_LISTED:
        lines.append(f"ほか {len(topics) - MAX_LISTED} 件")
    if link:
        lines.append(f"脆弱性まとめ: {link}")
    return title, lines


def build_request(service: str, url: str, token: str, title: str, lines: list[str], link: str | None,
                  high: bool) -> tuple[str, dict, dict]:
    """送信先の URL・ヘッダー・JSON 本文。"""
    headers: dict[str, str] = {}
    if service == "ntfy":
        p = urlsplit(url)
        segs = p.path.strip("/").split("/")
        base_path = "/".join(segs[:-1])
        post_url = f"{p.scheme}://{p.netloc}/" + (base_path + "/" if base_path else "")
        body = {"topic": segs[-1], "title": title, "message": "\n".join(lines),
                "tags": ["warning"], "priority": 4 if high else 3}
        if link:
            body["click"] = link
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return post_url, headers, body
    if service == "discord":
        text = f"**{_escape_discord(title)}**\n" + "\n".join(
            # リンクの行はそのまま(エスケープすると URL として扱われない)
            (f"脆弱性まとめ: <{link}>" if link and ln == f"脆弱性まとめ: {link}" else _escape_discord(ln))
            for ln in lines)
        # メンションを無効にし(allowed_mentions)、リンクのプレビューを出さない(flags 4 = SUPPRESS_EMBEDS)
        return url, headers, {"content": text[:2000], "username": "kiji",
                              "allowed_mentions": {"parse": []}, "flags": 4}
    # slack
    text = f"*{_escape_slack(title)}*\n" + "\n".join(
        (f"<{link}|脆弱性まとめを開く>" if link and ln == f"脆弱性まとめ: {link}" else _escape_slack(ln))
        for ln in lines)
    return url, headers, {"text": text, "unfurl_links": False, "unfurl_media": False}


async def send(settings: Settings, service: str, url: str, token: str, title: str, lines: list[str],
               link: str | None = None, high: bool = False, client: httpx.AsyncClient | None = None) -> str | None:
    """1 通送る。失敗したらその説明を返す(URL やトークンは含めない)。"""
    post_url, headers, body = build_request(service, url, token, title, lines, link, high)
    own = client is None
    if own:
        client = netguard.client(
            settings.allow_private_fetch,
            timeout=TIMEOUT, follow_redirects=False,
            headers={"User-Agent": settings.user_agent},
        )

    async def post() -> int:
        async with client.stream("POST", post_url, json=body, headers=headers) as resp:
            # 応答の本文は使わない。大きな応答をメモリに溜めないよう、上限まで読んだら接続を閉じる
            await netguard.read_limited(resp, MAX_RESPONSE_BYTES, truncate=True)
            return resp.status_code

    try:
        status = await asyncio.wait_for(post(), TOTAL_TIMEOUT)
        if 200 <= status < 300:
            return None
        return f"送信先が HTTP {status} を返しました。"
    except asyncio.TimeoutError:
        return "送信先が時間内に応答しませんでした。"
    except netguard.BlockedAddress:
        return "送信先が内部ネットワークのアドレスのため送れません。"
    except httpx.HTTPError as e:
        return f"送信できませんでした({type(e).__name__})。"
    finally:
        if own:
            await client.aclose()


# --- 対象の選び方 -------------------------------------------------------------------

def _keys(t: dict) -> list[str]:
    keys = list(t["cves"]) + [f"a:{i}" for i in t["ids"]]
    if not t["cves"] and t.get("product"):
        pk = vuln._product_key(t["product"])
        if pk:
            keys.append("p:" + pk)
    return keys


def _wanted(t: dict, level: str) -> bool:
    return t["exploited"] or (level == "critical" and t["severity"] == "critical")


def pending_topics(db: Database, user, settings: Settings, kev_set: set[str],
                   now: datetime | None = None) -> list[dict]:
    """この利用者にまだ通知していない要注意のトピック(悪用あり・緊急の順)。"""
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=LOOKBACK_HOURS)).replace(microsecond=0).isoformat()
    if user["notify_since"] and user["notify_since"] > since:
        since = user["notify_since"]
    uid = user["id"]
    where = ["a.vuln = 1", "a.is_ad = 0", "a.fetched_at >= ?", "ua.read_at IS NULL",
             "COALESCE(ua.hidden, 0) = 0", "COALESCE(ua.feedback, 0) >= 0"]
    params: list = [uid, uid, since]
    if mute.active(db, uid):
        cond, mparams = mute.condition(uid)
        where.append(cond)
        params += mparams
    rows = db.query(
        f"""SELECT a.id, a.url, a.title, a.title_ja, a.lang, a.published_at, a.text_snippet, a.vuln_ai,
                   ua.read_at, COALESCE(ua.starred, 0) AS starred,
                   COALESCE(NULLIF(s.title, ''), f.title) AS feed_title, f.id AS feed_id
            FROM articles a
            JOIN article_feeds af ON af.article_id = a.id
            JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
            JOIN feeds f ON f.id = af.feed_id
            LEFT JOIN user_articles ua ON ua.article_id = a.id AND ua.user_id = ?
            WHERE {' AND '.join(where)}
            GROUP BY a.id ORDER BY a.published_at DESC LIMIT 1000""",
        tuple(params),
    )
    if not rows:
        return []
    days = vuln.build_digest(rows, bool(user["translate_titles"]), kev_set)
    product_since = (now - timedelta(days=PRODUCT_KEY_DAYS)).replace(microsecond=0).isoformat()
    done = {r["key"] for r in db.query(
        "SELECT key FROM vuln_notified WHERE user_id = ? AND (key NOT LIKE 'p:%' OR at >= ?)", (uid, product_since))}
    out = []
    for t in sorted((t for d in days for t in d["topics"]),
                    key=lambda t: (not t["exploited"], t["severity"] != "critical",
                                   -max(a["ts"] for a in t["articles"]))):
        if not _wanted(t, user["notify_level"]):
            continue
        keys = _keys(t)
        if any(k in done for k in keys):
            continue
        done.update(keys)  # 日をまたいで 2 つのトピックになった同じ CVE を、同じ回に二度入れない
        out.append(t)
    return out


def used_today(db: Database, user_id: int, now: datetime | None = None) -> int:
    since = ((now or datetime.now(timezone.utc)) - timedelta(hours=24)).replace(microsecond=0).isoformat()
    return db.one("SELECT COUNT(*) AS n FROM vuln_notified WHERE user_id = ? AND key LIKE 't:%' AND at >= ?",
                  (user_id, since))["n"]


def _record(db: Database, user_id: int, topics: list[dict], at: str) -> None:
    with db.connect() as conn:
        for t in topics:
            for k in _keys(t) + [f"t:{t['rep_id']}"]:
                conn.execute("INSERT INTO vuln_notified(user_id, key, at) VALUES (?,?,?) "
                             "ON CONFLICT(user_id, key) DO UPDATE SET at = excluded.at", (user_id, k, at))


def enabled(settings: Settings) -> bool:
    return settings.vuln_notify_daily_limit > 0


def link_for(settings: Settings) -> str | None:
    return f"{settings.base_url}/vuln" if settings.base_url else None


async def run(db: Database, settings: Settings, now: datetime | None = None,
              client: httpx.AsyncClient | None = None) -> dict:
    """通知を設定した全員について、まだ送っていない要注意のトピックを送る。"""
    result = {"users": 0, "sent": 0, "topics": 0, "failed": 0}
    if not enabled(settings):
        return result
    now = now or datetime.now(timezone.utc)
    users = db.query("SELECT * FROM users WHERE is_active = 1 AND notify_service <> '' AND notify_url <> ''")
    if not users:
        return result
    kev_set = kev.cve_set(db)
    retry_since = (now - timedelta(minutes=RETRY_MINUTES)).replace(microsecond=0).isoformat()
    for user in users:
        result["users"] += 1
        if user["notify_last_error"] and (user["notify_last_at"] or "") > retry_since:
            continue  # 失敗した直後は少し待つ
        if validate(user["notify_service"], user["notify_url"], user["notify_token"], settings.allow_private_fetch):
            continue
        room = settings.vuln_notify_daily_limit - used_today(db, user["id"], now)
        if room <= 0:
            continue
        topics = pending_topics(db, user, settings, kev_set, now)[:room]
        if not topics:
            continue
        title, lines = compose(topics, link_for(settings))
        err = await send(settings, user["notify_service"], user["notify_url"], user["notify_token"], title, lines,
                         link_for(settings), high=any(t["exploited"] for t in topics), client=client)
        at = now_iso()
        if err:
            result["failed"] += 1
            log.warning("vuln notify failed (user %s, %s): %s", user["id"], user["notify_service"], err)
        else:
            _record(db, user["id"], topics, at)
            result["sent"] += 1
            result["topics"] += len(topics)
        db.execute("UPDATE users SET notify_last_at = ?, notify_last_error = ? WHERE id = ?", (at, err, user["id"]))
    return result


async def send_test(db: Database, settings: Settings, user, client: httpx.AsyncClient | None = None) -> str | None:
    """「テスト送信」。失敗したらその説明を返す。"""
    now = time.monotonic()
    last = _last_test.get(user["id"])
    if last is not None and now - last < TEST_INTERVAL_SECONDS:
        return f"テスト送信は {TEST_INTERVAL_SECONDS} 秒に 1 回までです。少し待ってからお試しください。"
    _last_test[user["id"]] = now
    lines = ["kiji からのテスト通知です。要注意の脆弱性のニュースが届くと、ここに通知します。"]
    link = link_for(settings)
    if link:
        lines.append(f"脆弱性まとめ: {link}")
    err = await send(settings, user["notify_service"], user["notify_url"], user["notify_token"],
                     "kiji のテスト通知", lines, link, client=client)
    db.execute("UPDATE users SET notify_last_at = ?, notify_last_error = ? WHERE id = ?", (now_iso(), err, user["id"]))
    return err


def purge(db: Database, now: datetime | None = None) -> int:
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=KEEP_DAYS)).replace(microsecond=0).isoformat()
    return db.execute("DELETE FROM vuln_notified WHERE at < ?", (cutoff,))
