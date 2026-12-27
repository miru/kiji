"""利用者ごとの AI・翻訳の API キー(aikeys.py)の試験。

- 保存: 暗号化されていること、画面・ログ・例外・repr に出ないこと
- 分離: ある利用者のキーが、ほかの利用者の操作・購読のために使われないこと。サーバーの環境変数のキーも使われないこと
- 定期処理: 本人が購読している記事だけを、本人のキーと上限で処理すること
- 移行: 以前の版の全体のキーが、管理者のアカウントへ移ること
"""
import dataclasses
import logging
import os
import re
import shutil
import sqlite3
import stat
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from newsreader import (aikeys, openai_compat, pagefeed, recommend, summarize, translate, translators, twofa, usage,
                        vuln, websearch)
from newsreader.app import create_app
from newsreader.config import load_settings
from newsreader.db import Database, now_iso
from .conftest import make_user

PW = "correct-horse-1"
CLAUDE = "sk-ant-api03-" + "A" * 40
CLAUDE2 = "sk-ant-api03-" + "B" * 40
KEY_VARS = [*aikeys.LEGACY_ENV.values(), "ANTHROPIC_AUTH_TOKEN", "NEWS_SECRET_KEY"]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in KEY_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def ai(settings):
    """管理者が AI を止めていない設定。"""
    return dataclasses.replace(settings, ai_enabled=True, anthropic_model="claude-opus-5-5")


def add_feed(db, user_ids, url):
    fid = db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?,?,?)", (url, url, now_iso()))
    for uid in user_ids:
        db.execute("INSERT INTO subscriptions(user_id, feed_id, folder, created_at) VALUES (?,?,'',?)",
                   (uid, fid, now_iso()))
    return fid


def add_article(db, fid, slug, title="Critical flaw found in Example Server software", **cols):
    ts = now_iso()
    cols = {"url": f"https://example.com/{slug}", "url_key": f"//example.com/{slug}", "title": title,
            "summary_html": "", "text_snippet": "", "published_at": ts, "fetched_at": ts, **cols}
    aid = db.execute(f"INSERT INTO articles({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", tuple(cols.values()))
    db.execute("INSERT INTO article_feeds(article_id, feed_id, guid) VALUES (?,?,?)", (aid, fid, slug))
    return aid


def client_for(db, settings, username):
    c = TestClient(create_app(settings, db))
    r = c.post("/login", data={"username": username, "password": PW, "next": "/"}, follow_redirects=False)
    assert r.status_code == 303
    c.csrf = re.search(r'name="csrf-token" content="([^"]+)"', c.get("/settings").text).group(1)
    return c


def post(c, path, **data):
    return c.post(path, data={"csrf": c.csrf, **data}, follow_redirects=True)


def message(html):
    m = re.search(r'<div class="flash[^"]*">(.*?)</div>', html, re.S)
    return m.group(1) if m else ""


# --- 保存 -------------------------------------------------------------------------

@pytest.mark.parametrize("secret", ["", "admin-chosen-secret-value"])
def test_key_is_encrypted_at_rest(db, ai, monkeypatch, secret):
    if secret:
        monkeypatch.setenv("NEWS_SECRET_KEY", secret)
    uid = make_user(db)
    aikeys.save(db, ai, uid, "claude", CLAUDE)
    sealed = db.one("SELECT sealed FROM user_ai_keys")["sealed"]
    assert CLAUDE not in sealed and "sk-ant" not in sealed
    with sqlite3.connect(db.path) as conn:  # データベースのどこにも平文が無い(バックアップはこれを写す)
        dump = "\n".join(conn.iterdump())
    assert CLAUDE not in dump
    assert aikeys.for_user(db, ai, uid).anthropic_api_key == CLAUDE
    key_file = ai.data_dir / aikeys.KEY_FILE
    assert key_file.exists() is (not secret)
    if not secret:
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600 and len(key_file.read_bytes()) == 32
        assert not list(ai.data_dir.glob(f".{aikeys.KEY_FILE}*"))  # 作業ファイルを残さない


def test_same_key_is_sealed_differently_each_time(db, ai):
    a, b = (aikeys.seal(ai, 1, "claude", CLAUDE) for _ in range(2))
    assert a != b


def test_sealed_value_is_bound_to_user_and_service(db, ai):
    """行の値をほかの利用者・サービスの行に写しても使えない。"""
    a, b = make_user(db, "sato"), make_user(db, "suzuki", admin=False)
    aikeys.save(db, ai, a, "deepl", "deepl-key-1:fx")
    sealed = db.one("SELECT sealed FROM user_ai_keys")["sealed"]
    for uid, service in ((b, "deepl"), (a, "openai")):
        with pytest.raises(aikeys.KeyUnavailable):
            aikeys.unseal(ai, uid, service, sealed)
    tampered = sealed[:-4] + ("AAAA" if sealed[-4:] != "AAAA" else "BBBB")
    with pytest.raises(aikeys.KeyUnavailable):
        aikeys.unseal(ai, a, "deepl", tampered)


