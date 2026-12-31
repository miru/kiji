"""Web アプリ本体(FastAPI)。"""
from __future__ import annotations

import asyncio
import json
import logging
import platform
import re
import sqlite3
import time
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlsplit, urlunsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from starlette.concurrency import run_in_threadpool

from . import (auth, buildinfo, cluster, extract, feedcleanup, jobs, kev, later_add, mute, notify, opml, recommend,
               search, summarize, translate, translators, usage, vuln, websearch)
from . import openai_compat  # --- openai_compat ---
from . import display, history  # --- read-history / display-prefs ---
from . import related, watch  # --- watch / related ---
from . import share  # --- share ---
from . import digest, digest_web  # --- digest ---
from . import aikeys, aikeys_web  # --- aikeys ---
from . import mcp_server, mcp_web, mcptoken, oauth, oauth_web  # --- mcp ---
from . import thumbs  # --- thumbs ---
from .config import Settings, settings as default_settings
from .db import Database, now_iso
from .urls import article_key, normalize_feed_url

log = logging.getLogger(__name__)
BASE = Path(__file__).parent
JST = timezone(timedelta(hours=9))
COOKIE = "kiji_session"
PAGE_SIZE = 40
# 一覧のページ番号の上限(これより先は出さない。大きすぎる番号で OFFSET が SQLite の整数に入らなくなるのも防ぐ)
MAX_PAGE = 1000
MAX_NEXT_LEN = 8000      # ログイン後などの戻り先(next)の長さの上限(/later/add の URL 2,048 文字と題名を、URL エンコードして収まる長さ)
MAX_DISPLAY_NAME = 80    # 表示名の長さの上限
LIST_ORDERS = ("new", "old")  # 一覧の並び順(users.list_order): 公開の新しい順 / 古い順
# 「次へ」を、件数ではなく最後の記事の位置から続ける一覧と、その並びの基準の列(利用者の操作で記事が増減する一覧)
# 下までスクロールしたときの続きの読み込み(無限スクロール)も同じ位置から続けるので、記事が増えるだけの
# 「すべて」・広告の一覧も位置で続ける(読み込みの合間に新着が届いても、読み込んだ記事を重ねて出さない)
CURSOR_COLUMNS = {"unread": "a.published_at", "all": "a.published_at", "ads": "a.published_at",
                  "later": "ua.starred_at", "later_done": "ua.later_done_at",
                  "history": "ua.read_at", "history_opened": "ua.opened_at"}
# 公開日時の順に並ぶ一覧(設定で古い順にできる。それ以外は決まった順で新しいものから)
PUBLISHED_ORDER_VIEWS = ("unread", "all", "ads")
PICKS = 12
PICKS_PER_FEED = 2
LATER_VIEWS = ("later", "later_done")
# 「この端末に保存」(オフラインで読む)で保存する「あとで読む」の記事の上限
OFFLINE_LIMIT = 100


class Redirect(Exception):
    def __init__(self, url: str):
        self.url = url


class RootPathMiddleware:
    """リバースプロキシでサブパス(例 /kiji)の下に置くための ASGI ミドルウェア。

    - プロキシが接頭辞を外して転送しても(/kiji/x → /x)、付けたまま転送しても(/kiji/x → /kiji/x)受け付ける。
    - アプリが返す相対のリダイレクト先(Location: /settings など)に接頭辞を付ける。
    - 接頭辞だけ(/kiji)へのアクセスは /kiji/ へ転送する。
    アプリの中のパス(ルーティング、next= の値など)は接頭辞なしのまま扱う。
    """

    def __init__(self, app, root: str):
        self.app = app
        self.root = root
        self.root_b = root.encode("ascii")

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        root, root_b = self.root, self.root_b
        path = scope["path"]
        if path == root and scope["type"] == "http":
            qs = scope.get("query_string", b"")
            location = root_b + b"/" + (b"?" + qs if qs else b"")
            await send({"type": "http.response.start", "status": 307,
                        "headers": [(b"location", location), (b"content-length", b"0")]})
            await send({"type": "http.response.body", "body": b""})
            return
        scope = dict(scope)
        if not path.startswith(root + "/"):
            scope["path"] = root + path
            raw = scope.get("raw_path")
            if raw is not None:
                scope["raw_path"] = root_b + raw
        scope["root_path"] = root

        async def send_with_prefix(message):
            if message["type"] == "http.response.start":
                headers = []
                for k, v in message.get("headers", []):
                    if k.lower() == b"location" and v.startswith(b"/") and not v.startswith((b"//", b"/\\")):
                        v = root_b + v
                    headers.append((k, v))
                message = {**message, "headers": headers}
            await send(message)

        return await self.app(scope, receive, send_with_prefix)


# JS から fetch で呼ぶパス(未ログインなら 401 を返す)
_API_PATHS = ("/web-picks/section",
              # --- passkey --- パスキーの登録(static/passkey.js から fetch で呼ぶ)
              "/settings/passkeys/options", "/settings/passkeys/register")


# --- thumbs --- NO IMAGE の画像(static/noimage.svg)の版。画像を変えたら上げる(テンプレートでは noimage_v)
NOIMAGE_VERSION = 1


def is_api_path(path: str) -> bool:
    # /thumb/: 一覧の <img> が読み込む画像(ログイン画面への転送ではなく 401 にする)
    return path.startswith("/api/") or path.startswith("/thumb/") or path in _API_PATHS


# --- 別のサイトからの送信(CSRF)の拒否 ---------------------------------------------
#
# 状態を変える要求(GET・HEAD・OPTIONS 以外)は、ブラウザが付けるヘッダーで「このアプリの画面から
# 送られたもの」かを確かめる(create_app の reject_cross_site)。ログイン(POST /login)のように
# セッションの CSRF トークンをまだ持てない送信も、これで別のサイトからは受け付けない。
#   1. Sec-Fetch-Site があれば、same-origin か none(利用者自身の操作)だけを通す。
#   2. 無くて Origin があれば、このアプリ自身のオリジンと同じときだけ通す("null" は通さない)。
#      ブラウザは HTTPS か localhost の接続にしか Sec-Fetch-Site を付けないので、LAN の中で HTTP のまま
#      開く配置ではこちらで判定する。自分の画面からの POST に本当のオリジンが付くよう、画面の
#      Referrer-Policy は same-origin にしている(security_headers)。
#   3. どちらも無い要求(curl、古いクライアント)は通す。ログイン後の操作は CSRF トークンでも守っている。
# ブックマークレットと Android の共有(/later/add・/share)は GET の画面遷移なので、対象外(例外にする経路は無い)。

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_DEFAULT_PORTS = {"http": 80, "https": 443}
CROSS_SITE_MSG = "別のサイトからの送信は受け付けません。ページを再読み込みしてから、もう一度お試しください。"


def _origin_of(value: str, *, bare: bool = True) -> str | None:
    """アドレスを scheme://host[:port](小文字、既定のポートは省く)にそろえる。読めなければ None。

    bare=True のときは、パス・クエリなどを含まないもの(Origin ヘッダーの形)だけを受け付ける。
    """
    try:
        u = urlsplit(value.strip())
        port = u.port
    except ValueError:
        return None
    scheme, host = u.scheme.lower(), (u.hostname or "").lower()
    if scheme not in _DEFAULT_PORTS or not host or "@" in u.netloc or any(c.isspace() for c in value.strip()):
        return None
    if bare and (u.path or u.query or u.fragment or "?" in value or "#" in value):
        return None
    if ":" in host:
        host = f"[{host}]"  # IPv6
    return f"{scheme}://{host}" + (f":{port}" if port is not None and port != _DEFAULT_PORTS[scheme] else "")


def _configured_origins(settings: Settings) -> frozenset[str]:
    """管理者が設定した、ブラウザで開くアドレス(NEWS_PASSKEY_ORIGIN・NEWS_BASE_URL)のオリジン。"""
    found = [_origin_of(o) for o in settings.passkey_origins]
    found.append(_origin_of(settings.base_url, bare=False) if settings.base_url else None)
    return frozenset(o for o in found if o)


def _own_origins(request: Request, configured: frozenset[str]) -> set[str]:
    """この要求にとっての、アプリ自身のオリジン。

    - 設定されたアドレス(configured)。
    - 要求の Host ヘッダーと、その接続のスキーム(信用するプロキシからの X-Forwarded-Proto を uvicorn が
      反映したもの)。Host は、利用者のブラウザが接続先として付けるもので、別のサイトのページからは変えられない。
      X-Forwarded-Host など、ほかのヘッダーは見ない。
    - 同じ Host の https。プロキシが X-Forwarded-Proto を渡さない(アプリからは http に見える)配置のため。
      https://同じホスト のページを出せるのはこのアプリ(の前のプロキシ)だけなので、受け付ける範囲は広がらない。
      逆(https で届いた要求に対する http://同じホスト)は受け付けない。
    """
    own = set(configured)
    host = request.headers.get("host", "")
    for scheme in {request.scope.get("scheme", "http"), "https"}:
        origin = _origin_of(f"{scheme}://{host}") if host else None
        if origin:
            own.add(origin)
    return own


def is_cross_site(request: Request, configured: frozenset[str] = frozenset()) -> bool:
    """状態を変える要求が、別のサイト(このアプリ以外のオリジン)のページから送られたものか。"""
    if request.method in _SAFE_METHODS:
        return False
    site = request.headers.get("sec-fetch-site", "").strip().lower()
    if site:
        return site not in ("same-origin", "none")
    origin = request.headers.get("origin", "").strip()
    if origin:
        return _origin_of(origin) not in _own_origins(request, configured)
    return False


def _finish_background_task(tasks: set):
    def done(task: asyncio.Task) -> None:
        tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("background task failed", exc_info=task.exception())
    return done


# 1 つの要求で受け取る本文の上限(バイト)。いちばん大きいのは OPML の取り込み(2MB)で、その分と
# multipart の余白を見込む。/mcp(1MB)・/oauth/token(16KB)などは、それぞれもっと小さい上限で確かめる
MAX_REQUEST_BODY = 4 * 1024 * 1024


class BodyLimit:
    """本文が limit バイトを超える要求を 413 で断る ASGI ミドルウェア。

    フォームはログインの確認より前に解析されるので、上限が無いと、ログインしていなくても巨大な本文を送るだけで
    メモリやディスクを使い切らせることができた。Content-Length が上限を超えていれば読まずに断り、無い・偽る
    ときは、受け取った量を数えて上限を超えた時点で読むのをやめる。
    """

    def __init__(self, app, limit: int = MAX_REQUEST_BODY):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        for k, v in scope.get("headers", []):
            if k == b"content-length":
                try:
                    too_big = int(v) > self.limit
                except ValueError:
                    too_big = False  # 形の正しくない値は uvicorn が先に断る
                if too_big:
                    await self._reject(send)
                    return
        received = 0
        started = False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.limit:
                    # FastAPI は本文の解析中の HTTPException をそのまま通す(ほかの例外は 400 にする)
                    raise HTTPException(413, "送信の大きさが上限を超えています。")
            return message

        async def tracking_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except HTTPException as e:
            if e.status_code != 413 or started:
                raise
            await self._reject(send)

    @staticmethod
    async def _reject(send):
        body = json.dumps({"detail": "送信の大きさが上限を超えています。"}, ensure_ascii=False).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": body})


