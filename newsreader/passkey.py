"""パスキー(WebAuthn)。ユーザー名もパスワードも入力せずにログインする(discoverable credential)。

- 署名の検証などの WebAuthn の手順は py_webauthn(webauthn パッケージ)に任せる。
- 使うには NEWS_PASSKEY_ORIGIN(ブラウザで開くアドレス。例 https://kiji.example.ts.net)の設定が必要。
  パスキーはこのアドレスのホスト名(RP ID)に結び付くので、別のアドレスで開くと使えない。
- 登録・ログインとも、認証器での本人確認(生体認証・PIN。userVerification=required)を必須にする。
  そのため、パスキーでのログインは 2 段階認証(パスワード+コード)の代わりになる。
- チャレンジは 1 回だけ・5 分以内に使える。登録のチャレンジはサーバーに保存する。ログインのチャレンジは
  ログイン前に誰でも作れるので、サーバーには保存せず、このプロセスの鍵で署名した Cookie に入れる
  (大量に作られても DB に書かない)。使ったチャレンジは、検証が通った後にだけ記録して 2 度目を断る。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from .db import Database, now_iso

log = logging.getLogger(__name__)

RP_NAME = "kiji"
CHALLENGE_SECONDS = 5 * 60
TIMEOUT_MS = 3 * 60 * 1000          # ブラウザがパスキーの操作を待つ時間
MAX_PER_USER = 20                   # 1 人が登録できるパスキーの数
CREDENTIAL_ID_MAX = 1023            # WebAuthn の credential ID の長さの上限(バイト)
NEXT_MAX = 1000                     # ログインの Cookie に入れる戻り先の長さの上限
NAME_MAX = 60
BODY_MAX = 64 * 1024                # ブラウザから受け取る JSON の大きさの上限
LOGIN_COOKIE = "kiji_pk"

UNAVAILABLE_MSG = "このサーバーではパスキーを使えません(管理者が NEWS_PASSKEY_ORIGIN を設定する必要があります)。"


# --- 設定 -----------------------------------------------------------------------

def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def _is_localhost(host: str) -> bool:
    return host == "localhost" or host.endswith(".localhost")


def normalize_origin(value: str) -> str:
    """https://host[:port] の形にそろえる(ブラウザの origin と同じ書き方)。不正なら ValueError。"""
    value = value.strip()
    if not value or any(c.isspace() for c in value):
        raise ValueError("空か空白を含んでいます")
    u = urlsplit(value)
    scheme = u.scheme.lower()
    try:
        port = u.port
    except ValueError:
        raise ValueError("ポート番号が不正です") from None
    host = (u.hostname or "").lower()
    if not host or "@" in u.netloc or u.query or u.fragment or u.path not in ("", "/"):
        raise ValueError("https://ホスト名[:ポート] の形で、パス・クエリを含めずに書いてください")
    if host.endswith(".") or ".." in host:
        raise ValueError("ホスト名の末尾や途中に余分な . があります")
    if not host.isascii():
        raise ValueError("ホスト名は ASCII(国際化ドメイン名は xn-- の形)で書いてください")
    if _is_ip(host):
        raise ValueError("IP アドレスではパスキーを使えません。ホスト名で書いてください")
    if scheme == "https":
        default = 443
    elif scheme == "http" and _is_localhost(host):
        default = 80  # localhost だけはブラウザが HTTP でも安全な接続とみなす
    else:
        raise ValueError("https で始まるアドレスにしてください(http は localhost だけ)")
    return f"{scheme}://{host}" + (f":{port}" if port and port != default else "")