def test_lost_key_file_disables_ai_and_asks_to_register_again(db, ai):
    uid = make_user(db)
    aikeys.save(db, ai, uid, "claude", CLAUDE)
    (ai.data_dir / aikeys.KEY_FILE).unlink()
    mine = aikeys.for_user(db, ai, uid)
    assert not mine.ai_enabled and mine.anthropic_api_key == ""
    c = client_for(db, ai, "sato")
    assert "もう一度登録してください" in c.get("/settings/ai-keys").text
    assert "登録しました" in message(post(c, "/settings/ai-keys/claude", key=CLAUDE2, password=PW).text)
    assert aikeys.for_user(db, ai, uid).anthropic_api_key == CLAUDE2


def test_key_file_symlink_is_not_followed(db, ai, tmp_path):
    target = tmp_path / "elsewhere"
    target.write_bytes(b"x" * 32)
    (ai.data_dir / aikeys.KEY_FILE).symlink_to(target)
    with pytest.raises(aikeys.KeyUnavailable):
        aikeys.seal(ai, 1, "claude", CLAUDE)


def test_key_file_permissions_are_repaired(db, ai):
    aikeys.seal(ai, 1, "claude", CLAUDE)
    path = ai.data_dir / aikeys.KEY_FILE
    path.chmod(0o644)
    aikeys.seal(ai, 1, "claude", CLAUDE)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_changing_to_secret_key_env_keeps_existing_keys(db, ai, monkeypatch):
    uid = make_user(db)
    aikeys.save(db, ai, uid, "claude", CLAUDE)
    monkeypatch.setenv("NEWS_SECRET_KEY", "added-later")
    aikeys.save(db, ai, uid, "deepl", "deepl-key-1")
    mine = aikeys.for_user(db, ai, uid)
    assert (mine.anthropic_api_key, mine.deepl_api_key) == (CLAUDE, "deepl-key-1")


def test_keys_do_not_appear_in_repr(db, ai):
    uid = make_user(db)
    for service in aikeys.SERVICES:
        aikeys.save(db, ai, uid, service, CLAUDE)
    assert CLAUDE not in repr(aikeys.for_user(db, ai, uid))


def test_deleting_user_deletes_keys(db, ai):
    uid = make_user(db)
    aikeys.save(db, ai, uid, "claude", CLAUDE)
    db.execute("DELETE FROM users WHERE id = ?", (uid,))
    assert db.one("SELECT COUNT(*) AS n FROM user_ai_keys")["n"] == 0


# --- 分離 -------------------------------------------------------------------------

def test_for_user_returns_only_own_keys_and_ignores_given_keys(db, ai):
    a, b = make_user(db, "sato"), make_user(db, "suzuki", admin=False)
    aikeys.save(db, ai, a, "claude", CLAUDE)
    base = dataclasses.replace(ai, anthropic_api_key="leak", has_anthropic_key=True, deepl_api_key="leak",
                               google_translate_api_key="leak", openai_api_key="leak", gemini_api_key="leak",
                               openai_compat_api_key="leak")
    assert "leak" not in str(dataclasses.asdict(aikeys.for_user(db, base, a)))
    other = aikeys.for_user(db, base, b)
    assert "leak" not in str(dataclasses.asdict(other)) and CLAUDE not in str(dataclasses.asdict(other))
    assert not other.ai_enabled and not other.has_anthropic_key and translators.available(other) == []
    nobody = aikeys.for_user(db, base, None)
    assert not nobody.ai_enabled and "leak" not in str(dataclasses.asdict(nobody))


def test_server_environment_keys_are_never_used(settings, monkeypatch):
    for var in aikeys.LEGACY_ENV.values():
        monkeypatch.setenv(var, "env-key-must-not-be-used")
    s = load_settings()
    assert "env-key-must-not-be-used" not in str(dataclasses.asdict(s))
    assert not s.has_anthropic_key and s.ai_enabled  # ai_enabled は管理者の停止スイッチ
    # 引数なしの SDK は環境変数のキーを使うので、キーが無ければ作らない
    with pytest.raises(recommend.NoApiKey):
        recommend._client(s)
    with pytest.raises(recommend.NoApiKey):
        websearch._client(s)
    client = recommend._client(dataclasses.replace(s, anthropic_api_key=CLAUDE))
    assert client.api_key == CLAUDE


def test_admin_switch_stops_ai_even_with_key(db, settings):
    uid = make_user(db)
    aikeys.save(db, settings, uid, "claude", CLAUDE)
    assert not aikeys.for_user(db, settings, uid).ai_enabled  # settings は ai_enabled=False


