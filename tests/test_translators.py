"""Claude 以外の翻訳サービス(DeepL・Google 翻訳・OpenAI・Gemini)と、翻訳エンジンの選択。

外部 API は呼ばず、httpx.MockTransport で各サービスの応答を模す。
"""
import dataclasses
import json
import re

import httpx
from fastapi.testclient import TestClient

from newsreader import aikeys, translate, translators
from newsreader.app import create_app

from .conftest import give_key, make_user
from .test_flow import _csrf, _foreign_setup, _login

LONG_BODY = "".join(f"<p>Paragraph {i} with <a href=\"https://example.com/{i}\">a link</a>.</p>" for i in range(400))


class _Recorder:
    """各サービスの応答を返し、受け取ったリクエストを記録する。"""

    def __init__(self, status: int = 200):
        self.requests: list[httpx.Request] = []
        self.status = status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"message": "error"})
        host, path = request.url.host, request.url.path
        body = json.loads(request.content)
        if "deepl.com" in host:
            texts = body["text"]
            return httpx.Response(200, json={"translations": [
                {"detected_source_language": "EN", "text": _ja(t, body.get("tag_handling") == "html")} for t in texts]})
        if host == "translation.googleapis.com":
            html = body["format"] == "html"
            return httpx.Response(200, json={"data": {"translations": [
                {"translatedText": _ja(t, html) if html else "訳:" + t.replace("'", "&#39;")} for t in body["q"]]}})
        if host == "api.openai.com":
            out = _llm_output(body["input"][1]["content"], body["text"]["format"]["name"])
            return httpx.Response(200, json={"status": "completed", "output": [
                {"type": "reasoning", "summary": []},
                {"type": "message", "role": "assistant",
                 "content": [{"type": "output_text", "text": json.dumps(out, ensure_ascii=False)}]}]})
        if host == "generativelanguage.googleapis.com":
            out = _llm_output(body["contents"][0]["parts"][0]["text"],
                              "title_translations" if "<titles>" in body["contents"][0]["parts"][0]["text"] else "")
            return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [
                {"text": json.dumps(out, ensure_ascii=False)}]}}]})
        raise AssertionError(f"unexpected request {host}{path}")


def _ja(text: str, html: bool) -> str:
    if html:
        # タグを保ったまま文章だけを訳したことにする(script などは後段で除かれる)
        return text.replace("Paragraph", "段落").replace("Hello", "こんにちは") + ("<script>x()</script>" if "Hello" in text else "")
    return "訳:" + text


def _llm_output(user_text: str, name: str) -> dict:
    if name == "title_translations":
        items = [{"id": json.loads(l)["id"], "title_ja": "AI訳:" + json.loads(l)["title"]}
                 for l in user_text.splitlines() if l.startswith("{")]
        return {"items": items}
    return {"title_ja": "AI訳の見出し", "html": '<p>AI が訳した本文<img src="x" onerror="evil()"></p>'}


def _use(monkeypatch, rec: _Recorder):
    monkeypatch.setattr(translators, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(rec)))


def _keys(settings, **kw):
    base = dict(ai_enabled=False, deepl_api_key="", google_translate_api_key="", openai_api_key="",
                gemini_api_key="", translate_provider="")
    return dataclasses.replace(settings, **{**base, **kw})


def test_provider_selection(db, settings):
    s = _keys(settings)
    assert translate.current_provider(s) is None
    s = _keys(settings, deepl_api_key="k:fx", gemini_api_key="g")
    assert translate.current_provider(s) == "deepl"  # キーのある最初のもの
    assert translate.current_provider(dataclasses.replace(s, translate_provider="gemini")) == "gemini"
    uid = make_user(db)
    give_key(db, settings, uid, "deepl", "deepl-key:fx")
    give_key(db, settings, uid, "gemini", "gemini-key")
    translate.set_provider(db, uid, "gemini")
    assert translate.current_provider(aikeys.for_user(db, settings, uid)) == "gemini"
    translate.set_provider(db, uid, "openai")  # キーがないものは選ばれない
    assert translate.current_provider(aikeys.for_user(db, settings, uid)) == "deepl"


def test_deepl_titles_and_body(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)
    rec = _Recorder()
    _use(monkeypatch, rec)
    s = _keys(settings, deepl_api_key="secret:fx")
    assert translate.translate_titles(db, s) == 1
    req = rec.requests[0]
    assert req.url.host == "api-free.deepl.com" and req.url.path == "/v2/translate"
    assert req.headers["Authorization"] == "DeepL-Auth-Key secret:fx"
    assert json.loads(req.content) == {"text": ["Apple announces new MacBook Pro with M6 chip"], "target_lang": "JA"}
    assert db.one("SELECT title_ja FROM articles WHERE id = ?", (ids["en"],))["title_ja"] == "訳:Apple announces new MacBook Pro with M6 chip"

    db.execute("UPDATE articles SET summary_html = '<p>Hello <b>world</b></p>' WHERE id = ?", (ids["en"],))
    r = translate.translate_article(db, ids["en"], uid, s)
    assert r["ok"] and r["provider_label"] == "DeepL"
    assert "こんにちは <b>world</b>" in r["html"] and "<script" not in r["html"]
    body_req = json.loads(rec.requests[1].content)
    assert body_req["tag_handling"] == "html"
    assert db.one("SELECT trans_provider FROM articles WHERE id = ?", (ids["en"],))["trans_provider"] == "deepl"
    # 有料版のキーは api.deepl.com へ
    rec.requests.clear()
    translators.mt_translate("deepl", _keys(settings, deepl_api_key="paid"), ["x"], False)
    assert rec.requests[0].url.host == "api.deepl.com"


