"""ログイン失敗の数え方・ロック・本人確認の強化(監査 D1〜D7)の試験。

D1 は実際のスレッドで同時に送り、確かめる回数が上限を超えないことを確かめる。
"""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from newsreader import auth, twofa
from newsreader.app import create_app

from .conftest import make_user
from .test_twofa import (PW, _challenge_csrf, _csrf, _enable, _enabled_user, _login_2fa, _login_plain,  # noqa: F401
                         _password_login, app_client, clock)

THREADS = 20


def _wrong(secret: str) -> str:
    near = {twofa.totp(secret, step=s) for s in range(twofa.current_step() - 1, twofa.current_step() + 2)}
    return next(c for c in ("000000", "111111", "222222", "333333") if c not in near)


class _Counter:
    """呼ばれた回数を数え、競合が起きやすいように少し待つ(本物の処理はそのまま呼ぶ)。"""

    def __init__(self, fn, delay=0.05):
        self.fn, self.delay, self.calls, self.lock = fn, delay, 0, threading.Lock()

    def __call__(self, *a, **kw):
        with self.lock:
            self.calls += 1
        time.sleep(self.delay)
        return self.fn(*a, **kw)


def _run_parallel(fns):
    barrier = threading.Barrier(len(fns))
    errors = []

    def run(fn):
        try:
            barrier.wait(timeout=30)
            fn()
        except Exception as e:  # pragma: no cover - 失敗時の情報
            errors.append(e)

    threads = [threading.Thread(target=run, args=(f,)) for f in fns]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert not errors, errors


# --- D1: 同時の総当たり -------------------------------------------------------------

def test_begin_attempt_is_atomic_across_threads(db):
    results = []
    lock = threading.Lock()

    def one():
        ok = auth.begin_attempt(db, "sato")
        with lock:
            results.append(ok)

    _run_parallel([one] * 50)
    assert results.count(True) == auth.MAX_FAILURES
    assert db.one("SELECT count FROM login_failures WHERE username = 'sato'")["count"] == auth.MAX_FAILURES


def test_parallel_second_factor_guesses_are_capped(settings, db, clock, monkeypatch):
    """同じ確認待ちに、多数のスレッドから同時に違うコードを送っても、確かめるのは上限の回数まで。"""
    app = create_app(settings, db)
    first = TestClient(app)
    _, secret, _ = _enabled_user(first, db, clock)
    db.execute("DELETE FROM sessions")
    _password_login(first)
    csrf = _challenge_csrf(first)
    token = first.cookies.get("kiji_2fa")
    # 確認待ちごとの上限を外し、利用者ごとのロックだけで止まることを確かめる
    monkeypatch.setattr(twofa, "CHALLENGE_MAX_ATTEMPTS", 1000)
    counter = _Counter(twofa.verify_second_factor)
    monkeypatch.setattr(twofa, "verify_second_factor", counter)
    wrong = _wrong(secret)
    statuses = []

    def guess():
        c = TestClient(app)
        c.cookies.set("kiji_2fa", token)
        for _ in range(3):
            r = c.post("/login/2fa", data={"code": wrong, "csrf": csrf}, follow_redirects=False)
            statuses.append(r.status_code)

    _run_parallel([guess] * THREADS)
    assert counter.calls <= auth.MAX_FAILURES
    assert auth.is_locked(db, "sato")
    assert db.one("SELECT COUNT(*) AS n FROM sessions")["n"] == 0
    assert all(s == 200 for s in statuses)


def test_parallel_guesses_on_one_challenge_respect_challenge_cap(settings, db, clock, monkeypatch):
    """確認待ちごとの上限も、同時に送られても超えない(ロックは外して確かめる)。"""
    app = create_app(settings, db)
    first = TestClient(app)
    _, secret, _ = _enabled_user(first, db, clock)
    _password_login(first)
    csrf = _challenge_csrf(first)
    token = first.cookies.get("kiji_2fa")
    monkeypatch.setattr(auth, "MAX_FAILURES", 1000)
    counter = _Counter(twofa.verify_second_factor)
    monkeypatch.setattr(twofa, "verify_second_factor", counter)
    wrong = _wrong(secret)

    def guess():
        c = TestClient(app)
        c.cookies.set("kiji_2fa", token)
        for _ in range(2):
            c.post("/login/2fa", data={"code": wrong, "csrf": csrf}, follow_redirects=False)

    _run_parallel([guess] * THREADS)
    assert counter.calls <= twofa.CHALLENGE_MAX_ATTEMPTS
    assert db.one("SELECT COUNT(*) AS n FROM login_challenges")["n"] == 0


