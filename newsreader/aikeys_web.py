"""「AI の API キー」の設定画面(aikeys.py)。app.create_app から register() で登録する。"""
from __future__ import annotations

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import aikeys, auth, twofa, usage
from .twofa_web import reauth

PATH = "/settings/ai-keys"


def register(app: FastAPI, *, db, settings, current_user, check_csrf, render):

    def back(user, *, msg: str | None = None, error: str | None = None):
        return RedirectResponse(auth.flash_url(user["csrf"], PATH, msg=msg, error=error), status_code=303)

    def confirm(user, password: str, code: str) -> str | None:
        """キーの登録・変更・削除の前の本人確認(盗まれたログイン状態だけで、費用の付け替えや停止をさせないように)。"""
        return reauth(db, user, password=password, code=code if twofa.is_enabled(user) else None)

    @app.get(PATH, response_class=HTMLResponse)
    def ai_keys_page(request: Request):
        user = current_user(request)
        resp = render(request, "aikeys_settings.html", user, ai=aikeys.overview(db, settings, user["id"]),
                      ai_labels=aikeys.LABELS, needs_code=twofa.is_enabled(user),
                      ai_usage=usage.summary(db, settings=settings, user_id=user["id"]))
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post(PATH + "/provider")
    def ai_keys_provider(request: Request, provider: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        if not aikeys.set_ai_provider(db, user["id"], provider):
            return back(user, error="サービスの指定が不正です。")
        return back(user, msg="AI 機能に使うサービスを保存しました。")

    @app.post(PATH + "/{service}")
    def ai_keys_save(request: Request, service: str, key: str = Form(""), password: str = Form(""),
                     code: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        key = key.strip()
        if (err := aikeys.problem(service, key)) is not None or (err := confirm(user, password, code)) is not None:
            return back(user, error=err)
        try:
            aikeys.save(db, settings, user["id"], service, key)
        except (OSError, aikeys.KeyUnavailable) as e:
            aikeys.log.error("API キーを保存できません: %s", e)
            return back(user, error="API キーを保存できませんでした(暗号化に使う鍵ファイルを読み書きできません)。管理者に連絡してください。")
        return back(user, msg=f"{aikeys.LABELS[service]} の API キーを登録しました。")

    @app.post(PATH + "/{service}/delete")
    def ai_keys_delete(request: Request, service: str, password: str = Form(""), code: str = Form(""),
                       csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        if service not in aikeys.SERVICES:
            return back(user, error="サービスの指定が不正です。")
        if (err := confirm(user, password, code)) is not None:
            return back(user, error=err)
        if not aikeys.delete(db, user["id"], service):
            return back(user, error="その API キーは登録されていません。")
        return back(user, msg=f"{aikeys.LABELS[service]} の API キーを削除しました。サービス側のキーは残っているので、"
                              "使わないなら、サービスの管理画面でも無効にしてください。")
