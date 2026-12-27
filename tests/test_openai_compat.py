"""OpenAI 互換 Chat Completions API で AI 機能を動かす(NEWS_AI_PROVIDER=openai_compat)。

外部の API は呼ばず、httpx.MockTransport か 127.0.0.1 の小さな HTTP サーバーで応答を模す。
"""
import dataclasses
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from fastapi.testclient import TestClient

from newsreader import openai_compat, recommend, summarize, translate, translators, usage, vuln, websearch
from newsreader.app import create_app
from newsreader.config import load_settings
from newsreader.db import now_iso

from .conftest import give_key, make_user
from .test_flow import _foreign_setup, _login


@pytest.fixture(autouse=True)
def _fresh_modes():
    openai_compat.reset_learned_modes()
    yield
    openai_compat.reset_learned_modes()


def _compat(settings, **kw):
    base = dict(ai_enabled=True, ai_provider="openai_compat", has_anthropic_key=False,
                openai_compat_base_url="http://llm.test:11434/v1", openai_compat_api_key="",
                openai_compat_model="qwen-test", openai_compat_timeout=30.0, openai_compat_json="schema",
                openai_compat_reasoning="", openai_compat_max_tokens=0, openai_compat_max_tokens_param="max_tokens",
                openai_compat_price_in=None, openai_compat_price_out=None,
                deepl_api_key="", google_translate_api_key="", openai_api_key="", gemini_api_key="",
                translate_provider="")
    return dataclasses.replace(settings, **{**base, **kw})


def _reply(content, *, usage_=None, finish="stop", model="qwen-test:served", refusal=None):
    msg = {"role": "assistant", "content": content}
    if refusal:
        msg["refusal"] = refusal
    return {"id": "x", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
            "usage": usage_ if usage_ is not None else {"prompt_tokens": 120, "completion_tokens": 30,
                                                        "prompt_tokens_details": {"cached_tokens": 20}}}


class _Server:
    """Chat Completions の偽物。handler(body) が (status, json) を返す。"""

    def __init__(self, handler):
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, data = self.handler(json.loads(request.content))
        return httpx.Response(status, json=data)

    def bodies(self):
        return [json.loads(r.content) for r in self.requests]


def _use(monkeypatch, server):
    monkeypatch.setattr(openai_compat, "http_client",
                        lambda s: httpx.Client(transport=httpx.MockTransport(server), follow_redirects=False))


# --- 設定 ---------------------------------------------------------------------

def _load(monkeypatch, tmp_path, **env):
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "NEWS_AI_PROVIDER", "NEWS_AI_ENABLED",
              "NEWS_OPENAI_COMPAT_BASE_URL", "NEWS_OPENAI_COMPAT_MODEL", "NEWS_OPENAI_COMPAT_API_KEY",
              "NEWS_OPENAI_COMPAT_JSON", "NEWS_OPENAI_COMPAT_TIMEOUT", "NEWS_OPENAI_COMPAT_PRICE_IN",
              "NEWS_OPENAI_COMPAT_PRICE_OUT", "NEWS_OPENAI_COMPAT_REASONING", "NEWS_OPENAI_COMPAT_MAX_TOKENS",
              "NEWS_OPENAI_COMPAT_MAX_TOKENS_PARAM"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEWS_DATA_DIR", str(tmp_path))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return load_settings()


def test_config_defaults_and_validation(monkeypatch, tmp_path):
    s = _load(monkeypatch, tmp_path)
    assert (s.ai_provider, s.ai_enabled, s.openai_compat_json, s.openai_compat_timeout) == ("claude", True, "schema", 300.0)
    s = _load(monkeypatch, tmp_path, ANTHROPIC_API_KEY="k")  # 全体のキーは読まない(利用者ごとに登録する)
    assert (s.ai_provider, s.ai_enabled, s.has_anthropic_key) == ("claude", True, False)
    assert not _load(monkeypatch, tmp_path, NEWS_AI_ENABLED="false").ai_enabled
    s = _load(monkeypatch, tmp_path, NEWS_OPENAI_COMPAT_BASE_URL="http://127.0.0.1:11434/v1/",
              NEWS_OPENAI_COMPAT_MODEL="qwen3")
    assert (s.ai_enabled, s.openai_compat_base_url) == (True, "http://127.0.0.1:11434/v1")
    # 選ばれていないときは、利用者に Claude のキーがあれば Claude、無ければ OpenAI 互換(aikeys.for_user。
    # tests/test_ai_keys.py の test_provider_choice_and_fallback)。明示すれば OpenAI 互換
    s = _load(monkeypatch, tmp_path, ANTHROPIC_API_KEY="k", NEWS_OPENAI_COMPAT_BASE_URL="http://h/v1",
              NEWS_OPENAI_COMPAT_MODEL="m")
    assert s.ai_provider == "claude"
    s = _load(monkeypatch, tmp_path, ANTHROPIC_API_KEY="k", NEWS_OPENAI_COMPAT_BASE_URL="http://h/v1",
              NEWS_OPENAI_COMPAT_MODEL="m", NEWS_AI_PROVIDER="openai_compat")
    assert s.ai_provider == "openai_compat" and s.ai_enabled
    # モデルが無ければ使わない
    s = _load(monkeypatch, tmp_path, NEWS_OPENAI_COMPAT_BASE_URL="http://h/v1")
    assert s.ai_provider == "claude" and not openai_compat.configured(s)
    # http(s) だけ。利用者情報・クエリ・フラグメント・不正なポートは拒否
    for bad in ("ftp://h/v1", "http://user:pw@h/v1", "http://h/v1?x=1", "http://h/v1#f", "javascript:alert(1)",
                "http://h:99999/v1", "h/v1", "http:///v1"):
        s = _load(monkeypatch, tmp_path, NEWS_OPENAI_COMPAT_BASE_URL=bad, NEWS_OPENAI_COMPAT_MODEL="m")
        assert s.openai_compat_base_url == "" and s.ai_provider == "claude", bad
    s = _load(monkeypatch, tmp_path, NEWS_OPENAI_COMPAT_BASE_URL="https://openrouter.ai/api/v1",
              NEWS_OPENAI_COMPAT_MODEL="m", NEWS_OPENAI_COMPAT_JSON="bogus", NEWS_OPENAI_COMPAT_TIMEOUT="abc",
              NEWS_OPENAI_COMPAT_PRICE_IN="0.5", NEWS_OPENAI_COMPAT_PRICE_OUT="nan", NEWS_AI_PROVIDER="gpt")
    assert (s.ai_provider, s.openai_compat_json, s.openai_compat_timeout) == ("claude", "schema", 300.0)
    assert (s.openai_compat_price_in, s.openai_compat_price_out) == (0.5, None)