def test_only_one_challenge_per_user(settings, db, clock):
    """パスワードを知る攻撃者が確認待ちをたくさん作っても、有効なのは最後の 1 つだけ。"""
    app = create_app(settings, db)
    c0 = TestClient(app)
    uid, secret, _ = _enabled_user(c0, db, clock)
    clients = []
    for _ in range(5):
        c = TestClient(app)
        assert _password_login(c).headers["location"] == "/login/2fa"
        clients.append(c)
    assert db.one("SELECT COUNT(*) AS n FROM login_challenges WHERE user_id = ?", (uid,))["n"] == 1
    # 古い確認待ちでは、正しいコードでも入れない
    r = clients[0].post("/login/2fa", data={"code": twofa.totp(secret), "csrf": "x"}, follow_redirects=False)
    assert r.status_code == 200 and "kiji_session" not in clients[0].cookies
    r = clients[-1].post("/login/2fa", data={"code": twofa.totp(secret), "csrf": _challenge_csrf(clients[-1])},
                         follow_redirects=False)
    assert r.status_code == 303 and "kiji_session" in clients[-1].cookies


def test_parallel_password_guesses_are_capped(settings, db, monkeypatch):
    app = create_app(settings, db)
    make_user(db)
    counter = _Counter(auth.verify_password_or_dummy)
    monkeypatch.setattr(auth, "verify_password_or_dummy", counter)

    def guess(i):
        # 送信元ごとの制限(auth.LoginThrottle)ではなく、利用者ごとの上限を確かめるため、送信元を分ける
        c = TestClient(app, client=(f"10.0.0.{i + 1}", 50000))
        for _ in range(2):
            c.post("/login", data={"username": "sato", "password": "wrong-password", "next": "/"},
                   follow_redirects=False)

    _run_parallel([lambda i=i: guess(i) for i in range(THREADS)])
    assert counter.calls <= auth.MAX_FAILURES
    assert auth.is_locked(db, "sato")
    # ロック中は正しいパスワードでも入れない
    c = TestClient(app)
    r = _password_login(c)
    assert r.status_code == 200 and "しばらく待って" in r.text and "kiji_session" not in c.cookies


def test_parallel_settings_guesses_are_capped(settings, db, clock, monkeypatch):
    """盗まれたセッションから、設定画面でコードを同時に送っても上限を超えて確かめない。"""
    app = create_app(settings, db)
    c = TestClient(app)
    uid, secret, codes = _enabled_user(c, db, clock)
    csrf = _login_2fa(c, secret)
    session = c.cookies.get("kiji_session")
    counter = _Counter(twofa.verify_second_factor)
    monkeypatch.setattr(twofa, "verify_second_factor", counter)

    def guess():
        t = TestClient(app)
        t.cookies.set("kiji_session", session)
        for _ in range(2):
            t.post("/settings/2fa/recovery", data={"password": PW, "code": "zzzz-zzzz-zzzz", "csrf": csrf}, follow_redirects=False)

    _run_parallel([guess] * THREADS)
    assert counter.calls <= auth.MAX_FAILURES
    assert auth.is_locked(db, "sato")
    assert twofa.remaining_recovery_codes(db, uid) == 10


def test_successful_password_step_returns_its_reservation(app_client, db, clock):
    _, secret, _ = _enabled_user(app_client, db, clock)
    for _ in range(auth.MAX_FAILURES + 2):  # パスワードが合うだけでは数が増えない(本人を締め出さない)
        assert _password_login(app_client).headers["location"] == "/login/2fa"
    assert not auth.is_locked(db, "sato")
    row = db.one("SELECT count FROM login_failures WHERE username = 'sato'")
    assert row is None or row["count"] == 0


# --- D2: ロックの時間をのばす・失敗のお知らせ ----------------------------------------

@pytest.fixture
def now(monkeypatch):
    class Now:
        t = datetime(2030, 1, 1, tzinfo=timezone.utc)

        def advance(self, **kw):
            self.t += timedelta(**kw)

    n = Now()
    monkeypatch.setattr(auth, "_now", lambda: n.t)
    return n


