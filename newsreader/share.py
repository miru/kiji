"""記事の共有(SNS への投稿画面のリンク、Discord・Slack の Incoming Webhook への送信)。

- X / Bluesky / Mastodon は、各サービスの投稿画面を開くリンクを作るだけ(サーバーからは送らない)。
- Discord / Slack は、利用者ごとに登録した Incoming Webhook の URL にサーバーから送る。
  Webhook の URL は合言葉(秘密)なので、画面には一部を伏せて出し、ログにも出さない。
  送り先は Discord と Slack の決まったホストだけに限り(厳しく確かめ、確かめた部品から URL を組み立て直す)、
  リダイレクトはたどらず、netguard で内部アドレスへの接続を止める。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode, urlsplit

import httpx

from . import netguard
from .db import Database, now_iso

log = logging.getLogger(__name__)

KINDS = {"discord": "Discord", "slack": "Slack"}
MAX_DESTINATIONS = 20       # 1 人あたりの共有先の数
MAX_NAME = 40               # 共有先の名前の長さ
MAX_COMMENT = 500           # ひとことの長さ
MAX_URL = 300               # Webhook URL の長さ
MAX_ARTICLE_URL = 1500      # 送る記事の URL の長さ
MAX_TITLE = 300             # 送る見出しの長さ
TIMEOUT = 10.0
HOURLY_LIMIT = 30           # 1 人あたり 1 時間に Webhook へ送れる回数(失敗も数える。0 で Webhook への共有を使わない)
LOG_KEEP_DAYS = 2           # 回数制限に使う送信記録を残す日数

DISCORD_HOSTS = frozenset({
    "discord.com", "ptb.discord.com", "canary.discord.com",
    "discordapp.com", "ptb.discordapp.com", "canary.discordapp.com",
})
SLACK_HOST = "hooks.slack.com"
_DISCORD_PATH = re.compile(r"/api(?:/v\d{1,2})?/webhooks/(\d{5,25})/([A-Za-z0-9_-]{20,120})")
_SLACK_PATH = re.compile(r"/services/([A-Z0-9]{5,20})/([A-Z0-9]{5,20})/([A-Za-z0-9]{10,64})")
# Mastodon(Misskey なども同じ /share で使える)のサーバー名
_HOST_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")


class InvalidWebhook(ValueError):
    pass


def validate_webhook(kind: str, url: str) -> str:
    """Webhook の URL を確かめ、確かめた部品から組み立て直した URL を返す。不正なら InvalidWebhook。

    https だけ、決まったホストだけ。ユーザー名・パスワード・ポート・クエリ・フラグメントは付けられない。
    """
    if kind not in KINDS:
        raise InvalidWebhook("種類は Discord か Slack を選んでください。")
    url = (url or "").strip()
    if not url:
        raise InvalidWebhook("Webhook の URL を入力してください。")
    if len(url) > MAX_URL or any(ord(c) <= 0x20 or ord(c) == 0x7F or c in "\\" for c in url) or not url.isascii():
        raise InvalidWebhook("Webhook の URL の形式が正しくありません。")
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        raise InvalidWebhook("Webhook の URL の形式が正しくありません。") from None
    host = p.hostname or ""
    # netloc がホスト名そのものであること(ユーザー名・パスワード・ポート・末尾のドットなどを含まない)
    if p.scheme.lower() != "https" or port is not None or p.username is not None or p.password is not None \
            or p.netloc.lower() != host or p.query or p.fragment or "%" in url:
        raise InvalidWebhook("Webhook の URL は https:// で始まる、ポートなどを含まないものを入力してください。")
    path = p.path.rstrip("/") if kind == "discord" else p.path
    if kind == "discord":
        m = _DISCORD_PATH.fullmatch(path)
        if host not in DISCORD_HOSTS or not m:
            raise InvalidWebhook("Discord の Webhook の URL(https://discord.com/api/webhooks/…)を入力してください。")
        return f"https://{host}/api/webhooks/{m.group(1)}/{m.group(2)}"
    m = _SLACK_PATH.fullmatch(path)
    if host != SLACK_HOST or not m:
        raise InvalidWebhook("Slack の Webhook の URL(https://hooks.slack.com/services/…)を入力してください。")
    return f"https://{SLACK_HOST}/services/{m.group(1)}/{m.group(2)}/{m.group(3)}"


def mask(url: str) -> str:
    """画面に出すための、秘密の部分を伏せた Webhook の URL(ホストと末尾 4 文字だけ)。"""
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        host = ""
    tail = url.rstrip("/")[-4:] if len(url) > 8 else ""
    return f"{host}/…{tail}"


def redact(text: str) -> str:
    """文字列の中の Webhook の URL の秘密の部分を伏せる(ログ用)。

    httpx のログ(INFO の「HTTP Request: POST <URL>」)に Webhook の URL が出ないようにするフィルターは、
    netguard がまとめて入れる(netguard.install_log_redaction。このモジュールを読み込まないコマンドでも効く)。
    """
    return netguard.redact(text)


# --- Mastodon のサーバー名 ---------------------------------------------------

def normalize_instance(value: str) -> str:
    """Mastodon のサーバー名(例 mastodon.social)。https://… や末尾の / を付けて入力されても受け付ける。

    空なら空文字。不正なら ValueError。
    """
    v = (value or "").strip().lower()
    if not v:
        return ""
    if v.startswith("https://"):
        v = v[len("https://"):]
    v = v.rstrip("/")
    if v.startswith("@") or "@" in v:  # @user@example.com の形はサーバー名だけを使う
        v = v.rsplit("@", 1)[-1]
    try:
        v = v.encode("idna").decode("ascii") if not v.isascii() else v
    except UnicodeError:
        raise ValueError("サーバー名が正しくありません。") from None
    labels = v.split(".")
    if len(v) > 253 or len(labels) < 2 or not all(_HOST_LABEL.fullmatch(x) for x in labels) \
            or labels[-1].isdigit():
        raise ValueError("サーバー名は mastodon.social のように入力してください。")
    return v


# --- 投稿画面を開くリンク ----------------------------------------------------

def is_http(url: str | None) -> bool:
    try:
        p = urlsplit(url or "")
    except ValueError:
        return False
    return p.scheme in ("http", "https") and bool(p.netloc)


def links(title: str, url: str, mastodon: str = "") -> list[dict]:
    """共有メニューに並べる、各サービスの投稿画面のリンク。記事の URL が http(s) でなければ空。"""
    if not is_http(url):
        return []
    title = (title or "").strip()[:MAX_TITLE]
    out = [
        {"key": "x", "label": "X",
         "href": "https://x.com/intent/post?" + urlencode({"text": title, "url": url}, quote_via=quote)},
        {"key": "bluesky", "label": "Bluesky",
         "href": "https://bsky.app/intent/compose?" + urlencode({"text": f"{title} {url}".strip()}, quote_via=quote)},
    ]
    if mastodon:
        try:
            host = normalize_instance(mastodon)
        except ValueError:
            host = ""
        if host:
            out.append({"key": "mastodon", "label": "Mastodon",
                        "href": f"https://{host}/share?" + urlencode({"text": f"{title}\n{url}".strip()}, quote_via=quote)})
    return out


# --- 共有先(Webhook)の管理 ------------------------------------------------

def destinations(db: Database, user_id: int) -> list[dict]:
    """利用者の共有先。URL は伏せた形だけを返す(テンプレートに秘密を渡さない)。"""
    rows = db.query("SELECT id, name, kind, webhook_url, created_at, last_used_at, last_status FROM share_destinations "
                    "WHERE user_id = ? ORDER BY name, id", (user_id,))
    return [{"id": r["id"], "name": r["name"], "kind": r["kind"], "kind_label": KINDS.get(r["kind"], r["kind"]),
             "masked": mask(r["webhook_url"]), "created_at": r["created_at"], "last_used_at": r["last_used_at"],
             "last_status": r["last_status"]} for r in rows]


def add_destination(db: Database, user_id: int, name: str, kind: str, url: str) -> int:
    """共有先を登録する。不正なら ValueError(利用者に見せる文言)。"""
    name = " ".join((name or "").split())
    if not name:
        raise ValueError("名前を入力してください。")
    if len(name) > MAX_NAME:
        raise ValueError(f"名前は {MAX_NAME} 文字までです。")
    clean = validate_webhook(kind, url)
    with db.connect() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        n = conn.execute("SELECT COUNT(*) AS n FROM share_destinations WHERE user_id = ?", (user_id,)).fetchone()["n"]
        if n >= MAX_DESTINATIONS:
            raise ValueError(f"共有先は {MAX_DESTINATIONS} 件まで登録できます。")
        if conn.execute("SELECT 1 FROM share_destinations WHERE user_id = ? AND webhook_url = ?",
                        (user_id, clean)).fetchone():
            raise ValueError("この Webhook はすでに登録されています。")
        cur = conn.execute(
            "INSERT INTO share_destinations(user_id, name, kind, webhook_url, created_at) VALUES (?,?,?,?,?)",
            (user_id, name, kind, clean, now_iso()),
        )
        return cur.lastrowid


def delete_destination(db: Database, user_id: int, dest_id: int) -> bool:
    return db.execute("DELETE FROM share_destinations WHERE id = ? AND user_id = ?", (dest_id, user_id)) > 0


# --- 送信 ---------------------------------------------------------------------

_DISCORD_MD = re.compile(r"([\\*_~`|>\[\]()#<@:-])")


def _discord_escape(s: str) -> str:
    """フィード由来の文字列(見出し)の Discord の書式記号を無効にする(偽のリンクや見出しを作らせない)。"""
    return _DISCORD_MD.sub(r"\\\1", s)


def _slack_escape(s: str) -> str:
    """Slack の制御文字(&, <, >)をエスケープする(<!channel> などのメンションやリンクを作らせない)。"""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# 記事の URL のうち、Discord・Slack の書式として働く文字(リンクの [文字](URL)・<URL>・コード・伏せ字 ||)と空白。
# 空白・[ ] < > ` | は URL にそのまま書けない文字で、( ) もふつうのサーバーはエンコードの有無を区別しないため、
# パーセントエンコードしても同じページを指す(Discord では [見出し](URL) の形の偽のリンクを作らせない)。
_URL_UNSAFE = re.compile(r"[\s\[\]()<>`|]")
# 角かっこで囲んだ IPv6 アドレスのホスト(この角かっこだけは URL の一部なので残す)
_IPV6_HOST = re.compile(r"(?is)(https?://(?:[^/?#@\s]*@)?\[[0-9a-f:.]+\])(.*)")


def safe_url(url: str) -> str:
    """送る記事の URL の、書式として働く文字と空白をパーセントエンコードする(フィードが偽のリンクや
    書式を URL に仕込んでも、送信先では 1 つのリンクのままになる)。"""
    def enc(part: str) -> str:
        return _URL_UNSAFE.sub(lambda m: "".join(f"%{b:02X}" for b in m.group().encode("utf-8")), part)
    m = _IPV6_HOST.fullmatch(url)
    return m.group(1) + enc(m.group(2)) if m else enc(url)


def _one_line(s: str) -> str:
    return " ".join((s or "").split())


def build_payload(kind: str, title: str, url: str, comment: str = "") -> dict:
    """Webhook に送る JSON。メンション(@everyone など)は通知しない。"""
    url = safe_url(url)
    title = _one_line(title)[:MAX_TITLE] or url
    comment = (comment or "").strip()
    if kind == "discord":
        head = comment + "\n" if comment else ""
        if len(head) + len(url) > 2000:  # ひとことと URL だけで上限を超えるときは、ひとことを縮める
            head = head[:max(0, 2000 - len(url) - 2)].rstrip() + "…\n" if 2000 - len(url) > 2 else ""
        # 本文は 2000 文字まで。あふれるときは見出しを縮める(URL は切らない)
        budget = 2000 - len(head) - len(url) - len("****\n")
        esc = _discord_escape(title)
        while len(esc) > budget and title:
            title = title[:-max(1, len(esc) - budget)]
            esc = _discord_escape(title)
        content = head + (f"**{esc}**\n" if esc else "") + url
        # @everyone・@here・利用者やロールへのメンションを一切通知しない
        return {"content": content, "allowed_mentions": {"parse": []}}
    lines = [_slack_escape(comment)] if comment else []
    lines += [_slack_escape(title), _slack_escape(url)]
    return {"text": "\n".join(lines)}


def sent_last_hour(db: Database, user_id: int) -> int:
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0).isoformat()
    return db.one("SELECT COUNT(*) AS n FROM share_log WHERE user_id = ? AND at >= ?", (user_id, since))["n"]


def purge_log(db: Database) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=LOG_KEEP_DAYS)).replace(microsecond=0).isoformat()
    db.execute("DELETE FROM share_log WHERE at < ?", (cutoff,))


# テストで差し替える(httpx の transport)
_transport: httpx.AsyncBaseTransport | None = None


def _message_for(status: int) -> str:
    if status in (401, 403, 404):
        return "Webhook が無効です(削除された可能性があります)。設定で登録し直してください。"
    if status == 429:
        return "送信先の回数制限にかかりました。しばらく待ってから送ってください。"
    if status >= 500:
        return "送信先のサービスで障害が起きているようです。しばらく待ってから送ってください。"
    return f"送信先が受け付けませんでした(HTTP {status})。"


async def send(db: Database, settings, user_id: int, dest_id: int, article_id: int, title: str, url: str,
               comment: str = "") -> dict:
    """共有先に記事を送る。{"ok": bool, "message": str, "status": int(HTTP の状態コードの代わり)}。

    記事が利用者に見えることは呼び出し側で確かめておく。
    """
    comment = (comment or "").strip()
    if len(comment) > MAX_COMMENT:
        return {"ok": False, "message": f"ひとことは {MAX_COMMENT} 文字までです。", "status": 400}
    if not is_http(url) or len(url) > MAX_ARTICLE_URL or len(safe_url(url)) > MAX_ARTICLE_URL:
        return {"ok": False, "message": "この記事の URL は共有できません。", "status": 400}
    row = db.one("SELECT id, kind, webhook_url FROM share_destinations WHERE id = ? AND user_id = ?",
                 (dest_id, user_id))
    if row is None:
        return {"ok": False, "message": "共有先が見つかりません。", "status": 404}
    try:
        target = validate_webhook(row["kind"], row["webhook_url"])  # 念のため送る直前にも確かめる
    except InvalidWebhook:
        return {"ok": False, "message": "共有先の Webhook の URL が不正です。設定で登録し直してください。", "status": 400}
    limit = HOURLY_LIMIT
    if limit <= 0:
        return {"ok": False, "message": "Discord・Slack への共有は無効になっています。", "status": 403}
    # 確認と記録を 1 つの書き込みトランザクションで行い、同時送信で上限を超えないようにする
    cutoff = (datetime.now(timezone.utc) - timedelta(days=LOG_KEEP_DAYS)).replace(microsecond=0).isoformat()
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0).isoformat()
    with db.connect() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM share_log WHERE at < ?", (cutoff,))
        n = conn.execute("SELECT COUNT(*) AS n FROM share_log WHERE user_id = ? AND at >= ?",
                         (user_id, since)).fetchone()["n"]
        if n >= limit:
            return {"ok": False, "message": f"共有は 1 時間に {limit} 回までです。しばらく待ってから送ってください。",
                    "status": 429}
        conn.execute("INSERT INTO share_log(user_id, destination_id, article_id, at) VALUES (?,?,?,?)",
                     (user_id, dest_id, article_id, now_iso()))
    payload = build_payload(row["kind"], title, url, comment)
    # 送り先のホストは Discord・Slack に限っているが、名前解決の結果が内部アドレスなら止める
    allow_private = bool(getattr(settings, "allow_private_fetch", False))
    try:
        async with netguard.client(
            allow_private,
            follow_redirects=False, timeout=httpx.Timeout(TIMEOUT),
            transport=_transport,
            headers={"User-Agent": settings.user_agent},
        ) as client:
            async with client.stream("POST", target, json=payload) as resp:
                await netguard.read_limited(resp, 64 * 1024, truncate=True)
                status = resp.status_code
    except httpx.TimeoutException:
        result = {"ok": False, "message": "送信先が応答しませんでした。しばらく待ってから送ってください。", "status": 504}
    except netguard.BlockedAddress:
        result = {"ok": False, "message": "送信先に接続できません。", "status": 502}
    except httpx.HTTPError as e:
        # 例外の文言には URL が入りうるので、種類だけを記録する
        log.warning("share send failed: %s", type(e).__name__)
        result = {"ok": False, "message": "送信先に接続できませんでした。", "status": 502}
    else:
        if 200 <= status < 300:
            result = {"ok": True, "message": "送信しました。", "status": 200}
        else:
            log.info("share send rejected: kind=%s status=%s", row["kind"], status)
            result = {"ok": False, "message": _message_for(status), "status": 502}
    db.execute("UPDATE share_destinations SET last_used_at = ?, last_status = ? WHERE id = ? AND user_id = ?",
               (now_iso(), "ok" if result["ok"] else "error", dest_id, user_id))
    return result