def test_article_actions_use_the_requesting_users_key(db, ai, monkeypatch):
    a, b = make_user(db, "sato"), make_user(db, "suzuki", admin=False)
    fid = add_feed(db, [a, b], "https://example.com/feed")
    body = "<p>" + "This is a long paragraph about the flaw. " * 30 + "</p>"
    first, second = (add_article(db, fid, s, summary_html=body, lang="foreign") for s in ("x", "y"))
    aikeys.save(db, ai, a, "claude", CLAUDE)
    used = []

    def create(client, s, *args, **kw):
        used.append(s.anthropic_api_key)
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(
            type="text", text='{"points": ["要点の一つ目です", "要点の二つ目です", "要点の三つ目です"]}')])
    monkeypatch.setattr(recommend, "_create", create)
    ca, cb = client_for(db, ai, "sato"), client_for(db, ai, "suzuki")

    def summary(c, aid):
        return c.post(f"/api/articles/{aid}/summary", headers={"X-CSRF-Token": c.csrf}).json()
    # キーの無い利用者は作れない(ほかの人のキーは使われない)
    r = summary(cb, first)
    assert not r["ok"] and "API キー" in r["message"] and used == []
    assert "js-summary" not in cb.get(f"/a/{first}").text
    assert summary(ca, first)["ok"] and used == [CLAUDE]
    # 作った後は、キーの無い利用者にも保存済みのものを見せる(追加の呼び出しはしない)
    r = summary(cb, first)
    assert r["ok"] and r["cached"] and used == [CLAUDE]
    assert "js-summary" in cb.get(f"/a/{first}").text
    r = cb.post(f"/api/articles/{second}/translate", headers={"X-CSRF-Token": cb.csrf}).json()
    assert not r["ok"] and "API キー" in r["message"] and used == [CLAUDE]


def test_rescore_all_uses_each_users_own_key(db, ai, monkeypatch):
    a, b, c = make_user(db, "sato"), make_user(db, "suzuki", admin=False), make_user(db, "tanaka", admin=False)
    add_article(db, add_feed(db, [a, b, c], "https://example.com/feed"), "x")
    aikeys.save(db, ai, a, "claude", CLAUDE)
    aikeys.save(db, ai, b, "claude", CLAUDE2)
    seen = {}

    def score(db_, user_id, profile, candidates, settings, client=None):
        seen[user_id] = settings.anthropic_api_key
        return 0
    monkeypatch.setattr(recommend, "ai_score_articles", score)
    recommend.rescore_all(db, ai)
    assert seen == {a: CLAUDE, b: CLAUDE2}  # キーの無い利用者はローカル判定だけ


# --- 定期処理(見出しの翻訳・脆弱性の補足) ---------------------------------------------------