# --- 成功・利用量 ---------------------------------------------------------------

def test_success_request_shape_and_usage(db, settings, monkeypatch):
    uid = make_user(db)
    server = _Server(lambda b: (200, _reply(json.dumps({"profile": "- GPU\n- EV"}, ensure_ascii=False))))
    _use(monkeypatch, server)
    s = _compat(settings, openai_compat_api_key="sk-local")
    assert recommend.ai_refine_profile(db, uid, "既存", s, client=object()) == "- GPU\n- EV"
    [req] = server.requests
    assert str(req.url) == "http://llm.test:11434/v1/chat/completions"
    assert req.headers["Authorization"] == "Bearer sk-local"
    body = json.loads(req.content)
    assert body["model"] == "qwen-test" and body["stream"] is False
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert "興味プロファイル" in body["messages"][0]["content"] and "既存" in body["messages"][1]["content"]
    rf = body["response_format"]
    assert rf["type"] == "json_schema" and rf["json_schema"]["strict"] is True
    assert rf["json_schema"]["schema"] == recommend.PROFILE_SCHEMA
    # Claude 専用の引数は送らない
    assert not any(k in body for k in ("output_config", "betas", "fallbacks", "reasoning_effort", "max_tokens", "system"))
    assert "cache_control" not in json.dumps(body)
    [row] = db.query("SELECT * FROM ai_usage")
    assert (row["feature"], row["service"], row["model"], row["user_id"]) == ("profile", "openai_compat", "qwen-test:served", uid)
    assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"]) == (100, 30, 20)


def test_no_api_key_means_no_authorization_header(db, settings, monkeypatch):
    uid = make_user(db)
    server = _Server(lambda b: (200, _reply('{"profile": "x"}')))
    _use(monkeypatch, server)
    recommend.ai_refine_profile(db, uid, "p", _compat(settings))
    assert "authorization" not in server.requests[0].headers


def test_recommend_scoring_cache_control_and_reasoning(db, settings, monkeypatch):
    uid = make_user(db)
    cands = [{"id": i, "folder": "f", "feed_title": "t", "title": f"記事{i}", "text_snippet": "s", "ai_scored_at": None}
             for i in (1, 2, 3)]
    for c in cands:
        db.execute("INSERT INTO articles(id, url, url_key, title, published_at, fetched_at) VALUES (?,?,?,?,?,?)",
                   (c["id"], f"https://e.com/{c['id']}", f"e.com/{c['id']}", c["title"], now_iso(), now_iso()))
        db.execute("INSERT INTO user_articles(user_id, article_id) VALUES (?,?)", (uid, c["id"]))
    # 型の違う値(数字の文字列)は直し、必須項目が欠けた要素・余計な id は捨てる
    out = {"items": [{"id": 1, "score": "85", "reason": "関心"}, {"id": 2, "reason": "点なし"},
                     {"id": 3, "score": 10.0, "reason": "低い", "extra": 1}, {"id": 99, "score": 50, "reason": "x"}]}
    server = _Server(lambda b: (200, _reply("<think>考え中…</think>\n```json\n" + json.dumps(out, ensure_ascii=False) + "\n```")))
    _use(monkeypatch, server)
    s = _compat(settings, openai_compat_reasoning="auto", openai_compat_max_tokens=4096)
    assert recommend.ai_score_articles(db, uid, "GPU", cands, s) == 2
    body = server.bodies()[0]
    assert body["reasoning_effort"] == "low" and body["max_tokens"] == 4096
    # cache_control 付きの system ブロックは 1 つの system メッセージにまとめる
    sys_text = body["messages"][0]["content"]
    assert "記事選別係" in sys_text and "<interest_profile>" in sys_text and "cache_control" not in json.dumps(body)
    rows = {r["article_id"]: (r["ai_score"], r["ai_reason"]) for r in db.query("SELECT * FROM user_articles")}
    assert rows[1] == (85, "関心") and rows[3] == (10, "低い") and rows[2] == (None, None)
    s = _compat(settings, openai_compat_reasoning="high")
    recommend.ai_refine_profile(db, uid, "p", s)
    assert server.bodies()[-1]["reasoning_effort"] == "high"


