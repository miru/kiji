"""ページ監視の監査 2 回目(R2〜R4・R7)の試験。

R2: AI の呼び出しを処理全体の残り時間の中に収め、答える前に時間切れなら枠を返す。時間切れで見捨てた
    スレッドは、読み取り方・フィードの状態を変えない。
R3: 評価用の子プロセスとの通信の OSError を WorkerError にし、待機中に終了した子を回収する。
R4: 評価用のプロセスが空かない(busy)のは、フィードのエラー・間隔の延長に数えない。
R7: フィードとして登録済みで切り替えられない URL は、ページの取得・解析・AI の前に断る。
"""
import asyncio
import json
import os
import threading
import time

import httpx
import pytest

from newsreader import jobs, openai_compat, pagefeed, pagerule, recommend
from newsreader.db import now_iso

from .conftest import give_key, make_user
from .test_openai_compat import _compat, _fresh_modes, _reply, _serve, _SlowHandler, _use  # noqa: F401
from .test_pagefeed import (SITE, FakeAI, _ai_on, _feed, _rule, _setup, changed_page, list_page,  # noqa: F401
                            site)

URL = SITE + "/news/"


def _broken_once(db, settings, fid):
    """1 回目の「壊れた」取得(作り直さない)。次の取得で作り直す(AI を呼ぶ)状態にする。"""
    out = pagefeed.process_page(db, _feed(db, fid), changed_page(start=3), "text/html", URL, settings)
    assert out.message == pagefeed.MSG_TEMP


class OptionsAI(FakeAI):
    """with_options(timeout=…) を受け取る Claude クライアントの偽物。"""

    def __init__(self, *a, on_create=None, **k):
        super().__init__(*a, **k)
        self.options = []
        self.on_create = on_create

    def with_options(self, **kw):
        self.options.append(kw)
        return self

    def create(self, **kw):
        if self.on_create is not None:
            self.on_create()
        return super().create(**kw)


def _used(db):
    return pagefeed.ai_used_24h(db)


# --- R2: AI の呼び出しは残り時間の中で ---------------------------------------------------------

def test_ai_call_gets_remaining_budget(db, settings):
    fid = _setup(db, settings)
    s = _ai_on(settings)
    _broken_once(db, s, fid)
    ai = OptionsAI()
    out = pagefeed.process_page(db, _feed(db, fid), changed_page(start=3), "text/html", URL, s, ai,
                                pagefeed.Guard(60.0))
    assert out.ok and out.message == pagefeed.NOTE_AI and len(ai.calls) == 1
    (opt,) = ai.options
    # SDK の既定(10 分・再試行あり)ではなく、残り時間から確かめる解析の分を除いた時間で 1 回だけ
    assert opt["max_retries"] == 0
    assert 0 < opt["timeout"] <= 60.0 - pagefeed.AI_RESERVE_SECONDS


def test_no_ai_when_budget_too_short(db, settings):
    fid = _setup(db, settings)
    s = _ai_on(settings)
    _broken_once(db, s, fid)
    ai = OptionsAI()
    out = pagefeed.process_page(db, _feed(db, fid), changed_page(start=3), "text/html", URL, s, ai,
                                pagefeed.Guard(pagefeed.AI_RESERVE_SECONDS + pagefeed.AI_MIN_SECONDS - 1))
    assert not out.ok and ai.calls == [] and ai.options == []
    # 枠も予約しない
    assert db.one("SELECT COUNT(*) AS n FROM page_ai_log")["n"] == 0


@pytest.mark.parametrize("exc", [
    TimeoutError(),
    httpx.ReadTimeout("slow"),
    openai_compat.CallTimeout("slow"),
    "anthropic",
])
def test_ai_timeout_refunds_slot(db, settings, exc):
    if exc == "anthropic":
        import anthropic
        exc = anthropic.APITimeoutError(request=httpx.Request("POST", "https://api.example/v1/messages"))
    fid = _setup(db, settings)
    s = _ai_on(settings)
    _broken_once(db, s, fid)
    uid = make_user(db, "ito", admin=False)

    def boom():
        raise exc
    ai = OptionsAI(on_create=boom)
    out = pagefeed.process_page(db, _feed(db, fid), changed_page(start=3), "text/html", URL, s, ai,
                                pagefeed.Guard(60.0))
    assert not out.ok and out.message == pagefeed.MSG_BROKEN
    # 枠(全体・利用者ごとの回数)は返す。フィードごとの間隔には数えたまま(遅い AI を毎回呼ばない)
    row = db.one("SELECT refunded FROM page_ai_log")
    assert row["refunded"] == 1 and _used(db) == 0 and pagefeed.ai_used_24h(db, uid) == 0
    assert pagefeed._ai_tried_recently(db, fid)
    assert _rule(db, fid)["version"] == 1


