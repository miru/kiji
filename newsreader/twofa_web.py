"""2 段階認証の画面(ログインの 2 段階目、設定、管理者による解除)。

app.create_app の中から register() を呼んで登録する。ログイン(POST /login)でパスワードが合い、
2 段階認証が有効な利用者なら、返り値の start_challenge() でセッションの代わりに確認待ちを作る。
"""
from __future__ import annotations

import hmac

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from markupsafe import Markup

from . import auth, twofa

LOCKED_MSG = "ログインの失敗が続いたため、しばらく待ってから再度お試しください。"
EXPIRED_MSG = "確認の有効期限が切れたか、試行回数の上限に達しました。もう一度ログインしてください。"


def reauth(db, user, *, password: str | None = None, code: str | None = None) -> str | None:
    """操作の前の本人確認(パスワード、2 段階目のコード)。通れば None、通らなければ利用者向けの説明。

    ログインと同じ失敗の回数・ロックに数える。確かめる前に 1 回分を予約するので、同時に送っても
    MAX_FAILURES 回を超えて確かめられない。ロック中は確かめない(リカバリーコードを使用済みにもしない)。
    パスワードが違うときはコードを確かめない(正しいコードを使い切らせないように)。
    """
    username = user["username"]
    if password is not None and code is not None:
        wrong = "パスワードまたはコードが違います。"
    else:
        wrong = "パスワードが違います。" if password is not None else "コードが違います。"
    # 長すぎる値は照合しない(正しい値ではありえないので、失敗にも数えない)
    if auth.password_too_long(password, code):
        return wrong
    if not auth.begin_attempt(db, username):
        return LOCKED_MSG
    ok = True
    if password is not None:
        ok = auth.verify_password(password, user["password_hash"])
    if ok and code is not None:
        ok = twofa.verify_second_factor(db, user["id"], code) is not None
    if not ok:
        auth.attempt_failed(db, username)
        return wrong
    auth.attempt_succeeded(db, username)
    return None


