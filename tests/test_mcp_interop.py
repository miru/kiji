"""MCP の相互接続の試験: 実際に起動したサーバーに、公式の MCP SDK のクライアントと Claude Desktop 用の中継
(newsreader/mcp_stdio.py)で接続する。

公式 SDK(pip の mcp)は kiji の依存に入れていない。入っていない環境では SDK を使う試験を飛ばす
(中継スクリプトだけの試験は SDK なしで動く)。
"""
from __future__ import annotations

import asyncio
import io
import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import uvicorn

from newsreader import mcp_stdio, mcptoken
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import make_user

BRIDGE = Path(mcp_stdio.__file__)


@pytest.fixture
def live(db, settings):
    """記事 1 件を購読している利用者と、起動したサーバー。"""
    uid = make_user(db)
    fid = db.execute("INSERT INTO feeds(url, title, created_at) VALUES ('https://ex.test/feed', 'Ex', ?)", (now_iso(),))
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, created_at) VALUES (?,?,'ニュース',?)",
               (uid, fid, now_iso()))
    aid = db.execute("""INSERT INTO articles(url_key, url, title, published_at, fetched_at, summary_html, text_snippet)
                        VALUES ('//ex.test/a', 'https://ex.test/a', '量子コンピュータの新しい成果', ?, ?,
                                '<p>研究チームが発表した。</p>', '研究チームが発表した。')""", (now_iso(), now_iso()))
    db.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,'g1')", (aid, fid))
    token = mcptoken.create(db, uid, "t", 90, True)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(create_app(settings, db), host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    yield {"url": f"http://127.0.0.1:{port}/mcp", "token": token, "article": aid, "user": uid}
    server.should_exit = True
    t.join(5)


def _bridge(live, lines: list[dict], token: str | None = None, tmp_path=None) -> list[dict]:
    """中継スクリプトを別のプロセスで動かし、送った行への応答を返す。"""
    tok = tmp_path / "token"
    tok.write_text((token or live["token"]) + "\n")
    proc = subprocess.run([sys.executable, str(BRIDGE), "--url", live["url"], "--token-file", str(tok)],
                          input="\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n",
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


def test_bridge_legacy_and_modern(live, tmp_path):
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
    out = _bridge(live, [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "search_articles", "arguments": {"query": "量子"}}},
        # 最新の版の要求(_meta の版から MCP-Protocol-Version などのヘッダーを付ける。名前は日本語でも送れる)
        {"jsonrpc": "2.0", "id": "m1", "method": "tools/call",
         "params": {"name": "get_article", "arguments": {"article_id": live["article"], "fetch_full": False},
                    "_meta": meta}},
        {"jsonrpc": "2.0", "id": "m2", "method": "tools/call", "params": {"name": "名前", "arguments": {}, "_meta": meta}},
        [1, 2],
    ], tmp_path=tmp_path)
    by_id = {m["id"]: m for m in out}
    assert by_id[1]["result"]["protocolVersion"] == "2025-06-18"
    assert len(by_id[2]["result"]["tools"]) == 8
    found = json.loads(by_id[3]["result"]["content"][0]["text"])
    assert found["articles"][0]["id"] == live["article"]
    assert by_id["m1"]["result"]["resultType"] == "complete"
    assert "研究チーム" in json.loads(by_id["m1"]["result"]["content"][0]["text"])["text"]
    assert by_id["m2"]["error"]["code"] == -32602  # 名前のヘッダーは一致して、未知のツールの誤りになる
    assert by_id[None]["error"]["code"] == -32600  # 配列は送らずに断る
    assert len(out) == 6  # 通知には何も返さない


def test_bridge_reports_http_errors(live, tmp_path):
    out = _bridge(live, [{"jsonrpc": "2.0", "id": 7, "method": "tools/list"}],
                  token="kiji_mcp_" + "x" * 43, tmp_path=tmp_path)
    assert out[0]["id"] == 7 and "HTTP 401" in out[0]["error"]["message"]