def _fail_until_locked(db, username="sato"):
    for _ in range(auth.MAX_FAILURES):
        assert auth.begin_attempt(db, username)
        auth.attempt_failed(db, username)
    assert auth.is_locked(db, username)
    assert not auth.begin_attempt(db, username)
    return datetime.fromisoformat(db.one("SELECT locked_until FROM login_failures WHERE username = ?",
                                         (username,))["locked_until"])


def test_lock_period_doubles_and_is_capped(db, now):
    assert [auth.lock_minutes(i) for i in range(9)] == [15, 30, 60, 120, 240, 480, 960, 1440, 1440]
    expected = [15, 30, 60, 120, 240, 480, 960, 1440, 1440]
    for minutes in expected:
        until = _fail_until_locked(db)
        assert until - now.t == timedelta(minutes=minutes)
        now.advance(minutes=minutes - 1)
        assert auth.is_locked(db, "sato") and not auth.begin_attempt(db, "sato")
        now.advance(minutes=1, seconds=1)
        assert not auth.is_locked(db, "sato")


def test_lock_level_resets_after_success_or_quiet_day(db, now):
    _fail_until_locked(db)
    now.advance(minutes=16)
    assert _fail_until_locked(db) - now.t == timedelta(minutes=30)
    # ログインが済めば最初に戻る
    auth.clear_failures(db, "sato")
    assert _fail_until_locked(db) - now.t == timedelta(minutes=15)
    # ロックが解けてから 1 日、失敗が無ければ最初に戻る
    now.advance(minutes=15, days=1)
    assert _fail_until_locked(db) - now.t == timedelta(minutes=15)


def test_purge_keeps_rows_that_still_lock(db, now):
    auth.purge_expired(db)
    _fail_until_locked(db)
    db.execute("UPDATE login_failures SET lock_level = 7, locked_until = ?",
               ((now.t + timedelta(hours=23)).isoformat(),))
    now.advance(hours=22)
    auth.purge_expired(db)
    assert auth.is_locked(db, "sato")  # 最後の失敗から 1 日たっていなくても、ロック中の行は消さない
    now.advance(days=2)
    auth.purge_expired(db)
    assert db.one("SELECT 1 FROM login_failures WHERE username = 'sato'") is None


def test_failure_notice_shown_once_after_password_login(app_client, db):
    uid = make_user(db)
    for _ in range(2):
        r = _password_login(app_client, password="wrong-password")
        assert "違います" in r.text
    # 存在しない名前の失敗は、誰のお知らせにもならない
    _password_login(app_client, username="nobody", password="x")
    assert _password_login(app_client).headers["location"] == "/"
    assert db.one("SELECT failed_logins FROM users WHERE id = ?", (uid,))["failed_logins"] == 0
    # fetch() での取得(オフライン保存など)では取り出さない
    r = app_client.get("/settings", headers={"sec-fetch-mode": "cors"})
    assert "login-notice" not in r.text
    r = app_client.get("/settings", headers={"x-kiji-offline": "1"})
    assert "login-notice" not in r.text
    page = app_client.get("/settings").text
    assert "login-notice" in page and "誤りが 2 回" in page
    assert "login-notice" not in app_client.get("/settings").text
    # 次のログインでは、その間の失敗が無ければ出ない
    app_client.cookies.clear()
    _password_login(app_client)
    assert "login-notice" not in app_client.get("/settings").text


def test_failure_notice_counts_second_factor_failures(app_client, db, clock):
    _, secret, _ = _enabled_user(app_client, db, clock)
    _password_login(app_client, password="nope-nope-nope")
    _password_login(app_client)
    app_client.post("/login/2fa", data={"code": _wrong(secret), "csrf": _challenge_csrf(app_client)})
    r = app_client.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": _challenge_csrf(app_client)},
                        follow_redirects=False)
    assert r.status_code == 303
    page = app_client.get("/").text
    assert "誤りが 2 回" in page
    assert "login-notice" not in app_client.get("/").text


def test_other_users_failures_are_not_shown(settings, db):
    make_user(db, "alice", admin=False)
    make_user(db, "bob", admin=False)
    a, b = TestClient(create_app(settings, db)), TestClient(create_app(settings, db))
    _password_login(a, "alice", password="wrong-password")
    _password_login(b, "bob")
    assert "login-notice" not in b.get("/settings").text
    _password_login(a, "alice")
    assert "誤りが 1 回" in a.get("/settings").text


