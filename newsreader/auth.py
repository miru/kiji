"""パスワードハッシュ、セッション、CSRF。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import threading
from collections import deque
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from .db import Database, now_iso

_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32)
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N, _SCRYPT_R, _SCRYPT_P,
        base64.b64encode(salt).decode(), base64.b64encode(dk).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_b64, dk_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        dk = hashlib.scrypt(password.encode(), salt=salt, n=int(n), r=int(r), p=int(p), dklen=len(expected))
        return hmac.compare_digest(dk, expected)
    except Exception:
        return False


_dummy_hash: str | None = None


def verify_password_or_dummy(password: str, stored: str | None) -> bool:
    """stored が無い(存在しないユーザー)ときも同じだけ時間をかけて False を返す。

    応答時間の差からユーザー名の有無を推測されないようにする。
    """
    global _dummy_hash
    if stored is None:
        if _dummy_hash is None:
            _dummy_hash = hash_password(secrets.token_urlsafe(16))
        verify_password(password, _dummy_hash)
        return False
    return verify_password(password, stored)


def check_csrf_token(expected: str, sent: str | None) -> bool:
    """CSRF トークンを、比較にかかる時間で中身を推測されない方法で照合する。"""
    if not sent or not expected:
        return False
    return hmac.compare_digest(sent.encode(), expected.encode())


# --- 入力の長さの上限 -----------------------------------------------------------
#
# ログインの前でも誰でも送れる値を、そのまま DB(login_failures)や scrypt に渡さないための上限。
# これより長いユーザー名・パスワードは、確かめずに「違います」として扱う(記録もしない)。
# 新しく付けるパスワードも PASSWORD_MAX までにするので、正しいパスワードがこの上限で弾かれることはない。
LOGIN_USERNAME_MAX = 128
PASSWORD_MAX = 1024


def username_too_long(username: str | None) -> bool:
    return len(username or "") > LOGIN_USERNAME_MAX


def password_too_long(*passwords: str | None) -> bool:
    return any(len(p or "") > PASSWORD_MAX for p in passwords)


def validate_new_password(password: str) -> str | None:
    """問題があればエラーメッセージを返す。"""
    if len(password) < 10:
        return "パスワードは10文字以上にしてください。"
    if len(password) > PASSWORD_MAX:
        return f"パスワードは {PASSWORD_MAX} 文字以内にしてください。"
    return None


def create_session(db: Database, user_id: int, days: int) -> tuple[str, str]:
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    expires = (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0).isoformat()
    db.execute(
        "INSERT INTO sessions(token, user_id, csrf, created_at, expires_at) VALUES (?,?,?,?,?)",
        (_digest(token), user_id, csrf, now_iso(), expires),
    )
    return token, csrf


def _digest(token: str) -> str:
    # DB にはトークンそのものではなくハッシュを保存する
    return hashlib.sha256(token.encode()).hexdigest()


def load_session(db: Database, token: str | None):
    if not token:
        return None
    row = db.one(
        """SELECT s.csrf, s.expires_at, u.* FROM sessions s JOIN users u ON u.id = s.user_id
           WHERE s.token = ?""",
        (_digest(token),),
    )
    if row is None:
        return None
    if row["expires_at"] < now_iso() or not row["is_active"]:
        db.execute("DELETE FROM sessions WHERE token = ?", (_digest(token),))
        return None
    return row


def delete_session(db: Database, token: str | None) -> None:
    if token:
        db.execute("DELETE FROM sessions WHERE token = ?", (_digest(token),))


def delete_user_sessions(db: Database, user_id: int) -> None:
    db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def delete_other_sessions(db: Database, user_id: int, keep_token: str | None) -> None:
    """keep_token 以外の、その利用者のセッションをすべて消す(パスワード変更時に他の端末をログアウトさせる)。"""
    db.execute("DELETE FROM sessions WHERE user_id = ? AND token != ?", (user_id, _digest(keep_token or "")))


def rotate_session(db: Database, user_id: int, days: int, *, keep_csrf: str | None = None) -> tuple[str, str]:
    """その利用者の既存セッションをすべて消し、新しいセッショントークンを発行する。"""
    token = secrets.token_urlsafe(32)
    csrf = keep_csrf or secrets.token_urlsafe(24)
    expires = (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0).isoformat()
    with db.connect() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.execute(
            "INSERT INTO sessions(token, user_id, csrf, created_at, expires_at) VALUES (?,?,?,?,?)",
            (_digest(token), user_id, csrf, now_iso(), expires),
        )
    return token, csrf


# --- ログイン試行の制限 -------------------------------------------------------
#
# パスワード・2 段階目のコードを確かめる前に、begin_attempt() で「試す権利」を 1 回分予約する
# (BEGIN IMMEDIATE の中で数えるので、同時に送られても MAX_FAILURES 回を超えて確かめない)。
#   - 失敗: attempt_failed()。回数が MAX_FAILURES に達したらロックする。
#   - 途中の成功(2 段階認証の利用者のパスワード、設定画面での本人確認): attempt_succeeded() で予約を返す。
#   - ログインの完了: clear_failures() で記録を消す(ロックの段階も戻す)。
# ロックの時間は、続けてロックするたびに倍になる(LOCK_MINUTES から最大 MAX_LOCK_MINUTES)。
# 最後の失敗・ロックの終わりから LEVEL_RESET たつと、段階は最初に戻る。

MAX_FAILURES = 5
LOCK_MINUTES = 15
MAX_LOCK_MINUTES = 24 * 60
LEVEL_RESET = timedelta(days=1)


def _now() -> datetime:
    # テストで時刻を差し替えられるようにする
    return datetime.now(timezone.utc).replace(microsecond=0)


def _parse(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso)
    except ValueError:
        return None


def lock_minutes(level: int) -> int:
    """level 回目(0 から)のロックの長さ(分)。"""
    return min(LOCK_MINUTES * (2 ** min(max(level, 0), 16)), MAX_LOCK_MINUTES)


def _lock_end(row, now: datetime) -> datetime | None:
    """ロック中ならロックが解ける時刻、そうでなければ None。"""
    if row is None:
        return None
    until = _parse(row["locked_until"])
    if until is not None:
        return until if until > now else None
    # 確かめている途中の予約で MAX_FAILURES に達しているとき(と、以前の版の記録)はロック中として扱う
    if row["count"] >= MAX_FAILURES:
        last = _parse(row["last_at"])
        if last is not None and now - last < timedelta(minutes=LOCK_MINUTES):
            return last + timedelta(minutes=LOCK_MINUTES)
    return None


def _begin(conn) -> None:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def _fresh_level(row, now: datetime) -> int:
    """続けてのロックかどうか(最後の失敗・ロックの終わりから LEVEL_RESET 以内)で、ロックの段階を返す。"""
    level = row["lock_level"] or 0
    last = _parse(row["last_at"]) or now
    quiet = max(last, _parse(row["locked_until"]) or last)
    return 0 if now - quiet >= LEVEL_RESET else level


def _bump(conn, username: str, now: datetime, *, reserve: bool) -> bool:
    """失敗の回数を 1 増やす。reserve=True のとき、ロック中なら増やさずに False を返す。"""
    row = conn.execute("SELECT * FROM login_failures WHERE username = ?", (username,)).fetchone()
    if row is None:
        conn.execute("INSERT INTO login_failures(username, count, last_at, locked_until, lock_level) "
                     "VALUES (?,1,?,NULL,0)", (username, now.isoformat()))
        return True
    if reserve and _lock_end(row, now) is not None:
        return False
    last = _parse(row["last_at"])
    until = _parse(row["locked_until"])
    if until is not None and until > now:
        count, keep_until = row["count"] + 1, row["locked_until"]      # ロック中の失敗(reserve=False のときだけ)
    elif until is not None or last is None or now - last >= timedelta(minutes=LOCK_MINUTES):
        count, keep_until = 1, None                                    # ロックが解けた・時間がたった: 数え直し
    else:
        count, keep_until = row["count"] + 1, None
    conn.execute("UPDATE login_failures SET count = ?, last_at = ?, locked_until = ?, lock_level = ? "
                 "WHERE username = ?", (count, now.isoformat(), keep_until, _fresh_level(row, now), username))
    return True


def _lock_if_needed(conn, username: str, now: datetime) -> None:
    row = conn.execute("SELECT * FROM login_failures WHERE username = ?", (username,)).fetchone()
    if row is None or row["count"] < MAX_FAILURES:
        return
    until = _parse(row["locked_until"])
    if until is not None and until > now:
        return  # すでにロック中(同時に失敗した要求で段階を 2 つ進めない)
    level = row["lock_level"] or 0
    end = now + timedelta(minutes=lock_minutes(level))
    conn.execute("UPDATE login_failures SET locked_until = ?, lock_level = ? WHERE username = ?",
                 (end.isoformat(), level + 1, username))


def _note_user_failure(conn, username: str, now: datetime) -> None:
    # 次にログインしたときに知らせるため、利用者ごとの誤りの回数を数える(存在しない名前では何もしない)
    conn.execute("UPDATE users SET failed_logins = failed_logins + 1, failed_login_at = ? WHERE username = ?",
                 (now.isoformat(), username))


def begin_attempt(db: Database, username: str) -> bool:
    """パスワード・コードを確かめる前に呼ぶ。ロック中(または上限まで確かめている途中)なら False。

    True のときは、確かめた結果に応じて attempt_failed / attempt_succeeded / clear_failures のどれかを呼ぶ。
    """
    now = _now()
    with db.connect() as conn:
        _begin(conn)
        return _bump(conn, username, now, reserve=True)


def attempt_failed(db: Database, username: str) -> None:
    """begin_attempt で予約した試行が失敗した(回数は予約のときに数え済み)。上限に達したらロックする。"""
    now = _now()
    with db.connect() as conn:
        _begin(conn)
        _lock_if_needed(conn, username, now)
        _note_user_failure(conn, username, now)


def attempt_succeeded(db: Database, username: str) -> None:
    """begin_attempt で予約した試行が成功した(ログインの完了ではない)。予約した 1 回分を返す。"""
    db.execute("UPDATE login_failures SET count = count - 1 WHERE username = ? AND count > 0", (username,))


def record_failure(db: Database, username: str) -> None:
    """予約なしで失敗を 1 回数える(ロック中でも数える)。"""
    now = _now()
    with db.connect() as conn:
        _begin(conn)
        _bump(conn, username, now, reserve=False)
        _lock_if_needed(conn, username, now)
        _note_user_failure(conn, username, now)


def is_locked(db: Database, username: str) -> bool:
    row = db.one("SELECT * FROM login_failures WHERE username = ?", (username,))
    return _lock_end(row, _now()) is not None


def clear_failures(db: Database, username: str) -> None:
    db.execute("DELETE FROM login_failures WHERE username = ?", (username,))


def take_failure_notice(db: Database, user_id: int) -> None:
    """ログインが済んだときに呼ぶ。前回のログインからの誤りがあれば、一度だけ出すお知らせに移す。"""
    with db.connect() as conn:
        _begin(conn)
        row = conn.execute("SELECT failed_logins, failed_login_at FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None or not row["failed_logins"]:
            return
        notice = json.dumps({"count": row["failed_logins"], "last_at": row["failed_login_at"]})
        conn.execute("UPDATE users SET failed_logins = 0, failed_login_at = NULL, login_notice = ? WHERE id = ?",
                     (notice, user_id))


def pop_login_notice(db: Database, user) -> dict | None:
    """一度だけ出すお知らせを取り出す(取り出せた要求だけが表示する)。"""
    raw = user["login_notice"] if "login_notice" in user.keys() else None
    if not raw:
        return None
    if db.execute("UPDATE users SET login_notice = NULL WHERE id = ? AND login_notice = ?", (user["id"], raw)) != 1:
        return None
    try:
        data = json.loads(raw)
        return {"count": int(data["count"]), "last_at": str(data.get("last_at") or "")}
    except (ValueError, KeyError, TypeError):
        return None


def generate_temp_password() -> str:
    return secrets.token_urlsafe(9)


# --- クライアント(IP アドレス)ごとのログイン失敗の制限 ---------------------------
#
# 利用者ごとのロック(上)の手前に置く。同じ送信元からの失敗が IP_WINDOW の間に IP_MAX_FAILURES 回に
# 達したら、その送信元からのログインは(パスワードを確かめずに)断る。ログインの前に誰でも起こせる
# scrypt の計算と、名前を変えながらの総当たりを抑える。
#   - 記録はメモリ上だけ(プロセスごと。再起動で消える)。DB には書かない。
#   - 確かめる前に begin() で 1 回分を予約する(同時に送られても上限を超えて確かめない)。
#     パスワードが合ったら succeeded() で予約を返す。それ以外(誤り・ロック中・長すぎる入力)は失敗として残す。
#   - 成功しても、それまでの失敗は消さない(自分のアカウントでログインして回数を戻す、を防ぐ)。
# 送信元は uvicorn が決めた相手のアドレス(信用するプロキシ NEWS_FORWARDED_ALLOW_IPS からの
# X-Forwarded-For を反映したもの)。IPv6 は /64 でまとめる(1 台に割り当てられる範囲が広いため)。

IP_MAX_FAILURES = 30
IP_WINDOW = timedelta(minutes=10)
IP_MAX_CLIENTS = 10000


def client_key(host: str | None) -> str:
    """送信元のアドレスを、回数を数える単位にそろえる(IPv4 はそのまま、IPv6 は /64)。"""
    host = (host or "").strip()
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        # アドレスでない(UNIX ソケット経由で相手が分からない、など)。まとめて 1 つの送信元として数える
        return host[:64] or "-"
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((int(ip) >> 64 << 64, 64)))
    return str(ip)


class LoginThrottle:
    """送信元ごとの失敗の時刻を、新しいものから limit 件まで持つ(時間窓は window)。"""

    def __init__(self, limit: int = IP_MAX_FAILURES, window: timedelta = IP_WINDOW,
                 max_clients: int = IP_MAX_CLIENTS):
        self.limit, self.window, self.max_clients = limit, window, max_clients
        self._lock = threading.Lock()
        self._failures: dict[str, deque] = {}

    def _recent(self, key: str, now: datetime) -> deque | None:
        """時間窓から外れた記録を捨てて、残りを返す(残りが無ければ None)。_lock を持って呼ぶ。"""
        times = self._failures.get(key)
        if times is None:
            return None
        # 時計が戻った(未来の時刻の記録が残った)ときも、いつまでも残さない
        while times and not (now - self.window < times[0] <= now):
            times.popleft()
        if not times:
            del self._failures[key]
            return None
        return times

    def _prune(self, now: datetime) -> None:
        """送信元が増えすぎたら、時間窓から外れたものを捨て、それでも多ければ最後の失敗が古い順に捨てる。"""
        for key in list(self._failures):
            self._recent(key, now)
        over = len(self._failures) - self.max_clients + 1
        if over > 0:
            for key in sorted(self._failures, key=lambda k: self._failures[k][-1])[:over]:
                del self._failures[key]

    def begin(self, host: str | None) -> bool:
        """パスワードを確かめる前に呼ぶ。上限に達していれば False(確かめずに断る)。True なら 1 回分を予約済み。"""
        key, now = client_key(host), _now()
        with self._lock:
            times = self._recent(key, now)
            if times is not None and len(times) >= self.limit:
                return False
            if times is None:
                if len(self._failures) >= self.max_clients:
                    self._prune(now)
                times = self._failures[key] = deque(maxlen=self.limit)
            times.append(now)
            return True

    def succeeded(self, host: str | None) -> None:
        """begin() で予約した試行でパスワードが合った。予約した 1 回分を返す(それまでの失敗は残す)。"""
        key = client_key(host)
        with self._lock:
            times = self._failures.get(key)
            if times:
                times.pop()
                if not times:
                    del self._failures[key]

    def retry_after(self, host: str | None) -> int:
        """上限に達している送信元が、次に試せるまでの秒数(目安。達していなければ 0)。"""
        key, now = client_key(host), _now()
        with self._lock:
            times = self._recent(key, now)
            if times is None or len(times) < self.limit:
                return 0
            return max(1, int((times[0] + self.window - now).total_seconds()))


# --- 画面のお知らせ(?msg= / ?error=)の署名 ---------------------------------------
#
# 操作のあとのリダイレクト先に付けるお知らせは、URL のクエリで運ぶ。クエリは誰でも書けるので、
# サーバーが作ったお知らせだけを表示するために、ログイン中のセッション(その CSRF トークン)に結び付けた
# 署名(HMAC)を付け、表示するときに確かめる。署名が無い・合わないお知らせは黙って捨てる。
#   - 鍵はプロセスごとの乱数(パスキーのログインのチャレンジと同じ作り。再起動すると、古い URL のお知らせは出ない)。
#   - セッションに結び付けるので、攻撃者が自分のセッション用に作らせた署名付きの URL を、他人に踏ませても出ない。
#   - セッションの無い画面(ログイン画面)では、クエリからお知らせを出さない。

_FLASH_KEY = secrets.token_bytes(32)
FLASH_KINDS = ("msg", "error")
FLASH_SIG = "sig"


def _flash_sig(session_csrf: str, kind: str, text: str) -> str:
    data = b"\0".join((b"kiji-flash", kind.encode(), session_csrf.encode(), text.encode("utf-8", "surrogatepass")))
    mac = hmac.new(_FLASH_KEY, data, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


def flash_params(session_csrf: str, *, msg: str | None = None, error: str | None = None) -> dict[str, str]:
    """リダイレクト先のクエリに足す、お知らせ(msg か error のどちらか 1 つ)とその署名。お知らせが無ければ空。"""
    kind, text = ("msg", msg) if msg else ("error", error)
    if not text:
        return {}
    return {kind: text, FLASH_SIG: _flash_sig(session_csrf, kind, text)}


def flash_url(session_csrf: str, url: str, *, msg: str | None = None, error: str | None = None) -> str:
    """アプリの中のパス url に、署名付きのお知らせを足す(クエリの最後、#… の前。古いお知らせは外す)。"""
    parts = urlsplit(url)
    drop = (*FLASH_KINDS, FLASH_SIG)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in drop]
    query += list(flash_params(session_csrf, msg=msg, error=error).items())
    return urlunsplit(("", "", parts.path or "/", urlencode(query, quote_via=quote), parts.fragment))