@pytest.fixture
def deepl(monkeypatch):
    """DeepL の代わり。使われたキーと訳した見出しを記録する。"""
    calls = []

    def handler(request):
        import json
        texts = json.loads(request.content)["text"]
        calls.append((request.headers["authorization"].removeprefix("DeepL-Auth-Key "), texts))
        return httpx.Response(200, json={"translations": [{"text": "訳:" + t} for t in texts]})
    monkeypatch.setattr(translators, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    return calls


def test_titles_are_translated_only_for_feeds_the_key_owner_subscribes(db, settings, deepl):
    a, b, c = make_user(db, "sato"), make_user(db, "suzuki", admin=False), make_user(db, "tanaka", admin=False)
    add_article(db, add_feed(db, [a], "https://example.com/a"), "a", "Only Sato subscribes to this feed")
    add_article(db, add_feed(db, [b], "https://example.com/b"), "b", "Only Suzuki subscribes to this feed")
    add_article(db, add_feed(db, [c], "https://example.com/c"), "c", "Only Tanaka subscribes to this feed")
    aikeys.save(db, settings, a, "deepl", "deepl-key-of-a")
    aikeys.save(db, settings, b, "deepl", "deepl-key-of-b")
    assert translate.translate_titles_all(db, settings) == 2
    assert sorted(deepl) == [("deepl-key-of-a", ["Only Sato subscribes to this feed"]),
                             ("deepl-key-of-b", ["Only Suzuki subscribes to this feed"])]
    # キーの無い人だけが購読する記事は、だれのキーでも訳さない
    assert db.one("SELECT title_ja_at FROM articles WHERE title LIKE '%Tanaka%'")["title_ja_at"] is None
    assert {r["user_id"] for r in db.query("SELECT user_id FROM ai_usage")} == {a, b}


def test_shared_article_is_translated_once_and_turns_alternate(db, settings, deepl):
    a, b = make_user(db, "sato"), make_user(db, "suzuki", admin=False)
    fid = add_feed(db, [a, b], "https://example.com/shared")
    aikeys.save(db, settings, a, "deepl", "deepl-key-of-a")
    aikeys.save(db, settings, b, "deepl", "deepl-key-of-b")
    for i in range(4):
        add_article(db, fid, f"s{i}", f"Shared article number {i} about something")
        assert translate.translate_titles_all(db, settings) == 1
    assert [k for k, _ in deepl] == ["deepl-key-of-a", "deepl-key-of-b"] * 2


def test_title_of_an_article_added_by_url_uses_only_the_owners_key(db, settings, deepl):
    """URL を指定して「あとで読む」に入れた記事(フィードを持たない)の見出しは、入れた本人のキーで訳す。"""
    a, b = make_user(db, "sato"), make_user(db, "suzuki", admin=False)
    db.execute("INSERT INTO articles(url_key, url, title, published_at, fetched_at, lang, owner_id) "
               "VALUES ('u1:x', 'https://example.com/x', 'My own page about news', ?, ?, 'foreign', ?)",
               (now_iso(), now_iso(), a))
    aikeys.save(db, settings, b, "deepl", "deepl-key-of-b")
    assert translate.translate_titles_all(db, settings) == 0 and deepl == []
    aikeys.save(db, settings, a, "deepl", "deepl-key-of-a")
    assert translate.translate_titles_all(db, settings) == 1
    assert deepl == [("deepl-key-of-a", ["My own page about news"])]


def test_opted_out_or_inactive_users_keys_are_not_used(db, settings, deepl):
    a, b = make_user(db, "sato"), make_user(db, "suzuki", admin=False)
    add_article(db, add_feed(db, [a, b], "https://example.com/shared"), "s")
    for uid in (a, b):
        aikeys.save(db, settings, uid, "deepl", f"deepl-key-{uid}")
    db.execute("UPDATE users SET translate_titles = 0 WHERE id = ?", (a,))
    db.execute("UPDATE users SET is_active = 0 WHERE id = ?", (b,))
    # 翻訳を使う(がキーの無い)人がほかにいても、その人のために 2 人のキーを使うことはない
    c = make_user(db, "tanaka", admin=False)
    db.execute("INSERT INTO subscriptions(user_id, feed_id, created_at) SELECT ?, id, ? FROM feeds", (c, now_iso()))
    assert translate.translate_titles_all(db, settings) == 0 and deepl == []
    db.execute("UPDATE users SET translate_titles = 1 WHERE id = ?", (a,))
    assert translate.translate_titles_all(db, settings) == 1 and deepl[0][0] == f"deepl-key-{a}"


def test_title_limit_is_per_key_owner(db, settings, deepl):
    s = dataclasses.replace(settings, title_translate_daily_limit=2)
    a, b = make_user(db, "sato"), make_user(db, "suzuki", admin=False)
    for uid in (a, b):
        fid = add_feed(db, [uid], f"https://example.com/{uid}")
        for i in range(3):
            add_article(db, fid, f"{uid}-{i}", f"User {uid} article number {i} about something")
        aikeys.save(db, s, uid, "deepl", f"deepl-key-{uid}")
    assert translate.translate_titles_all(db, s) == 4
    assert translate.translate_titles_all(db, s) == 0


def test_failure_of_one_users_key_does_not_stop_others(db, settings, monkeypatch):
    a, b = make_user(db, "sato"), make_user(db, "suzuki", admin=False)
    for uid in (a, b):
        add_article(db, add_feed(db, [uid], f"https://example.com/{uid}"), str(uid))
        aikeys.save(db, settings, uid, "deepl", f"deepl-key-{uid}")

    def handler(request):
        if f"deepl-key-{a}" in request.headers["authorization"]:
            return httpx.Response(403, text="bad")
        return httpx.Response(200, json={"translations": [{"text": "訳"}]})
    monkeypatch.setattr(translators, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    assert translate.translate_titles_all(db, settings) == 1
    errors = {r["user_id"]: r["last_error"] for r in db.query("SELECT user_id, last_error FROM user_ai_keys")}
    assert "HTTP 403" in errors[a] and errors[b] is None


def test_vuln_annotation_uses_subscribers_key_and_limit(db, ai, monkeypatch):
    a, b, c = make_user(db, "sato"), make_user(db, "suzuki", admin=False), make_user(db, "tanaka", admin=False)
    for uid in (a, b, c):
        add_article(db, add_feed(db, [uid], f"https://example.com/{uid}"), str(uid), vuln=1, vuln_ver=99)
    aikeys.save(db, ai, a, "claude", CLAUDE)
    aikeys.save(db, ai, b, "claude", CLAUDE2)
    calls = []

    def create(client, s, system, text, schema, effort, timeout=None):
        import json
        ids = [json.loads(line)["id"] for line in text.splitlines()[1:-1]]
        calls.append((s.anthropic_api_key, ids))
        items = [{"id": i, "is_vuln": True, "summary": "要約", "product": "", "severity": "low", "exploited": False}
                 for i in ids]
        return SimpleNamespace(stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=json.dumps({"items": items}))])
    monkeypatch.setattr(recommend, "_create", create)
    assert vuln.ai_annotate_all(db, ai, 7) == 2
    owner = {r["id"]: r["user_id"] for r in db.query(
        "SELECT af.article_id AS id, s.user_id FROM article_feeds af JOIN subscriptions s ON s.feed_id = af.feed_id")}
    assert {k: [owner[i] for i in ids] for k, ids in calls} == {CLAUDE: [a], CLAUDE2: [b]}


