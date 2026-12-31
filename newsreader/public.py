"""インターネットに公開する受け口(NEWS_PUBLIC_PORT)。/mcp と OAuth に要るものだけに答える。

nginx などのリバースプロキシ(または Tailscale Funnel)からこの受け口だけをインターネットに出し、画面とログインは
今までの待ち受け(NEWS_PORT、Tailscale の中だけ)に置く。同じアプリを、パスを絞る ASGI のラッパーを通して出す。

- PUBLIC_PATHS のほかは 404(GET・HEAD で NEWS_BASE_URL があれば、そのアドレスへ転送する)。
- Cookie のヘッダーを捨てる(公開の入口では、ブラウザのログインのセッションを使わせない)。
- 要求に scope["kiji.public"] = True の印を付ける(mcp_server が見る)。
- NEWS_PUBLIC_ALLOW_IPS があれば、送信元がその中にある要求だけを通す(ほかは 403)。送信元は、前に置いた
  プロキシ(nginx)が付ける X-Forwarded-For のいちばん右の値。この受け口は 127.0.0.1 だけで待ち受けるので、
  このヘッダーを付けられるのは同じマシンのプロキシだけ。ヘッダーが無い・読めない要求は断る。
- uvicorn にはプロキシのヘッダーを解釈させない(serve の設定で proxy_headers=False)。
- lifespan(起動時の処理・定期ジョブ)は、もとの待ち受けのほうだけで動かす。
"""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging

log = logging.getLogger(__name__)

PUBLIC_PATHS = frozenset({
    "/mcp",
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
    "/.well-known/oauth-authorization-server",
    "/oauth/token",
})
SCOPE_KEY = "kiji.public"
# 公開の受け口で同時に扱う接続・処理の数の上限(uvicorn の limit_concurrency)
PUBLIC_MAX_CONCURRENCY = 64
_DROP_HEADERS = (b"cookie",)


_SECURITY_HEADERS = (
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
)


def is_public(request) -> bool:
    return bool(request.scope.get(SCOPE_KEY))


def _xff_ip(headers) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """X-Forwarded-For のいちばん右(直近プロキシが付与した値)を IP アドレスとして返す。無ければ None。"""
    values = [v for k, v in headers if k.lower() == b"x-forwarded-for"]
    if not values:
        return None
    last = values[-1].decode("latin-1").split(",")[-1].strip()
    try:
        ip = ipaddress.ip_address(last)
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip


def client_ip(request) -> str | None:
    """レート制限用の送信元 IP。公開の受け口では X-Forwarded-For の右端を使い(無ければ None)、
    それ以外では直接の接続元 IP を返す。"""
    if is_public(request):
        ip = _xff_ip(request.scope.get("headers", []))
        return str(ip) if ip is not None else None
    return request.client.host if request.client else None


class PublicGate:
    """パスを PUBLIC_PATHS に絞って app に渡す ASGI アプリ。"""

    def __init__(self, app, settings):
        self.app, self.settings = app, settings
        # NEWS_MCP_PUBLIC_URL にパス(例 /kiji)があれば、外から見えるパスを受け口のパスに読み替える
        self.aliases = {p: p for p in PUBLIC_PATHS}
        if settings.mcp_public_url:
            from . import oauth
            origin, prefix = oauth.public_origin_and_prefix(settings)
            if prefix:
                self.aliases = {
                    prefix + "/mcp": "/mcp",
                    prefix + "/oauth/token": "/oauth/token",
                    "/.well-known/oauth-protected-resource" + prefix + "/mcp": "/.well-known/oauth-protected-resource/mcp",
                    "/.well-known/oauth-authorization-server" + prefix: "/.well-known/oauth-authorization-server",
                    # 受け口のもとのパス(Tailscale Funnel などで読み替えずに転送するとき)
                    **{p: p for p in PUBLIC_PATHS},
                }

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":  # lifespan="off" で使うので通常は来ない
            return
        if scope["type"] != "http":
            return  # WebSocket は受け付けない(接続を受け入れずに閉じる)
        path = self.aliases.get(scope.get("path", ""))
        if path is None:
            # 送信元 IP 制限があるときに許可外の IP へ 307 を返すと内部の NEWS_BASE_URL が漏れるため 404 にする
            if self.settings.public_allow_ips and not self._allowed(scope):
                await _json(send, 404, {"detail": "Not Found"})
                return
            await self._not_here(scope, send)
            return
        if self.settings.public_allow_ips and not self._allowed(scope):
            await _json(send, 403, {"detail": "Forbidden"})
            return
        scope = dict(scope)
        scope["path"] = path
        scope["raw_path"] = path.encode("ascii")
        scope["headers"] = [(k, v) for k, v in scope.get("headers", []) if k.lower() not in _DROP_HEADERS]
        scope["root_path"] = ""
        scope[SCOPE_KEY] = True
        await self.app(scope, receive, send)

    def _allowed(self, scope) -> bool:
        ip = _xff_ip(scope.get("headers", []))
        if ip is None:
            return False
        return any(ip in net for net in self.settings.public_allow_ips)

    async def _not_here(self, scope, send):
        base = self.settings.base_url
        if base and scope.get("method") in ("GET", "HEAD"):
            # ブックマークなどで公開の入口を開いたときは、Tailscale の中の画面のアドレスへ案内する
            location = base.rstrip("/") + (scope.get("path") or "/")
            if not location.isascii() or any(c in location for c in "\r\n"):
                location = base.rstrip("/") + "/"
            await send({"type": "http.response.start", "status": 307,
                        "headers": [(b"location", location.encode("ascii")), (b"content-length", b"0"),
                                    (b"cache-control", b"no-store"), *_SECURITY_HEADERS]})
            await send({"type": "http.response.body", "body": b""})
            return
        await _json(send, 404, {"detail": "Not Found"})


async def _json(send, status: int, data: dict) -> None:
    body = json.dumps(data).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()), (b"cache-control", b"no-store"),
                            *_SECURITY_HEADERS]})
    await send({"type": "http.response.body", "body": body})


def run(app, settings, *, host: str, port: int, proxy_headers: bool, forwarded_allow_ips: str) -> None:
    """画面の待ち受けと公開の受け口を、同じプロセス・同じイベントループで動かす。"""
    import uvicorn

    main = uvicorn.Server(uvicorn.Config(app, host=host, port=port, proxy_headers=proxy_headers,
                                         forwarded_allow_ips=forwarded_allow_ips))

    class Follower(uvicorn.Server):
        """公開の受け口。シグナルは main が受け、main が止まるときに一緒に止まる。"""

        @contextlib.contextmanager
        def capture_signals(self):
            yield

        @property
        def should_exit(self):
            return self._exit or main.should_exit

        @should_exit.setter
        def should_exit(self, value):
            self._exit = value

    # 公開の受け口は Tailscale などのプロキシからだけ受けるので、このマシンの中(127.0.0.1)で待ち受ける
    # インターネットから届くので、同時に扱う接続と処理の数を絞る(超えた分は 503)。つなぎっぱなしの接続を
    # 大量に作られても、画面の待ち受け(同じプロセス)のファイル記述子を使い切らないようにする
    public = Follower(uvicorn.Config(PublicGate(app, settings), host="127.0.0.1", port=settings.public_port,
                                     lifespan="off", proxy_headers=False, limit_concurrency=PUBLIC_MAX_CONCURRENCY,
                                     timeout_keep_alive=5))
    log.info("公開の受け口を 127.0.0.1:%d で待ち受けます(/mcp と OAuth だけ)", settings.public_port)

    async def both():
        await asyncio.gather(main.serve(), public.serve())

    asyncio.run(both())