def read_flash(session_csrf: str | None, query) -> dict[str, str]:
    """クエリ(request.query_params)から、このセッション用の署名が合うお知らせだけを取り出す。

    {"msg": …} か {"error": …}、無ければ(署名が無い・合わないときも){}。
    """
    sent = query.get(FLASH_SIG)
    if not sent or not session_csrf:
        return {}
    for kind in FLASH_KINDS:
        text = query.get(kind)
        if text and hmac.compare_digest(sent.encode("utf-8", "surrogatepass"),
                                        _flash_sig(session_csrf, kind, text).encode()):
            return {kind: text}
    return {}


# --- ユーザー名 -----------------------------------------------------------------

USERNAME_MAX = 40
_USERNAME_RE = re.compile(r"[A-Za-z0-9._-]+", re.ASCII)
USERNAME_RULE = f"ユーザー名は半角英数字と - _ . で {USERNAME_MAX} 文字以内にしてください。"


def validate_username(username: str) -> str | None:
    """新しく付けるユーザー名を確かめる。問題があれば利用者向けの説明を返す。

    既存の利用者(以前の版で作った日本語の名前など)のログインには使わない。
    """
    if not username or len(username) > USERNAME_MAX or not _USERNAME_RE.fullmatch(username):
        return USERNAME_RULE
    return None