def test_other_ai_errors_keep_slot(db, settings):
    fid = _setup(db, settings)
    s = _ai_on(settings)
    _broken_once(db, s, fid)

    def boom():
        raise RuntimeError("bad request")
    out = pagefeed.process_page(db, _feed(db, fid), changed_page(start=3), "text/html", URL, s,
                                OptionsAI(on_create=boom), pagefeed.Guard(60.0))
    assert not out.ok and _used(db) == 1


def test_refunded_slots_do_not_count_toward_limits(db, settings):
    uid = make_user(db, "ito", admin=False)
    s = _ai_on(settings, page_ai_daily_limit=1)
    log_id = pagefeed._reserve_ai(db, s, None, uid)
    assert log_id is not None and pagefeed._reserve_ai(db, s, None, uid) is None
    pagefeed._refund_ai(db, log_id, None)
    assert pagefeed._reserve_ai(db, s, None, uid) is not None


def test_abandoned_thread_cannot_change_rule(db, settings):
    """AI を待っている間に呼び出し元が時間切れで先に進んだら、その後に届いた答えで読み取り方を変えない。"""
    fid = _setup(db, settings)
    s = _ai_on(settings)
    _broken_once(db, s, fid)
    before = dict(_rule(db, fid))
    guard = pagefeed.Guard(60.0)
    ai = OptionsAI(on_create=guard.abandon)
    out = pagefeed.process_page(db, _feed(db, fid), changed_page(start=3), "text/html", URL, s, ai, guard)
    assert not out.ok and out.message == pagefeed.MSG_TIMEOUT and len(ai.calls) == 1
    after = dict(_rule(db, fid))
    assert after["rule"] == before["rule"] and after["version"] == before["version"]
    assert after["note"] == before["note"] and after["ai_attempt_at"] == before["ai_attempt_at"]
    # AI の費用はかかったので、利用量は記録する(枠も使ったまま)
    assert db.one("SELECT feature FROM ai_usage")["feature"] == "page_rule"
    assert _used(db) == 1


def test_abandoned_before_reserving_does_not_reserve(db, settings):
    fid = _setup(db, settings)
    s = _ai_on(settings)
    _broken_once(db, s, fid)
    guard = pagefeed.Guard(60.0)
    guard.abandon()
    ai = OptionsAI()
    out = pagefeed.process_page(db, _feed(db, fid), changed_page(start=3), "text/html", URL, s, ai, guard)
    assert out.message == pagefeed.MSG_TIMEOUT and ai.calls == []
    assert db.one("SELECT COUNT(*) AS n FROM page_ai_log")["n"] == 0
    assert _rule(db, fid)["fail_count"] == 1


def test_run_cycle_timeout_then_late_ai_answer_is_ignored(db, settings, site, monkeypatch):
    """定期取得が FEED_TIMEOUT で先に進んだ後に AI が答えても、読み取り方とフィードの状態は時間切れのまま。"""
    fid = _setup(db, settings)
    uid = make_user(db, "ito", admin=False)
    db.execute("INSERT INTO subscriptions(user_id, feed_id, created_at) VALUES (?,?,?)", (uid, fid, now_iso()))
    s = _ai_on(settings)
    _broken_once(db, s, fid)
    before = dict(_rule(db, fid))
    site.routes[URL] = changed_page(start=3)
    answered = threading.Event()

    class SlowAI(OptionsAI):
        def create(self, **kw):
            time.sleep(1.2)   # 渡された期限を守らない AI
            try:
                return super().create(**kw)
            finally:
                answered.set()
    monkeypatch.setattr(pagefeed, "FEED_TIMEOUT", 0.6)
    monkeypatch.setattr(pagefeed, "AI_RESERVE_SECONDS", 0.0)
    monkeypatch.setattr(pagefeed, "AI_MIN_SECONDS", 0.0)
    monkeypatch.setattr(recommend, "_client", lambda settings: SlowAI())
    give_key(db, s, uid)
    detail = asyncio.run(jobs.run_cycle(db, s, feed_ids=[fid]))
    assert detail["failed"] == 1 and _feed(db, fid)["last_error"] == pagefeed.MSG_TIMEOUT
    assert answered.wait(5)
    time.sleep(1.0)   # 置き去りのスレッドが AI の答えを確かめ終えるまで待つ
    after = dict(_rule(db, fid))
    assert after["rule"] == before["rule"] and after["version"] == before["version"]
    f = _feed(db, fid)
    assert f["last_error"] == pagefeed.MSG_TIMEOUT and f["status"] == "error"


