"""OAuth の画面とルート(oauth.py の受け口)。app.create_app から register() で登録する。

- GET  /.well-known/oauth-protected-resource[/mcp] と /.well-known/oauth-authorization-server: メタデータ
- GET  /oauth/authorize: 利用者が接続を許可する画面(要ログイン。Tailscale の中のアドレスでだけ開く)
- POST /oauth/authorize: 許可・拒否(CSRF と、許可にはパスワード・2 段階認証のコード)
- POST /oauth/token: トークンの発行と更新(公開の受け口から、claude.ai のサーバーが呼ぶ)
- POST /settings/mcp/apps/{grant_id}/revoke: 接続の取り消し
"""
from __future__ import annotations

import asyncio
import logging
from urllib.parse import parse_qsl, quote, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from . import auth, oauth, public, twofa
from .twofa_web import reauth

log = logging.getLogger(__name__)

AUTH_PARAMS = ("response_type", "client_id", "redirect_uri", "code_challenge", "code_challenge_method",
               "scope", "state", "resource")
TOKEN_BODY_MAX = 16 * 1024
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class _PageError(Exception):
    """redirect_uri へ返せない誤り(画面に出す)。"""


class _RedirectError(Exception):
    """redirect_uri へ error として返す誤り。"""

    def __init__(self, error: str, description: str):
        super().__init__(description)
        self.error, self.description = error, description


