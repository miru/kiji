"""パスキー(WebAuthn)の試験。ソフトウェアで作った認証器(SoftAuthenticator)で、ブラウザの代わりに応答を作る。"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import re

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from newsreader import __main__ as cli
from newsreader import auth, passkey, twofa
from newsreader.app import create_app

from .conftest import make_user

PW = "correct-horse-1"
ORIGIN = "https://kiji.example.ts.net"
RP_ID = "kiji.example.ts.net"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class SoftAuthenticator:
    """ES256 の鍵を 1 つ持つ、試験用の認証器。"""

    def __init__(self, counter: bool = False):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(16)
        self.user_handle: bytes | None = None
        self.counter = counter
        self.sign_count = 0

    def _cose(self) -> bytes:
        n = self.key.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})

    @staticmethod
    def _flags(uv: bool, at: bool = False, synced: bool = True) -> int:
        f = 0x01 | (0x04 if uv else 0) | (0x40 if at else 0)
        if synced:
            f |= 0x08 | 0x10  # BE・BS(同期されるパスキー)
        return f

    def create(self, options: dict, *, origin: str = ORIGIN, rp_id: str | None = None, uv: bool = True,
               ctype: str = "webauthn.create") -> dict:
        rp_id = rp_id or options["rp"]["id"]
        self.user_handle = unb64(options["user"]["id"])
        client_data = json.dumps({"type": ctype, "challenge": options["challenge"], "origin": origin,
                                  "crossOrigin": False}).encode()
        auth_data = (hashlib.sha256(rp_id.encode()).digest() + bytes([self._flags(uv, at=True)])
                     + self.sign_count.to_bytes(4, "big") + bytes(16)
                     + len(self.cred_id).to_bytes(2, "big") + self.cred_id + self._cose())
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64(client_data), "attestationObject": b64(att),
                             "transports": ["internal", "hybrid"]},
                "clientExtensionResults": {}}

    def get(self, options: dict, *, origin: str = ORIGIN, rp_id: str | None = None, uv: bool = True,
            user_handle: bytes | None | str = "own", sign_count: int | None = None,
            challenge: str | None = None) -> dict:
        rp_id = rp_id or options["rpId"]
        if self.counter:
            self.sign_count += 1
        count = self.sign_count if sign_count is None else sign_count
        client_data = json.dumps({"type": "webauthn.get", "challenge": challenge or options["challenge"],
                                  "origin": origin, "crossOrigin": False}).encode()
        auth_data = hashlib.sha256(rp_id.encode()).digest() + bytes([self._flags(uv)]) + count.to_bytes(4, "big")
        sig = self.key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        handle = self.user_handle if user_handle == "own" else user_handle
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64(client_data), "authenticatorData": b64(auth_data),
                             "signature": b64(sig), "userHandle": b64(handle) if handle else None},
                "clientExtensionResults": {}}


# --- 試験の準備 -------------------------------------------------------------------

@pytest.fixture
def pk_settings(settings):
    return dataclasses.replace(settings, passkey_origins=(ORIGIN,), passkey_rp_id=RP_ID)


@pytest.fixture
def client(pk_settings, db):
    return TestClient(create_app(pk_settings, db), base_url=ORIGIN)


def _csrf(client) -> str:
    return re.search(r'name="csrf-token" content="([^"]+)"', client.get("/settings").text).group(1)


def _login(client, username="sato", password=PW):
    r = client.post("/login", data={"username": username, "password": password, "next": "/"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/", r.text
    return _csrf(client)


def _post_json(client, path, body, csrf=None):
    headers = {"Content-Type": "application/json"}
    if csrf:
        headers["X-CSRF-Token"] = csrf
    return client.post(path, content=json.dumps(body), headers=headers, follow_redirects=False)


def _register(client, csrf, authn: SoftAuthenticator, *, name="自宅の PC", password=PW, code=None, **create_kw):
    r = _post_json(client, "/settings/passkeys/options", {"name": name, "password": password, "code": code}, csrf)
    assert r.status_code == 200, r.text
    opts = r.json()
    return _post_json(client, "/settings/passkeys/register", {"credential": authn.create(opts, **create_kw)}, csrf)


def _registered(client, db, username="sato", admin=True, **kw) -> tuple[int, SoftAuthenticator]:
    uid = make_user(db, username, admin=admin)
    csrf = _login(client, username)
    authn = SoftAuthenticator(**kw)
    r = _register(client, csrf, authn)
    assert r.status_code == 200, r.text
    client.cookies.clear()
    return uid, authn


def _login_options(client, next_url="/"):
    r = _post_json(client, "/login/passkey/options", {"next": next_url})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    return r.json()


def _passkey_login(client, authn, next_url="/", **get_kw):
    opts = _login_options(client, next_url)
    return _post_json(client, "/login/passkey", {"credential": authn.get(opts, **get_kw)})


def _logged_in(client) -> bool:
    r = client.get("/settings", follow_redirects=False)
    return r.status_code == 200


# --- 設定値 -----------------------------------------------------------------------

@pytest.mark.parametrize("raw, rp, expected", [
    ("https://kiji.example.ts.net", "", (("https://kiji.example.ts.net",), "kiji.example.ts.net")),
    ("https://KIJI.example.ts.net:443/", "", (("https://kiji.example.ts.net",), "kiji.example.ts.net")),
    ("https://a.example.jp:8443", "", (("https://a.example.jp:8443",), "a.example.jp")),
    ("http://localhost:8000", "", (("http://localhost:8000",), "localhost")),
    ("https://a.example.jp, https://b.example.jp", "example.jp",
     (("https://a.example.jp", "https://b.example.jp"), "example.jp")),
    ("", "", ((), "")),
    ("http://kiji.example.ts.net", "", ((), "")),           # localhost 以外の http
    ("https://100.64.1.2", "", ((), "")),                    # IP アドレス
    ("https://[::1]:8000", "", ((), "")),
    ("https://kiji.example.ts.net/kiji", "", ((), "")),      # パス
    ("https://kiji.example.ts.net?x=1", "", ((), "")),
    ("https://user@kiji.example.ts.net", "", ((), "")),
    ("ftp://kiji.example.ts.net", "", ((), "")),
    ("https://a.example.jp, https://b.example.jp", "", ((), "")),   # RP ID が b を含まない
    ("https://a.example.jp", "other.jp", ((), "")),
    ("https://a.example.jp", "1.2.3.4", ((), "")),
    ("https://evil-example.jp", "example.jp", ((), "")),     # 接尾辞だがサブドメインではない
    ("https://kiji.example.ts.net.", "", ((), "")),          # 末尾の .
    ("https://kiji.example.ts.net", "net", ((), "")),        # 1 つのラベルだけの RP ID
    ("https://kiji..example.ts.net", "", ((), "")),
])
def test_parse_config(raw, rp, expected):
    assert passkey.parse_config(raw, rp) == expected


def test_load_settings_reads_env(monkeypatch, tmp_path):
    from newsreader.config import load_settings
    monkeypatch.setenv("NEWS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NEWS_PASSKEY_ORIGIN", "https://kiji.example.ts.net")
    s = load_settings()
    assert s.passkey_origins == ("https://kiji.example.ts.net",) and s.passkey_rp_id == "kiji.example.ts.net"
    monkeypatch.setenv("NEWS_PASSKEY_ORIGIN", "http://192.168.0.2:8000")
    s = load_settings()
    assert s.passkey_origins == () and not passkey.available(s)


# --- 設定されていないとき ---------------------------------------------------------

def test_unavailable_hides_everything(settings, db):
    c = TestClient(create_app(settings, db), base_url=ORIGIN)
    assert "パスキーでログイン" not in c.get("/login").text
    assert _post_json(c, "/login/passkey/options", {"next": "/"}).status_code == 404
    assert _post_json(c, "/login/passkey", {"credential": {}}).status_code == 404
    make_user(db)
    csrf = _login(c)
    page = c.get("/settings/passkeys").text
    assert "使えません" in page and "NEWS_PASSKEY_ORIGIN=https://kiji.example.ts.net" in page
    r = _post_json(c, "/settings/passkeys/options", {"password": PW}, csrf)
    assert r.status_code == 400 and "NEWS_PASSKEY_ORIGIN" in r.json()["error"]


# --- 登録 ---------------------------------------------------------------------------

def test_register_and_login_without_username(client, db):
    uid, authn = _registered(client, db)
    row = db.one("SELECT * FROM passkeys WHERE user_id = ?", (uid,))
    assert row["name"] == "自宅の PC" and row["rp_id"] == RP_ID and row["multi_device"] == 1
    assert json.loads(row["transports"]) == ["internal", "hybrid"]
    # 利用者の ID はユーザー名や連番ではなく、ランダムな 32 バイト
    handle = db.one("SELECT passkey_handle FROM users WHERE id = ?", (uid,))["passkey_handle"]
    assert len(unb64(handle)) == 32 and authn.user_handle == unb64(handle)

    page = client.get("/login").text
    assert "パスキーでログイン" in page and "passkey.js?v=25" in page
    opts = _login_options(client, "/settings")
    assert opts["allowCredentials"] == [] and opts["userVerification"] == "required" and opts["rpId"] == RP_ID
    r = _post_json(client, "/login/passkey", {"credential": authn.get(opts)})
    assert r.status_code == 200, r.text
    assert r.json() == {"redirect": "/settings"}
    assert "kiji_session" in r.headers["set-cookie"]
    assert _logged_in(client)
    assert db.one("SELECT last_used_at FROM passkeys WHERE user_id = ?", (uid,))["last_used_at"]


def test_registration_options_shape(client, db):
    make_user(db)
    csrf = _login(client)
    r = _post_json(client, "/settings/passkeys/options", {"name": "x", "password": PW}, csrf)
    o = r.json()
    assert r.headers["cache-control"] == "no-store"
    assert o["rp"] == {"id": RP_ID, "name": "kiji"}
    assert o["user"]["name"] == "sato"
    assert o["authenticatorSelection"]["residentKey"] == "required"
    assert o["authenticatorSelection"]["userVerification"] == "required"
    assert o["attestation"] == "none" and o["excludeCredentials"] == []


def test_register_requires_csrf_password_and_code(client, db, monkeypatch):
    uid = make_user(db)
    csrf = _login(client)
    authn = SoftAuthenticator()
    # CSRF トークンなし・違う
    assert _post_json(client, "/settings/passkeys/options", {"password": PW}).status_code == 403
    assert _post_json(client, "/settings/passkeys/options", {"password": PW}, "wrong").status_code == 403
    # パスワード違いはログイン失敗に数える
    r = _post_json(client, "/settings/passkeys/options", {"password": "nope"}, csrf)
    assert r.status_code == 400 and "パスワード" in r.json()["error"]
    assert db.one("SELECT count FROM login_failures WHERE username = 'sato'")["count"] == 1
    # フォームでは送れない(application/json だけ)
    r = client.post("/settings/passkeys/options", data={"password": PW}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 415
    # 2 段階認証が有効ならコードも要る
    db.execute("UPDATE users SET totp_enabled = 1, totp_secret = ? WHERE id = ?", (twofa.generate_secret(), uid))
    r = _post_json(client, "/settings/passkeys/options", {"password": PW, "code": ""}, csrf)
    assert r.status_code == 400 and "コード" in r.json()["error"]
    secret = db.one("SELECT totp_secret FROM users WHERE id = ?", (uid,))["totp_secret"]
    r = _register(client, csrf, authn, code=twofa.totp(secret))
    assert r.status_code == 200, r.text
    assert passkey.count_for_user(db, uid) == 1


def test_register_rejects_bad_responses(client, db):
    uid = make_user(db)
    csrf = _login(client)
    for kw in ({"uv": False}, {"origin": "https://evil.example"}, {"rp_id": "evil.example"},
               {"ctype": "webauthn.get"}):
        r = _register(client, csrf, SoftAuthenticator(), **kw)
        assert r.status_code == 400, kw
        assert "確かめられませんでした" in r.json()["error"]
    assert passkey.count_for_user(db, uid) == 0


def test_register_challenge_is_single_use_and_bound_to_session(client, pk_settings, db):
    uid = make_user(db)
    csrf = _login(client)
    authn = SoftAuthenticator()
    opts = _post_json(client, "/settings/passkeys/options", {"password": PW}, csrf).json()
    cred = authn.create(opts)
    # 同じ利用者の別のセッション(別の端末)からは、このチャレンジで登録できない
    other = TestClient(create_app(pk_settings, db), base_url=ORIGIN)
    other_csrf = _login(other)
    r = _post_json(other, "/settings/passkeys/register", {"credential": cred}, other_csrf)
    assert r.status_code == 400 and "有効期限" in r.json()["error"]
    # 別の利用者からも使えない
    make_user(db, "suzuki", admin=False)
    third = TestClient(create_app(pk_settings, db), base_url=ORIGIN)
    r = _post_json(third, "/settings/passkeys/register", {"credential": cred}, _login(third, "suzuki"))
    assert r.status_code == 400
    # 始めたセッションでは 1 回だけ使える
    assert _post_json(client, "/settings/passkeys/register", {"credential": cred}, csrf).status_code == 200
    r = _post_json(client, "/settings/passkeys/register", {"credential": cred}, csrf)
    assert r.status_code == 400 and "有効期限" in r.json()["error"]
    assert passkey.count_for_user(db, uid) == 1


def test_register_requires_login_and_returns_401(client):
    assert _post_json(client, "/settings/passkeys/options", {"password": PW}).status_code == 401
    assert _post_json(client, "/settings/passkeys/register", {"credential": {}}).status_code == 401
    r = client.get("/settings/passkeys", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_register_challenge_expires(client, db, monkeypatch):
    make_user(db)
    csrf = _login(client)
    authn = SoftAuthenticator()
    opts = _post_json(client, "/settings/passkeys/options", {"password": PW}, csrf).json()
    db.execute("UPDATE passkey_challenges SET expires_at = '2000-01-01T00:00:00+00:00'")
    r = _post_json(client, "/settings/passkeys/register", {"credential": authn.create(opts)}, csrf)
    assert r.status_code == 400 and "有効期限" in r.json()["error"]


def test_duplicate_and_limit(client, db, monkeypatch):
    uid = make_user(db)
    csrf = _login(client)
    authn = SoftAuthenticator()
    assert _register(client, csrf, authn).status_code == 200
    # 同じ認証器は excludeCredentials に入り、それでも送られたら断る
    opts = _post_json(client, "/settings/passkeys/options", {"password": PW}, csrf).json()
    assert [c["id"] for c in opts["excludeCredentials"]] == [b64(authn.cred_id)]
    r = _post_json(client, "/settings/passkeys/register", {"credential": authn.create(opts)}, csrf)
    assert r.status_code == 400 and "すでに登録" in r.json()["error"]
    monkeypatch.setattr(passkey, "MAX_PER_USER", 2)
    assert _register(client, csrf, SoftAuthenticator()).status_code == 200
    r = _post_json(client, "/settings/passkeys/options", {"password": PW}, csrf)
    assert r.status_code == 400 and "2 個まで" in r.json()["error"]
    assert passkey.count_for_user(db, uid) == 2


def test_name_is_cleaned_and_escaped(client, db):
    uid = make_user(db)
    csrf = _login(client)
    r = _register(client, csrf, SoftAuthenticator(), name="<script>alert(1)</script>\n" + "x" * 100)
    assert r.status_code == 200
    name = db.one("SELECT name FROM passkeys WHERE user_id = ?", (uid,))["name"]
    assert len(name) == passkey.NAME_MAX and "\n" not in name
    page = client.get("/settings/passkeys").text
    assert "<script>alert(1)" not in page and "&lt;script&gt;" in page


def test_body_limits(client, db):
    make_user(db)
    csrf = _login(client)
    big = {"password": PW, "name": "x" * (passkey.BODY_MAX + 10)}
    assert _post_json(client, "/settings/passkeys/options", big, csrf).status_code == 413
    r = client.post("/login/passkey", content=b"[1,2]", headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    r = client.post("/login/passkey", content=b"{bad", headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    r = client.post("/login/passkey/options", content=b"{}", headers={"Content-Type": "text/plain"})
    assert r.status_code == 415


# --- ログイン -----------------------------------------------------------------------

def test_login_challenge_is_single_use(client, db):
    _, authn = _registered(client, db)
    opts = _login_options(client)
    token = client.cookies.get("kiji_pk")
    cred = authn.get(opts)
    assert _post_json(client, "/login/passkey", {"credential": cred}).status_code == 200
    client.cookies.clear()
    # 同じ応答を、同じ Cookie を戻してもう一度送っても通らない
    client.cookies.set("kiji_pk", token)
    r = _post_json(client, "/login/passkey", {"credential": cred})
    assert r.status_code == 400 and "有効期限" in r.json()["error"]
    assert not _logged_in(client)


def test_login_options_write_nothing_to_db(client, db):
    _registered(client, db)
    for _ in range(30):
        _post_json(client, "/login/passkey/options", {"next": "/"})
    assert db.one("SELECT COUNT(*) AS n FROM passkey_challenges")["n"] == 0
    assert db.one("SELECT COUNT(*) AS n FROM passkey_used_challenges")["n"] == 0
    # でたらめな Cookie で送っても DB には書かない
    client.cookies.clear()
    client.cookies.set("kiji_pk", "abc.def")
    assert _post_json(client, "/login/passkey", {"credential": SoftAuthenticator().get(
        {"challenge": b64(b"x" * 32), "rpId": RP_ID})}).status_code == 400
    assert db.one("SELECT COUNT(*) AS n FROM passkey_used_challenges")["n"] == 0


def test_login_cookie_cannot_be_forged(client, db):
    _, authn = _registered(client, db)
    opts = _login_options(client, "/settings")
    payload, sig = client.cookies.get("kiji_pk").split(".")
    body = json.loads(unb64(payload))
    body["n"] = "/admin"
    forged = b64(json.dumps(body, separators=(",", ":")).encode()) + "." + sig
    client.cookies.clear()
    client.cookies.set("kiji_pk", forged)
    r = _post_json(client, "/login/passkey", {"credential": authn.get(opts)})
    assert r.status_code == 400 and not _logged_in(client)


def test_login_requires_challenge_cookie(client, db):
    _, authn = _registered(client, db)
    opts = _login_options(client)
    client.cookies.clear()  # 別のブラウザ(Cookie なし)から送られた応答
    r = _post_json(client, "/login/passkey", {"credential": authn.get(opts)})
    assert r.status_code == 400 and not _logged_in(client)


def test_login_challenge_cookie_attributes(client, db):
    _registered(client, db)
    r = _post_json(client, "/login/passkey/options", {"next": "/"})
    cookie = r.headers["set-cookie"].lower()
    assert "kiji_pk=" in cookie and "httponly" in cookie and "samesite=strict" in cookie
    assert "max-age=300" in cookie


def test_login_challenge_expires(client, db, monkeypatch):
    _, authn = _registered(client, db)
    opts = _login_options(client)
    now = passkey._epoch()
    monkeypatch.setattr(passkey, "_epoch", lambda: now + passkey.CHALLENGE_SECONDS + 1)
    r = _post_json(client, "/login/passkey", {"credential": authn.get(opts)})
    assert r.status_code == 400 and not _logged_in(client)


def _bad_login(client, db, **kw):
    _, authn = _registered(client, db)
    r = _passkey_login(client, authn, **kw)
    return r


@pytest.mark.parametrize("kw", [
    {"uv": False},                              # 本人確認(生体認証・PIN)なし
    {"origin": "https://evil.example"},         # 別のサイトで作られた応答
    {"origin": "http://kiji.example.ts.net"},   # https でない
    {"rp_id": "evil.example"},
    {"user_handle": None},                      # userHandle なし
    {"user_handle": b"\x00" * 32},              # 別の利用者の ID
    {"challenge": b64(b"\x01" * 32)},           # 別のチャレンジへの署名
])
def test_login_rejects(client, db, kw):
    r = _bad_login(client, db, **kw)
    assert r.status_code == 400, kw
    assert "kiji_session" not in r.headers.get("set-cookie", "")
    assert not _logged_in(client)


def test_bad_signature_rejected(client, db):
    _, authn = _registered(client, db)
    opts = _login_options(client)
    cred = authn.get(opts)
    other = SoftAuthenticator()  # 同じ ID で別の鍵の署名
    other.cred_id, other.user_handle = authn.cred_id, authn.user_handle
    forged = other.get(opts)
    r = _post_json(client, "/login/passkey", {"credential": forged})
    assert r.status_code == 400 and not _logged_in(client)
    assert cred  # 正しい応答はまだ送っていない


def test_handle_of_other_user_rejected(client, pk_settings, db):
    """利用者 B のパスキーで、利用者 A の userHandle を名乗ってもログインできない。"""
    _, a = _registered(client, db, "sato")
    b_id, b = _registered(client, db, "suzuki", admin=False)
    r = _passkey_login(client, b, user_handle=a.user_handle)
    assert r.status_code == 400 and not _logged_in(client)
    r = _passkey_login(client, b)
    assert r.status_code == 200
    me = client.get("/settings").text
    assert f'name="kiji-user" content="{b_id}"' in me


def test_unknown_and_deleted_passkey(client, db):
    uid, authn = _registered(client, db)
    r = _passkey_login(client, SoftAuthenticator())
    assert r.status_code == 400 and "登録されていない" in r.json()["error"]
    pid = db.one("SELECT id FROM passkeys WHERE user_id = ?", (uid,))["id"]
    csrf = _login(client)
    # 本人確認(パスワード)が要る
    r = client.post(f"/settings/passkeys/{pid}/delete", data={"csrf": csrf}, follow_redirects=False)
    assert "error=" in r.headers["location"] and passkey.count_for_user(db, uid) == 1
    r = client.post(f"/settings/passkeys/{pid}/delete", data={"csrf": csrf, "password": PW}, follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    client.cookies.clear()
    r = _passkey_login(client, authn)
    assert r.status_code == 400 and not _logged_in(client)


def test_inactive_user_cannot_login(client, db):
    uid, authn = _registered(client, db)
    db.execute("UPDATE users SET is_active = 0 WHERE id = ?", (uid,))
    r = _passkey_login(client, authn)
    assert r.status_code == 400 and not _logged_in(client)


def test_sign_count_regression_rejected(client, db):
    _, authn = _registered(client, db, counter=True)
    assert _passkey_login(client, authn).status_code == 200
    assert _passkey_login(client, authn).status_code == 200
    client.cookies.clear()
    # 複製された認証器(回数が巻き戻った)は断る
    r = _passkey_login(client, authn, sign_count=1)
    assert r.status_code == 400 and not _logged_in(client)
    assert db.one("SELECT sign_count FROM passkeys")["sign_count"] == 2


def test_rp_id_change_makes_old_passkeys_unusable(client, pk_settings, db):
    _, authn = _registered(client, db)
    moved = dataclasses.replace(pk_settings, passkey_origins=("https://news.example.jp",),
                                passkey_rp_id="news.example.jp")
    c2 = TestClient(create_app(moved, db), base_url="https://news.example.jp")
    r = _passkey_login(c2, authn, origin="https://news.example.jp")
    assert r.status_code == 400 and "別のアドレス" in r.json()["error"]
    csrf = _login(c2)
    assert "使えません" in c2.get("/settings/passkeys").text and csrf


def test_passkey_login_skips_2fa(client, db):
    uid, authn = _registered(client, db)
    db.execute("UPDATE users SET totp_enabled = 1, totp_secret = ? WHERE id = ?", (twofa.generate_secret(), uid))
    r = _passkey_login(client, authn)
    assert r.status_code == 200 and _logged_in(client)


def test_must_change_password_still_applies(client, db):
    uid, authn = _registered(client, db)
    db.execute("UPDATE users SET must_change_password = 1 WHERE id = ?", (uid,))
    assert _passkey_login(client, authn).status_code == 200
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/password"


def test_next_is_sanitized(client, db):
    _, authn = _registered(client, db)
    for bad in ("//evil.example/", "https://evil.example/", "/\\evil.example", "/\t/evil.example/",
                "/\n/evil.example", "/\r\\evil.example", "/\x7f/x"):
        r = _passkey_login(client, authn, next_url=bad)
        assert r.json()["redirect"] == "/"
        client.cookies.clear()


def test_passkey_login_keeps_lock_and_shows_notice(client, db):
    _, authn = _registered(client, db)
    for _ in range(auth.MAX_FAILURES):
        client.post("/login", data={"username": "sato", "password": "wrong", "next": "/"})
    assert auth.is_locked(db, "sato")
    # パスワードはロックされていても、パスキーではログインできる(総当たりの対象はパスワード)
    assert _passkey_login(client, authn).status_code == 200
    assert auth.is_locked(db, "sato")  # パスワードのロックはそのまま
    page = client.get("/").text
    assert "誤りが 5 回" in page


def test_purge_expired_removes_challenges(client, db):
    _, authn = _registered(client, db)
    assert _passkey_login(client, authn).status_code == 200
    csrf = _csrf(client)
    _post_json(client, "/settings/passkeys/options", {"password": PW}, csrf)
    assert db.one("SELECT COUNT(*) AS n FROM passkey_challenges")["n"] == 1
    assert db.one("SELECT COUNT(*) AS n FROM passkey_used_challenges")["n"] == 1
    db.execute("UPDATE passkey_challenges SET expires_at = '2000-01-01T00:00:00+00:00'")
    db.execute("UPDATE passkey_used_challenges SET expires_at = '2000-01-01T00:00:00+00:00'")
    auth.purge_expired(db)
    assert db.one("SELECT COUNT(*) AS n FROM passkey_challenges")["n"] == 0
    assert db.one("SELECT COUNT(*) AS n FROM passkey_used_challenges")["n"] == 0


def test_long_credential_id_rejected(client, db):
    uid = make_user(db)
    csrf = _login(client)
    authn = SoftAuthenticator()
    authn.cred_id = os.urandom(passkey.CREDENTIAL_ID_MAX + 1)
    r = _register(client, csrf, authn)
    assert r.status_code == 400 and passkey.count_for_user(db, uid) == 0
    # 登録できないので、次の追加も普通に始められる
    assert _post_json(client, "/settings/passkeys/options", {"password": PW}, csrf).status_code == 200


def test_restore_clears_passkey_challenges(client, db, tmp_path):
    from newsreader import backup
    make_user(db)
    csrf = _login(client)
    _post_json(client, "/settings/passkeys/options", {"password": PW}, csrf)
    import shutil, sqlite3
    copy = tmp_path / "copy.db"
    with db.connect() as conn:
        conn.execute("PRAGMA wal_checkpoint(FULL)")
    shutil.copy(db.path, copy)
    backup._clear_sessions(copy)
    c = sqlite3.connect(copy)
    assert c.execute("SELECT COUNT(*) FROM passkey_challenges").fetchone()[0] == 0
    c.close()


# --- 削除 ---------------------------------------------------------------------------

def test_cannot_delete_other_users_passkey(client, pk_settings, db):
    uid, _ = _registered(client, db, "sato")
    pid = db.one("SELECT id FROM passkeys WHERE user_id = ?", (uid,))["id"]
    make_user(db, "suzuki", admin=False)
    csrf = _login(client, "suzuki")
    r = client.post(f"/settings/passkeys/{pid}/delete", data={"csrf": csrf, "password": PW},
                    follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert passkey.count_for_user(db, uid) == 1
    # CSRF トークンなしでは消せない
    csrf = _login(client, "sato")
    assert client.post(f"/settings/passkeys/{pid}/delete", data={"password": PW}).status_code == 403
    assert passkey.count_for_user(db, uid) == 1


def test_admin_reset(client, pk_settings, db):
    target, authn = _registered(client, db, "suzuki", admin=False)
    make_user(db, "sato", admin=True)
    victim = TestClient(create_app(pk_settings, db), base_url=ORIGIN)
    assert _passkey_login(victim, authn).status_code == 200
    csrf = _login(client, "sato")
    page = client.get("/admin").text
    assert "パスキー 1" in page and f"/admin/users/{target}/passkeys-reset" in page
    # 管理者本人のパスワードが要る
    r = client.post(f"/admin/users/{target}/passkeys-reset", data={"csrf": csrf, "password": "nope"},
                    follow_redirects=False)
    assert "error=" in r.headers["location"] and passkey.count_for_user(db, target) == 1
    r = client.post(f"/admin/users/{target}/passkeys-reset", data={"csrf": csrf, "password": PW},
                    follow_redirects=False)
    assert "msg=" in r.headers["location"] and passkey.count_for_user(db, target) == 0
    assert not _logged_in(victim)
    # 自分のパスキーは設定画面から
    sato = db.one("SELECT id FROM users WHERE username = 'sato'")["id"]
    r = client.post(f"/admin/users/{sato}/passkeys-reset", data={"csrf": csrf, "password": PW},
                    follow_redirects=False)
    assert "error=" in r.headers["location"]
    # 管理者でない利用者は使えない
    r = victim.post(f"/admin/users/{sato}/passkeys-reset", data={"password": PW}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert passkey.count_for_user(db, sato) == 0


def test_cli_reset_passkeys(client, db, settings, monkeypatch, capsys):
    uid, authn = _registered(client, db)
    monkeypatch.setattr(cli, "settings", settings)
    cli.main(["reset-passkeys", "sato", "--yes"])
    assert "1 個を削除" in capsys.readouterr().out
    assert passkey.count_for_user(db, uid) == 0
    cli.main(["reset-passkeys", "sato", "--yes"])
    assert "登録していません" in capsys.readouterr().out


def test_cli_passkey_check(settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "settings", settings)
    with pytest.raises(SystemExit):
        cli.main(["passkey-check"])
    monkeypatch.setattr(cli, "settings", dataclasses.replace(settings, passkey_origins=(ORIGIN,), passkey_rp_id=RP_ID))
    cli.main(["passkey-check"])
    out = capsys.readouterr().out
    assert ORIGIN in out and RP_ID in out


def test_user_deletion_cascades(client, db):
    uid, _ = _registered(client, db)
    db.execute("DELETE FROM users WHERE id = ?", (uid,))
    assert db.one("SELECT COUNT(*) AS n FROM passkeys")["n"] == 0


def test_delete_logs_out_other_sessions(client, pk_settings, db):
    uid, authn = _registered(client, db)
    lost = TestClient(create_app(pk_settings, db), base_url=ORIGIN)  # なくした端末
    assert _passkey_login(lost, authn).status_code == 200
    csrf = _login(client)
    pid = db.one("SELECT id FROM passkeys WHERE user_id = ?", (uid,))["id"]
    client.post(f"/settings/passkeys/{pid}/delete", data={"csrf": csrf, "password": PW})
    assert _logged_in(client) and not _logged_in(lost)


def test_admin_password_reset_mentions_passkeys(client, db):
    target, _ = _registered(client, db, "suzuki", admin=False)
    make_user(db, "sato", admin=True)
    csrf = _login(client, "sato")
    r = client.post(f"/admin/users/{target}/reset", data={"csrf": csrf, "password": PW})
    assert "パスキーが 1 個あります" in r.text


def test_password_change_mentions_passkeys(client, db):
    _registered(client, db)
    csrf = _login(client)
    r = client.post("/password", data={"current": PW, "new": "another-pass-9", "confirm": "another-pass-9",
                                       "csrf": csrf}, follow_redirects=False)
    from urllib.parse import unquote
    assert "パスキー" in unquote(r.headers["location"])
