"""2 段階認証(TOTP)とリカバリーコード、ログインの 2 段階目、管理者による解除の試験。"""
from __future__ import annotations

import hashlib
import re

import pytest
from fastapi.testclient import TestClient

from newsreader import __main__ as cli
from newsreader import auth, twofa
from newsreader.app import create_app

from .conftest import make_user

PW = "correct-horse-1"
T0 = 1_800_000_000.0  # 試験の基準時刻(ステップの境目から離れた値)


# --- TOTP の計算 ----------------------------------------------------------------

RFC_KEY = b"12345678901234567890"


@pytest.mark.parametrize("counter, code", list(enumerate(
    ["755224", "287082", "359152", "969429", "338314", "254676", "287922", "162583", "399871", "520489"])))
def test_hotp_rfc4226_vectors(counter, code):
    assert twofa.hotp(RFC_KEY, counter) == code


@pytest.mark.parametrize("t, code", [
    (59, "94287082"), (1111111109, "07081804"), (1111111111, "14050471"),
    (1234567890, "89005924"), (2000000000, "69279037"), (20000000000, "65353130"),
])
def test_totp_rfc6238_sha1_vectors(t, code):
    assert twofa.hotp(RFC_KEY, t // 30, digits=8) == code


def test_totp_from_base32_secret_matches_raw_key():
    import base64
    secret = base64.b32encode(RFC_KEY).decode().rstrip("=")
    assert twofa.totp(secret, now=59) == "287082"  # 8 桁の 94287082 の下 6 桁
    assert twofa.totp(secret.lower(), now=59) == "287082"


def test_match_totp_window_and_replay():
    s = twofa.generate_secret()
    assert len(s) == 32 and re.fullmatch(r"[A-Z2-7]+", s)
    t = twofa.current_step(T0)
    assert twofa.match_totp(s, twofa.totp(s, step=t), None, now=T0) == t
    assert twofa.match_totp(s, twofa.totp(s, step=t - 1), None, now=T0) == t - 1
    assert twofa.match_totp(s, twofa.totp(s, step=t + 1), None, now=T0) == t + 1
    for far in (t - 2, t + 2, t - 100):
        code = twofa.totp(s, step=far)
        if code not in {twofa.totp(s, step=x) for x in (t - 1, t, t + 1)}:
            assert twofa.match_totp(s, code, None, now=T0) is None
    # 最後に受け付けたステップと、それ以前のコードは通さない
    assert twofa.match_totp(s, twofa.totp(s, step=t), t, now=T0) is None
    assert twofa.match_totp(s, twofa.totp(s, step=t - 1), t, now=T0) is None
    assert twofa.match_totp(s, twofa.totp(s, step=t + 1), t, now=T0) == t + 1
    for bad in ("", "12345", "1234567", "abcdef", None):
        assert twofa.match_totp(s, bad, None, now=T0) is None
    # 空白を含めて入力しても受け付ける
    code = twofa.totp(s, step=t)
    assert twofa.match_totp(s, code[:3] + " " + code[3:], None, now=T0) == t


def test_provisioning_uri_and_qr_are_self_contained():
    uri = twofa.provisioning_uri("ta ro", "JBSWY3DPEHPK3PXP")
    assert uri.startswith("otpauth://totp/kiji:ta%20ro?secret=JBSWY3DPEHPK3PXP&issuer=kiji")
    assert "digits=6" in uri and "period=30" in uri and "algorithm=SHA1" in uri
    svg = twofa.qr_svg(uri)
    assert svg.startswith("<svg") and "</svg>" in svg
    # 外部の参照・スクリプト・style 属性(CSP で止まる)を含まない
    assert "http" not in svg and "<script" not in svg and "style=" not in svg


# --- 秘密鍵の保存 ---------------------------------------------------------------

def test_seal_is_plain_without_key(monkeypatch):
    monkeypatch.delenv("NEWS_SECRET_KEY", raising=False)
    assert twofa.seal("ABC", 1) == "ABC"
    assert twofa.unseal("ABC", 1) == "ABC"


def test_seal_roundtrip_and_tamper_detection(monkeypatch):
    monkeypatch.setenv("NEWS_SECRET_KEY", "k" * 32)
    secret = twofa.generate_secret()
    sealed = twofa.seal(secret, 7)
    assert sealed.startswith("enc2:") and secret not in sealed
    assert twofa.seal(secret, 7) != sealed  # 毎回ちがう nonce
    assert twofa.unseal(sealed, 7) == secret
    with pytest.raises(twofa.SecretUnavailable):
        twofa.unseal(sealed, 8)  # 別の利用者の行に移しても使えない
    import base64
    blob = bytearray(base64.b64decode(sealed[5:]))
    blob[20] ^= 1
    with pytest.raises(twofa.SecretUnavailable):
        twofa.unseal("enc2:" + base64.b64encode(bytes(blob)).decode(), 7)
    with pytest.raises(twofa.SecretUnavailable):
        twofa.unseal("enc2:!!!", 7)
    # 旧 enc1: 形式との後方互換・改ざん検知
    legacy = twofa._seal_v1(secret, 7)
    assert legacy.startswith("enc1:") and twofa.unseal(legacy, 7) == secret
    lblob = bytearray(base64.b64decode(legacy[5:]))
    lblob[20] ^= 1
    with pytest.raises(twofa.SecretUnavailable):
        twofa.unseal("enc1:" + base64.b64encode(bytes(lblob)).decode(), 7)
    with pytest.raises(twofa.SecretUnavailable):
        twofa.unseal("enc1:!!!", 7)
    monkeypatch.setenv("NEWS_SECRET_KEY", "x" * 32)
    with pytest.raises(twofa.SecretUnavailable):
        twofa.unseal(sealed, 7)
    monkeypatch.delenv("NEWS_SECRET_KEY")
    with pytest.raises(twofa.SecretUnavailable):
        twofa.unseal(sealed, 7)


# --- リカバリーコード -----------------------------------------------------------

def test_recovery_codes_are_hashed_and_single_use(db):
    uid = make_user(db)
    codes = twofa.replace_recovery_codes(db, uid)
    assert len(codes) == 10 and len(set(codes)) == 10
    assert all(re.fullmatch(r"[2-9a-hjkmnp-z]{4}-[2-9a-hjkmnp-z]{4}-[2-9a-hjkmnp-z]{4}", c) for c in codes)
    stored = [r["code_hash"] for r in db.query("SELECT code_hash FROM totp_recovery_codes WHERE user_id = ?", (uid,))]
    assert len(stored) == 10
    for c in codes:  # 平文は保存しない
        assert all(c not in h and c.replace("-", "") not in h for h in stored)
    assert twofa.use_recovery_code(db, uid, codes[0].upper().replace("-", " "))  # 大文字・空白区切りでもよい
    assert not twofa.use_recovery_code(db, uid, codes[0])  # 2 回目は通らない
    assert twofa.remaining_recovery_codes(db, uid) == 9
    other = make_user(db, "other", admin=False)
    assert not twofa.use_recovery_code(db, other, codes[1])  # 他人のコードは使えない
    assert not twofa.use_recovery_code(db, uid, "0000-0000-0000")
    assert not twofa.use_recovery_code(db, uid, "")
    new = twofa.replace_recovery_codes(db, uid)
    assert not twofa.use_recovery_code(db, uid, codes[1])  # 作り直すと以前のコードは使えない
    assert twofa.use_recovery_code(db, uid, new[0])


# --- 画面の流れ -----------------------------------------------------------------

@pytest.fixture
def clock(monkeypatch):
    class Clock:
        t = T0

        def advance(self, steps=1):
            self.t += 30 * steps

    c = Clock()
    monkeypatch.setattr(twofa, "_now", lambda: c.t)
    return c


@pytest.fixture
def app_client(settings, db):
    return TestClient(create_app(settings, db))


def _csrf(client) -> str:
    return re.search(r'name="csrf-token" content="([^"]+)"', client.get("/settings").text).group(1)


def _password_login(client, username="sato", password=PW, next_url="/"):
    return client.post("/login", data={"username": username, "password": password, "next": next_url},
                       follow_redirects=False)


def _login_plain(client, username="sato"):
    r = _password_login(client, username)
    assert r.status_code == 303 and r.headers["location"] == "/"
    return _csrf(client)


def _challenge_csrf(client) -> str:
    r = client.get("/login/2fa")
    assert r.status_code == 200, r.text
    return re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)