# --- ページ監視 --------------------------------------------------------------------

def test_page_rule_payer_is_a_subscriber_with_a_key_and_quota(db, ai):
    a, b, c = make_user(db, "sato"), make_user(db, "suzuki", admin=False), make_user(db, "tanaka", admin=False)
    fid = add_feed(db, [a, b], "https://example.com/page")
    aikeys.save(db, ai, c, "claude", CLAUDE)  # 購読していない人のキーは使わない
    payer, mine = pagefeed.ai_payer(db, ai, fid)
    assert payer is None and not mine.ai_enabled
    aikeys.save(db, ai, b, "claude", CLAUDE2)
    payer, mine = pagefeed.ai_payer(db, ai, fid)
    assert payer == b and mine.anthropic_api_key == CLAUDE2
    aikeys.save(db, ai, a, "claude", CLAUDE)
    db.execute("INSERT INTO page_ai_log(feed_id, user_id, at) VALUES (1, ?, ?)", (a, now_iso()))
    assert pagefeed.ai_payer(db, ai, fid)[0] == b  # 使った回数の少ない人
    for uid in (a, b):
        for _ in range(pagefeed.AI_USER_DAILY):
            db.execute("INSERT INTO page_ai_log(feed_id, user_id, at) VALUES (1, ?, ?)", (uid, now_iso()))
    payer, mine = pagefeed.ai_payer(db, ai, fid)
    assert payer is None and not mine.ai_enabled


# --- OpenAI 互換・サービスの選択 -----------------------------------------------------------

def compat(settings, **kw):
    return dataclasses.replace(settings, **{"ai_enabled": True, "openai_compat_base_url": "https://llm.example.com/v1",
                                            "openai_compat_model": "m", **kw})


def test_compat_requires_own_key_when_configured_so(db, settings):
    a, b = make_user(db, "sato"), make_user(db, "suzuki", admin=False)
    s = compat(settings, openai_compat_key_required=True)
    aikeys.save(db, s, a, "openai_compat", "compat-key-of-a")
    mine = aikeys.for_user(db, s, a)
    assert mine.ai_enabled and openai_compat.active(mine) and mine.openai_compat_api_key == "compat-key-of-a"
    other = aikeys.for_user(db, s, b)
    assert not other.ai_enabled and not openai_compat.configured(other) and translators.available(other) == []
    # キーの要らない接続先(手元の Ollama など)は、登録しなくても使える
    free = aikeys.for_user(db, compat(settings), b)
    assert free.ai_enabled and openai_compat.active(free) and free.openai_compat_api_key == ""


@pytest.mark.parametrize("url, explicit, required", [
    ("http://127.0.0.1:11434/v1", None, False), ("http://192.168.1.5:8080/v1", None, False),
    ("http://100.100.1.2:11434/v1", None, False), ("http://gpu.tail1234.ts.net/v1", None, False),
    ("http://localhost:1234/v1", None, False), ("https://openrouter.ai/api/v1", None, True),
    ("https://8.8.8.8/v1", None, True), ("https://openrouter.ai/api/v1", "false", False),
    ("http://127.0.0.1:4000/v1", "true", True), ("https://openrouter.ai/api/v1", "", True)])
def test_compat_key_required_default(monkeypatch, tmp_path, url, explicit, required):
    monkeypatch.setenv("NEWS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NEWS_OPENAI_COMPAT_BASE_URL", url)
    monkeypatch.setenv("NEWS_OPENAI_COMPAT_MODEL", "m")
    if explicit is None:
        monkeypatch.delenv("NEWS_OPENAI_COMPAT_KEY_REQUIRED", raising=False)
    else:
        monkeypatch.setenv("NEWS_OPENAI_COMPAT_KEY_REQUIRED", explicit)
    assert load_settings().openai_compat_key_required is required


def test_provider_choice_and_fallback(db, settings):
    uid = make_user(db)
    s = compat(settings)
    assert aikeys.for_user(db, s, uid).ai_provider == "openai_compat"  # Claude のキーが無い
    aikeys.save(db, s, uid, "claude", CLAUDE)
    assert aikeys.for_user(db, s, uid).ai_provider == "claude"
    assert aikeys.for_user(db, dataclasses.replace(s, ai_provider="openai_compat"), uid).ai_provider == "openai_compat"
    c = client_for(db, s, "sato")
    post(c, "/settings/ai-keys/provider", provider="openai_compat")
    assert aikeys.for_user(db, s, uid).ai_provider == "openai_compat"
    post(c, "/settings/ai-keys/provider", provider="claude")
    aikeys.delete(db, uid, "claude")
    assert aikeys.for_user(db, s, uid).ai_provider == "openai_compat"  # 選んだサービスのキーが無い
    assert "不正" in message(post(c, "/settings/ai-keys/provider", provider="evil").text)


