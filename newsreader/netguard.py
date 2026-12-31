"""外部の URL を取得するときの安全対策(SSRF 対策と受信サイズの上限)。

フィードの取得と本文の取得は、利用者やフィードの配信元が決めた URL にサーバーからアクセスする。
そのままだとサーバー自身(127.0.0.1)や LAN、Tailscale のネットワーク(100.64.0.0/10)の機器に
アクセスさせられるので、接続先がインターネット上のアドレスのときだけ取得する。
リダイレクト先も、httpx の request フックで 1 回ごとに確かめる。

request フックの確認(名前解決)と、httpx が実際に接続するときの名前解決は別々に行われるので、その間に
DNS の答えを内部アドレスに変える(DNS rebinding)と確認をすり抜けられる。そこで、接続するときに自分で
名前解決し、確かめたアドレスそのものへ接続する(`GuardedBackend`。内部アドレスには TCP 接続もしない)。
外部へ接続するクライアントはすべて `client()` で作る(接続時の確認・フック・Accept-Encoding の固定が入る)。

request フックと response フック(実際に接続した相手のアドレスの確認)は、二重の確認として残してある
(`event_hooks()`)。環境変数のプロキシを通る接続は、名前解決も接続もプロキシが行うので接続時の確認は
できない(request フックだけになる。プロキシの側で内部アドレスへの中継を断る必要がある)。

httpx のログ(INFO の「HTTP Request: POST <URL>」)に秘密の値(Webhook の URL、クエリの key= や token=)が
出ないようにするフィルターもここで入れる(`install_log_redaction()`)。
"""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import re
import socket
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import httpcore
import httpx

log = logging.getLogger(__name__)

# DNS 解決専用のスレッドプール(asyncio の既定スレッドプールを遅い DNS 応答で枯渇させない)
_dns_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="kiji-dns")


class BlockedAddress(httpx.RequestError):
    """接続先がインターネット上のアドレスではない。"""


class TooLarge(httpx.HTTPError):
    """応答が大きすぎる。"""


# IPv4 を埋め込んだ IPv6(NAT64 の既定の接頭辞)。埋め込まれた IPv4 で判定する
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
# is_global では漏れる(または Python の版によって扱いが違う)ので、ここで必ず拒否する IPv6 の範囲。
# どれも IPv4 を埋め込める・経路の途中で IPv4 に変わる・廃止されたローカル用の範囲で、公開サーバーは置かれない
_NON_PUBLIC_V6 = tuple(ipaddress.ip_network(n) for n in (
    "::/96",            # IPv4 互換アドレス(廃止。:: と ::1 を含む。::127.0.0.1 など)
    "::ffff:0:0:0/96",  # IPv4 変換アドレス(SIIT。::ffff:0:127.0.0.1 など)
    "64:ff9b:1::/48",   # ローカル用の NAT64
    "2001::/32",        # Teredo(IPv4 のサーバーとクライアントを埋め込む)
    "2002::/16",        # 6to4(IPv4 を埋め込む。廃止)
    "fec0::/10",        # サイトローカル(廃止)
))
_NON_PUBLIC_V4 = (
    ipaddress.ip_network("192.88.99.0/24"),  # 6to4 の中継用エニーキャスト(廃止)
)


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """インターネット上の(グローバルな)ユニキャストアドレスか。

    is_private だけでは 100.64.0.0/10(Tailscale・CGNAT)などが漏れるので is_global で判定する。
    IPv4 を埋め込んだ IPv6(IPv4 射影・NAT64)は埋め込まれた IPv4 で判定し、IPv4 互換・SIIT・6to4・Teredo・
    サイトローカルなどは拒否する(内部の IPv4 アドレスを IPv6 の形で書いてすり抜けられないように)。
    """
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped
        if mapped is not None:
            ip = mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif any(ip in net for net in _NON_PUBLIC_V6):
            return False
    if isinstance(ip, ipaddress.IPv4Address) and any(ip in net for net in _NON_PUBLIC_V4):
        return False
    return ip.is_global and not ip.is_multicast


