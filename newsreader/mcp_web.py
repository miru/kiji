"""設定画面の「AI アプリから使う(MCP)」: アクセストークンの発行・失効と、接続のしかたの案内。

app.create_app から register() で登録する。トークンの検証と /mcp の受け口は mcp_server.py。
"""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from . import mcptoken, oauth, twofa
from .twofa_web import reauth

BRIDGE_FILE = Path(__file__).with_name("mcp_stdio.py")
BRIDGE_NAME = "kiji_mcp_stdio.py"
_SAFE_HOST = re.compile(r"^[A-Za-z0-9.\-:\[\]]{1,255}$")


def _safe_host(raw: str) -> str:
    host = (raw or "").strip()
    if not _SAFE_HOST.fullmatch(host):
        return ""
    try:
        p = urlsplit(f"https://{host}/")
        _ = p.port
    except ValueError:
        return ""
    return host if (p.hostname and "@" not in p.netloc) else ""


def endpoint_url(settings, request: Request) -> str:
    """利用者に案内する MCP の接続先。NEWS_BASE_URL があればそれ、無ければ今開いているアドレスから作る。"""
    if settings.base_url:
        return settings.base_url.rstrip("/") + "/mcp"
    scheme = request.url.scheme if request.url.scheme in ("http", "https") else "https"
    host = _safe_host(request.headers.get("host", "")) or _safe_host(request.url.netloc) or "localhost"
    return f"{scheme}://{host}{settings.root_path}/mcp"


def register(app: FastAPI, *, db, settings, current_user, check_csrf, render, flash_redirect) -> None:

    def page(request: Request, user, *, new_token: str | None = None, error: str | None = None,
             form: dict | None = None, status: int = 200):
        resp = render(request, "mcp_settings.html", user, tokens=mcptoken.list_for_user(db, user["id"]),
                      enabled=settings.mcp_enabled, endpoint=endpoint_url(settings, request),
                      base_url_set=bool(settings.base_url), new_token=new_token, error=error, form=form or {},
                      needs_code=twofa.is_enabled(user), max_per_user=mcptoken.MAX_PER_USER,
                      name_max=mcptoken.NAME_MAX, expiry_choices=mcptoken.EXPIRY_CHOICES,
                      default_expiry=mcptoken.DEFAULT_EXPIRY, bridge_name=BRIDGE_NAME,
                      oauth_enabled=oauth.enabled(settings),
                      oauth_resource=oauth.resource_url(settings) if settings.mcp_public_url else "",
                      grants=oauth.list_grants(db, user["id"]), max_grants=oauth.MAX_GRANTS_PER_USER)
        # 発行したトークンを含む画面を、ブラウザやプロキシに保存させない
        resp.headers["Cache-Control"] = "no-store"
        resp.status_code = status
        return resp

    @app.get("/settings/mcp", response_class=HTMLResponse)
    def mcp_settings(request: Request):
        user = current_user(request)
        return page(request, user)

    @app.post("/settings/mcp/create", response_class=HTMLResponse)
    def mcp_create(request: Request, name: str = Form(""), expiry: str = Form(""), write: str = Form(""),
                   password: str = Form(""), code: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        form = {"name": name[:mcptoken.NAME_MAX], "expiry": mcptoken.normalize_expiry(expiry), "write": write == "1"}
        if not settings.mcp_enabled:
            return page(request, user, error="このサーバーでは MCP が無効になっています。", form=form, status=400)
        if mcptoken.count_for_user(db, user["id"]) >= mcptoken.MAX_PER_USER:
            return page(request, user, form=form, status=400,
                        error=f"トークンは 1 人 {mcptoken.MAX_PER_USER} 個までです。使っていないものを失効させてください。")
        # トークンはパスワードの代わりに記事を読める鍵なので、発行の前にパスワード(と 2 段階認証)で本人確認する
        # (盗まれたセッションだけで、長く使える鍵を作られないように)
        err = reauth(db, user, password=password, code=code if twofa.is_enabled(user) else None)
        if err is not None:
            return page(request, user, error=err, form=form, status=400)
        token = mcptoken.create(db, user["id"], name, form["expiry"], form["write"])
        if token is None:
            return page(request, user, form=form, status=400,
                        error=f"トークンは 1 人 {mcptoken.MAX_PER_USER} 個までです。使っていないものを失効させてください。")
        return page(request, user, new_token=token)

    @app.post("/settings/mcp/{token_id}/revoke")
    def mcp_revoke(request: Request, token_id: int, csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        if not mcptoken.revoke(db, user["id"], token_id):
            raise HTTPException(404, "トークンが見つかりません。")
        return flash_redirect(user, "/settings/mcp", msg="トークンを失効させました。このトークンでは接続できなくなります。")

    @app.get("/settings/mcp/" + BRIDGE_NAME)
    def mcp_bridge(request: Request):
        """Claude Desktop 用の中継スクリプト(標準ライブラリだけで動く 1 ファイル)をダウンロードする。"""
        current_user(request)
        return Response(BRIDGE_FILE.read_bytes(), media_type="text/x-python; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{BRIDGE_NAME}"'})
