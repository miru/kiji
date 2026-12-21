"""要点(AI)・本文の翻訳の同時実行と上限、関連する設定値の読み込み。API は偽物に差し替える。"""
import dataclasses
import logging
import threading
import time

from newsreader import summarize, translate
from newsreader.config import load_settings
from newsreader.db import now_iso

from .conftest import make_user
from .test_flow import _foreign_setup
from .test_summary import LONG_EN, _FakeClaude, _on


def _until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


class _Blocking(_FakeClaude):
    """release が立つまで応答を返さない偽の Claude。fail_first なら最初の 1 回だけ例外にする。"""

    def __init__(self, fail_first=False, **kw):
        super().__init__(**kw)
        self.release = threading.Event()
        self.attempts = 0
        self.fail_first = fail_first
        self._lock = threading.Lock()

    def create(self, **kw):
        with self._lock:
            self.attempts += 1
            n = self.attempts
        assert self.release.wait(5)
        if self.fail_first and n == 1:
            raise RuntimeError("connection reset")
        return super().create(**kw)


def _run(fn, *args, **kw):
    box = {}
    t = threading.Thread(target=lambda: box.setdefault("r", fn(*args, **kw)))
    t.start()
    return t, box


def _articles(db, ids, n_extra=0):
    for aid in ids.values():
        db.execute("UPDATE articles SET summary_html = ? WHERE id = ?", (LONG_EN, aid))
    out = list(ids.values())
    for i in range(n_extra):
        out.append(db.execute(
            "INSERT INTO articles(url, url_key, title, published_at, fetched_at, summary_html) VALUES (?,?,?,?,?,?)",
            (f"https://example.com/x{i}", f"example.com/x{i}", f"Extra {i}", now_iso(), now_iso(), LONG_EN)))
    return out


# --- 要点 ---------------------------------------------------------------------

def test_summary_same_article_in_parallel_calls_api_once(db, settings):
    uid, ids = _foreign_setup(db)
    other = make_user(db, "suzuki", admin=False)
    _articles(db, ids)
    s = _on(settings)
    fake = _Blocking()
    t1, r1 = _run(summarize.summarize_article, db, ids["en"], uid, s, client=fake)
    assert _until(lambda: fake.attempts == 1)
    t2, r2 = _run(summarize.summarize_article, db, ids["en"], other, s, client=fake)
    assert _until(lambda: summarize._gate.active(other) == 1)  # 先の要求の完了を待っている
    fake.release.set()
    t1.join(5), t2.join(5)
    assert fake.attempts == 1
    assert r1["r"]["ok"] and not r1["r"]["cached"]
    assert r2["r"] == {"ok": True, "points": fake.points, "cached": True, "truncated": False}
    # 待った側は上限に数えない
    assert summarize.used_today(db, uid) == 1 and summarize.used_today(db, other) == 0
    assert summarize._gate.active(uid) == 0 and summarize._gate.active(other) == 0


def test_summary_daily_limit_cannot_be_bypassed_in_parallel(db, settings):
    uid, ids = _foreign_setup(db)
    _articles(db, ids)
    s = _on(settings, summary_daily_limit=1)
    fake = _Blocking()
    t1, r1 = _run(summarize.summarize_article, db, ids["en"], uid, s, client=fake)
    assert _until(lambda: fake.attempts == 1)
    # 1 件目の応答待ちの間に別の記事を求めても、予約済みの 1 件で上限に達している
    r = summarize.summarize_article(db, ids["ja"], uid, s, client=fake)
    assert not r["ok"] and "24 時間で 1 件まで" in r["message"]
    fake.release.set()
    t1.join(5)
    assert r1["r"]["ok"] and fake.attempts == 1 and summarize.used_today(db, uid) == 1


def test_summary_failure_without_response_is_not_counted(db, settings):
    uid, ids = _foreign_setup(db)
    _articles(db, ids)
    s = _on(settings, summary_daily_limit=1)

    class Down(_FakeClaude):
        def create(self, **kw):
            raise RuntimeError("connection refused")

    r = summarize.summarize_article(db, ids["en"], uid, s, client=Down())
    assert not r["ok"] and r["message"] == summarize.FAILED
    assert summarize.used_today(db, uid) == 0  # 応答が無かったので予約を取り消す
    assert summarize.summarize_article(db, ids["en"], uid, s, client=_FakeClaude())["ok"]
    assert summarize.used_today(db, uid) == 1


def test_summary_concurrency_per_user_is_capped(db, settings):
    uid, ids = _foreign_setup(db)
    a, b, c, d = _articles(db, ids, n_extra=2)
    s = _on(settings)
    assert summarize.summarize_article(db, d, uid, s, client=_FakeClaude())["ok"]  # 保存済みにしておく
    fake = _Blocking()
    t1, r1 = _run(summarize.summarize_article, db, a, uid, s, client=fake)
    t2, r2 = _run(summarize.summarize_article, db, b, uid, s, client=fake)
    assert _until(lambda: fake.attempts == 2)
    # 3 件目は API を呼ばずに断る(共有のスレッドを 1 人で使い切らない)。保存済みの要点の表示はできる
    r = summarize.summarize_article(db, c, uid, s, client=fake)
    assert not r["ok"] and r["message"] == summarize.BUSY
    assert summarize.summarize_article(db, d, uid, s, client=fake)["cached"]
    fake.release.set()
    t1.join(5), t2.join(5)
    assert r1["r"]["ok"] and r2["r"]["ok"] and fake.attempts == 2
    assert summarize.summarize_article(db, c, uid, s, client=_FakeClaude())["ok"]  # 終われば使える
    assert summarize.used_today(db, uid) == 4


