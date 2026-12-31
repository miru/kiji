"""claude.ai などから /mcp を使うための OAuth 2.1 の認可サーバー(MCP の Authorization に沿う)。

画面とルートは oauth_web.py。インターネットに出すのは公開の受け口(public.py)の /mcp・メタデータ・
トークンのエンドポイントだけで、利用者が許可する画面(認可エンドポイント)は Tailscale の中のアドレスに置く。

- クライアントは Client ID Metadata Document(client_id が https の URL)で名乗る。接続を許すのは
  NEWS_OAUTH_CLIENTS(既定は claude.ai と Claude Code の 2 つ)だけ。動的クライアント登録(DCR)は無い。
- 公開クライアント(token_endpoint_auth_method = none)として扱い、PKCE(S256)を必須にする。
- 認可コード・アクセストークン・リフレッシュトークンは乱数で、データベースには SHA-256 だけを保存する。
  認可コードは 5 分・1 回だけ(2 度目はその接続を取り消す)。アクセストークンは 1 時間。リフレッシュトークンは
  使うたびに新しいものに替え(ローテーション)、最後に使ってから 30 日で無効になる。1 つ前のリフレッシュ
  トークンがもう一度使われたら(盗まれた疑い)、その接続を取り消す(入れ替えの直後の重複は取り消さない)。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit, urlunsplit

from . import netguard
from .db import Database, now_iso

log = logging.getLogger(__name__)

ACCESS_PREFIX = "kiji_oat_"
REFRESH_PREFIX = "kiji_ort_"
CODE_TTL = timedelta(minutes=5)
ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=30)
# 入れ替えたばかりの、1 つ前のリフレッシュトークンが届いても、接続を取り消さない時間(同時に更新したときなど)
REUSE_GRACE = timedelta(minutes=2)
MAX_GRANTS_PER_USER = 10
TOUCH_INTERVAL = timedelta(minutes=1)

SCOPE_READ = "kiji:read"
SCOPE_WRITE = "kiji:write"
SCOPES = (SCOPE_READ, SCOPE_WRITE)
# 知らなくても断らないスコープ(リフレッシュトークンは求められなくても出す)
IGNORED_SCOPES = ("offline_access",)

# Client ID Metadata Document の取得
METADATA_TIMEOUT = 10.0
METADATA_MAX_BYTES = 64 * 1024
METADATA_CACHE_SECONDS = 3600
STATE_MAX = 2000
_B64URL = re.compile(r"^[A-Za-z0-9_-]+$")
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "[::1]", "::1")


class OAuthError(Exception):
    """クライアントに返す OAuth のエラー(RFC 6749 の error と説明)。"""

    def __init__(self, error: str, description: str = "", status: int = 400):
        super().__init__(description or error)
        self.error, self.description, self.status = error, description, status

    def body(self) -> dict:
        out = {"error": self.error}
        if self.description:
            out["error_description"] = self.description
        return out


# --- 設定から決まる URL --------------------------------------------------------------

def enabled(settings) -> bool:
    """OAuth を使えるか(MCP が有効で、公開の入口と、画面のアドレスの両方が決まっていること)。"""
    return bool(settings.mcp_enabled and settings.mcp_public_url and settings.base_url and settings.oauth_clients)


def issuer(settings) -> str:
    return settings.mcp_public_url


def resource_url(settings) -> str:
    """保護するリソース(MCP の接続先)。claude.ai に入力する URL と同じ。"""
    return settings.mcp_public_url + "/mcp"


def public_origin_and_prefix(settings) -> tuple[str, str]:
    """NEWS_MCP_PUBLIC_URL を (https://host, /path) に分ける(パスが無ければ "")。"""
    url = settings.mcp_public_url
    i = url.find("/", len("https://"))
    return (url, "") if i < 0 else (url[:i], url[i:])


def resource_metadata_url(settings) -> str:
    # RFC 9728 の位置: オリジン + /.well-known/oauth-protected-resource + リソースのパス
    origin, prefix = public_origin_and_prefix(settings)
    return origin + "/.well-known/oauth-protected-resource" + prefix + "/mcp"


def authorization_server_metadata_url(settings) -> str:
    # RFC 8414 の位置: オリジン + /.well-known/oauth-authorization-server + issuer のパス
    origin, prefix = public_origin_and_prefix(settings)
    return origin + "/.well-known/oauth-authorization-server" + prefix


def authorization_endpoint(settings) -> str:
    # 利用者が許可する画面は Tailscale の中のアドレス(インターネットには出さない)
    return settings.base_url.rstrip("/") + "/oauth/authorize"


def token_endpoint(settings) -> str:
    return settings.mcp_public_url + "/oauth/token"


def protected_resource_metadata(settings) -> dict:
    """RFC 9728 の Protected Resource Metadata。"""
    return {
        "resource": resource_url(settings),
        "authorization_servers": [issuer(settings)],
        "scopes_supported": list(SCOPES),
        "bearer_methods_supported": ["header"],
        "resource_name": "kiji",
    }


def authorization_server_metadata(settings) -> dict:
    """RFC 8414 の Authorization Server Metadata。"""
    return {
        "issuer": issuer(settings),
        "authorization_endpoint": authorization_endpoint(settings),
        "token_endpoint": token_endpoint(settings),
        "scopes_supported": list(SCOPES),
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none"],
        "code_challenge_methods_supported": ["S256"],
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
    }


# --- 小さな道具 --------------------------------------------------------------------

def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def parse_scope(raw: str | None) -> tuple[bool, list[str]]:
    """要求されたスコープを (書き込みを求めているか, 知らないスコープ) にする。空なら読むだけ。"""
    wants_write, unknown = False, []
    for item in (raw or "").split():
        if item == SCOPE_WRITE:
            wants_write = True
        elif item == SCOPE_READ or item in IGNORED_SCOPES:
            continue
        else:
            unknown.append(item)
    return wants_write, unknown


def granted_scope(can_write: bool) -> str:
    return f"{SCOPE_READ} {SCOPE_WRITE}" if can_write else SCOPE_READ


def valid_challenge(value: str | None) -> bool:
    # RFC 7636: S256 の code_challenge は base64url(パディングなし)の 43 文字
    return bool(value) and len(value) == 43 and bool(_B64URL.match(value))


def valid_verifier(value: str | None) -> bool:
    # RFC 7636: 43〜128 文字の [A-Za-z0-9-._~]
    return bool(value) and 43 <= len(value) <= 128 and re.fullmatch(r"[A-Za-z0-9\-._~]+", value) is not None


def s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def _is_loopback(parts) -> bool:
    return parts.scheme == "http" and (parts.hostname or "").lower() in LOOPBACK_HOSTS


def redirect_matches(requested: str, registered: list[str]) -> bool:
    """要求された redirect_uri が登録済みのものと一致するか。

    文字列として完全に一致するものだけを認める。ただしループバック(http の localhost・127.0.0.1・[::1])は、
    ネイティブアプリが空いているポートを使うので、ポート番号だけを無視して比べる(RFC 8252 7.3)。
    """
    if not requested or len(requested) > 2000 or any(ord(c) < 0x21 or ord(c) == 0x7f for c in requested):
        return False
    if requested in registered:
        return True
    try:
        req = urlsplit(requested)
        req.port  # 不正なポートなら ValueError
    except ValueError:
        return False
    if not _is_loopback(req) or req.fragment or req.username or req.password or "@" in req.netloc:
        return False
    for item in registered:
        try:
            reg = urlsplit(item)
        except ValueError:
            continue
        if (_is_loopback(reg) and reg.hostname.lower() == req.hostname.lower() and reg.path == req.path
                and reg.query == req.query and not reg.fragment):
            return True
    return False


def redirect_origin(uri: str) -> str:
    p = urlsplit(uri)
    return urlunsplit((p.scheme, p.netloc, "", "", ""))


def with_query(uri: str, params: dict) -> str:
    """redirect_uri にクエリを足す(もとのクエリは残す)。"""
    p = urlsplit(uri)
    q = urlencode([(k, v) for k, v in params.items() if v is not None])
    query = f"{p.query}&{q}" if p.query else q
    return urlunsplit((p.scheme, p.netloc, p.path, query, ""))


# --- クライアント(Client ID Metadata Document) -----------------------------------------

_metadata_cache: dict[str, tuple[float, dict]] = {}


def _check_metadata(client_id: str, doc) -> dict:
    if not isinstance(doc, dict):
        raise ValueError("JSON のオブジェクトではありません")
    if doc.get("client_id") != client_id:
        raise ValueError("client_id が取得した URL と違います")
    uris = doc.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) and u for u in uris):
        raise ValueError("redirect_uris がありません")
    method = doc.get("token_endpoint_auth_method", "client_secret_basic")
    if method != "none":
        raise ValueError(f"token_endpoint_auth_method が none ではありません: {method!r}")
    grants = doc.get("grant_types", ["authorization_code"])
    if not isinstance(grants, list) or "authorization_code" not in grants:
        raise ValueError("grant_types に authorization_code がありません")
    good = []
    for u in uris[:20]:
        try:
            p = urlsplit(u)
            p.port
        except ValueError:
            continue
        if p.fragment or p.username or p.password or "@" in p.netloc or not p.hostname:
            continue
        # https か、ループバックの http だけ
        if p.scheme == "https" or _is_loopback(p):
            good.append(u)
    if not good:
        raise ValueError("使える redirect_uris がありません")
    name = doc.get("client_name")
    name = " ".join(name.split())[:60] if isinstance(name, str) else ""
    name = "".join(c for c in name if c.isprintable())
    return {"client_id": client_id, "client_host": urlsplit(client_id).hostname or "", "client_name": name,
            "redirect_uris": good}


