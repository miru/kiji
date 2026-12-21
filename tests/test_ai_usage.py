"""AI の利用量の記録と集計(外部 API はすべて偽物に差し替える)。"""
import dataclasses
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi.testclient import TestClient

from newsreader import recommend, translate, usage, websearch
from newsreader.app import create_app

from .conftest import make_user
from .test_flow import _foreign_setup, _login
from .test_translators import _keys, _Recorder, _use


def _claude_resp(text, usage_obj=None, model="claude-opus-5-5", stop="end_turn"):
    r = SimpleNamespace(stop_reason=stop, content=[SimpleNamespace(type="text", text=text)], model=model)
    if usage_obj is not None:
        r.usage = usage_obj
    return r


def _u(inp=100, out=20, read=0, write=0, write_1h=0, searches=None):
    return SimpleNamespace(
        input_tokens=inp, output_tokens=out, cache_read_input_tokens=read, cache_creation_input_tokens=write,
        cache_creation=SimpleNamespace(ephemeral_5m_input_tokens=write - write_1h, ephemeral_1h_input_tokens=write_1h),
        server_tool_use=SimpleNamespace(web_search_requests=searches) if searches is not None else None,
    )


class _Fake:
    def __init__(self, resp):
        self.resp = resp
        self.calls = []
        self.messages = self
        self.beta = SimpleNamespace(messages=self)

    def create(self, **kw):
        self.calls.append(kw)
        return self.resp


def _rows(db):
    return db.query("SELECT * FROM ai_usage ORDER BY id")


def _ai(settings, **kw):
    return dataclasses.replace(settings, **{"ai_enabled": True, "anthropic_model": "claude-opus-5-5", **kw})


def test_claude_call_is_recorded_with_tokens(db, settings):
    uid = make_user(db)
    fake = _Fake(_claude_resp(json.dumps({"profile": "- GPU"}), _u(1200, 300, read=5000, write=800),
                              model="claude-opus-5-5"))
    assert recommend.ai_refine_profile(db, uid, "x", _ai(settings), client=fake) == "- GPU"
    [r] = _rows(db)
    assert (r["feature"], r["service"], r["model"], r["user_id"]) == ("profile", "claude", "claude-opus-5-5", uid)
    assert (r["input_tokens"], r["output_tokens"], r["cache_read_tokens"], r["cache_write_tokens"]) == (1200, 300, 5000, 800)
    assert r["cache_write_1h_tokens"] == 0 and r["web_searches"] is None


def test_missing_usage_records_what_is_known(db, settings):
    uid = make_user(db)
    resp = _claude_resp(json.dumps({"profile": "- GPU"}))  # usage なし・応答のモデルなし
    resp.model = None
    recommend.ai_refine_profile(db, uid, "x", _ai(settings, anthropic_model="claude-sonnet-5-5"), client=_Fake(resp))
    [r] = _rows(db)
    assert r["model"] == "claude-sonnet-5-5"  # 応答に無ければ指定したモデル
    assert r["input_tokens"] is None and r["output_tokens"] is None


def test_record_failure_does_not_break_feature(db, settings):
    uid = make_user(db)
    db.execute("DROP TABLE ai_usage")
    fake = _Fake(_claude_resp(json.dumps({"profile": "- GPU"}), _u()))
    assert recommend.ai_refine_profile(db, uid, "x", _ai(settings), client=fake) == "- GPU"


def test_untracked_calls_are_not_recorded(db, settings):
    fake = _Fake(_claude_resp("{}", _u()))
    recommend._create(fake, _ai(settings), [], "x", {}, "low")
    assert _rows(db) == []


def test_machine_translation_chars_and_shared_titles(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)
    _use(monkeypatch, _Recorder())
    s = _keys(settings, deepl_api_key="k:fx")
    assert translate.translate_titles(db, s) == 1
    db.execute("UPDATE articles SET summary_html = '<p>Hello <b>world</b></p>' WHERE id = ?", (ids["en"],))
    assert translate.translate_article(db, ids["en"], uid, s)["ok"]
    rows = _rows(db)
    title = [r for r in rows if r["feature"] == "title_translate"]
    body = [r for r in rows if r["feature"] == "body_translate"]
    assert len(title) == 1 and title[0]["service"] == "deepl" and title[0]["user_id"] is None
    assert title[0]["chars"] == len("Apple announces new MacBook Pro with M6 chip")
    assert body and all(r["user_id"] == uid and r["service"] == "deepl" for r in body)
    assert sum(r["chars"] for r in body) == len("<p>Hello <b>world</b></p>") + len("Apple announces new MacBook Pro with M6 chip")


