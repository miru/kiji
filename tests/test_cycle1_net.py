"""監査 1 巡目(外部への接続まわり)の修正の回帰試験。

- 接続時の接続先の確認(DNS rebinding。netguard.GuardedBackend / GuardedTransport / client)
- 公開アドレスの判定(IPv4 を埋め込んだ IPv6 など)
- 取得全体の時間の上限(フィード・本文・KEV・通知)
- 通知の応答の大きさの上限
- 本文の抽出でイベントループを止めないこと、失敗した記事を続けて取り直さないこと
- ログに秘密の値を出さないこと(Google 翻訳の API キー、Webhook の URL)
- OPML の取り込み(URL の検査、件数の上限、利用者の付けた名前を共有の行に書かないこと)

外部のネットワークには接続しない(127.0.0.0/8 のサーバーと、名前解決の差し替えを使う)。
"""
from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import hashlib
import inspect
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpcore
import httpx
import pytest

from newsreader import discover, extract, fetcher, kev, later_add, netguard, notify, opml, pagefeed, share, translators
from newsreader.db import now_iso

from .conftest import make_user
from .test_pagefeed import SITE, Site, list_page

PROXY_VARS = ("http_proxy", "https_proxy", "all_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
PUBLIC = "127.0.0.2"   # 試験の中で「インターネット上のアドレス」とみなすアドレス
INTERNAL = "127.0.0.1"

RSS = ('<?xml version="1.0"?><rss version="2.0"><channel><title>公開フィード</title>'
       "<item><title>t1</title><link>http://pub.test/a1</link><guid>g1</guid></item></channel></rss>").encode()


# --- 道具 --------------------------------------------------------------------------

@pytest.fixture
def no_proxy(monkeypatch):
    """環境変数のプロキシを外す(プロキシがあると、接続時の確認ではなくプロキシに任せる経路になる)。"""
    for k in PROXY_VARS:
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def net(monkeypatch, no_proxy):
    """名前解決を差し替え、127.0.0.2 だけを公開アドレスとみなす。

    net[name] = [アドレス, ...] と入れると、その名前の名前解決が 1 回ごとに次のアドレスを返す
    (最後のアドレスは繰り返す)。net.lookups に名前解決の記録が残る。
    """
    real_public = netguard.is_public_ip
    monkeypatch.setattr(netguard, "is_public_ip", lambda ip: str(ip) == PUBLIC or real_public(ip))
    real_gai = socket.getaddrinfo

    class Dns(dict):
        lookups: list = []

    dns = Dns()
    dns.lookups = []

    def fake(host, port, *a, **kw):
        h = host.decode() if isinstance(host, bytes) else host
        if h in dns:
            seq = dns[h]
            ip = seq.pop(0) if len(seq) > 1 else seq[0]
            dns.lookups.append((h, ip))
            return real_gai(ip, port, *a, **kw)
        return real_gai(host, port, *a, **kw)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    return dns


class Server:
    """決めた応答を返す HTTP サーバー。受けた要求を hits に残す。"""

    def __init__(self, ip: str, respond):
        outer = self
        self.hits: list[tuple[str, str]] = []

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.hits.append(("GET", self.path))
                respond(self)

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.hits.append(("POST", self.path))
                respond(self)

        self.httpd = ThreadingHTTPServer((ip, 0), H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def serve():
    servers = []

    def make(ip, respond):
        s = Server(ip, respond)
        servers.append(s)
        return s
    yield make
    for s in servers:
        s.close()


def ok_feed(h):
    h.send_response(200)
    h.send_header("Content-Type", "application/rss+xml")
    h.end_headers()
    h.wfile.write(RSS)


def secret_json(h):
    body = json.dumps({"vulnerabilities": [{"cveID": "CVE-2099-0001", "vendorProject": "INTERNAL-SECRET"}]}).encode()
    h.send_response(200)
    h.send_header("Content-Type", "application/json")
    h.end_headers()
    h.wfile.write(body)


def drip(seconds: float, step: float = 0.05, status: int = 200, ctype: str = "application/rss+xml"):
    """ヘッダーの後、step 秒ごとに 1 バイトずつ seconds 秒かけて送る(読み取りのタイムアウトには掛からない)。"""
    def respond(h):
        h.send_response(status)
        h.send_header("Content-Type", ctype)
        h.end_headers()
        try:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                h.wfile.write(b" ")
                h.wfile.flush()
                time.sleep(step)
            h.wfile.write(RSS)
        except OSError:
            pass
    return respond


def feed_row(db, url, title=""):
    fid = db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?,?,?)", (url, title, now_iso()))
    return db.one("SELECT * FROM feeds WHERE id = ?", (fid,))


def strict(settings):
    return dataclasses.replace(settings, allow_private_fetch=False)


def article(db, url):
    return db.execute("INSERT INTO articles(url_key, url, title, published_at, fetched_at) VALUES (?,?,?,?,?)",
                      ("//" + url, url, "t", now_iso(), now_iso()))


# --- 6. 公開アドレスの判定 ------------------------------------------------------------

@pytest.mark.parametrize("addr", [
    "::127.0.0.1", "::10.0.0.1", "::", "::1",            # IPv4 互換(::/96)
    "::ffff:0:127.0.0.1", "::ffff:0:a00:1",              # SIIT(::ffff:0:0:0/96)
    "64:ff9b::7f00:1", "64:ff9b::a00:1", "64:ff9b::a9fe:a9fe", "64:ff9b::6440:1",  # NAT64 に内部の IPv4
    "64:ff9b:1::a00:1", "64:ff9b:1::808:808",            # ローカル用の NAT64(64:ff9b:1::/48)
    "fec0::1", "feff::1",                                # サイトローカル
    "2002:7f00:1::", "2002:0808:0808::1",                # 6to4
    "2001::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2",   # Teredo
    "192.88.99.1",                                       # 6to4 の中継
    "::ffff:127.0.0.1", "::ffff:a9fe:a9fe", "fe80::1", "fd00::1", "100.64.0.1", "169.254.169.254", "10.0.0.1",
    "224.0.0.1", "ff02::1", "0.0.0.0", "255.255.255.255", "2001:db8::1",
])
def test_non_public_addresses(addr):
    assert netguard.is_public_ip(ipaddress.ip_address(addr)) is False


@pytest.mark.parametrize("addr", [
    "93.184.215.14", "8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "2001:4860:4860::8888", "2a00:1450:4001:81b::200e",
    "::ffff:8.8.8.8",          # IPv4 射影は埋め込まれた IPv4 で判定する
    "64:ff9b::808:808",        # NAT64 も埋め込まれた IPv4 で判定する
])
def test_public_addresses_still_pass(addr):
    assert netguard.is_public_ip(ipaddress.ip_address(addr)) is True


# --- 5. 接続時の確認 ------------------------------------------------------------------

class _Inner(httpcore.AsyncNetworkBackend):
    """接続の記録だけを取る偽のネットワーク層。fail に入れたアドレスへは接続できない。"""

    def __init__(self, fail=()):
        self.calls: list[tuple[str, int]] = []
        self.fail = set(fail)

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.calls.append((host, port))
        if host in self.fail:
            raise httpcore.ConnectError("refused")
        return "stream"


def _gai(*addrs):
    def fake(host, port, *a, **kw):
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                for ip in addrs]
    return fake