async def _download_metadata(settings, client_id: str) -> bytes:
    async with netguard.client(
        False, timeout=METADATA_TIMEOUT, follow_redirects=False,
        headers={"User-Agent": settings.user_agent, "Accept": "application/json"},
    ) as client:
        async with client.stream("GET", client_id) as resp:
            if resp.status_code != 200:
                raise ValueError(f"HTTP {resp.status_code}")
            return await netguard.read_limited(resp, METADATA_MAX_BYTES)


async def client_metadata(settings, client_id: str | None) -> dict:
    """許可したクライアントの Client ID Metadata Document を取得して確かめる(1 時間保存する)。

    許可していない client_id は取得しない(任意の URL を取りに行かない)。使えなければ OAuthError。
    """
    if not client_id or client_id not in settings.oauth_clients:
        raise OAuthError("invalid_client", "This client is not allowed on this server.")
    hit = _metadata_cache.get(client_id)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    try:
        data = await asyncio.wait_for(_download_metadata(settings, client_id), METADATA_TIMEOUT + 5)
        meta = _check_metadata(client_id, json.loads(data))
    except OAuthError:
        raise
    except Exception as e:  # noqa: BLE001 - 取得・解析の失敗はまとめて扱う
        log.warning("OAuth クライアントの情報を取得できませんでした: %s: %s", client_id, type(e).__name__)
        if hit:  # 前に取得できたものがあれば、それを使う
            return hit[1]
        raise OAuthError("invalid_client", "Could not fetch the client's metadata document.") from None
    _metadata_cache[client_id] = (time.monotonic() + METADATA_CACHE_SECONDS, meta)
    return meta


