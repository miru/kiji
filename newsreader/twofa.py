"""2 段階認証(TOTP、RFC 6238)とリカバリーコード、ログイン時の 2 段階目の確認。

- TOTP は SHA1・6 桁・30 秒(認証アプリの既定)。前後 1 ステップのずれを許し、最後に受け付けたステップ以前の
  コードは受け付けない(同じコードの再利用を防ぐ)。
- 秘密鍵はデータベースに保存する(バックアップにも入る)。環境変数 NEWS_SECRET_KEY があれば暗号化して保存する
  (HMAC-SHA256 を擬似乱数関数にしたカウンターモード+HMAC-SHA256 の改ざん検知。標準ライブラリだけで実装)。
- リカバリーコードは 10 個。ハッシュだけを保存し、1 回だけ使える。
- ログインの 2 段階目は、パスワードが合った後に作る 5 分間有効の「確認待ち」(トークンのハッシュを DB に保存し、
  トークン自体は HttpOnly の Cookie に入れる)。セッションは 2 段階目が済んでから作る。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
import struct
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from .db import Database, now_iso

log = logging.getLogger(__name__)

STEP = 30            # 秒
DIGITS = 6
WINDOW = 1           # 前後に許すステップ数
SECRET_BYTES = 20    # 160 bit(RFC 4226 の推奨)
ISSUER = "kiji"

RECOVERY_COUNT = 10
# 見間違えやすい文字(0 1 i l o)を除いた 31 文字。12 文字で約 59 bit
RECOVERY_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
RECOVERY_LEN = 12

CHALLENGE_SECONDS = 5 * 60
CHALLENGE_MAX_ATTEMPTS = 5
PENDING_MINUTES = 30   # 設定を始めてから、コードで確かめるまでの期限

CHALLENGE_COOKIE = "kiji_2fa"

# テストで時刻を差し替えられるようにする
_now = time.time


# --- TOTP(RFC 4226 / RFC 6238) ------------------------------------------------

def generate_secret() -> str:
    """Base32(パディングなし、大文字)の新しい秘密鍵。"""
    return base64.b32encode(secrets.token_bytes(SECRET_BYTES)).decode("ascii").rstrip("=")


def _b32decode(secret: str) -> bytes:
    s = secret.strip().replace(" ", "").upper()
    s += "=" * (-len(s) % 8)
    return base64.b32decode(s)


def hotp(key: bytes, counter: int, digits: int = DIGITS, digest=hashlib.sha1) -> str:
    mac = hmac.new(key, struct.pack(">Q", counter), digest).digest()
    offset = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def current_step(now: float | None = None) -> int:
    return int((_now() if now is None else now) // STEP)


def totp(secret: str, now: float | None = None, step: int | None = None) -> str:
    """秘密鍵(Base32)の、時刻 now(または指定したステップ)のコード。"""
    return hotp(_b32decode(secret), current_step(now) if step is None else step)


def match_totp(secret: str, code: str, last_step: int | None, now: float | None = None) -> int | None:
    """コードが合えば、そのステップを返す。last_step 以前のステップのコードは受け付けない(再利用の防止)。"""
    code = (code or "").strip().replace(" ", "")
    if len(code) != DIGITS or not code.isdigit():
        return None
    try:
        key = _b32decode(secret)
    except (ValueError, TypeError):
        return None
    t = current_step(now)
    found = None
    for step in range(t - WINDOW, t + WINDOW + 1):
        if last_step is not None and step <= last_step:
            continue
        # 一致しても途中で抜けない(どのステップで一致したかが処理時間から分からないように)
        if hmac.compare_digest(hotp(key, step), code) and found is None:
            found = step
    return found


def provisioning_uri(username: str, secret: str, issuer: str = ISSUER) -> str:
    label = quote(f"{issuer}:{username}", safe=":@")
    return (f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer, safe='')}"
            f"&algorithm=SHA1&digits={DIGITS}&period={STEP}")


def qr_svg(uri: str) -> str:
    """otpauth URI の QR コード(インライン SVG。外部への通信はしない)。

    暗い表示でも読み取れるよう、背景は白で塗る。
    """
    import segno
    qr = segno.make(uri, error="m", micro=False)
    return qr.svg_inline(scale=5, dark="#000", light="#fff", border=4, svgclass="totp-qr", lineclass=None,
                         omitsize=True)


def format_secret(secret: str) -> str:
    """手入力しやすいよう 4 文字ずつに区切る。"""
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))


# --- 秘密鍵の保存(NEWS_SECRET_KEY があれば暗号化) ----------------------------

class SecretUnavailable(Exception):
    """暗号化した秘密鍵を復号できない(NEWS_SECRET_KEY が無い・変わった・データが壊れた)。"""


_ENC1_PREFIX = "enc1:"
_ENC2_PREFIX = "enc2:"
_ENC_PREFIX = _ENC2_PREFIX


def _keys() -> tuple[bytes, bytes] | None:
    raw = os.environ.get("NEWS_SECRET_KEY", "").strip()
    if not raw:
        return None
    k = raw.encode()
    return (hmac.new(k, b"kiji-totp-enc-v1", hashlib.sha256).digest(),
            hmac.new(k, b"kiji-totp-mac-v1", hashlib.sha256).digest())


def _aesgcm_key() -> bytes | None:
    raw = os.environ.get("NEWS_SECRET_KEY", "").strip()
    if not raw:
        return None
    return hmac.new(raw.encode(), b"kiji-totp-aesgcm-v2", hashlib.sha256).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = b""
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + struct.pack(">I", counter), hashlib.sha256).digest()
        counter += 1
    return out[:length]


def _aad(user_id: int) -> bytes:
    return f"kiji-totp|{int(user_id)}|".encode()


def _seal_v1(secret: str, user_id: int) -> str:
    keys = _keys()
    if keys is None:
        return secret
    enc_key, mac_key = keys
    nonce = secrets.token_bytes(16)
    pt = secret.encode("ascii")
    ct = bytes(a ^ b for a, b in zip(pt, _keystream(enc_key, nonce, len(pt))))
    tag = hmac.new(mac_key, _aad(user_id) + nonce + ct, hashlib.sha256).digest()
    return _ENC1_PREFIX + base64.b64encode(nonce + ct + tag).decode("ascii")


def seal(secret: str, user_id: int) -> str:
    """保存する形にする。NEWS_SECRET_KEY があれば AES-256-GCM(enc2:) で暗号化する。無ければ平文。"""
    key = _aesgcm_key()
    if key is None:
        return secret
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(nonce, secret.encode("ascii"), _aad(user_id))
    return _ENC2_PREFIX + base64.b64encode(nonce + ct).decode("ascii")


def unseal(stored: str, user_id: int) -> str:
    if stored.startswith(_ENC2_PREFIX):
        key = _aesgcm_key()
        if key is None:
            raise SecretUnavailable("NEWS_SECRET_KEY が設定されていません")
        try:
            blob = base64.b64decode(stored[len(_ENC2_PREFIX):], validate=True)
        except (ValueError, TypeError):
            raise SecretUnavailable("形式が不正です") from None
        if len(blob) < 12 + 1 + 16:
            raise SecretUnavailable("形式が不正です")
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        try:
            return AESGCM(key).decrypt(blob[:12], blob[12:], _aad(user_id)).decode("ascii")
        except (InvalidTag, ValueError, UnicodeDecodeError):
            raise SecretUnavailable("NEWS_SECRET_KEY が違うか、データが壊れています") from None
    if stored.startswith(_ENC1_PREFIX):
        keys = _keys()
        if keys is None:
            raise SecretUnavailable("NEWS_SECRET_KEY が設定されていません")
        enc_key, mac_key = keys
        try:
            blob = base64.b64decode(stored[len(_ENC1_PREFIX):], validate=True)
        except (ValueError, TypeError):
            raise SecretUnavailable("形式が不正です") from None
        if len(blob) < 16 + 1 + 32:
            raise SecretUnavailable("形式が不正です")
        nonce, ct, tag = blob[:16], blob[16:-32], blob[-32:]
        expected = hmac.new(mac_key, _aad(user_id) + nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            raise SecretUnavailable("NEWS_SECRET_KEY が違うか、データが壊れています")
        return bytes(a ^ b for a, b in zip(ct, _keystream(enc_key, nonce, len(ct)))).decode("ascii")
    return stored


def is_sealed(stored: str | None) -> bool:
    return bool(stored) and stored.startswith((_ENC2_PREFIX, _ENC1_PREFIX))


# --- リカバリーコード -----------------------------------------------------------

def generate_recovery_codes(n: int = RECOVERY_COUNT) -> list[str]:
    codes: set[str] = set()
    while len(codes) < n:
        raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(RECOVERY_LEN))
        codes.add(f"{raw[:4]}-{raw[4:8]}-{raw[8:]}")
    return sorted(codes)


def normalize_recovery(code: str) -> str:
    return "".join(ch for ch in (code or "").strip().lower() if ch not in " -\t")


def _recovery_hash(user_id: int, code: str) -> str:
    # 約 59 bit のランダムな値なので、ソルト代わりに利用者 ID を混ぜた SHA-256 で十分
    return hashlib.sha256(f"kiji-recovery|{int(user_id)}|{normalize_recovery(code)}".encode()).hexdigest()


def replace_recovery_codes(db: Database, user_id: int) -> list[str]:
    """リカバリーコードを作り直す(以前のものは使えなくなる)。平文はこの戻り値でだけ返す。"""
    codes = generate_recovery_codes()
    ts = now_iso()
    with db.connect() as conn:
        conn.execute("DELETE FROM totp_recovery_codes WHERE user_id = ?", (user_id,))
        conn.executemany(
            "INSERT INTO totp_recovery_codes(user_id, code_hash, created_at) VALUES (?,?,?)",
            [(user_id, _recovery_hash(user_id, c), ts) for c in codes])
    return codes


def use_recovery_code(db: Database, user_id: int, code: str) -> bool:
    """未使用のリカバリーコードなら使用済みにして True。同時に 2 回使われても 1 回しか通らない。"""
    norm = normalize_recovery(code)
    if len(norm) != RECOVERY_LEN or any(ch not in RECOVERY_ALPHABET for ch in norm):
        return False
    return db.execute(
        "UPDATE totp_recovery_codes SET used_at = ? WHERE user_id = ? AND code_hash = ? AND used_at IS NULL",
        (now_iso(), user_id, _recovery_hash(user_id, norm))) == 1


def remaining_recovery_codes(db: Database, user_id: int) -> int:
    return db.one("SELECT COUNT(*) AS n FROM totp_recovery_codes WHERE user_id = ? AND used_at IS NULL",
                  (user_id,))["n"]


# --- 有効化・無効化 -------------------------------------------------------------

def is_enabled(user) -> bool:
    return bool(user["totp_enabled"]) and bool(user["totp_secret"])


def _row(db: Database, user_id: int):
    return db.one("SELECT id, username, totp_enabled, totp_secret, totp_last_step, totp_pending_secret, "
                  "totp_pending_at, totp_pending_session FROM users WHERE id = ?", (user_id,))


# 確認待ちの秘密鍵を、どのセッションからでも扱う(CLI・内部用)。画面からは必ずセッションのトークンを渡す
ANY_SESSION = object()


def _session_matches(row, session_token) -> bool:
    """確認待ちの秘密鍵が、そのセッションで始めたものか。"""
    if session_token is ANY_SESSION:
        return True
    bound = row["totp_pending_session"]
    if not bound or not isinstance(session_token, str) or not session_token:
        return False
    return hmac.compare_digest(bound, _digest(session_token))


def start_enrollment(db: Database, user_id: int, session_token=ANY_SESSION) -> str:
    """設定を始める: 新しい秘密鍵を「確認待ち」として保存し、平文を返す。

    session_token(設定を始めたセッションの Cookie の値)を渡すと、そのハッシュを一緒に保存し、
    確認待ちの秘密鍵の表示と有効化をそのセッションだけに限る(盗まれた別のセッションからは扱えない)。
    """
    secret = generate_secret()
    bound = _digest(session_token) if isinstance(session_token, str) and session_token else None
    db.execute("UPDATE users SET totp_pending_secret = ?, totp_pending_at = ?, totp_pending_session = ? WHERE id = ?",
               (seal(secret, user_id), now_iso(), bound, user_id))
    return secret


def _pending_expired(at: str | None) -> bool:
    if not at:
        return True
    try:
        t = datetime.fromisoformat(at)
    except ValueError:
        return True
    return datetime.now(timezone.utc) - t > timedelta(minutes=PENDING_MINUTES)


def pending_secret(db: Database, user_id: int, session_token=ANY_SESSION) -> str | None:
    row = _row(db, user_id)
    if row is None or not row["totp_pending_secret"] or _pending_expired(row["totp_pending_at"]):
        return None
    if not _session_matches(row, session_token):
        return None
    try:
        return unseal(row["totp_pending_secret"], user_id)
    except SecretUnavailable:
        return None


def pending_elsewhere(db: Database, user_id: int, session_token) -> bool:
    """別のセッションで始めた、期限内の確認待ちがあるか(画面の案内用)。"""
    row = _row(db, user_id)
    return bool(row and row["totp_pending_secret"] and not _pending_expired(row["totp_pending_at"])
                and not _session_matches(row, session_token))


def cancel_enrollment(db: Database, user_id: int) -> None:
    db.execute("UPDATE users SET totp_pending_secret = NULL, totp_pending_at = NULL, totp_pending_session = NULL "
               "WHERE id = ?", (user_id,))


def confirm_enrollment(db: Database, user_id: int, code: str, session_token=ANY_SESSION) -> list[str] | None:
    """確認待ちの秘密鍵でコードが合えば有効にし、リカバリーコード(平文)を返す。

    session_token を渡したときは、そのセッションで始めた確認待ちだけを有効にする。
    """
    row = _row(db, user_id)
    if row is None or row["totp_enabled"] or not row["totp_pending_secret"] or _pending_expired(row["totp_pending_at"]):
        return None
    if not _session_matches(row, session_token):
        return None
    try:
        secret = unseal(row["totp_pending_secret"], user_id)
    except SecretUnavailable:
        return None
    step = match_totp(secret, code, None)
    if step is None:
        return None
    # 確かめた秘密鍵と同じもの(途中で作り直されていない)で、まだ有効になっていないときだけ有効にする
    changed = db.execute(
        """UPDATE users SET totp_secret = totp_pending_secret, totp_enabled = 1, totp_last_step = ?,
                  totp_enabled_at = ?, totp_pending_secret = NULL, totp_pending_at = NULL, totp_pending_session = NULL
           WHERE id = ? AND totp_enabled = 0 AND totp_pending_secret = ?""",
        (step, now_iso(), user_id, row["totp_pending_secret"]))
    if changed != 1:
        return None
    return replace_recovery_codes(db, user_id)


def disable(db: Database, user_id: int) -> None:
    """2 段階認証を解除する(秘密鍵・リカバリーコード・確認待ちのログインを消す)。"""
    with db.connect() as conn:
        conn.execute(
            """UPDATE users SET totp_enabled = 0, totp_secret = NULL, totp_last_step = NULL, totp_enabled_at = NULL,
                      totp_pending_secret = NULL, totp_pending_at = NULL, totp_pending_session = NULL
               WHERE id = ?""", (user_id,))
        conn.execute("DELETE FROM totp_recovery_codes WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM login_challenges WHERE user_id = ?", (user_id,))


def verify_totp_for_user(db: Database, user_id: int, code: str) -> bool:
    """有効な利用者の TOTP を確かめる。受け付けたステップを記録し、同じコードは 2 度通さない。"""
    row = _row(db, user_id)
    if row is None or not is_enabled(row):
        return False
    try:
        secret = unseal(row["totp_secret"], user_id)
    except SecretUnavailable as e:
        log.warning("2FA secret for user id %s is unavailable: %s", user_id, e)
        return False
    step = match_totp(secret, code, row["totp_last_step"])
    if step is None:
        return False
    # 同時に同じコードが送られても 1 回しか通らないよう、条件付きで更新する
    if db.execute("UPDATE users SET totp_last_step = ? WHERE id = ? AND (totp_last_step IS NULL OR totp_last_step < ?)",
                  (step, user_id, step)) != 1:
        return False
    if not row["totp_secret"].startswith(_ENC2_PREFIX) and _aesgcm_key() is not None:
        # NEWS_SECRET_KEY を後から設定したとき、または旧 enc1: 形式は使ったときに enc2:(AES-GCM) へ更新する
        db.execute("UPDATE users SET totp_secret = ? WHERE id = ? AND totp_secret = ?",
                   (seal(secret, user_id), user_id, row["totp_secret"]))
    return True


def verify_second_factor(db: Database, user_id: int, code: str) -> str | None:
    """認証アプリのコード(6 桁)またはリカバリーコード。通れば "totp" / "recovery"、通らなければ None。"""
    code = (code or "").strip()
    if not code or len(code) > 64:
        return None
    compact = code.replace(" ", "")
    if len(compact) == DIGITS and compact.isdigit():
        return "totp" if verify_totp_for_user(db, user_id, compact) else None
    row = _row(db, user_id)
    if row is None or not is_enabled(row):
        return None
    return "recovery" if use_recovery_code(db, user_id, code) else None


# --- ログインの 2 段階目(確認待ち) --------------------------------------------

def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_challenge(db: Database, user_id: int, next_url: str) -> tuple[str, str]:
    """確認待ちを作る。(Cookie に入れるトークン, フォームの CSRF トークン) を返す。

    利用者ごとに確認待ちは 1 つだけ(新しく作るとその利用者の以前の確認待ちは消える)。
    確認待ちをたくさん作って、確認待ちごとの試行回数の上限を何倍にも使うことはできない。
    """
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with db.connect() as conn:
        conn.execute("DELETE FROM login_challenges WHERE expires_at < ? OR user_id = ?", (now.isoformat(), user_id))
        conn.execute(
            "INSERT INTO login_challenges(token, user_id, csrf, next, attempts, created_at, expires_at) "
            "VALUES (?,?,?,?,0,?,?)",
            (_digest(token), user_id, csrf, next_url, now.isoformat(),
             (now + timedelta(seconds=CHALLENGE_SECONDS)).isoformat()))
    return token, csrf


def load_challenge(db: Database, token: str | None):
    """有効な確認待ち(期限内・試行回数が上限未満)。無ければ None。"""
    if not token or len(token) > 200:
        return None
    row = db.one(
        """SELECT c.*, u.username, u.is_active FROM login_challenges c JOIN users u ON u.id = c.user_id
           WHERE c.token = ?""", (_digest(token),))
    if row is None:
        return None
    if row["expires_at"] < now_iso() or row["attempts"] >= CHALLENGE_MAX_ATTEMPTS:
        delete_challenge(db, token)
        return None
    return row


def consume_attempt(db: Database, token: str) -> int | None:
    """コードを確かめる前に試行回数を 1 増やし(予約)、増やした後の回数を返す。上限に達していれば None。

    1 つの UPDATE … RETURNING で増やして読むので、同時に送られても上限を超えて確かめない。
    """
    with db.connect() as conn:
        row = conn.execute(
            "UPDATE login_challenges SET attempts = attempts + 1 WHERE token = ? AND attempts < ? AND expires_at >= ? "
            "RETURNING attempts",
            (_digest(token), CHALLENGE_MAX_ATTEMPTS, now_iso())).fetchall()
        return row[0][0] if row else None


def finish_challenge(db: Database, token: str) -> bool:
    """確認待ちを消す。消せたとき(= この要求が最初に通ったとき)だけ True。"""
    return db.execute("DELETE FROM login_challenges WHERE token = ?", (_digest(token),)) == 1


def delete_challenge(db: Database, token: str | None) -> None:
    if token:
        db.execute("DELETE FROM login_challenges WHERE token = ?", (_digest(token),))


def delete_user_challenges(db: Database, user_id: int) -> None:
    db.execute("DELETE FROM login_challenges WHERE user_id = ?", (user_id,))


def reset_for_user(db: Database, user_id: int) -> None:
    """管理者による解除: 2 段階認証を外し、その利用者のログイン状態もすべて解除する。"""
    disable(db, user_id)
    db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