def test_subscribe_passes_budget_to_ai(db, settings, site):
    uid = make_user(db, "ito", admin=False)
    site.routes[URL] = changed_page()
    ai = OptionsAI()
    res = asyncio.run(pagefeed.subscribe(db, _ai_on(settings), uid, URL, ai_client=ai))
    assert res.ok and len(ai.calls) == 1
    assert 0 < ai.options[0]["timeout"] <= pagefeed.SUBSCRIBE_BUILD_TIMEOUT - pagefeed.AI_RESERVE_SECONDS


def test_subscribe_ai_timeout_refunds_slot(db, settings, site):
    uid = make_user(db, "ito", admin=False)
    site.routes[URL] = changed_page()

    def boom():
        raise TimeoutError()
    res = asyncio.run(pagefeed.subscribe(db, _ai_on(settings), uid, URL, ai_client=OptionsAI(on_create=boom)))
    assert not res.ok
    assert db.one("SELECT refunded FROM page_ai_log")["refunded"] == 1
    assert pagefeed.ai_used_24h(db, uid) == 0


def test_openai_compat_timeout_override_shortens_deadline_without_cooldown(db, settings):
    server = _serve(_SlowHandler)   # 2.5 秒たってから応答する
    try:
        s = _compat(settings, openai_compat_base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
                    openai_compat_timeout=30.0)
        t0 = time.monotonic()
        with pytest.raises(openai_compat.CallTimeout):
            recommend._create(None, s, [{"type": "text", "text": "x"}], "y", pagefeed.AI_SCHEMA, "medium",
                              timeout=0.5)
        assert time.monotonic() - t0 < 2.0
        # 呼び出し元が短くした期限での時間切れでは、接続先が止まったとはみなさない(ほかの機能を控えない)
        assert openai_compat._down_until == {}
    finally:
        server.shutdown()


def test_openai_compat_timeout_override_never_lengthens(db, settings, monkeypatch):
    _use(monkeypatch, type("S", (), {"__call__": lambda self, r: httpx.Response(200, json=_reply(
        json.dumps({k: [] for k in pagerule.FIELDS})))})())
    seen = []
    real = openai_compat._post

    def spy(settings_, body, deadline):
        seen.append(deadline - time.monotonic())
        return real(settings_, body, deadline)
    monkeypatch.setattr(openai_compat, "_post", spy)
    s = _compat(settings, openai_compat_timeout=5.0)
    openai_compat.create(s, "sys", "u", pagefeed.AI_SCHEMA, timeout=999.0)
    openai_compat.create(s, "sys", "u", pagefeed.AI_SCHEMA, timeout=1.0)
    assert seen[0] <= 5.0 and seen[1] <= 1.0


# --- R3: 子プロセスとの通信の異常・終了した子の回収 ------------------------------------------------

def test_worker_oserror_becomes_worker_error(monkeypatch):
    w = pagerule._Worker()

    def broken(*a, **k):
        raise BrokenPipeError(32, "Broken pipe")
    monkeypatch.setattr(pagerule, "_write_all", broken)
    try:
        with pytest.raises(pagerule.WorkerError):
            w.call(b"x", 1)
        assert w.proc is None   # 途中の状態を残さないよう止めた
    finally:
        w.close()
    # pagefeed からは解析のエラーとして扱う(例外を外に出さない)
    monkeypatch.setattr(pagerule, "_write_all", broken)
    an = pagefeed._analyze(list_page(), "text/html", URL)
    assert an.error == pagefeed.MSG_PARSE


def test_reap_idle_collects_dead_children():
    pagerule.run("analyze", list_page(), "text/html", URL)   # 起動しておく
    idle = [w for w in pagerule._pool_workers if w.proc is not None]
    assert idle
    w = idle[0]
    pid = w.proc.pid
    w.proc.kill()
    for _ in range(100):   # 終了してゾンビになるまで待つ(まだ回収しない)
        try:
            with open(f"/proc/{pid}/stat") as f:
                if f.read().split(") ", 1)[1].startswith("Z"):
                    break
        except FileNotFoundError:
            break
        time.sleep(0.02)
    assert pagerule.reap_idle() >= 1
    assert w.proc is None
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)
    # 次の要求では起動し直して使える
    assert not pagerule.run("analyze", list_page(), "text/html", URL, heuristics=True).error


# --- R4: 評価用のプロセスが空かないのはエラーにしない -------------------------------------------------

def _busy(*a, **k):
    raise pagerule.PoolBusy("busy")