def test_openai_and_gemini_usage(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)

    class Rec(_Recorder):
        def __call__(self, request):
            resp = super().__call__(request)
            data = json.loads(resp.content)
            if request.url.host == "api.openai.com":
                data["usage"] = {"input_tokens": 50, "output_tokens": 7, "input_tokens_details": {"cached_tokens": 10}}
                data["model"] = "gpt-test-2026"
            else:
                data["usageMetadata"] = {"promptTokenCount": 40, "candidatesTokenCount": 5, "thoughtsTokenCount": 3,
                                         "cachedContentTokenCount": 15}
            import httpx
            return httpx.Response(200, json=data)

    _use(monkeypatch, Rec())
    assert translate.translate_titles(db, _keys(settings, openai_api_key="sk", openai_model="gpt-test")) == 1
    db.execute("UPDATE articles SET title_ja_at = NULL, title_ja = NULL")
    assert translate.translate_titles(db, _keys(settings, gemini_api_key="g", gemini_model="gemini-test")) == 1
    o, g = _rows(db)
    # input_tokens・promptTokenCount はキャッシュの分を含むので、引いて記録する(管理画面で二重に数えない)
    assert (o["service"], o["model"], o["input_tokens"], o["output_tokens"], o["cache_read_tokens"]) == \
        ("openai", "gpt-test-2026", 40, 7, 10)
    assert (g["service"], g["model"], g["input_tokens"], g["output_tokens"], g["cache_read_tokens"]) == \
        ("gemini", "gemini-test", 25, 8, 15)
    month = usage.summary(db)[2]
    assert month["total"]["input"] + month["total"]["cache_read"] == 50 + 40


def test_web_search_counts(db, settings):
    uid = make_user(db)
    done = SimpleNamespace(stop_reason="tool_use", model="claude-opus-5-5", usage=_u(3000, 400, searches=2),
                           content=[SimpleNamespace(type="tool_use", id="t", name="submit_picks", input={"picks": []})])
    s = _ai(settings, web_search_model="claude-opus-5-5")
    websearch.search(db, s, uid, 3, client=_Fake(done))
    [r] = _rows(db)
    assert (r["feature"], r["web_searches"], r["user_id"]) == ("web_search", 2, uid)


def test_cost_table():
    # Claude Opus 5.5: 入力 $4・出力 $20・キャッシュ書き込み(5 分)$5・(1 時間)$8・読み込み $0.20(100 万トークンあたり)
    c = usage.claude_cost("claude-opus-5-5", input_tokens=1_000_000, output_tokens=1_000_000, cache_read=1_000_000,
                          cache_write=2_000_000, cache_write_1h=1_000_000, web_searches=3)
    assert abs(c - (4 + 20 + 0.20 + 5 + 8 + 0.03)) < 1e-9
    assert usage.claude_cost("claude-opus-4-5-20251101", input_tokens=1_000_000) == 5  # 日付付きの ID
    assert usage.claude_cost("claude-haiku-5-5", input_tokens=1_000_000, long_prompt=True) == 0.5
    assert usage.claude_cost("claude-unknown-9", input_tokens=10) is None


def _insert(db, at, feature="summary", service="claude", model="claude-opus-5-5", user_id=None, **kw):
    cols = dict(input_tokens=None, output_tokens=None, cache_read_tokens=None, cache_write_tokens=None,
                cache_write_1h_tokens=None, web_searches=None, chars=None, **{})
    cols.update(kw)
    db.execute(
        f"INSERT INTO ai_usage(at, feature, service, model, user_id, {', '.join(cols)}) VALUES (?,?,?,?,?,{','.join('?' * len(cols))})",
        (at.isoformat(), feature, service, model, user_id, *cols.values()))


