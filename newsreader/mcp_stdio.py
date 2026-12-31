#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 kiji contributors
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""kiji の MCP サーバー(POST /mcp)を、標準入出力の MCP サーバーとして使うための中継。

Claude Desktop の設定ファイル(claude_desktop_config.json)に「ローカルの MCP サーバー」として登録して使う。
Claude Desktop の「カスタムコネクタ」は Anthropic のサーバーから接続するため、Tailscale の中だけで公開している
kiji には届かない。このスクリプトは利用者の Mac で動き、Mac から kiji へ直接接続する。

標準ライブラリだけで動く(Python 3.9 以上。kiji の本体は不要で、このファイル 1 つをコピーして使える)。

    python3 kiji_mcp_stdio.py --url https://kiji.example.ts.net/mcp --token-file ~/.config/kiji/mcp-token

トークンは --token-file(1 行目を読む。chmod 600 を勧める)か、環境変数 KIJI_MCP_TOKEN で渡す。
接続先は --url か環境変数 KIJI_MCP_URL。

- 標準入力の 1 行 = JSON-RPC のメッセージ 1 件(MCP の stdio の決まり)。それを POST し、応答を 1 行で標準出力に書く。
- 要求はいくつか並べて送れる(記事の取得が遅くても、ほかの要求を待たせない)。
- HTTP の誤り(トークンの誤りなど)は、その要求への JSON-RPC の誤りとして返す。
- プロキシ(HTTP_PROXY など)は使わず、転送(リダイレクト)にも従わない(トークンをほかの場所へ送らない)。
- 標準出力には JSON-RPC のメッセージだけを書き、ログは標準エラーに書く。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

VERSION = "1"
PROTOCOL_VERSION_META = "io.modelcontextprotocol/protocolVersion"
MAX_RESPONSE = 8 * 1024 * 1024
TIMEOUT = 120.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # 転送に従わない(urllib は 3xx を HTTPError として返す)


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _header_value(value: str) -> str:
    """Mcp-Name などに入れる値。ASCII の見える文字だけでなければ base64 の形(MCP 2026-07-28)。"""
    if (value and value.isascii() and value.isprintable() and value == value.strip()
            and not (value.startswith("=?base64?") and value.endswith("?="))):
        return value
    return "=?base64?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


def _log(msg: str) -> None:
    print(f"kiji-mcp: {msg}", file=sys.stderr, flush=True)


class Bridge:
    def __init__(self, url: str, token: str, out=None):
        self.url, self.token = url, token
        self.out = out or sys.stdout
        self.opener = _opener()
        self._out_lock = threading.Lock()
        self._version: str | None = None  # initialize で決まった版(2025 年までの版のとき)

    def write(self, msg: dict) -> None:
        line = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
        with self._out_lock:
            self.out.write(line + "\n")
            self.out.flush()

    def headers_for(self, msg: dict) -> dict:
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             "Authorization": f"Bearer {self.token}", "User-Agent": f"kiji-mcp-stdio/{VERSION}"}
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        version = meta.get(PROTOCOL_VERSION_META) if isinstance(meta.get(PROTOCOL_VERSION_META), str) else None
        if version is None and msg.get("method") != "initialize":
            version = self._version
        if version:
            h["MCP-Protocol-Version"] = version
        method = msg.get("method")
        if isinstance(method, str):
            h["Mcp-Method"] = _header_value(method)
            name = params.get("name") if method in ("tools/call", "prompts/get") else params.get("uri")
            if isinstance(name, str):
                h["Mcp-Name"] = _header_value(name)
        return h

    def post(self, msg: dict) -> tuple[int, bytes]:
        data = json.dumps(msg, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url, data=data, headers=self.headers_for(msg), method="POST")
        try:
            with self.opener.open(req, timeout=TIMEOUT) as resp:
                return resp.status, resp.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as e:
            try:
                body = e.read(MAX_RESPONSE + 1)
            except Exception:
                body = b""
            return e.code, body

    def handle(self, msg: dict) -> None:
        req_id = msg.get("id")
        is_request = "id" in msg and "method" in msg
        try:
            status, body = self.post(msg)
        except Exception as e:  # 接続できない・時間切れなど
            _log(f"request failed: {type(e).__name__}: {e}")
            if is_request:
                self.write({"jsonrpc": "2.0", "id": req_id,
                            "error": {"code": -32603, "message": f"Cannot reach kiji: {type(e).__name__}"}})
            return
        if status == 202 or not is_request:
            return
        reply = None
        if body and len(body) <= MAX_RESPONSE:
            try:
                reply = json.loads(body)
            except ValueError:
                reply = None
        if isinstance(reply, dict) and reply.get("jsonrpc") == "2.0" and ("result" in reply or "error" in reply):
            if reply.get("id") is None:
                reply["id"] = req_id
                err = reply.get("error")
                if status >= 400 and isinstance(err, dict):  # 認証などで、要求を読む前に断られた
                    err["message"] = f"kiji: HTTP {status}: {str(err.get('message', ''))[:300]}"
            if msg.get("method") == "initialize" and isinstance(reply.get("result"), dict):
                v = reply["result"].get("protocolVersion")
                self._version = v if isinstance(v, str) else None
            self.write(reply)
            return
        hint = {401: "the token is invalid, expired or revoked", 403: "forbidden", 404: "MCP endpoint not found",
                413: "request too large", 429: "too many requests"}.get(status, "unexpected response")
        if isinstance(reply, dict) and isinstance(reply.get("error"), dict) and reply["error"].get("message"):
            hint = str(reply["error"]["message"])[:300]
        self.write({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"kiji: HTTP {status}: {hint}"}})


def _read_token(args) -> str | None:
    if args.token_file:
        path = os.path.expanduser(args.token_file)
        try:
            with open(path, encoding="utf-8") as f:
                return f.readline().strip() or None
        except OSError as e:
            _log(f"cannot read the token file: {e}")
            return None
    return (os.environ.get("KIJI_MCP_TOKEN") or "").strip() or None


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Bridge kiji's MCP endpoint (HTTP) to stdio for Claude Desktop.")
    p.add_argument("--url", default=os.environ.get("KIJI_MCP_URL", ""), help="kiji MCP endpoint, e.g. https://host/mcp")
    p.add_argument("--token-file", help="file whose first line is the kiji MCP token (else $KIJI_MCP_TOKEN)")
    args = p.parse_args(argv)
    url = args.url.strip()
    if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
        _log("--url (or KIJI_MCP_URL) must be the kiji MCP endpoint, e.g. https://kiji.example.ts.net/mcp")
        return 2
    token = _read_token(args)
    if not token:
        _log("no token: use --token-file or the KIJI_MCP_TOKEN environment variable")
        return 2
    bridge = Bridge(url, token)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                bridge.write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            if not isinstance(msg, dict):
                bridge.write({"jsonrpc": "2.0", "id": None,
                              "error": {"code": -32600, "message": "Invalid request: expected one JSON object"}})
                continue
            if msg.get("method") == "initialize":
                bridge.handle(msg)  # 版が決まってから次の要求を送る
            else:
                pool.submit(bridge.handle, msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