def test_translation_engine_is_per_user(db, settings):
    a, b = make_user(db, "sato"), make_user(db, "suzuki", admin=False)
    for uid in (a, b):
        aikeys.save(db, settings, uid, "deepl", "deepl-key-1")
        aikeys.save(db, settings, uid, "gemini", "gemini-key-1")
    c = client_for(db, settings, "suzuki")  # 管理者でなくても自分のエンジンを選べる
    post(c, "/settings/reading", translate_provider="gemini", translate_titles="1")
    assert translate.current_provider(aikeys.for_user(db, settings, b)) == "gemini"
    assert translate.current_provider(aikeys.for_user(db, settings, a)) == "deepl"
    post(c, "/settings/reading", translate_provider="openai", translate_titles="1")  # キーの無いものは選べない
    assert translate.current_provider(aikeys.for_user(db, settings, b)) == "gemini"


# --- 画面 -------------------------------------------------------------------------

def test_register_change_delete_through_the_page(db, ai, caplog):
    caplog.set_level(logging.DEBUG)
    uid = make_user(db)
    c = client_for(db, ai, "sato")
    r = c.get("/settings/ai-keys")
    assert r.headers["cache-control"] == "no-store" and "未登録" in r.text
    # パスワードが違えば登録しない
    assert "パスワードが違います" in message(post(c, "/settings/ai-keys/claude", key=CLAUDE, password="wrong").text)
    assert not aikeys.for_user(db, ai, uid).ai_enabled
    r = post(c, "/settings/ai-keys/claude", key=f"  {CLAUDE}\n", password=PW)
    assert "登録しました" in message(r.text) and "AI を使えます" in r.text
    # 登録したキーは、どの画面にも出ない
    for path in ("/settings/ai-keys", "/settings", "/admin"):
        assert CLAUDE not in c.get(path).text and CLAUDE[-6:] not in c.get(path).text
    post(c, "/settings/ai-keys/claude", key=CLAUDE2, password=PW)
    assert aikeys.for_user(db, ai, uid).anthropic_api_key == CLAUDE2
    assert "パスワードが違います" in message(post(c, "/settings/ai-keys/claude/delete", password="wrong").text)
    assert aikeys.for_user(db, ai, uid).ai_enabled
    assert "削除しました" in message(post(c, "/settings/ai-keys/claude/delete", password=PW).text)
    assert db.one("SELECT COUNT(*) AS n FROM user_ai_keys")["n"] == 0
    assert CLAUDE not in caplog.text and CLAUDE2 not in caplog.text


@pytest.mark.parametrize("key", ["", "short", "日本語のキーです日本語", "abc def ghi jkl", "abcdefgh\r\nX-Evil: 1", "k" * 501])
def test_invalid_keys_are_rejected_without_echo(db, ai, key):
    make_user(db)
    c = client_for(db, ai, "sato")
    r = post(c, "/settings/ai-keys/openai", key=key, password=PW)
    assert "形式が正しくありません" in message(r.text)
    assert not key or len(key) < 9 or key not in r.text
    assert db.one("SELECT COUNT(*) AS n FROM user_ai_keys")["n"] == 0


def test_claude_key_is_not_accepted_for_other_services(db, ai):
    make_user(db)
    c = client_for(db, ai, "sato")
    assert "Claude の API キーのようです" in message(post(c, "/settings/ai-keys/openai", key=CLAUDE, password=PW).text)
    assert "不正" in message(post(c, "/settings/ai-keys/unknown", key=CLAUDE, password=PW).text)


def test_page_requires_login_and_csrf(db, ai):
    uid = make_user(db)
    anon = TestClient(create_app(ai, db))
    assert anon.get("/settings/ai-keys", follow_redirects=False).status_code == 303
    c = client_for(db, ai, "sato")
    for path in ("claude", "claude/delete", "provider"):
        r = c.post(f"/settings/ai-keys/{path}", data={"key": CLAUDE, "password": PW, "csrf": "x"}, follow_redirects=False)
        assert r.status_code == 403
    assert not aikeys.for_user(db, ai, uid).ai_enabled