def test_backend_connects_to_the_validated_address(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _gai("93.184.215.14", "93.184.215.15"))
    inner = _Inner(fail={"93.184.215.14"})
    backend = netguard.GuardedBackend(inner)
    assert asyncio.run(backend.connect_tcp("feeds.example", 443, timeout=5)) == "stream"
    # ホスト名ではなく、確かめた IP アドレスに接続する(もう一度名前解決させない)。1 つ目がだめなら次を試す
    assert inner.calls == [("93.184.215.14", 443), ("93.184.215.15", 443)]


@pytest.mark.parametrize("addrs", [("127.0.0.1",), ("93.184.215.14", "10.0.0.5"), ("10.0.0.5", "93.184.215.14"),
                                   ("::1",), ("64:ff9b::7f00:1",), ("fe80::1%eth0",), ("169.254.169.254",)])
def test_backend_blocks_without_connecting(monkeypatch, addrs):
    """答えに 1 つでも内部アドレスがあれば、どのアドレスにも接続しない。"""
    monkeypatch.setattr(socket, "getaddrinfo", _gai(*addrs))
    inner = _Inner()
    with pytest.raises(netguard.BlockedAddress):
        asyncio.run(netguard.GuardedBackend(inner).connect_tcp("rebind.example", 80, timeout=5))
    assert inner.calls == []


def test_backend_unresolved_is_connect_error(monkeypatch):
    def fail(*a, **kw):
        raise socket.gaierror(-2, "Name or service not known")
    monkeypatch.setattr(socket, "getaddrinfo", fail)
    inner = _Inner()
    with pytest.raises(httpcore.ConnectError):
        asyncio.run(netguard.GuardedBackend(inner).connect_tcp("nx.example", 80, timeout=5))
    with pytest.raises(httpcore.ConnectError):
        asyncio.run(netguard.GuardedBackend(inner).connect_unix_socket("/run/x.sock"))
    assert inner.calls == []


def test_backend_dns_timeout(monkeypatch):
    def slow(*a, **kw):
        time.sleep(1.0)
        return _gai("93.184.215.14")(*a, **kw)
    monkeypatch.setattr(socket, "getaddrinfo", slow)
    inner = _Inner()

    async def go():
        t = time.monotonic()
        with pytest.raises(httpcore.ConnectTimeout):
            await netguard.GuardedBackend(inner).connect_tcp("slow-dns.example", 80, timeout=0.2)
        return time.monotonic() - t

    # 名前解決が接続のタイムアウトまでに終わらなければ、待たずに時間切れにする
    assert asyncio.run(go()) < 0.8 and inner.calls == []


def test_rebinding_never_connects_to_internal_host(db, settings, net, serve):
    """事前の確認には公開アドレス、接続のときには内部アドレスを答える DNS(rebinding)でも、内部には接続しない。"""
    internal = serve(INTERNAL, secret_json)
    public = serve(PUBLIC, ok_feed)
    s = strict(settings)

    async def go():
        async with fetcher.make_client(s) as c:
            net["pub.test"] = [PUBLIC]
            good = await fetcher.fetch_feed(c, db, feed_row(db, f"http://pub.test:{public.port}/feed"), s)
            net["rebind.test"] = [PUBLIC, INTERNAL]
            bad = await fetcher.fetch_feed(c, db, feed_row(db, f"http://rebind.test:{internal.port}/feed"), s)
        return good, bad

    good, bad = asyncio.run(go())
    assert good.ok and public.hits == [("GET", "/feed")]            # 公開のフィードは取得できる
    assert not bad.ok and "内部ネットワーク" in bad.message
    assert internal.hits == []                                      # 要求が届いていない(接続していない)
    assert ("rebind.test", INTERNAL) in net.lookups                 # 2 回目の名前解決は内部アドレスだった

    # 本文の取得・URL の追加・KEV・通知でも同じ
    net["rebind2.test"] = [PUBLIC, INTERNAL]
    aid = article(db, f"http://rebind2.test:{internal.port}/a")
    assert asyncio.run(extract.fetch_full_text(db, aid, s)) is None
    net["rebind3.test"] = [PUBLIC, INTERNAL]
    with pytest.raises(later_add.Blocked):
        asyncio.run(later_add.fetch_page(f"http://rebind3.test:{internal.port}/p", s))
    net["rebind4.test"] = [PUBLIC, INTERNAL]
    s_kev = dataclasses.replace(s, kev_url=f"http://rebind4.test:{internal.port}/kev.json")
    assert asyncio.run(kev.refresh(db, s_kev, force=True)) is None
    assert db.query("SELECT cve FROM kev") == []
    net["rebind5.test"] = [PUBLIC, INTERNAL]
    err = asyncio.run(notify.send(s, "ntfy", f"http://rebind5.test:{internal.port}/topic", "", "t", ["x"]))
    assert err and "内部ネットワーク" in err
    assert internal.hits == []


def test_no_open_closed_port_oracle(db, settings, net, serve):
    """内部のポートが開いているか閉じているかで、記録されるエラーが変わらない。"""
    open_port = serve(INTERNAL, ok_feed).port
    sock = socket.socket()
    sock.bind((INTERNAL, 0))
    closed_port = sock.getsockname()[1]
    sock.close()
    s = strict(settings)

    async def go():
        out = []
        async with fetcher.make_client(s) as c:
            for name, port in (("open", open_port), ("closed", closed_port)):
                net[f"rb-{name}.test"] = [PUBLIC, INTERNAL]
                feed = feed_row(db, f"http://rb-{name}.test:{port}/")
                await fetcher.fetch_feed(c, db, feed, s)
                out.append(db.one("SELECT last_error FROM feeds WHERE id = ?", (feed["id"],))["last_error"])
        return out

    opened, closed = asyncio.run(go())
    assert opened == closed and "内部ネットワーク" in opened