def test_busy_pool_is_not_a_feed_error(db, settings, site, monkeypatch):
    fid = _setup(db, settings)
    uid = make_user(db, "ito", admin=False)
    db.execute("INSERT INTO subscriptions(user_id, feed_id, created_at) VALUES (?,?,?)", (uid, fid, now_iso()))
    db.execute("UPDATE feeds SET status = 'ok', next_fetch_at = NULL WHERE id = ?", (fid,))
    site.routes[URL] = list_page(n=6, start=3)
    before_rule = dict(_rule(db, fid))
    monkeypatch.setattr(pagerule, "run", _busy)
    out = pagefeed.process_page(db, _feed(db, fid), list_page(), "text/html", URL, settings)
    assert out.busy and not out.ok and out.message == pagefeed.MSG_BUSY
    detail = asyncio.run(jobs.run_cycle(db, settings, feed_ids=[fid]))
    f = _feed(db, fid)
    assert detail["failed"] == 0
    assert f["status"] == "ok" and f["error_count"] == 0 and f["last_error"] is None and f["next_fetch_at"] is None
    assert dict(_rule(db, fid)) == before_rule


def test_busy_pool_on_subscribe(db, settings, site, monkeypatch):
    uid = make_user(db, "ito", admin=False)
    site.routes[URL] = list_page()
    monkeypatch.setattr(pagerule, "run", _busy)
    res = asyncio.run(pagefeed.subscribe(db, settings, uid, URL))
    assert not res.ok and "混み合って" in res.message
    assert db.one("SELECT COUNT(*) AS n FROM feeds")["n"] == 0


def test_eval_timeout_still_counts_as_error(db, settings, monkeypatch):
    fid = _setup(db, settings)

    def slow(*a, **k):
        raise pagerule.EvalTimeout("timeout")
    monkeypatch.setattr(pagerule, "run", slow)
    out = pagefeed.process_page(db, _feed(db, fid), list_page(), "text/html", URL, settings)
    assert not out.ok and not out.busy and out.message == pagefeed.MSG_TOO_SLOW


# --- R7: 切り替えられない URL は、取得・解析・AI の前に断る ---------------------------------------------

@pytest.mark.parametrize("status", ["ok", "disabled"])
def test_subscribe_rejects_unconvertible_feed_before_fetch(db, settings, site, monkeypatch, status):
    uid = make_user(db, "ito", admin=False)
    db.execute("INSERT INTO feeds(url, title, site_url, kind, status, created_at) VALUES (?,?,?,?,?,?)",
               (URL, "", URL, "feed", status, now_iso()))
    site.routes[URL] = changed_page()
    analyzed = []
    monkeypatch.setattr(pagefeed, "_analyze", lambda *a, **k: analyzed.append(1))
    ai = OptionsAI()
    res = asyncio.run(pagefeed.subscribe(db, _ai_on(settings), uid, URL, ai_client=ai))
    assert not res.ok and res.message == pagefeed.MSG_IS_FEED
    assert site.hits == [] and analyzed == [] and ai.calls == []
    assert db.one("SELECT COUNT(*) AS n FROM page_ai_log")["n"] == 0


def test_subscribe_still_converts_failed_feed(db, settings, site):
    uid = make_user(db, "ito", admin=False)
    fid = db.execute("INSERT INTO feeds(url, title, site_url, kind, status, created_at) VALUES (?,?,?,?,?,?)",
                     (URL, "", URL, "feed", "error", now_iso()))
    site.routes[URL] = list_page()
    res = asyncio.run(pagefeed.subscribe(db, settings, uid, URL))
    assert res.ok and res.feed_id == fid and _feed(db, fid)["kind"] == "page"


def test_guard_write_blocks_after_abandon():
    g = pagefeed.Guard(10.0)
    assert 9.0 < g.remaining() <= 10.0 and pagefeed.Guard().remaining() is None
    with g.write():
        pass
    g.abandon()
    with pytest.raises(pagefeed.Abandoned):
        with g.write():
            pass


def test_guarded_db_reads_pass_writes_blocked(db):
    g = pagefeed.Guard()
    gdb = pagefeed._Guarded(db, g)
    gdb.execute("INSERT INTO page_ai_log(feed_id, user_id, at) VALUES (NULL, NULL, ?)", (now_iso(),))
    g.abandon()
    assert gdb.one("SELECT COUNT(*) AS n FROM page_ai_log")["n"] == 1
    with pytest.raises(pagefeed.Abandoned):
        gdb.execute("DELETE FROM page_ai_log")
    with pytest.raises(pagefeed.Abandoned):
        with gdb.connect() as conn:
            conn.execute("DELETE FROM page_ai_log")
    assert db.one("SELECT COUNT(*) AS n FROM page_ai_log")["n"] == 1