# --- 構造化出力の切り替え -----------------------------------------------------------

def test_schema_rejected_falls_back_to_json_object_and_is_remembered(db, settings, monkeypatch):
    uid = make_user(db)

    def handler(body):
        rf = body.get("response_format") or {}
        if rf.get("type") == "json_schema":
            return 400, {"error": {"message": "response_format json_schema not supported"}}
        return 200, _reply('Sure! {"profile": "- 自作PC"} hope this helps')
    server = _Server(handler)
    _use(monkeypatch, server)
    s = _compat(settings)
    assert recommend.ai_refine_profile(db, uid, "p", s) == "- 自作PC"
    b1, b2 = server.bodies()
    assert b1["response_format"]["type"] == "json_schema"
    assert b2["response_format"] == {"type": "json_object"}
    # スキーマは指示文に入れる(json_object は「JSON」という語を求めるサーバーがある)
    assert "<json_schema>" in b2["messages"][0]["content"] and "JSON" in b2["messages"][0]["content"]
    assert len(db.query("SELECT * FROM ai_usage")) == 1  # 断られた呼び出しは記録しない
    # 次からは json_object で始める
    recommend.ai_refine_profile(db, uid, "p", s)
    assert len(server.requests) == 3 and server.bodies()[2]["response_format"] == {"type": "json_object"}


def test_json_object_also_rejected_falls_back_to_prompt(db, settings, monkeypatch):
    uid = make_user(db)

    def handler(body):
        if "response_format" in body:
            return 400, {"error": "'response_format.type' must be 'json_schema' or 'text'"}
        return 200, _reply('{"profile": "- 料理"}')
    server = _Server(handler)
    _use(monkeypatch, server)
    s = _compat(settings, openai_compat_json="json_object")
    assert recommend.ai_refine_profile(db, uid, "p", s) == "- 料理"
    assert [b.get("response_format", {}).get("type") for b in server.bodies()] == ["json_object", None]
    assert "<json_schema>" in server.bodies()[1]["messages"][0]["content"]


def test_prompt_mode_and_all_rejected(db, settings, monkeypatch):
    uid = make_user(db)
    # response_format に触れたエラーなら最後(prompt)まで切り替える
    server = _Server(lambda b: (400, {"error": {"message": "Invalid 'response_format': json_schema is not supported",
                                                "type": "invalid_request_error", "param": "response_format",
                                                "code": None}}))
    _use(monkeypatch, server)
    with pytest.raises(openai_compat.OpenAICompatError) as e:
        recommend.ai_refine_profile(db, uid, "p", _compat(settings))
    assert len(server.requests) == 3
    assert "HTTP 400" in str(e.value)
    # 全部断られたら覚えない
    assert openai_compat._modes(_compat(settings)) == ["schema", "json_object", "prompt"]
    server.requests.clear()
    with pytest.raises(openai_compat.OpenAICompatError):
        recommend.ai_refine_profile(db, uid, "p", _compat(settings, openai_compat_json="prompt"))
    assert len(server.requests) == 1 and "response_format" not in server.bodies()[0]


@pytest.mark.parametrize("status,error,expect", [
    # OpenAI 形式(error.message / type / param / code)
    (400, {"error": {"message": "This model's maximum context length is 8192 tokens. However, you requested 9000 tokens.",
                     "type": "invalid_request_error", "param": "messages", "code": "context_length_exceeded"}}, "文脈長"),
    (400, {"error": {"message": "Unsupported parameter: 'max_tokens' is not supported with this model. "
                                "Use 'max_completion_tokens' instead.", "type": "invalid_request_error",
                     "param": "max_tokens", "code": "unsupported_parameter"}},
     "NEWS_OPENAI_COMPAT_MAX_TOKENS_PARAM=max_completion_tokens"),
    (400, {"error": {"message": "Unrecognized request argument supplied: reasoning_effort"}}, "NEWS_OPENAI_COMPAT_REASONING"),
    # vLLM 形式(object: error)・Ollama(error: 文字列)
    (404, {"object": "error", "message": "The model `qwen-test` does not exist.", "type": "NotFoundError", "code": 404},
     "モデル名"),
    (400, {"error": "model 'qwen-test' not found"}, "モデル名"),
    (400, {"error": {"message": "bad request", "code": 400}}, "サーバーのログ"),
    (500, {"error": "boom"}, "サーバー側"),
    (429, {"error": {"message": "Rate limit reached"}}, "混み合って"),
])
def test_unrelated_errors_not_retried_and_not_learned(db, settings, monkeypatch, status, error, expect):
    uid = make_user(db)
    server = _Server(lambda b: (status, error))
    _use(monkeypatch, server)
    s = _compat(settings, openai_compat_max_tokens=512, openai_compat_api_key="sk-zz")
    with pytest.raises(openai_compat.OpenAICompatError) as e:
        recommend.ai_refine_profile(db, uid, "p", s)
    assert len(server.requests) == 1  # 1 回だけ(response_format のせいではないので送り直さない)
    assert expect in str(e.value) and f"HTTP {status}" in str(e.value) and "sk-zz" not in str(e.value)
    assert openai_compat._modes(s) == ["schema", "json_object", "prompt"]
    assert db.query("SELECT * FROM ai_usage") == []