def _make_cert(tmp_path: Path, hostname: str) -> tuple[str, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return str(cert_file), str(key_file)


def test_tls_sni_and_certificate_use_the_hostname(tmp_path, monkeypatch, no_proxy):
    """IP アドレスに接続しても、TLS の SNI と証明書の検証は URL のホスト名で行う。"""
    cert_file, key_file = _make_cert(tmp_path, "tls.test")
    sni: list[str | None] = []
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert_file, key_file)
    server_ctx.sni_callback = lambda sock, name, ctx: sni.append(name)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    httpd = ThreadingHTTPServer((INTERNAL, 0), H)
    httpd.daemon_threads = True
    httpd.socket = server_ctx.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]

    real_public = netguard.is_public_ip
    monkeypatch.setattr(netguard, "is_public_ip", lambda ip: str(ip) == INTERNAL or real_public(ip))
    real_gai = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a, **kw: real_gai(
        INTERNAL if host in ("tls.test", "other.test") else host, port, *a, **kw))
    connects: list[str] = []

    class Recording(httpcore.AsyncNetworkBackend):
        def __init__(self):
            self.inner = httpcore.AnyIOBackend()

        async def connect_tcp(self, host, port, **kw):
            connects.append(host)
            return await self.inner.connect_tcp(host, port, **kw)

    client_ctx = ssl.create_default_context(cafile=cert_file)

    async def get(host):
        transport = netguard.GuardedTransport(verify=client_ctx, backend=netguard.GuardedBackend(Recording()))
        async with httpx.AsyncClient(transport=transport, event_hooks=netguard.event_hooks(False), timeout=5) as c:
            r = await c.get(f"https://{host}:{port}/")
            return r.status_code, r.text

    try:
        assert asyncio.run(get("tls.test")) == (200, "ok")
        assert connects == [INTERNAL]      # 接続先は確かめた IP アドレス
        assert sni == ["tls.test"]         # SNI は URL のホスト名
        # 証明書はホスト名で検証している(別の名前では、同じサーバーでも検証に失敗する)
        with pytest.raises(httpx.ConnectError):
            asyncio.run(get("other.test"))
        # netguard.client() も verify をトランスポートに渡す
        async def via_factory():
            async with netguard.client(False, verify=client_ctx, timeout=5) as c:
                return (await c.get(f"https://tls.test:{port}/")).status_code
        assert asyncio.run(via_factory()) == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_client_factory(settings, no_proxy, monkeypatch):
    monkeypatch.setattr(netguard, "check_host", lambda url: "ok")  # 外部の名前解決をしない

    async def go():
        out = {}
        async with netguard.client(False, headers={"User-Agent": "kiji-test", "Accept-Encoding": "br"}) as c:
            out["guarded"] = isinstance(c._transport, netguard.GuardedTransport)
            out["ua"], out["enc"] = c.headers["user-agent"], c.headers["accept-encoding"]
            out["hooks"] = (len(c.event_hooks["request"]), len(c.event_hooks["response"]))
        # allow_private なら接続時の確認は付けない(フックは何もしない)
        async with netguard.client(True) as c:
            out["private"] = isinstance(c._transport, netguard.GuardedTransport)
            out["private_enc"] = c.headers["accept-encoding"]
        # 試験で差し込むトランスポートはそのまま使う
        seen = []

        def handler(request):
            seen.append(request.headers["accept-encoding"])
            return httpx.Response(200)
        mock = httpx.MockTransport(handler)
        async with netguard.client(False, transport=mock) as c:
            out["mock"] = c._transport is mock
            await c.get("https://example.com/")
        out["seen"] = seen
        return out

    out = asyncio.run(go())
    assert out["guarded"] and out["ua"] == "kiji-test" and out["hooks"] == (1, 1)
    assert out["enc"] == out["private_enc"] == "gzip, deflate"
    assert not out["private"] and out["mock"] and out["seen"] == ["gzip, deflate"]
    with pytest.raises(TypeError):
        netguard.client(False, event_hooks={})


def test_accept_encoding_is_pinned_even_if_httpx_supports_more(settings, monkeypatch, no_proxy):
    """brotli・zstandard が入っていて httpx がそれらを受け付ける状態でも、gzip と deflate だけを名乗る。"""
    import httpx._client
    monkeypatch.setattr(httpx._client, "ACCEPT_ENCODING", "gzip, deflate, br, zstd")

    async def go():
        out = []
        for make in (fetcher.make_client, discover.make_client, pagefeed.make_client):
            for s in (settings, strict(settings)):
                async with make(s) as c:
                    out.append(c.headers["accept-encoding"])
        return out

    assert set(asyncio.run(go())) == {"gzip, deflate"}