def test_google_long_body_is_split(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)
    rec = _Recorder()
    _use(monkeypatch, rec)
    s = _keys(settings, google_translate_api_key="gkey")
    db.execute("UPDATE articles SET title = ?, summary_html = ? WHERE id = ?",
               ("Apple's new laptop", LONG_BODY, ids["en"]))
    r = translate.translate_article(db, ids["en"], uid, s)
    assert r["ok"] and r["provider_label"] == "Google 翻訳"
    assert r["title_ja"] == "訳:Apple's new laptop"  # 文字参照は戻す
    html_reqs = [json.loads(q.content) for q in rec.requests if json.loads(q.content)["format"] == "html"]
    segments = [seg for q in html_reqs for seg in q["q"]]
    assert len(segments) > 1 and all(len(seg.encode()) <= translate.MT_CHUNK_BYTES for seg in segments)
    # API キーはヘッダーで送り、URL(ログに出る)には付けない
    assert all(q.headers["x-goog-api-key"] == "gkey" and "gkey" not in str(q.url) for q in rec.requests)
    # 段落がすべて順に訳されている
    assert re.findall(r"段落 (\d+)", r["html"]) == [str(i) for i in range(400)]


def test_openai_and_gemini(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)
    rec = _Recorder()
    _use(monkeypatch, rec)
    s = _keys(settings, openai_api_key="sk-test", openai_model="gpt-test")
    assert translate.translate_titles(db, s) == 1
    req = rec.requests[0]
    sent = json.loads(req.content)
    assert req.url.path == "/v1/responses" and req.headers["Authorization"] == "Bearer sk-test"
    assert sent["model"] == "gpt-test" and sent["text"]["format"]["strict"] is True
    assert db.one("SELECT title_ja FROM articles WHERE id = ?", (ids["en"],))["title_ja"].startswith("AI訳:Apple")
    r = translate.translate_article(db, ids["en"], uid, s)
    assert r["ok"] and r["provider_label"] == "OpenAI" and "AI が訳した本文" in r["html"] and "onerror" not in r["html"]

    s = _keys(settings, gemini_api_key="gem", gemini_model="gemini-test")
    db.execute("UPDATE articles SET title_ja = NULL, title_ja_at = NULL, trans_html = NULL")
    assert translate.translate_titles(db, s) == 1
    req = rec.requests[-1]
    sent = json.loads(req.content)
    assert req.url.path == "/v1beta/models/gemini-test:generateContent" and req.headers["x-goog-api-key"] == "gem"
    assert "additionalProperties" not in json.dumps(sent["generationConfig"])
    r = translate.translate_article(db, ids["en"], uid, s)
    assert r["ok"] and r["provider_label"] == "Gemini"


def test_errors_are_reported(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)
    _use(monkeypatch, _Recorder(status=403))
    s = _keys(settings, deepl_api_key="bad")
    assert translate.translate_titles(db, s) == 0
    assert db.one("SELECT title_ja_at FROM articles WHERE id = ?", (ids["en"],))["title_ja_at"] is None  # 次回に再試行
    r = translate.translate_article(db, ids["en"], uid, s)
    assert not r["ok"] and "API キーを確認" in r["message"] and "bad" not in r["message"]
    _use(monkeypatch, _Recorder(status=456))
    assert "利用上限" in translate.translate_article(db, ids["en"], uid, s)["message"]


def test_settings_screen(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)
    taro = make_user(db, "taro", admin=False)
    _use(monkeypatch, _Recorder())
    s = settings
    for user_id in (uid, taro):
        give_key(db, s, user_id, "deepl", "deepl-key:fx")
        give_key(db, s, user_id, "google", "google-key")

    def engine(user_id):
        return translate.current_provider(aikeys.for_user(db, s, user_id))
    app = create_app(s, db)
    with TestClient(app) as c:
        _login(c)
        page = c.get("/settings").text
        assert 'name="translate_provider"' in page and "(使えません)" in page
        assert '<option value="deepl" selected' in page
        st = _csrf(c, "/settings")
        # 読み方のほかの設定(脆弱性まとめを含む)はそのまま保存される
        c.post("/settings/reading", data={"csrf": st, "scroll_read": "1", "translate_titles": "1",
                                          "vuln_digest": "1", "translate_provider": "google"})
        assert engine(uid) == "google"
        assert db.one("SELECT vuln_digest FROM users WHERE id = ?", (uid,))["vuln_digest"] == 1
        c.post("/settings/reading", data={"csrf": st, "translate_provider": "openai"})  # キーなしは無視
        assert engine(uid) == "google"
        page = c.get(f"/a/{ids['en']}").text
        assert "disabled" not in page.split("js-translate", 1)[1].split(">", 1)[0]
        token = _csrf(c)
        r = c.post(f"/api/articles/{ids['en']}/translate", headers={"X-CSRF-Token": token}).json()
        assert r["ok"] and r["provider_label"] == "Google 翻訳"
    with TestClient(app) as c:
        _login(c, "taro")
        page = c.get("/settings").text
        assert '<option value="deepl" selected' in page  # ほかの利用者が選んだエンジンの影響を受けない
        st = _csrf(c, "/settings")
        c.post("/settings/reading", data={"csrf": st, "translate_provider": "google"})  # 管理者でなくても自分の分を変えられる
        c.post("/settings/reading", data={"csrf": st, "translate_provider": "deepl"})
        assert engine(taro) == "deepl" and engine(uid) == "google"


def test_split_html_keeps_order():
    chunks = translators.split_html(LONG_BODY, 5000)
    assert len(chunks) > 1 and "".join(chunks) == LONG_BODY
    big = "<div>" + LONG_BODY + "</div>tail"
    chunks = translators.split_html(big, 5000)
    assert all(len(c.encode()) <= 5000 for c in chunks) and chunks[-1].endswith("tail")