def parse_config(origins_raw: str, rp_id_raw: str) -> tuple[tuple[str, ...], str]:
    """NEWS_PASSKEY_ORIGIN(カンマ区切り)と NEWS_PASSKEY_RP_ID から (origins, rp_id) を作る。

    未設定・不正なら ((), "")(パスキーを使わない)。不正なときは警告を出す(起動は止めない)。
    """
    items = [x for x in (origins_raw or "").split(",") if x.strip()]
    if not items:
        return (), ""
    try:
        origins = tuple(dict.fromkeys(normalize_origin(x) for x in items))
    except ValueError as e:
        log.warning("NEWS_PASSKEY_ORIGIN の値が不正なため、パスキーは使いません: %s", e)
        return (), ""
    hosts = [urlsplit(o).hostname or "" for o in origins]
    rp_id = (rp_id_raw or "").strip().lower().rstrip(".") or hosts[0]
    # RP ID は 2 つ以上のラベルのドメイン(ts.net のような公開の接尾辞はブラウザが断るので、ここでは区別しない)
    if (_is_ip(rp_id) or not rp_id.isascii() or "/" in rp_id or ":" in rp_id or ".." in rp_id
            or ("." not in rp_id and rp_id != "localhost")):
        log.warning("NEWS_PASSKEY_RP_ID の値が不正なため、パスキーは使いません: %r", rp_id_raw)
        return (), ""
    for host in hosts:
        if host != rp_id and not host.endswith("." + rp_id):
            log.warning("NEWS_PASSKEY_ORIGIN のホスト名 %s は RP ID %s と同じか、そのサブドメインである必要があるため、"
                        "パスキーは使いません", host, rp_id)
            return (), ""
    return origins, rp_id


def available(settings) -> bool:
    return bool(settings.passkey_origins and settings.passkey_rp_id)


def suggested_origin(scheme: str, host_header: str) -> str | None:
    """設定の案内に出す、今の画面のアドレスから作った NEWS_PASSKEY_ORIGIN の値(作れなければ None)。"""
    try:
        return normalize_origin(f"{scheme}://{host_header}")
    except ValueError:
        return None


# --- 符号化 ---------------------------------------------------------------------

def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(value: str) -> bytes:
    if not isinstance(value, str) or len(value) > 4096:
        raise ValueError("bad base64url")
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


# --- 利用者のハンドル(user.id) --------------------------------------------------

def user_handle(db: Database, user_id: int) -> bytes:
    """パスキーに入れる利用者の ID(ランダムな 32 バイト)。ユーザー名や連番は入れない。初回に作る。"""
    db.execute("UPDATE users SET passkey_handle = ? WHERE id = ? AND passkey_handle IS NULL",
               (b64url(secrets.token_bytes(32)), user_id))
    row = db.one("SELECT passkey_handle FROM users WHERE id = ?", (user_id,))
    return b64url_decode(row["passkey_handle"])


# --- チャレンジ -----------------------------------------------------------------

def _store_challenge(conn, key: str, purpose: str, user_id: int | None, challenge: bytes, *,
                     next_url: str = "/", name: str = "") -> None:
    now = _now()
    conn.execute("INSERT OR REPLACE INTO passkey_challenges(token, purpose, user_id, challenge, next, name, "
                 "created_at, expires_at) VALUES (?,?,?,?,?,?,?,?)",
                 (key, purpose, user_id, b64url(challenge), next_url, name, now.isoformat(),
                  (now + timedelta(seconds=CHALLENGE_SECONDS)).isoformat()))


# ログインのチャレンジは署名した Cookie に入れる。鍵はプロセスごとの乱数(再起動すると、途中のログインはやり直し)
_LOGIN_KEY = secrets.token_bytes(32)


def _epoch() -> int:
    # テストで時刻を差し替えられるようにする
    return int(time.time())


def _sign(payload: str) -> str:
    return b64url(hmac.new(_LOGIN_KEY, b"kiji-passkey-login:" + payload.encode(), hashlib.sha256).digest())


def new_login_challenge(next_url: str) -> tuple[str, bytes]:
    """ログインのチャレンジを作る。(Cookie に入れる値, チャレンジ) を返す。DB には書かない。"""
    challenge = secrets.token_bytes(32)
    body = {"c": b64url(challenge), "e": _epoch() + CHALLENGE_SECONDS,
            "n": next_url if len(next_url) <= NEXT_MAX else "/"}
    payload = b64url(json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode())
    return payload + "." + _sign(payload), challenge