def test_every_outbound_client_is_made_by_the_factory(settings, no_proxy):
    src = Path(netguard.__file__).parent
    for path in sorted(src.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        if path.name == "netguard.py":
            continue
        assert "httpx.AsyncClient(" not in text, path.name
        assert "request_guard(" not in text and "event_hooks(" not in text, path.name
    for name in ("extract.py", "later_add.py", "share.py", "fetcher.py", "discover.py", "pagefeed.py", "kev.py",
                 "notify.py"):
        assert "netguard.client(" in (src / name).read_text(encoding="utf-8"), name

    async def go():
        out = []
        for make in (fetcher.make_client, discover.make_client, pagefeed.make_client):
            async with make(strict(settings)) as c:
                out.append(isinstance(c._transport, netguard.GuardedTransport))
        return out

    assert asyncio.run(go()) == [True, True, True]


@pytest.mark.parametrize("env, proxied, direct", [
    ({"HTTPS_PROXY": "http://10.0.0.1:3128", "NO_PROXY": "direct.example,localhost"},
     ["https://example.com/"], ["http://example.com/", "https://direct.example/", "http://localhost/"]),
    ({"ALL_PROXY": "http://10.0.0.1:3128", "NO_PROXY": ".internal.example"},
     ["https://example.com/", "http://example.com/"], ["https://a.internal.example/", "http://a.internal.example/"]),
    ({"HTTP_PROXY": "http://10.0.0.1:3128"}, ["http://example.com/"], ["https://example.com/"]),
])
def test_env_proxy_is_kept_and_direct_connections_are_guarded(monkeypatch, caplog, env, proxied, direct):
    """環境変数のプロキシは httpx と同じ割り当てで使い、プロキシを通らない接続には接続時の確認を付ける。"""
    for k in PROXY_VARS:
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(netguard, "_proxy_warned", False)

    async def go():
        async with httpx.AsyncClient() as plain, netguard.client(False) as c, netguard.client(False) as c2:
            for u in proxied:
                t = c._transport_for_url(httpx.URL(u))
                assert isinstance(t, httpx.AsyncHTTPTransport), u          # httpx が作ったプロキシのトランスポート
                assert plain._transport_for_url(httpx.URL(u)) is not plain._transport, u
                assert netguard._via_env_proxy(u), u
            for u in direct:
                assert isinstance(c._transport_for_url(httpx.URL(u)), netguard.GuardedTransport), u
                assert plain._transport_for_url(httpx.URL(u)) is plain._transport, u  # httpx も直接つなぐ URL
                assert not netguard._via_env_proxy(u), u
            assert c2.event_hooks["response"]

    with caplog.at_level(logging.WARNING, logger="newsreader.netguard"):
        asyncio.run(go())
    warnings = [r for r in caplog.records if r.name == "newsreader.netguard" and "プロキシ" in r.getMessage()]
    assert len(warnings) == 1  # クライアントを 2 つ作っても、警告は 1 回だけ


def test_httpx_internals_we_mirror_have_not_changed():
    """netguard.GuardedTransport は httpx.AsyncHTTPTransport と同じ作りを自前で持つ。

    httpx・httpcore を更新してこの試験が落ちたら、httpx/_transports/default.py の AsyncHTTPTransport と
    httpcore/_async/connection.py の _connect を見直し、GuardedTransport・GuardedBackend を合わせてから、
    ここの値を更新すること。
    """
    import httpx._config
    from httpcore._async.connection import AsyncHTTPConnection
    from httpx._transports import default

    assert netguard._EXC_MAP == default._load_httpcore_exceptions()
    assert netguard._DEFAULT_LIMITS == httpx._config.DEFAULT_LIMITS
    assert list(inspect.signature(httpx.AsyncHTTPTransport.__init__).parameters) == [
        "self", "verify", "cert", "trust_env", "http1", "http2", "limits", "proxy", "uds", "local_address", "retries",
        "socket_options"]
    assert "network_backend" in inspect.signature(httpcore.AsyncConnectionPool.__init__).parameters
    hashes = {name: hashlib.sha256(inspect.getsource(getattr(httpx.AsyncHTTPTransport, name)).encode()).hexdigest()[:16]
              for name in ("__init__", "handle_async_request", "__aexit__", "aclose")}
    assert hashes == {"__init__": "9dece21fca85fba5", "handle_async_request": "4dfd2e15d472a02f",
                      "__aexit__": "895cd70762f1a39b", "aclose": "cef6e5ca8a3e8501"}
    # httpcore: 接続先は connect_tcp の host、TLS のホスト名は URL の origin(SNI の指定が無ければ)から作る
    connect = re.sub(r"\s+", "", inspect.getsource(AsyncHTTPConnection._connect))
    assert '"host":self._origin.host.decode("ascii")' in connect
    assert '"server_hostname":sni_hostnameorself._origin.host.decode("ascii")' in connect
    # クライアントは transport を渡すと環境変数のプロキシを使わない(だから mounts で渡している)
    assert "allow_env_proxies=trust_envandtransportisNone" in re.sub(
        r"\s+", "", inspect.getsource(httpx.AsyncClient.__init__))


def test_guarded_transport_maps_exceptions(monkeypatch, no_proxy):
    """httpcore の例外は httpx の例外に変わり、BlockedAddress はそのまま届く。"""
    async def get(url):
        async with netguard.client(False, timeout=2) as c:
            return await c.get(url)

    # request フックを通して、接続時の確認だけを試す
    monkeypatch.setattr(netguard, "check_host", lambda url: "ok")
    monkeypatch.setattr(socket, "getaddrinfo", _gai("10.1.2.3"))
    with pytest.raises(netguard.BlockedAddress) as e:
        asyncio.run(get("http://rebind.example/"))
    assert e.value.request.url == "http://rebind.example/"   # httpx が要求を結び付ける

    def fail(*a, **kw):
        raise socket.gaierror(-2, "Name or service not known")
    monkeypatch.setattr(socket, "getaddrinfo", fail)
    with pytest.raises(httpx.ConnectError):
        asyncio.run(get("http://nx.example/"))


# --- 7. 圧縮された応答の上限 -----------------------------------------------------------

class _Chunks(httpx.AsyncByteStream):
    """ネットワークからの応答と同じく、まだ読んでいない本文(生のバイト列)を少しずつ渡すストリーム。"""

    def __init__(self, body: bytes, size: int = 65536):
        self.parts = [body[i:i + size] for i in range(0, len(body), size)]

    async def __aiter__(self):
        for part in self.parts:
            yield part


def _read(body: bytes, encoding: str | None, limit: int, truncate: bool = False) -> bytes:
    headers = {"Content-Encoding": encoding} if encoding else {}

    async def go():
        transport = httpx.MockTransport(lambda r: httpx.Response(200, stream=_Chunks(body), headers=headers))
        async with httpx.AsyncClient(transport=transport) as c:
            async with c.stream("GET", "https://feeds.example/f") as resp:
                return await netguard.read_limited(resp, limit, truncate=truncate)
    return asyncio.run(go())


def test_read_limited_decodes_gzip_and_deflate():
    import gzip
    import zlib
    plain = ("<rss>" + "記事の本文 " * 5000 + "</rss>").encode()
    raw_deflate = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    cases = {
        None: plain,
        "identity": plain,
        "gzip": gzip.compress(plain),
        "GZip": gzip.compress(plain),
        "deflate": zlib.compress(plain),                                   # zlib 形式
        " deflate ": raw_deflate.compress(plain) + raw_deflate.flush(),    # 生の deflate を送るサーバー
    }
    for encoding, body in cases.items():
        assert _read(body, encoding, 1 << 20) == plain, encoding
        assert _read(body, encoding, 1000, truncate=True) == plain[:1000], encoding
        with pytest.raises(netguard.TooLarge):
            _read(body, encoding, 1000)
    assert _read(gzip.compress(plain), "gzip", len(plain)) == plain          # ちょうど上限は通す
    assert _read(gzip.compress(b""), "gzip", 10) == b"" and _read(b"", "gzip", 10) == b""
    # すでに読み込んである応答(MockTransport が返す、本文を持った応答)は、httpx が展開した本文を数える

    async def preloaded():
        transport = httpx.MockTransport(lambda r: httpx.Response(200, content=gzip.compress(plain),
                                                                 headers={"Content-Encoding": "gzip"}))
        async with httpx.AsyncClient(transport=transport) as c:
            async with c.stream("GET", "https://feeds.example/f") as resp:
                return await netguard.read_limited(resp, 1000, truncate=True)
    assert asyncio.run(preloaded()) == plain[:1000]
    # 展開できない方式・知らない値(誤って書かれた文字コード名など)は、展開せずにそのまま読む
    for encoding in ("br", "zstd", "UTF-8"):
        assert _read(plain, encoding, 1 << 20) == plain, encoding
    # 壊れた応答・圧縮を重ねた応答は取得の失敗にする(httpx.HTTPError の一種)
    with pytest.raises(httpx.DecodingError):
        _read(b"this is not gzip", "gzip", 1 << 20)
    with pytest.raises(httpx.DecodingError):
        _read(gzip.compress(gzip.compress(plain)), "gzip, gzip", 1 << 20)


def test_read_limited_does_not_inflate_past_the_limit():
    """小さな 1 かたまりが巨大に膨らむ応答(圧縮爆弾)でも、上限を超える分は展開しない。"""
    import tracemalloc
    import zlib
    co = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    bomb = b"".join(co.compress(b"\0" * (1 << 20)) for _ in range(100)) + co.flush()   # 約 100KB → 100MB
    assert len(bomb) < 200_000
    limit = 1 << 20
    tracemalloc.start()
    try:
        with pytest.raises(netguard.TooLarge):
            _read(bomb, "gzip", limit)
        assert _read(bomb, "gzip", limit, truncate=True) == b"\0" * limit
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 16 * limit, f"peak {peak / 1e6:.0f} MB"


def test_feed_fetch_reads_gzip_feed(db, settings):
    import gzip
    feed = feed_row(db, "https://feeds.example/gz.xml")

    async def go():
        transport = httpx.MockTransport(lambda r: httpx.Response(
            200, stream=_Chunks(gzip.compress(RSS), 64),
            headers={"Content-Type": "application/rss+xml", "Content-Encoding": "gzip"}))
        async with httpx.AsyncClient(transport=transport) as c:
            return await fetcher.fetch_feed(c, db, feed, settings)

    res = asyncio.run(go())
    assert res.ok and res.new_articles == 1
    assert db.one("SELECT title FROM feeds WHERE id = ?", (feed["id"],))["title"] == "公開フィード"


# --- 1. 取得全体の時間の上限 -----------------------------------------------------------

def test_feed_fetch_has_total_deadline(db, settings, serve, monkeypatch):
    """少しずつ送ってくるフィードは、全体の時間切れで通常の失敗として記録する(ほかのフィードは取得できる)。"""
    monkeypatch.setattr(fetcher, "FEED_TIMEOUT", 0.6, raising=False)
    slow = serve(INTERNAL, drip(3.0))
    good = serve(INTERNAL, ok_feed)
    uid = make_user(db)
    ids = []
    for port in (slow.port, good.port):
        fid = db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?,?,?)",
                         (f"http://127.0.0.1:{port}/feed", "", now_iso()))
        db.execute("INSERT INTO subscriptions(user_id, feed_id, created_at) VALUES (?,?,?)", (uid, fid, now_iso()))
        ids.append(fid)
    t = time.monotonic()
    results = {r.feed_id: r for r in asyncio.run(fetcher.fetch_due_feeds(db, settings, force=True))}
    assert time.monotonic() - t < 2.5
    assert not results[ids[0]].ok and "時間がかかりすぎ" in results[ids[0]].message
    row = db.one("SELECT status, last_error, error_count, next_fetch_at FROM feeds WHERE id = ?", (ids[0],))
    assert row["status"] == "error" and "時間がかかりすぎ" in row["last_error"] and row["error_count"] == 1
    assert row["next_fetch_at"] > now_iso()
    assert results[ids[1]].ok and db.one("SELECT status FROM feeds WHERE id = ?", (ids[1],))["status"] == "ok"


