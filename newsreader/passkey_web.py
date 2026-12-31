"""パスキーの画面と API(ログイン、設定での登録・削除、管理者による削除)。

app.create_app の中から register() を呼んで登録する。ブラウザ側は static/passkey.js。
"""
from __future__ import annotations

import json

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from . import auth, passkey, twofa
from .twofa_web import admin_reauth, reauth


async def read_json(request: Request) -> dict:
    """application/json の本文を、大きさの上限を確かめながら読む。

    Content-Type を application/json に限るので、別のサイトのフォームからは(事前確認なしでは)送れない。
    """
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype != "application/json":
        raise HTTPException(415, "application/json で送ってください。")
    length = request.headers.get("content-length")
    if length is not None and (not length.isdigit() or int(length) > passkey.BODY_MAX):
        raise HTTPException(413, "送られたデータが大きすぎます。")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > passkey.BODY_MAX:
            raise HTTPException(413, "送られたデータが大きすぎます。")
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):  # RecursionError: 入れ子が深すぎる JSON
        raise HTTPException(400, "データの形式が不正です。") from None
    if not isinstance(data, dict):
        raise HTTPException(400, "データの形式が不正です。")
    return data


def _json(content, status: int = 200) -> JSONResponse:
    resp = JSONResponse(content, status_code=status)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _options(raw_json: str) -> JSONResponse:
    resp = JSONResponse(json.loads(raw_json))
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _error(message: str, status: int = 400) -> JSONResponse:
    return _json({"error": message}, status)