def read_login_challenge(token: str | None) -> dict | None:
    """Cookie の値を確かめる。署名が合い期限内なら {"challenge": bytes, "next": str, "expires": int}。"""
    if not token or len(token) > 4096 or token.count(".") != 1:
        return None
    payload, sig = token.split(".")
    if not hmac.compare_digest(sig.encode(), _sign(payload).encode()):
        return None
    try:
        body = json.loads(b64url_decode(payload))
        challenge = b64url_decode(body["c"])
        expires, next_url = body["e"], body["n"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(expires, int) or not isinstance(next_url, str) or len(challenge) != 32:
        return None
    if expires < _epoch():
        return None
    return {"challenge": challenge, "next": next_url, "expires": expires}


def mark_login_challenge_used(db: Database, challenge: dict) -> bool:
    """検証が通ったチャレンジを使用済みにする。初めて使われたときだけ True(同じ応答の 2 度目は False)。"""
    until = datetime.fromtimestamp(challenge["expires"], timezone.utc).isoformat()
    with db.connect() as conn:
        conn.execute("DELETE FROM passkey_used_challenges WHERE expires_at < ?", (now_iso(),))
        cur = conn.execute("INSERT OR IGNORE INTO passkey_used_challenges(digest, expires_at) VALUES (?,?)",
                           (hashlib.sha256(challenge["challenge"]).hexdigest(), until))
        return cur.rowcount == 1


def _register_key(user_id: int, session_token: str) -> str:
    # 登録のチャレンジは、始めたセッション(ログイン)と利用者に結び付ける(セッションごとに 1 つ)
    return _digest(f"register:{user_id}:{session_token}")


def new_register_challenge(db: Database, user_id: int, session_token: str, name: str) -> bytes:
    challenge = secrets.token_bytes(32)
    with db.connect() as conn:
        conn.execute("DELETE FROM passkey_challenges WHERE expires_at < ?", (now_iso(),))
        _store_challenge(conn, _register_key(user_id, session_token), "register", user_id, challenge, name=name)
    return challenge


def _take(db: Database, key: str, purpose: str):
    """チャレンジを取り出して消す(1 回だけ使える)。期限切れ・無ければ None。"""
    with db.connect() as conn:
        rows = conn.execute("DELETE FROM passkey_challenges WHERE token = ? AND purpose = ? RETURNING *",
                            (key, purpose)).fetchall()
    if not rows or rows[0]["expires_at"] < now_iso():
        return None
    return rows[0]


def take_register_challenge(db: Database, user_id: int, session_token: str | None):
    if not session_token:
        return None
    row = _take(db, _register_key(user_id, session_token), "register")
    if row is None or row["user_id"] != user_id:
        return None
    return row


def delete_user_challenges(db: Database, user_id: int) -> None:
    db.execute("DELETE FROM passkey_challenges WHERE user_id = ?", (user_id,))


# --- 登録済みのパスキー ---------------------------------------------------------

def list_for_user(db: Database, user_id: int):
    return db.query("SELECT * FROM passkeys WHERE user_id = ? ORDER BY created_at, id", (user_id,))


def count_for_user(db: Database, user_id: int) -> int:
    return db.one("SELECT COUNT(*) AS n FROM passkeys WHERE user_id = ?", (user_id,))["n"]


def delete(db: Database, user_id: int, passkey_id: int) -> bool:
    return db.execute("DELETE FROM passkeys WHERE id = ? AND user_id = ?", (passkey_id, user_id)) == 1


def delete_all(db: Database, user_id: int) -> int:
    """利用者のパスキーをすべて消す(管理者による解除)。消した数を返す。"""
    n = db.execute("DELETE FROM passkeys WHERE user_id = ?", (user_id,))
    delete_user_challenges(db, user_id)
    return n


def clean_name(name: str | None) -> str:
    name = " ".join((name or "").split())
    return name[:NAME_MAX]


def _descriptor_list(db: Database, user_id: int, rp_id: str):
    from webauthn.helpers.structs import AuthenticatorTransport, PublicKeyCredentialDescriptor
    out = []
    for row in db.query("SELECT credential_id, transports FROM passkeys WHERE user_id = ? AND rp_id = ?",
                        (user_id, rp_id)):
        transports = []
        for t in _json_list(row["transports"]):
            try:
                transports.append(AuthenticatorTransport(t))
            except ValueError:
                pass
        out.append(PublicKeyCredentialDescriptor(id=b64url_decode(row["credential_id"]), transports=transports or None))
    return out


def _json_list(raw: str | None) -> list:
    try:
        v = json.loads(raw or "[]")
        return v if isinstance(v, list) else []
    except ValueError:
        return []


# --- 登録 -----------------------------------------------------------------------

def registration_options(db: Database, settings, user, session_token: str, name: str) -> str:
    """登録の options(JSON 文字列)。チャレンジはこのセッションに結び付けて保存する。"""
    from webauthn import generate_registration_options, options_to_json
    from webauthn.helpers.structs import (AttestationConveyancePreference, AuthenticatorSelectionCriteria,
                                          ResidentKeyRequirement, UserVerificationRequirement)

    challenge = new_register_challenge(db, user["id"], session_token, name)
    options = generate_registration_options(
        rp_id=settings.passkey_rp_id,
        rp_name=RP_NAME,
        user_name=user["username"],
        user_id=user_handle(db, user["id"]),
        user_display_name=user["display_name"] or user["username"],
        challenge=challenge,
        timeout=TIMEOUT_MS,
        attestation=AttestationConveyancePreference.NONE,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        # 同じ認証器に 2 つ目を作らない
        exclude_credentials=_descriptor_list(db, user["id"], settings.passkey_rp_id),
    )
    return options_to_json(options)


class PasskeyError(Exception):
    """利用者に見せてよい説明を持つ失敗。"""


def finish_registration(db: Database, settings, user, session_token: str | None, credential: dict) -> int:
    """登録の応答を確かめて保存する。保存したパスキーの id を返す。失敗は PasskeyError。"""
    from webauthn import verify_registration_response
    from webauthn.helpers import parse_registration_credential_json
    from webauthn.helpers.structs import CredentialDeviceType

    row = take_register_challenge(db, user["id"], session_token)
    if row is None:
        raise PasskeyError("登録の有効期限が切れました。もう一度「パスキーを追加」からやり直してください。")
    try:
        parsed = parse_registration_credential_json(json.dumps(credential))
        verified = verify_registration_response(
            credential=parsed,
            expected_challenge=b64url_decode(row["challenge"]),
            expected_rp_id=settings.passkey_rp_id,
            expected_origin=list(settings.passkey_origins),
            require_user_presence=True,
            require_user_verification=True,
        )
    except Exception as e:  # 応答の形の誤り・署名や origin の不一致など(詳しい理由はログにだけ出す)
        log.warning("passkey registration rejected for user %s: %r", user["id"], str(e))
        raise PasskeyError("パスキーを確かめられませんでした。もう一度お試しください。") from None
    if len(verified.credential_id) > CREDENTIAL_ID_MAX:
        log.warning("passkey registration rejected for user %s: credential id too long", user["id"])
        raise PasskeyError("パスキーを確かめられませんでした。もう一度お試しください。")
    transports = [t.value if hasattr(t, "value") else str(t) for t in (parsed.response.transports or [])]
    cred_id = b64url(verified.credential_id)
    with db.connect() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        n = conn.execute("SELECT COUNT(*) FROM passkeys WHERE user_id = ?", (user["id"],)).fetchone()[0]
        if n >= MAX_PER_USER:
            raise PasskeyError(f"パスキーは 1 人 {MAX_PER_USER} 個までです。使っていないものを削除してください。")
        if conn.execute("SELECT 1 FROM passkeys WHERE credential_id = ?", (cred_id,)).fetchone():
            raise PasskeyError("このパスキーはすでに登録されています。")
        cur = conn.execute(
            "INSERT INTO passkeys(user_id, credential_id, public_key, sign_count, rp_id, name, transports, aaguid, "
            "multi_device, backed_up, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (user["id"], cred_id, verified.credential_public_key, verified.sign_count, settings.passkey_rp_id,
             row["name"] or "パスキー", json.dumps(transports[:10]), str(verified.aaguid or "")[:64],
             1 if verified.credential_device_type == CredentialDeviceType.MULTI_DEVICE else 0,
             1 if verified.credential_backed_up else 0, now_iso()))
        return cur.lastrowid