def test_summary_periods_by_jst_day_and_users(db):
    uid = make_user(db, "tanaka")
    # 日本時間 12/19 09:30 を「今」とする(UTC 12/19 00:30)
    now = datetime(2026, 12, 19, 0, 30, tzinfo=timezone.utc)
    _insert(db, now - timedelta(minutes=20), user_id=uid, input_tokens=1_000_000, output_tokens=0)   # 今日(JST 09:10)
    _insert(db, now - timedelta(hours=10), user_id=uid, input_tokens=1_000_000, output_tokens=0)     # 昨日(JST 12/18 23:30)
    _insert(db, now - timedelta(days=6, hours=9, minutes=31), feature="title_translate", service="deepl", model="",
            chars=500)                                                                              # JST 12/12 23:59 → 30 日のみ
    _insert(db, now - timedelta(days=3), feature="recommend", model="claude-x-unknown", input_tokens=10)
    _insert(db, now - timedelta(days=40), input_tokens=1)  # 期間外
    today, week, month = usage.summary(db, now=now)
    assert today["total"]["calls"] == 1 and today["total"]["cost_label"] == "$4.00"
    assert week["total"]["calls"] == 3
    assert month["total"]["calls"] == 4 and month["total"]["chars"] == 500
    rec = next(f for f in week["features"] if f["feature"] == "recommend")
    assert rec["cost_label"] == "概算なし"
    deepl = next(f for f in month["features"] if f["service"] == "deepl")
    assert deepl["cost_label"] == "—" and deepl["label"] == "見出しの翻訳"
    names = [u["name"] for u in week["users"]]
    assert names == ["tanaka", "(共通の処理)"]
    assert "一部概算なし" in week["total"]["cost_label"]


def test_purge(db):
    _insert(db, datetime.now(timezone.utc) - timedelta(days=usage.RETENTION_DAYS + 1), input_tokens=1)
    _insert(db, datetime.now(timezone.utc), input_tokens=1)
    usage.purge(db)
    assert len(_rows(db)) == 1


def test_admin_page_shows_usage_only_to_admin(db, settings):
    admin = make_user(db, "sato")
    make_user(db, "suzuki", admin=False)
    _insert(db, datetime.now(timezone.utc), feature="web_search", user_id=admin, input_tokens=2000, output_tokens=100,
            web_searches=3)
    client = TestClient(create_app(settings, db))
    _login(client)
    html = client.get("/admin").text
    assert "AI の利用量" in html and "Web 検索" in html and "請求額とは一致しません" in html
    assert "$0.0400" in html  # 2,000×$4 + 100×$20(100 万あたり)= $0.01 と、3 回×$0.01
    other = TestClient(create_app(settings, db))
    _login(other, "suzuki")
    assert other.get("/admin").status_code == 403


def test_cached_tokens_are_not_counted_twice():
    assert usage._without_cached(50, 10) == 40
    assert usage._without_cached(50, None) == 50 and usage._without_cached(None, 10) is None
    assert usage._without_cached(5, 10) == 0


def test_unknown_model_still_counts_web_search_cost(db):
    uid = make_user(db, "tanaka")
    now = datetime.now(timezone.utc)
    _insert(db, now, feature="web_search", model="claude-x-unknown", user_id=uid, input_tokens=5000, web_searches=3)
    today = usage.summary(db)[0]
    ws = next(f for f in today["features"] if f["feature"] == "web_search")
    # トークンの分は概算できないが、Web 検索の分($0.01 × 3)は示す
    assert ws["cost_label"] == "$0.0300(検索分のみ)"
    assert today["total"]["cost_label"] == "$0.0300(検索分のみ)"
    assert today["users"][0]["cost_label"] == "$0.0300(検索分のみ)"
    # 単価の分かるモデルと混ざるときは合計に含め、「一部概算なし」とする
    _insert(db, now, feature="summary", user_id=uid, input_tokens=1_000_000)
    today = usage.summary(db)[0]
    assert today["total"]["cost_label"] == "$4.03(一部概算なし)"
    # 検索もしていなければ従来どおり「概算なし」
    db.execute("DELETE FROM ai_usage")
    _insert(db, now, feature="recommend", model="claude-x-unknown", input_tokens=10)
    assert usage.summary(db)[0]["total"]["cost_label"] == "概算なし"


def test_admin_page_explains_estimate_limits(db, settings):
    make_user(db, "sato")
    client = TestClient(create_app(settings, db))
    _login(client)
    html = client.get("/admin").text
    assert "応答したモデルの単価" in html and "フォールバック" in html
    assert "検索分のみ" in html and "記録されない" in html