def register(app: FastAPI, *, db, settings, current_user, check_csrf, require_admin, render,
             cookie_path: str, session_cookie: str, safe_next, cookie_prefix: str = ""):
    challenge_cookie = cookie_prefix + twofa.CHALLENGE_COOKIE  # HTTPS では __Host- を付ける(app.py の cookie_prefix)

    def no_store(resp):
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def clear_challenge_cookie(resp):
        resp.delete_cookie(challenge_cookie, path=cookie_path, secure=settings.cookie_secure, httponly=True,
                           samesite="strict")
        return resp

    def login_error(request: Request, message: str, next_url: str = "/"):
        resp = render(request, "login.html", next=safe_next(next_url), error=message)
        return no_store(clear_challenge_cookie(resp))

    # --- ログインの 2 段階目 ------------------------------------------------------

    def start_challenge(user, next_url: str):
        """パスワードが合った 2 段階認証の利用者に、確認待ちを作って 2 段階目の画面へ送る。

        ここではセッションを作らず、ログイン失敗の回数も消さない(2 段階目が済んでから消す)。
        """
        token, _ = twofa.create_challenge(db, user["id"], safe_next(next_url))
        resp = RedirectResponse("/login/2fa", status_code=303)
        resp.set_cookie(challenge_cookie, token, max_age=twofa.CHALLENGE_SECONDS, httponly=True,
                        secure=settings.cookie_secure, samesite="strict", path=cookie_path)
        return no_store(resp)

    def render_challenge(request: Request, ch, error: str | None = None):
        left = twofa.CHALLENGE_MAX_ATTEMPTS - ch["attempts"]
        return no_store(render(request, "login_2fa.html", csrf=ch["csrf"], error=error, attempts_left=left))

    @app.get("/login/2fa", response_class=HTMLResponse)
    def login_2fa_page(request: Request):
        if current_user(request, require=False, allow_pw_change=True):
            return RedirectResponse("/", status_code=303)
        ch = twofa.load_challenge(db, request.cookies.get(challenge_cookie))
        if ch is None:
            return clear_challenge_cookie(RedirectResponse("/login", status_code=303))
        return render_challenge(request, ch)

    @app.post("/login/2fa")
    def login_2fa(request: Request, code: str = Form(""), csrf: str = Form(None)):
        token = request.cookies.get(challenge_cookie)
        ch = twofa.load_challenge(db, token)
        if ch is None:
            return login_error(request, EXPIRED_MSG)
        # この確認待ちのフォームから送られたものか(Cookie だけでは、別のサイトからの送信と区別できない)
        if not csrf or not hmac.compare_digest(csrf.encode(), ch["csrf"].encode()):
            raise HTTPException(403, "CSRF トークンが不正です。もう一度ログインしてください。")
        next_url = ch["next"]
        user = db.one("SELECT * FROM users WHERE id = ?", (ch["user_id"],))
        if user is None or not user["is_active"] or not twofa.is_enabled(user):
            twofa.delete_challenge(db, token)
            return login_error(request, "もう一度ログインしてください。", next_url)
        username = user["username"]
        # 確かめる前に、確認待ちごとの試行と、利用者ごとの試行(ロック)の両方を 1 回分予約する。
        # 予約は 1 つの書き込みの中で数えるので、同時に送っても上限を超えてコードを確かめられない。
        attempts = twofa.consume_attempt(db, token)
        if attempts is None:
            twofa.delete_challenge(db, token)
            return login_error(request, EXPIRED_MSG, next_url)
        if not auth.begin_attempt(db, username):
            twofa.delete_challenge(db, token)
            return login_error(request, LOCKED_MSG, next_url)
        method = twofa.verify_second_factor(db, user["id"], code)
        if method is None:
            auth.attempt_failed(db, username)
            if attempts >= twofa.CHALLENGE_MAX_ATTEMPTS:
                twofa.delete_challenge(db, token)
                return login_error(request, EXPIRED_MSG, next_url)
            if auth.is_locked(db, username):
                twofa.delete_challenge(db, token)
                return login_error(request, LOCKED_MSG, next_url)
            ch = twofa.load_challenge(db, token)
            if ch is None:
                return login_error(request, EXPIRED_MSG, next_url)
            return render_challenge(request, ch, error="コードが違います。")
        # 確認待ちを消せた要求だけがセッションを作る(同じ確認待ちで 2 つのセッションができないように)
        if not twofa.finish_challenge(db, token):
            auth.attempt_succeeded(db, username)
            return login_error(request, EXPIRED_MSG, next_url)
        auth.clear_failures(db, username)
        auth.take_failure_notice(db, user["id"])
        # このブラウザが持っていた古いログイン状態(別の利用者のものでも)は、残さずに消してから作る
        auth.delete_session(db, request.cookies.get(session_cookie))
        session_token, session_csrf = auth.create_session(db, user["id"], settings.session_days)
        dest = safe_next(next_url)
        if method == "recovery":
            left = twofa.remaining_recovery_codes(db, user["id"])
            note = f"リカバリーコードでログインしました(残り {left} 個)。"
            if left <= 3:
                note += "設定の「2 段階認証」でリカバリーコードを作り直してください。"
            # お知らせは、今作ったセッション用に署名して付ける(表示するときに app.render が確かめる)
            dest = safe_next(auth.flash_url(session_csrf, dest, msg=note))
        resp = RedirectResponse(dest, status_code=303)
        resp.set_cookie(session_cookie, session_token, max_age=settings.session_days * 86400, httponly=True,
                        secure=settings.cookie_secure, samesite="lax", path=cookie_path)
        return no_store(clear_challenge_cookie(resp))

    # --- 設定 -------------------------------------------------------------------

    def back(user, msg: str | None = None, error: str | None = None):
        return RedirectResponse(auth.flash_url(user["csrf"], "/settings/2fa", msg=msg, error=error), status_code=303)

    def page(request: Request, user, *, msg=None, error=None, codes=None):
        uid = user["id"]
        row = db.one("SELECT totp_enabled, totp_secret, totp_enabled_at FROM users WHERE id = ?", (uid,))
        enabled = twofa.is_enabled(row)
        session_token = request.cookies.get(session_cookie)
        # 確認待ちの秘密鍵(QR・キー)は、設定を始めたセッションにだけ見せる
        pending = None if enabled else twofa.pending_secret(db, uid, session_token)
        ctx = dict(enabled=enabled, enabled_at=row["totp_enabled_at"], msg=msg, error=error, codes=codes,
                   remaining=twofa.remaining_recovery_codes(db, uid) if enabled else 0,
                   pending=None, max_attempts=twofa.CHALLENGE_MAX_ATTEMPTS,
                   pending_elsewhere=not enabled and pending is None
                   and twofa.pending_elsewhere(db, uid, session_token))
        if pending:
            uri = twofa.provisioning_uri(user["username"], pending)
            # segno が作る SVG(QR の図形だけ。利用者の入力した文字列は含まない)
            ctx["pending"] = {"qr": Markup(twofa.qr_svg(uri)), "key": twofa.format_secret(pending), "uri": uri}
        return no_store(render(request, "twofa_settings.html", user, **ctx))

    @app.get("/settings/2fa", response_class=HTMLResponse)
    def twofa_settings(request: Request):
        user = current_user(request)
        return page(request, user)  # リダイレクトのあとのお知らせは、render が署名を確かめて出す

    @app.post("/settings/2fa/setup")
    def twofa_setup(request: Request, password: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        if twofa.is_enabled(user):
            return back(user, error="2 段階認証はすでに有効です。")
        if (err := reauth(db, user, password=password)) is not None:
            return back(user, error=err)
        # 確認待ちの秘密鍵は、このセッションだけで表示・有効化できるようにする
        twofa.start_enrollment(db, user["id"], request.cookies.get(session_cookie) or "")
        return back(user)

    @app.post("/settings/2fa/cancel")
    def twofa_cancel(request: Request, csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        twofa.cancel_enrollment(db, user["id"])
        return back(user, msg="設定を取り消しました。")

    @app.post("/settings/2fa/enable", response_class=HTMLResponse)
    def twofa_enable(request: Request, code: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        if twofa.is_enabled(user):
            return back(user, error="2 段階認証はすでに有効です。")
        session_token = request.cookies.get(session_cookie) or ""
        if twofa.pending_secret(db, user["id"], session_token) is None:
            return back(user, error="設定の期限が切れたか、別の端末(ログイン)で始めた設定です。"
                                    "この画面の「設定を始める」からやり直してください。")
        codes = twofa.confirm_enrollment(db, user["id"], code, session_token)
        if codes is None:
            return back(user, error="コードが違います。認証アプリに表示されている 6 桁の数字を入力してください。")
        # 既存セッション(盗まれたかもしれないセッションを含む)をすべて失効させ、今の端末には新しいセッションを発行する
        new_token, _ = auth.rotate_session(db, user["id"], settings.session_days, keep_csrf=user["csrf"])
        new_user = auth.load_session(db, new_token)
        resp = page(request, new_user, msg="2 段階認証を有効にしました。", codes=codes)
        resp.set_cookie(session_cookie, new_token, max_age=settings.session_days * 86400, httponly=True,
                        secure=settings.cookie_secure, samesite="lax", path=cookie_path)
        return resp

    @app.post("/settings/2fa/recovery", response_class=HTMLResponse)
    def twofa_recovery(request: Request, password: str = Form(""), code: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        if not twofa.is_enabled(user):
            return back(user, error="2 段階認証は有効になっていません。")
        if (err := reauth(db, user, password=password, code=code)) is not None:
            return back(user, error=err)
        codes = twofa.replace_recovery_codes(db, user["id"])
        return page(request, user, msg="リカバリーコードを作り直しました。以前のコードは使えません。", codes=codes)

    @app.post("/settings/2fa/disable")
    def twofa_disable(request: Request, password: str = Form(""), code: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        if not twofa.is_enabled(user):
            return back(user, error="2 段階認証は有効になっていません。")
        if (err := reauth(db, user, password=password, code=code)) is not None:
            return back(user, error=err)
        twofa.disable(db, user["id"])
        return back(user, msg="2 段階認証を解除しました。")

    # --- 管理者による解除 ---------------------------------------------------------

    @app.post("/admin/users/{user_id}/2fa-reset")
    def admin_twofa_reset(request: Request, user_id: int, password: str = Form(""), code: str = Form(""),
                          csrf: str = Form(None)):
        user = current_user(request)
        require_admin(user)
        check_csrf(request, user, csrf)
        target = db.one("SELECT id, username FROM users WHERE id = ?", (user_id,))
        if target is None:
            raise HTTPException(404)
        if target["id"] == user["id"]:
            # 自分の 2 段階認証は、パスワードとコードが要る設定画面からだけ解除できる
            # (盗まれた管理者のセッションだけで外せないように)
            return RedirectResponse(auth.flash_url(
                user["csrf"], "/admin",
                error="自分の 2 段階認証は、設定の「2 段階認証」から解除してください(パスワードとコードが必要です)。"),
                status_code=303)
        if (err := admin_reauth(db, user, password, code)) is not None:
            return RedirectResponse(auth.flash_url(user["csrf"], "/admin", error=err), status_code=303)
        twofa.reset_for_user(db, user_id)
        return RedirectResponse(auth.flash_url(
            user["csrf"], "/admin",
            msg=f"「{target['username']}」の 2 段階認証を解除し、ログイン状態を解除しました。"), status_code=303)

    return start_challenge


def admin_reauth(db, admin, password: str, code: str) -> str | None:
    """管理者が他の利用者の認証情報を変える前の本人確認(パスワード。2 段階認証の管理者はコードも)。"""
    return reauth(db, admin, password=password or "", code=(code or "") if twofa.is_enabled(admin) else None)
