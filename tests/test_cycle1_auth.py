"""監査(サイクル 1)で見つかった、認証まわりの問題の再発防止の試験。

1. 別のサイトからの送信(ログイン CSRF を含む)を断る
2. 画面のお知らせ(?msg= / ?error= / /admin の temp)を、細工した URL から出せない
3. 長すぎるユーザー名・パスワードを、記録も照合もしない
4. 送信元(IP アドレス)ごとのログイン失敗の制限、ロック中の試行でロックが延びない
5. ログインし直したとき、古いセッションを残さない
"""
from __future__ import annotations

import dataclasses
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from fastapi.testclient import TestClient

from newsreader import auth, twofa
from newsreader.app import _origin_of, create_app

from .conftest import make_user
from .test_passkey import ORIGIN as PK_ORIGIN
from .test_passkey import _passkey_login, _registered, pk_settings  # noqa: F401
from .test_twofa import PW, _challenge_csrf, _csrf, _enabled_user, _login_plain, _password_login, clock  # noqa: F401

BASE = "https://kiji.example"
EVIL = "セッションの安全確認のため https://kiji-login.evil.example で再ログインしてください。"
BAD_LOGIN = "ユーザー名またはパスワードが違います。"


@pytest.fixture
def app(settings, db):
    return create_app(settings, db)


@pytest.fixture
def client(app):
    return TestClient(app, base_url=BASE)


@pytest.fixture
def now(monkeypatch):
    class Now:
        t = datetime(2030, 1, 1, tzinfo=timezone.utc)

        def advance(self, **kw):
            self.t += timedelta(**kw)

    n = Now()
    monkeypatch.setattr(auth, "_now", lambda: n.t)
    return n


class _Calls:
    """呼ばれた回数を数える(本物の処理はそのまま呼ぶ)。"""

    def __init__(self, fn):
        self.fn, self.calls = fn, 0

    def __call__(self, *a, **kw):
        self.calls += 1
        return self.fn(*a, **kw)


def _sessions(db, user_id=None) -> int:
    if user_id is None:
        return db.one("SELECT COUNT(*) AS n FROM sessions")["n"]
    return db.one("SELECT COUNT(*) AS n FROM sessions WHERE user_id = ?", (user_id,))["n"]


def _login_post(client, headers=None, username="sato", password=PW):
    return client.post("/login", data={"username": username, "password": password, "next": "/"},
                       headers=headers or {}, follow_redirects=False)


# --- 1. 別のサイトからの送信 --------------------------------------------------------