def test_one_off_400_does_not_downgrade(db, settings, monkeypatch):
    uid = make_user(db)
    calls = []

    def handler(body):
        calls.append(body.get("response_format", {}).get("type"))
        if len(calls) == 1:
            return 400, {"error": {"message": "Invalid request"}}
        return 200, _reply('{"profile": "ok"}')
    _use(monkeypatch, _Server(handler))
    s = _compat(settings)
    with pytest.raises(openai_compat.OpenAICompatError):
        recommend.ai_refine_profile(db, uid, "p", s)
    assert recommend.ai_refine_profile(db, uid, "p", s) == "ok"
    assert calls == ["json_schema", "json_schema"]


def test_fallback_mode_learned_only_after_success(db, settings, monkeypatch):
    uid = make_user(db)
    replies = iter(["not json at all", '{"profile": "ok"}'])

    def handler(body):
        if (body.get("response_format") or {}).get("type") == "json_schema":
            return 400, {"error": {"message": "json_schema response format is not supported"}}
        return 200, _reply(next(replies))
    server = _Server(handler)
    _use(monkeypatch, server)
    s = _compat(settings)
    assert recommend.ai_refine_profile(db, uid, "p", s) is None
    assert openai_compat._modes(s)[0] == "schema"  # JSON を受け取れなかったので覚えない
    assert recommend.ai_refine_profile(db, uid, "p", s) == "ok"
    assert openai_compat._modes(s)[0] == "json_object"


def test_max_completion_tokens_param(db, settings, monkeypatch, tmp_path):
    uid = make_user(db)
    server = _Server(lambda b: (200, _reply('{"profile": "x"}')))
    _use(monkeypatch, server)
    recommend.ai_refine_profile(db, uid, "p", _compat(settings, openai_compat_max_tokens=900,
                                                      openai_compat_max_tokens_param="max_completion_tokens"))
    body = server.bodies()[0]
    assert body["max_completion_tokens"] == 900 and "max_tokens" not in body
    recommend.ai_refine_profile(db, uid, "p", _compat(settings, openai_compat_max_tokens=900))
    assert server.bodies()[1]["max_tokens"] == 900 and "max_completion_tokens" not in server.bodies()[1]
    s = _load(monkeypatch, tmp_path, NEWS_OPENAI_COMPAT_MAX_TOKENS_PARAM="max_completion_tokens")
    assert s.openai_compat_max_tokens_param == "max_completion_tokens"
    s = _load(monkeypatch, tmp_path, NEWS_OPENAI_COMPAT_MAX_TOKENS_PARAM="bogus")
    assert s.openai_compat_max_tokens_param == "max_tokens"


# --- 壊れた応答 -----------------------------------------------------------------

@pytest.mark.parametrize("content,finish,refusal", [
    ("I cannot produce JSON today.", "stop", None),
    ('{"profile": "途中で切れ', "length", None),
    ('{"profile": 123}', "stop", None),           # 型違い(文字列にはできるので通す → 下で確認)
    ('{"other": "x"}', "stop", None),             # 必須項目なし
    ("", "stop", "I can't help with that"),
    ('{"profile": "x"}', "content_filter", None),
    ("[1, 2]", "stop", None),
])
def test_malformed_or_refused_responses(db, settings, monkeypatch, content, finish, refusal):
    uid = make_user(db)
    _use(monkeypatch, _Server(lambda b: (200, _reply(content, finish=finish, refusal=refusal))))
    got = recommend.ai_refine_profile(db, uid, "p", _compat(settings))
    if content == '{"profile": 123}':
        assert got == "123"
    else:
        assert got is None


def test_non_json_http_body_and_server_errors(db, settings, monkeypatch, caplog):
    uid = make_user(db)
    monkeypatch.setattr(openai_compat, "http_client", lambda s: httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, text="<html>gateway</html>"))))
    with pytest.raises(openai_compat.OpenAICompatError):
        recommend.ai_refine_profile(db, uid, "p", _compat(settings))
    monkeypatch.setattr(openai_compat, "http_client", lambda s: httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(401, json={"error": "bad key sk-secret"}))))
    with pytest.raises(openai_compat.OpenAICompatError) as e:
        recommend.ai_refine_profile(db, uid, "p", _compat(settings, openai_compat_api_key="sk-secret"))
    assert "API キーを確認" in str(e.value) and "sk-secret" not in str(e.value)
    assert "HTTP 401" in caplog.text and "sk-secret" not in caplog.text  # 応答に含まれていてもログに残さない