def register(app: FastAPI, *, db, settings, current_user, check_csrf, render, flash_redirect, route_path) -> None:

    def json_or_404(build):
        if not oauth.enabled(settings):
            raise HTTPException(404, "Not Found")
        return JSONResponse(build(settings), headers={"Cache-Control": "public, max-age=300"})

    @app.get("/.well-known/oauth-protected-resource", include_in_schema=False)
    def protected_resource():
        return json_or_404(oauth.protected_resource_metadata)

    @app.get("/.well-known/oauth-protected-resource/mcp", include_in_schema=False)
    def protected_resource_mcp():
        return json_or_404(oauth.protected_resource_metadata)

    @app.get("/.well-known/oauth-authorization-server", include_in_schema=False)
    def authorization_server():
        return json_or_404(oauth.authorization_server_metadata)

    # --- 認可エンドポイント -----------------------------------------------------------

    async def validate(params: dict) -> dict:
        """認可の要求を確かめる。redirect_uri が確かめられるまでの誤りは _PageError、その後は _RedirectError。"""
        try:
            client = await oauth.client_metadata(settings, params.get("client_id"))
        except oauth.OAuthError:
            raise _PageError("このアプリ(client_id)からの接続は、このサーバーでは許可されていないか、"
                             "アプリの情報を取得できませんでした。") from None
        redirect_uri = params.get("redirect_uri") or ""
        if not oauth.redirect_matches(redirect_uri, client["redirect_uris"]):
            raise _PageError("戻り先(redirect_uri)が、このアプリのものではありません。")
        if params.get("response_type") != "code":
            raise _RedirectError("unsupported_response_type", "Only response_type=code is supported.")
        if params.get("code_challenge_method") != "S256" or not oauth.valid_challenge(params.get("code_challenge")):
            raise _RedirectError("invalid_request", "PKCE with code_challenge_method=S256 is required.")
        wants_write, unknown = oauth.parse_scope(params.get("scope"))
        if unknown:
            raise _RedirectError("invalid_scope", "Unknown scope: " + " ".join(unknown)[:200])
        resource = params.get("resource")
        if resource is not None and resource != oauth.resource_url(settings):
            raise _RedirectError("invalid_target", "Unknown resource.")
        if len(params.get("state") or "") > oauth.STATE_MAX:
            raise _RedirectError("invalid_request", "state is too long.")
        return {"client": client, "redirect_uri": redirect_uri, "wants_write": wants_write}

    def error_redirect(redirect_uri: str, state: str | None, error: str, description: str) -> RedirectResponse:
        url = oauth.with_query(redirect_uri, {"error": error, "error_description": description, "state": state,
                                              "iss": oauth.issuer(settings)})
        return RedirectResponse(url, status_code=303, headers=NO_STORE)

    def csp_for(redirect_uri: str | None) -> str:
        # 許可・拒否のフォームの送信の後に、アプリの戻り先(別のサイト)へ転送するので、そこへの form-action を許す
        extra = f" {oauth.redirect_origin(redirect_uri)}" if redirect_uri else ""
        return ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                f"frame-ancestors 'none'; base-uri 'none'; form-action 'self'{extra}")

    def page(request: Request, user, template: str, *, status: int = 200, redirect_uri: str | None = None, **ctx):
        resp = render(request, template, user, **ctx)
        resp.status_code = status
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Content-Security-Policy"] = csp_for(redirect_uri)
        return resp

    def single_params(items) -> dict:
        """同じ名前の値が 2 つ以上あれば誤り(RFC 6749 3.1)。"""
        out: dict[str, str] = {}
        for k, v in items:
            if k in AUTH_PARAMS:
                if k in out:
                    raise _PageError(f"パラメーター {k} が 2 つ以上あります。")
                out[k] = v
        return out

    @app.get("/oauth/authorize", include_in_schema=False)
    async def authorize(request: Request):
        user = current_user(request, require=False)
        if user is None:
            target = route_path(request)
            if request.url.query:
                target += "?" + request.url.query
            return RedirectResponse("/login?next=" + quote(target, safe=""), status_code=303)
        user = current_user(request)  # パスワードの変更が必要なら、その画面へ
        if not oauth.enabled(settings):
            return page(request, user, "oauth_error.html", status=404,
                        message="このサーバーでは、OAuth での接続(claude.ai など)が有効になっていません。")
        try:
            params = single_params(request.query_params.multi_items())
            v = await validate(params)
        except _PageError as e:
            return page(request, user, "oauth_error.html", status=400, message=str(e))
        except _RedirectError as e:
            return error_redirect(params["redirect_uri"], params.get("state"), e.error, e.description)
        return consent(request, user, params, v)

    def consent(request: Request, user, params: dict, v: dict, *, error: str | None = None, status: int = 200,
                write_checked: bool = False):
        full = oauth.grant_count(db, user["id"]) >= oauth.MAX_GRANTS_PER_USER
        return page(request, user, "oauth_consent.html", status=status, redirect_uri=v["redirect_uri"],
                    params={k: params[k] for k in AUTH_PARAMS if k in params},
                    client=v["client"], redirect_host=urlsplit(v["redirect_uri"]).netloc,
                    loopback=urlsplit(v["redirect_uri"]).scheme == "http",
                    wants_write=v["wants_write"], write_checked=write_checked, error=error,
                    needs_code=twofa.is_enabled(user), full=full, max_grants=oauth.MAX_GRANTS_PER_USER)

    @app.post("/oauth/authorize", include_in_schema=False)
    async def authorize_post(request: Request):
        user = current_user(request)
        form = await request.form()
        check_csrf(request, user, form.get("csrf"))
        if not oauth.enabled(settings):
            raise HTTPException(404, "Not Found")
        try:
            params = single_params((k, v) for k, v in form.multi_items() if isinstance(v, str))
            v = await validate(params)
        except _PageError as e:
            return page(request, user, "oauth_error.html", status=400, message=str(e))
        except _RedirectError as e:
            return error_redirect(params["redirect_uri"], params.get("state"), e.error, e.description)
        state = params.get("state")
        if form.get("decision") != "allow":
            return error_redirect(v["redirect_uri"], state, "access_denied", "The user denied the request.")
        write = v["wants_write"] and form.get("write") == "1"
        if oauth.grant_count(db, user["id"]) >= oauth.MAX_GRANTS_PER_USER:
            return consent(request, user, params, v, status=400, write_checked=write,
                           error=f"接続できるアプリは {oauth.MAX_GRANTS_PER_USER} 個までです。"
                                 "設定の「AI アプリから使う(MCP)」で、使っていない接続を取り消してください。")
        # 長く使える鍵を渡すことになるので、パスワード(と 2 段階認証のコード)で本人確認する
        password = form.get("password")
        code = form.get("code")
        err = reauth(db, user, password=password if isinstance(password, str) else "",
                     code=(code if isinstance(code, str) else "") if twofa.is_enabled(user) else None)
        if err:
            return consent(request, user, params, v, status=400, error=err, write_checked=write)
        code_value = oauth.create_code(db, user["id"], v["client"], v["redirect_uri"], params["code_challenge"],
                                       write)
        log.info("OAuth: 利用者 %s が %s への接続を許可しました(書き込み %s)", user["id"],
                 v["client"]["client_host"], "あり" if write else "なし")
        url = oauth.with_query(v["redirect_uri"], {"code": code_value, "state": state, "iss": oauth.issuer(settings)})
        return RedirectResponse(url, status_code=303, headers=NO_STORE)

    # --- トークンエンドポイント ---------------------------------------------------------

    token_throttle = auth.LoginThrottle()

    def token_error(e: oauth.OAuthError) -> JSONResponse:
        headers = dict(NO_STORE)
        if e.status == 401:
            headers["WWW-Authenticate"] = 'Bearer realm="kiji"'
        return JSONResponse(e.body(), status_code=e.status, headers=headers)

    @app.post("/oauth/token", include_in_schema=False)
    async def token(request: Request):
        if not oauth.enabled(settings):
            return token_error(oauth.OAuthError("invalid_request", "OAuth is not enabled on this server.", 404))
        client = public.client_ip(request)
        # 送信元(AI のサービスなど)は多くの人が共有する。ほかの人の失敗で正しい要求まで断らないよう、上限に達した後も
        # 要求は確かめ、失敗のときだけ 429 にする(下の except)。形の誤った要求は、確かめる前にそのまま断る
        blocked = client is not None and not token_throttle.begin(client)
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype != "application/x-www-form-urlencoded":
            return token_error(oauth.OAuthError("invalid_request",
                                                "Content-Type must be application/x-www-form-urlencoded."))
        declared = request.headers.get("content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > TOKEN_BODY_MAX):
            return token_error(oauth.OAuthError("invalid_request", "Request body is too large.", 413))
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > TOKEN_BODY_MAX:
                return token_error(oauth.OAuthError("invalid_request", "Request body is too large.", 413))
            chunks.append(chunk)
        try:
            items = parse_qsl(b"".join(chunks).decode("ascii"), keep_blank_values=True, max_num_fields=30)
        except (UnicodeDecodeError, ValueError):
            return token_error(oauth.OAuthError("invalid_request", "The request body is malformed."))
        fields: dict[str, str] = {}
        for k, val in items:
            if k in fields:
                return token_error(oauth.OAuthError("invalid_request", f"Duplicate parameter: {k}"))
            fields[k] = val
        grant_type = fields.get("grant_type")
        try:
            if grant_type == "authorization_code":
                result = await asyncio.to_thread(
                    oauth.exchange_code, db, settings, code=fields.get("code"), client_id=fields.get("client_id"),
                    redirect_uri=fields.get("redirect_uri"), code_verifier=fields.get("code_verifier"),
                    resource=fields.get("resource"))
            elif grant_type == "refresh_token":
                result = await asyncio.to_thread(
                    oauth.refresh_grant, db, settings, refresh_token=fields.get("refresh_token"),
                    client_id=fields.get("client_id"), scope=fields.get("scope"), resource=fields.get("resource"))
            else:
                raise oauth.OAuthError("unsupported_grant_type", "Use authorization_code or refresh_token.")
        except oauth.OAuthError as e:
            if blocked:
                wait = max(1, token_throttle.retry_after(client))
                return JSONResponse(
                    {"error": "temporarily_unavailable",
                     "error_description": "Too many failed token requests. Try again later."},
                    status_code=429, headers={**NO_STORE, "Retry-After": str(wait)},
                )
            return token_error(e)
        if client is not None and not blocked:
            token_throttle.succeeded(client)
        return JSONResponse(result, headers=NO_STORE)

    # --- 設定画面での取り消し -----------------------------------------------------------

    @app.post("/settings/mcp/apps/{grant_id}/revoke", include_in_schema=False)
    async def revoke_app(request: Request, grant_id: int):
        user = current_user(request)
        form = await request.form()
        check_csrf(request, user, form.get("csrf"))
        if not oauth.revoke_grant(db, user["id"], grant_id):
            raise HTTPException(404, "接続が見つかりません。")
        return flash_redirect(user, "/settings/mcp", msg="接続を取り消しました。そのアプリからは使えなくなります。")