def test_cross_site_login_is_rejected(client, db):
    """別のサイトのフォームからの POST /login(ログイン CSRF)は、セッションを作らずに断る。"""
    victim = make_user(db, "victim", "victim-pass-123", admin=False)
    make_user(db, "attacker", "attacker-pass-1", admin=False)
    assert _login_post(client, username="victim", password="victim-pass-123").status_code == 303
    cookie = client.cookies.get("kiji_session")

    r = _login_post(client, {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
                    username="attacker", password="attacker-pass-1")
    assert r.status_code == 403 and "別のサイト" in r.json()["detail"]
    assert "set-cookie" not in r.headers
    # 断るときの応答にも、共通のヘッダーが付く
    assert r.headers["x-frame-options"] == "DENY" and "content-security-policy" in r.headers
    # 被害者のログイン状態はそのまま(攻撃者のアカウントに入れ替わらない)
    assert client.cookies.get("kiji_session") == cookie
    assert _sessions(db) == 1 and _sessions(db, victim) == 1
    assert auth.load_session(db, client.cookies.get("kiji_session"))["username"] == "victim"


@pytest.mark.parametrize("site, allowed", [
    ("same-origin", True),
    ("none", True),        # 利用者自身の操作(アドレスバーなど)
    ("same-site", False),  # 同じサイトの別のホスト(兄弟のサブドメイン)も別のオリジン
    ("cross-site", False),
    ("Cross-Site", False),
    ("bogus", False),
])
def test_sec_fetch_site_decides_first(client, db, site, allowed):
    make_user(db)
    # Sec-Fetch-Site があるときは Origin を見ない(以前の版の画面(Referrer-Policy: no-referrer)を開いたままの
    # ブラウザは、自分の画面からの送信にも Origin: null を付ける)
    r = _login_post(client, {"Sec-Fetch-Site": site, "Origin": "null"})
    assert r.status_code == (303 if allowed else 403)
    assert ("kiji_session" in client.cookies) is allowed


@pytest.mark.parametrize("origin, allowed", [
    (BASE, True),
    ("https://KIJI.example:443", True),      # 書き方の違いだけ(大文字、既定のポート)
    ("http://kiji.example", False),           # https で届いた要求に対する http の同じホスト
    ("https://kiji.example:8443", False),
    ("https://evil.example", False),
    ("https://kiji.example.evil.example", False),
    ("https://evil.example/https://kiji.example", False),
    ("https://kiji.example@evil.example", False),
    ("null", False),                          # サンドボックス化した iframe などからの送信
    ("", True),                               # 空は「無い」と同じ(curl、古いクライアント)
])
def test_origin_is_checked_when_no_fetch_metadata(client, db, origin, allowed):
    make_user(db)
    r = _login_post(client, {"Origin": origin})
    assert r.status_code == (303 if allowed else 403), origin
    assert ("kiji_session" in client.cookies) is allowed


def test_requests_without_browser_headers_stay_allowed(client, db):
    make_user(db)
    assert _login_post(client).status_code == 303


def test_forwarded_host_cannot_widen_own_origin(client, db):
    """攻撃者が付けられるヘッダー(X-Forwarded-Host など)で、受け付けるオリジンは増えない。"""
    make_user(db)
    r = _login_post(client, {"Origin": "https://evil.example", "X-Forwarded-Host": "evil.example",
                             "Forwarded": "host=evil.example;proto=https", "X-Forwarded-Proto": "https",
                             "Referer": BASE + "/login"})
    assert r.status_code == 403


def test_plain_http_deployment_is_decided_by_origin(app, db):
    """LAN の中で HTTP のまま開く配置: ブラウザは Sec-Fetch-Site を付けないので、Origin で判定する。

    自分の画面からの POST に本当のオリジンが付くよう、画面の Referrer-Policy は same-origin にする
    (no-referrer だと Origin: null になり、別のサイトからの送信と見分けられない)。
    """
    make_user(db)
    lan = "http://192.168.1.5:8000"
    c = TestClient(app, base_url=lan)
    r = c.get("/login")
    assert r.headers["referrer-policy"] == "same-origin"
    assert _login_post(c, {"Origin": "null"}).status_code == 403
    assert _login_post(c, {"Origin": "http://evil.example"}).status_code == 403
    assert _login_post(c, {"Origin": "http://192.168.1.5"}).status_code == 403  # ポートが違う
    assert "kiji_session" not in c.cookies
    assert _login_post(c, {"Origin": lan}).status_code == 303
    page = c.get("/settings")
    assert page.headers["referrer-policy"] == "same-origin"
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', page.text).group(1)
    r = c.post("/settings/reading", data={"csrf": csrf, "scroll_read": "1"}, headers={"Origin": lan},
               follow_redirects=False)
    assert r.status_code == 303
    r = c.post("/settings/reading", data={"csrf": csrf, "scroll_read": "1"}, headers={"Origin": "null"},
               follow_redirects=False)
    assert r.status_code == 403 and r.headers["referrer-policy"] == "same-origin"


def test_https_origin_of_same_host_is_accepted_behind_plain_http_proxy(app, db):
    """プロキシが X-Forwarded-Proto を渡さず、アプリからは http に見える配置でも、https の自分の画面からは送れる。"""
    make_user(db)
    c = TestClient(app, base_url="http://kiji.example")
    assert _login_post(c, {"Origin": "https://kiji.example"}).status_code == 303
    c.cookies.clear()
    assert _login_post(c, {"Origin": "http://kiji.example"}).status_code == 303
    assert _login_post(c, {"Origin": "http://evil.example"}).status_code == 403


def test_configured_origins_are_accepted_when_proxy_rewrites_host(settings, db):
    """プロキシが Host を書き換える配置では、設定したアドレス(NEWS_BASE_URL・NEWS_PASSKEY_ORIGIN)で判定できる。"""
    make_user(db)
    s = dataclasses.replace(settings, base_url="https://kiji.example.ts.net/kiji",
                            passkey_origins=("https://news.example.org",), passkey_rp_id="example.org")
    c = TestClient(create_app(s, db), base_url="http://127.0.0.1:8000")
    for origin in ("https://kiji.example.ts.net", "https://news.example.org"):
        c.cookies.clear()
        assert _login_post(c, {"Origin": origin}).status_code == 303, origin
    for origin in ("https://evil.example", "http://kiji.example.ts.net", "https://kiji.example.ts.net:8443"):
        assert _login_post(c, {"Origin": origin}).status_code == 403, origin
    # 設定が無ければ、Host と違うオリジンは受け付けない
    c2 = TestClient(create_app(settings, db), base_url="http://127.0.0.1:8000")
    assert _login_post(c2, {"Origin": "https://kiji.example.ts.net"}).status_code == 403


def test_cross_site_post_is_rejected_even_with_valid_csrf_token(client, db):
    """ログイン後の操作も、別のサイトからの送信は(CSRF トークンが合っていても)断る。JSON の API も同じ。"""
    make_user(db)
    _login_post(client)
    csrf = _csrf(client)
    cross = {"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"}
    r = client.post("/settings/reading", data={"csrf": csrf, "scroll_read": "1"}, headers=cross, follow_redirects=False)
    assert r.status_code == 403
    r = client.post("/api/mark-read", json={"ids": []}, headers={"X-CSRF-Token": csrf, **cross})
    assert r.status_code == 403 and "別のサイト" in r.json()["detail"]
    r = client.post("/logout", data={"csrf": csrf}, headers=cross, follow_redirects=False)
    assert r.status_code == 403 and client.get("/settings", follow_redirects=False).status_code == 200
    r = client.post("/login/passkey/options", json={"next": "/"}, headers=cross)
    assert r.status_code == 403
    # 同じ画面からの送信はそのまま通る
    same = {"Sec-Fetch-Site": "same-origin", "Origin": "null"}
    r = client.post("/settings/reading", data={"csrf": csrf, "scroll_read": "1"}, headers=same, follow_redirects=False)
    assert r.status_code == 303
    assert client.post("/api/mark-read", json={"ids": []}, headers={"X-CSRF-Token": csrf, **same}).status_code == 200


def test_cross_site_get_navigation_is_not_blocked(client, db):
    """ブックマークレット・Android の共有・外からのリンクは GET の画面遷移なので、断らない。"""
    make_user(db)
    cross = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
    r = client.get("/later/add?url=" + quote("https://example.org/a", safe=""), headers=cross, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=")
    _login_post(client)
    assert client.get("/later/add?url=" + quote("https://example.org/a", safe=""), headers=cross).status_code == 200
    r = client.get("/share?url=" + quote("https://example.org/a", safe=""), headers=cross, follow_redirects=False)
    assert r.status_code in (303, 307) and "/later/add" in r.headers["location"]
    assert client.get("/", headers=cross).status_code == 200


@pytest.mark.parametrize("value, expected", [
    ("https://Kiji.Example", "https://kiji.example"),
    ("https://kiji.example:443", "https://kiji.example"),
    ("http://kiji.example:80", "http://kiji.example"),
    ("https://kiji.example:8443", "https://kiji.example:8443"),
    ("https://kiji.example:0", "https://kiji.example:0"),  # 既定のポートとは別物として扱う
    ("http://[::1]:8000", "http://[::1]:8000"),
    ("null", None),
    ("", None),
    ("kiji.example", None),
    ("ftp://kiji.example", None),
    ("https://kiji.example/", None),
    ("https://kiji.example/x", None),
    ("https://kiji.example?x", None),
    ("https://kiji.example#x", None),
    ("https://user@kiji.example", None),
    ("https://kiji.example:99999", None),
    ("https://kiji.example evil", None),
])
def test_origin_of(value, expected):
    assert _origin_of(value) == expected


def test_origin_of_configured_base_url_ignores_path():
    assert _origin_of("https://kiji.example.ts.net/kiji", bare=False) == "https://kiji.example.ts.net"


# --- 2. 画面のお知らせ ---------------------------------------------------------------

FLASH_PAGES = ["/", "/settings", "/settings/2fa", "/settings/passkeys", "/vuln", "/digest", "/admin", "/password",
               "/later/add"]


@pytest.mark.parametrize("path", FLASH_PAGES)
def test_unsigned_flash_is_not_displayed(client, db, path):
    """?msg= / ?error= に書いた文は、アプリのお知らせとして表示しない(署名が無い・でたらめな署名)。"""
    make_user(db)
    _login_post(client)
    for kind in ("msg", "error"):
        for extra in ("", "&sig=", "&sig=AAAAAAAAAAAAAAAAAAAAAA"):
            r = client.get(f"{path}?{kind}=" + quote(EVIL) + extra)
            assert r.status_code == 200, (path, kind, extra)
            assert EVIL not in r.text and "kiji-login.evil.example" not in r.text, (path, kind, extra)


def test_login_page_never_shows_query_text(client, db):
    make_user(db)
    for q in ("msg", "error"):
        r = client.get(f"/login?{q}=" + quote(EVIL) + "&sig=x")
        assert r.status_code == 200 and EVIL not in r.text and 'class="flash' not in r.text


def test_admin_temp_password_cannot_be_faked_by_url(client, db):
    """/admin?temp=… で、仮パスワードの表示を偽装できない。本物の発行のときは表示する(URL には載せない)。"""
    make_user(db)
    _login_post(client)
    r = client.get("/admin?msg=" + quote("アカウント「taro」を発行しました。") + "&temp=" + quote("Hunter2-pass"))
    assert r.status_code == 200
    assert "Hunter2-pass" not in r.text and "仮パスワード:" not in r.text and "発行しました" not in r.text

    csrf = _csrf(client)
    r = client.post("/admin/users/create?temp=Hunter2-pass", follow_redirects=False,
                    data={"username": "taro", "display_name": "太郎", "password": PW, "csrf": csrf})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    temp = re.search(r'仮パスワード: <code class="temp">([^<]+)</code>', r.text).group(1)
    assert temp != "Hunter2-pass" and "アカウント「taro」を発行しました。" in r.text
    assert auth.verify_password(temp, db.one("SELECT password_hash FROM users WHERE username = 'taro'")["password_hash"])


def test_server_flash_is_signed_and_displayed(client, db):
    make_user(db)
    _login_post(client)
    csrf = _csrf(client)
    r = client.post("/settings/reading", data={"csrf": csrf, "scroll_read": "1"}, follow_redirects=False)
    loc = r.headers["location"]
    q = parse_qs(urlsplit(loc).query)
    assert q["msg"] == ["読み方の設定を保存しました。"] and len(q["sig"][0]) >= 22 and loc.endswith("#reading")
    page = client.get(loc).text
    assert '<div class="flash">読み方の設定を保存しました。</div>' in page
    # エラーの側も同じ
    r = client.post("/settings/display", data={"csrf": csrf, "theme": "no-such-theme"}, follow_redirects=False)
    loc = r.headers["location"]
    assert "error=" in loc and "sig=" in loc
    assert '<div class="flash error">表示の設定の値が正しくありません。</div>' in client.get(loc).text


def test_flash_cannot_be_altered_or_moved_between_kinds(client, db):
    make_user(db)
    _login_post(client)
    csrf = _csrf(client)
    loc = client.post("/settings/reading", data={"csrf": csrf, "scroll_read": "1"},
                      follow_redirects=False).headers["location"]
    q = parse_qs(urlsplit(loc).query)
    sig, text = q["sig"][0], q["msg"][0]
    # 文を書き換える・足す
    for altered in (EVIL, text + EVIL, text[:-1]):
        assert '<div class="flash' not in client.get(f"/settings?msg={quote(altered)}&sig={sig}").text
    # お知らせ用の署名を、エラーの表示に使い回す
    assert '<div class="flash' not in client.get(f"/settings?error={quote(text)}&sig={sig}").text
    # 本物の文と細工した文を並べても、署名の合う本物だけが出る
    page = client.get(f"/settings?error={quote(EVIL)}&msg={quote(text)}&sig={sig}").text
    assert EVIL not in page and f'<div class="flash">{text}</div>' in page


def test_flash_signed_for_one_session_is_not_shown_to_another(app, db):
    """攻撃者が自分のセッション用に署名させた URL を他人に踏ませても、お知らせは出ない。"""
    make_user(db, "attacker", admin=False)
    make_user(db, "victim", admin=False)
    a, v = TestClient(app, base_url=BASE), TestClient(app, base_url=BASE)
    _login_post(a, username="attacker")
    _login_post(v, username="victim")
    r = a.post("/settings/reading", data={"csrf": _csrf(a), "scroll_read": "1"}, follow_redirects=False)
    loc = r.headers["location"]
    assert "sig=" in loc
    assert '<div class="flash">読み方の設定を保存しました。' in a.get(loc).text
    page = v.get(loc).text
    assert '<div class="flash' not in page and "読み方の設定を保存しました。" not in page
    # 同じ利用者でも、ログインし直した後(別のセッション)では出ない
    a.post("/logout", data={"csrf": _csrf(a)})
    _login_post(a, username="attacker")
    assert '<div class="flash' not in a.get(loc).text


def test_flash_helpers():
    p = auth.flash_params("csrf-a", msg="保存しました。")
    assert set(p) == {"msg", "sig"} and auth.read_flash("csrf-a", p) == {"msg": "保存しました。"}
    assert auth.read_flash("csrf-b", p) == {}
    assert auth.read_flash(None, p) == {} and auth.read_flash("", p) == {}
    assert auth.read_flash("csrf-a", {"msg": "保存しました。"}) == {}
    assert auth.read_flash("csrf-a", {"error": "保存しました。", "sig": p["sig"]}) == {}
    assert auth.flash_params("csrf-a") == {} and auth.flash_params("csrf-a", msg="", error="") == {}
    e = auth.flash_params("csrf-a", error="だめ")
    assert set(e) == {"error", "sig"} and auth.read_flash("csrf-a", e) == {"error": "だめ"}
    # 古いお知らせ(と署名)は付け替える
    url = auth.flash_url("csrf-a", "/settings?msg=old&sig=old&error=old&a=1#subs", error="だめ")
    q = parse_qs(urlsplit(url).query)
    assert q == {"a": ["1"], "error": ["だめ"], "sig": [e["sig"]]} and url.endswith("#subs")
    assert auth.flash_url("csrf-a", "/#web-picks", msg=None) == "/#web-picks"


def test_recovery_login_note_is_signed_for_the_new_session(settings, db, clock):
    """リカバリーコードでログインしたときのお知らせは、今できたセッション用に署名して表示する。"""
    c = TestClient(create_app(settings, db))
    _, _, codes = _enabled_user(c, db, clock)
    _password_login(c)
    r = c.post("/login/2fa", data={"code": codes[0], "csrf": _challenge_csrf(c)}, follow_redirects=False)
    loc = r.headers["location"]
    assert r.status_code == 303 and "msg=" in loc and "sig=" in loc
    assert "リカバリーコードでログインしました" in c.get(loc).text
    # ログインしていない人・別のセッションには出ない
    other = TestClient(c.app)
    make_user(db, "suzuki", admin=False)
    _login_plain(other, "suzuki")
    assert "リカバリーコードでログインしました" not in other.get(loc).text


def test_digest_and_mark_all_read_flash_are_signed(client, db):
    make_user(db)
    _login_post(client)
    csrf = _csrf(client)
    r = client.post("/digest/create", data={"csrf": csrf, "scope": "f:no-such-folder"}, follow_redirects=False)
    assert "sig=" in r.headers["location"] and "フォルダが見つかりません。" in client.get(r.headers["location"]).text
    r = client.post("/mark-all-read", data={"csrf": csrf, "view": "unread", "upto": "1", "next": "/vuln?view=all#top"},
                    follow_redirects=False)
    loc = r.headers["location"]
    assert loc.startswith("/vuln?view=all&msg=") and "&sig=" in loc and loc.endswith("#top")
    assert "0 件を既読にしました。" in client.get(loc).text
    assert "0 件を既読にしました。" not in client.get(loc.replace("&sig=", "&sig=x")).text


# --- 3. 長すぎる入力 -----------------------------------------------------------------

def test_overlong_username_is_not_recorded_or_checked(client, db, monkeypatch):
    make_user(db)
    scrypt = _Calls(auth.verify_password_or_dummy)
    monkeypatch.setattr(auth, "verify_password_or_dummy", scrypt)
    for name in ("A" * (auth.LOGIN_USERNAME_MAX + 1), "B" * 200000):
        r = _login_post(client, username=name)
        assert r.status_code == 200 and BAD_LOGIN in r.text and name not in r.text
    assert scrypt.calls == 0
    assert db.one("SELECT COUNT(*) AS n FROM login_failures")["n"] == 0
    # 上限ちょうどまでは、これまでどおり確かめて記録する
    r = _login_post(client, username="C" * auth.LOGIN_USERNAME_MAX)
    assert r.status_code == 200 and BAD_LOGIN in r.text and scrypt.calls == 1
    row = db.one("SELECT MAX(LENGTH(username)) AS m, COUNT(*) AS n FROM login_failures")
    assert (row["m"], row["n"]) == (auth.LOGIN_USERNAME_MAX, 1)


def test_overlong_password_is_not_recorded_or_checked(client, db, monkeypatch):
    make_user(db)
    scrypt = _Calls(auth.verify_password_or_dummy)
    monkeypatch.setattr(auth, "verify_password_or_dummy", scrypt)
    r = _login_post(client, password="p" * (auth.PASSWORD_MAX + 1))
    assert r.status_code == 200 and BAD_LOGIN in r.text
    assert scrypt.calls == 0 and "kiji_session" not in client.cookies
    assert db.one("SELECT COUNT(*) AS n FROM login_failures")["n"] == 0
    assert db.one("SELECT failed_logins FROM users WHERE username = 'sato'")["failed_logins"] == 0
    assert _login_post(client).status_code == 303 and scrypt.calls == 1


def test_new_password_length_is_capped():
    assert auth.validate_new_password("x" * auth.PASSWORD_MAX) is None
    assert "文字以内" in auth.validate_new_password("x" * (auth.PASSWORD_MAX + 1))
    assert auth.validate_new_password("short") is not None


def test_password_change_rejects_overlong_values(client, db, monkeypatch):
    make_user(db)
    _login_post(client)
    csrf = _csrf(client)
    before = db.one("SELECT password_hash FROM users WHERE username = 'sato'")["password_hash"]
    long_pw = "n" * (auth.PASSWORD_MAX + 1)
    # 新しいパスワードが長すぎる(このまま通すと、次からログインできなくなる)
    r = client.post("/password", data={"current": PW, "new": long_pw, "confirm": long_pw, "csrf": csrf})
    assert r.status_code == 200 and "文字以内" in r.text
    assert db.one("SELECT password_hash FROM users WHERE username = 'sato'")["password_hash"] == before
    # 現在のパスワードが長すぎる: 照合せず、失敗にも数えない
    scrypt = _Calls(auth.verify_password)
    monkeypatch.setattr(auth, "verify_password", scrypt)
    r = client.post("/password", data={"current": long_pw, "new": "another-pass-22", "confirm": "another-pass-22",
                                       "csrf": csrf})
    assert r.status_code == 200 and "現在のパスワードが違います。" in r.text and scrypt.calls == 0
    assert db.one("SELECT COALESCE(SUM(count), 0) AS n FROM login_failures")["n"] == 0
    assert db.one("SELECT failed_logins FROM users WHERE username = 'sato'")["failed_logins"] == 0
    assert db.one("SELECT password_hash FROM users WHERE username = 'sato'")["password_hash"] == before


def test_reauth_rejects_overlong_values_without_counting(client, db, monkeypatch):
    """設定画面・管理画面の本人確認(twofa_web.reauth)も、長すぎる値は照合しない。"""
    uid = make_user(db)
    _login_post(client)
    csrf = _csrf(client)
    scrypt = _Calls(auth.verify_password)
    monkeypatch.setattr(auth, "verify_password", scrypt)
    long_pw = "p" * (auth.PASSWORD_MAX + 1)
    r = client.post("/settings/2fa/setup", data={"password": long_pw, "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303 and "パスワードが違います。" in client.get(r.headers["location"]).text
    assert twofa.pending_secret(db, uid) is None
    r = client.post("/admin/users/create", data={"username": "taro", "password": long_pw, "csrf": csrf},
                    follow_redirects=False)
    assert r.status_code == 303 and "パスワードが違います。" in client.get(r.headers["location"]).text
    assert db.one("SELECT 1 FROM users WHERE username = 'taro'") is None
    assert scrypt.calls == 0
    assert db.one("SELECT COUNT(*) AS n FROM login_failures")["n"] == 0
    assert db.one("SELECT failed_logins FROM users WHERE id = ?", (uid,))["failed_logins"] == 0


# --- 4. 送信元ごとの制限・ロック ------------------------------------------------------

def test_throttle_unit(now):
    t = auth.LoginThrottle(limit=3, window=timedelta(minutes=10))
    assert [t.begin("192.0.2.1") for _ in range(4)] == [True, True, True, False]
    assert t.retry_after("192.0.2.1") == 600 and t.retry_after("192.0.2.2") == 0
    assert t.begin("192.0.2.2")  # 別の送信元は別に数える
    # 断られた試行は数えない(時間窓がいつまでも延びない)
    now.advance(minutes=9)
    assert not t.begin("192.0.2.1") and t.retry_after("192.0.2.1") == 60
    now.advance(minutes=1)
    assert t.begin("192.0.2.1")
    # 合った試行は予約を返す(それまでの失敗は残る)
    t2 = auth.LoginThrottle(limit=3, window=timedelta(minutes=10))
    for _ in range(10):
        assert t2.begin("192.0.2.9")
        t2.succeeded("192.0.2.9")
    assert t2.begin("192.0.2.9") and t2.begin("192.0.2.9")
    assert t2.begin("192.0.2.9")
    t2.succeeded("192.0.2.9")
    assert t2.begin("192.0.2.9") and not t2.begin("192.0.2.9")
    t2.succeeded("203.0.113.1")  # 記録の無い送信元でも落ちない


def test_throttle_groups_ipv6_by_64_and_normalizes(now):
    assert auth.client_key("2001:db8:1:2:aaaa::1") == auth.client_key("2001:db8:1:2:bbbb::2") == "2001:db8:1:2::/64"
    assert auth.client_key("2001:db8:1:3::1") != auth.client_key("2001:db8:1:2::1")
    assert auth.client_key("::ffff:192.0.2.7") == auth.client_key("192.0.2.7") == "192.0.2.7"
    assert auth.client_key(None) == auth.client_key("") == "-"
    assert auth.client_key("testclient") == "testclient" and len(auth.client_key("x" * 500)) == 64
    t = auth.LoginThrottle(limit=2)
    assert t.begin("2001:db8:1:2::1") and t.begin("2001:db8:1:2:ffff::9") and not t.begin("2001:db8:1:2:1234::5")


def test_throttle_memory_is_bounded(now):
    t = auth.LoginThrottle(limit=2, window=timedelta(minutes=10), max_clients=50)
    for i in range(500):
        assert t.begin(f"198.51.{i // 250}.{i % 250}")
        now.advance(seconds=1)
    assert len(t._failures) <= 50
    # 時間窓を過ぎた記録は、次に見たときに消える
    now.advance(minutes=11)
    assert t.begin("192.0.2.1") and t.retry_after("198.51.1.249") == 0
    t._prune(auth._now())
    assert set(t._failures) == {"192.0.2.1"}


def test_login_is_throttled_per_client_ip(app, db, now, monkeypatch):
    """同じ送信元からの失敗が続いたら、名前を変えても、パスワードを確かめずに 429 で断る。"""
    uid = make_user(db)
    scrypt = _Calls(auth.verify_password_or_dummy)
    monkeypatch.setattr(auth, "verify_password_or_dummy", scrypt)
    bad = TestClient(app, base_url=BASE, client=("198.51.100.7", 40000))
    for i in range(auth.IP_MAX_FAILURES):
        r = _login_post(bad, username=f"nobody{i}", password="wrong-password")
        assert r.status_code == 200 and BAD_LOGIN in r.text
    assert scrypt.calls == auth.IP_MAX_FAILURES
    rows = db.one("SELECT COUNT(*) AS n FROM login_failures")["n"]

    r = _login_post(bad, username="nobody-next", password="wrong-password")
    assert r.status_code == 429 and "試行が多すぎます" in r.text and int(r.headers["retry-after"]) == 600
    # 正しいパスワードでも、制限中は確かめない(セッションも作らない)
    r = _login_post(bad)
    assert r.status_code == 429 and "kiji_session" not in bad.cookies
    assert scrypt.calls == auth.IP_MAX_FAILURES
    assert db.one("SELECT COUNT(*) AS n FROM login_failures")["n"] == rows
    assert db.one("SELECT 1 FROM login_failures WHERE username IN ('sato', 'nobody-next')") is None
    assert _sessions(db, uid) == 0

    # ほかの送信元は影響を受けない
    good = TestClient(app, base_url=BASE, client=("203.0.113.9", 40000))
    assert _login_post(good).status_code == 303
    # 時間がたてば、また試せる
    now.advance(minutes=10, seconds=1)
    assert _login_post(bad).status_code == 303


def test_successful_logins_are_not_throttled(app, db):
    make_user(db)
    for _ in range(auth.IP_MAX_FAILURES + 5):
        c = TestClient(app, base_url=BASE)
        assert _login_post(c).status_code == 303


def test_successful_login_does_not_reset_ip_failures(app, db, now):
    """自分のアカウントでログインして、送信元の失敗の回数を戻すことはできない。"""
    make_user(db)
    c = TestClient(app, base_url=BASE)
    for i in range(auth.IP_MAX_FAILURES - 1):
        _login_post(c, username=f"nobody{i}", password="wrong-password")
    assert _login_post(c).status_code == 303
    c.cookies.clear()
    assert _login_post(c, username="nobody-x", password="wrong-password").status_code == 200
    assert _login_post(c, username="nobody-y", password="wrong-password").status_code == 429


def test_overlong_and_locked_attempts_count_toward_ip_throttle(app, db, now):
    make_user(db)
    c = TestClient(app, base_url=BASE)
    for _ in range(auth.MAX_FAILURES):
        _login_post(c, password="wrong-password")
    assert auth.is_locked(db, "sato")
    for _ in range(10):
        assert _login_post(c).status_code == 200  # ロック中
    for _ in range(auth.IP_MAX_FAILURES - auth.MAX_FAILURES - 10):
        assert _login_post(c, username="x" * 500).status_code == 200
    assert _login_post(c, username="x" * 500).status_code == 429


def test_attempts_while_locked_do_not_extend_or_escalate_lock(app, db, now):
    """ロック中に(誰かが)試し続けても、ロックの終わり・段階・回数・お知らせ用の回数は変わらない。"""
    uid = make_user(db)
    c = TestClient(app, base_url=BASE)
    for _ in range(auth.MAX_FAILURES):
        _login_post(c, password="wrong-password")
    assert auth.is_locked(db, "sato")
    before = dict(db.one("SELECT * FROM login_failures WHERE username = 'sato'"))
    failed = db.one("SELECT failed_logins, failed_login_at FROM users WHERE id = ?", (uid,))
    assert before["lock_level"] == 1 and failed["failed_logins"] == auth.MAX_FAILURES
    csrf_user = TestClient(app, base_url=BASE, client=("203.0.113.5", 40000))
    for i in range(12):
        now.advance(seconds=30)
        r = _login_post(csrf_user, password="wrong-password" if i % 2 else PW)
        assert r.status_code == 200 and "しばらく待って" in r.text
    assert dict(db.one("SELECT * FROM login_failures WHERE username = 'sato'")) == before
    assert tuple(db.one("SELECT failed_logins, failed_login_at FROM users WHERE id = ?", (uid,))) == tuple(failed)
    # 元のロックの時間(15 分)が過ぎれば、正しいパスワードで入れる
    now.advance(minutes=auth.LOCK_MINUTES)
    assert _login_post(csrf_user).status_code == 303


# --- 5. 古いセッション ---------------------------------------------------------------

def test_password_relogin_deletes_old_session(client, db):
    a = make_user(db)
    b = make_user(db, "suzuki", admin=False)
    _login_post(client)
    old = client.cookies.get("kiji_session")
    assert _login_post(client).status_code == 303
    assert client.cookies.get("kiji_session") != old and _sessions(db, a) == 1
    assert auth.load_session(db, old) is None
    # 別の利用者としてログインし直したときも、前の利用者のセッションを残さない
    old = client.cookies.get("kiji_session")
    assert _login_post(client, username="suzuki").status_code == 303
    assert _sessions(db, a) == 0 and _sessions(db, b) == 1 and auth.load_session(db, old) is None


def test_failed_login_keeps_current_session(client, db):
    a = make_user(db)
    _login_post(client)
    assert _login_post(client, password="wrong-password").status_code == 200
    assert _sessions(db, a) == 1 and client.get("/settings", follow_redirects=False).status_code == 200


def test_other_devices_keep_their_sessions(app, db):
    a = make_user(db)
    c1, c2 = TestClient(app, base_url=BASE), TestClient(app, base_url=BASE)
    _login_post(c1)
    _login_post(c2)
    assert _login_post(c1).status_code == 303
    assert _sessions(db, a) == 2 and c2.get("/settings", follow_redirects=False).status_code == 200


def test_2fa_relogin_deletes_old_session(settings, db, clock):
    c = TestClient(create_app(settings, db))
    _, secret, _ = _enabled_user(c, db, clock)
    make_user(db, "suzuki", admin=False)
    _login_plain(c, "suzuki")
    old = c.cookies.get("kiji_session")
    before = _sessions(db)  # 2 段階認証を有効にしたときのセッション(Cookie は捨てた)も残っている
    # パスワードの段階ではまだ消さない(2 段階目が済むまで、今のログイン状態はそのまま)
    assert _password_login(c).headers["location"] == "/login/2fa"
    assert auth.load_session(db, old) is not None
    # ログイン中は 2 段階目の画面を出さないので、確認待ちのフォームの CSRF は DB から作れない。
    # Cookie の確認待ちに対応するフォームの値を、ログインしていない別のクライアントで読む
    probe = TestClient(c.app)
    probe.cookies.set("kiji_2fa", c.cookies.get("kiji_2fa"))
    csrf = _challenge_csrf(probe)
    r = c.post("/login/2fa", data={"code": twofa.totp(secret), "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303 and c.cookies.get("kiji_session") != old
    assert auth.load_session(db, old) is None and _sessions(db) == before
    assert db.one("SELECT COUNT(*) AS n FROM sessions s JOIN users u ON u.id = s.user_id "
                  "WHERE u.username = 'suzuki'")["n"] == 0


def test_passkey_relogin_deletes_old_session(pk_settings, db):
    c = TestClient(create_app(pk_settings, db), base_url=PK_ORIGIN)
    uid, authn = _registered(c, db)
    make_user(db, "suzuki", admin=False)
    assert c.post("/login", data={"username": "suzuki", "password": PW}, follow_redirects=False).status_code == 303
    old = c.cookies.get("kiji_session")
    before = _sessions(db)
    r = _passkey_login(c, authn)
    assert r.status_code == 200, r.text
    assert c.cookies.get("kiji_session") != old and auth.load_session(db, old) is None
    assert _sessions(db) == before and _sessions(db, uid) >= 1