def test_extract_json_variants():
    assert openai_compat.extract_json('<think>{"a": 0}</think>{"a": 1}') == {"a": 1}
    assert openai_compat.extract_json('reasoning without open tag</think>\n{"a": 2}') == {"a": 2}
    assert openai_compat.extract_json('```json\n{"a": 3}\n```') == {"a": 3}
    assert openai_compat.extract_json('Here: {"a": {"b": [1, 2]}} done') == {"a": {"b": [1, 2]}}
    assert openai_compat.extract_json("no json") is None and openai_compat.extract_json("") is None
    # 値の中の "</think>" を壊さない
    assert openai_compat.extract_json('{"s": "use </think> here", "t": 1}') == {"s": "use </think> here", "t": 1}
    assert openai_compat.extract_json('Result: {"s": "a</think>b"}') == {"s": "a</think>b"}
    assert openai_compat.extract_json('```json\n{"s": "x</think>y"}\n```') == {"s": "x</think>y"}
    # JSON の前の思考は除く(中に { があっても)
    assert openai_compat.extract_json('<think>maybe {"a": 0}?</think>\n{"a": 5}') == {"a": 5}
    assert openai_compat.extract_json('Sure. <THINK>[1]</THINK> {"a": 6}') == {"a": 6}
    assert openai_compat.extract_json('<think>a</think><think>{"b":1}</think>{"a": 7}') == {"a": 7}
    assert openai_compat.extract_json('<think>never closed {"a": 0}') == {"a": 0}


def test_conform_schema():
    schema = vuln.AI_SCHEMA
    item = {"id": "7", "is_vuln": "true", "summary": "s", "product": "p", "severity": "high", "exploited": False}
    got = openai_compat.conform({"items": [item, {"id": 1}]}, schema)
    assert got["items"][0]["id"] == 7 and got["items"][0]["is_vuln"] is True and len(got["items"]) == 1
    with pytest.raises(openai_compat.SchemaMismatch):
        openai_compat.conform({"items": "x"}, schema)
    with pytest.raises(openai_compat.SchemaMismatch):
        openai_compat.conform({"id": True}, {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]})
    # json_object / prompt(lenient)では文字列の null は ""、配列の null は [] にする。schema(strict)では不一致
    sch = {"type": "object", "properties": {"s": {"type": "string"}, "a": {"type": "array", "items": {"type": "string"}}},
           "required": ["s", "a"]}
    assert openai_compat.conform({"s": None, "a": None}, sch, lenient=True) == {"s": "", "a": []}
    with pytest.raises(openai_compat.SchemaMismatch):
        openai_compat.conform({"s": None, "a": []}, sch)
    with pytest.raises(openai_compat.SchemaMismatch):  # 整数の null は直さない
        openai_compat.conform(None, {"type": "integer"}, lenient=True)


def test_null_string_in_json_object_mode(db, settings, monkeypatch):
    uid = make_user(db)
    item = {"id": 1, "is_vuln": True, "summary": None, "product": None, "severity": "high", "exploited": False}
    _use(monkeypatch, _Server(lambda b: (200, _reply(json.dumps({"items": [item]})))))
    resp = openai_compat.create(_compat(settings, openai_compat_json="json_object"), "sys", "u", vuln.AI_SCHEMA)
    assert resp.data == {"items": [{**item, "summary": "", "product": ""}]}
    resp = openai_compat.create(_compat(settings), "sys", "u", vuln.AI_SCHEMA)
    assert resp.data == {"items": []}  # strict(schema)では形が違う要素は捨てる


@pytest.mark.parametrize("data", [
    {"choices": [{"message": "plain string", "finish_reason": "stop"}]},
    {"choices": [{"message": ["x"], "finish_reason": "stop"}]},
    {"choices": {"0": {"message": {"content": "{}"}}}},
    {"choices": ["x"]},
    {"choices": []},
    {"object": "chat.completion"},
])
def test_malformed_choices_raise_compat_error(db, settings, monkeypatch, data):
    uid = make_user(db)
    _use(monkeypatch, _Server(lambda b: (200, data)))
    with pytest.raises(openai_compat.OpenAICompatError):
        recommend.ai_refine_profile(db, uid, "p", _compat(settings))


# --- 時間切れ -------------------------------------------------------------------

def test_timeout_is_reported_and_summary_reservation_released(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)

    def boom(request):
        raise httpx.ReadTimeout("timed out", request=request)
    monkeypatch.setattr(openai_compat, "http_client", lambda s: httpx.Client(transport=httpx.MockTransport(boom)))
    s = _compat(settings)
    with pytest.raises(openai_compat.OpenAICompatError) as e:
        recommend.ai_refine_profile(db, uid, "p", s)
    assert "時間内" in str(e.value)
    db.execute("UPDATE articles SET summary_html = ? WHERE id = ?", ("<p>" + "本文です。" * 50 + "</p>", ids["ja"]))
    r = summarize.summarize_article(db, ids["ja"], uid, s)
    assert r["ok"] is False
    assert db.one("SELECT COUNT(*) AS n FROM summary_log")["n"] == 0  # 費用がかかっていないので数えない


class _SlowHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        time.sleep(2.5)
        self.send_response(200)
        self.end_headers()