def clear_metadata_cache() -> None:
    _metadata_cache.clear()


# --- 認可コード -----------------------------------------------------------------------

def grant_count(db: Database, user_id: int) -> int:
    return db.one("SELECT COUNT(*) AS n FROM oauth_grants WHERE user_id = ?", (user_id,))["n"]


def create_code(db: Database, user_id: int, client: dict, redirect_uri: str, code_challenge: str,
                can_write: bool) -> str:
    code = secrets.token_urlsafe(32)
    now = _now()
    db.execute("""INSERT INTO oauth_codes(code_hash, user_id, client_id, client_host, client_name, redirect_uri,
                                          code_challenge, can_write, created_at, expires_at)
                  VALUES (?,?,?,?,?,?,?,?,?,?)""",
               (_digest(code), user_id, client["client_id"], client["client_host"], client["client_name"],
                redirect_uri, code_challenge, 1 if can_write else 0, _iso(now), _iso(now + CODE_TTL)))
    return code


def _user_ok(user) -> bool:
    return user is not None and bool(user["is_active"]) and not user["must_change_password"]


def _issue_access(conn, grant_id: int, can_write: bool) -> str:
    token = ACCESS_PREFIX + secrets.token_urlsafe(32)
    now = _now()
    conn.execute("DELETE FROM oauth_access WHERE grant_id = ? AND expires_at <= ?", (grant_id, _iso(now)))
    conn.execute("INSERT INTO oauth_access(grant_id, token_hash, can_write, expires_at) VALUES (?,?,?,?)",
                 (grant_id, _digest(token), 1 if can_write else 0, _iso(now + ACCESS_TTL)))
    return token