def check_host(url: str) -> str:
    """URL の接続先を確かめる。

    "ok": http(s) で、名前解決した全アドレスがインターネット上のもの
    "blocked": http(s) 以外、またはサーバ自身・LAN・Tailscale などのアドレスを含む
    "unresolved": 名前解決できない(一時的な DNS の不調もありうる)
    """
    try:
        p = urlparse(url)
        host = p.hostname
    except ValueError:
        return "blocked"
    if p.scheme not in ("http", "https") or not host:
        return "blocked"
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError):
        return "unresolved"
    if not infos:
        return "unresolved"
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError:
            return "blocked"
        if not is_public_ip(ip):
            return "blocked"
    return "ok"


def is_public_host(url: str) -> bool:
    """URL のホストが http(s) で、名前解決した全アドレスがインターネット上のものか。"""
    return check_host(url) == "ok"


def request_guard(allow_private: bool):
    """httpx の request フック。リダイレクト先を含め、内部アドレスへの接続を止める。

    名前解決できないときは、内部アドレスと区別できるよう接続エラー(ConnectError)にする。
    """
    async def guard(request: httpx.Request) -> None:
        if allow_private:
            return
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(_dns_pool, check_host, str(request.url))
        if result == "unresolved":
            raise httpx.ConnectError("名前解決できませんでした", request=request)
        if result != "ok":
            raise BlockedAddress("内部ネットワークのアドレスへの接続は許可されていません", request=request)
    return guard


def _env_proxy_mounts() -> list:
    """httpx が環境変数(と OS の設定)から作るプロキシの割り当て(URLPattern, プロキシの URL か None)を、
    httpx の Client と同じ優先順で返す(httpx.Client.__init__ の _mounts と同じ作り方)。"""
    from httpx._utils import URLPattern, get_environment_proxies
    mounts = [(URLPattern(k), v) for k, v in get_environment_proxies().items()]
    return sorted(mounts, key=lambda kv: kv[0])


def _via_env_proxy(url) -> bool:
    """httpx(trust_env が既定の True で、transport を渡さないクライアント)がこの URL をプロキシ経由で送るか。

    httpx は既定で環境変数のプロキシ(HTTP_PROXY・HTTPS_PROXY・ALL_PROXY、NO_PROXY で除外)を使う。
    そのときソケットの接続先はプロキシなので、接続先の確認はできない(名前解決はプロキシが行う。
    request フックでの確認だけになる)。判定は httpx 自身の get_environment_proxies と URLPattern の照合
    (Client._transport_for_url と同じ順)で行い、httpx がプロキシを使うときだけ True にする。
    """
    try:
        target = url if isinstance(url, httpx.URL) else httpx.URL(str(url))
        mounts = _env_proxy_mounts()
    except Exception:  # NO_PROXY の書き方が不正など(httpx もクライアントを作れない)
        return False
    for pattern, proxy in mounts:
        if pattern.matches(target):
            return proxy is not None
    return False


def peer_ip(response: httpx.Response) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None | bool:
    """応答を受け取った接続の相手(ソケットの接続先)のアドレス。

    ネットワークを通らない応答(テストの MockTransport など。network_stream が無い)は None、
    接続先が分からない・不正なときは False を返す。
    """
    stream = response.extensions.get("network_stream")
    if stream is None:
        return None
    try:
        addr = stream.get_extra_info("server_addr")
        return ipaddress.ip_address(str(addr[0]).split("%", 1)[0])
    except Exception:
        return False


def check_peer(response: httpx.Response) -> None:
    """実際に接続した相手がインターネット上のアドレスでなければ BlockedAddress を送出する。"""
    ip = peer_ip(response)
    if ip is None:
        return
    if ip is not False and is_public_ip(ip):
        return
    if _via_env_proxy(response.request.url):
        return
    log.warning("blocked connection to non-public peer address")
    raise BlockedAddress("内部ネットワークのアドレスへの接続は許可されていません", request=response.request)


def response_guard(allow_private: bool):
    """httpx の response フック。実際に接続した相手が内部アドレスなら、本文を読まずに止める(DNS rebinding 対策)。

    httpx はフックが例外を送出すると応答を閉じる(本文は読まない)。リダイレクトの途中の応答にも呼ばれる。
    """
    async def guard(response: httpx.Response) -> None:
        if allow_private:
            return
        check_peer(response)
    return guard