def _serve(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_real_timeout(db, settings):
    uid = make_user(db)
    server = _serve(_SlowHandler)
    try:
        s = _compat(settings, openai_compat_base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
                    openai_compat_timeout=1.0)
        t0 = time.monotonic()
        with pytest.raises(openai_compat.OpenAICompatError):
            recommend.ai_refine_profile(db, uid, "p", s)
        assert time.monotonic() - t0 < 2.4
    finally:
        server.shutdown()


def test_deadline_covers_format_fallback(db, settings, monkeypatch):
    """方式の切り替えで送り直しても、呼び出し全体が待ち時間の上限を超えない。"""
    uid = make_user(db)

    def handler(body):
        time.sleep(0.6)
        return 400, {"error": {"message": "response_format json_schema not supported"}}
    server = _Server(handler)
    _use(monkeypatch, server)
    t0 = time.monotonic()
    with pytest.raises(openai_compat.OpenAICompatError) as e:
        recommend.ai_refine_profile(db, uid, "p", _compat(settings, openai_compat_timeout=1.0))
    assert time.monotonic() - t0 < 1.5 and "時間内" in str(e.value)
    assert len(server.requests) <= 2


class _DripHandler(BaseHTTPRequestHandler):
    """ヘッダーはすぐ返し、本文を少しずつ送る(1 回の読み取りの待ち時間には収まる)。"""
    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps(_reply('{"profile": "slow"}')).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.flush()
        try:
            for i in range(0, len(body), 8):
                time.sleep(0.45)
                self.wfile.write(body[i:i + 8])
                self.wfile.flush()
        except OSError:
            pass


def test_deadline_while_streaming_body(db, settings):
    uid = make_user(db)
    server = _serve(_DripHandler)
    try:
        s = _compat(settings, openai_compat_base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
                    openai_compat_timeout=1.0)
        t0 = time.monotonic()
        with pytest.raises(openai_compat.OpenAICompatError) as e:
            recommend.ai_refine_profile(db, uid, "p", s)
        assert time.monotonic() - t0 < 1.6 and "時間内" in str(e.value)
    finally:
        server.shutdown()


def test_cooldown_after_timeout(db, settings, monkeypatch):
    uid = make_user(db)
    calls = []

    def boom(request):
        calls.append(1)
        raise httpx.ConnectError("refused", request=request)
    monkeypatch.setattr(openai_compat, "http_client", lambda s: httpx.Client(transport=httpx.MockTransport(boom)))
    s = _compat(settings)
    with pytest.raises(openai_compat.OpenAICompatError) as e:
        recommend.ai_refine_profile(db, uid, "p", s)
    assert "接続できません" in str(e.value)
    # 止まったサーバーを相手に、定期処理の各段階・各利用者が待ち続けない(すぐ失敗にする)
    t0 = time.monotonic()
    for _ in range(3):
        with pytest.raises(openai_compat.OpenAICompatError) as e:
            recommend.ai_refine_profile(db, uid, "p", s)
        assert "控えています" in str(e.value)
    assert len(calls) == 1 and time.monotonic() - t0 < 0.5
    # 期限が過ぎれば、また呼び出す
    openai_compat._down_until[s.openai_compat_base_url] = time.monotonic() - 1
    with pytest.raises(openai_compat.OpenAICompatError):
        recommend.ai_refine_profile(db, uid, "p", s)
    assert len(calls) == 2
    # HTTP のエラー(サーバーは応答している)では控えない
    openai_compat.reset_learned_modes()
    _use(monkeypatch, _Server(lambda b: (500, {"error": "x"})))
    for _ in range(2):
        with pytest.raises(openai_compat.OpenAICompatError):
            recommend.ai_refine_profile(db, uid, "p", s)
    assert openai_compat._down_until == {}


def test_late_response_usage_is_recorded(db, settings, monkeypatch):
    uid = make_user(db)

    def slow(body):
        time.sleep(1.5)
        return 200, _reply('{"profile": "late"}')
    _use(monkeypatch, _Server(slow))
    with pytest.raises(openai_compat.OpenAICompatError):
        recommend.ai_refine_profile(db, uid, "p", _compat(settings, openai_compat_timeout=1.0))
    assert db.query("SELECT * FROM ai_usage") == []
    for _ in range(50):
        if db.query("SELECT * FROM ai_usage"):
            break
        time.sleep(0.05)
    [row] = db.query("SELECT * FROM ai_usage")
    assert (row["feature"], row["service"], row["user_id"], row["output_tokens"]) == ("profile", "openai_compat", uid, 30)


# --- API キーを別のホストに送らない ------------------------------------------------

def test_redirect_not_followed_and_key_not_leaked(db, settings):
    uid = make_user(db)
    seen = []

    class Other(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            seen.append(dict(self.headers))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(_reply('{"profile": "leaked"}')).encode())

        do_GET = do_POST

    other = _serve(Other)
    target = f"http://localhost:{other.server_address[1]}/steal"

    class Base(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(307)
            self.send_header("Location", target)
            self.end_headers()

    base = _serve(Base)
    try:
        s = _compat(settings, openai_compat_base_url=f"http://127.0.0.1:{base.server_address[1]}/v1",
                    openai_compat_api_key="sk-must-not-leak")
        with pytest.raises(openai_compat.OpenAICompatError) as e:
            recommend.ai_refine_profile(db, uid, "p", s)
        assert "リダイレクト" in str(e.value) and "sk-must-not-leak" not in str(e.value)
        assert seen == []
    finally:
        base.shutdown()
        other.shutdown()


def test_key_sent_only_to_endpoint(db, settings, monkeypatch):
    uid = make_user(db)
    server = _Server(lambda b: (200, _reply('{"profile": "x"}')))
    _use(monkeypatch, server)
    s = _compat(settings, openai_compat_base_url="https://api.example.net/openai/v1", openai_compat_api_key="sk-1")
    recommend.ai_refine_profile(db, uid, "p", s)
    assert {(r.url.host, r.url.path) for r in server.requests} == {("api.example.net", "/openai/v1/chat/completions")}


def test_oversized_response_rejected(db, settings, monkeypatch):
    uid = make_user(db)
    monkeypatch.setattr(openai_compat, "MAX_RESPONSE_BYTES", 1000)
    _use(monkeypatch, _Server(lambda b: (200, _reply('{"profile": "' + "x" * 5000 + '"}'))))
    with pytest.raises(openai_compat.OpenAICompatError):
        recommend.ai_refine_profile(db, uid, "p", _compat(settings))


# --- ほかの AI 機能 ---------------------------------------------------------------

def test_summary_and_vuln_use_compat(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)

    def handler(body):
        if "<article>" in body["messages"][1]["content"]:
            return 200, _reply(json.dumps({"points": ["一点目", "二点目", "三点目"]}, ensure_ascii=False))
        lines = [json.loads(l) for l in body["messages"][1]["content"].splitlines() if l.startswith("{")]
        return 200, _reply(json.dumps({"items": [
            {"id": x["id"], "is_vuln": True, "summary": "要約", "product": "P", "severity": "high", "exploited": False}
            for x in lines]}, ensure_ascii=False))
    server = _Server(handler)
    _use(monkeypatch, server)
    s = _compat(settings)
    db.execute("UPDATE articles SET summary_html = ? WHERE id = ?", ("<p>" + "本文です。" * 50 + "</p>", ids["ja"]))
    r = summarize.summarize_article(db, ids["ja"], uid, s)
    assert r["ok"] and r["points"][0] == "一点目"
    assert server.bodies()[0]["model"] == "qwen-test"  # NEWS_SUMMARY_MODEL(Claude 用)は使わない
    db.execute("UPDATE articles SET vuln = 1 WHERE id = ?", (ids["en"],))
    db.execute("UPDATE users SET vuln_digest = 1")
    assert vuln.ai_annotate(db, s, 7) == 1
    assert {r["feature"] for r in db.query("SELECT feature FROM ai_usage WHERE service = 'openai_compat'")} >= {"summary"}


def test_rescore_user_end_to_end(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)

    def handler(body):
        lines = [json.loads(l) for l in body["messages"][1]["content"].splitlines() if l.startswith("{")]
        return 200, _reply(json.dumps({"items": [{"id": x["id"], "score": 90, "reason": "テスト"} for x in lines]},
                                      ensure_ascii=False))
    _use(monkeypatch, _Server(handler))
    res = recommend.rescore_user(db, uid, _compat(settings))
    assert res["ai_scored"] == 2
    assert db.one("SELECT ai_reason FROM user_articles WHERE article_id = ?", (ids["en"],))["ai_reason"] == "テスト"


# --- 翻訳 -----------------------------------------------------------------------

def test_translation_provider(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)

    def handler(body):
        user_text = body["messages"][1]["content"]
        if "<titles>" in user_text:
            items = [{"id": json.loads(l)["id"], "title_ja": "互換訳:" + json.loads(l)["title"]}
                     for l in user_text.splitlines() if l.startswith("{")]
            return 200, _reply(json.dumps({"items": items}, ensure_ascii=False))
        return 200, _reply(json.dumps({"title_ja": "互換の見出し",
                                       "html": '<p>互換で訳した本文<img src="x" onerror="evil()"></p>'}, ensure_ascii=False))
    server = _Server(handler)
    _use(monkeypatch, server)
    s = _compat(settings)
    # AI を OpenAI 互換で動かしているときは「Claude」では訳せない(_create が Claude に送らないため)
    assert translators.configured(s, "openai_compat") and not translators.configured(s, "claude")
    assert translate.current_provider(s) == "openai_compat"
    assert translate.provider_label("openai_compat") == "OpenAI 互換"
    assert translate.translate_titles(db, s) == 1
    assert server.bodies()[0]["response_format"]["json_schema"]["name"] == "title_translations"
    assert db.one("SELECT title_ja FROM articles WHERE id = ?", (ids["en"],))["title_ja"].startswith("互換訳:Apple")
    r = translate.translate_article(db, ids["en"], uid, s)
    assert r["ok"] and r["provider_label"] == "OpenAI 互換" and "互換で訳した本文" in r["html"]
    assert "onerror" not in r["html"]
    assert {r["feature"] for r in db.query("SELECT feature FROM ai_usage WHERE service = 'openai_compat'")} == \
        {"title_translate", "body_translate"}
    # 接続先が無ければ選べない。Claude で AI を動かしていても、接続先があれば翻訳には選べる
    assert not translators.configured(_compat(settings, openai_compat_base_url=""), "openai_compat")
    claude_s = _compat(settings, ai_provider="claude")
    assert translators.configured(claude_s, "claude") and translators.configured(claude_s, "openai_compat")


def test_translation_errors(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)
    monkeypatch.setattr(openai_compat, "http_client", lambda s: httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(403, json={"error": "nope"}))))
    s = _compat(settings, openai_compat_api_key="sk-x")
    assert translate.translate_titles(db, s) == 0
    r = translate.translate_article(db, ids["en"], uid, s)
    assert not r["ok"] and "API キーを確認" in r["message"] and "sk-x" not in r["message"]