def _token_response(access: str, refresh: str, can_write: bool) -> dict:
    return {"access_token": access, "token_type": "Bearer", "expires_in": int(ACCESS_TTL.total_seconds()),
            "refresh_token": refresh, "scope": granted_scope(can_write)}


def exchange_code(db: Database, settings, *, code: str | None, client_id: str | None, redirect_uri: str | None,
                  code_verifier: str | None, resource: str | None) -> dict:
    """grant_type=authorization_code。成功ならトークンの応答(dict)、失敗なら OAuthError。"""
    if not client_id:
        raise OAuthError("invalid_request", "client_id is required.")
    if client_id not in settings.oauth_clients:
        raise OAuthError("invalid_client", "This client is not allowed on this server.")
    if not code or not redirect_uri or not code_verifier:
        raise OAuthError("invalid_request", "code, redirect_uri and code_verifier are required.")
    # 形の合わないコードは、データベースを見ずに断る(公開の入口に誰でも送れるので)
    if len(code) != 43 or not _B64URL.match(code):
        raise OAuthError("invalid_grant", "The authorization code is invalid.")
    if not valid_verifier(code_verifier):
        raise OAuthError("invalid_grant", "The code_verifier is malformed.")
    if resource is not None and resource != resource_url(settings):
        raise OAuthError("invalid_target", "Unknown resource.")
    # 存在しないコードで SQLite の書き込みロック(BEGIN IMMEDIATE)を取らないよう、先に読み取りで確認する
    if db.one("SELECT 1 FROM oauth_codes WHERE code_hash = ?", (_digest(code),)) is None:
        raise OAuthError("invalid_grant", "The authorization code is invalid.")
    now = _now()
    # 失敗しても、コードを使用済みにしたこと・接続の取り消しは残す(例外で巻き戻さない)
    with db.connect() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        result = _exchange(conn, now, code, client_id, redirect_uri, code_verifier)
    if isinstance(result, OAuthError):
        raise result
    return result