def create_app(settings: Settings = default_settings, db: Database | None = None) -> FastAPI:
    db = db or Database(settings.db_path)
    # 前回の起動で実行中のまま残った Web 検索の記録は、このプロセスでは走っていないので失敗扱いにする
    websearch.interrupt_all(db)
    digest.interrupt_all(db)  # --- digest --- 同じく、作成中のまま残った未読ダイジェスト

    # このプロセスが読み込んだコードの版。起動したら running.json に書き、`kiji-admin version` が読む
    build = buildinfo.current()
    started = {"at": now_iso()}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        started["at"] = now_iso()
        buildinfo.write_running(settings.data_dir, build, started["at"])
        try:  # --- aikeys --- 以前の版の全体の API キー(環境変数)を、管理者のアカウントへ移す
            aikeys.startup(db, settings)
        except Exception:
            log.exception("API key import failed")
        task = None
        if settings.background_jobs:
            task = asyncio.create_task(jobs.scheduler(db, settings))
        yield
        if task:
            task.cancel()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db = db
    app.state.settings = settings
    # 画面の操作から始めた裏の処理。参照を持たないタスクはガベージコレクションで消えうるので、終わるまで持っておく
    background_tasks: set[asyncio.Task] = set()
    app.state.background_tasks = background_tasks

    def spawn(coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        background_tasks.add(task)
        task.add_done_callback(_finish_background_task(background_tasks))
        return task
    app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
    templates = Jinja2Templates(directory=BASE / "templates")
    _install_filters(templates)
    # テンプレート・JS で URL の前に付ける接頭辞(サブパス配下に置くとき。例 /kiji)
    root = settings.root_path
    templates.env.globals["root"] = root
    # --- display-prefs --- base.html が <html> に付ける表示の設定
    templates.env.globals["display_prefs"] = display.prefs
    templates.env.globals["kiji_build"] = build
    templates.env.globals["digest_hint"] = digest.HINT_UNREAD  # --- digest ---
    templates.env.globals["noimage_v"] = NOIMAGE_VERSION  # --- thumbs ---
    cookie_path = root + "/" if root else "/"
    # HTTPS で(Secure を付けて)パスの接頭辞なしで置くときは、Cookie の名前に __Host- を付ける。
    # サブパスで HTTPS のときは __Secure- を付け、HTTP 経由での書き換えや送出をブラウザに拒否させる。
    if settings.cookie_secure:
        cookie_prefix = "__Host-" if cookie_path == "/" else "__Secure-"
    else:
        cookie_prefix = ""
    session_cookie = cookie_prefix + COOKIE

    # --- 共通 -----------------------------------------------------------------

    @app.exception_handler(Redirect)
    async def _redirect(request: Request, exc: Redirect):
        return RedirectResponse(exc.url, status_code=303)

    # --- robust-input ---
    @app.exception_handler(OverflowError)
    async def _overflow(request: Request, exc: OverflowError):
        """SQLite の整数(64 ビット)に入らない番号(記事・購読の ID、ページ番号など)が送られたとき。

        そういう番号のものは存在しないので、500 ではなく 404 を返す。入力が原因ではない計算のあふれ(不具合)も
        ここに来るので、埋もれないように、どの要求のどこで起きたかを警告として記録する(クエリは記録しない)。
        """
        # このアプリのコードのうち、例外に近い 2 か所(例: app.py:812 > db.py:599)
        own = [f"{Path(frame.f_code.co_filename).name}:{lineno}" for frame, lineno in traceback.walk_tb(exc.__traceback__)
               if Path(frame.f_code.co_filename).parent == BASE]
        log.warning("OverflowError -> 404: %s %r (%s): %s", request.method, route_path(request),
                    " > ".join(own[-2:]) or "?", exc)
        return JSONResponse({"detail": "見つかりません。"}, status_code=404)
    # --- /robust-input ---

    # 送られてくる本文の大きさの上限(下の BodyLimit)。最初に登録して最も内側に置き、断る応答にも
    # ほかのミドルウェアのヘッダーが付くようにする
    app.add_middleware(BodyLimit, limit=MAX_REQUEST_BODY)

    # 別のサイトからの送信を断る(上の「別のサイトからの送信(CSRF)の拒否」)。security_headers より先に登録して
    # 内側に置き、断るときの応答にも下のヘッダーが付くようにする
    own_origins = _configured_origins(settings)

    @app.middleware("http")
    async def reject_cross_site(request: Request, call_next):
        if is_cross_site(request, own_origins):
            if "text/html" in request.headers.get("accept", ""):
                # フォームからの送信には、読める形で返す(固定の文だけ)
                return HTMLResponse('<!DOCTYPE html><html lang="ja"><meta charset="utf-8">'
                                    '<meta name="viewport" content="width=device-width, initial-scale=1">'
                                    f"<title>kiji</title><p>{CROSS_SITE_MSG}</p>", status_code=403)
            return JSONResponse({"detail": CROSS_SITE_MSG}, status_code=403)
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        try:
            resp = await call_next(request)
        except Exception:
            # 想定外の例外でも、固定の文の 500 にこのミドルウェアのヘッダー(フレーム禁止など)を付けて返す
            # (外側の ServerErrorMiddleware が返すと、ヘッダーが付かない)
            log.exception("処理できない例外: %s %s", request.method, route_path(request))
            resp = PlainTextResponse("Internal Server Error", status_code=500)
        # HTTPS(NEWS_COOKIE_SECURE)で動かしているときは、ブラウザに HTTP で接続させない
        if settings.cookie_secure:
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        # __Host- / __Secure- を付ける前の名前の Cookie(この版より前のログイン)は、サーバー側のセッションごと消す
        legacy = request.cookies.get(COOKIE) if cookie_prefix else None
        if legacy:
            await asyncio.to_thread(auth.delete_session, db, legacy)
            resp.delete_cookie(COOKIE, path=cookie_path, secure=settings.cookie_secure, httponly=True, samesite="lax")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        # same-origin: 外のサイト(元記事・画像)には Referer を送らない(no-referrer と同じ)。アプリ自身への
        # 送信にだけ付ける。no-referrer だと、ブラウザは自分の画面からのフォームの POST にも Origin: null を
        # 付けるので、Sec-Fetch-Site を送らない接続(HTTPS でも localhost でもない HTTP、古いブラウザ)で、
        # 別のサイトからの送信(reject_cross_site)と見分けられなくなる
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src * data:; media-src 'none'; object-src 'none'; style-src 'self'; "
            "script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
        # Set-Cookie を含む応答(ログイン・セッション再発行・ログアウトなど)はキャッシュさせない
        if "set-cookie" in resp.headers:
            resp.headers["Cache-Control"] = "no-store"
        # --- cache-control --- ログインした利用者への応答(画面・API・転送)は、プロキシなどの共有キャッシュに
        # 保存させず、ブラウザにも使う前にサーバーへ確かめさせる。ハンドラーが自分で付けた値(no-store など)は
        # 変えず、静的ファイルには付けない。Service Worker が保存するページ(「この端末に保存」。static/sw.js)は
        # Cache Storage に入るので、このヘッダーには左右されない
        if ("cache-control" not in resp.headers
                and ("x-kiji-user" in resp.headers or request.cookies.get(session_cookie))
                and not route_path(request).startswith("/static/")):
            resp.headers["Cache-Control"] = "private, no-cache"
        return resp

    def route_path(request: Request) -> str:
        """接頭辞(サブパス)を除いた、アプリの中でのパス。"""
        path = request.url.path
        if root and (path == root or path.startswith(root + "/")):
            path = path[len(root):]
        return path or "/"

    def current_user(request: Request, require: bool = True, allow_pw_change: bool = False):
        user = auth.load_session(db, request.cookies.get(session_cookie))
        # JS から呼ぶ API はログイン画面へ転送せず、状態コードで返す(転送先の HTML を JSON や欄として読まないように)
        api = is_api_path(route_path(request))
        if user is None:
            if require:
                if api:
                    raise HTTPException(401, "ログインが必要です。ページを再読み込みしてください。")
                raise Redirect("/login?next=" + quote(route_path(request)))
            return None
        if user["must_change_password"] and not allow_pw_change:
            if api:
                raise HTTPException(403, "パスワードの変更が必要です。ページを再読み込みしてください。")
            raise Redirect("/password")
        return user

    def check_csrf(request: Request, user, token: str | None) -> None:
        sent = token or request.headers.get("x-csrf-token")
        if not auth.check_csrf_token(user["csrf"], sent):
            raise HTTPException(403, "CSRF トークンが不正です。ページを再読み込みしてください。")

    def require_admin(user) -> None:
        if not user["is_admin"]:
            raise HTTPException(403, "管理者のみ利用できます。")

    def flash_redirect(user, url: str, *, msg: str | None = None, error: str | None = None) -> RedirectResponse:
        """操作のあと、アプリの中のパス url へ転送する。お知らせ(msg か error)は、この利用者のセッション用に
        署名してクエリに付ける(auth.flash_url。表示するときに render が確かめる)。"""
        return RedirectResponse(auth.flash_url(user["csrf"], url, msg=msg, error=error), status_code=303)

    def render(request: Request, name: str, user=None, **ctx):
        # 操作のあとのお知らせ(?msg= / ?error=)。クエリから読むのはここだけで、このセッション用の署名が
        # 合うものだけを出す(auth.read_flash)。画面の処理が自分で渡したお知らせ(ctx)があればそちらを使う
        if user is not None and "csrf" in user.keys():
            for kind, text in auth.read_flash(user["csrf"], request.query_params).items():
                if ctx.get(kind) is None:
                    ctx[kind] = text
        if user is not None and "folders" in ctx and "vuln_nav" not in ctx:
            # サイドバーの「脆弱性まとめ」の未読数
            ctx["vuln_nav"] = vuln_unread(user["id"]) if user["vuln_digest"] else None
        if user is not None and "folders" in ctx and "later_nav" not in ctx:
            # サイドバーの「あとで読む」の件数(これから読む記事)
            ctx["later_nav"] = len(later_ids(user["id"]))
        # --- read-history --- 「すべて既読にする」の直後の画面に「元に戻す」を出す(自分の取り消せる記録だけ)
        if user is not None and "undo_read" not in ctx and request.query_params.get("undo"):
            ctx["undo_read"] = history.undo_offer(db, user["id"], request.query_params.get("undo"))
            if ctx["undo_read"]:
                rest = [(k, v) for k, v in request.query_params.multi_items()
                        if k not in ("undo", *auth.FLASH_KINDS, auth.FLASH_SIG)]
                ctx["undo_read"]["next"] = route_path(request) + ("?" + urlencode(rest) if rest else "")
        # --- twofa --- ログイン直後の、前回のログインからの誤りのお知らせ(画面の表示のときに一度だけ)。
        # fetch() での取得(オフライン保存など)では取り出さない
        if (user is not None and "login_notice" in user.keys() and user["login_notice"]
                and request.headers.get("sec-fetch-mode", "navigate") == "navigate"
                and not request.headers.get("x-kiji-offline")):
            ctx.setdefault("login_notice", auth.pop_login_notice(db, user))
        resp = templates.TemplateResponse(request, name, {"user": user, "settings": settings,
                                                          "path": route_path(request), **ctx})
        if user is not None:
            # Service Worker が、保存したページを利用者ごとのキャッシュに分けるための目印(static/sw.js)
            resp.headers["X-Kiji-User"] = str(user["id"])
        return resp

    def hides_vuln(user_id: int) -> bool:
        row = db.one("SELECT vuln_digest FROM users WHERE id = ?", (user_id,))
        return bool(row and row["vuln_digest"])

    def vuln_since(days: int | None = None) -> str:
        return (datetime.now(timezone.utc) - timedelta(days=days or settings.vuln_digest_days)).replace(microsecond=0).isoformat()

    def classify_vuln_quietly(since: str) -> None:
        """画面を開いたときに、未判定の記事を脆弱性かどうか判定しておく。

        定期処理の書き込みと重なってロックを待ちきれなくても、画面はエラーにせず、判定は次の機会に回す。
        """
        try:
            with db.connect() as conn, mute.short_busy(conn, 2000):
                vuln.ensure_classified(db, since)
        except sqlite3.OperationalError as e:
            log.warning("vuln classify skipped: %s", e)

    def vuln_unread(user_id: int, folder: str | None = None) -> int:
        """「脆弱性まとめ」の期間内の未読の脆弱性記事の数。"""
        sql = """SELECT COUNT(DISTINCT a.id) AS n FROM articles a
                 JOIN article_feeds af ON af.article_id = a.id
                 JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
                 LEFT JOIN user_articles ua ON ua.article_id = a.id AND ua.user_id = ?
                 WHERE a.vuln = 1 AND a.is_ad = 0 AND a.published_at >= ? AND ua.read_at IS NULL
                   AND COALESCE(ua.hidden, 0) = 0"""
        params: list = [user_id, user_id, vuln_since()]
        if folder is not None:
            sql += " AND s.folder = ?"
            params.append(folder)
        if mute.active(db, user_id):  # ミュート語を含む記事は数えない
            cond, mparams = mute.condition(user_id)
            sql += " AND " + cond
            params += mparams
        return db.one(sql, tuple(params))["n"]

    def folders_for(user_id: int):
        # 脆弱性ニュースをまとめる利用者は、フォルダの未読数にも数えない(一覧に出ないため)
        vuln_cond = "AND COALESCE(a.vuln, 0) = 0" if hides_vuln(user_id) else ""
        # ミュート語を含む記事も数えない
        mute_cond, mute_params = mute.condition(user_id) if mute.active(db, user_id) else ("1", [])
        vuln_cond += " AND " + mute_cond
        return db.query(
            """SELECT s.folder,
                      COUNT(DISTINCT s.feed_id) AS feeds,
                      (SELECT COUNT(DISTINCT a.id) FROM articles a
                         JOIN article_feeds af ON af.article_id = a.id
                         JOIN subscriptions s2 ON s2.feed_id = af.feed_id AND s2.user_id = ? AND s2.folder = s.folder
                         LEFT JOIN user_articles ua ON ua.article_id = a.id AND ua.user_id = ?
                         WHERE a.is_ad = 0 AND ua.read_at IS NULL AND COALESCE(ua.hidden, 0) = 0 {vuln_cond}) AS unread
               FROM subscriptions s WHERE s.user_id = ? GROUP BY s.folder ORDER BY s.folder""".format(vuln_cond=vuln_cond),
            (user_id, user_id, *mute_params, user_id),
        )

    # --- 認証 -----------------------------------------------------------------

    # 送信元(IP アドレス)ごとのログイン失敗の制限(メモリ上。auth.LoginThrottle)
    login_throttle = auth.LoginThrottle()
    app.state.login_throttle = login_throttle

    # --- twofa ---
    from . import twofa, twofa_web
    start_2fa = twofa_web.register(app, db=db, settings=settings, current_user=current_user, check_csrf=check_csrf,
                                   require_admin=require_admin, render=render, cookie_path=cookie_path,
                                   session_cookie=session_cookie, cookie_prefix=cookie_prefix,
                                   safe_next=_safe_next)
    # --- /twofa ---
    # --- passkey ---
    from . import passkey, passkey_web
    passkey_web.register(app, db=db, settings=settings, current_user=current_user, check_csrf=check_csrf,
                         require_admin=require_admin, render=render, cookie_path=cookie_path,
                         session_cookie=session_cookie, cookie_prefix=cookie_prefix,
                         safe_next=_safe_next, login_throttle=login_throttle)
    # ログイン画面に「パスキーでログイン」を出すか(NEWS_PASSKEY_ORIGIN が設定されているとき)
    templates.env.globals["passkey_login"] = passkey.available(settings)
    # --- /passkey ---
    # --- aikeys --- 利用者ごとの API キー
    aikeys_web.register(app, db=db, settings=settings, current_user=current_user, check_csrf=check_csrf, render=render)

    def own(user) -> Settings:
        """この利用者の API キー・サービスの選択を入れた設定。AI・翻訳を呼ぶ処理には、settings ではなくこれを渡す。"""
        return aikeys.for_user(db, settings, user["id"])
    # --- /aikeys ---

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/"):
        if current_user(request, require=False, allow_pw_change=True):
            return RedirectResponse("/", status_code=303)
        resp = render(request, "login.html", next=_safe_next(next), error=None)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/login")
    def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/")):
        username = username.strip()
        client = request.client.host if request.client else None
        # 同じ送信元からの失敗が多すぎるときは、パスワードを確かめずに断る(DB にも触れない)。
        # 通ったときは 1 回分を予約済みで、パスワードが合ったときだけ返す
        if not login_throttle.begin(client):
            resp = render(request, "login.html", next=_safe_next(next),
                          error="ログインの試行が多すぎます。しばらく待ってから再度お試しください。")
            resp.status_code = 429
            resp.headers["Retry-After"] = str(login_throttle.retry_after(client))
            resp.headers["Cache-Control"] = "no-store"
            return resp
        # 長すぎるユーザー名・パスワードは、記録も照合もせずに誤りとして扱う(login_failures を太らせない)
        if auth.username_too_long(username) or auth.password_too_long(password):
            resp = render(request, "login.html", next=_safe_next(next), error="ユーザー名またはパスワードが違います。")
            resp.headers["Cache-Control"] = "no-store"
            return resp
        # 確かめる前に 1 回分を予約する(同時に送られても、ロックの上限を超えてパスワードを確かめない)。
        # ロック中は記録を変えない(ロック中の試行でロックが延びたり、段階が進んだりしない)
        if not auth.begin_attempt(db, username):
            resp = render(request, "login.html", next=_safe_next(next),
                          error="ログインの失敗が続いたため、しばらく待ってから再度お試しください。")
            resp.headers["Cache-Control"] = "no-store"
            return resp
        user = db.one("SELECT * FROM users WHERE username = ?", (username,))
        # ユーザーが無いときも同じだけ時間をかけて照合する(応答時間でユーザー名の有無がわからないように)
        ok = auth.verify_password_or_dummy(password, user["password_hash"] if user else None)
        if user is None or not user["is_active"] or not ok:
            auth.attempt_failed(db, username)
            resp = render(request, "login.html", next=_safe_next(next), error="ユーザー名またはパスワードが違います。")
            resp.headers["Cache-Control"] = "no-store"
            return resp
        login_throttle.succeeded(client)
        # --- twofa ---
        if twofa.is_enabled(user):
            # 2 段階目が済むまでセッションは作らず、失敗の回数も消さない(コードの総当たりもロックの対象にする)。
            # 予約した 1 回分だけ返す
            auth.attempt_succeeded(db, username)
            return start_2fa(user, _safe_next(next))
        # --- /twofa ---
        auth.clear_failures(db, username)
        auth.take_failure_notice(db, user["id"])  # --- twofa --- 前回のログインからの誤りを一度だけ知らせる
        # このブラウザが持っていた古いログイン状態(別の利用者のものでも)は、残さずに消してから作る
        auth.delete_session(db, request.cookies.get(session_cookie))
        token, _ = auth.create_session(db, user["id"], settings.session_days)
        resp = RedirectResponse(_safe_next(next), status_code=303)
        resp.set_cookie(session_cookie, token, max_age=settings.session_days * 86400, httponly=True,
                        secure=settings.cookie_secure, samesite="lax", path=cookie_path)
        return resp

    @app.post("/logout")
    def logout(request: Request, csrf: str = Form(None)):
        user = current_user(request, allow_pw_change=True)
        check_csrf(request, user, csrf)
        auth.delete_session(db, request.cookies.get(session_cookie))
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(session_cookie, path=cookie_path, secure=settings.cookie_secure, httponly=True, samesite="lax")
        # この端末に保存した記事は、ページ側(static/offline.js)と Service Worker(static/sw.js)が消す。
        # Clear-Site-Data: "cache" は Service Worker のキャッシュを消さず、同じオリジンの別のアプリの
        # HTTP キャッシュまで消してしまうので使わない
        return resp

    @app.get("/password", response_class=HTMLResponse)
    def password_page(request: Request):
        user = current_user(request, allow_pw_change=True)
        return render(request, "password.html", user, error=None, done=False, needs_code=twofa.is_enabled(user))

    @app.post("/password", response_class=HTMLResponse)
    def password_change(request: Request, current: str = Form(...), new: str = Form(...), confirm: str = Form(...),
                        code: str = Form(""), csrf: str = Form(None)):
        user = current_user(request, allow_pw_change=True)
        check_csrf(request, user, csrf)
        needs_code = twofa.is_enabled(user)
        # 現在のパスワード(2FA 有効時は認証コードも)で本人確認する
        error = twofa_web.reauth(db, user, password=current, code=code if needs_code else None)
        if error == "パスワードが違います。":
            error = "現在のパスワードが違います。"
        elif error == "パスワードまたはコードが違います。":
            error = "現在のパスワードまたはコードが違います。"
        if error is None:
            if new != confirm:
                error = "新しいパスワードが一致しません。"
            else:
                error = auth.validate_new_password(new)
        if error:
            resp = render(request, "password.html", user, error=error, done=False, needs_code=needs_code)
            resp.headers["Cache-Control"] = "no-store"
            return resp
        db.execute("UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?",
                   (auth.hash_password(new), user["id"]))
        # 既存のセッションをすべて失効させ、今の端末には新しいセッショントークンを発行する
        new_token, new_csrf = auth.rotate_session(db, user["id"], settings.session_days, keep_csrf=user["csrf"])
        twofa.delete_user_challenges(db, user["id"])  # --- twofa --- 古いパスワードで始めた 2 段階目も無効にする
        done = "パスワードを変更しました。"
        # --- passkey --- パスキーはパスワードを変えても使えるので、覚えのないものが無いか確かめてもらう
        if passkey.count_for_user(db, user["id"]):
            done += "設定の「パスキー」に、覚えのないパスキーが無いかも確認してください。"
        # --- mcp --- MCP のトークンもパスワードを変えても使えるので、同じく確かめてもらう
        if mcptoken.count_for_user(db, user["id"]) or oauth.grant_count(db, user["id"]):
            done += "設定の「AI アプリから使う(MCP)」に、覚えのないトークン・接続が無いかも確認してください。"
        resp = RedirectResponse(auth.flash_url(new_csrf, "/", msg=done), status_code=303)
        resp.set_cookie(session_cookie, new_token, max_age=settings.session_days * 86400, httponly=True,
                        secure=settings.cookie_secure, samesite="lax", path=cookie_path)
        return resp

    # --- 記事一覧 ---------------------------------------------------------------

    def article_query(user_id: int, where: list[str], params: list, order: str, limit: int, offset: int = 0,
                      external: bool = False):
        if external:
            return external_query(user_id, where, params, order, limit, offset)
        sql = f"""
            SELECT a.id, a.url, a.title, a.title_ja, a.lang, a.published_at, a.text_snippet, a.image_url, a.is_ad, a.ad_reason,
                   a.vuln, a.vuln_ai, a.cluster_id, a.fetched_at, a.thumb_state, a.thumb_key,
                   ua.score, ua.ai_score, ua.ai_reason, ua.local_reason, ua.read_at, COALESCE(ua.starred, 0) AS starred,
                   ua.starred_at, ua.later_done_at, ua.opened_at,
                   COALESCE(ua.feedback, 0) AS feedback,
                   -- SQLite の仕様で、MIN() と同じ行(最初に記事を配信したフィード)の値が入る
                   MIN(af.rowid) AS first_link, s.folder AS folder,
                   COALESCE(NULLIF(s.title, ''), f.title) AS feed_title, f.id AS feed_id, f.site_url AS site_url
            FROM articles a
            JOIN article_feeds af ON af.article_id = a.id
            JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
            JOIN feeds f ON f.id = af.feed_id
            LEFT JOIN user_articles ua ON ua.article_id = a.id AND ua.user_id = ?
            WHERE {' AND '.join(where) if where else '1=1'}
            GROUP BY a.id ORDER BY {order} LIMIT ? OFFSET ?"""
        return db.query(sql, (user_id, user_id, *params, limit, offset))

    # --- later_add ---
    def external_query(user_id: int, where: list[str], params: list, order: str, limit: int, offset: int = 0):
        """article_query と同じ列を返す。購読しているフィードの記事に加えて、この利用者が URL を指定して
        「あとで読む」に入れた記事(user_articles.url_added_at かつ articles.owner_id がこの利用者、later_add.py)も対象にする。

        「あとで読む」の一覧と記事画面・記事の操作の API だけで使う(未読・すべての一覧やおすすめには出さない)。
        フィードの記事でなければ folder・feed_title・feed_id・site_url は NULL になる。
        """
        sql = f"""
            SELECT a.id, a.url, a.title, a.title_ja, a.lang, a.published_at, a.text_snippet, a.image_url, a.is_ad, a.ad_reason,
                   a.vuln, a.vuln_ai, a.cluster_id, a.fetched_at, a.thumb_state, a.thumb_key,
                   ua.score, ua.ai_score, ua.ai_reason, ua.local_reason, ua.read_at, COALESCE(ua.starred, 0) AS starred,
                   ua.starred_at, ua.later_done_at, ua.opened_at,
                   COALESCE(ua.feedback, 0) AS feedback,
                   -- 購読しているフィードの紐付けのうち最初のもの(無ければ NULL。そのときフィードの列も NULL)
                   MIN(CASE WHEN s.id IS NOT NULL THEN af.rowid END) AS first_link, s.folder AS folder,
                   COALESCE(NULLIF(s.title, ''), f.title) AS feed_title, f.id AS feed_id, f.site_url AS site_url
            FROM articles a
            LEFT JOIN article_feeds af ON af.article_id = a.id
            LEFT JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
            LEFT JOIN feeds f ON f.id = s.feed_id
            LEFT JOIN user_articles ua ON ua.article_id = a.id AND ua.user_id = ?
            WHERE (s.id IS NOT NULL OR {later_add.OWN_SQL}) AND {' AND '.join(where) if where else '1=1'}
            GROUP BY a.id ORDER BY {order} LIMIT ? OFFSET ?"""
        return db.query(sql, (user_id, user_id, *params, limit, offset))

    def own_article(user_id: int, article_id: int):
        """記事画面と記事の操作の API で使う、この利用者に見える記事(無ければ None)。"""
        rows = external_query(user_id, ["a.id = ?"], [article_id], "a.id", 1)
        return rows[0] if rows else None

    def with_same_url(user_id: int, ids: list[int]) -> list[int]:
        """ids に、同じ URL のほかのフィードの記事(この利用者が購読しているフィードのもの)を足す。

        同じ URL の記事でも、フィードによって内容(要約など)が違えば別の行になっている(fetcher.store_entries)。
        1 件を読めば(既読にすれば)ほかも既読にして、同じ記事が未読のまま一覧に残らないようにする。
        """
        out, seen = list(ids), set(ids)
        for aid in ids:
            for sid in later_add.same_url_articles(db, user_id, aid):
                if sid not in seen:
                    seen.add(sid)
                    out.append(sid)
        return out

    def picks_for(user_id: int, folder: str | None):
        since = (datetime.now(timezone.utc) - timedelta(hours=settings.pick_window_hours)).isoformat()
        where = ["a.is_ad = 0", "a.published_at >= ?", "ua.read_at IS NULL", "COALESCE(ua.hidden,0) = 0",
                 "COALESCE(ua.feedback,0) >= 0", "ua.score IS NOT NULL"]
        if hides_vuln(user_id):
            where.append("COALESCE(a.vuln, 0) = 0")
        params: list = [since]
        if folder is not None:
            where.append("s.folder = ?")
            params.append(folder)
        if mute.active(db, user_id):  # ミュート語を含む記事はおすすめにも出さない
            cond, mparams = mute.condition(user_id)
            where.append(cond)
            params += mparams
        rows = article_query(user_id, where, params, "ua.score DESC, a.published_at DESC", PICKS * 6)
        # --- watch ---
        # 注目語を含む記事を先頭に出す(watch.PICKS_MAX 件まで。まだ採点していない新着も出す。ミュートが優先)
        if watch.active(db, user_id):
            wcond, wparams = watch.condition(user_id)
            wwhere = [w for w in where if w != "ua.score IS NOT NULL"] + [wcond]
            wrows = article_query(user_id, wwhere, params + wparams,
                                  "COALESCE(ua.score, 0) DESC, a.published_at DESC", watch.PICKS_MAX * 3)
            rows = watch.pin(wrows, rows)
        # --- /watch ---
        picked, per_feed = [], {}
        for r in rows:
            if per_feed.get(r["feed_id"], 0) >= PICKS_PER_FEED:
                continue
            per_feed[r["feed_id"]] = per_feed.get(r["feed_id"], 0) + 1
            picked.append(r)
            if len(picked) >= PICKS:
                break
        return picked

    def list_filter(view: str, folder: str | None, feed: int | None,
                    hide_vuln: bool = False, mute_uid: int | None = None) -> tuple[list[str], list]:
        """一覧(表示・フォルダ・フィード)の絞り込み条件。article_query の WHERE に使う。

        view == "vuln" は「脆弱性まとめ」の記事。hide_vuln のときは、フォルダ・全体の一覧(未読・すべて)から
        脆弱性ニュースを外す(フィードを選んだ一覧と「あとで読む」には残す)。
        view == "later" は「あとで読む」のこれから読む記事、"later_done" は読み終えた記事。
        既読かどうか(スクロールでの既読を含む)とは関係なく、利用者が外すまで残る。
        mute_uid(ミュート語を登録している利用者の ID)を渡すと、未読・すべて・脆弱性まとめの一覧からその語を含む記事を外す
        (「あとで読む」と広告の一覧には残す)。
        """
        where = ["COALESCE(ua.hidden, 0) = 0"]
        params: list = []
        if view == "ads":
            where.append("a.is_ad = 1")
        elif view in history.VIEWS:  # --- read-history --- 読んだ記事は広告と判定したものも出す
            where += history.where(view)
        elif view not in LATER_VIEWS:
            where.append("a.is_ad = 0")
        if view == "vuln":
            where.append("a.vuln = 1")
        elif hide_vuln and feed is None and view in ("unread", "all"):
            where.append("COALESCE(a.vuln, 0) = 0")
        if view == "unread":
            where.append("ua.read_at IS NULL")
        elif view == "later":
            where += ["ua.starred = 1", "ua.later_done_at IS NULL"]
        elif view == "later_done":
            where += ["ua.starred = 1", "ua.later_done_at IS NOT NULL"]
        if folder is not None:
            where.append("s.folder = ?")
            params.append(folder)
        if feed is not None:
            where.append("f.id = ?")
            params.append(feed)
        if mute_uid is not None and view in ("unread", "all", "vuln"):
            cond, mparams = mute.condition(mute_uid)
            where.append(cond)
            params += mparams
        return where, params

    def unread_ids(uid: int, view: str, folder: str | None, feed: int | None, upto: int | None = None) -> list[int]:
        where, params = list_filter(view, folder, feed, hides_vuln(uid), uid if mute.active(db, uid) else None)
        where.append("ua.read_at IS NULL")
        if upto is not None:
            where.append("a.id <= ?")
            params.append(upto)
        sql = f"""SELECT DISTINCT a.id FROM articles a
                   JOIN article_feeds af ON af.article_id = a.id
                   JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
                   JOIN feeds f ON f.id = af.feed_id
                   LEFT JOIN user_articles ua ON ua.article_id = a.id AND ua.user_id = ?
                   WHERE {' AND '.join(where)}"""
        return [r[0] for r in db.query(sql, (uid, uid, *params))]

    LATER_ORDER = {"later": "ua.starred_at DESC, a.id DESC", "later_done": "ua.later_done_at DESC, a.id DESC"}
    LATER_TIME = {"later": "ua.starred_at", "later_done": "ua.later_done_at"}

    def later_rows(uid: int, view: str = "later", upto: str | None = None) -> list:
        """「あとで読む」の一覧(view は "later" か "later_done")の記事 ID と URL を、一覧と同じ順で返す。

        upto を渡すと、その時刻までに入れた(読み終えた一覧では、読み終えた)記事だけにする。
        """
        where, params = list_filter(view, None, None)
        if upto is not None:
            where.append(f"{LATER_TIME[view]} <= ?")
            params.append(upto)
        # --- later_add --- URL を指定して入れた記事(url_added_at)も含める(購読していないサイトの記事)
        sql = f"""SELECT a.id, a.url FROM articles a
                   JOIN user_articles ua ON ua.article_id = a.id AND ua.user_id = ?
                   WHERE ({later_add.OWN_SQL} OR EXISTS (
                            SELECT 1 FROM article_feeds af JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
                            WHERE af.article_id = a.id))
                     AND {' AND '.join(where)}
                   ORDER BY {LATER_ORDER[view]}"""
        return db.query(sql, (uid, uid, *params))

    def later_ids(uid: int) -> list[int]:
        """「あとで読む」のこれから読む記事の ID(一覧と同じ、入れたのが新しい順)。"""
        return [r["id"] for r in later_rows(uid)]

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, folder: str | None = None, feed: int | None = None, view: str = "unread",
             page: int = 1, after: str | None = None, fragment: int = 0, picked: str | None = None):
        """記事の一覧。fragment=1 は、下までスクロールしたときに続きとして足す記事の行だけを返す(static/app.js)。"""
        user = current_user(request)
        uid = user["id"]
        page = max(1, min(page, MAX_PAGE))
        if view == "starred":  # 以前の「スター」の URL
            view = "later"
        classify_vuln_quietly(vuln_since(settings.vuln_digest_days + 1))
        hide_vuln = bool(user["vuln_digest"])
        muting = mute.active(db, uid)
        mute_uid = uid if muting else None
        where, params = list_filter(view, folder, feed, hide_vuln, mute_uid)
        # 並び順: 「あとで読む」と履歴は決まった順。ほかは公開の新しい順(設定で古い順にできる)
        oldest_first = user["list_order"] == "old"
        order = LATER_ORDER.get(view) or history.ORDER.get(view) or (  # --- read-history ---
            "a.published_at ASC, a.id ASC" if oldest_first else "a.published_at DESC, a.id DESC")
        # 未読の一覧は、読むと(スクロールでの既読を含む)記事が減っていく。件数で読み飛ばす(OFFSET)と、
        # 前のページで既読になった件数だけ先の記事を飛ばしてしまうので、「次へ」は、このページの最後の
        # 記事の位置(並びの基準の日時と ID)から続ける。「あとで読む」(読み終えると一覧から減る・増える)と
        # 読んだ記事の履歴(読むと先頭に増える)も同じ。after が無い(または形が違う)ときは、これまでどおり page で数える
        cursor_col = CURSOR_COLUMNS.get(view)
        cursor = _list_cursor(after) if cursor_col else None
        if cursor is not None:
            ascending = oldest_first and view in PUBLISHED_ORDER_VIEWS
            where = [*where, f"(COALESCE({cursor_col}, ''), a.id) {'>' if ascending else '<'} (?, ?)"]
            params = [*params, *cursor]
        # おすすめは 1 ページ目の上にだけ出す。おすすめに選んだ記事は、どのページでも一覧から外す
        # (1 ページ目だけで外すと、2 ページ目以降の一覧に同じ記事がもう一度出る)。一覧の問い合わせで外すので、
        # 1 ページの件数と「次へ」の有無は、おすすめを除いた一覧で数える
        # 位置(after)から続けるときは、おすすめを選び直さず、1 ページ目に実際に出した記事(picked)だけを外す。
        # 読むと(スクロールでの既読を含む)次点の記事が新しいおすすめになるので、選び直して外すと、どこにも
        # 出していない記事が一覧から抜けてしまう
        has_picks = feed is None and view in ("unread", "all")
        show_picks = page == 1 and cursor is None and has_picks and not fragment
        pick_rows = picks_for(uid, folder) if has_picks and cursor is None else []
        pick_ids = ({p["id"] for p in pick_rows} if cursor is None else _picked_ids(picked)) if has_picks else set()
        if pick_ids:
            where = [*where, f"a.id NOT IN ({','.join('?' * len(pick_ids))})"]
            params = [*params, *sorted(pick_ids)]
        items = article_query(uid, where, params, order, PAGE_SIZE + 1, 0 if cursor else (page - 1) * PAGE_SIZE,
                              external=view in LATER_VIEWS or view in history.VIEWS)  # --- later_add / read-history ---
        has_more = len(items) > PAGE_SIZE and (cursor is not None or page < MAX_PAGE)
        items = items[:PAGE_SIZE]
        # 「次へ」の続きの位置(位置で続ける一覧だけ)
        next_after = None
        if cursor_col and has_more:
            next_after = f"{items[-1][cursor_col.split('.')[1]] or ''}~{items[-1]['id']}"
        next_picked = ",".join(str(i) for i in sorted(pick_ids)) if next_after else ""
        if fragment:
            # 続きの行だけ(画面の枠・おすすめ・件数などは作らない。読み込んだ側の画面にもうある)
            items = [i for i in items if i["id"] not in pick_ids]
            items, clusters = group_list(uid, user, view, [], items)[1:]
            return render(request, "_list_more.html", user, items=items, clusters=clusters, view=view,
                          watched=watch.marked_ids(db, uid, [], items, clusters),
                          more_url=more_url(folder, feed, view, next_after, next_picked))
        # 脆弱性まとめのカード(一覧から外した脆弱性ニュースの要点)
        vuln_card = None
        # フォルダの画面には出さない(脆弱性まとめはフォルダと同列の項目で、フォルダの中身ではない)
        if show_picks and hide_vuln and folder is None:
            vwhere, vparams = list_filter("vuln", folder, None, mute_uid=mute_uid)
            vwhere += ["a.published_at >= ?", "ua.read_at IS NULL"]
            vrows = article_query(uid, vwhere, [*vparams, vuln_since()], "a.published_at DESC", 1000)
            if vrows:
                vdays = vuln.build_digest(vrows, bool(user["translate_titles"]), kev.cve_set(db))
                vuln_card = {"stats": vuln.stats(vdays), "top": vuln.highlights(vdays, 3)}
        picks = pick_rows if show_picks else []
        # Web で見つけたおすすめ: トップページを開いたときに、条件を満たしていれば裏で検索を始める
        # (画像埋め込みなどのサブリクエストや外部サイト遷移で勝手に課金・検索が発火しないよう確認する)
        web = None
        if show_picks and folder is None and user["web_search"] and websearch.available(mine := own(user)):
            fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
            fetch_mode = request.headers.get("sec-fetch-mode", "").strip().lower()
            fetch_dest = request.headers.get("sec-fetch-dest", "").strip().lower()
            if (fetch_site in ("", "same-origin", "none")
                    and fetch_mode in ("", "navigate")
                    and fetch_dest in ("", "document")):
                websearch.maybe_start(db, mine, user)
            web = web_context(user, mine)
        feed_row = db.one("SELECT f.id, COALESCE(NULLIF(s.title,''), f.title) AS title, f.site_url FROM feeds f "
                          "JOIN subscriptions s ON s.feed_id = f.id AND s.user_id = ? WHERE f.id = ?",
                          (uid, feed)) if feed is not None else None
        ad_count = db.one(
            """SELECT COUNT(DISTINCT a.id) AS n FROM articles a JOIN article_feeds af ON af.article_id = a.id
               JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ? WHERE a.is_ad = 1""", (uid,))["n"]
        last_job = db.one("SELECT finished_at FROM job_log WHERE kind = 'cycle' AND finished_at IS NOT NULL "
                          "ORDER BY id DESC LIMIT 1")
        # 「すべて既読にする」: 表示した時点までに取得した記事だけを対象にする
        upto = db.one("SELECT COALESCE(MAX(id), 0) AS m FROM articles")["m"]
        unread_total = (len(unread_ids(uid, view, folder, feed, upto))
                        if view not in ("ads", *LATER_VIEWS, *history.VIEWS) else 0)
        later_total = (db.one("""SELECT COUNT(*) AS n FROM user_articles
                                 WHERE user_id = ? AND starred = 1 AND later_done_at IS NOT NULL""", (uid,))["n"]
                       if view in LATER_VIEWS else 0)
        # 「あとで読む」の書き出し・一括削除の対象(今見ている一覧の全ページ分)
        later_tab_total = len(later_rows(uid, view)) if view in LATER_VIEWS else 0
        # ミュートで一覧から外した記事の数(一覧の下に確認用のリンクを出す)
        # (この一覧にミュートが無ければ出ていた記事だけを数える: 未読の一覧なら未読だけ、脆弱性ニュースをまとめる
        # 利用者なら脆弱性ニュースを除く)
        muted_count = 0
        if muting and view in ("unread", "all") and folder is None and feed is None:
            muted_count = muted_total(uid, (["ua.read_at IS NULL"] if view == "unread" else [])
                                      + (["COALESCE(a.vuln, 0) = 0"] if hide_vuln else []))
        # 同じニュースをまとめる(このページに出る記事のうち、同じ話題の記事を代表の 1 件にまとめる)
        if view not in ("ads", *LATER_VIEWS):
            items = [i for i in items if i["id"] not in pick_ids]
        picks, items, clusters = group_list(uid, user, view, picks, items)
        watched = watch.marked_ids(db, uid, picks, items, clusters)  # --- watch ---
        return render(
            request, "home.html", user, unread_total=unread_total, upto=upto, vuln_card=vuln_card, web=web,
            later_done_total=later_total, later_tab_total=later_tab_total, later_upto=now_iso(),
            picks=picks, items=[i for i in items if i["id"] not in pick_ids] if show_picks else items, clusters=clusters,
            folders=folders_for(uid), folder=folder, feed=feed_row, view=view, page=page, has_more=has_more,
            next_after=next_after, next_picked=next_picked, by_cursor=cursor is not None,
            more_url=more_url(folder, feed, view, next_after, next_picked),
            ad_count=ad_count, last_job=last_job["finished_at"] if last_job else None, muted_count=muted_count,
            watched=watched,
            has_subs=bool(db.one("SELECT 1 FROM subscriptions WHERE user_id = ?", (uid,))),
        )

    def group_list(uid: int, user, view: str, picks: list, items: list) -> tuple[list, list, dict]:
        """一覧のおすすめと行を、同じニュースごとにまとめる(戻り値は picks, items, {代表の id: ほかの記事})。

        複数のフィードが配信した同じ URL の記事は、設定に関係なくまとめる(内容が違えば行が分かれている)。
        読んだ記事の履歴では、同じ URL の記事だけをまとめる(同じ話題ではまとめない)。広告・あとで読むはまとめない。
        """
        if view in ("ads", *LATER_VIEWS):
            return picks, items, {}
        by_story = bool(user["cluster_news"]) and view not in history.VIEWS
        # 同じ話題かどうかは、この利用者に見える記事どうしで確かめる(このページに無い記事を挟んだつながりも見る)
        shared = cluster.shared_cluster_ids([*picks, *items]) if by_story else []
        return cluster.group_page(picks, items, by_story=by_story,
                                  extra=cluster.visible_members(db, uid, shared) if shared else ())

    def more_url(folder: str | None, feed: int | None, view: str, next_after: str | None,
                 next_picked: str = "") -> str | None:
        """下までスクロールしたときに続きを読み込む URL(アプリの中のパス。続きが無ければ None)。"""
        if not next_after:
            return None
        q = ([("folder", folder)] if folder is not None else []) + ([("feed", str(feed))] if feed is not None else [])
        q += [("view", view), ("after", next_after)] + ([("picked", next_picked)] if next_picked else [])
        return "/?" + urlencode([*q, ("fragment", "1")])

    # --- Web で見つけたおすすめ -------------------------------------------------

    def web_context(user, mine: Settings) -> dict:
        picks = websearch.recent_picks(db, user["id"])
        words = mute.user_words(db, user["id"])
        if words:  # ミュート語を見出し・訳・説明に含むものは出さない
            picks = [p for p in picks if not mute.matched(words, p["title"], p["title_ja"], p["summary"])]
        return {**websearch.status(db, mine, user), "picks": picks}

    @app.get("/web-picks/section", response_class=HTMLResponse)
    def web_picks_section(request: Request):
        """トップページの「Web で見つけたおすすめ」欄だけを返す(検索が終わったら JS が差し替える)。"""
        user = current_user(request)
        if not user["web_search"] or not websearch.available(mine := own(user)):
            return HTMLResponse("")
        return render(request, "_webpicks.html", user, web=web_context(user, mine))

    @app.get("/api/web-picks/status")
    def web_picks_status(request: Request):
        user = current_user(request)
        return {"running": websearch.is_running(db, user["id"])}

    @app.post("/web-picks/search")
    def web_picks_search(request: Request, csrf: str = Form(None)):
        """「今すぐ探す」: 再検索の間隔を待たずに検索する(24 時間の上限は守る)。"""
        user = current_user(request)
        check_csrf(request, user, csrf)
        result = websearch.maybe_start(db, own(user), user, force=True)
        msg = {"limit": "24 時間あたりの Web 検索の上限に達しています。しばらくしてからお試しください。",
               "disabled": "Web 検索は設定でオフになっています。",
               "unavailable": "Web 検索は使えません(設定の「AI の API キー」に Claude のキーが登録されていないか、AI が無効です)。"}.get(result)
        return flash_redirect(user, "/#web-picks", msg=msg)

    @app.post("/api/web-picks/{pick_id}/{action}")
    def web_pick_action(request: Request, pick_id: int, action: str):
        user = current_user(request)
        check_csrf(request, user, None)
        col = {"open": "opened_at", "dismiss": "dismissed_at"}.get(action)
        if col is None:
            raise HTTPException(404)
        # db.execute の戻り値は UPDATE では件数にならないことがあるので、先に持ち主を確かめる
        if not db.one("SELECT 1 FROM web_picks WHERE id = ? AND user_id = ?", (pick_id, user["id"])):
            raise HTTPException(404)
        db.execute(f"UPDATE web_picks SET {col} = COALESCE({col}, ?) WHERE id = ? AND user_id = ?",
                   (now_iso(), pick_id, user["id"]))
        return {"ok": True}

    @app.get("/vuln", response_class=HTMLResponse)
    def vuln_digest(request: Request, view: str = "unread", days: int | None = None, folder: str | None = None):
        """脆弱性関連ニュースのまとめ(日ごと・トピックごと)。"""
        user = current_user(request)
        uid = user["id"]
        view = "all" if view == "all" else "unread"
        days = days if days in (1, 3, 7, 14, 30) else settings.vuln_digest_days
        classify_vuln_quietly(vuln_since(days + 1))
        where, params = list_filter("vuln", folder, None, mute_uid=uid if mute.active(db, uid) else None)
        where.append("a.published_at >= ?")
        params.append(vuln_since(days))
        if view == "unread":
            where.append("ua.read_at IS NULL")
        rows = article_query(uid, where, params, "a.published_at DESC", 2000)
        vdays = vuln.build_digest(rows, bool(user["translate_titles"]), kev.cve_set(db))
        upto = db.one("SELECT COALESCE(MAX(id), 0) AS m FROM articles")["m"]
        unread_total = len(unread_ids(uid, "vuln", folder, None, upto))
        return render(request, "vuln.html", user, days=vdays, stats=vuln.stats(vdays), view=view, period=days,
                      folder=folder, feed=None, folders=folders_for(uid), upto=upto,
                      unread_total=unread_total, ai_enabled=own(user).ai_enabled and settings.vuln_ai_daily_limit > 0,
                      default_days=settings.vuln_digest_days)

    # --- digest --- 未読ダイジェスト(digest_web.py)
    digest_web.register(app, db=db, settings=settings, current_user=current_user, check_csrf=check_csrf, render=render,
                        folders_for=folders_for, vuln_unread=vuln_unread, with_same_url=with_same_url)
    # --- mcp --- AI アプリからの接続(POST /mcp)と、設定画面のトークンの発行・失効
    mcp_server.register(app, db=db, settings=settings, article_query=article_query, external_query=external_query,
                        picks_for=picks_for, list_filter=list_filter, own_article=own_article, folders_for=folders_for,
                        list_cursor=_list_cursor, cursor_columns=CURSOR_COLUMNS)
    mcp_web.register(app, db=db, settings=settings, current_user=current_user, check_csrf=check_csrf, render=render,
                     flash_redirect=flash_redirect)
    # --- oauth --- claude.ai などからの OAuth での接続(メタデータ、許可の画面、トークン、取り消し)
    oauth_web.register(app, db=db, settings=settings, current_user=current_user, check_csrf=check_csrf, render=render,
                       flash_redirect=flash_redirect, route_path=route_path)
    # --- /mcp ---

    @app.get("/a/{article_id}", response_class=HTMLResponse)
    def read_article(request: Request, article_id: int):
        user = current_user(request)
        a = own_article(user["id"], article_id)  # --- later_add ---
        if a is None:
            raise HTTPException(404, "記事が見つかりません。")
        art = db.one("SELECT summary_html, full_html, full_status, author FROM articles WHERE id = ?", (article_id,))
        # 「この端末に保存」でまとめて取得するときは既読にしない(開いて読んだわけではないため)。
        # 別のサイトのページからの移動(Sec-Fetch-Site が same-site・cross-site)や、画像埋め込みなどの
        # サブリクエスト(Sec-Fetch-Mode / Sec-Fetch-Dest が navigate / document 以外)でも既読にしない。
        fetch_site = request.headers.get("sec-fetch-site", "none").strip().lower()
        fetch_mode = request.headers.get("sec-fetch-mode", "").strip().lower()
        fetch_dest = request.headers.get("sec-fetch-dest", "").strip().lower()
        if (request.headers.get("x-kiji-offline") != "1"
                and fetch_site in ("same-origin", "none")
                and fetch_mode in ("", "navigate")
                and fetch_dest in ("", "document")):
            ts = now_iso()
            # --- read-history --- opened_at: 「最近読んだ」の「開いた記事」に使う(開くたびに更新)
            db.execute(
                """INSERT INTO user_articles(user_id, article_id, read_at, opened_at) VALUES (?,?,?,?)
                   ON CONFLICT(user_id, article_id) DO UPDATE SET read_at = COALESCE(read_at, excluded.read_at),
                   opened_at = excluded.opened_at""",
                (user["id"], article_id, ts, ts),
            )
            # 同じ記事をほかのフィードも配信していれば、そちらも既読にする(開いた記録は付けない)
            for sid in with_same_url(user["id"], [article_id])[1:]:
                db.execute(
                    """INSERT INTO user_articles(user_id, article_id, read_at) VALUES (?,?,?)
                       ON CONFLICT(user_id, article_id) DO UPDATE SET read_at = excluded.read_at
                       WHERE user_articles.read_at IS NULL""",
                    (user["id"], sid, ts),
                )
        foreign = translate.lang_of(db, article_id) == "foreign"
        # 「あとで読む」のこれから読む記事なら、まとめ読み用に前後の位置を出す
        later = None
        queue = later_ids(user["id"])
        if article_id in queue:
            i = queue.index(article_id)
            later = {"pos": i + 1, "total": len(queue), "next": queue[i + 1] if i + 1 < len(queue) else None}
        # --- related ---
        # 関連記事(「この端末に保存」でまとめて取得するときは作らない。失敗しても記事は表示する)
        rel = []
        if request.headers.get("x-kiji-offline") != "1":
            try:
                since = (datetime.now(timezone.utc) - timedelta(days=settings.retention_days)).replace(microsecond=0).isoformat()
                rel = related.for_article(db, user["id"], a, since=since)
            except Exception:
                log.exception("related articles failed")
        # --- /related ---
        mine = own(user)
        return render(request, "reader.html", user, a=a, body=art, folders=folders_for(user["id"]), later=later,
                      later_nav=len(queue), related=rel,
                      watched=watch.marked_ids(db, user["id"], [a]),  # --- watch ---
                      foreign=foreign, translate_available=translate.current_provider(mine) is not None,
                      # 保存済みの要点は、自分の API キーが無くても表示できる
                      summary_on=summarize.available(mine) or summarize.cached_summary(db, article_id) is not None,
                      trans_cached=foreign and translate.cached_translation(db, article_id) is not None)

    # --- thumbs --- 記事一覧のサムネイル。この利用者に見える記事だけ、縮小して保存した画像を返す
    # (無ければ取得・縮小する。画像が無い・取れないときは NO IMAGE の画像へ転送する)
    @app.get("/thumb/{article_id}")
    async def article_thumb(request: Request, article_id: int):
        user = current_user(request)
        if own_article(user["id"], article_id) is None:
            raise HTTPException(404, "記事が見つかりません。")
        data = await thumbs.ensure(db, settings, article_id)
        if data is None:
            # 接頭辞(root)は RootPathMiddleware が付ける(ここで付けると二重になる)
            return RedirectResponse(f"/static/noimage.svg?v={NOIMAGE_VERSION}", status_code=302)
        return Response(content=data, media_type="image/webp", headers={
            "Cache-Control": "private, max-age=604800",
            # 画像として直接開かれても、何も読み込ませず、スクリプトも動かさない
            "Content-Security-Policy": "default-src 'none'; sandbox",
        })

    @app.post("/api/articles/{article_id}/opened")
    def article_opened(request: Request, article_id: int):
        """一覧の「元記事を開く」で元記事を開いたことを記録する(既読にはしない。フィードの整理の候補に使う)。"""
        user = current_user(request)
        check_csrf(request, user, None)
        if not article_query(user["id"], ["a.id = ?"], [article_id], "a.id", 1):
            raise HTTPException(404)
        db.execute(
            """INSERT INTO user_articles(user_id, article_id, orig_opened_at) VALUES (?,?,?)
               ON CONFLICT(user_id, article_id) DO UPDATE SET orig_opened_at = COALESCE(orig_opened_at, excluded.orig_opened_at)""",
            (user["id"], article_id, now_iso()),
        )
        return {"ok": True}

    @app.post("/api/articles/{article_id}/full")
    async def full_text(request: Request, article_id: int):
        user = current_user(request)
        check_csrf(request, user, None)
        if own_article(user["id"], article_id) is None:
            raise HTTPException(404)
        html = await extract.fetch_full_text(db, article_id, settings)
        if not html:
            return JSONResponse({"ok": False, "message": "本文を取得できませんでした。元記事を開いてください"
                                                         "(取得し直せるのは 10 分ほどたってからです)。"})
        return JSONResponse({"ok": True, "html": html})

    @app.post("/api/articles/{article_id}/translate")
    async def translate_article(request: Request, article_id: int):
        user = current_user(request)
        check_csrf(request, user, None)
        if own_article(user["id"], article_id) is None:
            raise HTTPException(404)
        result = await asyncio.to_thread(translate.translate_article, db, article_id, user["id"], own(user))
        return JSONResponse(result)

    @app.post("/api/articles/{article_id}/summary")
    async def summarize_article(request: Request, article_id: int):
        """記事の要点(AI)。保存済みならそれを返す。"""
        user = current_user(request)
        check_csrf(request, user, None)
        if own_article(user["id"], article_id) is None:
            raise HTTPException(404)
        result = await asyncio.to_thread(summarize.summarize_article, db, article_id, user["id"], own(user))
        return JSONResponse(result)

    @app.post("/api/articles/{article_id}/state")
    async def article_state(request: Request, article_id: int):
        user = current_user(request)
        check_csrf(request, user, None)
        data = await _json_object(request)
        # 書き込みは別の処理(フィードの取得など)のロックを待つことがある。待つ間に、ほかの要求まで
        # 止めないよう、スレッドで行う(下の mark_read も同じ)
        return await run_in_threadpool(set_state, user, article_id, data)

    def set_state(user, article_id: int, data: dict) -> dict:
        # --- robust-input --- 値の型を確かめる。真偽の欄は JSON の true / false だけ("false" などの文字列を
        # 真として扱わない)、feedback は -1・0・1 の整数だけ(static/app.js が送るのはこの形)
        for key in ("starred", "later_done", "read", "hidden"):
            if key in data and not isinstance(data[key], bool):
                raise HTTPException(400, f"{key} が不正です。")
        if "feedback" in data and (type(data["feedback"]) is not int or data["feedback"] not in (-1, 0, 1)):
            raise HTTPException(400, "feedback が不正です。")
        if own_article(user["id"], article_id) is None:
            raise HTTPException(404)
        db.execute("INSERT OR IGNORE INTO user_articles(user_id, article_id) VALUES (?,?)", (user["id"], article_id))
        sets, params = [], []
        if "starred" in data:  # 「あとで読む」に入れる / 外す
            if data["starred"]:
                # 入れ直したときは、これから読む記事として先頭に戻す
                sets += ["starred_at = CASE WHEN starred = 1 AND later_done_at IS NULL THEN starred_at ELSE ? END",
                         "starred = 1", "later_done_at = NULL"]
                params.append(now_iso())
            else:
                sets += ["starred = 0", "starred_at = NULL", "later_done_at = NULL"]
        if "later_done" in data:  # 「あとで読む」で読み終えた / これから読むに戻す
            sets.append("later_done_at = CASE WHEN starred = 1 THEN ? ELSE NULL END")
            params.append(now_iso() if data["later_done"] else None)
        if "feedback" in data:
            sets.append("feedback = ?")
            params.append(data["feedback"])
        if "read" in data:
            sets.append("read_at = ?")
            params.append(now_iso() if data["read"] else None)
        if "hidden" in data:
            sets.append("hidden = ?")
            params.append(1 if data["hidden"] else 0)
        if sets:
            db.execute(f"UPDATE user_articles SET {', '.join(sets)} WHERE user_id = ? AND article_id = ?",
                       (*params, user["id"], article_id))
        if "read" in data:
            # 同じ記事をほかのフィードも配信していれば、既読・未読をそろえる
            ts = now_iso() if data["read"] else None
            for sid in with_same_url(user["id"], [article_id])[1:]:
                db.execute(
                    """INSERT INTO user_articles(user_id, article_id, read_at) VALUES (?,?,?)
                       ON CONFLICT(user_id, article_id) DO UPDATE SET read_at = excluded.read_at""",
                    (user["id"], sid, ts),
                )
        if "feedback" in data:
            # 「興味なし」にした記事と同じ記事が、別のフィードの行でおすすめに出てこないようにする
            for sid in with_same_url(user["id"], [article_id])[1:]:
                db.execute(
                    """INSERT INTO user_articles(user_id, article_id, feedback) VALUES (?,?,?)
                       ON CONFLICT(user_id, article_id) DO UPDATE SET feedback = excluded.feedback""",
                    (user["id"], sid, data["feedback"]),
                )
        row = db.one("SELECT starred, later_done_at, feedback, read_at, hidden FROM user_articles "
                     "WHERE user_id = ? AND article_id = ?", (user["id"], article_id))
        return {"starred": bool(row["starred"]), "later_done": row["later_done_at"] is not None,
                "feedback": row["feedback"], "read": row["read_at"] is not None, "hidden": bool(row["hidden"]),
                "later_count": len(later_ids(user["id"]))}

    @app.post("/later/{article_id}/done")
    def later_done(request: Request, article_id: int, csrf: str = Form(None)):
        """記事画面の「読み終えて次へ」: 読み終えた記事にして、あとで読むの次の記事へ進む。"""
        user = current_user(request)
        check_csrf(request, user, csrf)
        queue = later_ids(user["id"])
        if article_id in queue:
            i = queue.index(article_id)
            db.execute("UPDATE user_articles SET later_done_at = ? WHERE user_id = ? AND article_id = ? AND starred = 1",
                       (now_iso(), user["id"], article_id))
            if i + 1 < len(queue):
                return RedirectResponse(f"/a/{queue[i + 1]}", status_code=303)
            rest = len(queue) - 1
            msg = (f"読み終えました。あとで読む記事は残り {rest} 件です。" if rest
                   else "あとで読む記事をすべて読み終えました。")
        else:
            msg = "この記事は「あとで読む」に入っていません。"
        return flash_redirect(user, "/?view=later", msg=msg)

    @app.get("/later/export")
    def later_export(request: Request, view: str = "later"):
        """「あとで読む」の一覧(これから読む / 読み終えた)の記事 URL を、1 行 1 URL のテキストで書き出す。"""
        user = current_user(request)
        if view not in LATER_VIEWS:
            raise HTTPException(400, "view が不正です。")
        urls = [r["url"] for r in later_rows(user["id"], view) if r["url"]]
        name = "kiji-later" if view == "later" else "kiji-later-done"
        stamp = datetime.now(JST).strftime("%Y%m%d")
        return PlainTextResponse("".join(u + "\n" for u in urls),
                                 headers={"Content-Disposition": f'attachment; filename="{name}-{stamp}.txt"',
                                          "Cache-Control": "no-store"})

    @app.post("/later/clear")
    def later_clear(request: Request, view: str = Form("later"), upto: str = Form(...), csrf: str = Form(None)):
        """「あとで読む」の一覧(これから読む / 読み終えた)の記事を、まとめてあとで読むから外す。

        記事そのものや既読・興味あり/なしの記録は消さない。画面を表示した時刻(upto)より後に
        入れた(読み終えた)記事は対象にしない。
        """
        user = current_user(request)
        check_csrf(request, user, csrf)
        if view not in LATER_VIEWS:
            raise HTTPException(400, "view が不正です。")
        ids = [r["id"] for r in later_rows(user["id"], view, upto)]
        with db.connect() as conn:
            for aid in ids:
                conn.execute("""UPDATE user_articles SET starred = 0, starred_at = NULL, later_done_at = NULL
                                WHERE user_id = ? AND article_id = ? AND starred = 1""", (user["id"], aid))
        label = "これから読む" if view == "later" else "読み終えた"
        return flash_redirect(user, f"/?view={view}", msg=f"「{label}」の {len(ids)} 件をあとで読むから削除しました。")

    # --- later_add --- URL を指定して「あとで読む」に入れる(ブックマークレット・Android の共有・貼り付け。later_add.py)

    def later_add_page(request: Request, user, url: str = "", title: str = "", error: str | None = None,
                       status: int = 200):
        uid = user["id"]
        clean = later_add.clean_url(url)
        existing = None
        if clean:
            aid = later_add.visible_article(db, uid, article_key(clean))
            if aid is not None:
                existing = {"id": aid, "in_later": later_add.in_later(db, uid, aid)}
        resp = render(request, "later_add.html", user, url=clean or "", title=later_add.clean_title(title),
                      invalid=bool(url.strip()) and not clean, existing=existing, error=error,
                      rate=later_add.RATE_PER_HOUR, folders=folders_for(uid), folder=None, feed=None, view="later")
        resp.status_code = status
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/later/add", response_class=HTMLResponse)
    def later_add_form(request: Request, url: str = "", title: str = ""):
        """確認画面(GET では何も変えない)。url が無ければ、貼り付け欄とブックマークレットの案内だけを出す。"""
        url, title = url[:later_add.MAX_URL_LEN + 1], title[:later_add.MAX_TITLE_LEN]
        user = current_user(request, require=False)
        if user is None:
            # ログインした後に同じ確認画面へ戻れるよう、指定された URL と見出しも next に入れる
            qs = urlencode([(k, v) for k, v in (("url", url), ("title", title)) if v])
            raise Redirect("/login?next=" + quote("/later/add" + ("?" + qs if qs else ""), safe=""))
        return later_add_page(request, user, url, title)

    @app.post("/later/add")
    async def later_add_submit(request: Request, url: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        result = await later_add.add(db, settings, user["id"], url[:later_add.MAX_URL_LEN + 1])
        if not result.ok:
            return later_add_page(request, user, url[:later_add.MAX_URL_LEN + 1], "", error=result.message,
                                  status=result.status)
        return flash_redirect(user, "/?view=later", msg=result.message)

    @app.get("/share")
    def share_target(request: Request, url: str = "", text: str = "", title: str = ""):
        """Android の「共有」の送り先(manifest.webmanifest の share_target)。記事の URL を選んで確認画面へ送る。"""
        url, text, title = url[:4096], text[:4096], title[:1000]
        picked = later_add.pick_shared_url(url, text, title)
        params = [("url", picked or (url or text).strip()[:later_add.MAX_URL_LEN])]
        # 見出しが URL そのもののときは渡さない
        if title.strip() and not later_add.clean_url(title.strip()):
            params.append(("title", later_add.clean_title(title)))
        return RedirectResponse("/later/add?" + urlencode(params), status_code=303)

    @app.post("/api/mark-read")
    async def mark_read(request: Request):
        """指定した記事をまとめて既読にする(「表示中の記事を既読にする」とスクロールでの既読)。

        購読しているフィードの記事だけを対象にし、サイドバー用にフォルダごとの未読数を返す。
        """
        user = current_user(request)
        check_csrf(request, user, None)
        data = await _json_object(request)
        return await run_in_threadpool(mark_ids_read, user, data)

    def mark_ids_read(user, data: dict) -> dict:
        # --- robust-input --- ids は整数(JSON の数値)の配列だけ。真偽値・小数・文字列や、SQLite の整数に
        # 入らない値は受け付けない(static/app.js が送るのは記事 ID の数値の配列)
        raw_ids = data.get("ids", [])
        if not isinstance(raw_ids, list) or any(
                type(i) is not int or not _INT64_MIN <= i <= _INT64_MAX for i in raw_ids):
            raise HTTPException(400, "ids が不正です。")
        ids = sorted(set(raw_ids))[:500]
        marked = 0
        if ids:
            marks = ",".join("?" * len(ids))
            with db.connect() as conn:
                visible = [r[0] for r in conn.execute(
                    f"""SELECT DISTINCT af.article_id FROM article_feeds af
                        JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
                        WHERE af.article_id IN ({marks})
                        UNION
                        SELECT ua.article_id FROM user_articles ua JOIN articles a ON a.id = ua.article_id
                        WHERE ua.user_id = ? AND {later_add.OWN_SQL} AND ua.article_id IN ({marks})""",  # --- later_add ---
                    (user["id"], *ids, user["id"], *ids),
                )]
                ts = now_iso()
                for aid in with_same_url(user["id"], visible):
                    cur = conn.execute(
                        """INSERT INTO user_articles(user_id, article_id, read_at) VALUES (?,?,?)
                           ON CONFLICT(user_id, article_id) DO UPDATE SET read_at = excluded.read_at
                           WHERE user_articles.read_at IS NULL""",
                        (user["id"], aid, ts),
                    )
                    marked += cur.rowcount
        unread = {f["folder"]: f["unread"] for f in folders_for(user["id"])} if data.get("counts") else None
        vuln_count = vuln_unread(user["id"]) if data.get("counts") and user["vuln_digest"] else None
        return {"ok": True, "count": marked, "unread": unread, "vuln_unread": vuln_count}

    @app.post("/mark-all-read")
    def mark_all_read(request: Request, view: str = Form("unread"), folder: str | None = Form(None),
                      has_folder: str = Form(""), feed: int | None = Form(None), upto: int = Form(...),
                      next: str = Form("/"), csrf: str = Form(None)):
        """今見ている一覧の未読記事を、ページをまたいでまとめて既読にする。"""
        user = current_user(request)
        check_csrf(request, user, csrf)
        folder = (folder or "") if has_folder == "1" else None
        ids = unread_ids(user["id"], view, folder, feed, upto)
        ts = now_iso()
        marked = []  # --- read-history --- 実際に既読にした記事(「元に戻す」の対象)
        with db.connect() as conn:
            for aid in with_same_url(user["id"], ids):  # 同じ記事のほかのフィードの行も
                cur = conn.execute(
                    """INSERT INTO user_articles(user_id, article_id, read_at) VALUES (?,?,?)
                       ON CONFLICT(user_id, article_id) DO UPDATE SET read_at = excluded.read_at
                       WHERE user_articles.read_at IS NULL""",
                    (user["id"], aid, ts),
                )
                if cur.rowcount:
                    marked.append(aid)
        batch_id = history.record_batch(db, user["id"], marked)
        params = auth.flash_params(user["csrf"], msg=f"{len(marked)} 件を既読にしました。")
        if batch_id:
            params["undo"] = str(batch_id)
        return RedirectResponse(_next_with_query(next, params), status_code=303)

    # --- read-history ---
    @app.post("/mark-all-read/undo")
    def undo_mark_all_read(request: Request, batch: int = Form(...), next: str = Form("/"), csrf: str = Form(None)):
        """「すべて既読にする」を取り消す(その操作で既読にした記事のうち、今も既読のものを未読に戻す)。"""
        user = current_user(request)
        check_csrf(request, user, csrf)
        restored = history.undo(db, user["id"], batch)
        if restored is None:
            msg = "元に戻せませんでした(取り消し済みか、時間がたちすぎています)。"
        else:
            msg = f"{restored} 件を未読に戻しました。"
        return RedirectResponse(_next_with_query(next, auth.flash_params(user["csrf"], msg=msg)), status_code=303)
    # --- /read-history ---

    from . import inflight
    profile_gate = inflight.Gate(per_user=1)
    rescore_gate = inflight.Gate(per_user=1)
    profile_history: dict[int, list[float]] = {}
    rescore_history: dict[int, list[float]] = {}
    PROFILE_DAILY_LIMIT = 10
    RESCORE_HOURLY_LIMIT = 20

    def _allow_window(bucket: dict[int, list[float]], lock, uid: int, window_sec: float, limit: int) -> bool:
        now_t = time.monotonic()
        with lock:
            recent = [t for t in bucket.get(uid, ()) if now_t - t < window_sec]
            if len(recent) >= limit:
                bucket[uid] = recent
                return False
            recent.append(now_t)
            bucket[uid] = recent
            return True

    @app.post("/api/rescore")
    async def rescore(request: Request):
        user = current_user(request)
        check_csrf(request, user, None)
        uid = user["id"]
        if not _allow_window(rescore_history, rescore_gate.limit_lock, uid, 3600.0, RESCORE_HOURLY_LIMIT):
            raise HTTPException(429, "再計算の回数が上限に達しました。しばらく待ってから再度お試しください。")
        mine = own(user)

        def run_rescore():
            with rescore_gate.enter(uid, uid) as state:
                if state != inflight.RUN:
                    return None
                return recommend.rescore_user(db, uid, mine)

        result = await asyncio.to_thread(run_rescore)
        if result is None:
            raise HTTPException(429, "すでに再計算を実行中です。終わってから再度お試しください。")
        return result

    # --- 設定 -----------------------------------------------------------------

    def cleanup_ready_label() -> str | None:
        """「読んでいない」の判定を始める日(まだ先なら日本時間の日付、始まっていれば None)。"""
        ready = feedcleanup.unread_ready_at(db, settings.retention_days)
        if ready and ready > datetime.now(timezone.utc):
            return ready.astimezone(JST).strftime("%Y-%m-%d")
        return None

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        user = current_user(request)
        subs = db.query(
            """SELECT s.id, s.folder, COALESCE(NULLIF(s.title,''), f.title) AS title, f.url, f.site_url, f.status,
                      f.last_error, f.last_success_at, f.last_entry_at, f.id AS feed_id,
                      f.kind, pr.note AS rule_note, pr.changed_at AS rule_changed_at  -- pagefeed
               FROM subscriptions s JOIN feeds f ON f.id = s.feed_id
               LEFT JOIN page_rules pr ON pr.feed_id = f.id  -- pagefeed
               WHERE s.user_id = ?
               ORDER BY s.folder, title""",
            (user["id"],),
        )
        grouped: dict[str, list] = {}
        for s in subs:
            grouped.setdefault(s["folder"], []).append(s)
        mine = own(user)
        resp = render(request, "settings.html", user, grouped=grouped, sub_count=len(subs),
                      folder_names=sorted(grouped.keys()),
                      passkey_count=passkey.count_for_user(db, user["id"]),  # --- passkey ---
                      mcp_count=mcptoken.count_for_user(db, user["id"]) + oauth.grant_count(db, user["id"]),  # --- mcp ---
                      default_profile=recommend.profile_from_subscriptions(db, user["id"]),
                      ai=aikeys.overview(db, settings, user["id"]), ai_enabled=mine.ai_enabled,  # --- aikeys ---
                      summary_available=summarize.available(mine),
                      providers=[(name, label, translators.configured(mine, name))
                                 for name, label in translators.PROVIDERS],
                      translate_provider=translate.current_provider(mine),
                      web=websearch.status(db, mine, user),
                      mute_max_words=mute.MAX_WORDS, mute_max_len=mute.MAX_LEN,
                      cleanup=feedcleanup.candidates(db, user["id"], settings.retention_days),
                      cleanup_ready=cleanup_ready_label(),
                      cleanup_window=feedcleanup.window_days(settings.retention_days),
                      cleanup_const=feedcleanup,
                      notify_on=notify.enabled(settings), notify_services=notify.SERVICES,
                      notify_levels=notify.LEVELS, notify_mask=notify.mask(user["notify_url"]),
                      notify_used=notify.used_today(db, user["id"]) if user["notify_service"] else 0,
                      kev_status=kev.status(db),
                      display_fields=display.FIELDS,  # --- display-prefs ---
                      watch_picks_max=watch.PICKS_MAX)  # --- watch ---
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/settings/profile")
    def save_profile(request: Request, profile: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        db.execute("UPDATE users SET interest_profile = ?, profile_updated_at = ? WHERE id = ?",
                   (profile.strip()[:4000], now_iso(), user["id"]))
        recommend.rescore_user(db, user["id"], settings, use_ai=False)
        # プロファイルが変わったら AI 判定をやり直す
        db.execute("UPDATE user_articles SET ai_scored_at = NULL, ai_score = NULL WHERE user_id = ? AND read_at IS NULL",
                   (user["id"],))
        return flash_redirect(user, "/settings#profile", msg="興味プロファイルを保存しました。おすすめは次回の更新で反映されます。")

    @app.post("/settings/reading")
    def save_reading(request: Request, scroll_read: str = Form(""), translate_titles: str = Form(""),
                     show_thumbs: str = Form(""),
                     translate_body_auto: str = Form(""), vuln_digest: str = Form(""),
                     translate_provider: str = Form(""), summary_auto: str = Form(""), cluster_news: str = Form(""),
                     list_order: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        mine = own(user)
        if translate_provider and translate_provider in translators.available(mine):  # 自分の API キーで使えるものだけ
            translate.set_provider(db, user["id"], translate_provider)
        new_vuln = 1 if vuln_digest == "1" else 0
        db.execute(
            "UPDATE users SET mark_read_on_scroll = ?, translate_titles = ?, translate_body_auto = ?, vuln_digest = ? "
            "WHERE id = ?",
            (1 if scroll_read == "1" else 0, 1 if translate_titles == "1" else 0,
             1 if translate_body_auto == "1" else 0, new_vuln, user["id"]),
        )
        if summarize.available(mine):  # 機能が使えないときは欄を出さないので、値を変えない
            db.execute("UPDATE users SET summary_auto = ? WHERE id = ?", (1 if summary_auto == "1" else 0, user["id"]))
        db.execute("UPDATE users SET cluster_news = ? WHERE id = ?", (1 if cluster_news == "1" else 0, user["id"]))
        db.execute("UPDATE users SET show_thumbs = ? WHERE id = ?", (1 if show_thumbs == "1" else 0, user["id"]))  # --- thumbs ---
        if list_order in LIST_ORDERS:  # 欄の無い古い画面から送られたときは変えない
            db.execute("UPDATE users SET list_order = ? WHERE id = ?", (list_order, user["id"]))
        if new_vuln != user["vuln_digest"]:
            # おすすめの候補が変わるので、ローカル判定だけ計算し直す(AI 採点は次回の更新で)
            recommend.rescore_user(db, user["id"], settings, use_ai=False)
        return flash_redirect(user, "/settings#reading", msg="読み方の設定を保存しました。")

    # --- display-prefs ---
    @app.post("/settings/display")
    def save_display(request: Request, font: str = Form(""), line_height: str = Form(""), width: str = Form(""),
                     theme: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        values = display.validate({"font": font, "line_height": line_height, "width": width, "theme": theme})
        if values is None:
            return flash_redirect(user, "/settings#display", error="表示の設定の値が正しくありません。")
        # 列名は display.FIELDS の固定の値だけ(利用者の入力は値としてだけ渡す)
        db.execute(f"UPDATE users SET {', '.join(f'{col} = ?' for col in values)} WHERE id = ?",
                   (*values.values(), user["id"]))
        return flash_redirect(user, "/settings#display", msg="表示の設定を保存しました。")
    # --- /display-prefs ---

    @app.post("/settings/web-search")
    def save_web_search(request: Request, enabled: str = Form(""), daily: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        daily_v = user["web_search_daily"]
        if daily.strip():
            try:
                daily_v = max(1, min(int(daily), settings.web_search_daily_limit))
            except ValueError:
                return flash_redirect(user, "/settings#websearch", error="検索回数の上限は数字で入力してください。")
        db.execute("UPDATE users SET web_search = ?, web_search_daily = ? WHERE id = ?",
                   (1 if enabled == "1" else 0, daily_v, user["id"]))
        return flash_redirect(user, "/settings#websearch", msg="Web 検索の設定を保存しました。")

    @app.post("/settings/profile/ai")
    async def refine_profile(request: Request, csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        mine = own(user)
        if not mine.ai_enabled:
            return flash_redirect(user, "/settings#profile", error="AI を使えません(設定の「AI の API キー」を確かめてください)。")
        uid = user["id"]
        if not _allow_window(profile_history, profile_gate.limit_lock, uid, 86400.0, PROFILE_DAILY_LIMIT):
            return flash_redirect(user, "/settings#profile",
                                  error=f"AI による興味プロファイル更新は 24 時間で {PROFILE_DAILY_LIMIT} 回までです。")
        profile = user["interest_profile"] or recommend.profile_from_subscriptions(db, uid)

        def run_refine():
            with profile_gate.enter(uid, uid) as state:
                if state != inflight.RUN:
                    return "busy"
                return recommend.ai_refine_profile(db, uid, profile, mine)

        try:
            new = await asyncio.to_thread(run_refine)
        except Exception as e:
            log.warning("profile refine failed: %s", type(e).__name__)
            new = None
        if new == "busy":
            return flash_redirect(user, "/settings#profile", error="すでに AI による更新を実行中です。終わってから再度お試しください。")
        if not new:
            return flash_redirect(user, "/settings#profile", error="AI による更新に失敗しました。")
        db.execute("UPDATE users SET interest_profile = ?, profile_updated_at = ? WHERE id = ?", (new, now_iso(), uid))
        db.execute("UPDATE user_articles SET ai_scored_at = NULL, ai_score = NULL WHERE user_id = ? AND read_at IS NULL",
                   (uid,))
        return flash_redirect(user, "/settings#profile", msg="反応をもとに興味プロファイルを更新しました。内容を確認してください。")

    @app.post("/settings/subscriptions/add")
    async def add_subscription(request: Request, url: str = Form(...), folder: str = Form(""), title: str = Form(""),
                         csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        url = url.strip()
        if not url.startswith(("http://", "https://")):
            return flash_redirect(user, "/settings#subs", error="http:// または https:// で始まる URL を入力してください。")
        if limit_error := opml.subscription_limit_error(db, user["id"]):
            return flash_redirect(user, "/settings#subs", error=limit_error)
        # サイトの URL(HTML)が入力されたら、ページの中やよくある場所からフィードを探す
        from . import discover
        found = await discover.discover(url, settings)
        note = ""
        if found.kind in ("blocked", "invalid"):
            # 内部アドレスや形式の正しくない URL は登録しない
            return flash_redirect(user, "/settings#subs", error=found.message)
        if found.kind == "error" and found.status_code in (404, 410):
            return flash_redirect(user, "/settings#subs", error=f"ページが見つかりません(HTTP {found.status_code})。URL を確かめてください。")
        if found.kind == "error":
            # 一時的な不調かもしれないので、これまでどおり入力された URL をそのまま登録する
            note = f"(ページを確認できなかったため、入力された URL をそのまま登録しました: {found.message})"
        elif found.kind == "unknown":
            # フィードとも Web ページとも判定できない内容。問題があれば取得のときにエラーとして表示される
            note = "(フィードかどうかを判定できなかったため、入力された URL をそのまま登録しました。取得に失敗する場合はフィードの状態を確認してください)"
        elif found.kind == "none":
            # --- pagefeed ---
            # フィードが無いサイトは、ページを監視して購読するかを尋ねる
            return render(request, "page_offer.html", user, page_url=found.url, folder=folder.strip(),
                          title=title.strip(), ai_enabled=own(user).ai_enabled and settings.page_ai_daily_limit > 0)
            # --- /pagefeed ---
        elif found.kind == "found" and len(found.candidates) > 1:
            # 候補が複数あるときは利用者に選んでもらう(選んだ URL でこの処理をもう一度通る)
            return render(request, "discover.html", user, page_url=found.url, candidates=found.candidates,
                          folder=folder.strip(), title=title.strip())
        # feeds.title は同じフィードを購読する全員に見えるので、利用者が入力した表示名は入れない(表示名は
        # その利用者の購読 subscriptions.title にだけ入れる)。サイトのページで見つけたフィードの名前
        # (<link title="…">)も入れない: そのページを書いた人が決めた文なので、別のサイトのフィードを指す
        # ページを用意すれば、そのフィードを購読する全員に好きな名前を見せられてしまう。
        # 空にしておき、フィードを取得したときに、フィード自身の名前が入る
        if found.kind == "found":
            url = found.candidates[0].url
        key = normalize_feed_url(url)
        row = db.one("SELECT id, kind FROM feeds WHERE url = ?", (key,))
        # --- pagefeed --- ページ監視として登録されていた URL がフィードだと分かったら、通常のフィードに切り替える
        if row and row["kind"] == "page" and found.kind in ("feed", "found"):
            from . import pagefeed
            pagefeed.convert_to_feed(db, row["id"])
        # --- /pagefeed ---
        feed_id = row["id"] if row else db.execute(
            "INSERT INTO feeds(url, title, created_at) VALUES (?,'',?)", (key, now_iso()))
        if db.one("SELECT 1 FROM subscriptions WHERE user_id = ? AND feed_id = ?", (user["id"], feed_id)):
            return flash_redirect(user, "/settings#subs", msg=f"このフィードはすでに購読しています({key})。")
        db.execute("INSERT OR IGNORE INTO subscriptions(user_id, feed_id, folder, title, created_at) VALUES (?,?,?,?,?)",
                   (user["id"], feed_id, folder.strip(), title.strip(), now_iso()))
        if not jobs.is_running():
            spawn(jobs.run_cycle(db, settings, feed_ids=[feed_id]))
        added = "フィードを追加しました。" if found.kind != "found" else f"サイトのフィード({key})を追加しました。"
        return flash_redirect(user, "/settings#subs", msg=added + "記事の取得を開始しました。" + note)

    # --- pagefeed ---
    @app.post("/settings/subscriptions/page")
    async def add_page_subscription(request: Request, url: str = Form(...), folder: str = Form(""),
                                    title: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        from . import pagefeed
        res = await pagefeed.subscribe(db, own(user), user["id"], url, folder, title)
        if not res.ok:
            return flash_redirect(user, "/settings#subs", error=res.message)
        if not jobs.is_running():
            spawn(jobs.run_cycle(db, settings, feed_ids=[res.feed_id]))
        return flash_redirect(user, "/settings#subs", msg=res.message)
    # --- /pagefeed ---

    @app.post("/settings/subscriptions/{sub_id}/update")
    def update_subscription(request: Request, sub_id: int, folder: str = Form(""), title: str = Form(""),
                            csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        db.execute("UPDATE subscriptions SET folder = ?, title = ? WHERE id = ? AND user_id = ?",
                   (folder.strip(), title.strip(), sub_id, user["id"]))
        return flash_redirect(user, "/settings#subs", msg="更新しました。")

    @app.post("/settings/subscriptions/{sub_id}/keep")
    def keep_subscription(request: Request, sub_id: int, csrf: str = Form(None)):
        """「整理の候補」の「残す」: しばらく候補に出さない。"""
        user = current_user(request)
        check_csrf(request, user, csrf)
        if not feedcleanup.keep(db, user["id"], sub_id):
            raise HTTPException(404)
        return flash_redirect(user, "/settings#cleanup", msg=f"このフィードは {feedcleanup.KEEP_DAYS} 日間、整理の候補に出しません。")

    @app.post("/settings/notify")
    def save_notify(request: Request, service: str = Form(""), url: str = Form(""), token: str = Form(""),
                    clear_token: str = Form(""), level: str = Form("critical"), csrf: str = Form(None)):
        """要注意の脆弱性の通知先。URL とトークンは空欄なら今の値のまま(画面に全体を出さないため)。"""
        user = current_user(request)
        check_csrf(request, user, csrf)
        if not notify.enabled(settings):
            raise HTTPException(404)
        service = service.strip().lower()
        level = level if level in notify.LEVELS else "critical"
        if not service:  # 通知しない(URL とトークンも消す)
            db.execute("UPDATE users SET notify_service = '', notify_url = '', notify_token = '', notify_level = ?, "
                       "notify_since = NULL, notify_last_error = NULL WHERE id = ?", (level, user["id"]))
            return flash_redirect(user, "/settings#notify", msg="脆弱性の通知を止めました。")
        url = url.strip()
        token = token.strip()
        same_service = service == user["notify_service"]
        new_url = url or (user["notify_url"] if same_service else "")
        new_token = "" if clear_token == "1" or service != "ntfy" else (token or (user["notify_token"] if same_service else ""))
        err = notify.validate(service, new_url, new_token, settings.allow_private_fetch)
        if err:
            return flash_redirect(user, "/settings#notify", error=err)
        # 通知を始めた時刻より前に取得した記事は通知しない(初めて設定したときに過去の分をまとめて送らない)
        since = user["notify_since"] if user["notify_service"] else now_iso()
        db.execute("UPDATE users SET notify_service = ?, notify_url = ?, notify_token = ?, notify_level = ?, "
                   "notify_since = ?, notify_last_error = NULL WHERE id = ?",
                   (service, new_url, new_token, level, since, user["id"]))
        return flash_redirect(user, "/settings#notify", msg="脆弱性の通知の設定を保存しました。「テスト送信」で届くか確かめられます。")

    @app.post("/settings/notify/test")
    async def test_notify(request: Request, csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        if not notify.enabled(settings):
            raise HTTPException(404)
        if not user["notify_service"] or not user["notify_url"]:
            return flash_redirect(user, "/settings#notify", error="先に通知先を保存してください。")
        err = notify.validate(user["notify_service"], user["notify_url"], user["notify_token"],
                              settings.allow_private_fetch)
        if not err:
            err = await notify.send_test(db, settings, user)
        if err:
            return flash_redirect(user, "/settings#notify", error="テスト送信に失敗しました: " + err)
        return flash_redirect(user, "/settings#notify", msg="テスト通知を送りました。届いたか確かめてください。")

    @app.post("/settings/subscriptions/{sub_id}/delete")
    def delete_subscription(request: Request, sub_id: int, back: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        db.execute("DELETE FROM subscriptions WHERE id = ? AND user_id = ?", (sub_id, user["id"]))
        anchor = "#cleanup" if back == "cleanup" else "#subs"  # 「整理の候補」から解除したらそこへ戻る
        return flash_redirect(user, "/settings" + anchor, msg="購読を解除しました。")

    @app.post("/settings/opml/import")
    async def import_opml(request: Request, file: UploadFile = File(...), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        data = await file.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            return flash_redirect(user, "/settings#opml", error="ファイルが大きすぎます(2MB まで)。")
        try:
            # 解析と登録は別のスレッドで行う(大きなファイルのあいだ、ほかの画面の応答を止めない)
            result = await asyncio.to_thread(opml.import_opml, db, user["id"], data)
        except ValueError as e:
            return flash_redirect(user, "/settings#opml", error=f"OPML を読み込めませんでした: {e}")
        except Exception as e:
            log.warning("OPML import failed: %s", type(e).__name__)
            return flash_redirect(user, "/settings#opml", error="OPML を読み込めませんでした。ファイル形式を確認してください。")
        if result.added and not jobs.is_running():
            spawn(jobs.run_cycle(db, settings))
        # 件数と、上限や不正な URL で取り込まなかった件数の説明(opml.ImportResult.summary)
        msg = result.summary() + ("記事の取得を開始しました。" if result.added else "")
        return flash_redirect(user, "/settings#opml", msg=msg)

    @app.get("/settings/opml/export")
    def export_opml(request: Request):
        user = current_user(request)
        body = opml.export_opml(db, user["id"], user["username"])
        filename = opml.export_filename(datetime.now(JST).date())
        return Response(body, media_type="text/x-opml; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"',
                                 "Cache-Control": "no-store"})

    # --- 管理 -----------------------------------------------------------------

    @app.get("/admin", response_class=HTMLResponse)
    def admin_page(request: Request):
        return admin_view(request)

    def admin_view(request: Request, msg: str | None = None, temp: str | None = None):
        """管理画面。msg・temp(発行した仮パスワード)は、発行・再発行の処理(render_temp)だけが渡す。

        クエリからは受け取らない(仮パスワードの表示を、細工した URL で偽装できないように)。
        リダイレクトのあとのお知らせは、render が署名を確かめて出す。
        """
        user = current_user(request)
        require_admin(user)
        users = db.query(
            """SELECT u.*, (SELECT COUNT(*) FROM subscriptions s WHERE s.user_id = u.id) AS subs,
                      (SELECT COUNT(*) FROM passkeys p WHERE p.user_id = u.id) AS passkeys
               FROM users u ORDER BY u.id""")
        feeds = db.query(
            """SELECT f.*, (SELECT COUNT(*) FROM subscriptions s WHERE s.feed_id = f.id) AS subscribers,
                      (SELECT COUNT(*) FROM article_feeds af WHERE af.feed_id = f.id) AS articles
               FROM feeds f ORDER BY CASE f.status WHEN 'dead' THEN 0 WHEN 'error' THEN 1 WHEN 'new' THEN 2 ELSE 3 END, f.title""")
        counts = {k: sum(1 for f in feeds if f["status"] == k) for k in ("ok", "error", "dead", "new", "disabled")}
        jobs_rows = []
        for j in db.query("SELECT * FROM job_log WHERE kind = 'cycle' ORDER BY id DESC LIMIT 10"):
            summary = ""
            if j["detail"]:
                try:
                    d = json.loads(j["detail"])
                    ai = sum(x.get("ai_scored", 0) for x in d.get("scores", []))
                    summary = (f"フィード {d['feeds']} 件(失敗 {d['failed']})、新着記事 {d['new_articles']} 件、"
                               f"AI 判定 {ai} 件、見出し翻訳 {d.get('titles_translated', 0)} 件、"
                               f"脆弱性の AI 要約 {d.get('vuln_annotated', 0)} 件、削除 {d['purged']} 件")
                except (ValueError, KeyError):
                    summary = j["detail"]
            jobs_rows.append({"started_at": j["started_at"], "finished_at": j["finished_at"], "summary": summary})
        from . import backup  # 自動バックアップの状況(最後のバックアップの日時・大きさ・失敗)
        resp = render(request, "admin.html", user, users=users, feeds=feeds, counts=counts, jobs=jobs_rows,
                      running=jobs.is_running(), msg=msg, temp=temp, ai_usage=usage.summary(db, settings=settings),
                      usage_retention=usage.RETENTION_DAYS,
                      # --- openai_compat ---
                      ai_host=openai_compat.base_host(settings) if openai_compat.configured(settings) else "",
                      # --- /openai_compat ---
                      legacy_keys=aikeys.legacy_state(db),  # --- aikeys ---
                      backup=backup.status(db, settings), human_size=backup.human_size,
                      server=server_status())
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def server_status() -> dict:
        """管理画面の「このサーバ」: 動いている版と、ディスク上の(設置済みの)ファイルの版。
        git pull と install.sh のあと再起動できていなければ、両者が食い違う。"""
        disk = buildinfo.on_disk()
        return {"build": build, "started_at": started["at"], "disk": disk,
                "stale": disk is not None and not disk.same_code(build),
                "python": platform.python_version()}

    @app.post("/admin/users/create")
    def admin_create_user(request: Request, username: str = Form(...), display_name: str = Form(""),
                          is_admin: str = Form(None), password: str = Form(""), code: str = Form(""),
                          csrf: str = Form(None)):
        user = current_user(request)
        require_admin(user)
        check_csrf(request, user, csrf)
        username = username.strip()
        if err := auth.validate_username(username):
            return flash_redirect(user, "/admin", error=err)
        if db.one("SELECT 1 FROM users WHERE username = ?", (username,)):
            return flash_redirect(user, "/admin", error="そのユーザー名は使われています。")
        # --- twofa --- アカウントの発行(特に管理者の発行)も、管理者本人のパスワード(2 段階認証ならコードも)で
        # 確かめる(盗まれたセッションだけで、攻撃者の管理者アカウントを作れないように)。ロック中は発行しない。
        if (err := twofa_web.admin_reauth(db, user, password, code)) is not None:
            return flash_redirect(user, "/admin", error=err)
        temp = auth.generate_temp_password()
        db.execute(
            """INSERT INTO users(username, display_name, password_hash, is_admin, must_change_password, created_at)
               VALUES (?,?,?,?,1,?)""",
            (username, display_name.strip()[:MAX_DISPLAY_NAME] or username, auth.hash_password(temp),
             1 if is_admin else 0, now_iso()))
        return render_temp(request, user, f"アカウント「{username}」を発行しました。", temp)

    def render_temp(request, user, msg, temp):
        # 仮パスワードは URL に載せず、この画面でだけ表示する
        resp = admin_view(request, msg=msg, temp=temp)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/admin/users/{user_id}/reset")
    def admin_reset(request: Request, user_id: int, password: str = Form(""), code: str = Form(""),
                    csrf: str = Form(None)):
        user = current_user(request)
        require_admin(user)
        check_csrf(request, user, csrf)
        target = db.one("SELECT username FROM users WHERE id = ?", (user_id,))
        if target is None:
            raise HTTPException(404)
        # --- twofa --- 管理者本人のパスワード(2 段階認証の管理者はコードも)を確かめる(盗まれたセッションだけでは不可)
        if (err := twofa_web.admin_reauth(db, user, password, code)) is not None:
            return flash_redirect(user, "/admin", error=err)
        temp = auth.generate_temp_password()
        db.execute("UPDATE users SET password_hash = ?, must_change_password = 1 WHERE id = ?",
                   (auth.hash_password(temp), user_id))
        auth.delete_user_sessions(db, user_id)
        twofa.delete_user_challenges(db, user_id)  # --- twofa --- 古いパスワードで始めたログインも無効にする
        done = f"「{target['username']}」のパスワードを再発行しました。"
        # --- passkey --- パスキーはパスワードを変えても使える。乗っ取りが疑われるときは消してもらう
        if (n := passkey.count_for_user(db, user_id)):
            done += (f"この利用者にはパスキーが {n} 個あります。乗っ取りが疑われるときは「パスキーを削除」も"
                     "実行してください。")
        return render_temp(request, user, done, temp)

    @app.post("/admin/users/{user_id}/toggle")
    def admin_toggle(request: Request, user_id: int, password: str = Form(""), code: str = Form(""),
                     csrf: str = Form(None)):
        user = current_user(request)
        require_admin(user)
        check_csrf(request, user, csrf)
        if user_id == user["id"]:
            return flash_redirect(user, "/admin", error="自分自身は無効化できません。")
        if db.one("SELECT 1 FROM users WHERE id = ?", (user_id,)) is None:
            raise HTTPException(404)
        # --- twofa --- 有効化・無効化も、管理者本人のパスワード(2 段階認証ならコードも)で確かめる
        if (err := twofa_web.admin_reauth(db, user, password, code)) is not None:
            return flash_redirect(user, "/admin", error=err)
        db.execute("UPDATE users SET is_active = 1 - is_active WHERE id = ?", (user_id,))
        auth.delete_user_sessions(db, user_id)
        twofa.delete_user_challenges(db, user_id)  # --- twofa ---
        return flash_redirect(user, "/admin", msg="状態を変更しました。")

    @app.post("/admin/fetch")
    async def admin_fetch(request: Request, csrf: str = Form(None), force: str = Form(None)):
        user = current_user(request)
        require_admin(user)
        check_csrf(request, user, csrf)
        if jobs.is_running():
            return flash_redirect(user, "/admin", msg="更新処理はすでに実行中です。")
        spawn(jobs.run_cycle(db, settings, force=bool(force)))
        return flash_redirect(user, "/admin", msg="更新を開始しました。数分後に再読み込みしてください。")

    @app.post("/admin/feeds/{feed_id}/toggle")
    def admin_feed_toggle(request: Request, feed_id: int, csrf: str = Form(None)):
        user = current_user(request)
        require_admin(user)
        check_csrf(request, user, csrf)
        db.execute("""UPDATE feeds SET status = CASE status WHEN 'disabled' THEN 'new' ELSE 'disabled' END,
                      next_fetch_at = NULL, error_count = 0 WHERE id = ?""", (feed_id,))
        return flash_redirect(user, "/admin#feeds", msg="フィードの状態を変更しました。")

    # --- 記事の検索 -------------------------------------------------------------

    @app.get("/search", response_class=HTMLResponse)
    def search_page(request: Request, q: str = "", scope: str = "", page: int = 1):
        """購読しているフィードの記事を、見出し(原題・訳)と本文の言葉で検索する(新しい順)。

        scope は "" ならすべてのフォルダ、"f:<フォルダ名>" ならそのフォルダ内だけ。
        """
        user = current_user(request)
        uid = user["id"]
        page = max(1, min(page, MAX_PAGE))
        q = q.strip()[:search.MAX_QUERY]
        folder = scope[2:] if scope.startswith("f:") else None
        terms, terms_cut = search.split_terms(q)
        fts = search.available(db)
        building = False
        items, total, has_more = [], 0, False
        if terms:
            if not fts:  # 簡易検索は正規化した見出しと本文冒頭(norm_text)を探すので、まだ無い記事の分を作っておく
                mute.refresh_quietly(db)
            if fts:
                # 定期ジョブの後に取得した本文・訳文などを索引に反映してから探す(時間がかかるときは途中まで)
                try:
                    search.refresh(db, budget=3.0, busy_ms=1000)
                except Exception:  # 定期ジョブと同時に書き込んだときなど。索引にある分だけで探す
                    log.exception("search index refresh failed")
                building = search.pending_count(db) > 0
            cond, params = search.conditions(terms, fts)
            where = ["a.is_ad = 0", "COALESCE(ua.hidden, 0) = 0", *cond]
            if folder is not None:
                where.append("s.folder = ?")
                params.append(folder)
            items = article_query(uid, where, params, "a.published_at DESC, a.id DESC",
                                  PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)
            has_more = len(items) > PAGE_SIZE and page < MAX_PAGE
            # 検索結果にはミュート語を含む記事も出し、印を付ける(登録したときの表記で)
            words = mute.user_words(db, uid)
            items = [{**dict(r), "muted": mute.matched(words, r["title"], r["title_ja"], r["text_snippet"])}
                     for r in items[:PAGE_SIZE]]
            total = db.one(
                f"""SELECT COUNT(DISTINCT a.id) AS n FROM articles a
                    JOIN article_feeds af ON af.article_id = a.id
                    JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
                    JOIN feeds f ON f.id = af.feed_id
                    LEFT JOIN user_articles ua ON ua.article_id = a.id AND ua.user_id = ?
                    WHERE {' AND '.join(where)}""", (uid, uid, *params))["n"]
        # 同じ URL の記事(フィードによって内容が違い、行が分かれたもの)は 1 件にまとめる
        items, clusters = cluster.group_rows(items, by_story=False)
        return render(request, "search.html", user, q=q, terms=terms, terms_cut=terms_cut, max_terms=search.MAX_TERMS,
                      items=items, clusters=clusters, total=total, page=page,
                      watched=watch.marked_ids(db, uid, [], items, clusters),  # --- watch ---
                      has_more=has_more, scope=scope if folder is not None else "", fts=fts, building=building,
                      folders=folders_for(uid), folder=folder, feed=None, view="search")

    # --- ミュート(表示しない語) ------------------------------------------------------

    def muted_where(uid: int) -> tuple[list[str], list]:
        """ミュート語を含む記事(広告・非表示を除く)の条件。"""
        cond, params = mute.condition(uid, hidden=True)
        return ["a.is_ad = 0", "COALESCE(ua.hidden, 0) = 0", cond], params

    def muted_total(uid: int, extra: list[str] | None = None) -> int:
        where, params = muted_where(uid)
        where += extra or []
        return db.one(
            f"""SELECT COUNT(DISTINCT a.id) AS n FROM articles a
                JOIN article_feeds af ON af.article_id = a.id
                JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
                LEFT JOIN user_articles ua ON ua.article_id = a.id AND ua.user_id = ?
                WHERE {' AND '.join(where)}""", (uid, uid, *params))["n"]

    @app.get("/muted", response_class=HTMLResponse)
    def muted_page(request: Request, page: int = 1):
        """ミュートで一覧から外した記事(既読も含む、新しい順)。"""
        user = current_user(request)
        uid = user["id"]
        page = max(1, min(page, MAX_PAGE))
        words = mute.user_words(db, uid)
        items, total, has_more = [], 0, False
        if words and mute.active(db, uid):
            where, params = muted_where(uid)
            items = article_query(uid, where, params, "a.published_at DESC, a.id DESC", PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)
            has_more = len(items) > PAGE_SIZE and page < MAX_PAGE
            items = [{**dict(r), "muted": mute.matched(words, r["title"], r["title_ja"], r["text_snippet"])}
                     for r in items[:PAGE_SIZE]]
            total = muted_total(uid)
        items, clusters = cluster.group_rows(items, by_story=False)  # 同じ URL の記事は 1 件にまとめる
        return render(request, "muted.html", user, items=items, clusters=clusters, total=total, page=page, has_more=has_more,
                      word_count=len(words), folders=folders_for(uid), folder=None, feed=None, view="muted")

    @app.post("/settings/mute")
    def save_mute(request: Request, words: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        if not mute.save_allowed("mute", user["id"]):
            return flash_redirect(user, "/settings#mute", error=SAVE_WORDS_LIMITED)
        cleaned, cut = mute.clean(words[:100_000])
        mute.set_words(db, user["id"], cleaned)
        msg = f"表示しない語を保存しました({len(cleaned)} 語)。"
        if cut:
            msg += f"登録できるのは {mute.MAX_WORDS} 語まで、1 語 {mute.MAX_LEN} 文字までのため、超えた分は切り詰めました。"
        return flash_redirect(user, "/settings#mute", msg=msg)

    # --- watch ---
    @app.post("/settings/watch")
    def save_watch(request: Request, words: str = Form(""), csrf: str = Form(None)):
        """注目語(1 行 1 語)を保存する。"""
        user = current_user(request)
        check_csrf(request, user, csrf)
        if not mute.save_allowed("watch", user["id"]):
            return flash_redirect(user, "/settings#watch", error=SAVE_WORDS_LIMITED)
        cleaned, cut = watch.clean(words[:100_000])
        watch.set_words(db, user["id"], cleaned)
        msg = f"注目語を保存しました({len(cleaned)} 語)。"
        if cut:
            msg += f"登録できるのは {watch.MAX_WORDS} 語まで、1 語 {watch.MAX_LEN} 文字までのため、超えた分は切り詰めました。"
        return flash_redirect(user, "/settings#watch", msg=msg)
    # --- /watch ---

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(BASE / "static" / "favicon.ico", media_type="image/x-icon",
                            headers={"Cache-Control": "public, max-age=604800"})

    @app.get("/healthz", response_class=PlainTextResponse)
    def healthz():
        db.one("SELECT 1")
        return "ok"

    # --- オフラインで読む(PWA) --------------------------------------------------

    @app.get("/sw.js", include_in_schema=False)
    def service_worker():
        """Service Worker。アプリ全体(接頭辞の下すべて)を範囲にするため、/static ではなくここから配信する。"""
        return FileResponse(BASE / "static" / "sw.js", media_type="text/javascript; charset=utf-8",
                            headers={"Service-Worker-Allowed": root + "/", "Cache-Control": "no-cache"})

    @app.get("/api/offline/later")
    def offline_later(request: Request):
        """「この端末に保存」の対象: あとで読む(これから読む)の記事を、一覧と同じ順に上限まで返す。

        needs_full は、記事画面を開いたときに本文を自動で取りにいく記事(要約が短く、まだ本文を取得していない)。
        保存の前に本文を取得しておくと、オフラインでも本文を読める。
        """
        user = current_user(request)
        ids = later_ids(user["id"])
        items = []
        for aid in ids[:OFFLINE_LIMIT]:
            art = db.one("SELECT full_status, LENGTH(COALESCE(summary_html, '')) AS n FROM articles WHERE id = ?", (aid,))
            needs_full = bool(art) and art["full_status"] not in ("ok", "failed") and art["n"] < 600
            items.append({"id": aid, "needs_full": needs_full})
        return JSONResponse({"limit": OFFLINE_LIMIT, "total": len(ids), "items": items},
                            headers={"Cache-Control": "no-store"})

    # --- share ---
    # 記事の共有(SNS の投稿画面のリンク、Discord・Slack の Webhook への送信。share.py)

    def _share_links(a, user) -> list[dict]:
        return share.links(a["title"], a["url"], user["share_mastodon"] if user is not None else "")

    def _share_destinations(user) -> list[dict]:
        return share.destinations(db, user["id"]) if user is not None else []

    templates.env.globals["share_links"] = _share_links
    templates.env.globals["share_destinations"] = _share_destinations
    templates.env.globals["share_hourly_limit"] = share.HOURLY_LIMIT

    @app.post("/api/articles/{article_id}/share")
    async def share_article(request: Request, article_id: int):
        """記事を Discord・Slack の共有先に送る。JSON {destination, comment}。"""
        user = current_user(request)
        check_csrf(request, user, None)
        data = await _json_object(request)
        try:
            dest_id = int(data.get("destination"))
        except (TypeError, ValueError, OverflowError):  # OverflowError: 1e400 のような無限大の数値
            raise HTTPException(400, "共有先を選んでください。")
        if not 0 < dest_id <= _INT64_MAX:  # そういう番号の共有先は無い
            raise HTTPException(404, "共有先が見つかりません。")
        comment = data.get("comment") or ""
        if not isinstance(comment, str):
            raise HTTPException(400, "ひとことが不正です。")
        a = own_article(user["id"], article_id)  # --- later_add --- URL で追加した記事も共有できる
        if a is None:
            raise HTTPException(404, "記事が見つかりません。")
        result = await share.send(db, settings, user["id"], dest_id, article_id, a["title"], a["url"], comment)
        status = result.pop("status", 200)
        return JSONResponse(result, status_code=200 if result["ok"] else status)

    def _share_redirect(user, msg: str = "", error: str = ""):
        return flash_redirect(user, "/settings#share", msg=msg, error=error)

    @app.post("/settings/share/mastodon")
    def save_share_mastodon(request: Request, instance: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        try:
            host = share.normalize_instance(instance[:300])
        except ValueError as e:
            return _share_redirect(user, error=str(e))
        db.execute("UPDATE users SET share_mastodon = ? WHERE id = ?", (host, user["id"]))
        return _share_redirect(user, msg="Mastodon のサーバーを保存しました。" if host else "Mastodon のサーバーの設定を消しました。")

    @app.post("/settings/share/add")
    def add_share_destination(request: Request, name: str = Form(""), kind: str = Form(""), url: str = Form(""),
                              csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        try:
            share.add_destination(db, user["id"], name[:200], kind, url[:2000])
        except ValueError as e:  # InvalidWebhook を含む(文言に URL は入れない)
            return _share_redirect(user, error=str(e))
        return _share_redirect(user, msg="共有先を追加しました。")

    @app.post("/settings/share/{dest_id}/delete")
    def delete_share_destination(request: Request, dest_id: int, csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        if not share.delete_destination(db, user["id"], dest_id):
            raise HTTPException(404, "共有先が見つかりません。")
        return _share_redirect(user, msg="共有先を削除しました。")
    # --- /share ---

    if root:
        # 接頭辞の最初の部分がアプリのパス(/a/1、/static など)と重なると、プロキシが接頭辞を外したかどうかを
        # 区別できないので受け付けない
        taken = {getattr(r, "path", "").lstrip("/").split("/")[0] for r in app.routes} - {""}
        if root.lstrip("/").split("/")[0] in taken:
            raise ValueError(f"NEWS_ROOT_PATH={root} はアプリのパスと重なるため使えません。別の名前にしてください(例: /kiji)。")
        app.add_middleware(RootPathMiddleware, root=root)

    return app


# --- robust-input ---
# SQLite の整数(符号付き 64 ビット)に入る範囲
_INT64_MIN, _INT64_MAX = -2**63, 2**63 - 1


async def _json_object(request: Request) -> dict:
    """要求の本文を JSON のオブジェクト({...})として読む。読めない・オブジェクトでないときは 400 にする。"""
    try:
        data = await request.json()
    except (ValueError, RecursionError):  # JSON でない・文字コードが不正・入れ子が深すぎる
        raise HTTPException(400, "送信内容が不正です。") from None
    if not isinstance(data, dict):
        raise HTTPException(400, "送信内容が不正です。")
    return data
# --- /robust-input ---


def _picked_ids(value: str | None) -> set[int]:
    """一覧の続きの picked(1 ページ目のおすすめに出した記事の ID をコンマで並べたもの)。形が違えば空。"""
    if not value or not re.fullmatch(r"[0-9]{1,18}(,[0-9]{1,18}){0,%d}" % (PICKS - 1), value):
        return set()
    return {int(i) for i in value.split(",")}


def _list_cursor(value: str | None) -> tuple[str, int] | None:
    """一覧の「次へ」の位置(`日時~記事の ID`)を (日時, ID) にする。形が違えば None。

    日時は、その一覧の並びの基準(未読は公開日時、「あとで読む」は入れた日時など)。日時の無い記事は空文字。
    """
    if not value or len(value) > 80:
        return None
    ts, sep, num = value.rpartition("~")
    if not sep or not num.isascii() or not num.isdigit() or len(num) > 18:
        return None
    if any(not (c.isascii() and (c.isalnum() or c in "-:+. ")) for c in ts):
        return None
    return ts, int(num)


def _safe_next(url: str) -> str:
    # アプリの中のパスだけを許す(//host や /\host は別サイトへのリダイレクトになるので不可)。
    # 制御文字(タブ・改行など)も不可: ブラウザは URL を読むときにタブと改行を取り除くので、
    # JS で遷移すると "/<タブ>/host" が //host(別サイト)になる
    # 極端に長いもの(画面の欄にそのまま入れて返すことになる)も使わない
    if (not url or len(url) > MAX_NEXT_LEN or not url.startswith("/") or url.startswith(("//", "/\\"))
            or any(ord(c) < 0x20 or ord(c) == 0x7f or 0xd800 <= ord(c) <= 0xdfff for c in url)):
        return "/"
    return url


# 注目語・表示しない語の保存が回数制限にかかったときの案内(mute.save_allowed)
SAVE_WORDS_LIMITED = "短い時間に何度も保存したため、保存しませんでした。1 分ほど待ってから、もう一度保存してください。"


def _next_with_query(next_url: str, params: dict[str, str]) -> str:
    """戻り先(アプリの中のパス)のクエリに params を足す(同じ名前の古い値は外す)。

    #フラグメントの後ろに足すと、ブラウザはそれをフラグメントの一部とみなしてサーバーに送らないので、
    URL を分解して、クエリに足してからフラグメントを最後に付け直す。
    """
    parts = urlsplit(_safe_next(next_url))
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in params]
    query += list(params.items())
    return _safe_next(urlunsplit(("", "", parts.path or "/", urlencode(query, quote_via=quote), parts.fragment)))


def _install_filters(templates: Jinja2Templates) -> None:
    def parse(iso: str | None):
        if not iso:
            return None
        try:
            return datetime.fromisoformat(iso)
        except ValueError:
            return None

    def ago(iso: str | None) -> str:
        dt = parse(iso)
        if dt is None:
            return ""
        sec = (datetime.now(timezone.utc) - dt).total_seconds()
        if sec < 60:
            return "たった今"
        if sec < 3600:
            return f"{int(sec // 60)}分前"
        if sec < 86400:
            return f"{int(sec // 3600)}時間前"
        if sec < 86400 * 7:
            return f"{int(sec // 86400)}日前"
        return dt.astimezone(JST).strftime("%Y/%m/%d")

    def jst(iso: str | None, fmt: str = "%Y/%m/%d %H:%M") -> str:
        dt = parse(iso)
        return dt.astimezone(JST).strftime(fmt) if dt else ""

    def domain(url: str | None) -> str:
        from urllib.parse import urlparse
        return urlparse(url or "").netloc.removeprefix("www.")

    def http_url(url: str | None) -> str:
        """リンク先に使う URL。http(s) 以外(javascript: など)やホスト名の無い URL は空にする。"""
        url = (url or "").strip()
        try:
            p = urlparse(url)
        except ValueError:
            return ""
        return url if p.scheme.lower() in ("http", "https") and bool(p.hostname) else ""

    def safe_html(s: str | None):
        # 保存時に adfilter.clean_html で無害化済み
        return Markup(s or "")

    def jday(day: str) -> str:
        """'YYYY-MM-DD' を「12月17日(木)」の形にする。今日・昨日は添える。"""
        try:
            d = datetime.strptime(day, "%Y-%m-%d").date()
        except ValueError:
            return day
        today = datetime.now(JST).date()
        label = f"{d.month}月{d.day}日({'月火水木金土日'[d.weekday()]})"
        if d == today:
            return "今日 " + label
        if d == today - timedelta(days=1):
            return "昨日 " + label
        return label

    templates.env.filters.update(ago=ago, jst=jst, domain=domain, safe_html=safe_html, jday=jday, http_url=http_url)