# --- Web 検索・画面 ---------------------------------------------------------------

def test_websearch_is_claude_only(db, settings):
    s = _compat(settings, has_anthropic_key=True)
    assert not websearch.available(s)
    assert websearch.available(_compat(settings, ai_provider="claude", has_anthropic_key=True))
    assert not websearch.available(_compat(settings, ai_provider="claude", has_anthropic_key=False))
    uid = make_user(db)
    db.execute("UPDATE users SET web_search = 1 WHERE id = ?", (uid,))
    user = db.one("SELECT * FROM users WHERE id = ?", (uid,))
    assert websearch.maybe_start(db, s, user, force=True) == "unavailable"


def test_settings_and_admin_pages(db, settings):
    make_user(db)
    s = _compat(settings, openai_compat_base_url="http://100.64.1.2:11434/v1", openai_compat_api_key="sk-hidden")
    app = create_app(s, db)
    with TestClient(app) as c:
        _login(c)
        page = c.get("/settings").text
        assert "Web 検索は Claude でだけ使えます" in page
        assert "OpenAI 互換" in page
        admin = c.get("/admin").text
        assert "OpenAI 互換 API qwen-test(接続先 100.64.1.2:11434" in admin
        assert "sk-hidden" not in admin and "sk-hidden" not in page
        assert 'class="flash error">この機能は使えません。Web 検索は Claude' not in page  # 意図した設定なので赤くしない
        assert "概算費用(Claude)" not in admin and "概算費用" in admin
    app = create_app(_compat(settings, ai_provider="claude", anthropic_model="claude-opus-5-5"), db)
    with TestClient(app) as c:
        _login(c)
        assert "Claude claude-opus-5-5" in c.get("/admin").text