def event_hooks(allow_private: bool) -> dict:
    """外部の URL を取得する httpx クライアントの event_hooks(接続前の名前解決の確認と、接続先の確認)。"""
    return {"request": [request_guard(allow_private)], "response": [response_guard(allow_private)]}


# --- 接続時の確認(DNS rebinding 対策) ---------------------------------------------------

_BLOCKED_MSG = "内部ネットワークのアドレスへの接続は許可されていません"
MAX_CONNECT_ADDRESSES = 4  # 1 回の接続で順に試すアドレスの数


def resolve_public(host: str, port: int) -> list[str]:
    """host を名前解決し、接続してよいアドレス(IP アドレスの文字列)の一覧を返す。

    答えに 1 つでもインターネット上のものでないアドレスがあれば BlockedAddress(一部だけ内部アドレスに
    向ける答えも断る)。名前解決できなければ httpcore.ConnectError。
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError, ValueError, OverflowError):  # OSError: gaierror のほか、資源の不足など
        raise httpcore.ConnectError("名前解決できませんでした") from None
    out: list[str] = []
    for info in infos:
        raw = str(info[4][0])
        try:
            ip = ipaddress.ip_address(raw.split("%", 1)[0])
        except ValueError:
            raise BlockedAddress(_BLOCKED_MSG) from None
        # ゾーン(%eth0 など)の付いたアドレスはリンクローカルなので、is_public_ip が拒否する
        if "%" in raw or not is_public_ip(ip):
            raise BlockedAddress(_BLOCKED_MSG)
        if str(ip) not in out:
            out.append(str(ip))
    if not out:
        raise httpcore.ConnectError("名前解決できませんでした")
    return out


def _interleave(addrs: list[str]) -> list[str]:
    """IPv6 と IPv4 のアドレスを、名前解決の答えの順を保ったまま交互に並べる(先頭の種類から)。

    順に試す数には上限があるので、片方の種類(IPv6 が通じないネットワークなど)だけで使い切らないようにする。
    """
    v6 = [a for a in addrs if ":" in a]
    v4 = [a for a in addrs if ":" not in a]
    first, second = (v6, v4) if addrs and ":" in addrs[0] else (v4, v6)
    out: list[str] = []
    for i in range(max(len(first), len(second))):
        out += first[i:i + 1] + second[i:i + 1]
    return out


class GuardedBackend(httpcore.AsyncNetworkBackend):
    """接続するときに自分で名前解決し、確かめたアドレスそのものへ接続する httpcore のネットワーク層。

    httpcore は connect_tcp にホスト名を渡し、既定の実装はそこでもう一度名前解決する。事前の確認と実際の
    接続で名前解決が別々だと、その間に答えを変えられる(DNS rebinding)ので、ここで 1 回だけ名前解決し、
    全部のアドレスを確かめてから、その IP アドレスに接続する。内部アドレスが 1 つでも混じっていれば、
    どこにも接続せずに BlockedAddress を送出する(相手のポートが開いているかどうかも分からない)。

    TLS の SNI と証明書の検証は、httpcore が URL のホスト名で行う(start_tls の server_hostname は
    connect_tcp に渡した host とは別に、URL の origin から作られる)ので、IP アドレスに接続しても変わらない。
    """

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._inner = inner if inner is not None else httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            # 名前解決は専用スレッドで行う(待ち時間は接続のタイムアウトに含める)
            loop = asyncio.get_running_loop()
            addrs = await asyncio.wait_for(loop.run_in_executor(_dns_pool, resolve_public, host, port), timeout)
        except asyncio.TimeoutError:
            raise httpcore.ConnectTimeout("名前解決が時間内に終わりませんでした") from None
        addrs = _interleave(addrs)[:MAX_CONNECT_ADDRESSES]
        last: Exception | None = None
        for i, addr in enumerate(addrs):
            if deadline is None:
                share = None
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                # 残り時間を残りのアドレスで分ける(応答しないアドレスが 1 つあっても、次を試せるように)
                share = remaining / (len(addrs) - i)
            try:
                return await self._inner.connect_tcp(addr, port, timeout=share, local_address=local_address,
                                                     socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                last = e
        if last is None:
            raise httpcore.ConnectTimeout("接続が時間内に終わりませんでした")
        raise last

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("UNIX ソケットへの接続は許可されていません")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


# httpcore の例外と httpx の例外の対応(httpx の AsyncHTTPTransport と同じ。試験で httpx のものと照合する)
_EXC_MAP: dict[type[Exception], type[httpx.HTTPError]] = {
    httpcore.TimeoutException: httpx.TimeoutException,
    httpcore.ConnectTimeout: httpx.ConnectTimeout,
    httpcore.ReadTimeout: httpx.ReadTimeout,
    httpcore.WriteTimeout: httpx.WriteTimeout,
    httpcore.PoolTimeout: httpx.PoolTimeout,
    httpcore.NetworkError: httpx.NetworkError,
    httpcore.ConnectError: httpx.ConnectError,
    httpcore.ReadError: httpx.ReadError,
    httpcore.WriteError: httpx.WriteError,
    httpcore.ProxyError: httpx.ProxyError,
    httpcore.UnsupportedProtocol: httpx.UnsupportedProtocol,
    httpcore.ProtocolError: httpx.ProtocolError,
    httpcore.LocalProtocolError: httpx.LocalProtocolError,
    httpcore.RemoteProtocolError: httpx.RemoteProtocolError,
}
# httpx の既定の接続数の上限(httpx の DEFAULT_LIMITS と同じ値。試験で照合する)
_DEFAULT_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20)


@contextlib.contextmanager
def _map_httpcore_exceptions():
    """httpcore の例外を、対応するいちばん具体的な httpx の例外に変える(それ以外はそのまま通す)。"""
    try:
        yield
    except Exception as exc:
        mapped = None
        for from_exc, to_exc in _EXC_MAP.items():
            if isinstance(exc, from_exc) and (mapped is None or issubclass(to_exc, mapped)):
                mapped = to_exc
        if mapped is None:
            raise
        raise mapped(str(exc)) from exc


class _GuardedStream(httpx.AsyncByteStream):
    def __init__(self, stream) -> None:
        self._stream = stream

    async def __aiter__(self):
        with _map_httpcore_exceptions():
            async for part in self._stream:
                yield part

    async def aclose(self) -> None:
        if hasattr(self._stream, "aclose"):
            await self._stream.aclose()


class GuardedTransport(httpx.AsyncBaseTransport):
    """接続時に接続先を確かめる(GuardedBackend を使う)httpx のトランスポート。プロキシは使わない。

    httpx の AsyncHTTPTransport はネットワーク層を差し替える引数を持たないので、同じ作り
    (TLS の設定・接続数の上限・HTTP/1.1 と HTTP/2 の指定・例外の変換)で httpcore の接続プールを直接使う。
    httpx の公開されていない属性には触らない。
    """

    def __init__(self, *, verify=True, cert=None, trust_env: bool = True, http1: bool = True, http2: bool = False,
                 limits: httpx.Limits = _DEFAULT_LIMITS, backend: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=verify, cert=cert, trust_env=trust_env),
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            http1=http1,
            http2=http2,
            network_backend=backend if backend is not None else GuardedBackend(),
        )

    async def __aenter__(self):
        await self._pool.__aenter__()
        return self

    async def __aexit__(self, exc_type=None, exc_value=None, traceback=None) -> None:
        with _map_httpcore_exceptions():
            await self._pool.__aexit__(exc_type, exc_value, traceback)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(scheme=request.url.raw_scheme, host=request.url.raw_host, port=request.url.port,
                             target=request.url.raw_path),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        with _map_httpcore_exceptions():
            resp = await self._pool.handle_async_request(req)
        return httpx.Response(status_code=resp.status, headers=resp.headers, stream=_GuardedStream(resp.stream),
                              extensions=resp.extensions)

    async def aclose(self) -> None:
        await self._pool.aclose()


# 応答の圧縮は gzip と deflate だけを受け付ける。httpx は brotli・zstandard のライブラリが入っていると
# それらも受け付けるが、小さな 1 かたまりが巨大に展開されると read_limited の上限より先にメモリを使い切る
ACCEPT_ENCODING = "gzip, deflate"
_proxy_warned = False


def _warn_proxy() -> None:
    global _proxy_warned
    if not _proxy_warned:
        _proxy_warned = True
        log.warning("環境変数のプロキシ(HTTP_PROXY・HTTPS_PROXY・ALL_PROXY)が設定されています。プロキシを通る接続は、"
                    "名前解決と接続をプロキシが行うため、接続時の接続先の確認(DNS rebinding 対策)ができません。"
                    "プロキシの側で内部ネットワークのアドレスへの中継を拒否してください。")


def client(allow_private: bool, **kwargs) -> httpx.AsyncClient:
    """外部の URL(利用者やフィードの配信元が決めた URL)を取得する httpx.AsyncClient を作る。

    - request フックと response フック(event_hooks())を付ける。
    - Accept-Encoding を gzip と deflate に固定する。
    - allow_private でなければ、接続時に接続先を確かめるトランスポート(GuardedTransport)を使う。
      環境変数のプロキシが設定されているときは、httpx と同じ割り当てのままプロキシを使い(プロキシを通る接続は
      フックだけの確認になる。1 回だけ警告を出す)、プロキシを通らない接続(NO_PROXY で除いたホスト、
      プロキシの無いスキーム)には GuardedTransport を使う。
    - transport を渡したとき(試験の MockTransport など)は、それをそのまま使う。

    kwargs は httpx.AsyncClient の引数(event_hooks は渡せない)。
    """
    if "event_hooks" in kwargs:
        raise TypeError("event_hooks は netguard.client() が設定します")
    install_log_redaction()
    kwargs["event_hooks"] = event_hooks(allow_private)
    headers = httpx.Headers(kwargs.get("headers"))
    headers["Accept-Encoding"] = ACCEPT_ENCODING
    kwargs["headers"] = headers
    if allow_private or kwargs.get("transport") is not None or kwargs.get("mounts"):
        return httpx.AsyncClient(**kwargs)
    kwargs.pop("transport", None)
    kwargs.pop("mounts", None)
    if kwargs.get("proxy") is not None:
        _warn_proxy()  # プロキシを明示したクライアント(いまは無い)。フックだけの確認になる
        return httpx.AsyncClient(**kwargs)
    guarded = GuardedTransport(**{k: kwargs[k] for k in ("verify", "cert", "trust_env", "http1", "http2", "limits")
                                  if k in kwargs})
    # NO_PROXY の書き方が不正なときなどは、httpx がクライアントを作るときと同じ例外になる
    env = [(pattern.pattern, proxy) for pattern, proxy in _env_proxy_mounts()] if kwargs.get("trust_env", True) else []
    if not any(proxy is not None for _, proxy in env):
        return httpx.AsyncClient(transport=guarded, **kwargs)
    _warn_proxy()
    # transport を渡すと httpx は環境変数のプロキシを使わなくなるので、割り当て(mounts)で渡す。
    # httpx が直接つなぐ割り当て(NO_PROXY で除いたホスト = proxy が None)と、どのプロキシにも当たらない URL を
    # GuardedTransport に向ける。プロキシの割り当ては httpx が作ったものをそのまま使う
    mounts: dict = {key: guarded for key, proxy in env if proxy is None}
    if not any(key == "all://" for key, _ in env):
        mounts["all://"] = guarded
    return httpx.AsyncClient(mounts=mounts, **kwargs)


# --- ログの秘密の値を伏せる -----------------------------------------------------------------

# Discord・Slack の Webhook(パスが合言葉)、ntfy.sh のトピック名
_SECRET_PATH = re.compile(r"(?i)(/api(?:/v\d+)?/webhooks/|hooks\.slack\.com/services/|\bntfy\.sh/)[^\s\"'<>]*")
# クエリの key=・token= など(api_key・access_token・X-Amz-Signature のような名前も)。
# 長い文字列で照合が遅くならないよう、繰り返しの回数に上限を付ける
_SECRET_QUERY = re.compile(
    r"(?i)([?&;][\w.\-\[\]%]{0,40}(?:key|token|secret|passw(?:or)?d|signature|sig|auth|credential)[\w.\-\[\]%]{0,40}=)"
    r"[^&;\s\"'<>#]*")
# URL のユーザー名に続くパスワード(https://user:pass@host)
_SECRET_USERINFO = re.compile(r"(://[^/\s:@\"'<>]{0,256}:)[^@\s/\"'<>]{1,512}@")


def redact(text: str) -> str:
    """文字列の中の秘密の値(Webhook の URL のパス、クエリの key= や token= の値、URL のパスワード)を伏せる(ログ用)。"""
    text = _SECRET_PATH.sub(r"\1***", text)
    text = _SECRET_QUERY.sub(r"\1***", text)
    return _SECRET_USERINFO.sub(r"\1***@", text)


def _has_secret(text: str) -> bool:
    return bool(_SECRET_PATH.search(text) or _SECRET_QUERY.search(text) or _SECRET_USERINFO.search(text))


class RedactFilter(logging.Filter):
    """httpx は INFO で「HTTP Request: POST <URL>」を出すので、URL の中の秘密の値を伏せる。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if record.args:
                if isinstance(record.args, tuple):
                    record.args = tuple(redact(str(a)) if _has_secret(str(a)) else a for a in record.args)
                elif isinstance(record.args, dict):
                    record.args = {k: redact(str(a)) if _has_secret(str(a)) else a for k, a in record.args.items()}
            if isinstance(record.msg, str) and _has_secret(record.msg):
                record.msg = redact(record.msg)
            if record.exc_text and _has_secret(record.exc_text):
                record.exc_text = redact(record.exc_text)
            if record.exc_info:
                formatted = logging.Formatter().formatException(record.exc_info)
                if _has_secret(formatted):
                    record.exc_text = redact(formatted)
                    record.exc_info = None
        except Exception:  # ログを止めない
            pass
        return True