# --- 古い記録の削除 -------------------------------------------------------------

def purge_expired(db: Database) -> dict:
    """期限切れのセッションと、ロックの判定に使わなくなったログイン失敗の記録を消す。"""
    # 失敗の回数は最後の失敗から LOCK_MINUTES 分で数え直しになり、ロックの段階も最後の失敗・ロックの終わりから
    # LEVEL_RESET で戻るので、それより古い行は不要
    day_ago = (_now() - LEVEL_RESET).isoformat()
    with db.connect() as conn:
        sessions = conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now_iso(),)).rowcount
        failures = conn.execute(
            "DELETE FROM login_failures WHERE last_at < ? AND (locked_until IS NULL OR locked_until < ?)",
            (day_ago, day_ago)).rowcount
        # --- twofa --- 期限切れの 2 段階目の確認待ち(作るときにも消しているので件数は記録しない)
        conn.execute("DELETE FROM login_challenges WHERE expires_at < ?", (now_iso(),))
        # --- passkey --- 期限切れのパスキーのチャレンジ
        conn.execute("DELETE FROM passkey_challenges WHERE expires_at < ?", (now_iso(),))
        conn.execute("DELETE FROM passkey_used_challenges WHERE expires_at < ?", (now_iso(),))
    return {"sessions": sessions, "login_failures": failures}