def test_second_factor_is_required_when_enabled(db, ai, monkeypatch):
    uid = make_user(db)
    c = client_for(db, ai, "sato")
    db.execute("UPDATE users SET totp_enabled = 1, totp_secret = 'JBSWY3DPEHPK3PXP' WHERE id = ?", (uid,))
    monkeypatch.setattr(twofa, "verify_second_factor", lambda db_, u, code: "totp" if code == "123456" else None)
    assert "認証アプリのコード" in c.get("/settings/ai-keys").text
    assert "違います" in message(post(c, "/settings/ai-keys/claude", key=CLAUDE, password=PW).text)
    assert "登録しました" in message(post(c, "/settings/ai-keys/claude", key=CLAUDE, password=PW, code="123456").text)


def test_one_user_cannot_touch_anothers_key(db, ai):
    a, b = make_user(db, "sato"), make_user(db, "suzuki", admin=False)
    aikeys.save(db, ai, a, "claude", CLAUDE)
    c = client_for(db, ai, "suzuki")
    assert "未登録" in c.get("/settings/ai-keys").text
    assert "登録されていません" in message(post(c, "/settings/ai-keys/claude/delete", password=PW).text)
    assert aikeys.for_user(db, ai, a).anthropic_api_key == CLAUDE


# --- キーのエラー・利用量 ---------------------------------------------------------------

