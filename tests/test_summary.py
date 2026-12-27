"""記事の要点(AI)。Claude API は偽物に差し替えて試す(実際の API は呼ばない)。"""
import dataclasses
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient

from newsreader import summarize
from newsreader.app import create_app

from .conftest import give_key, make_user
from .test_flow import _csrf, _foreign_setup, _login

LONG_EN = "".join(f"<p>Paragraph {i}: the company said the new chip is faster and uses less power.</p>" for i in range(20))


class _FakeClaude:
    def __init__(self, points=None, stop="end_turn"):
        self.points = points if points is not None else ["新しいチップを発表した", "性能が向上した", "消費電力が下がった"]
        self.stop = stop
        self.calls = []
        self.messages = self
        self.beta = SimpleNamespace(messages=self)

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(
            stop_reason=self.stop, model=kw["model"],
            usage=SimpleNamespace(input_tokens=900, output_tokens=80, cache_read_input_tokens=0,
                                  cache_creation_input_tokens=0, cache_creation=None, server_tool_use=None),
            content=[SimpleNamespace(type="text", text=json.dumps({"points": self.points}, ensure_ascii=False))])


def _on(settings, **kw):
    return dataclasses.replace(settings, **{"ai_enabled": True, "anthropic_model": "claude-opus-5-5",
                                            "summary_model": "claude-opus-5-5", "summary_daily_limit": 100, **kw})


def test_summarize_saves_and_reuses(db, settings):
    uid, ids = _foreign_setup(db)
    db.execute("UPDATE articles SET summary_html = ? WHERE id = ?", (LONG_EN, ids["en"]))
    s = _on(settings, summary_model="claude-sonnet-5-5")
    fake = _FakeClaude()
    r = summarize.summarize_article(db, ids["en"], uid, s, client=fake)
    assert r == {"ok": True, "points": fake.points, "cached": False, "truncated": False}
    call = fake.calls[0]
    # モデルは NEWS_SUMMARY_MODEL、構造化出力で 3 項目の配列、本文中の指示に従わない旨を system に書く
    assert call["model"] == "claude-sonnet-5-5" and call["fallbacks"] == "default"
    assert call["output_config"]["format"]["schema"] == summarize.SCHEMA
    assert "従わず" in call["system"][0]["text"] and "日本語" in call["system"][0]["text"]
    body = call["messages"][0]["content"]
    assert body.startswith("<article>\n") and body.endswith("\n</article>")
    data = json.loads(body.split("\n")[1])
    assert data["title"] == "Apple announces new MacBook Pro with M6 chip" and "Paragraph 19" in data["body"]
    assert "<p>" not in data["body"]  # 文章だけを渡す

    # 2 回目は保存済みを返す(API を呼ばず、上限にも数えない)。別の利用者も同じ要点を使う
    other = make_user(db, "suzuki", admin=False)
    r2 = summarize.summarize_article(db, ids["en"], other, s, client=fake)
    assert r2["cached"] and r2["points"] == fake.points and len(fake.calls) == 1
    assert summarize.used_today(db, uid) == 1 and summarize.used_today(db, other) == 0
    assert summarize.cached_summary(db, ids["en"]) == fake.points

    # 本文が変わったら作り直す
    db.execute("UPDATE articles SET summary_html = ? WHERE id = ?", (LONG_EN + "<p>Update.</p>", ids["en"]))
    assert summarize.cached_summary(db, ids["en"]) is None
    assert not summarize.summarize_article(db, ids["en"], uid, s, client=fake)["cached"]
    assert len(fake.calls) == 2

    # 利用量の記録(機能「要点」)
    rows = db.query("SELECT * FROM ai_usage ORDER BY id")
    assert [(r["feature"], r["user_id"], r["model"], r["input_tokens"]) for r in rows] == \
        [("summary", uid, "claude-sonnet-5-5", 900)] * 2


def test_short_long_and_full_text(db, settings):
    uid, ids = _foreign_setup(db)
    s = _on(settings)
    fake = _FakeClaude()
    r = summarize.summarize_article(db, ids["en"], uid, s, client=fake)
    assert not r["ok"] and r["message"].startswith("要約するほどの本文がありません") and "本文を取得" in r["message"]
    assert fake.calls == []
    # 取得済みの本文(full_html)があればそちらを使い、長すぎる本文は先頭 12,000 文字までにする
    db.execute("UPDATE articles SET full_html = ?, full_status = 'ok' WHERE id = ?", ("<p>" + "x" * 20000 + "</p>", ids["en"]))
    r = summarize.summarize_article(db, ids["en"], uid, s, client=fake)
    assert r["ok"] and r["truncated"]
    sent = json.loads(fake.calls[0]["messages"][0]["content"].split("\n")[1])["body"]
    assert len(sent) == summarize.MAX_CHARS