def _enable(client, db, uid) -> tuple[str, list[str]]:
    """設定画面から 2 段階認証を有効にする。(秘密鍵, リカバリーコード) を返す。"""
    csrf = _csrf(client)
    r = client.post("/settings/2fa/setup", data={"password": PW, "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303
    page = client.get("/settings/2fa")
    assert page.headers["cache-control"] == "no-store"
    assert "<svg" in page.text and "twofa-key" in page.text
    secret = twofa.pending_secret(db, uid)
    assert twofa.format_secret(secret) in page.text
    r = client.post("/settings/2fa/enable", data={"code": twofa.totp(secret), "csrf": csrf})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    codes = re.findall(r"<li><code>([^<]+)</code></li>", r.text)
    assert len(codes) == 10
    return secret, codes


def _enabled_user(app_client, db, clock):
    uid = make_user(db)
    _login_plain(app_client)
    secret, codes = _enable(app_client, db, uid)
    app_client.cookies.clear()
    clock.advance()  # 有効にしたときのコードとは別のステップにする
    return uid, secret, codes


def test_enable_flow_requires_password_and_code(app_client, db, clock):
    uid = make_user(db)
    csrf = _login_plain(app_client)
    r = app_client.post("/settings/2fa/setup", data={"password": "wrong-password", "csrf": csrf}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert twofa.pending_secret(db, uid) is None
    assert db.one("SELECT count FROM login_failures WHERE username = 'sato'")["count"] == 1
    app_client.post("/settings/2fa/setup", data={"password": PW, "csrf": csrf})
    secret = twofa.pending_secret(db, uid)
    assert secret
    wrong = "000000" if twofa.totp(secret) != "000000" else "111111"
    r = app_client.post("/settings/2fa/enable", data={"code": wrong, "csrf": csrf}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert not db.one("SELECT totp_enabled FROM users WHERE id = ?", (uid,))["totp_enabled"]
    r = app_client.post("/settings/2fa/enable", data={"code": twofa.totp(secret), "csrf": csrf})
    assert r.status_code == 200 and "リカバリーコード" in r.text
    row = db.one("SELECT * FROM users WHERE id = ?", (uid,))
    assert row["totp_enabled"] == 1 and row["totp_secret"] == secret and row["totp_pending_secret"] is None
    assert twofa.remaining_recovery_codes(db, uid) == 10
    # 有効になった後の画面には秘密鍵もリカバリーコードも出さない
    page = app_client.get("/settings/2fa").text
    assert twofa.format_secret(secret) not in page and "<svg" not in page and "有効" in page
    assert 'href="/settings/2fa"' in app_client.get("/settings").text


def test_enable_logs_out_other_sessions(settings, db, clock):
    uid = make_user(db)
    other = TestClient(create_app(settings, db))
    _login_plain(other)
    c = TestClient(create_app(settings, db))
    _login_plain(c)
    _enable(c, db, uid)
    assert db.one("SELECT COUNT(*) AS n FROM sessions WHERE user_id = ?", (uid,))["n"] == 1
    assert other.get("/settings", follow_redirects=False).status_code == 303
    assert c.get("/settings", follow_redirects=False).status_code == 200


def test_pending_enrollment_expires(app_client, db, clock):
    uid = make_user(db)
    csrf = _login_plain(app_client)
    app_client.post("/settings/2fa/setup", data={"password": PW, "csrf": csrf})
    secret = twofa.pending_secret(db, uid)
    db.execute("UPDATE users SET totp_pending_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (uid,))
    r = app_client.post("/settings/2fa/enable", data={"code": twofa.totp(secret), "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert not db.one("SELECT totp_enabled FROM users WHERE id = ?", (uid,))["totp_enabled"]


def test_login_requires_second_factor_before_session(app_client, db, clock):
    uid, secret, _ = _enabled_user(app_client, db, clock)
    db.execute("DELETE FROM sessions")
    r = _password_login(app_client, next_url="/settings")
    assert r.status_code == 303 and r.headers["location"] == "/login/2fa"
    # まだセッションは作らない
    assert db.one("SELECT COUNT(*) AS n FROM sessions")["n"] == 0
    assert "kiji_session" not in app_client.cookies
    cookie = r.headers["set-cookie"]
    assert "kiji_2fa=" in cookie and "HttpOnly" in cookie and "samesite=strict" in cookie.lower()
    assert "Max-Age=300" in cookie
    # DB にはトークンのハッシュだけ
    token = app_client.cookies.get("kiji_2fa")
    row = db.one("SELECT * FROM login_challenges")
    assert row["token"] == hashlib.sha256(token.encode()).hexdigest() and row["user_id"] == uid
    # 2 段階目が済むまで、ログインが要る画面は開けない
    assert app_client.get("/settings", follow_redirects=False).headers["location"].startswith("/login")
    csrf = _challenge_csrf(app_client)
    r = app_client.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings"
    assert "kiji_session" in app_client.cookies
    assert db.one("SELECT COUNT(*) AS n FROM sessions")["n"] == 1
    assert db.one("SELECT COUNT(*) AS n FROM login_challenges")["n"] == 0
    assert app_client.get("/settings", follow_redirects=False).status_code == 200


def test_login_without_2fa_is_unchanged(app_client, db):
    make_user(db)
    r = _password_login(app_client)
    assert r.headers["location"] == "/" and "kiji_session" in app_client.cookies


def test_totp_replay_is_rejected(app_client, db, clock):
    _, secret, _ = _enabled_user(app_client, db, clock)
    code = twofa.totp(secret)
    _password_login(app_client)
    r = app_client.post("/login/2fa", data={"code": code, "csrf": _challenge_csrf(app_client)}, follow_redirects=False)
    assert r.status_code == 303
    app_client.cookies.clear()
    # 同じ時間内に、同じコードでもう一度ログインはできない(盗み見たコードの再利用)
    _password_login(app_client)
    r = app_client.post("/login/2fa", data={"code": code, "csrf": _challenge_csrf(app_client)}, follow_redirects=False)
    assert r.status_code == 200 and "コードが違います" in r.text
    assert "kiji_session" not in app_client.cookies
    # 前のステップのコードも通らない
    prev = twofa.totp(secret, step=twofa.current_step() - 1)
    r = app_client.post("/login/2fa", data={"code": prev, "csrf": _challenge_csrf(app_client)}, follow_redirects=False)
    assert r.status_code == 200
    # 次のステップのコードは通る
    clock.advance()
    r = app_client.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": _challenge_csrf(app_client)},
                        follow_redirects=False)
    assert r.status_code == 303 and "kiji_session" in app_client.cookies


def test_recovery_code_login_is_single_use(app_client, db, clock):
    uid, _, codes = _enabled_user(app_client, db, clock)
    _password_login(app_client, next_url="/settings")
    r = app_client.post("/login/2fa", data={"code": codes[0], "csrf": _challenge_csrf(app_client)},
                        follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/settings?msg=")
    assert twofa.remaining_recovery_codes(db, uid) == 9
    app_client.cookies.clear()
    _password_login(app_client)
    r = app_client.post("/login/2fa", data={"code": codes[0], "csrf": _challenge_csrf(app_client)},
                        follow_redirects=False)
    assert r.status_code == 200 and "kiji_session" not in app_client.cookies


def test_challenge_expires(app_client, db, clock):
    _, secret, _ = _enabled_user(app_client, db, clock)
    _password_login(app_client)
    csrf = _challenge_csrf(app_client)
    db.execute("UPDATE login_challenges SET expires_at = '2020-01-01T00:00:00+00:00'")
    r = app_client.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 200 and "有効期限" in r.text
    assert "kiji_session" not in app_client.cookies
    assert app_client.get("/login/2fa", follow_redirects=False).headers["location"] == "/login"


def test_challenge_attempt_cap(app_client, db, clock):
    _, secret, _ = _enabled_user(app_client, db, clock)
    _password_login(app_client)
    csrf = _challenge_csrf(app_client)
    good = twofa.totp(secret)
    wrong = next(c for c in ("000000", "111111", "222222") if c not in
                 {twofa.totp(secret, step=s) for s in range(twofa.current_step() - 1, twofa.current_step() + 2)})
    for i in range(twofa.CHALLENGE_MAX_ATTEMPTS):
        db.execute("DELETE FROM login_failures")  # ロックとは別に、確認待ちごとの上限を確かめる
        r = app_client.post("/login/2fa", data={"code": wrong, "csrf": csrf}, follow_redirects=False)
        assert r.status_code == 200
    assert db.one("SELECT COUNT(*) AS n FROM login_challenges")["n"] == 0
    r = app_client.post("/login/2fa", data={"code": good, "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 200 and "kiji_session" not in app_client.cookies


def test_wrong_codes_lock_the_account(app_client, db, clock):
    _, secret, _ = _enabled_user(app_client, db, clock)
    db.execute("DELETE FROM sessions")
    wrong = "000000" if "000000" not in {twofa.totp(secret, step=s) for s in
                                         range(twofa.current_step() - 1, twofa.current_step() + 2)} else "111111"
    for _ in range(auth.MAX_FAILURES):
        if not app_client.cookies.get("kiji_2fa"):
            assert _password_login(app_client).headers["location"] == "/login/2fa"
        app_client.post("/login/2fa", data={"code": wrong, "csrf": _challenge_csrf(app_client)})
    assert auth.is_locked(db, "sato")
    # ロック中は、正しいパスワードでも 2 段階目に進めず、正しいコードでも入れない
    r = _password_login(app_client)
    assert r.status_code == 200 and "しばらく待って" in r.text
    assert db.one("SELECT COUNT(*) AS n FROM sessions")["n"] == 0
    # ロック前に作った確認待ちが残っていても、ロック中は正しいコードで入れない
    db.execute("DELETE FROM login_failures")
    _password_login(app_client)
    csrf = _challenge_csrf(app_client)
    for _ in range(auth.MAX_FAILURES):
        auth.record_failure(db, "sato")
    r = app_client.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 200 and "しばらく待って" in r.text
    assert db.one("SELECT COUNT(*) AS n FROM sessions")["n"] == 0


def test_password_success_does_not_reset_failures_for_2fa_users(app_client, db, clock):
    _, secret, _ = _enabled_user(app_client, db, clock)
    for _ in range(3):
        _password_login(app_client)
        app_client.post("/login/2fa", data={"code": "999999" if twofa.totp(secret) != "999999" else "888888",
                                            "csrf": _challenge_csrf(app_client)})
        app_client.cookies.clear()
    # パスワードが合っても、2 段階目が済むまでは失敗の回数を消さない(総当たりの抜け道を作らない)
    _password_login(app_client)
    assert db.one("SELECT count FROM login_failures WHERE username = 'sato'")["count"] == 3
    app_client.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": _challenge_csrf(app_client)})
    assert db.one("SELECT 1 FROM login_failures WHERE username = 'sato'") is None


def test_login_2fa_csrf(app_client, db, clock):
    _, secret, _ = _enabled_user(app_client, db, clock)
    _password_login(app_client)
    for data in ({"code": twofa.totp(secret)}, {"code": twofa.totp(secret), "csrf": "x" * 32}):
        r = app_client.post("/login/2fa", data=data, follow_redirects=False)
        assert r.status_code == 403
    assert db.one("SELECT attempts FROM login_challenges")["attempts"] == 0
    assert "kiji_session" not in app_client.cookies


def test_login_2fa_without_challenge(app_client, db, clock):
    _enabled_user(app_client, db, clock)
    r = app_client.post("/login/2fa", data={"code": "123456", "csrf": "x"}, follow_redirects=False)
    assert r.status_code == 200 and "kiji_session" not in app_client.cookies
    app_client.cookies.set("kiji_2fa", "forged-token")
    r = app_client.post("/login/2fa", data={"code": "123456", "csrf": "x"}, follow_redirects=False)
    assert r.status_code == 200 and "kiji_session" not in app_client.cookies


@pytest.mark.parametrize("next_url", ["//evil.example/", "https://evil.example/", "/\\evil.example"])
def test_login_2fa_next_is_not_an_open_redirect(app_client, db, clock, next_url):
    _, secret, _ = _enabled_user(app_client, db, clock)
    _password_login(app_client, next_url=next_url)
    r = app_client.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": _challenge_csrf(app_client)},
                        follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_deactivated_user_cannot_finish_challenge(app_client, db, clock):
    uid, secret, _ = _enabled_user(app_client, db, clock)
    _password_login(app_client)
    csrf = _challenge_csrf(app_client)
    db.execute("UPDATE users SET is_active = 0 WHERE id = ?", (uid,))
    r = app_client.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 200 and "kiji_session" not in app_client.cookies


def test_admin_password_reset_cancels_pending_challenges(settings, db, clock):
    admin_c = TestClient(create_app(settings, db))
    make_user(db, "admin1", admin=True)
    user_c = TestClient(create_app(settings, db))
    uid = make_user(db, "taro", admin=False)
    _login_plain(user_c, "taro")
    secret, _ = _enable(user_c, db, uid)
    user_c.cookies.clear()
    clock.advance()
    _password_login(user_c, "taro")
    csrf_ch = _challenge_csrf(user_c)
    acsrf = _login_plain(admin_c, "admin1")
    r = admin_c.post(f"/admin/users/{uid}/reset", data={"password": PW, "csrf": acsrf})
    assert r.status_code == 200 and "再発行しました" in r.text
    r = user_c.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": csrf_ch}, follow_redirects=False)
    assert r.status_code == 200 and "kiji_session" not in user_c.cookies


# --- 設定画面での操作 -------------------------------------------------------------

def _login_2fa(client, secret, username="sato"):
    _password_login(client, username)
    r = client.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": _challenge_csrf(client)},
                    follow_redirects=False)
    assert r.status_code == 303
    return _csrf(client)


def test_regenerate_recovery_codes_requires_code(app_client, db, clock):
    uid, secret, codes = _enabled_user(app_client, db, clock)
    csrf = _login_2fa(app_client, secret)
    r = app_client.post("/settings/2fa/recovery", data={"password": PW, "code": "", "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"]
    clock.advance()
    r = app_client.post("/settings/2fa/recovery", data={"password": "", "code": twofa.totp(secret), "csrf": csrf},
                        follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"]
    clock.advance()
    r = app_client.post("/settings/2fa/recovery", data={"password": PW, "code": twofa.totp(secret), "csrf": csrf})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    new = re.findall(r"<li><code>([^<]+)</code></li>", r.text)
    assert len(new) == 10 and not set(new) & set(codes)
    assert not twofa.use_recovery_code(db, uid, codes[1])
    assert twofa.use_recovery_code(db, uid, new[0])


def test_disable_requires_password_and_code(app_client, db, clock):
    uid, secret, codes = _enabled_user(app_client, db, clock)
    csrf = _login_2fa(app_client, secret)
    # パスワードが違うときは、リカバリーコードを使い切らせない
    r = app_client.post("/settings/2fa/disable", data={"password": "nope-nope-nope", "code": codes[0], "csrf": csrf},
                        follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert twofa.remaining_recovery_codes(db, uid) == 10
    r = app_client.post("/settings/2fa/disable", data={"password": PW, "code": "000000x", "csrf": csrf},
                        follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert db.one("SELECT totp_enabled FROM users WHERE id = ?", (uid,))["totp_enabled"] == 1
    r = app_client.post("/settings/2fa/disable", data={"password": PW, "code": codes[0], "csrf": csrf},
                        follow_redirects=False)
    assert "msg=" in r.headers["location"]
    row = db.one("SELECT * FROM users WHERE id = ?", (uid,))
    assert row["totp_enabled"] == 0 and row["totp_secret"] is None
    assert db.one("SELECT COUNT(*) AS n FROM totp_recovery_codes WHERE user_id = ?", (uid,))["n"] == 0
    app_client.cookies.clear()
    assert _password_login(app_client).headers["location"] == "/"


@pytest.mark.parametrize("path, data", [
    ("/settings/2fa/setup", {"password": PW}),
    ("/settings/2fa/enable", {"code": "123456"}),
    ("/settings/2fa/cancel", {}),
    ("/settings/2fa/recovery", {"code": "123456"}),
    ("/settings/2fa/disable", {"password": PW, "code": "123456"}),
])
def test_settings_forms_require_csrf(app_client, db, path, data):
    make_user(db)
    _login_plain(app_client)
    r = app_client.post(path, data=data, follow_redirects=False)
    assert r.status_code == 403
    r = app_client.post(path, data={**data, "csrf": "bad"}, follow_redirects=False)
    assert r.status_code == 403


def test_settings_require_login(app_client, db):
    make_user(db)
    assert app_client.get("/settings/2fa", follow_redirects=False).headers["location"].startswith("/login")
    r = app_client.post("/settings/2fa/setup", data={"password": PW, "csrf": "x"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_locked_user_cannot_guess_via_settings(app_client, db, clock):
    uid, secret, codes = _enabled_user(app_client, db, clock)
    csrf = _login_2fa(app_client, secret)
    for _ in range(auth.MAX_FAILURES):
        app_client.post("/settings/2fa/recovery", data={"password": PW, "code": "zzzz-zzzz-zzzz", "csrf": csrf})
    assert auth.is_locked(db, "sato")
    r = app_client.post("/settings/2fa/recovery", data={"password": PW, "code": codes[0], "csrf": csrf}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert twofa.remaining_recovery_codes(db, uid) == 10  # ロック中は確かめない(使用済みにもしない)


# --- 管理者による解除 -------------------------------------------------------------

def test_admin_reset_web(settings, db, clock):
    admin_c = TestClient(create_app(settings, db))
    make_user(db, "admin1", admin=True)
    user_c = TestClient(create_app(settings, db))
    uid = make_user(db, "taro", admin=False)
    _login_plain(user_c, "taro")
    _enable(user_c, db, uid)
    acsrf = _login_plain(admin_c, "admin1")
    page = admin_c.get("/admin").text
    assert f"/admin/users/{uid}/2fa-reset" in page and "2FA" in page
    # 管理者以外は解除できない
    ucsrf = _csrf(user_c)
    assert user_c.post(f"/admin/users/{uid}/2fa-reset", data={"password": PW, "csrf": ucsrf}).status_code == 403
    # CSRF が無ければ解除できない
    assert admin_c.post(f"/admin/users/{uid}/2fa-reset", data={"password": PW},
                        follow_redirects=False).status_code == 403
    assert db.one("SELECT totp_enabled FROM users WHERE id = ?", (uid,))["totp_enabled"] == 1
    r = admin_c.post(f"/admin/users/{uid}/2fa-reset", data={"password": PW, "csrf": acsrf}, follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    assert db.one("SELECT totp_enabled FROM users WHERE id = ?", (uid,))["totp_enabled"] == 0
    # 対象の利用者はログアウトされる
    assert db.one("SELECT COUNT(*) AS n FROM sessions WHERE user_id = ?", (uid,))["n"] == 0
    assert user_c.get("/settings", follow_redirects=False).status_code == 303
    assert admin_c.post("/admin/users/9999/2fa-reset", data={"password": PW, "csrf": acsrf}).status_code == 404


def test_cli_reset_2fa(settings, db, clock, monkeypatch, capsys):
    uid = make_user(db)
    twofa.start_enrollment(db, uid)
    secret = twofa.pending_secret(db, uid)
    assert twofa.confirm_enrollment(db, uid, twofa.totp(secret))
    auth.create_session(db, uid, 1)
    monkeypatch.setattr(cli, "settings", settings)
    cli.main(["reset-2fa", "sato", "--yes"])
    assert "解除しました" in capsys.readouterr().out
    row = db.one("SELECT * FROM users WHERE id = ?", (uid,))
    assert row["totp_enabled"] == 0 and row["totp_secret"] is None
    assert db.one("SELECT COUNT(*) AS n FROM sessions WHERE user_id = ?", (uid,))["n"] == 0
    cli.main(["reset-2fa", "sato", "--yes"])
    assert "有効になっていません" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["reset-2fa", "nobody", "--yes"])


# --- 秘密鍵の暗号化(NEWS_SECRET_KEY) --------------------------------------------

def test_secret_encrypted_at_rest_when_key_set(app_client, db, clock, monkeypatch):
    monkeypatch.setenv("NEWS_SECRET_KEY", "test-secret-key-0123456789abcdef")
    uid, secret, _ = _enabled_user(app_client, db, clock)
    stored = db.one("SELECT totp_secret FROM users WHERE id = ?", (uid,))["totp_secret"]
    assert stored.startswith("enc2:") and secret not in stored
    _login_2fa(app_client, secret)
    # 鍵が無くなると TOTP は確かめられない(リカバリーコードは使える)
    monkeypatch.delenv("NEWS_SECRET_KEY")
    app_client.cookies.clear()
    clock.advance()
    _password_login(app_client)
    r = app_client.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": _challenge_csrf(app_client)},
                        follow_redirects=False)
    assert r.status_code == 200 and "kiji_session" not in app_client.cookies


def test_plain_secret_is_sealed_after_key_is_added(app_client, db, clock, monkeypatch):
    monkeypatch.delenv("NEWS_SECRET_KEY", raising=False)
    uid, secret, _ = _enabled_user(app_client, db, clock)
    assert db.one("SELECT totp_secret FROM users WHERE id = ?", (uid,))["totp_secret"] == secret
    monkeypatch.setenv("NEWS_SECRET_KEY", "test-secret-key-0123456789abcdef")
    _login_2fa(app_client, secret)
    stored = db.one("SELECT totp_secret FROM users WHERE id = ?", (uid,))["totp_secret"]
    assert stored.startswith("enc2:") and twofa.unseal(stored, uid) == secret


def test_other_user_cannot_see_or_change_2fa(settings, db, clock):
    a = TestClient(create_app(settings, db))
    uid_a = make_user(db, "alice", admin=False)
    b = TestClient(create_app(settings, db))
    make_user(db, "bob", admin=False)
    _login_plain(a, "alice")
    secret, codes = _enable(a, db, uid_a)
    bcsrf = _login_plain(b, "bob")
    page = b.get("/settings/2fa").text
    assert twofa.format_secret(secret) not in page and codes[0] not in page and "無効" in page
    # bob の操作は bob 自身の設定にしか効かない
    b.post("/settings/2fa/disable", data={"password": PW, "code": codes[0], "csrf": bcsrf})
    assert db.one("SELECT totp_enabled FROM users WHERE id = ?", (uid_a,))["totp_enabled"] == 1
    assert twofa.remaining_recovery_codes(db, uid_a) == 10


def test_expired_challenges_are_purged(db):
    uid = make_user(db)
    other = make_user(db, "taro", admin=False)
    twofa.create_challenge(db, other, "/")
    token, _ = twofa.create_challenge(db, uid, "/")
    db.execute("UPDATE login_challenges SET expires_at = '2020-01-01T00:00:00+00:00' WHERE token != ?",
               (hashlib.sha256(token.encode()).hexdigest(),))
    auth.purge_expired(db)
    assert db.one("SELECT COUNT(*) AS n FROM login_challenges")["n"] == 1
    assert twofa.load_challenge(db, token) is not None
