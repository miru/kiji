"""MCP サーバー(POST /mcp)とトークンの管理画面の試験。"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import re

import pytest
from fastapi.testclient import TestClient

from newsreader import jobs, mcp_server, mcptoken, opml
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import make_user, opml_for
from .test_flow import _csrf, _login

PW = "correct-horse-1"
RANSOM = "ランサムウェア攻撃で国内企業のサーバが暗号化、JPCERTが注意喚起"
APACHE = "Apache の脆弱性 CVE-2026-0001 に関する注意喚起"
FOOD = "料理レシピ特集:冬の鍋料理10選"
EV = "新型EV「サンプルカーX」発表、航続距離600km"
RTX = "RTX 5090 レビュー:4K ゲーミング性能を検証"
MODERN = "2026-07-28"
META = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {}}


@pytest.fixture
def world(db, settings, feed_server):
    """利用者 A(全フィードを購読)と B(クルマのフィードだけ)と、記事。"""
    a = make_user(db)
    opml.import_opml(db, a, opml_for(feed_server))
    asyncio.run(jobs.run_cycle(db, settings, force=True))
    b = make_user(db, "suzuki", admin=False)
    car = db.one("SELECT id FROM feeds WHERE url LIKE '%car.xml'")["id"]
    db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, created_at) VALUES (?,?,'クルマ',?)",
               (b, car, now_iso()))
    ids = {r["title"]: r["id"] for r in db.query("SELECT id, title FROM articles")}
    return {"a": a, "b": b, "ids": ids}


def headers(token: str, **extra) -> dict:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream", **extra}


def rpc(c, token, method, params=None, *, req_id=1, modern=False, extra=None):
    params = dict(params or {})
    h = headers(token)
    if modern:
        params["_meta"] = META
        h.update({"MCP-Protocol-Version": MODERN, "Mcp-Method": method})
        if method == "tools/call":
            h["Mcp-Name"] = params["name"]
    h.update(extra or {})
    r = c.post("/mcp", content=json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}),
               headers=h)
    return r


def call(c, token, name, args=None, **kw):
    r = rpc(c, token, "tools/call", {"name": name, "arguments": args or {}}, **kw)
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    text = res["content"][0]["text"]
    return (json.loads(text) if not res["isError"] else text), res["isError"]


# --- 認証 ---------------------------------------------------------------------------------

def test_auth_required_and_token_states(db, settings, world):
    a = world["a"]
    tok = mcptoken.create(db, a, "test", 90, False)
    # 保存するのはハッシュだけ
    assert not db.one("SELECT 1 FROM mcp_tokens WHERE token_hash = ?", (tok,))
    assert tok not in json.dumps([dict(r) for r in db.query("SELECT * FROM mcp_tokens")])
    app = create_app(settings, db)
    with TestClient(app) as c:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        r = c.post("/mcp", json=body)
        assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Bearer")
        assert r.headers["cache-control"] == "no-store"
        # ログインしたセッション(Cookie)だけでは使えない
        _login(c)
        assert c.post("/mcp", json=body).status_code == 401
        assert c.post("/mcp", json=body, headers={"Authorization": "Basic abc"}).status_code == 401
        assert rpc(c, tok + "x", "tools/list").status_code == 401
        assert rpc(c, "kiji_mcp_" + "A" * 43, "tools/list").status_code == 401
        assert rpc(c, tok, "tools/list").status_code == 200
        # 最後に使った時刻を記録する
        assert db.one("SELECT last_used_at FROM mcp_tokens")["last_used_at"]
        # 期限切れ
        db.execute("UPDATE mcp_tokens SET expires_at = ?", ("2000-01-01T00:00:00+00:00",))
        assert rpc(c, tok, "tools/list").status_code == 401
        db.execute("UPDATE mcp_tokens SET expires_at = NULL")
        assert rpc(c, tok, "tools/list").status_code == 200
        # 利用者を無効にした・パスワードの変更が必要
        db.execute("UPDATE users SET is_active = 0 WHERE id = ?", (a,))
        assert rpc(c, tok, "tools/list").status_code == 401
        db.execute("UPDATE users SET is_active = 1, must_change_password = 1 WHERE id = ?", (a,))
        assert rpc(c, tok, "tools/list").status_code == 401
        db.execute("UPDATE users SET must_change_password = 0 WHERE id = ?", (a,))
        assert rpc(c, tok, "tools/list").status_code == 200
        # 失効
        tid = db.one("SELECT id FROM mcp_tokens")["id"]
        assert mcptoken.revoke(db, world["b"], tid) is False  # 他人のトークンは失効させられない
        assert mcptoken.revoke(db, a, tid) is True
        assert rpc(c, tok, "tools/list").status_code == 401
        # 利用者を消すとトークンも消える
        tok2 = mcptoken.create(db, world["b"], "b", 0, True)
        db.execute("DELETE FROM users WHERE id = ?", (world["b"],))
        assert rpc(c, tok2, "tools/list").status_code == 401
        assert db.one("SELECT COUNT(*) AS n FROM mcp_tokens")["n"] == 0


def test_invalid_token_throttle_and_rate_limit(db, settings, world, monkeypatch):
    tok = mcptoken.create(db, world["a"], "t", 90, False)
    app = create_app(settings, db)
    with TestClient(app) as c:
        for _ in range(30):
            assert rpc(c, "kiji_mcp_" + "B" * 43, "tools/list").status_code == 401
        r = rpc(c, "kiji_mcp_" + "B" * 43, "tools/list")
        assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
        # 上限の間は、正しいトークンも確かめずに断る(同じ送信元からの総当たりを止める)
        assert rpc(c, tok, "tools/list").status_code == 429
    monkeypatch.setattr(mcptoken, "RATE_PER_MINUTE", 3)
    app = create_app(settings, db)
    with TestClient(app) as c:
        codes = [rpc(c, tok, "tools/list").status_code for _ in range(4)]
        assert codes == [200, 200, 200, 429]
        # トークンごとに数える
        other = mcptoken.create(db, world["a"], "t2", 90, False)
        assert rpc(c, other, "tools/list").status_code == 200


def test_cross_site_and_disabled(db, settings, world):
    tok = mcptoken.create(db, world["a"], "t", 90, False)
    with TestClient(create_app(settings, db)) as c:
        # ブラウザが別のサイトから送ったもの(DNS リバインディングなど)は断る
        assert rpc(c, tok, "tools/list", extra={"Origin": "https://evil.example"}).status_code == 403
        assert rpc(c, tok, "tools/list", extra={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert rpc(c, tok, "tools/list", extra={"Origin": "http://testserver"}).status_code == 200
        _login(c)
        assert 'href="/settings/mcp"' in c.get("/settings").text
    off = dataclasses.replace(settings, mcp_enabled=False)
    with TestClient(create_app(off, db)) as c:
        assert rpc(c, tok, "tools/list").status_code == 404
        _login(c)
        assert 'href="/settings/mcp"' not in c.get("/settings").text
        page = c.get("/settings/mcp").text
        assert "MCP が無効" in page and "トークンを発行" not in page


# --- 通信の形 ---------------------------------------------------------------------------------

def test_transport_and_legacy_protocol(db, settings, world):
    tok = mcptoken.create(db, world["a"], "t", 90, True)
    with TestClient(create_app(settings, db)) as c:
        assert c.get("/mcp").status_code == 405 and c.get("/mcp").headers["allow"] == "POST"
        assert c.delete("/mcp").status_code == 405
        # initialize: 対応している版はそのまま、それ以外は以前の版の最新を返す
        for asked, got in [("2025-06-18", "2025-06-18"), ("2025-03-26", "2025-03-26"), ("2025-11-25", "2025-11-25"),
                           ("2024-11-05", "2025-11-25"), ("1999-01-01", "2025-11-25")]:
            r = rpc(c, tok, "initialize", {"protocolVersion": asked, "capabilities": {},
                                           "clientInfo": {"name": "t", "version": "1"}})
            res = r.json()["result"]
            assert res["protocolVersion"] == got and res["serverInfo"]["name"] == "kiji"
            assert res["capabilities"] == {"tools": {"listChanged": False}} and "untrusted" in res["instructions"]
            assert "mcp-session-id" not in r.headers  # セッションは作らない
        # 通知は 202(本文なし)
        r = c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers(tok))
        assert r.status_code == 202 and r.content == b""
        assert rpc(c, tok, "ping").json()["result"] == {}
        # 版のヘッダー(2025-06-18 以降)
        r = rpc(c, tok, "tools/list", extra={"MCP-Protocol-Version": "2025-06-18"})
        names = [t["name"] for t in r.json()["result"]["tools"]]
        assert names == [t["name"] for t in mcp_server.TOOLS]
        assert all(t["inputSchema"]["type"] == "object" for t in r.json()["result"]["tools"])
        # 未知のメソッド、まとめ送り、壊れた JSON、本文の型・大きさ
        r = rpc(c, tok, "resources/list")
        assert r.status_code == 200 and r.json()["error"]["code"] == -32601
        r = c.post("/mcp", content="[{}]", headers=headers(tok))
        assert r.status_code == 400 and r.json()["error"]["code"] == -32600
        r = c.post("/mcp", content="{", headers=headers(tok))
        assert r.status_code == 400 and r.json()["error"]["code"] == -32700
        r = c.post("/mcp", content='{"jsonrpc":"2.0","id":1,"result":{}}', headers=headers(tok))
        assert r.status_code == 400
        r = c.post("/mcp", content="[" * 100000 + "]" * 100000, headers=headers(tok))
        assert r.status_code == 400
        r = c.post("/mcp", content="{}", headers={**headers(tok), "Content-Type": "text/plain"})
        assert r.status_code == 415
        big = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"x": "a" * (1024 * 1024)}})
        assert c.post("/mcp", content=big, headers=headers(tok)).status_code == 413
        r = rpc(c, tok, "tools/list", req_id={"bad": 1})
        assert r.status_code == 400
        r = rpc(c, tok, "tools/call", {"name": "nope", "arguments": {}})
        assert r.json()["error"]["code"] == -32602
        r = rpc(c, tok, "tools/call", {"name": "list_folders", "arguments": []})
        assert r.json()["error"]["code"] == -32602


def test_modern_protocol(db, settings, world):
    tok = mcptoken.create(db, world["a"], "t", 90, False)
    with TestClient(create_app(settings, db)) as c:
        r = rpc(c, tok, "server/discover", modern=True)
        res = r.json()["result"]
        assert r.status_code == 200 and res["supportedVersions"] == [MODERN] and res["resultType"] == "complete"
        assert res["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "kiji"
        assert "ttlMs" in res and res["cacheScope"] == "private"
        r = rpc(c, tok, "tools/list", modern=True)
        res = r.json()["result"]
        assert res["resultType"] == "complete" and res["cacheScope"] == "private" and res["ttlMs"] > 0
        # 読むだけのトークンには書き込みのツールを出さない
        assert "add_to_read_later" not in [t["name"] for t in res["tools"]]
        r = rpc(c, tok, "tools/call", {"name": "list_folders", "arguments": {}}, modern=True)
        assert r.json()["result"]["resultType"] == "complete" and r.json()["result"]["isError"] is False
        # ヘッダーと本文の不一致
        bad = [{"Mcp-Method": "tools/list"}, {"Mcp-Name": "search_articles"}, {"MCP-Protocol-Version": "2026-08-01"}]
        for extra in bad:
            r = rpc(c, tok, "tools/call", {"name": "list_folders", "arguments": {}}, modern=True, extra=extra)
            assert r.status_code == 400 and r.json()["error"]["code"] in (-32020, -32022), (extra, r.text)
        h = headers(tok, **{"MCP-Protocol-Version": MODERN})  # Mcp-Method なし
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": META}}, headers=h)
        assert r.status_code == 400 and r.json()["error"]["code"] == -32020
        # Mcp-Name の base64 の形
        import base64
        enc = "=?base64?" + base64.b64encode(b"list_folders").decode() + "?="
        r = rpc(c, tok, "tools/call", {"name": "list_folders", "arguments": {}}, modern=True, extra={"Mcp-Name": enc})
        assert r.status_code == 200
        # _meta が無い・対応していない版
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                   headers=headers(tok, **{"MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/list"}))
        assert r.status_code == 400 and r.json()["error"]["code"] == -32602
        meta = {**META, "io.modelcontextprotocol/protocolVersion": "2099-01-01"}
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": meta}},
                   headers=headers(tok, **{"MCP-Protocol-Version": "2099-01-01", "Mcp-Method": "tools/list"}))
        assert r.status_code == 400 and r.json()["error"]["code"] == -32022
        assert r.json()["error"]["data"] == {"supported": [MODERN], "requested": "2099-01-01"}
        # 未知のメソッドは 404(-32601)
        r = rpc(c, tok, "resources/list", modern=True)
        assert r.status_code == 404 and r.json()["error"]["code"] == -32601
        # 同じヘッダーが 2 つ
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": META}},
                   headers=[("Authorization", f"Bearer {tok}"), ("Content-Type", "application/json"),
                            ("MCP-Protocol-Version", MODERN), ("Mcp-Method", "tools/list"), ("Mcp-Method", "tools/list")])
        assert r.status_code == 400 and r.json()["error"]["code"] == -32020


# --- ツール ---------------------------------------------------------------------------------

def test_tools_and_user_isolation(db, settings, world):
    ids, a, b = world["ids"], world["a"], world["b"]
    ta = mcptoken.create(db, a, "a", 90, True)
    tb = mcptoken.create(db, b, "b", 90, False)
    with TestClient(create_app(settings, db)) as c:
        folders, _ = call(c, ta, "list_folders")
        names = {f["name"] for f in folders["folders"]}
        assert {"IT Security", "car", "PC parts"} <= names
        assert all(isinstance(f["unread"], int) for f in folders["folders"])
        # 検索: 自分の購読の記事だけ。広告は出さない
        res, err = call(c, ta, "search_articles", {"query": "注意喚起"})
        assert not err and sorted(x["id"] for x in res["articles"]) == sorted([ids[RANSOM], ids[APACHE]])
        res, _ = call(c, ta, "search_articles", {"query": "半額"})
        assert res["articles"] == []
        res, _ = call(c, tb, "search_articles", {"query": "注意喚起"})
        assert [x["id"] for x in res["articles"]] == [ids[APACHE]]  # B はクルマのフィードの記事だけ
        res, _ = call(c, tb, "search_articles", {"query": "鍋"})
        assert res["articles"] == []
        res, _ = call(c, ta, "search_articles", {"query": "注意喚起", "folder": "car"})
        assert [x["id"] for x in res["articles"]] == [ids[APACHE]]
        # 他人のフォルダ名は使えない(存在の有無も分からない形で断る)
        msg, err = call(c, tb, "search_articles", {"query": "注意喚起", "folder": "IT Security"})
        assert err and "No such folder" in msg
        # ページ送り
        res, _ = call(c, ta, "search_articles", {"query": "注意喚起", "limit": 1})
        assert len(res["articles"]) == 1 and res["has_more"] and res["next_offset"] == 1
        res2, _ = call(c, ta, "search_articles", {"query": "注意喚起", "limit": 1, "offset": 1})
        assert res2["articles"][0]["id"] != res["articles"][0]["id"]
        # 未読の一覧
        res, _ = call(c, ta, "list_unread", {"limit": 2})
        assert len(res["articles"]) == 2 and res["has_more"] and res["next_after"]
        seen = [x["id"] for x in res["articles"]]
        while res["has_more"]:
            res, _ = call(c, ta, "list_unread", {"limit": 2, "after": res["next_after"]})
            seen += [x["id"] for x in res["articles"]]
        assert len(seen) == len(set(seen))
        assert ids[FOOD] in seen and ids["【PR】今だけ半額!最強セキュリティソフトのご案内"] not in seen
        res, _ = call(c, tb, "list_unread")
        assert {x["id"] for x in res["articles"]} == {ids[EV], ids[APACHE]}
        msg, err = call(c, ta, "list_unread", {"after": "'; DROP TABLE"})
        assert err and "cursor" in msg
        # 記事: 他人に見えない記事は「見つからない」
        art, err = call(c, ta, "get_article", {"article_id": ids[RTX], "max_chars": 500})
        assert not err and art["id"] == ids[RTX] and art["text_source"] == "full_text" and "RTX 5090" in art["text"]
        assert len(art["text"]) <= 500 and art["truncated"] is True and art["web_url"].endswith(f"/a/{ids[RTX]}")
        msg, err = call(c, tb, "get_article", {"article_id": ids[RTX]})
        assert err and "not found" in msg
        msg, err = call(c, tb, "get_article", {"article_id": 2**62})
        assert err
        # 本文を取りに行かない
        art, _ = call(c, ta, "get_article", {"article_id": ids[FOOD], "fetch_full": False})
        assert art["text_source"] == "feed_summary" and "白菜" in art["text"]
        # 記事を読んでも既読にしない
        assert not db.one("SELECT 1 FROM user_articles WHERE user_id = ? AND article_id = ? AND read_at IS NOT NULL",
                          (a, ids[RTX]))
        # 引数の誤りはツールの誤りとして返す(モデルが直せるように)
        for args in [{"article_id": "1"}, {"article_id": True}, {"article_id": 1.5}, {}, {"article_id": 1, "x": 1},
                     {"article_id": 1, "max_chars": 10}]:
            msg, err = call(c, ta, "get_article", args)
            assert err, args
        msg, err = call(c, ta, "search_articles", {"query": "   "})
        assert err
        # おすすめ(採点が無い試験環境では空でもよい。形だけ確かめる)
        rec, err = call(c, ta, "get_recommendations")
        assert not err and isinstance(rec["articles"], list)
        # ダイジェストはまだ無い
        dg, _ = call(c, ta, "get_digest")
        assert dg["digest"] is None and dg["recent_digests"] == []
        msg, err = call(c, ta, "get_digest", {"digest_id": 1})
        assert err


def test_read_later_tools_and_permissions(db, settings, world):
    ids, a, b = world["ids"], world["a"], world["b"]
    rw = mcptoken.create(db, a, "rw", 90, True)
    ro = mcptoken.create(db, a, "ro", 90, False)
    tb = mcptoken.create(db, b, "b", 90, True)
    with TestClient(create_app(settings, db)) as c:
        names = [t["name"] for t in rpc(c, ro, "tools/list").json()["result"]["tools"]]
        assert "add_to_read_later" not in names and "list_read_later" in names
        r = rpc(c, ro, "tools/call", {"name": "add_to_read_later", "arguments": {"article_id": ids[RTX]}})
        assert r.json()["error"]["code"] == -32602
        out, err = call(c, rw, "add_to_read_later", {"article_id": ids[RTX]})
        assert not err and out["read_later"] is True
        out, err = call(c, rw, "add_to_read_later", {"article_id": ids[RTX]})  # 2 回目も同じ
        assert not err
        # 他人の記事は入れられない
        msg, err = call(c, tb, "add_to_read_later", {"article_id": ids[RTX]})
        assert err and not db.one("SELECT 1 FROM user_articles WHERE user_id = ? AND starred = 1", (b,))
        lst, _ = call(c, ro, "list_read_later")
        assert [x["id"] for x in lst["articles"]] == [ids[RTX]] and lst["articles"][0]["read_later"] is True
        # 既読にはしない
        row = db.one("SELECT read_at, starred FROM user_articles WHERE user_id = ? AND article_id = ?", (a, ids[RTX]))
        assert row["starred"] == 1 and row["read_at"] is None
        done, _ = call(c, ro, "list_read_later", {"finished": True})
        assert done["articles"] == []
        # 画面の「あとで読む」にも出る
        _login(c)
        assert f'data-id="{ids[RTX]}"' in c.get("/?view=later").text


def test_muted_words(db, settings, world):
    ids, a = world["ids"], world["a"]
    from newsreader import mute
    mute.set_words(db, a, ["鍋"])
    tok = mcptoken.create(db, a, "t", 90, False)
    with TestClient(create_app(settings, db)) as c:
        res, _ = call(c, tok, "list_unread", {"limit": 100})
        assert ids[FOOD] not in [x["id"] for x in res["articles"]]
        # 検索結果には出し、印を付ける(画面の検索と同じ)
        res, _ = call(c, tok, "search_articles", {"query": "鍋"})
        assert res["articles"][0]["id"] == ids[FOOD] and res["articles"][0]["muted_word"] == "鍋"


def test_digest_tool(db, settings, world):
    from newsreader import digest
    a = world["a"]
    user = db.one("SELECT * FROM users WHERE id = ?", (a,))
    state, did = digest.start(db, settings, user, None, 168, False, spawn=False)
    assert state == "started"
    tok = mcptoken.create(db, a, "t", 90, False)
    tb = mcptoken.create(db, world["b"], "b", 90, False)
    with TestClient(create_app(settings, db)) as c:
        dg, err = call(c, tok, "get_digest")
        assert not err and dg["digest_id"] == did and dg["status"] == "ok" and dg["ai"] is False
        assert dg["sections"] and all("topics" in s for s in dg["sections"])
        urls = [x["url"] for s in dg["sections"] for t in s["topics"] for x in t["articles"]]
        assert urls and all(u.startswith("http") for u in urls)
        assert dg["recent_digests"][0]["digest_id"] == did
        # 他人のダイジェストは見えない
        msg, err = call(c, tb, "get_digest", {"digest_id": did})
        assert err
        other, _ = call(c, tb, "get_digest")
        assert other["digest"] is None


# --- 設定画面 ---------------------------------------------------------------------------------

def test_settings_create_and_revoke(db, settings, world):
    a, b = world["a"], world["b"]
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        page = c.get("/settings/mcp")
        assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
        assert "http://testserver/mcp" in page.text
        csrf = _csrf(c, "/settings/mcp")
        # CSRF とパスワードが要る
        r = c.post("/settings/mcp/create", data={"name": "Mac", "password": PW})
        assert r.status_code == 403
        r = c.post("/settings/mcp/create", data={"name": "Mac", "password": "wrong", "csrf": csrf})
        assert r.status_code == 400 and "パスワードが違います" in r.text
        assert mcptoken.count_for_user(db, a) == 0
        r = c.post("/settings/mcp/create", data={"name": "Mac <b>", "password": PW, "csrf": csrf, "expiry": "30",
                                                 "write": "1"})
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        token = re.search(r'<code class="temp mcp-token">(kiji_mcp_[A-Za-z0-9_-]+)</code>', r.text).group(1)
        assert "Mac &lt;b&gt;" in r.text and "Mac <b>" not in r.text  # 名前はエスケープして出す
        assert f'--header "Authorization: Bearer {token}"' in r.text
        row = db.one("SELECT * FROM mcp_tokens WHERE user_id = ?", (a,))
        assert row["can_write"] == 1 and row["expires_at"] > now_iso() and row["name"] == "Mac <b>"
        # 一覧の画面にはトークンを出さない(発行の直後だけ)
        again = c.get("/settings/mcp").text
        assert token not in again and f"…{token[-4:]}" in again
        # 発行したトークンで接続できる
        assert rpc(c, token, "tools/list").status_code == 200
        # 中継スクリプトのダウンロード(ログインが要る)
        dl = c.get("/settings/mcp/kiji_mcp_stdio.py")
        assert dl.status_code == 200 and "def main" in dl.text and "attachment" in dl.headers["content-disposition"]
        # 他人のトークンは失効させられない
        tb = mcptoken.create(db, b, "b", 90, False)
        tb_id = db.one("SELECT id FROM mcp_tokens WHERE user_id = ?", (b,))["id"]
        assert c.post(f"/settings/mcp/{tb_id}/revoke", data={"csrf": csrf}).status_code == 404
        assert rpc(c, tb, "tools/list").status_code == 200
        # 自分のトークンの失効(CSRF が要る)
        assert c.post(f"/settings/mcp/{row['id']}/revoke", data={}).status_code == 403
        r = c.post(f"/settings/mcp/{row['id']}/revoke", data={"csrf": csrf}, follow_redirects=False)
        assert r.status_code == 303
        assert rpc(c, token, "tools/list").status_code == 401
        # 上限
        for i in range(mcptoken.MAX_PER_USER):
            assert mcptoken.create(db, a, f"t{i}", 0, False)
        assert mcptoken.create(db, a, "over", 0, False) is None
        r = c.post("/settings/mcp/create", data={"name": "x", "password": PW, "csrf": csrf})
        assert r.status_code == 400 and "個まで" in r.text
    # ログインしていなければ使えない
    with TestClient(create_app(settings, db)) as c:
        assert c.get("/settings/mcp", follow_redirects=False).status_code == 303
        assert c.get("/settings/mcp/kiji_mcp_stdio.py", follow_redirects=False).status_code == 303


def test_settings_requires_second_factor(db, settings, world):
    from newsreader import twofa
    a = world["a"]
    db.execute("UPDATE users SET totp_enabled = 1, totp_secret = ? WHERE id = ?", ("JBSWY3DPEHPK3PXP", a))
    with TestClient(create_app(settings, db)) as c:
        # 2 段階認証の利用者のログインは、コードまで済ませたセッションを直接作る
        from newsreader import auth
        token, _ = auth.create_session(db, a, 1)
        c.cookies.set("kiji_session", token)
        csrf = _csrf(c, "/settings/mcp")
        assert "認証アプリのコード" in c.get("/settings/mcp").text
        r = c.post("/settings/mcp/create", data={"name": "x", "password": PW, "code": "000000", "csrf": csrf})
        assert r.status_code == 400 and mcptoken.count_for_user(db, a) == 0
        r = c.post("/settings/mcp/create", data={"name": "x", "password": PW, "csrf": csrf})  # コードなし
        assert r.status_code == 400 and mcptoken.count_for_user(db, a) == 0
        code = twofa.totp("JBSWY3DPEHPK3PXP")
        r = c.post("/settings/mcp/create", data={"name": "x", "password": PW, "code": code, "csrf": csrf})
        assert r.status_code == 200 and mcptoken.count_for_user(db, a) == 1


def test_password_change_mentions_tokens(db, settings, world):
    a = world["a"]
    mcptoken.create(db, a, "t", 90, False)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        csrf = _csrf(c, "/password")
        r = c.post("/password", data={"current": PW, "new": "another-horse-2", "confirm": "another-horse-2",
                                      "csrf": csrf}, follow_redirects=False)
        assert r.status_code == 303
        assert "AI アプリから使う" in c.get(r.headers["location"]).text


def test_purge_expired_tokens(db, world):
    a = world["a"]
    mcptoken.create(db, a, "old", 30, False)
    mcptoken.create(db, a, "recent", 30, False)
    mcptoken.create(db, a, "forever", 0, False)
    db.execute("UPDATE mcp_tokens SET expires_at = '2000-01-01T00:00:00+00:00' WHERE name = 'old'")
    db.execute("UPDATE mcp_tokens SET expires_at = ? WHERE name = 'recent'", (now_iso(),))
    assert mcptoken.purge(db) == 1
    assert sorted(r["name"] for r in db.query("SELECT name FROM mcp_tokens")) == ["forever", "recent"]
    listed = {t["name"]: t for t in mcptoken.list_for_user(db, a)}
    assert listed["recent"]["expired"] and not listed["forever"]["expired"]


def test_root_path(db, settings, world):
    sub = dataclasses.replace(settings, root_path="/kiji")
    tok = mcptoken.create(db, world["a"], "t", 90, False)
    with TestClient(create_app(sub, db)) as c:
        r = c.post("/kiji/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers(tok))
        assert r.status_code == 200
        _login(c)
        assert "http://testserver/kiji/mcp" in c.get("/kiji/settings/mcp").text