# --- ログイン -------------------------------------------------------------------

def authentication_options(settings, next_url: str) -> tuple[str, str]:
    """ログインの options(JSON 文字列)と、Cookie に入れるトークン。

    allowCredentials は空(ブラウザがこのサイトのパスキーの一覧を出し、ユーザー名の入力は要らない)。
    """
    from webauthn import generate_authentication_options, options_to_json
    from webauthn.helpers.structs import UserVerificationRequirement

    token, challenge = new_login_challenge(next_url)
    options = generate_authentication_options(
        rp_id=settings.passkey_rp_id,
        challenge=challenge,
        timeout=TIMEOUT_MS,
        allow_credentials=[],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    return options_to_json(options), token


LOGIN_FAILED_MSG = "パスキーでログインできませんでした。登録したパスキーを選んで、もう一度お試しください。"


EXPIRED_LOGIN_MSG = "ログインの有効期限が切れました。もう一度「パスキーでログイン」を押してください。"


def finish_login(db: Database, settings, token: str | None, credential: dict):
    """ログインの応答を確かめる。(利用者の行, 戻り先) を返す。失敗は PasskeyError。"""
    from webauthn import verify_authentication_response
    from webauthn.helpers import parse_authentication_credential_json

    row = read_login_challenge(token)
    if row is None:
        raise PasskeyError(EXPIRED_LOGIN_MSG)
    next_url = row["next"]
    try:
        parsed = parse_authentication_credential_json(json.dumps(credential))
    except Exception as e:
        log.warning("passkey login: malformed credential: %r", str(e))
        raise PasskeyError(LOGIN_FAILED_MSG) from None
    if not parsed.raw_id or len(parsed.raw_id) > CREDENTIAL_ID_MAX:
        raise PasskeyError(LOGIN_FAILED_MSG)
    cred_id = b64url(parsed.raw_id)
    pk = db.one("SELECT * FROM passkeys WHERE credential_id = ?", (cred_id,))
    if pk is None:
        # 削除したパスキーや、別のサーバーのパスキー
        log.warning("passkey login: unknown credential")
        raise PasskeyError("このパスキーは登録されていないか、削除されています。")
    if pk["rp_id"] != settings.passkey_rp_id:
        log.warning("passkey login: credential %s was registered for another RP ID", pk["id"])
        raise PasskeyError("このパスキーは別のアドレスで登録したものなので使えません。")
    user = db.one("SELECT * FROM users WHERE id = ?", (pk["user_id"],))
    if user is None or not user["is_active"]:
        raise PasskeyError(LOGIN_FAILED_MSG)
    # ユーザー名を入力しないログインなので、応答の userHandle がこのパスキーの持ち主と一致することを確かめる
    handle = parsed.response.user_handle
    if not handle or not user["passkey_handle"] or not hmac.compare_digest(
            bytes(handle), b64url_decode(user["passkey_handle"])):
        log.warning("passkey login: user handle mismatch for passkey %s", pk["id"])
        raise PasskeyError(LOGIN_FAILED_MSG)
    try:
        verified = verify_authentication_response(
            credential=parsed,
            expected_challenge=row["challenge"],
            expected_rp_id=settings.passkey_rp_id,
            expected_origin=list(settings.passkey_origins),
            credential_public_key=pk["public_key"],
            credential_current_sign_count=pk["sign_count"],
            require_user_verification=True,
        )
    except Exception as e:  # 署名・origin・チャレンジ・署名回数の不一致など
        log.warning("passkey login rejected for passkey %s: %r", pk["id"], str(e))
        raise PasskeyError(LOGIN_FAILED_MSG) from None
    # 同じ応答(同じチャレンジ)の 2 度目は断る。検証が通ってから記録するので、ログイン前の要求で DB は増えない
    if not mark_login_challenge_used(db, row):
        raise PasskeyError(EXPIRED_LOGIN_MSG)
    # 署名回数は、読んだときの値から変わっていないときだけ進める(同時のログインで巻き戻さない)
    changed = db.execute(
        "UPDATE passkeys SET sign_count = ?, last_used_at = ?, backed_up = ? WHERE id = ? AND sign_count = ?",
        (verified.new_sign_count, now_iso(), 1 if verified.credential_backed_up else 0, pk["id"], pk["sign_count"]))
    if changed != 1:
        log.warning("passkey login: sign count changed concurrently for passkey %s", pk["id"])
        raise PasskeyError(LOGIN_FAILED_MSG)
    return user, next_url