_REDACT_FILTER = RedactFilter()
# 要求の URL を出すロガー(httpx)と、その下の層(httpcore。子のロガーにも個別に付ける)
_REDACT_LOGGERS = ("httpx", "httpcore", "httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy",
                   "httpcore.socks")


def install_log_redaction() -> None:
    """秘密の値を伏せるフィルターを入れる(何度呼んでもよい)。

    - httpx・httpcore のロガー: Web アプリでも、どのコマンド(python -m newsreader …)でも効くように、
      このモジュールの読み込み時と、クライアントを作るたび(client())に呼ぶ。
    - ルートロガーのハンドラー: コマンドラインの logging.basicConfig の後で呼ぶと、ほかのロガーの
      メッセージ(フィードの URL を含む警告など)の中の秘密の値も伏せる。
    """
    for name in _REDACT_LOGGERS:
        logger = logging.getLogger(name)
        if _REDACT_FILTER not in logger.filters:
            logger.addFilter(_REDACT_FILTER)
    for handler in logging.getLogger().handlers:
        if _REDACT_FILTER not in handler.filters:
            handler.addFilter(_REDACT_FILTER)


install_log_redaction()


class _AccessLogQueryFilter(logging.Filter):
    """uvicorn のアクセスログから、URL のクエリ(? より後ろ)を除く。

    クエリには、あとで読むに加える記事の URL・見出し、検索語、共有する URL など、利用者の閲覧の内容が入る。
    パスと状態コードは残す(どの画面がいつ使われたかは分かる)。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        # uvicorn の形式: '%s - "%s %s HTTP/%s" %d'(接続元, メソッド, パスとクエリ, 版, 状態コード)
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and "?" in args[2]:
            record.args = (*args[:2], args[2].split("?", 1)[0] + "?…", *args[3:])
        return True


_ACCESS_FILTER = _AccessLogQueryFilter()


def install_access_log_filter() -> None:
    """uvicorn.access のロガーにクエリを除くフィルターを付ける(serve の前に呼ぶ。何度呼んでもよい)。"""
    logger = logging.getLogger("uvicorn.access")
    if _ACCESS_FILTER not in logger.filters:
        logger.addFilter(_ACCESS_FILTER)


class _Inflater:
    """gzip・deflate の応答を、出力の大きさを区切りながら展開する。

    httpx の展開(aiter_bytes)は、受け取った 1 かたまりを丸ごと展開する。gzip は 1000 倍以上に膨らむので、
    64KB のかたまり 1 つが数十 MB になり、上限を確かめる前にメモリを使ってしまう。ここでは zlib の
    max_length で、上限を超える分を展開しない。
    """

    def __init__(self, name: str) -> None:
        self._deflate = name == "deflate"
        # deflate は zlib 形式が正しいが、生の deflate を送るサーバーもある(最初の失敗で切り替える。httpx と同じ)
        self._obj = zlib.decompressobj() if self._deflate else zlib.decompressobj(zlib.MAX_WBITS | 16)
        self._first = True

    def feed(self, data: bytes, room: int) -> tuple[bytes, bytes]:
        """data を最大 room バイトまで展開し、(展開した分, まだ展開していない入力) を返す。"""
        try:
            try:
                out = self._obj.decompress(data, room)
            except zlib.error:
                if not (self._deflate and self._first):
                    raise
                self._obj = zlib.decompressobj(-zlib.MAX_WBITS)
                out = self._obj.decompress(data, room)
        except zlib.error as e:
            raise httpx.DecodingError(f"応答を展開できませんでした: {e}") from None
        self._first = False
        return out, (b"" if self._obj.eof else self._obj.unconsumed_tail)

    def finish(self, room: int) -> bytes:
        try:
            return self._obj.flush(max(room, 1))
        except zlib.error as e:
            raise httpx.DecodingError(f"応答を展開できませんでした: {e}") from None


def _content_inflater(resp: httpx.Response) -> _Inflater | None:
    """Content-Encoding に応じた展開器。圧縮されていなければ None。

    gzip(x-gzip を含む)と deflate だけを展開する。それ以外の値(br・zstd や、誤って書かれた
    文字コード名など)は展開せずにそのまま読む。圧縮を重ねた応答(gzip, gzip など)は受け付けない。
    """
    raw_names = [v.strip().lower() for v in resp.headers.get_list("content-encoding", split_commas=True)]
    names = ["gzip" if n == "x-gzip" else n for n in raw_names if n in ("gzip", "x-gzip", "deflate")]
    if not names:
        return None
    if len(names) > 1:
        raise httpx.DecodingError("圧縮を重ねた応答は受け付けません")
    return _Inflater(names[0])


async def read_limited(resp: httpx.Response, limit: int, truncate: bool = False) -> bytes:
    """ストリームの応答本文を limit バイトまで読む(展開後の大きさで数える)。

    truncate=False なら、超えたときに TooLarge を送出する。True なら limit で切り詰める。
    圧縮された応答は自分で展開し、limit を超える分は展開しない(メモリに置くのは limit 程度まで)。
    圧縮データ自体にも上限を設け、空ブロックを無限に送り続ける攻撃(sync-flush ループ)を防ぐ。
    """
    buf = bytearray()

    def over() -> bytes:
        if truncate:
            return bytes(buf[:limit])
        raise TooLarge(f"応答が大きすぎます({limit // (1024 * 1024)}MB 超)")

    if resp.is_stream_consumed:
        # すでに全体を読み込んである応答(試験の MockTransport が返す、本文を持った応答など)。
        # 生のストリームはもう読めないので、httpx が展開した本文を数える(ネットワークからの応答はここを通らない)
        async for chunk in resp.aiter_bytes():
            buf += chunk
            if len(buf) > limit:
                return over()
        return bytes(buf)

    inflater = _content_inflater(resp)
    raw_read = 0
    raw_limit = max(limit * 4, 2 * 1024 * 1024)
    async for chunk in resp.aiter_raw():
        if inflater is None:
            buf += chunk
            if len(buf) > limit:
                return over()
            continue
        raw_read += len(chunk)
        if raw_read > raw_limit:
            return over()
        data = chunk
        while data:
            out, rest = inflater.feed(data, limit + 1 - len(buf))
            buf += out
            if len(buf) > limit:
                return over()
            if not out and len(rest) >= len(data):
                break  # 進まないとき(起こらないはず)に回り続けない
            data = rest
    if inflater is not None:
        buf += inflater.finish(limit + 1 - len(buf))
        if len(buf) > limit:
            return over()
    return bytes(buf)