def test_full_text_fetch_has_total_deadline(db, settings, serve, monkeypatch):
    monkeypatch.setattr(extract, "TOTAL_TIMEOUT", 0.5, raising=False)
    slow = serve(INTERNAL, drip(3.0, ctype="text/html"))
    aid = article(db, f"http://127.0.0.1:{slow.port}/a")
    t = time.monotonic()
    assert asyncio.run(extract.fetch_full_text(db, aid, settings)) is None
    assert time.monotonic() - t < 2.0
    assert db.one("SELECT full_status FROM articles WHERE id = ?", (aid,))["full_status"] == "failed"


def test_kev_refresh_has_total_deadline(db, settings, serve, monkeypatch):
    monkeypatch.setattr(kev, "TOTAL_TIMEOUT", 0.5, raising=False)
    slow = serve(INTERNAL, drip(3.0, ctype="application/json"))
    s = dataclasses.replace(settings, kev_url=f"http://127.0.0.1:{slow.port}/kev.json")
    t = time.monotonic()
    assert asyncio.run(kev.refresh(db, s, force=True)) is None
    assert time.monotonic() - t < 2.0
    assert kev._get(db, "kev_last_ok") == "0"


# --- 2. 通知 --------------------------------------------------------------------------

def test_notify_has_total_deadline(settings, serve, monkeypatch):
    monkeypatch.setattr(notify, "TOTAL_TIMEOUT", 0.5, raising=False)
    slow = serve(INTERNAL, drip(3.0, ctype="application/json"))
    t = time.monotonic()
    err = asyncio.run(notify.send(settings, "ntfy", f"http://127.0.0.1:{slow.port}/topic", "", "t", ["x"]))
    assert time.monotonic() - t < 2.0
    assert err and "応答しませんでした" in err and str(slow.port) not in err


