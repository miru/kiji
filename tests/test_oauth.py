"""claude.ai などからの OAuth での接続(oauth.py・oauth_web.py)と、公開の受け口(public.py)の試験。"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import re
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient

from newsreader import mcptoken, oauth, public
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import make_user
from .test_flow import _csrf, _login
from .test_mcp import PW, call, rpc, world  # noqa: F401 - world は fixture

CLAUDE = "https://claude.ai/oauth/mcp-oauth-client-metadata"
CLAUDE_CODE = "https://claude.ai/oauth/claude-code-client-metadata"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
PUBLIC = "https://kiji.example.ts.net"
DOCS = {
    CLAUDE: {"client_id": CLAUDE, "client_name": "Claude", "client_uri": "https://claude.ai",
             "redirect_uris": [CALLBACK], "grant_types": ["authorization_code", "refresh_token"],
             "response_types": ["code"], "token_endpoint_auth_method": "none"},
    CLAUDE_CODE: {"client_id": CLAUDE_CODE, "client_name": "Claude Code <b>", "redirect_uris":
                  ["http://localhost/callback", "http://127.0.0.1/callback"],
                  "grant_types": ["authorization_code", "refresh_token"], "token_endpoint_auth_method": "none"},
}

FETCHED: list = []


@pytest.fixture
def osettings(settings, monkeypatch):
    async def fake_download(_settings, client_id):
        FETCHED.append(client_id)
        return json.dumps(DOCS[client_id]).encode()

    monkeypatch.setattr(oauth, "_download_metadata", fake_download)
    oauth.clear_metadata_cache()
    s = dataclasses.replace(settings, mcp_public_url=PUBLIC, base_url="http://testserver",
                            oauth_clients=(CLAUDE, CLAUDE_CODE))
    FETCHED[:] = []
    return s


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def auth_params(challenge, **over):
    p = {"response_type": "code", "client_id": CLAUDE, "redirect_uri": CALLBACK, "code_challenge": challenge,
         "code_challenge_method": "S256", "scope": "kiji:read kiji:write", "state": "st-1",
         "resource": PUBLIC + "/mcp"}
    p.update(over)
    return {k: v for k, v in p.items() if v is not None}


def consent_form(c, params):
    r = c.get("/oauth/authorize?" + urlencode(params))
    assert r.status_code == 200, r.text
    csrf = re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)
    return r, csrf


def approve(c, params, *, write=False, password=PW):
    _, csrf = consent_form(c, params)
    data = {**params, "csrf": csrf, "decision": "allow", "password": password}
    if write:
        data["write"] = "1"
    return c.post("/oauth/authorize", data=data, follow_redirects=False)


def token(c, **fields):
    return c.post("/oauth/token", content=urlencode(fields),
                  headers={"Content-Type": "application/x-www-form-urlencoded"})


def get_tokens(c, *, write=False, client=CLAUDE, redirect=CALLBACK):
    verifier, challenge = pkce()
    params = auth_params(challenge, client_id=client, redirect_uri=redirect)
    r = approve(c, params, write=write)
    assert r.status_code == 303, r.text
    q = parse_qs(urlsplit(r.headers["location"]).query)
    t = token(c, grant_type="authorization_code", code=q["code"][0], client_id=client, redirect_uri=redirect,
              code_verifier=verifier, resource=PUBLIC + "/mcp")
    assert t.status_code == 200, t.text
    return t.json()


# --- メタデータと 401 -------------------------------------------------------------------------

def test_metadata_and_challenge(db, osettings, settings, world):
    with TestClient(create_app(osettings, db)) as c:
        prm = c.get("/.well-known/oauth-protected-resource/mcp").json()
        assert prm == c.get("/.well-known/oauth-protected-resource").json()
        assert prm["resource"] == PUBLIC + "/mcp" and prm["authorization_servers"] == [PUBLIC]
        asm = c.get("/.well-known/oauth-authorization-server").json()
        assert asm["issuer"] == PUBLIC and asm["token_endpoint"] == PUBLIC + "/oauth/token"
        # 許可の画面は、公開の入口ではなく画面のアドレス(Tailscale の中)
        assert asm["authorization_endpoint"] == "http://testserver/oauth/authorize"
        assert asm["client_id_metadata_document_supported"] is True
        assert asm["token_endpoint_auth_methods_supported"] == ["none"]
        assert asm["code_challenge_methods_supported"] == ["S256"]
        assert "registration_endpoint" not in asm  # 動的クライアント登録はしない
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401
        assert f'resource_metadata="{PUBLIC}/.well-known/oauth-protected-resource/mcp"' in r.headers["www-authenticate"]
    # 公開の入口を設定していなければ、OAuth は無い
    with TestClient(create_app(settings, db)) as c:
        assert c.get("/.well-known/oauth-authorization-server").status_code == 404
        assert c.get("/.well-known/oauth-protected-resource/mcp").status_code == 404
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert "resource_metadata" not in r.headers["www-authenticate"]
        assert token(c, grant_type="refresh_token").status_code == 404
        _login(c)
        assert "使えません" in c.get("/settings/mcp").text


# --- 許可の画面 -------------------------------------------------------------------------------

def test_authorize_validation(db, osettings, world):
    verifier, challenge = pkce()
    with TestClient(create_app(osettings, db)) as c:
        # ログインしていなければ、ログインの画面へ(戻り先にクエリを残す)
        params = auth_params(challenge)
        r = c.get("/oauth/authorize?" + urlencode(params), follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login?next=%2Foauth%2Fauthorize%3F")
        _login(c)
        r, _ = consent_form(c, params)
        assert "claude.ai" in r.text and "sato" in r.text and "あとで読む」への追加も許可する" in r.text
        assert r.headers["cache-control"] == "no-store"
        csp = r.headers["content-security-policy"]
        assert "form-action 'self' https://claude.ai" in csp and "frame-ancestors 'none'" in csp
        # 許可していないクライアント(取得もしない)、戻り先の違い: 戻り先へは返さず、画面に出す
        for bad in [dict(client_id="https://evil.example/client"), dict(client_id=None),
                    dict(redirect_uri="https://evil.example/cb"), dict(redirect_uri=None),
                    dict(redirect_uri=CALLBACK + "?x=1"), dict(redirect_uri=CALLBACK + "#f")]:
            r = c.get("/oauth/authorize?" + urlencode(auth_params(challenge, **bad)), follow_redirects=False)
            assert r.status_code == 400 and "接続できません" in r.text, bad
        assert "https://evil.example/client" not in FETCHED
        # 同じパラメーターが 2 つ
        r = c.get("/oauth/authorize?" + urlencode(params) + "&state=again", follow_redirects=False)
        assert r.status_code == 400
        # 戻り先が正しければ、誤りは戻り先に返す
        for bad, err in [(dict(response_type="token"), "unsupported_response_type"),
                         (dict(code_challenge_method="plain"), "invalid_request"),
                         (dict(code_challenge=None), "invalid_request"),
                         (dict(code_challenge="short"), "invalid_request"),
                         (dict(scope="kiji:read admin"), "invalid_scope"),
                         (dict(resource="https://other.example/mcp"), "invalid_target"),
                         (dict(state="x" * 3000), "invalid_request")]:
            r = c.get("/oauth/authorize?" + urlencode(auth_params(challenge, **bad)), follow_redirects=False)
            assert r.status_code == 303, bad
            loc = urlsplit(r.headers["location"])
            q = parse_qs(loc.query)
            assert f"{loc.scheme}://{loc.netloc}{loc.path}" == CALLBACK and q["error"] == [err], bad
            assert q["iss"] == [PUBLIC]
        # 読むだけの要求では、書き込みの選択肢を出さない
        r, _ = consent_form(c, auth_params(challenge, scope="kiji:read offline_access"))
        assert "あとで読む」への追加も許可する" not in r.text
        r, _ = consent_form(c, auth_params(challenge, scope=None, resource=None))
        assert r.status_code == 200


def test_authorize_decisions(db, osettings, world):
    verifier, challenge = pkce()
    params = auth_params(challenge)
    with TestClient(create_app(osettings, db)) as c:
        _login(c)
        _, csrf = consent_form(c, params)
        # CSRF が要る・別のサイトからの送信は断る
        assert c.post("/oauth/authorize", data={**params, "decision": "allow", "password": PW},
                      follow_redirects=False).status_code == 403
        assert c.post("/oauth/authorize", data={**params, "csrf": csrf, "decision": "allow", "password": PW},
                      headers={"Origin": "https://evil.example"}, follow_redirects=False).status_code == 403
        # 拒否
        r = c.post("/oauth/authorize", data={**params, "csrf": csrf, "decision": "deny"}, follow_redirects=False)
        q = parse_qs(urlsplit(r.headers["location"]).query)
        assert r.status_code == 303 and q["error"] == ["access_denied"] and q["state"] == ["st-1"]
        # パスワードの誤り(ログインの失敗に数える)
        r = c.post("/oauth/authorize", data={**params, "csrf": csrf, "decision": "allow", "password": "nope"},
                   follow_redirects=False)
        assert r.status_code == 400 and "パスワードが違います" in r.text
        assert "form-action 'self' https://claude.ai" in r.headers["content-security-policy"]
        assert db.one("SELECT COUNT(*) AS n FROM oauth_codes")["n"] == 0
        # フォームのパラメーターを書き換えても、もう一度確かめる
        r = c.post("/oauth/authorize", data={**params, "redirect_uri": "https://evil.example/cb", "csrf": csrf,
                                             "decision": "allow", "password": PW}, follow_redirects=False)
        assert r.status_code == 400 and "location" not in r.headers
        # 許可
        r = c.post("/oauth/authorize", data={**params, "csrf": csrf, "decision": "allow", "password": PW},
                   follow_redirects=False)
        assert r.status_code == 303 and r.headers["cache-control"].startswith("no-store")
        loc = urlsplit(r.headers["location"])
        q = parse_qs(loc.query)
        assert f"{loc.scheme}://{loc.netloc}{loc.path}" == CALLBACK
        assert q["state"] == ["st-1"] and q["iss"] == [PUBLIC] and len(q["code"][0]) >= 40
        row = db.one("SELECT * FROM oauth_codes")
        assert row["code_hash"] != q["code"][0] and row["can_write"] == 0  # 書き込みは選ばなかった


def test_twofa_required_on_consent(db, osettings, world):
    from newsreader import auth, twofa
    a = world["a"]
    db.execute("UPDATE users SET totp_enabled = 1, totp_secret = ? WHERE id = ?", ("JBSWY3DPEHPK3PXP", a))
    verifier, challenge = pkce()
    params = auth_params(challenge)
    with TestClient(create_app(osettings, db)) as c:
        session, _ = auth.create_session(db, a, 1)
        c.cookies.set("kiji_session", session)
        r, csrf = consent_form(c, params)
        assert 'name="code"' in r.text
        data = {**params, "csrf": csrf, "decision": "allow", "password": PW}
        assert c.post("/oauth/authorize", data=data, follow_redirects=False).status_code == 400
        assert c.post("/oauth/authorize", data={**data, "code": "000000"}, follow_redirects=False).status_code == 400
        r = c.post("/oauth/authorize", data={**data, "code": twofa.totp("JBSWY3DPEHPK3PXP")}, follow_redirects=False)
        assert r.status_code == 303 and "code=" in r.headers["location"]


# --- トークン ----------------------------------------------------------------------------------

def test_token_exchange_and_use(db, osettings, world):
    verifier, challenge = pkce()
    params = auth_params(challenge)
    with TestClient(create_app(osettings, db)) as c:
        _login(c)
        r = approve(c, params)
        code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
        base = dict(grant_type="authorization_code", code=code, client_id=CLAUDE, redirect_uri=CALLBACK,
                    code_verifier=verifier)
        # 形式の誤り
        assert c.post("/oauth/token", json=base).status_code == 400
        assert c.post("/oauth/token", content=urlencode(base) + "&code=x",
                      headers={"Content-Type": "application/x-www-form-urlencoded"}).json()["error"] == "invalid_request"
        assert token(c, **{**base, "grant_type": "password"}).json()["error"] == "unsupported_grant_type"
        assert token(c, **{**base, "resource": "https://other/mcp"}).json()["error"] == "invalid_target"
        # 誤ったコード・クライアント・戻り先・検証子
        assert token(c, **{**base, "code": "nope"}).json()["error"] == "invalid_grant"
        t = token(c, **base)
        assert t.status_code == 200, t.text
        body = t.json()
        assert t.headers["cache-control"] == "no-store" and t.headers["pragma"] == "no-cache"
        assert body["token_type"] == "Bearer" and body["expires_in"] == 3600 and body["scope"] == "kiji:read"
        access, refresh = body["access_token"], body["refresh_token"]
        assert access.startswith("kiji_oat_") and refresh.startswith("kiji_ort_")
        dump = json.dumps([dict(r) for t_ in ("oauth_grants", "oauth_access", "oauth_codes")
                           for r in db.query(f"SELECT * FROM {t_}")])
        assert access not in dump and refresh not in dump and code not in dump  # ハッシュだけを保存
        # アクセストークンで /mcp を使える。読むだけなので書き込みのツールは無い
        r = rpc(c, access, "tools/list")
        assert r.status_code == 200
        names = [t_["name"] for t_ in r.json()["result"]["tools"]]
        assert "add_to_read_later" not in names and "search_articles" in names
        res, err = call(c, access, "list_folders")
        assert not err and res["folders"]
        assert db.one("SELECT last_used_at FROM oauth_grants")["last_used_at"]
        # 同じコードの 2 度目は断り、そのコードから作った接続を取り消す
        assert token(c, **base).json()["error"] == "invalid_grant"
        assert rpc(c, access, "tools/list").status_code == 401
        assert db.one("SELECT COUNT(*) AS n FROM oauth_grants")["n"] == 0


def test_token_checks(db, osettings, world):
    with TestClient(create_app(osettings, db)) as c:
        _login(c)
        for wrong in [dict(client_id=CLAUDE_CODE), dict(redirect_uri=CALLBACK + "x"), dict(code_verifier="A" * 43),
                      dict(code_verifier="bad")]:
            verifier, challenge = pkce()
            params = auth_params(challenge)
            code = parse_qs(urlsplit(approve(c, params).headers["location"]).query)["code"][0]
            base = dict(grant_type="authorization_code", code=code, client_id=CLAUDE, redirect_uri=CALLBACK,
                        code_verifier=verifier)
            assert token(c, **{**base, **wrong}).json()["error"] == "invalid_grant", wrong
            # コードは使用済みになる(誤った検証子で試した後に、正しいものでも使えない)
            if "code_verifier" in wrong and wrong["code_verifier"] != "bad":
                assert token(c, **base).json()["error"] == "invalid_grant"
        # 期限切れのコード
        verifier, challenge = pkce()
        code = parse_qs(urlsplit(approve(c, auth_params(challenge)).headers["location"]).query)["code"][0]
        db.execute("UPDATE oauth_codes SET expires_at = '2000-01-01T00:00:00+00:00' WHERE used_at IS NULL")
        assert token(c, grant_type="authorization_code", code=code, client_id=CLAUDE, redirect_uri=CALLBACK,
                     code_verifier=verifier).json()["error"] == "invalid_grant"
        # 利用者が無効
        verifier, challenge = pkce()
        code = parse_qs(urlsplit(approve(c, auth_params(challenge)).headers["location"]).query)["code"][0]
        db.execute("UPDATE users SET is_active = 0 WHERE id = ?", (world["a"],))
        assert token(c, grant_type="authorization_code", code=code, client_id=CLAUDE, redirect_uri=CALLBACK,
                     code_verifier=verifier).json()["error"] == "invalid_grant"
        db.execute("UPDATE users SET is_active = 1 WHERE id = ?", (world["a"],))
        assert db.one("SELECT COUNT(*) AS n FROM oauth_grants")["n"] == 0


def test_refresh_rotation_and_reuse(db, osettings, world):
    with TestClient(create_app(osettings, db)) as c:
        _login(c)
        first = get_tokens(c, write=True)
        assert first["scope"] == "kiji:read kiji:write"
        names = [t["name"] for t in rpc(c, first["access_token"], "tools/list").json()["result"]["tools"]]
        assert "add_to_read_later" in names
        r = token(c, grant_type="refresh_token", refresh_token=first["refresh_token"], client_id=CLAUDE)
        assert r.status_code == 200, r.text
        second = r.json()
        assert second["refresh_token"] != first["refresh_token"] and second["access_token"] != first["access_token"]
        # 入れ替えた直後に古いリフレッシュトークンが届いても、接続は取り消さない(同時の更新など)
        r = token(c, grant_type="refresh_token", refresh_token=first["refresh_token"], client_id=CLAUDE)
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
        assert rpc(c, second["access_token"], "tools/list").status_code == 200
        # 別のクライアントは使えない
        r = token(c, grant_type="refresh_token", refresh_token=second["refresh_token"], client_id=CLAUDE_CODE)
        assert r.json()["error"] == "invalid_grant"
        # スコープを狭めた更新(その回のアクセストークンだけ)
        r = token(c, grant_type="refresh_token", refresh_token=second["refresh_token"], client_id=CLAUDE,
                  scope="kiji:read")
        third = r.json()
        assert third["scope"] == "kiji:read"
        names = [t["name"] for t in rpc(c, third["access_token"], "tools/list").json()["result"]["tools"]]
        assert "add_to_read_later" not in names
        r = token(c, grant_type="refresh_token", refresh_token=third["refresh_token"], client_id=CLAUDE,
                  scope="kiji:read admin")
        assert r.json()["error"] == "invalid_scope"
        r = token(c, grant_type="refresh_token", refresh_token=third["refresh_token"], client_id=CLAUDE)
        fourth = r.json()
        assert fourth["scope"] == "kiji:read kiji:write"
        # しばらくしてから古いリフレッシュトークンが使われたら、盗まれた疑いがあるので接続を取り消す
        db.execute("UPDATE oauth_grants SET rotated_at = '2000-01-01T00:00:00+00:00'")
        r = token(c, grant_type="refresh_token", refresh_token=third["refresh_token"], client_id=CLAUDE)
        assert r.json()["error"] == "invalid_grant"
        assert rpc(c, fourth["access_token"], "tools/list").status_code == 401
        r = token(c, grant_type="refresh_token", refresh_token=fourth["refresh_token"], client_id=CLAUDE)
        assert r.json()["error"] == "invalid_grant"


def test_expiry_and_user_state(db, osettings, world):
    with TestClient(create_app(osettings, db)) as c:
        _login(c)
        tk = get_tokens(c)
        db.execute("UPDATE oauth_access SET expires_at = '2000-01-01T00:00:00+00:00'")
        assert rpc(c, tk["access_token"], "tools/list").status_code == 401
        r = token(c, grant_type="refresh_token", refresh_token=tk["refresh_token"], client_id=CLAUDE)
        tk = r.json()
        assert rpc(c, tk["access_token"], "tools/list").status_code == 200
        db.execute("UPDATE users SET must_change_password = 1 WHERE id = ?", (world["a"],))
        assert rpc(c, tk["access_token"], "tools/list").status_code == 401
        assert token(c, grant_type="refresh_token", refresh_token=tk["refresh_token"],
                     client_id=CLAUDE).json()["error"] == "invalid_grant"
        db.execute("UPDATE users SET must_change_password = 0 WHERE id = ?", (world["a"],))
        db.execute("UPDATE oauth_grants SET refresh_expires_at = '2000-01-01T00:00:00+00:00'")
        assert token(c, grant_type="refresh_token", refresh_token=tk["refresh_token"],
                     client_id=CLAUDE).json()["error"] == "invalid_grant"
        assert db.one("SELECT COUNT(*) AS n FROM oauth_grants")["n"] == 0
    # 公開の入口の設定を外すと、発行済みのアクセストークンも使えない
    with TestClient(create_app(osettings, db)) as c:
        _login(c)
        tk = get_tokens(c)
    off = dataclasses.replace(osettings, mcp_public_url="")
    with TestClient(create_app(off, db)) as c:
        assert rpc(c, tk["access_token"], "tools/list").status_code == 401


def test_isolation_between_users(db, osettings, world):
    """B の接続では B に見える記事だけ。"""
    make_user  # noqa: B018
    with TestClient(create_app(osettings, db)) as c:
        _login(c, "suzuki")
        tk = get_tokens(c)
        res, err = call(c, tk["access_token"], "list_folders")
        assert [f["folder"] for f in res["folders"]] == ["クルマ"]
        other = next(i for t, i in world["ids"].items() if "ランサム" in t)
        res, err = call(c, tk["access_token"], "get_article", {"article_id": other, "fetch_full": False})
        assert err


def test_claude_code_loopback(db, osettings, world):
    with TestClient(create_app(osettings, db)) as c:
        _login(c)
        tk = get_tokens(c, client=CLAUDE_CODE, redirect="http://localhost:53127/callback")
        assert rpc(c, tk["access_token"], "tools/list").status_code == 200
        verifier, challenge = pkce()
        r, _ = consent_form(c, auth_params(challenge, client_id=CLAUDE_CODE, redirect_uri="http://127.0.0.1:1/callback"))
        assert "この端末の中のアプリ" in r.text and "Claude Code &lt;b&gt;" in r.text  # 名乗った名前はエスケープ
        assert "form-action 'self' http://127.0.0.1:1" in r.headers["content-security-policy"]
        for bad in ["http://localhost:5/other", "https://localhost:5/callback", "http://localhost.evil.example/callback",
                    "http://localhost:5/callback?x=1", "http://user@localhost:5/callback"]:
            r = c.get("/oauth/authorize?" + urlencode(auth_params(challenge, client_id=CLAUDE_CODE, redirect_uri=bad)),
                      follow_redirects=False)
            assert r.status_code == 400, bad


def test_redirect_matching_unit():
    reg = [CALLBACK, "http://localhost/callback", "http://127.0.0.1/callback"]
    assert oauth.redirect_matches(CALLBACK, reg)
    assert oauth.redirect_matches("http://localhost:3118/callback", reg)
    assert oauth.redirect_matches("http://127.0.0.1:9/callback", reg)
    assert not oauth.redirect_matches("http://[::1]:9/callback", reg)
    assert not oauth.redirect_matches(CALLBACK.replace("claude.ai", "claude.ai.evil"), reg)
    assert not oauth.redirect_matches("https://claude.ai/api/mcp/auth_callback/", reg)
    assert not oauth.redirect_matches("http://localhost:99999/callback", reg)
    assert not oauth.redirect_matches("http://localhost:3/callback\n", reg)
    assert oauth.s256("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_client_metadata_checks(osettings, monkeypatch):
    import asyncio

    async def doc(value):
        async def fake(_s, _cid):
            return json.dumps(value).encode()
        monkeypatch.setattr(oauth, "_download_metadata", fake)
        oauth.clear_metadata_cache()
        return await oauth.client_metadata(osettings, CLAUDE)

    good = DOCS[CLAUDE]
    assert asyncio.run(doc(good))["client_host"] == "claude.ai"
    for bad in [{**good, "client_id": "https://evil.example/x"}, {**good, "redirect_uris": []},
                {**good, "token_endpoint_auth_method": "client_secret_basic"}, {**good, "grant_types": ["implicit"]},
                {**good, "redirect_uris": ["http://claude.ai/cb"]}, [1, 2]]:
        with pytest.raises(oauth.OAuthError):
            asyncio.run(doc(bad))


# --- 設定画面 ---------------------------------------------------------------------------------

def test_settings_grants(db, osettings, world):
    with TestClient(create_app(osettings, db)) as c:
        _login(c)
        page = c.get("/settings/mcp").text
        assert PUBLIC + "/mcp" in page and "<h2>接続中のアプリ" not in page
        tk = get_tokens(c)
        page = c.get("/settings/mcp").text
        assert "<h2>接続中のアプリ" in page and "claude.ai" in page
        gid = db.one("SELECT id FROM oauth_grants")["id"]
        csrf = _csrf(c, "/settings/mcp")
        assert c.post(f"/settings/mcp/apps/{gid}/revoke", data={}).status_code == 403
        # 他人の接続は取り消せない
        other = make_user(db, "tanaka", admin=False)
        db.execute("UPDATE oauth_grants SET user_id = ? WHERE id = ?", (other, gid))
        assert c.post(f"/settings/mcp/apps/{gid}/revoke", data={"csrf": csrf}).status_code == 404
        db.execute("UPDATE oauth_grants SET user_id = ? WHERE id = ?", (world["a"], gid))
        r = c.post(f"/settings/mcp/apps/{gid}/revoke", data={"csrf": csrf}, follow_redirects=False)
        assert r.status_code == 303
        assert rpc(c, tk["access_token"], "tools/list").status_code == 401
        # パスワードを変えたときのお知らせ(トークンが無くても、接続があれば出す)
        get_tokens(c)
        assert mcptoken.count_for_user(db, world["a"]) == 0
        r = c.post("/password", data={"current": PW, "new": "another-horse-2", "confirm": "another-horse-2",
                                      "csrf": _csrf(c, "/password")}, follow_redirects=False)
        assert r.status_code == 303
        assert "覚えのないトークン・接続" in c.get(r.headers["location"]).text


def test_grant_limit(db, osettings, world, monkeypatch):
    monkeypatch.setattr(oauth, "MAX_GRANTS_PER_USER", 2)
    with TestClient(create_app(osettings, db)) as c:
        _login(c)
        get_tokens(c)
        get_tokens(c)
        verifier, challenge = pkce()
        r, _ = consent_form(c, auth_params(challenge))
        assert "2 個までです" in r.text
        r = approve(c, auth_params(challenge))
        assert r.status_code == 400


def test_purge(db, osettings, world):
    with TestClient(create_app(osettings, db)) as c:
        _login(c)
        get_tokens(c)
    db.execute("UPDATE oauth_codes SET expires_at = '2000-01-01T00:00:00+00:00'")
    db.execute("UPDATE oauth_access SET expires_at = '2000-01-01T00:00:00+00:00'")
    assert oauth.purge(db) == 2
    assert db.one("SELECT COUNT(*) AS n FROM oauth_grants")["n"] == 1
    db.execute("UPDATE oauth_grants SET refresh_expires_at = '2000-01-01T00:00:00+00:00'")
    assert oauth.purge(db) == 1


# --- 公開の受け口 -------------------------------------------------------------------------------

def test_public_gate(db, osettings, world):
    app = create_app(osettings, db)
    with TestClient(app) as inner:
        _login(inner)
        tk = get_tokens(inner)
        session = inner.cookies.get("kiji_session")
    static = mcptoken.create(db, world["a"], "t", 90, False)
    pub = TestClient(public.PublicGate(app, osettings), base_url=PUBLIC)
    # 画面・ログイン・許可の画面は出さない(GET は画面のアドレスへ案内する)
    for path in ["/", "/settings", "/login", "/oauth/authorize?client_id=x", "/settings/mcp", "/static/style.css",
                 "/a/1", "/healthz", "/kiji/mcp"]:
        r = pub.get(path, follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"].startswith("http://testserver/"), path
    for path in ["/login", "/oauth/authorize", "/settings/mcp/create", "/password", "/api/mark-read"]:
        assert pub.post(path, data={}, follow_redirects=False).status_code == 404, path
    # /mcp・メタデータ・トークンは使える
    assert pub.get("/.well-known/oauth-authorization-server").json()["issuer"] == PUBLIC
    assert pub.get("/.well-known/oauth-protected-resource/mcp").status_code == 200
    assert rpc(pub, tk["access_token"], "tools/list").status_code == 200
    assert rpc(pub, static, "tools/list").status_code == 200
    r = token(pub, grant_type="refresh_token", refresh_token=tk["refresh_token"], client_id=CLAUDE)
    assert r.status_code == 200
    # ログインの Cookie は捨てる(公開の入口ではセッションを使わない)
    pub.cookies.set("kiji_session", session)
    assert pub.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401
    # 誤ったトークンを送信元ごとに数えない(送信元はいつもプロキシなので、数えると正しい接続まで止まる)
    for _ in range(35):
        assert rpc(pub, "kiji_mcp_" + "C" * 43, "tools/list").status_code == 401
    assert rpc(pub, static, "tools/list").status_code == 200
    # 画面のアドレスが決まっていなければ 404
    bare = dataclasses.replace(osettings, base_url="")
    pub2 = TestClient(public.PublicGate(create_app(bare, db), bare), base_url=PUBLIC)
    assert pub2.get("/settings", follow_redirects=False).status_code == 404


def test_public_gate_root_path(db, osettings, world):
    sub = dataclasses.replace(osettings, root_path="/kiji", base_url="http://testserver/kiji")
    app = create_app(sub, db)
    static = mcptoken.create(db, world["a"], "t", 90, False)
    pub = TestClient(public.PublicGate(app, sub), base_url=PUBLIC)
    assert rpc(pub, static, "tools/list").status_code == 200
    asm = pub.get("/.well-known/oauth-authorization-server").json()
    assert asm["authorization_endpoint"] == "http://testserver/kiji/oauth/authorize"
    with TestClient(app) as c:
        _login(c)
        verifier, challenge = pkce()
        r = c.get("/kiji/oauth/authorize?" + urlencode(auth_params(challenge)))
        assert r.status_code == 200 and 'action="/kiji/oauth/authorize"' in r.text


def test_public_gate_with_path(db, osettings, world):
    """NEWS_MCP_PUBLIC_URL にパスを付けたとき(https://host/kiji)。nginx が外のパスのまま転送してくる。"""
    base = "https://mcp.example.com"
    s = dataclasses.replace(osettings, mcp_public_url=base + "/kiji")
    app = create_app(s, db)
    pub = TestClient(public.PublicGate(app, s), base_url=base)
    # 401 が示すメタデータの位置(RFC 9728: オリジン + /.well-known/oauth-protected-resource + パス)
    r = pub.post("/kiji/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
    prm_url = base + "/.well-known/oauth-protected-resource/kiji/mcp"
    assert f'resource_metadata="{prm_url}"' in r.headers["www-authenticate"]
    assert oauth.resource_metadata_url(s) == prm_url
    prm = pub.get("/.well-known/oauth-protected-resource/kiji/mcp").json()
    assert prm["resource"] == base + "/kiji/mcp" and prm["authorization_servers"] == [base + "/kiji"]
    # RFC 8414: issuer にパスがあれば、/.well-known/oauth-authorization-server のあとに付ける
    assert oauth.authorization_server_metadata_url(s) == base + "/.well-known/oauth-authorization-server/kiji"
    asm = pub.get("/.well-known/oauth-authorization-server/kiji").json()
    assert asm["issuer"] == base + "/kiji" and asm["token_endpoint"] == base + "/kiji/oauth/token"
    assert asm["authorization_endpoint"] == "http://testserver/oauth/authorize"
    # 許可(画面の側)→ トークン(公開の入口の /kiji/oauth/token)→ /kiji/mcp
    with TestClient(app) as c:
        _login(c)
        verifier, challenge = pkce()
        params = auth_params(challenge, resource=base + "/kiji/mcp")
        r = approve(c, params)
        assert r.status_code == 303, r.text
        q = parse_qs(urlsplit(r.headers["location"]).query)
        assert q["iss"] == [base + "/kiji"]
        # 古い resource(パスなし)は断る
        _, ch2 = pkce()
        r2 = c.get("/oauth/authorize?" + urlencode(auth_params(ch2, resource=base + "/mcp")), follow_redirects=False)
        assert r2.status_code in (303, 400)
    t = pub.post("/kiji/oauth/token", content=urlencode({
        "grant_type": "authorization_code", "code": q["code"][0], "client_id": CLAUDE, "redirect_uri": CALLBACK,
        "code_verifier": verifier, "resource": base + "/kiji/mcp"}),
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert t.status_code == 200, t.text
    r = pub.post("/kiji/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                 headers={"Authorization": "Bearer " + t.json()["access_token"], "Accept": "application/json, text/event-stream"})
    assert r.status_code == 200, r.text
    # 外のパスにだけ答える(画面・似たパス・末尾のスラッシュは通さない)
    for path in ["/kiji", "/kiji/", "/kiji/mcp/", "/kiji/settings", "/kiji/oauth/authorize", "/kijimcp",
                 "/.well-known/oauth-authorization-server/kiji/x", "/KIJI/mcp", "/kiji/../mcp/x"]:
        assert pub.post(path, data={}, follow_redirects=False).status_code == 404, path


def test_public_allow_ips(db, osettings, world):
    import ipaddress
    s = dataclasses.replace(osettings, public_allow_ips=(ipaddress.ip_network("160.79.104.0/21"),
                                                         ipaddress.ip_network("2001:db8::/32")))
    static = mcptoken.create(db, world["a"], "t", 90, False)
    pub = TestClient(public.PublicGate(create_app(s, db), s), base_url=PUBLIC)
    ok = {"X-Forwarded-For": "160.79.104.10"}
    assert rpc(pub, static, "tools/list", extra=ok).status_code == 200
    assert pub.get("/.well-known/oauth-protected-resource/mcp", headers=ok).status_code == 200
    # いちばん右(nginx が付けた値)だけを見る。左に偽の値を足しても通らない
    assert rpc(pub, static, "tools/list", extra={"X-Forwarded-For": "160.79.104.10, 203.0.113.5"}).status_code == 403
    assert rpc(pub, static, "tools/list", extra={"X-Forwarded-For": "203.0.113.5, 160.79.104.10"}).status_code == 200
    assert rpc(pub, static, "tools/list", extra={"X-Forwarded-For": "::ffff:160.79.104.10"}).status_code == 200
    assert rpc(pub, static, "tools/list", extra={"X-Forwarded-For": "2001:db8::1"}).status_code == 200
    for bad in ["203.0.113.5", "", "garbage", "160.79.112.1", "::1"]:
        assert rpc(pub, static, "tools/list", extra={"X-Forwarded-For": bad}).status_code == 403, bad
    assert pub.get("/.well-known/oauth-authorization-server").status_code == 403  # ヘッダーなし
    # 受け口に無いパスは、送信元にかかわらず今までどおり(403 で中身を出さない)
    assert pub.post("/login", data={}, follow_redirects=False).status_code == 404


def test_public_settings_parsing(monkeypatch):
    from newsreader import config
    n = config.normalize_public_url
    assert n("https://MCP.example.com/") == "https://mcp.example.com"
    assert n("https://mcp.example.com/kiji/") == "https://mcp.example.com/kiji"
    assert n("https://mcp.example.com:443/a/b") == "https://mcp.example.com/a/b"
    for bad in ["http://mcp.example.com", "https://mcp.example.com:8443", "https://mcp.example.com/a?x=1",
                "https://mcp.example.com/a#f", "https://u@mcp.example.com", "https://mcp.example.com//a",
                "https://mcp.example.com/a/../b", "https://mcp.example.com/%2e", "https://mcp.example.com/a b",
                "https://mcp.example.com/き", "https://mcp.example.com/a;b", "mcp.example.com"]:
        assert n(bad) == "", bad
    assert [str(x) for x in config._networks("160.79.104.0/21, 153.61.208.0/20 10.0.0.1")] == [
        "160.79.104.0/21", "153.61.208.0/20", "10.0.0.1/32"]
    assert config._networks("") == ()
    with pytest.raises(ValueError):
        config._networks("160.79.104.0/21 example.com")