# --- D3: 管理者の操作の本人確認 -------------------------------------------------------

def _admin_and_user(settings, db, clock, user_2fa=True):
    admin_c = TestClient(create_app(settings, db))
    aid = make_user(db, "admin1", admin=True)
    user_c = TestClient(create_app(settings, db))
    uid = make_user(db, "taro", admin=False)
    _login_plain(user_c, "taro")
    if user_2fa:
        _enable(user_c, db, uid)
    acsrf = _login_plain(admin_c, "admin1")
    return admin_c, acsrf, aid, user_c, uid


def test_admin_cannot_reset_own_2fa_from_admin_page(settings, db, clock):
    c = TestClient(create_app(settings, db))
    aid = make_user(db, "admin1", admin=True)
    _login_plain(c, "admin1")
    secret, _ = _enable(c, db, aid)
    csrf = _csrf(c)
    assert f"/admin/users/{aid}/2fa-reset" not in c.get("/admin").text
    r = c.post(f"/admin/users/{aid}/2fa-reset", data={"password": PW, "code": twofa.totp(secret), "csrf": csrf},
               follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert db.one("SELECT totp_enabled FROM users WHERE id = ?", (aid,))["totp_enabled"] == 1


def test_admin_2fa_reset_requires_admin_password(settings, db, clock):
    admin_c, acsrf, _, user_c, uid = _admin_and_user(settings, db, clock)
    page = admin_c.get("/admin").text
    assert re.search(rf'action="/admin/users/{uid}/2fa-reset".*?name="password" type="password"', page, re.S)
    for data in ({"csrf": acsrf}, {"password": "wrong-password", "csrf": acsrf}):
        r = admin_c.post(f"/admin/users/{uid}/2fa-reset", data=data, follow_redirects=False)
        assert r.status_code == 303 and "error=" in r.headers["location"]
    assert db.one("SELECT totp_enabled FROM users WHERE id = ?", (uid,))["totp_enabled"] == 1
    assert db.one("SELECT count FROM login_failures WHERE username = 'admin1'")["count"] == 2
    assert user_c.get("/settings", follow_redirects=False).status_code == 200
    r = admin_c.post(f"/admin/users/{uid}/2fa-reset", data={"password": PW, "csrf": acsrf}, follow_redirects=False)
    assert "msg=" in r.headers["location"]
    assert db.one("SELECT totp_enabled FROM users WHERE id = ?", (uid,))["totp_enabled"] == 0


def test_admin_password_reset_requires_admin_password(settings, db, clock):
    admin_c, acsrf, _, user_c, uid = _admin_and_user(settings, db, clock, user_2fa=False)
    before = db.one("SELECT password_hash FROM users WHERE id = ?", (uid,))["password_hash"]
    for data in ({"csrf": acsrf}, {"password": "wrong-password", "csrf": acsrf}):
        r = admin_c.post(f"/admin/users/{uid}/reset", data=data, follow_redirects=False)
        assert r.status_code == 303 and "error=" in r.headers["location"]
    assert db.one("SELECT password_hash FROM users WHERE id = ?", (uid,))["password_hash"] == before
    assert user_c.get("/settings", follow_redirects=False).status_code == 200
    r = admin_c.post(f"/admin/users/{uid}/reset", data={"password": PW, "csrf": acsrf})
    assert r.status_code == 200 and '<code class="temp">' in r.text
    assert db.one("SELECT must_change_password FROM users WHERE id = ?", (uid,))["must_change_password"] == 1


def test_admin_with_2fa_must_also_give_code(settings, db, clock):
    admin_c, acsrf, aid, _, uid = _admin_and_user(settings, db, clock, user_2fa=False)
    admin_secret, codes = _enable(admin_c, db, aid)
    page = admin_c.get("/admin").text
    assert 'name="code"' in page
    clock.advance()
    r = admin_c.post(f"/admin/users/{uid}/reset", data={"password": PW, "csrf": acsrf}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    r = admin_c.post(f"/admin/users/{uid}/reset", data={"password": PW, "code": _wrong(admin_secret), "csrf": acsrf},
                     follow_redirects=False)
    assert "error=" in r.headers["location"]
    # パスワードが違うときは、コードを確かめない(リカバリーコードを消費しない)
    r = admin_c.post(f"/admin/users/{uid}/reset", data={"password": "wrong-password", "code": codes[0],
                                                        "csrf": acsrf}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert twofa.remaining_recovery_codes(db, aid) == 10
    r = admin_c.post(f"/admin/users/{uid}/reset", data={"password": PW, "code": twofa.totp(admin_secret),
                                                        "csrf": acsrf})
    assert r.status_code == 200 and "再発行しました" in r.text


def test_admin_reauth_is_locked_after_failures(settings, db, clock):
    admin_c, acsrf, _, _, uid = _admin_and_user(settings, db, clock)
    for _ in range(auth.MAX_FAILURES):
        admin_c.post(f"/admin/users/{uid}/2fa-reset", data={"password": "wrong-password", "csrf": acsrf})
    r = admin_c.post(f"/admin/users/{uid}/2fa-reset", data={"password": PW, "csrf": acsrf}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert db.one("SELECT totp_enabled FROM users WHERE id = ?", (uid,))["totp_enabled"] == 1


# --- D4: 確認待ちの秘密鍵は、設定を始めたセッションだけ ----------------------------------

def test_pending_secret_is_bound_to_the_session_that_started_setup(settings, db, clock):
    uid = make_user(db)
    owner = TestClient(create_app(settings, db))
    thief = TestClient(create_app(settings, db))
    csrf_owner = _login_plain(owner)
    csrf_thief = _login_plain(thief)
    owner.post("/settings/2fa/setup", data={"password": PW, "csrf": csrf_owner})
    secret = twofa.pending_secret(db, uid)
    stored = db.one("SELECT totp_pending_session FROM users WHERE id = ?", (uid,))["totp_pending_session"]
    assert stored and stored != owner.cookies.get("kiji_session")  # ハッシュだけを保存
    # 別のセッションには QR もキーも見せず、正しいコードでも有効にできない
    page = thief.get("/settings/2fa").text
    assert twofa.format_secret(secret) not in page and "<svg" not in page and "別の端末" in page
    r = thief.post("/settings/2fa/enable", data={"code": twofa.totp(secret), "csrf": csrf_thief},
                   follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert db.one("SELECT totp_enabled FROM users WHERE id = ?", (uid,))["totp_enabled"] == 0
    assert twofa.confirm_enrollment(db, uid, twofa.totp(secret), "forged") is None
    assert twofa.confirm_enrollment(db, uid, twofa.totp(secret), None) is None
    # 設定を始めたセッションでは有効にできる
    assert twofa.format_secret(secret) in owner.get("/settings/2fa").text
    r = owner.post("/settings/2fa/enable", data={"code": twofa.totp(secret), "csrf": csrf_owner})
    assert r.status_code == 200 and "リカバリーコード" in r.text
    row = db.one("SELECT totp_enabled, totp_pending_session FROM users WHERE id = ?", (uid,))
    assert row["totp_enabled"] == 1 and row["totp_pending_session"] is None


def test_pending_without_binding_cannot_be_enabled_from_web(app_client, db, clock):
    uid = make_user(db)
    csrf = _login_plain(app_client)
    secret = twofa.start_enrollment(db, uid)  # 以前の版で始めた(セッションに結び付いていない)確認待ち
    assert "<svg" not in app_client.get("/settings/2fa").text
    r = app_client.post("/settings/2fa/enable", data={"code": twofa.totp(secret), "csrf": csrf},
                        follow_redirects=False)
    assert "error=" in r.headers["location"]


# --- D5: パスワード変更 ----------------------------------------------------------------

def _pw_change(c, csrf, current, new="another-pass-22", code=""):
    return c.post("/password", data={"current": current, "code": code, "new": new, "confirm": new, "csrf": csrf},
                  follow_redirects=False)


def test_password_change_wrong_current_counts_and_locks(app_client, db):
    make_user(db)
    csrf = _login_plain(app_client)
    for _ in range(auth.MAX_FAILURES):
        r = _pw_change(app_client, csrf, "wrong-password")
        assert r.status_code == 200 and "違います" in r.text
    assert auth.is_locked(db, "sato")
    r = _pw_change(app_client, csrf, PW)
    assert r.status_code == 200 and "しばらく待って" in r.text
    assert auth.verify_password(PW, db.one("SELECT password_hash FROM users WHERE username = 'sato'")["password_hash"])


def test_password_change_success_does_not_count(app_client, db):
    make_user(db)
    csrf = _login_plain(app_client)
    assert _pw_change(app_client, csrf, "wrong-password").status_code == 200
    r = _pw_change(app_client, csrf, PW)
    assert r.status_code == 303
    assert db.one("SELECT count FROM login_failures WHERE username = 'sato'")["count"] == 1


def test_password_change_cancels_pending_challenges(settings, db, clock):
    c = TestClient(create_app(settings, db))
    uid, secret, _ = _enabled_user(c, db, clock)
    csrf = _login_2fa(c, secret)
    attacker = TestClient(create_app(settings, db))
    _password_login(attacker)  # 古いパスワードで 2 段階目まで進んだ
    ch_csrf = _challenge_csrf(attacker)
    clock.advance()
    assert _pw_change(c, csrf, PW, code=twofa.totp(secret)).status_code == 303
    assert db.one("SELECT COUNT(*) AS n FROM login_challenges WHERE user_id = ?", (uid,))["n"] == 0
    clock.advance()
    r = attacker.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": ch_csrf}, follow_redirects=False)
    assert r.status_code == 200 and "kiji_session" not in attacker.cookies


# --- D6: next に #… があるときの msg -------------------------------------------------

@pytest.mark.parametrize("url, expected", [
    ("/", "/?msg=a%20b"),
    ("/settings", "/settings?msg=a%20b"),
    ("/settings#twofa", "/settings?msg=a%20b#twofa"),
    ("/?view=later#top", "/?view=later&msg=a%20b#top"),
])
def test_flash_url(url, expected):
    """お知らせ(と署名)はクエリの最後、#… の前に入る(以前の twofa_web.with_query と同じ並び)。"""
    out = auth.flash_url("session-csrf", url, msg="a b")
    head, sep, frag = expected.partition("#")
    sig = auth.flash_params("session-csrf", msg="a b")["sig"]
    assert out == f"{head}&sig={sig}{sep}{frag}"


def test_recovery_login_msg_goes_before_fragment(app_client, db, clock):
    _, _, codes = _enabled_user(app_client, db, clock)
    _password_login(app_client, next_url="/settings#twofa")
    r = app_client.post("/login/2fa", data={"code": codes[0], "csrf": _challenge_csrf(app_client)},
                        follow_redirects=False)
    loc = r.headers["location"]
    assert loc.startswith("/settings?msg=") and loc.endswith("#twofa") and "#twofa&" not in loc


# --- D7: リカバリーコードのコピー欄 ----------------------------------------------------

def test_recovery_copy_box_shows_all_codes(app_client, db, clock):
    uid = make_user(db)
    csrf = _login_plain(app_client)
    app_client.post("/settings/2fa/setup", data={"password": PW, "csrf": csrf})
    secret = twofa.pending_secret(db, uid)
    r = app_client.post("/settings/2fa/enable", data={"code": twofa.totp(secret), "csrf": csrf})
    m = re.search(r'<textarea class="twofa-copy" rows="(\d+)"[^>]*>([^<]*)</textarea>', r.text)
    assert m and int(m.group(1)) >= 10
    assert len(m.group(2).strip().split("\n")) == 10


# --- CLI: ロックの解除 ------------------------------------------------------------------

def test_cli_unlock_login_and_reset_2fa_clear_lock(settings, db, monkeypatch, capsys):
    from newsreader import __main__ as cli
    monkeypatch.setattr(cli, "settings", settings)
    uid = make_user(db)
    _fail_until_locked(db)
    cli.main(["unlock-login", "sato"])
    assert "解除しました" in capsys.readouterr().out
    assert not auth.is_locked(db, "sato")
    cli.main(["unlock-login", "sato"])
    assert "ロックされていません" in capsys.readouterr().out
    # 2 段階認証の解除(締め出された管理者用)でもロックを外す
    twofa.start_enrollment(db, uid)
    assert twofa.confirm_enrollment(db, uid, twofa.totp(twofa.pending_secret(db, uid)))
    _fail_until_locked(db)
    cli.main(["reset-2fa", "sato", "--yes"])
    assert not auth.is_locked(db, "sato")


# --- 監査 2 回目 R1: アカウントの発行・有効化/無効化も管理者本人の確認が要る ------------------------

def test_admin_create_user_requires_admin_password(settings, db, clock):
    admin_c, acsrf, _, _, _ = _admin_and_user(settings, db, clock, user_2fa=False)
    page = admin_c.get("/admin").text
    assert re.search(r'action="/admin/users/create".*?name="password" type="password"', page, re.S)
    for data in ({}, {"password": "wrong-password"}):
        r = admin_c.post("/admin/users/create", data={"username": "evil", "is_admin": "1", "csrf": acsrf, **data},
                         follow_redirects=False)
        assert r.status_code == 303 and "error=" in r.headers["location"]
    assert db.one("SELECT 1 FROM users WHERE username = 'evil'") is None
    r = admin_c.post("/admin/users/create", data={"username": "hanako", "is_admin": "1", "password": PW,
                                                  "csrf": acsrf})
    assert r.status_code == 200 and '<code class="temp">' in r.text
    assert db.one("SELECT is_admin FROM users WHERE username = 'hanako'")["is_admin"] == 1


def test_admin_create_user_with_2fa_needs_code(settings, db, clock):
    admin_c, acsrf, aid, _, _ = _admin_and_user(settings, db, clock, user_2fa=False)
    admin_secret, _ = _enable(admin_c, db, aid)
    page = admin_c.get("/admin").text
    assert re.search(r'action="/admin/users/create".*?name="code"', page, re.S)
    clock.advance()
    r = admin_c.post("/admin/users/create", data={"username": "evil", "is_admin": "1", "password": PW,
                                                  "csrf": acsrf}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert db.one("SELECT 1 FROM users WHERE username = 'evil'") is None
    r = admin_c.post("/admin/users/create", data={"username": "hanako", "password": PW,
                                                  "code": twofa.totp(admin_secret), "csrf": acsrf})
    assert r.status_code == 200 and db.one("SELECT 1 FROM users WHERE username = 'hanako'")


def test_locked_admin_cannot_create_admin(settings, db, clock):
    admin_c, acsrf, _, _, _ = _admin_and_user(settings, db, clock, user_2fa=False)
    for _ in range(auth.MAX_FAILURES):
        admin_c.post("/admin/users/create", data={"username": "evil", "password": "wrong-password", "csrf": acsrf})
    r = admin_c.post("/admin/users/create", data={"username": "evil", "is_admin": "1", "password": PW,
                                                  "csrf": acsrf}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert db.one("SELECT 1 FROM users WHERE username = 'evil'") is None


def test_admin_toggle_requires_admin_password(settings, db, clock):
    admin_c, acsrf, _, user_c, uid = _admin_and_user(settings, db, clock, user_2fa=False)
    page = admin_c.get("/admin").text
    assert re.search(rf'action="/admin/users/{uid}/toggle".*?name="password" type="password"', page, re.S)
    for data in ({}, {"password": "wrong-password"}):
        r = admin_c.post(f"/admin/users/{uid}/toggle", data={"csrf": acsrf, **data}, follow_redirects=False)
        assert r.status_code == 303 and "error=" in r.headers["location"]
    assert db.one("SELECT is_active FROM users WHERE id = ?", (uid,))["is_active"] == 1
    assert user_c.get("/settings", follow_redirects=False).status_code == 200
    # ロック中は、正しいパスワードでも変えない
    for _ in range(auth.MAX_FAILURES):
        admin_c.post(f"/admin/users/{uid}/toggle", data={"password": "wrong-password", "csrf": acsrf})
    r = admin_c.post(f"/admin/users/{uid}/toggle", data={"password": PW, "csrf": acsrf}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert db.one("SELECT is_active FROM users WHERE id = ?", (uid,))["is_active"] == 1
    auth.clear_failures(db, "admin1")
    r = admin_c.post(f"/admin/users/{uid}/toggle", data={"password": PW, "csrf": acsrf}, follow_redirects=False)
    assert "msg=" in r.headers["location"]
    assert db.one("SELECT is_active FROM users WHERE id = ?", (uid,))["is_active"] == 0
    assert user_c.get("/settings", follow_redirects=False).status_code != 200
    assert admin_c.post("/admin/users/99999/toggle", data={"password": PW, "csrf": acsrf}).status_code == 404