def test_notify_does_not_read_a_huge_response(settings, serve):
    """送信先が巨大な応答を返しても、上限までしか読まない(メモリに溜めない)。"""
    size = 64 * 1024 * 1024
    written = []

    def big(h):
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(size))
        h.end_headers()
        chunk, n = b"a" * 65536, 0
        try:
            while n < size:
                h.wfile.write(chunk)
                n += len(chunk)
        except OSError:
            pass
        written.append(n)

    srv = serve(INTERNAL, big)
    err = asyncio.run(notify.send(settings, "ntfy", f"http://127.0.0.1:{srv.port}/topic", "", "t", ["x"]))
    assert err is None and srv.hits == [("POST", "/")]
    deadline = time.monotonic() + 5
    while not written and time.monotonic() < deadline:
        time.sleep(0.02)
    # 64KB を読んだところで接続を閉じるので、相手は送りきれない(ソケットのバッファーの分だけ進む)
    assert written and written[0] < size // 2


def test_notify_reads_response_via_stream_with_mock_client(settings):
    """呼び出し側が渡したクライアント(試験の MockTransport)でも、これまでどおり送れる。"""
    seen = []

    def handler(request):
        seen.append((request.method, str(request.url), json.loads(request.content)["topic"]))
        return httpx.Response(200, content=b"x" * 200_000)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await notify.send(settings, "ntfy", "https://ntfy.example/secret-topic", "", "t", ["x"], client=c)

    assert asyncio.run(go()) is None
    assert seen == [("POST", "https://ntfy.example/", "secret-topic")]  # トピック名は URL ではなく本文で送る


# --- 3. 本文の取得 ---------------------------------------------------------------------

PAGE = ("<html><head><title>t</title></head><body><article><h1>見出し</h1>"
        + "".join(f"<p>本文の段落 {i}。十分な長さのある文章を入れて、本文として取り出されるようにする。</p>" for i in range(8))
        + "</article></body></html>").encode()


def html_page(h):
    h.send_response(200)
    h.send_header("Content-Type", "text/html; charset=utf-8")
    h.end_headers()
    h.wfile.write(PAGE)


def test_extraction_does_not_block_the_event_loop(db, settings, serve, monkeypatch):
    srv = serve(INTERNAL, html_page)
    aid = article(db, f"http://127.0.0.1:{srv.port}/a")
    real = extract.trafilatura.extract

    def heavy(*a, **kw):
        time.sleep(1.0)  # 重い抽出の代わり(イベントループのスレッドで呼ぶと、その間ほかの処理が止まる)
        return real(*a, **kw)
    monkeypatch.setattr(extract.trafilatura, "extract", heavy)

    async def go():
        gaps, stop = [], False

        async def heartbeat():
            last = time.monotonic()
            while not stop:
                await asyncio.sleep(0.02)
                now = time.monotonic()
                gaps.append(now - last)
                last = now
        hb = asyncio.create_task(heartbeat())
        html = await extract.fetch_full_text(db, aid, settings)
        stop = True
        await hb
        return html, max(gaps)

    html, stall = asyncio.run(go())
    assert html and "本文の段落 3" in html
    assert stall < 0.5, f"event loop stalled for {stall:.2f}s"


def test_failed_full_text_is_not_refetched_for_ten_minutes(db, settings, serve):
    def error(h):
        h.send_response(500)
        h.end_headers()
    srv = serve(INTERNAL, error)
    aid = article(db, f"http://127.0.0.1:{srv.port}/a")
    for _ in range(3):
        assert asyncio.run(extract.fetch_full_text(db, aid, settings)) is None
    assert len(srv.hits) == 1  # 失敗した直後は、もう一度取りに行かない
    assert extract.RETRY_FAILED_SECONDS == 600
    # 9 分前の失敗ではまだ取りに行かない。10 分を過ぎたら取り直す
    def set_age(minutes):
        at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)).replace(microsecond=0).isoformat()
        db.execute("UPDATE articles SET full_fetched_at = ? WHERE id = ?", (at, aid))
    set_age(9)
    assert asyncio.run(extract.fetch_full_text(db, aid, settings)) is None and len(srv.hits) == 1
    set_age(11)
    assert asyncio.run(extract.fetch_full_text(db, aid, settings)) is None and len(srv.hits) == 2
    # 本文を取り出せなかったページも「失敗」と記録して、続けては取りに行かない
    def empty(h):
        h.send_response(200)
        h.send_header("Content-Type", "text/html")
        h.end_headers()
        h.wfile.write(b"<html><body></body></html>")
    srv2 = serve(INTERNAL, empty)
    aid2 = article(db, f"http://127.0.0.1:{srv2.port}/b")
    for _ in range(2):
        assert asyncio.run(extract.fetch_full_text(db, aid2, settings)) is None
    assert len(srv2.hits) == 1


def test_concurrent_full_text_requests_fetch_once(db, settings, serve):
    def slow_page(h):
        time.sleep(0.3)
        html_page(h)
    srv = serve(INTERNAL, slow_page)
    aid = article(db, f"http://127.0.0.1:{srv.port}/a")

    async def go():
        return await asyncio.gather(*(extract.fetch_full_text(db, aid, settings) for _ in range(5)))

    results = asyncio.run(go())
    assert len(srv.hits) == 1
    assert all(r and "本文の段落 3" in r for r in results) and len(set(results)) == 1
    assert extract._inflight == {}


# --- 4. ログに秘密の値を出さない ---------------------------------------------------------

def test_google_translate_key_is_sent_in_header_not_url(monkeypatch, caplog):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"data": {"translations": [{"translatedText": "こんにちは"}]}})
    monkeypatch.setattr(translators, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))

    class S:
        google_translate_api_key = "AIzaSyFAKE-SECRET-KEY-1234567890"

    with caplog.at_level(logging.DEBUG):
        assert translators.mt_translate("google", S(), ["hello"], is_html=False) == ["こんにちは"]
    assert seen[0].headers["x-goog-api-key"] == S.google_translate_api_key
    assert S.google_translate_api_key not in str(seen[0].url) and not seen[0].url.query
    assert "HTTP Request: POST https://translation.googleapis.com/" in caplog.text  # httpx のログは出ている
    assert S.google_translate_api_key not in caplog.text