def register(app: FastAPI, *, db, settings, current_user, check_csrf, require_admin, render,
             cookie_path: str, session_cookie: str, safe_next, cookie_prefix: str = "",
             login_throttle: auth.LoginThrottle | None = None):
    login_cookie = cookie_prefix + passkey.LOGIN_COOKIE  # HTTPS では __Host- / __Secure- を付ける(app.py の cookie_prefix)
    throttle = login_throttle or auth.LoginThrottle()

    def clear_login_cookie(resp):
        resp.delete_cookie(login_cookie, path=cookie_path, secure=settings.cookie_secure, httponly=True,
                           samesite="strict")
        return resp

    # --- ログイン -----------------------------------------------------------------

    @app.post("/login/passkey/options")
    async def passkey_login_options(request: Request):
        data = await read_json(request)
        if not passkey.available(settings):
            return _error(passkey.UNAVAILABLE_MSG, 404)
        next_url = safe_next(str(data.get("next") or "/"))
        # DB には書かない(チャレンジは署名した Cookie に入れる)ので、スレッドに回さずにそのまま作る
        raw, token = passkey.authentication_options(settings, next_url)
        resp = _options(raw)
        resp.set_cookie(login_cookie, token, max_age=passkey.CHALLENGE_SECONDS, httponly=True,
                        secure=settings.cookie_secure, samesite="strict", path=cookie_path)
        return resp

    def finish_login(request: Request, credential) -> JSONResponse:
        client = request.client.host if request.client else None
        if not throttle.begin(client):
            resp = _error("ログインの試行が多すぎます。しばらく待ってから再度お試しください。", 429)
            resp.headers["Retry-After"] = str(throttle.retry_after(client))
            return clear_login_cookie(resp)
        token = request.cookies.get(login_cookie)
        if not isinstance(credential, dict):
            return clear_login_cookie(_error(passkey.LOGIN_FAILED_MSG))
        try:
            user, next_url = passkey.finish_login(db, settings, token, credential)
        except passkey.PasskeyError as e:
            return clear_login_cookie(_error(str(e)))
        throttle.succeeded(client)
        # パスキーは認証器での本人確認(生体認証・PIN)を必須にしているので、2 段階認証の 2 段階目は求めない。
        # パスワードの失敗の回数・ロックは消さない(パスワードの総当たりへの備えはそのまま残す)
        auth.take_failure_notice(db, user["id"])
        # このブラウザが持っていた古いログイン状態(別の利用者のものでも)は、残さずに消してから作る
        auth.delete_session(db, request.cookies.get(session_cookie))
        session_token, _ = auth.create_session(db, user["id"], settings.session_days)
        resp = _json({"redirect": safe_next(next_url)})
        resp.set_cookie(session_cookie, session_token, max_age=settings.session_days * 86400, httponly=True,
                        secure=settings.cookie_secure, samesite="lax", path=cookie_path)
        return clear_login_cookie(resp)

    @app.post("/login/passkey")
    async def passkey_login(request: Request):
        data = await read_json(request)
        if not passkey.available(settings):
            return _error(passkey.UNAVAILABLE_MSG, 404)
        return await run_in_threadpool(finish_login, request, data.get("credential"))

    # --- 設定 -------------------------------------------------------------------

    def back(user, msg: str | None = None, error: str | None = None):
        return RedirectResponse(auth.flash_url(user["csrf"], "/settings/passkeys", msg=msg, error=error),
                                status_code=303)

    @app.get("/settings/passkeys", response_class=HTMLResponse)
    def passkey_settings(request: Request):
        user = current_user(request)
        items = passkey.list_for_user(db, user["id"])
        host = request.headers.get("host", "")
        suggestion = None if passkey.available(settings) else passkey.suggested_origin(request.url.scheme, host)
        # リダイレクトのあとのお知らせ(msg・error)は、render が署名を確かめて出す
        resp = render(request, "passkey_settings.html", user, passkeys=items,
                      available=passkey.available(settings), rp_id=settings.passkey_rp_id,
                      suggestion=suggestion, needs_code=twofa.is_enabled(user),
                      max_per_user=passkey.MAX_PER_USER, name_max=passkey.NAME_MAX)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def start_registration(request: Request, data: dict) -> JSONResponse:
        user = current_user(request)
        check_csrf(request, user, request.headers.get("x-csrf-token"))
        if not passkey.available(settings):
            return _error(passkey.UNAVAILABLE_MSG)
        if passkey.count_for_user(db, user["id"]) >= passkey.MAX_PER_USER:
            return _error(f"パスキーは 1 人 {passkey.MAX_PER_USER} 個までです。使っていないものを削除してください。")
        password = data.get("password")
        code = data.get("code")
        if not isinstance(password, str) or (code is not None and not isinstance(code, str)):
            return _error("データの形式が不正です。")
        # パスキーはパスワード(と 2 段階認証)の代わりにログインできる鍵なので、追加の前に同じ強さで本人確認する
        # (盗まれたセッションだけで、攻撃者のパスキーを足されないように)
        err = reauth(db, user, password=password, code=(code or "") if twofa.is_enabled(user) else None)
        if err is not None:
            return _error(err)
        name = passkey.clean_name(data.get("name") if isinstance(data.get("name"), str) else "")
        raw = passkey.registration_options(db, settings, user, request.cookies.get(session_cookie) or "", name)
        return _options(raw)

    @app.post("/settings/passkeys/options")
    async def passkey_register_options(request: Request):
        data = await read_json(request)
        return await run_in_threadpool(start_registration, request, data)

    def finish_registration(request: Request, credential) -> JSONResponse:
        user = current_user(request)
        check_csrf(request, user, request.headers.get("x-csrf-token"))
        if not passkey.available(settings):
            return _error(passkey.UNAVAILABLE_MSG)
        if not isinstance(credential, dict):
            return _error("データの形式が不正です。")
        try:
            passkey.finish_registration(db, settings, user, request.cookies.get(session_cookie), credential)
        except passkey.PasskeyError as e:
            return _error(str(e))
        return _json({"redirect": auth.flash_url(
            user["csrf"], "/settings/passkeys",
            msg="パスキーを追加しました。次からはログイン画面の「パスキーでログイン」でログインできます。")})

    @app.post("/settings/passkeys/register")
    async def passkey_register(request: Request):
        data = await read_json(request)
        return await run_in_threadpool(finish_registration, request, data.get("credential"))

    @app.post("/settings/passkeys/{passkey_id}/delete")
    def passkey_delete(request: Request, passkey_id: int, password: str = Form(""), code: str = Form(""),
                       csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        if db.one("SELECT 1 FROM passkeys WHERE id = ? AND user_id = ?", (passkey_id, user["id"])) is None:
            return back(user, error="そのパスキーは見つかりませんでした。")
        # 削除はほかの端末のログアウトを伴うので、盗まれたセッションだけで持ち主を締め出せないよう本人確認する
        err = reauth(db, user, password=password, code=code if twofa.is_enabled(user) else None)
        if err is not None:
            return back(user, error=err)
        if not passkey.delete(db, user["id"], passkey_id):
            return back(user, error="そのパスキーは見つかりませんでした。")
        # なくした端末のパスキーを消すときのために、既存セッションをすべて失効させ、今の端末には新しいセッションを発行する
        new_token, new_csrf = auth.rotate_session(db, user["id"], settings.session_days, keep_csrf=user["csrf"])
        resp = RedirectResponse(
            auth.flash_url(new_csrf, "/settings/passkeys",
                           msg="パスキーを削除し、この端末以外のログイン状態を解除しました。パスワード管理アプリや端末に"
                               "残っているパスキーは、そちらでも削除してください(残っていてもログインには使えません)。"),
            status_code=303,
        )
        resp.set_cookie(session_cookie, new_token, max_age=settings.session_days * 86400, httponly=True,
                        secure=settings.cookie_secure, samesite="lax", path=cookie_path)
        return resp

    # --- 管理者による削除 ---------------------------------------------------------

    @app.post("/admin/users/{user_id}/passkeys-reset")
    def admin_passkeys_reset(request: Request, user_id: int, password: str = Form(""), code: str = Form(""),
                             csrf: str = Form(None)):
        user = current_user(request)
        require_admin(user)
        check_csrf(request, user, csrf)
        target = db.one("SELECT id, username FROM users WHERE id = ?", (user_id,))
        if target is None:
            raise HTTPException(404)
        if target["id"] == user["id"]:
            return RedirectResponse(auth.flash_url(
                user["csrf"], "/admin", error="自分のパスキーは、設定の「パスキー」から削除してください。"), status_code=303)
        if (err := admin_reauth(db, user, password, code)) is not None:
            return RedirectResponse(auth.flash_url(user["csrf"], "/admin", error=err), status_code=303)
        n = passkey.delete_all(db, user_id)
        # なくした・盗まれた端末のパスキーで作られたかもしれないログイン状態も解除する
        auth.delete_user_sessions(db, user_id)
        return RedirectResponse(auth.flash_url(
            user["csrf"], "/admin",
            msg=f"「{target['username']}」のパスキー {n} 個を削除し、ログイン状態を解除しました。"), status_code=303)