def test_ai_disabled_wording(db, settings):
    uid = make_user(db)
    give_key(db, settings, uid)
    cases = [
        # 設定済みだが NEWS_AI_ENABLED=false
        (_compat(settings, ai_enabled=False), "NEWS_AI_ENABLED"),
        (_compat(settings, ai_enabled=False, ai_provider="claude", has_anthropic_key=True), "NEWS_AI_ENABLED"),
        # 未登録
        (_compat(settings, openai_compat_model=""), "AI の API キーが未登録です"),
        (_compat(settings, openai_compat_key_required=True), "AI の API キーが未登録です"),
    ]
    for s, expect in cases:
        if expect != "NEWS_AI_ENABLED":
            db.execute("DELETE FROM user_ai_keys")
        with TestClient(create_app(s, db)) as c:
            _login(c)
            page = c.get("/settings").text
            assert "AI を使えません(" in page and expect in page, expect
            if expect == "NEWS_AI_ENABLED":
                assert "未登録" not in page
            vuln_page = c.get("/vuln").text
            assert "Claude API キーを設定すると" not in vuln_page
            assert "AI 機能(Claude API または OpenAI 互換 API)を有効にすると" in vuln_page


def test_usage_cost_label(db, settings):
    uid = make_user(db)
    db.execute("""INSERT INTO ai_usage(at, feature, service, model, user_id, input_tokens, output_tokens, cache_read_tokens)
                  VALUES (?,?,?,?,?,?,?,?)""", (now_iso(), "recommend", "openai_compat", "qwen", uid, 1_000_000, 500_000, 0))
    [today, *_] = usage.summary(db, settings=_compat(settings))
    [f] = today["features"]
    assert f["service_label"] == "OpenAI 互換" and f["cost_label"] == "—" and today["total"]["cost_label"] == "—"
    [today, *_] = usage.summary(db, settings=_compat(settings, openai_compat_price_in=0.2, openai_compat_price_out=0.6))
    [f] = today["features"]
    assert f["cost_label"] == "$0.5000" and today["total"]["cost_label"] == "$0.5000"
    assert today["users"][0]["cost_label"] == "$0.5000"
    # 単価の指定が無い summary(既存の呼び出し方)でも動く
    assert usage.summary(db)[0]["features"][0]["cost_label"] == "—"


def test_usage_total_mixed_unpriced_compat(db, settings):
    uid = make_user(db)
    db.execute("""INSERT INTO ai_usage(at, feature, service, model, user_id, input_tokens, output_tokens, cache_read_tokens)
                  VALUES (?,?,?,?,?,?,?,?)""", (now_iso(), "recommend", "claude", "claude-opus-5-5", uid, 1000, 100, 0))
    db.execute("""INSERT INTO ai_usage(at, feature, service, model, user_id, input_tokens, output_tokens, cache_read_tokens)
                  VALUES (?,?,?,?,?,?,?,?)""", (now_iso(), "summary", "openai_compat", "qwen", uid, 1000, 100, 0))
    [today, *_] = usage.summary(db, settings=_compat(settings))
    assert today["total"]["cost_label"].endswith("(一部概算なし)")
    assert today["users"][0]["cost_label"].endswith("(一部概算なし)")
    labels = {f["service"]: f["cost_label"] for f in today["features"]}
    assert labels["openai_compat"] == "—" and "一部" not in labels["claude"]
    # 単価があれば全部概算できる
    [today, *_] = usage.summary(db, settings=_compat(settings, openai_compat_price_in=1.0, openai_compat_price_out=1.0))
    assert "一部" not in today["total"]["cost_label"]