def test_redact():
    discord = "https://discord.com/api/webhooks/123456789012345678/SECRET-webhook-token_abcdefghijklmnop"
    slack = "https://hooks.slack.com/services/T00000000/B00000000/XXXXXXXXXXXXXXXXXXXXXXXX"
    out = netguard.redact(f'HTTP Request: POST {discord} "HTTP/1.1 204" / {slack} / https://ntfy.sh/my-private-topic')
    assert "SECRET-webhook-token" not in out and "123456789012345678" not in out and "XXXXXXXX" not in out
    assert "my-private-topic" not in out and "webhooks/***" in out and '"HTTP/1.1 204"' in out
    for url, secret in [
        ("https://translation.googleapis.com/language/translate/v2?key=AIzaSECRET", "AIzaSECRET"),
        ("https://example.com/feed?format=rss&token=tok_SECRET&page=2", "tok_SECRET"),
        ("https://example.com/feed.xml?api_key=k_SECRET", "k_SECRET"),
        ("https://example.com/x?access_token=at_SECRET#frag", "at_SECRET"),
        ("https://example.com/x?a=1&X-Amz-Signature=sig_SECRET", "sig_SECRET"),
        ("https://user:pw_SECRET@example.com/feed", "pw_SECRET"),
    ]:
        out = netguard.redact(f"GET {url} done")
        assert secret not in out and "***" in out and out.startswith("GET https://") and out.endswith("done"), url
    # 秘密の値を含まない URL はそのまま
    for plain in ("https://example.com/feed?format=rss&page=2", "http://example.com:8080/a@b", "http://[::1]:80/x"):
        assert netguard.redact(plain) == plain
    assert share.redact(discord) == netguard.redact(discord)
    # 長い文字列でも時間がかからない
    t = time.monotonic()
    netguard.redact("?" + "key" * 200_000)
    netguard.redact("://" + "a:" * 200_000)
    assert time.monotonic() - t < 2.0


def test_redaction_filter_is_installed_on_http_loggers():
    netguard.install_log_redaction()
    netguard.install_log_redaction()  # 何度呼んでも 1 つだけ
    for name in ("httpx", "httpcore", "httpcore.connection", "httpcore.http11"):
        assert logging.getLogger(name).filters.count(netguard._REDACT_FILTER) == 1, name
    rec = logging.LogRecord("httpx", logging.INFO, __file__, 1, 'HTTP Request: %s %s "%s %d %s"',
                            ("POST", httpx.URL("https://example.com/x?token=tok_SECRET"), "HTTP/1.1", 200, "OK"), None)
    assert netguard._REDACT_FILTER.filter(rec) is True
    assert "tok_SECRET" not in rec.getMessage() and 'token=*** "HTTP/1.1 200 OK"' in rec.getMessage()


_CLI_SCRIPT = r"""
import asyncio, logging, sys
import newsreader.__main__ as cli          # `python -m newsreader <コマンド>` が読み込むもの
assert "newsreader.share" not in sys.modules, "share を読み込まなくても伏せること"
import httpx
from newsreader import notify
from newsreader.config import load_settings

cli.main(["user-count"])                   # どのコマンドでも、ログの設定の後でフィルターが入る
url = "https://discord.com/api/webhooks/123456789012345678/SECRET-webhook-token_abcdefghijklmnop"

async def go():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(204))) as client:
        return await notify.send(load_settings(), "discord", url, "", "t", ["x"], client=client)

print("send ->", asyncio.run(go()))
logging.getLogger("newsreader.fetcher").warning("feed fetch failed: %s", "https://example.com/feed?token=tok_SECRET")
"""


def test_cli_logs_do_not_contain_webhook_urls(tmp_path):
    """Web アプリ(share)を読み込まないコマンドでも、httpx のログに Webhook の URL を出さない。"""
    env = {k: v for k, v in os.environ.items() if k not in PROXY_VARS}
    env["NEWS_DATA_DIR"] = str(tmp_path)
    env["PYTHONPATH"] = str(Path(netguard.__file__).parent.parent)
    p = subprocess.run([sys.executable, "-W", "ignore", "-c", _CLI_SCRIPT], env=env, capture_output=True, text=True,
                       timeout=120)
    out = p.stdout + p.stderr
    assert p.returncode == 0, out
    assert "send -> None" in out
    assert "HTTP Request: POST https://discord.com/api/webhooks/***" in out   # httpx のログは出ているが、伏せてある
    assert "SECRET-webhook-token" not in out and "123456789012345678" not in out
    # ルートロガーのハンドラーにも付くので、ほかのロガーのメッセージの中の秘密の値も伏せる
    assert "feed fetch failed: https://example.com/feed?token=***" in out and "tok_SECRET" not in out


# --- 8. OPML --------------------------------------------------------------------------

def _opml(outlines: str) -> bytes:
    return f'<?xml version="1.0"?><opml version="1.0"><body>{outlines}</body></opml>'.encode()


def test_opml_import_rejects_non_http_urls(db):
    uid = make_user(db)
    data = _opml(
        '<outline text="ok" xmlUrl="https://feeds.example/ok.xml"/>'
        '<outline text="js" xmlUrl="javascript:alert(1)"/>'
        '<outline text="file" xmlUrl="file:///etc/passwd"/>'
        '<outline text="ftp" xmlUrl="ftp://feeds.example/x.xml"/>'
        '<outline text="nohost" xmlUrl="http:///x.xml"/>'
        '<outline text="badport" xmlUrl="http://feeds.example:99999/x.xml"/>'
        '<outline text="ctrl" xmlUrl="http://feeds.example/x&#10;y.xml"/>'
        f'<outline text="long" xmlUrl="https://feeds.example/{"a" * 3000}"/>'
        '<outline text="site" xmlUrl="https://feeds.example/site.xml" htmlUrl="javascript:alert(2)"/>')
    res = opml.import_opml(db, uid, data)
    urls = [r["url"] for r in db.query("SELECT url FROM feeds ORDER BY url")]
    assert urls == ["https://feeds.example/ok.xml", "https://feeds.example/site.xml"]
    assert len(res.added) == 2 and res.invalid == 7 and res.skipped_total == 7
    assert db.one("SELECT COUNT(*) AS n FROM subscriptions")["n"] == 2
    assert [r["site_url"] for r in db.query("SELECT site_url FROM feeds")] == ["", ""]  # http(s) でない htmlUrl は入れない
    msg = res.summary()
    assert "追加 2 件" in msg and "スキップ 7 件" in msg and "URL が正しくない" in msg and "7 件は取り込みません" in msg