def test_rejected_key_is_reported_and_cleared_without_logging_it(db, settings, monkeypatch, caplog):
    uid = make_user(db)
    fid = add_feed(db, [uid], "https://example.com/feed")
    aid = add_article(db, fid, "x", summary_html="<p>Some foreign text to translate.</p>", lang="foreign")
    aikeys.save(db, settings, uid, "openai", "sk-secret-openai-key")
    status = [401]

    def handler(request):
        if status[0] != 200:
            return httpx.Response(status[0], text="Incorrect API key provided: sk-secret-openai-key")
        return httpx.Response(200, json={"status": "completed", "output": [{"type": "message", "content": [
            {"type": "output_text", "text": '{"title_ja": "訳", "html": "<p>訳文です</p>"}'}]}]})
    monkeypatch.setattr(translators, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    r = translate.translate_article(db, aid, uid, aikeys.for_user(db, settings, uid))
    assert not r["ok"] and "API キー" in r["message"] and "sk-secret" not in r["message"]
    assert "sk-secret" not in caplog.text
    c = client_for(db, settings, "sato")
    html = c.get("/settings/ai-keys").text
    assert "HTTP 401" in html and "sk-secret" not in html and "HTTP 401" in c.get("/settings").text
    status[0] = 200
    assert translate.translate_article(db, aid, uid, aikeys.for_user(db, settings, uid))["ok"]
    assert "HTTP 401" not in c.get("/settings/ai-keys").text


@pytest.mark.parametrize("status, text, recorded", [
    (401, "invalid x-api-key", True), (400, "Your credit balance is too low", True),
    (400, "API key not valid. Please pass a valid API key.", True), (400, "prompt is too long", False),
    (429, "rate limit", False), (529, "overloaded", False), (None, "", False)])
def test_key_error_only_for_key_problems(db, settings, status, text, recorded):
    uid = make_user(db)
    aikeys.save(db, settings, uid, "claude", CLAUDE)

    @usage.tracked("profile")
    def call(db, user_id):
        with usage.claude_key_errors():
            raise type("E", (Exception,), {"status_code": status})(text)
    with pytest.raises(Exception):
        call(db, uid)
    assert (db.one("SELECT last_error FROM user_ai_keys")["last_error"] is not None) is recorded


def test_usage_on_the_page_is_only_own(db, ai):
    a, b = make_user(db, "sato"), make_user(db, "suzuki", admin=False)

    @usage.tracked("profile")
    def call(db, user_id):
        usage.record("claude", "claude-opus-5-5", input_tokens=123456, output_tokens=1)
    call(db, a)
    assert usage.summary(db, user_id=a)[0]["total"]["input"] == 123456
    assert usage.summary(db, user_id=b)[0]["total"]["calls"] == 0
    assert "123,456" in client_for(db, ai, "sato").get("/settings/ai-keys").text
    assert "123,456" not in client_for(db, ai, "suzuki").get("/settings/ai-keys").text


# --- 以前の版の全体のキーからの移行 ------------------------------------------------------------

def test_legacy_keys_move_to_the_only_admin_once(db, ai, monkeypatch, caplog):
    admin, member = make_user(db, "sato"), make_user(db, "suzuki", admin=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", CLAUDE)
    monkeypatch.setenv("DEEPL_API_KEY", " deepl-legacy-key ")
    with TestClient(create_app(ai, db)):  # 起動のときに移す
        pass
    mine = aikeys.for_user(db, ai, admin)
    assert (mine.anthropic_api_key, mine.deepl_api_key) == (CLAUDE, "deepl-legacy-key") and mine.ai_enabled
    assert not aikeys.for_user(db, ai, member).ai_enabled
    assert CLAUDE not in caplog.text and "deepl-legacy-key" not in caplog.text
    # 移した後に消したキーが、次の起動で戻らない
    aikeys.delete(db, admin, "claude")
    aikeys.startup(db, ai)
    assert aikeys.for_user(db, ai, admin).anthropic_api_key == ""
    html = client_for(db, ai, "sato").get("/admin").text
    assert "ANTHROPIC_API_KEY" in html and "行を消してください" in html and CLAUDE not in html


@pytest.mark.parametrize("admins", [0, 2])
def test_legacy_keys_are_not_assigned_when_owner_is_ambiguous(db, ai, monkeypatch, caplog, admins):
    for i in range(max(admins, 1)):
        make_user(db, f"user{i}", admin=i < admins)
    monkeypatch.setenv("ANTHROPIC_API_KEY", CLAUDE)
    aikeys.startup(db, ai)
    assert db.one("SELECT COUNT(*) AS n FROM user_ai_keys")["n"] == 0
    assert "import-ai-keys" in caplog.text
    if admins:
        assert "import-ai-keys" in client_for(db, ai, "user0").get("/admin").text


def test_import_does_not_overwrite_registered_or_import_malformed(db, ai, monkeypatch):
    uid = make_user(db)
    aikeys.save(db, ai, uid, "claude", CLAUDE2)
    monkeypatch.setenv("ANTHROPIC_API_KEY", CLAUDE)
    monkeypatch.setenv("OPENAI_API_KEY", "キー未設定")
    assert aikeys.import_legacy(db, ai, uid) == ([], ["claude", "openai"])
    assert aikeys.for_user(db, ai, uid).anthropic_api_key == CLAUDE2


def test_import_command(db, ai, monkeypatch, capsys):
    from newsreader import __main__ as cli
    make_user(db, "sato")
    uid = make_user(db, "suzuki")
    monkeypatch.setattr(cli, "settings", ai)
    with pytest.raises(SystemExit):
        cli.main(["import-ai-keys", "suzuki"])  # 移すキーが無い
    monkeypatch.setenv("ANTHROPIC_API_KEY", CLAUDE)
    cli.main(["import-ai-keys", "suzuki"])
    out = capsys.readouterr().out
    assert "Claude" in out and CLAUDE not in out
    assert aikeys.for_user(db, ai, uid).anthropic_api_key == CLAUDE


def test_old_database_keeps_translation_engine(tmp_path):
    path = tmp_path / "old.db"
    old = Database(path)
    make_user(old, "sato")
    make_user(old, "suzuki", admin=False)
    old.execute("INSERT INTO app_settings(key, value) VALUES ('translate_provider', 'gemini')")
    with sqlite3.connect(path) as conn:  # 以前の版の形に戻す
        conn.execute("ALTER TABLE users DROP COLUMN translate_provider")
        conn.execute("ALTER TABLE users DROP COLUMN ai_provider")
        conn.execute("DROP TABLE user_ai_keys")
    new = Database(path)
    assert [r["translate_provider"] for r in new.query("SELECT translate_provider FROM users")] == ["gemini"] * 2
    new.execute("UPDATE users SET translate_provider = 'deepl' WHERE username = 'sato'")
    again = Database(path)  # 次の起動で上書きしない
    assert again.one("SELECT translate_provider FROM users WHERE username = 'sato'")["translate_provider"] == "deepl"


# --- バックアップ・管理コマンド ---------------------------------------------------------------

def test_backup_does_not_contain_the_encryption_key(db, ai):
    from newsreader import backup
    import gzip
    uid = make_user(db)
    aikeys.save(db, ai, uid, "claude", CLAUDE)
    b = backup.run_backup(ai, ai.db_path)
    data = gzip.decompress(b.path.read_bytes())
    assert b"user_ai_keys" in data and CLAUDE.encode() not in data
    assert (ai.data_dir / aikeys.KEY_FILE).read_bytes() not in data
    assert not [p for p in ai.backup_dir.iterdir() if aikeys.KEY_FILE in p.name]


def test_kiji_admin_does_not_put_secrets_on_the_command_line():
    """API キー・NEWS_SECRET_KEY をコマンドの引数に書くと、サーバーのほかの利用者が ps で見られる。"""
    from pathlib import Path
    text = (Path(__file__).resolve().parent.parent / "deploy" / "kiji-admin").read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "API_KEY" not in code and "SECRET" not in code


@pytest.mark.skipif(os.geteuid() != 0 or not shutil.which("runuser"), reason="root と runuser が要る")
def test_runuser_keeps_the_environment():
    """kiji-admin が、kiji.env の値を環境変数のまま引き継げる前提。"""
    import subprocess
    out = subprocess.run(["runuser", "-u", "nobody", "--", "env", "A=1", "sh", "-c", 'echo "$KIJI_TEST_VALUE"'],
                         env={**os.environ, "KIJI_TEST_VALUE": "kept"}, capture_output=True, text=True)
    assert out.stdout.strip() == "kept"