def test_summary_waiter_retries_when_leader_fails(db, settings):
    uid, ids = _foreign_setup(db)
    other = make_user(db, "suzuki", admin=False)
    _articles(db, ids)
    s = _on(settings)
    fake = _Blocking(fail_first=True)
    t1, r1 = _run(summarize.summarize_article, db, ids["en"], uid, s, client=fake)
    assert _until(lambda: fake.attempts == 1)
    t2, r2 = _run(summarize.summarize_article, db, ids["en"], other, s, client=fake)
    assert _until(lambda: summarize._gate.active(other) == 1)
    fake.release.set()
    t1.join(5), t2.join(5)
    assert not r1["r"]["ok"]
    assert r2["r"]["ok"] and not r2["r"]["cached"] and fake.attempts == 2
    assert summarize.used_today(db, uid) == 0 and summarize.used_today(db, other) == 1


# --- 本文の翻訳 -------------------------------------------------------------------

def test_translation_same_article_in_parallel_and_limit(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)
    other = make_user(db, "suzuki", admin=False)
    s = dataclasses.replace(settings, ai_enabled=True, translate_daily_limit=1)
    release = threading.Event()
    calls = []

    def fake_body(provider, settings, title, body, client):
        calls.append(title)
        assert release.wait(5)
        return "訳", "<p>訳した本文</p>"

    monkeypatch.setattr(translate, "_translate_body", fake_body)
    t1, r1 = _run(translate.translate_article, db, ids["en"], uid, s)
    assert _until(lambda: len(calls) == 1)
    t2, r2 = _run(translate.translate_article, db, ids["en"], other, s)
    assert _until(lambda: translate._gate.active(other) == 1)
    # 1 件目の翻訳中に別の記事を求めても、予約済みの 1 件で上限に達している
    r = translate.translate_article(db, ids["ja"], uid, s)
    assert not r["ok"] and "24 時間で 1 件まで" in r["message"]
    release.set()
    t1.join(5), t2.join(5)
    assert len(calls) == 1
    assert r1["r"]["ok"] and not r1["r"]["cached"] and r2["r"]["ok"] and r2["r"]["cached"]
    assert translate.used_today(db, uid) == 1 and translate.used_today(db, other) == 0


def test_translation_failure_is_not_counted(db, settings, monkeypatch):
    uid, ids = _foreign_setup(db)
    s = dataclasses.replace(settings, ai_enabled=True, translate_daily_limit=1)
    monkeypatch.setattr(translate, "_translate_body", lambda *a: ("", ""))
    r = translate.translate_article(db, ids["en"], uid, s)
    assert not r["ok"] and r["message"] == "翻訳できませんでした。"

    def boom(*a):
        raise RuntimeError("down")

    monkeypatch.setattr(translate, "_translate_body", boom)
    assert translate.translate_article(db, ids["en"], uid, s)["message"] == translate.FAILED
    # 以前と同じく、訳せたときだけ上限に数える
    assert translate.used_today(db, uid) == 0
    monkeypatch.setattr(translate, "_translate_body", lambda *a: ("訳", "<p>本文</p>"))
    assert translate.translate_article(db, ids["en"], uid, s)["ok"]
    assert translate.used_today(db, uid) == 1


# --- 設定値 -------------------------------------------------------------------

def test_summary_settings_are_robust(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("NEWS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NEWS_SUMMARY_DAILY_LIMIT", "")
    monkeypatch.setenv("NEWS_SUMMARY_MODEL", "  ")
    monkeypatch.setenv("NEWS_AI_MODEL", "")
    s = load_settings()
    assert s.summary_daily_limit == 100 and s.summary_model == "claude-opus-5-5"
    with caplog.at_level(logging.WARNING, logger="newsreader.config"):
        monkeypatch.setenv("NEWS_SUMMARY_DAILY_LIMIT", "ten")
        assert load_settings().summary_daily_limit == 100  # 起動を止めず、既定値にする
    assert "NEWS_SUMMARY_DAILY_LIMIT" in caplog.text
    monkeypatch.setenv("NEWS_SUMMARY_DAILY_LIMIT", " 5 ")
    monkeypatch.setenv("NEWS_AI_MODEL", "claude-sonnet-5-5")
    s = load_settings()
    assert s.summary_daily_limit == 5 and s.summary_model == "claude-sonnet-5-5"
    monkeypatch.setenv("NEWS_SUMMARY_DAILY_LIMIT", "-3")
    assert load_settings().summary_daily_limit == 0