def test_bridge_does_not_follow_redirects_or_use_proxy(tmp_path, monkeypatch):
    """転送(リダイレクト)先やプロキシへトークンを送らない。"""
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            seen.append((self.path, self.headers.get("Authorization")))
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(307)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")  # 使われたら接続できずに失敗する
        bridge = mcp_stdio.Bridge(f"http://127.0.0.1:{srv.server_address[1]}/mcp", "kiji_mcp_secret",
                                  out=(buf := io.StringIO()))
        bridge.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        reply = json.loads(buf.getvalue())
        assert reply["id"] == 1 and "HTTP 307" in reply["error"]["message"]
        assert seen == [("/mcp", "Bearer kiji_mcp_secret")]  # /elsewhere には行かない
    finally:
        srv.shutdown()


def test_bridge_header_values():
    b = mcp_stdio.Bridge("http://127.0.0.1:1/mcp", "t", out=io.StringIO())
    h = b.headers_for({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "検索", "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}})
    assert h["MCP-Protocol-Version"] == "2026-07-28" and h["Mcp-Method"] == "tools/call"
    assert h["Mcp-Name"].startswith("=?base64?") and h["Mcp-Name"].endswith("?=")
    assert b.headers_for({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).get("MCP-Protocol-Version") is None
    for v in ("a\nb", " x", "=?base64?abc?="):
        assert mcp_stdio._header_value(v).startswith("=?base64?")
    assert mcp_stdio._header_value("search_articles") == "search_articles"


def test_bridge_needs_url_and_token(tmp_path, monkeypatch):
    monkeypatch.delenv("KIJI_MCP_TOKEN", raising=False)
    monkeypatch.delenv("KIJI_MCP_URL", raising=False)
    assert mcp_stdio.main(["--url", "file:///etc/passwd"]) == 2
    assert mcp_stdio.main(["--url", "https://kiji.example/mcp"]) == 2  # トークンが無い
    assert mcp_stdio.main(["--url", "https://kiji.example/mcp", "--token-file", str(tmp_path / "missing")]) == 2


# --- 公式 SDK のクライアント ---------------------------------------------------------------

def _sdk():
    pytest.importorskip("mcp")
    from mcp import Client, StdioServerParameters
    from mcp.client.streamable_http import streamable_http_client
    import httpx2
    return Client, StdioServerParameters, streamable_http_client, httpx2


@pytest.mark.parametrize("mode,version", [("auto", "2026-07-28"), ("2026-07-28", "2026-07-28"),
                                          ("legacy", "2025-11-25")])
def test_sdk_http_client(live, mode, version):
    Client, _, streamable_http_client, httpx2 = _sdk()

    async def run():
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {live['token']}"})
        async with Client(streamable_http_client(live["url"], http_client=http), mode=mode) as c:
            assert c.protocol_version == version
            names = [t.name for t in (await c.list_tools()).tools]
            assert "search_articles" in names and "add_to_read_later" in names
            r = await c.call_tool("search_articles", {"query": "量子"})
            assert not r.is_error and json.loads(r.content[0].text)["articles"][0]["id"] == live["article"]
            r = await c.call_tool("get_article", {"article_id": 10**9})
            assert r.is_error
            r = await c.call_tool("add_to_read_later", {"article_id": live["article"]})
            assert not r.is_error

    asyncio.run(run())


@pytest.mark.parametrize("mode,version", [("auto", "2026-07-28"), ("legacy", "2025-11-25")])
def test_sdk_stdio_client_through_bridge(live, tmp_path, mode, version):
    Client, StdioServerParameters, _, _ = _sdk()
    tok = tmp_path / "token"
    tok.write_text(live["token"] + "\n")

    async def run():
        params = StdioServerParameters(command=sys.executable,
                                       args=[str(BRIDGE), "--url", live["url"], "--token-file", str(tok)])
        async with Client(params, mode=mode) as c:
            assert c.protocol_version == version
            r = await c.call_tool("list_folders", {})
            assert json.loads(r.content[0].text)["folders"][0]["name"] == "ニュース"

    asyncio.run(run())