def test_opml_import_is_capped_per_import_and_per_user(db, monkeypatch):
    monkeypatch.setattr(opml, "MAX_FEEDS_PER_IMPORT", 5, raising=False)
    monkeypatch.setattr(opml, "MAX_SUBSCRIPTIONS_PER_USER", 12, raising=False)
    uid = make_user(db)
    data = _opml("".join(f'<outline text="f{i}" xmlUrl="https://h{i}.example/f"/>' for i in range(20)))
    first = opml.import_opml(db, uid, data)
    assert len(first.added) == 5 and first.over_limit == 15 and first.skipped_total == 15
    assert db.one("SELECT COUNT(*) AS n FROM feeds")["n"] == 5   # 上限を超えた分は feeds の行も作らない
    assert "5 件まで" in first.summary() and "15 件は" in first.summary()
    # 同じファイルをもう一度取り込むと続きが入る(登録済みは上限に数えない)
    second = opml.import_opml(db, uid, data)
    assert len(second.added) == 5 and len(second.already) == 5 and second.over_limit == 10
    third = opml.import_opml(db, uid, data)
    # 3 回目は、1 人あたりの購読の上限(12 件)で止まる
    assert len(third.added) == 2 and len(third.already) == 10 and third.over_subscriptions == 8
    assert db.one("SELECT COUNT(*) AS n FROM subscriptions WHERE user_id = ?", (uid,))["n"] == 12
    assert "購読は 1 人 12 件まで" in third.summary() and "8 件は" in third.summary()
    # ほかの利用者の件数には数えない
    other = make_user(db, "suzuki")
    assert len(opml.import_opml(db, other, data).added) == 5


def test_opml_default_limits():
    assert opml.MAX_FEEDS_PER_IMPORT == 500 and opml.MAX_SUBSCRIPTIONS_PER_USER == 2000


def test_opml_label_is_not_written_to_the_shared_feed_row(db):
    """OPML に書かれた名前(利用者が付けた名前)は、同じ URL を購読するほかの人には見えない。"""
    a, b = make_user(db, "sato"), make_user(db, "suzuki")
    url = "https://feeds.example/shared.xml"
    opml.import_opml(db, a, _opml(f'<outline text="転職先の候補(秘密)" title="転職先の候補(秘密)" xmlUrl="{url}"/>'))
    feed = db.one("SELECT id, title FROM feeds WHERE url = ?", (url,))
    assert feed["title"] == ""
    assert db.one("SELECT title FROM subscriptions WHERE user_id = ?", (a,))["title"] == "転職先の候補(秘密)"
    opml.import_opml(db, b, _opml(f'<outline xmlUrl="{url}"/>'))
    shown = db.one("""SELECT COALESCE(NULLIF(s.title, ''), f.title) AS title FROM subscriptions s
                      JOIN feeds f ON f.id = s.feed_id WHERE s.user_id = ?""", (b,))["title"]
    assert "秘密" not in shown
    assert "秘密" not in opml.export_opml(db, b, "suzuki")
    assert "転職先の候補(秘密)" in opml.export_opml(db, a, "sato")   # 本人には自分の付けた名前が出る
    # 長すぎる名前・フォルダ名は切り詰める
    opml.import_opml(db, a, _opml(f'<outline text="{"F" * 500}"><outline text="{"T" * 500}" '
                                  'xmlUrl="https://feeds.example/long.xml"/></outline>'))
    row = db.one("SELECT s.title, s.folder FROM subscriptions s JOIN feeds f ON f.id = s.feed_id WHERE f.url = ?",
                 ("https://feeds.example/long.xml",))
    assert len(row["title"]) == 200 and len(row["folder"]) == 200


def test_page_subscribe_label_is_not_written_to_the_shared_feed_row(db, settings, monkeypatch):
    site = Site()
    monkeypatch.setattr(pagefeed, "_transport", httpx.MockTransport(site))
    site.routes[SITE + "/news/"] = list_page()
    a, b = make_user(db, "sato"), make_user(db, "suzuki")
    res = asyncio.run(pagefeed.subscribe(db, settings, a, SITE + "/news/", title="取引先の監視(秘密)"))
    assert res.ok
    feed = db.one("SELECT id, title FROM feeds")
    assert feed["title"] == "架空の会社 お知らせ"   # ページ自身の題名
    assert db.one("SELECT title FROM subscriptions WHERE user_id = ?", (a,))["title"] == "取引先の監視(秘密)"
    assert asyncio.run(pagefeed.subscribe(db, settings, b, SITE + "/news/")).ok
    assert "秘密" not in opml.export_opml(db, b, "suzuki")
    # フィードとして登録済みで一度も取得できていない URL をページ監視に切り替えるときも同じ
    site.routes[SITE + "/other/"] = list_page()
    fid = db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?,?,?)", (SITE + "/other/", "", now_iso()))
    res = asyncio.run(pagefeed.subscribe(db, settings, a, SITE + "/other/", title="もう一つの秘密"))
    assert res.ok and res.feed_id == fid
    assert db.one("SELECT title FROM feeds WHERE id = ?", (fid,))["title"] == "架空の会社 お知らせ"


def _fetch_with(db, settings, feed, body: bytes):
    async def go():
        transport = httpx.MockTransport(lambda r: httpx.Response(200, content=body,
                                                                 headers={"Content-Type": "application/rss+xml"}))
        async with httpx.AsyncClient(transport=transport) as c:
            return await fetcher.fetch_feed(c, db, feed, settings)
    return asyncio.run(go())


def test_feed_title_comes_from_the_feed_itself(db, settings):
    item = "<item><title>t1</title><link>http://pub.test/a1</link><guid>g1</guid></item>"
    # 題名の無いフィードは、登録時の空の題名のまま(ほかの人の付けた名前で埋めない)
    feed = feed_row(db, "https://feeds.example/untitled.xml")
    res = _fetch_with(db, settings, feed, f'<rss version="2.0"><channel>{item}</channel></rss>'.encode())
    assert res.ok and db.one("SELECT title FROM feeds WHERE id = ?", (feed["id"],))["title"] == ""
    # 題名があれば入れる。長すぎる題名は切り詰め、http(s) でないリンクはサイトの URL にしない
    feed = feed_row(db, "https://feeds.example/titled.xml")
    body = (f'<rss version="2.0"><channel><title>{"題" * 500}</title><link>javascript:alert(1)</link>{item}'
            "</channel></rss>").encode()
    assert _fetch_with(db, settings, feed, body).ok
    row = db.one("SELECT title, site_url FROM feeds WHERE id = ?", (feed["id"],))
    assert row["title"] == "題" * 200 and not (row["site_url"] or "").startswith("javascript")
    # いったん入った題名は、題名の無い応答では消さない
    feed = db.one("SELECT * FROM feeds WHERE id = ?", (feed["id"],))
    assert _fetch_with(db, settings, feed, f'<rss version="2.0"><channel>{item}</channel></rss>'.encode()).ok
    assert db.one("SELECT title FROM feeds WHERE id = ?", (feed["id"],))["title"] == "題" * 200