def _exchange(conn, now, code, client_id, redirect_uri, code_verifier):
    row = conn.execute("SELECT * FROM oauth_codes WHERE code_hash = ?", (_digest(code),)).fetchone()
    if row is None:
        return OAuthError("invalid_grant", "The authorization code is invalid.")
    if row["used_at"] is not None:
        # 同じコードの 2 度目: コードが漏れた疑いがあるので、そのコードから作った接続を取り消す(RFC 6749 4.1.2)
        if row["grant_id"] is not None:
            conn.execute("DELETE FROM oauth_grants WHERE id = ?", (row["grant_id"],))
            log.warning("OAuth: 使用済みの認可コードがもう一度使われたため、接続 %s を取り消しました", row["grant_id"])
        return OAuthError("invalid_grant", "The authorization code was already used.")
    conn.execute("UPDATE oauth_codes SET used_at = ? WHERE code_hash = ?", (_iso(now), row["code_hash"]))
    if row["expires_at"] <= _iso(now):
        return OAuthError("invalid_grant", "The authorization code has expired.")
    if not hmac.compare_digest(row["client_id"], client_id) or row["redirect_uri"] != redirect_uri:
        return OAuthError("invalid_grant", "client_id or redirect_uri does not match the authorization request.")
    if not hmac.compare_digest(s256(code_verifier), row["code_challenge"]):
        return OAuthError("invalid_grant", "PKCE verification failed.")
    user = conn.execute("SELECT * FROM users WHERE id = ?", (row["user_id"],)).fetchone()
    if not _user_ok(user):
        return OAuthError("invalid_grant", "The user cannot use this server now.")
    n = conn.execute("SELECT COUNT(*) FROM oauth_grants WHERE user_id = ?", (row["user_id"],)).fetchone()[0]
    if n >= MAX_GRANTS_PER_USER:
        return OAuthError("invalid_grant", "Too many connected apps. Disconnect one in kiji's settings.")
    refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
    cur = conn.execute(
        """INSERT INTO oauth_grants(user_id, client_id, client_host, client_name, redirect_uri, can_write,
                                    refresh_hash, refresh_expires_at, created_at, last_used_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (row["user_id"], row["client_id"], row["client_host"], row["client_name"], row["redirect_uri"],
         row["can_write"], _digest(refresh), _iso(now + REFRESH_TTL), _iso(now), _iso(now)))
    grant_id = cur.lastrowid
    conn.execute("UPDATE oauth_codes SET grant_id = ? WHERE code_hash = ?", (grant_id, row["code_hash"]))
    access = _issue_access(conn, grant_id, bool(row["can_write"]))
    return _token_response(access, refresh, bool(row["can_write"]))


def refresh_grant(db: Database, settings, *, refresh_token: str | None, client_id: str | None,
                  scope: str | None, resource: str | None) -> dict:
    """grant_type=refresh_token。リフレッシュトークンを新しいものに替えて、トークンの応答を返す。"""
    if not client_id:
        raise OAuthError("invalid_request", "client_id is required.")
    if client_id not in settings.oauth_clients:
        raise OAuthError("invalid_client", "This client is not allowed on this server.")
    body = (refresh_token or "")[len(REFRESH_PREFIX):]
    if not (refresh_token or "").startswith(REFRESH_PREFIX) or len(body) != 43 or not _B64URL.match(body):
        raise OAuthError("invalid_grant", "The refresh token is invalid.")
    if resource is not None and resource != resource_url(settings):
        raise OAuthError("invalid_target", "Unknown resource.")
    # 存在しないトークンで書き込みロック(BEGIN IMMEDIATE)を取らないよう、先に読み取りで確認する
    digest = _digest(refresh_token)
    if db.one("SELECT 1 FROM oauth_grants WHERE refresh_hash = ? OR prev_refresh_hash = ?", (digest, digest)) is None:
        raise OAuthError("invalid_grant", "The refresh token is invalid or was already used.")
    now = _now()
    with db.connect() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        result = _refresh(conn, now, refresh_token, client_id, scope)
    if isinstance(result, OAuthError):
        raise result
    return result


def _refresh(conn, now, refresh_token, client_id, scope):
    digest = _digest(refresh_token)
    g = conn.execute("SELECT * FROM oauth_grants WHERE refresh_hash = ?", (digest,)).fetchone()
    if g is None:
        old = conn.execute("SELECT * FROM oauth_grants WHERE prev_refresh_hash = ?", (digest,)).fetchone()
        if old is not None:
            rotated = old["rotated_at"] or ""
            if rotated < _iso(now - REUSE_GRACE):
                # 入れ替え済みのトークンがしばらくしてから使われた: 盗まれた疑いがあるので接続を取り消す
                conn.execute("DELETE FROM oauth_grants WHERE id = ?", (old["id"],))
                log.warning("OAuth: 使用済みのリフレッシュトークンが使われたため、接続 %s を取り消しました", old["id"])
        return OAuthError("invalid_grant", "The refresh token is invalid or was already used.")
    if not hmac.compare_digest(g["client_id"], client_id):
        return OAuthError("invalid_grant", "The refresh token was issued to another client.")
    if g["refresh_expires_at"] <= _iso(now):
        conn.execute("DELETE FROM oauth_grants WHERE id = ?", (g["id"],))
        return OAuthError("invalid_grant", "The refresh token has expired.")
    user = conn.execute("SELECT * FROM users WHERE id = ?", (g["user_id"],)).fetchone()
    if not _user_ok(user):
        return OAuthError("invalid_grant", "The user cannot use this server now.")
    can_write = bool(g["can_write"])
    if scope is not None:
        wants_write, unknown = parse_scope(scope)
        if unknown or (wants_write and not can_write):
            return OAuthError("invalid_scope", "The requested scope exceeds the granted scope.")
        can_write = can_write and wants_write
    refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
    # 狭めたスコープは今回のアクセストークンだけに使う(接続そのものの許可は変えない。RFC 6749 6)
    conn.execute("""UPDATE oauth_grants SET refresh_hash = ?, prev_refresh_hash = ?, rotated_at = ?,
                           refresh_expires_at = ?, last_used_at = ?
                    WHERE id = ?""",
                 (_digest(refresh), digest, _iso(now), _iso(now + REFRESH_TTL), _iso(now), g["id"]))
    access = _issue_access(conn, g["id"], can_write)
    return _token_response(access, refresh, can_write)


# --- /mcp でのアクセストークンの確認 ------------------------------------------------------

def looks_like_access_token(value: str | None) -> bool:
    return bool(value) and value.startswith(ACCESS_PREFIX) and len(value) <= 200 and value.isascii()


def verify_access(db: Database, token: str | None, settings=None):
    """アクセストークンを確かめ、使えるなら (トークンの情報, 利用者の行) を返す。使えなければ None。

    トークンの情報は mcptoken.verify の行と同じように id(回数制限の鍵)と can_write を持つ。
    settings が渡されたときは、発行元 client_id が現在の許可リスト(oauth_clients)に含まれるかも確かめる。
    """
    if not looks_like_access_token(token):
        return None
    now = now_iso()
    row = db.one("""SELECT a.expires_at, g.id AS grant_id, g.user_id, (a.can_write AND g.can_write) AS can_write,
                           g.last_used_at, g.client_id, g.client_host
                    FROM oauth_access a JOIN oauth_grants g ON g.id = a.grant_id
                    WHERE a.token_hash = ?""", (_digest(token),))
    if row is None or row["expires_at"] <= now:
        return None
    if settings is not None and row["client_id"] not in settings.oauth_clients:
        return None
    user = db.one("SELECT * FROM users WHERE id = ?", (row["user_id"],))
    if not _user_ok(user):
        return None
    last = row["last_used_at"]
    if last is None or last < _iso(_now() - TOUCH_INTERVAL):
        db.execute("UPDATE oauth_grants SET last_used_at = ? WHERE id = ?", (now, row["grant_id"]))
    return {"id": f"oauth:{row['grant_id']}", "can_write": row["can_write"]}, user


# --- 設定画面 -------------------------------------------------------------------------

def list_grants(db: Database, user_id: int) -> list[dict]:
    rows = db.query("""SELECT id, client_host, client_name, redirect_uri, can_write, created_at, last_used_at,
                              refresh_expires_at
                       FROM oauth_grants WHERE user_id = ? ORDER BY id DESC""", (user_id,))
    out = []
    for r in rows:
        item = dict(r)
        item["redirect_host"] = urlsplit(r["redirect_uri"]).hostname or ""
        out.append(item)
    return out


def revoke_grant(db: Database, user_id: int, grant_id: int) -> bool:
    return db.execute("DELETE FROM oauth_grants WHERE id = ? AND user_id = ?", (grant_id, user_id)) > 0


def revoke_all(db: Database, user_id: int) -> int:
    return db.execute("DELETE FROM oauth_grants WHERE user_id = ?", (user_id,))


def purge(db: Database) -> int:
    """期限の切れた認可コード(1 日たったもの)・アクセストークン・接続を消す。消した件数を返す。"""
    now = _now()
    n = db.execute("DELETE FROM oauth_codes WHERE expires_at < ?", (_iso(now - timedelta(days=1)),))
    n += db.execute("DELETE FROM oauth_access WHERE expires_at <= ?", (_iso(now),))
    n += db.execute("DELETE FROM oauth_grants WHERE refresh_expires_at <= ?", (_iso(now),))
    return n