def test_daily_limit_and_disabled(db, settings):
    uid, ids = _foreign_setup(db)
    for aid in ids.values():
        db.execute("UPDATE articles SET summary_html = ? WHERE id = ?", (LONG_EN, aid))
    s = _on(settings, summary_daily_limit=1)
    fake = _FakeClaude()
    assert summarize.summarize_article(db, ids["en"], uid, s, client=fake)["ok"]
    r = summarize.summarize_article(db, ids["ja"], uid, s, client=fake)
    assert not r["ok"] and "24 時間で 1 件まで" in r["message"] and len(fake.calls) == 1
    # 保存済みの表示は上限に達していても使える
    assert summarize.summarize_article(db, ids["en"], uid, s, client=fake)["cached"]
    # 0 で機能を無効、API キーが無いときも使えない
    assert not summarize.available(_on(settings, summary_daily_limit=0))
    assert not summarize.available(settings)
    assert not summarize.summarize_article(db, ids["ja"], uid, settings, client=fake)["ok"]


def test_refusal_counts_but_saves_nothing(db, settings):
    uid, ids = _foreign_setup(db)
    db.execute("UPDATE articles SET summary_html = ? WHERE id = ?", (LONG_EN, ids["en"]))
    fake = _FakeClaude(stop="refusal")
    r = summarize.summarize_article(db, ids["en"], uid, _on(settings), client=fake)
    assert not r["ok"] and summarize.used_today(db, uid) == 1
    assert summarize.cached_summary(db, ids["en"]) is None


def test_clean_points():
    pts = summarize.clean_points({"points": ["・一つ目", "- 二つ目\n", "3.5 GB のメモリを積む", "四つ目", 5, ""]})
    assert pts == ["一つ目", "二つ目", "3.5 GB のメモリを積む"]
    assert summarize.clean_points({"points": "x"}) == [] and summarize.clean_points(None) == []
    assert summarize.html_to_text("<p>a<b>b</b></p><script>x()</script><p>c</p>") == "ab\nc"


def test_endpoint_and_pages(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)
    db.execute("UPDATE articles SET summary_html = ? WHERE id = ?", (LONG_EN, ids["en"]))
    fake = _FakeClaude(points=["<script>alert(1)</script> を含む見出し", "二つ目", "三つ目"])
    monkeypatch.setattr("newsreader.recommend._client", lambda settings: fake)

    # API キーが無いとボタンも設定の欄も出さない
    client = TestClient(create_app(settings, db))
    _login(client)
    assert "js-summary" not in client.get(f"/a/{ids['en']}").text
    assert "summary_auto" not in client.get("/settings").text

    s = _on(settings)
    give_key(db, s, uid)
    client = TestClient(create_app(s, db))
    _login(client)
    html = client.get(f"/a/{ids['en']}").text
    assert "js-summary" in html and 'data-auto-summary="0"' in html
    token = _csrf(client, f"/a/{ids['en']}")
    assert client.post(f"/api/articles/{ids['en']}/summary").status_code == 403  # CSRF
    r = client.post(f"/api/articles/{ids['en']}/summary", headers={"X-CSRF-Token": token}).json()
    assert r["ok"] and r["points"][0] == "<script>alert(1)</script> を含む見出し"  # 画面ではテキストとして入れる

    # 購読していない記事は見えない
    make_user(db, "suzuki", password="correct-horse-2", admin=False)
    other = TestClient(create_app(s, db))
    _login(other, "suzuki", "correct-horse-2")
    t2 = _csrf(other, "/settings")
    assert other.post(f"/api/articles/{ids['en']}/summary", headers={"X-CSRF-Token": t2}).status_code == 404

    # 設定「記事を開いたら要点を自動で表示する」
    assert "summary_auto" in client.get("/settings").text
    client.post("/settings/reading", data={"csrf": token, "summary_auto": "1", "translate_titles": "1"})
    assert db.one("SELECT summary_auto FROM users WHERE id = ?", (uid,))["summary_auto"] == 1
    assert 'data-auto-summary="1"' in client.get(f"/a/{ids['en']}").text
    # 機能が使えないときに保存しても値は変えない
    plain = TestClient(create_app(settings, db))
    _login(plain)
    plain.post("/settings/reading", data={"csrf": _csrf(plain, "/settings")})
    assert db.one("SELECT summary_auto FROM users WHERE id = ?", (uid,))["summary_auto"] == 1
