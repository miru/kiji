"""外部 AI・翻訳 API の利用量の記録と集計(管理画面の「AI の利用量」)。

API を呼ぶたびに、機能・サービス・モデル・トークン数・Web 検索回数・文字数・利用者・時刻を ai_usage に記録する。

- どの機能の呼び出しかは、呼び出し元の関数に付けた @tracked("機能キー") で決まる(contextvars で受け渡す)。
  API を直接呼ぶ低レベルの関数(recommend._create など)は claude() / openai() / gemini() / chars() を呼ぶだけでよい。
  @tracked の外で呼ばれた API は記録しない。
- 記録に失敗しても本来の処理は止めない(警告をログに出すだけ)。
- 応答に usage が無いときは、分かる項目だけを記録する(分からない項目は NULL)。
- 入力トークン(input_tokens)はキャッシュの読み書きを含まない数で記録する(Claude の usage と同じ。
  OpenAI・Gemini はキャッシュの分を含む数を返すので、キャッシュの分を引いて記録する)。
- 概算費用は Claude についてだけ、下の単価表で計算する。単価表に無いモデルは Web 検索の分だけを数える。
  OpenAI・Gemini・DeepL・Google 翻訳はトークン数・文字数だけを表示する(料金は契約やプランで変わるため)。
- OpenAI 互換 API(openai_compat)は、単価(NEWS_OPENAI_COMPAT_PRICE_IN / _OUT)を設定したときだけ概算する
  (キャッシュから読んだ入力も入力の単価で数える)。設定がなければ「—」。
"""
from __future__ import annotations

import functools
import inspect
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone

from .db import Database, now_iso

log = logging.getLogger(__name__)

JST = timezone(timedelta(hours=9))
# 記録を残す日数(jobs の定期処理で古いものを消す)
RETENTION_DAYS = 400

# 機能のキー → 管理画面での表示名(並び順もこの順)
FEATURES = {
    "recommend": "おすすめの AI 判定",
    "profile": "興味プロファイルの書き直し",
    "title_translate": "見出しの翻訳",
    "body_translate": "本文の翻訳",
    "vuln": "脆弱性の要約",
    "web_search": "Web 検索",
    "summary": "要点",
    "digest": "未読ダイジェスト",
    "page_rule": "ページ監視の読み取り方",
}
SERVICES = {"claude": "Claude", "openai": "OpenAI", "gemini": "Gemini", "deepl": "DeepL", "google": "Google 翻訳",
            "openai_compat": "OpenAI 互換"}


# --- 単価表(Claude のみ) --------------------------------------------------------
#
# 出典: Anthropic 公式の料金ページ https://platform.claude.com/docs/en/about-claude/pricing
#       (「Model pricing」の表と「Web search tool」の項。2026-12-19 に確認)。claude-api スキルのモデル表とも一致。
# 単位は USD / 100 万トークン。標準(グローバル)料金で、Batch・高速モード・US 限定推論(1.1 倍)などは考えない。
# キャッシュの書き込みは 5 分と 1 時間で単価が違う(このアプリは 5 分のキャッシュだけを使う)。

@dataclass(frozen=True)
class Price:
    input: float
    cache_write_5m: float
    cache_write_1h: float
    cache_read: float
    output: float


_OPUS_45_50 = Price(5, 6.25, 10, 0.50, 25)
CLAUDE_PRICES: dict[str, Price] = {
    "claude-fable-5-2": Price(8, 10, 16, 0.20, 40),
    "claude-mythos-5-2": Price(8, 10, 16, 0.20, 40),
    "claude-fable-5-1": Price(10, 12.50, 20, 0.25, 50),
    "claude-mythos-5-1": Price(10, 12.50, 20, 0.25, 50),
    "claude-fable-5": Price(10, 12.50, 20, 1, 50),
    "claude-mythos-5": Price(10, 12.50, 20, 1, 50),
    "claude-opus-5-5": Price(4, 5, 8, 0.20, 20),
    "claude-opus-5": _OPUS_45_50,
    "claude-opus-4-8": _OPUS_45_50,
    "claude-opus-4-7": _OPUS_45_50,
    "claude-opus-4-6": _OPUS_45_50,
    "claude-opus-4-5": _OPUS_45_50,
    "claude-sonnet-5-5": Price(2, 2.50, 4, 0.10, 10),
    "claude-sonnet-5": Price(2, 2.50, 4, 0.20, 10),
    "claude-sonnet-4-6": Price(3, 3.75, 6, 0.30, 15),
    "claude-sonnet-4-5": Price(3, 3.75, 6, 0.30, 15),
    "claude-haiku-5-5": Price(0.10, 0.125, 0.20, 0.01, 0.50),
    "claude-haiku-4-5": Price(1, 1.25, 2, 0.10, 5),
}
# Claude Haiku 5.5 は入力(キャッシュの読み書きを含む)が 10 万トークンを超える要求だけ高い単価になる
LONG_PROMPT_TOKENS = 100_000
CLAUDE_LONG_PRICES: dict[str, Price] = {
    "claude-haiku-5-5": Price(0.50, 0.625, 1, 0.05, 2.50),
}
# Web 検索は 1,000 回で $10(失敗した検索は課金されない)
WEB_SEARCH_USD = 0.01

_DATE_SUFFIX = re.compile(r"-\d{8}$")


def price_for(model: str | None, long_prompt: bool = False) -> Price | None:
    if not model:
        return None
    m = _DATE_SUFFIX.sub("", model.strip().lower())
    if long_prompt and m in CLAUDE_LONG_PRICES:
        return CLAUDE_LONG_PRICES[m]
    return CLAUDE_PRICES.get(m)


def claude_cost(model: str | None, *, input_tokens=0, output_tokens=0, cache_read=0, cache_write=0,
                cache_write_1h=0, web_searches=0, long_prompt: bool = False) -> float | None:
    """Claude の概算費用(USD)。単価表に無いモデルは None。"""
    p = price_for(model, long_prompt)
    if p is None:
        return None
    w1h = min(cache_write_1h or 0, cache_write or 0)
    w5m = (cache_write or 0) - w1h
    return ((input_tokens or 0) * p.input + (output_tokens or 0) * p.output + (cache_read or 0) * p.cache_read
            + w5m * p.cache_write_5m + w1h * p.cache_write_1h) / 1_000_000 + (web_searches or 0) * WEB_SEARCH_USD


# --- 記録 ---------------------------------------------------------------------

_current: ContextVar[tuple | None] = ContextVar("kiji_ai_usage", default=None)


def tracked(feature: str):
    """関数の中で呼んだ API を feature として記録する。関数の引数 db と user_id(あれば)を使う。"""
    def deco(fn):
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                bound = sig.bind_partial(*args, **kwargs)
                db = bound.arguments.get("db")
                uid = bound.arguments.get("user_id")
            except TypeError:
                db, uid = None, None
            token = _current.set((db, feature, uid) if isinstance(db, Database) else None)
            try:
                return fn(*args, **kwargs)
            finally:
                _current.reset(token)
        return wrapper
    return deco


def record(service: str, model: str | None = None, *, input_tokens=None, output_tokens=None, cache_read=None,
           cache_write=None, cache_write_1h=None, web_searches=None, chars=None) -> None:
    """1 回の呼び出しを記録する(@tracked の中でだけ。失敗しても例外を出さない)。"""
    ctx = _current.get()
    if ctx is None:
        return
    db, feature, user_id = ctx
    try:
        db.execute(
            """INSERT INTO ai_usage(at, feature, service, model, user_id, input_tokens, output_tokens,
                                    cache_read_tokens, cache_write_tokens, cache_write_1h_tokens, web_searches, chars)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (now_iso(), feature, service, (model or "")[:100], user_id, _int(input_tokens), _int(output_tokens),
             _int(cache_read), _int(cache_write), _int(cache_write_1h), _int(web_searches), _int(chars)),
        )
        # 使えたので、設定画面に出しているキーのエラーを消す
        db.execute("UPDATE user_ai_keys SET last_error = NULL, last_error_at = NULL "
                   "WHERE user_id = ? AND service = ? AND last_error IS NOT NULL", (user_id, service))
    except Exception as e:
        log.warning("AI usage record failed: %s", e)


# キーが受け付けられなかった・残高や契約の上限に達したことを表す HTTP の状態コード(456 は DeepL の上限)
KEY_ERRORS = {
    401: "API キーが受け付けられませんでした", 403: "API キーに必要な権限がないか、受け付けられませんでした",
    402: "残高が足りないか、支払いの設定が必要です", 456: "契約の利用上限に達しました",
}
_BAD_KEY_RE = re.compile(r"API_KEY_INVALID|API key not valid", re.I)      # Google 翻訳・Gemini は 400 で返す
_NO_CREDIT_RE = re.compile(r"credit balance is too low", re.I)            # Claude は 400 で返す


def key_error(service: str, status: int | None, text: str = "") -> bool:
    """API キーが原因の失敗なら、そのキーの持ち主の設定画面に出すために記録して True を返す(応答の本文は残さない)。"""
    if status == 400 and _BAD_KEY_RE.search(text):
        status = 401
    elif status == 400 and _NO_CREDIT_RE.search(text):
        status = 402
    if status not in KEY_ERRORS:
        return False
    ctx = _current.get()
    if ctx is not None:
        try:
            ctx[0].execute("UPDATE user_ai_keys SET last_error = ?, last_error_at = ? WHERE user_id = ? AND service = ?",
                           (f"{KEY_ERRORS[status]}(HTTP {status})", now_iso(), ctx[2], service))
        except Exception as e:
            log.warning("API key error record failed: %s", e)
    return True


@contextmanager
def claude_key_errors():
    """Claude の SDK の呼び出しを囲む。キーが原因の失敗を key_error で記録して、例外はそのまま出す。"""
    try:
        yield
    except Exception as e:
        key_error("claude", getattr(e, "status_code", None), str(e))
        raise


def _int(v) -> int | None:
    # bool は int の一種なので除く(テストのモックなどで紛れ込んでも数えない)
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    return None


def claude(resp, model: str | None) -> None:
    """Claude API の応答(SDK のオブジェクト)から usage を読んで記録する。"""
    try:
        u = getattr(resp, "usage", None)
        served = getattr(resp, "model", None)
        # サーバー側のフォールバックで別のモデルが応答した場合は、応答のモデルを記録する
        model = served if isinstance(served, str) and served else model
        cc = getattr(u, "cache_creation", None) if u is not None else None
        stu = getattr(u, "server_tool_use", None) if u is not None else None
        kw = dict(
            input_tokens=getattr(u, "input_tokens", None),
            output_tokens=getattr(u, "output_tokens", None),
            cache_read=getattr(u, "cache_read_input_tokens", None),
            cache_write=getattr(u, "cache_creation_input_tokens", None),
            cache_write_1h=getattr(cc, "ephemeral_1h_input_tokens", None) if cc is not None else None,
            web_searches=getattr(stu, "web_search_requests", None) if stu is not None else None,
        )
    except Exception as e:
        log.warning("AI usage parse failed: %s", e)
        kw = {}
    record("claude", model, **kw)


def openai(data: dict, model: str | None) -> None:
    """OpenAI Responses API の応答(JSON)から usage を読んで記録する。"""
    try:
        u = data.get("usage") or {}
        served = data.get("model")
        cached = (u.get("input_tokens_details") or {}).get("cached_tokens")
        # OpenAI の input_tokens はキャッシュから読んだ分(cached_tokens)を含むので、Claude と同じく分けて記録する
        kw = dict(input_tokens=_without_cached(u.get("input_tokens"), cached), output_tokens=u.get("output_tokens"),
                  cache_read=cached)
        model = served if isinstance(served, str) and served else model
    except Exception as e:
        log.warning("AI usage parse failed: %s", e)
        kw = {}
    record("openai", model, **kw)


def gemini(data: dict, model: str | None) -> None:
    """Gemini API の応答(JSON)から usageMetadata を読んで記録する(思考のトークンは出力に含める)。"""
    try:
        u = data.get("usageMetadata") or {}
        out = u.get("candidatesTokenCount")
        thoughts = u.get("thoughtsTokenCount")
        if isinstance(thoughts, int) and isinstance(out, int):
            out += thoughts
        elif isinstance(thoughts, int):
            out = thoughts
        served = data.get("modelVersion")
        cached = u.get("cachedContentTokenCount")
        # Gemini の promptTokenCount はキャッシュの分(cachedContentTokenCount)を含むので、分けて記録する
        kw = dict(input_tokens=_without_cached(u.get("promptTokenCount"), cached), output_tokens=out,
                  cache_read=cached)
        model = served if isinstance(served, str) and served else model
    except Exception as e:
        log.warning("AI usage parse failed: %s", e)
        kw = {}
    record("gemini", model, **kw)


def _without_cached(total, cached):
    """キャッシュの分を含む入力トークン数から、キャッシュの分を除く(どちらかが数でなければそのまま)。"""
    if _int(total) is not None and _int(cached) is not None:
        return max(0, total - cached)
    return total


def chars(service: str, texts: list[str]) -> None:
    """機械翻訳(DeepL・Google 翻訳)に送った文字数を記録する。"""
    try:
        n = sum(len(t) for t in texts)
    except Exception:
        n = None
    record(service, None, chars=n)


def purge(db: Database, days: int = RETENTION_DAYS) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()
    return db.execute("DELETE FROM ai_usage WHERE at < ?", (cutoff,))


# --- 集計 ---------------------------------------------------------------------

PERIODS = [("today", "今日", 1), ("7d", "過去 7 日", 7), ("30d", "過去 30 日", 30)]


def period_start(days: int, now: datetime | None = None) -> str:
    """日本時間の日付で区切った期間の始まり(UTC の ISO 文字列)。days=1 は今日の 0 時から。"""
    now = now or datetime.now(timezone.utc)
    start_day = now.astimezone(JST).date() - timedelta(days=days - 1)
    return datetime.combine(start_day, time(0), JST).astimezone(timezone.utc).isoformat()


def _blank() -> dict:
    return {"calls": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "searches": 0, "chars": 0,
            "cost": 0.0, "cost_calls": 0, "no_cost_calls": 0, "search_only_cost": 0.0, "models": set(), "no_usage": 0,
            "unpriced_calls": 0}


# --- openai_compat ---
def compat_cost(prices: tuple | None, *, input_tokens=0, output_tokens=0, cache_read=0) -> float | None:
    """OpenAI 互換 API の概算費用(USD)。単価が無ければ None。"""
    if not prices or (prices[0] is None and prices[1] is None):
        return None
    pin, pout = prices[0] or 0.0, prices[1] or 0.0
    return (((input_tokens or 0) + (cache_read or 0)) * pin + (output_tokens or 0) * pout) / 1_000_000


def compat_prices(settings) -> tuple | None:
    if settings is None:
        return None
    pin = getattr(settings, "openai_compat_price_in", None)
    pout = getattr(settings, "openai_compat_price_out", None)
    return None if pin is None and pout is None else (pin, pout)
# --- /openai_compat ---


def summary(db: Database, now: datetime | None = None, settings=None, user_id: int | None = None) -> list[dict]:
    """期間ごとに、機能別・利用者別の呼び出し回数・トークン数・Web 検索回数・文字数・概算費用をまとめる。

    user_id を渡すと、その利用者の分だけ(設定画面の「AI の API キー」)。"""
    prices = compat_prices(settings)  # --- openai_compat ---
    users = {r["id"]: r["username"] for r in db.query("SELECT id, username FROM users")}
    out = []
    for key, label, days in PERIODS:
        since = period_start(days, now)
        rows = db.query(
            """SELECT feature, service, model, user_id,
                      (COALESCE(input_tokens,0) + COALESCE(cache_read_tokens,0) + COALESCE(cache_write_tokens,0)) > ?
                        AS long_prompt,
                      COUNT(*) AS calls, SUM(input_tokens) AS input, SUM(output_tokens) AS output,
                      SUM(cache_read_tokens) AS cache_read, SUM(cache_write_tokens) AS cache_write,
                      SUM(cache_write_1h_tokens) AS cache_write_1h, SUM(web_searches) AS searches,
                      SUM(chars) AS chars,
                      SUM(CASE WHEN input_tokens IS NULL AND output_tokens IS NULL AND chars IS NULL THEN 1 ELSE 0 END)
                        AS no_usage
               FROM ai_usage WHERE at >= ? AND (? IS NULL OR user_id = ?)
               GROUP BY feature, service, model, user_id, long_prompt""",
            (LONG_PROMPT_TOKENS, since, user_id, user_id),
        )
        by_feature: dict[tuple, dict] = {}
        by_user: dict = {}
        total = _blank()
        for r in rows:
            cost = None
            search_only = 0.0
            if r["service"] == "claude":
                cost = claude_cost(r["model"], input_tokens=r["input"], output_tokens=r["output"],
                                   cache_read=r["cache_read"], cache_write=r["cache_write"],
                                   cache_write_1h=r["cache_write_1h"], web_searches=r["searches"],
                                   long_prompt=bool(r["long_prompt"]))
                if cost is None:
                    # 単価表に無いモデルでも、Web 検索の費用(モデルによらず 1 回 $0.01)は数える
                    search_only = (r["searches"] or 0) * WEB_SEARCH_USD
            # --- openai_compat ---
            elif r["service"] == "openai_compat" and prices:
                cost = compat_cost(prices, input_tokens=r["input"], output_tokens=r["output"],
                                   cache_read=r["cache_read"])
            # --- /openai_compat ---
            fkey = (r["feature"], r["service"])
            ukey = r["user_id"]
            for agg in (by_feature.setdefault(fkey, _blank()), by_user.setdefault(ukey, _blank()), total):
                agg["calls"] += r["calls"]
                agg["input"] += r["input"] or 0
                agg["output"] += r["output"] or 0
                agg["cache_read"] += r["cache_read"] or 0
                agg["cache_write"] += r["cache_write"] or 0
                agg["searches"] += r["searches"] or 0
                agg["chars"] += r["chars"] or 0
                agg["no_usage"] += r["no_usage"] or 0
                if r["model"]:
                    agg["models"].add(r["model"])
                if r["service"] == "openai_compat":  # --- openai_compat ---
                    if cost is not None:
                        agg["cost"] += cost
                        agg["cost_calls"] += r["calls"]
                    else:  # 単価が無い OpenAI 互換の呼び出し(合計に混ざると「一部概算なし」)
                        agg["unpriced_calls"] += r["calls"]
                elif r["service"] == "claude":
                    if cost is None:
                        agg["no_cost_calls"] += r["calls"]
                        agg["cost"] += search_only
                        agg["search_only_cost"] += search_only
                    else:
                        agg["cost"] += cost
                        agg["cost_calls"] += r["calls"]
        order = {k: i for i, k in enumerate(FEATURES)}
        features = []
        for (feature, service), agg in sorted(by_feature.items(),
                                              key=lambda kv: (order.get(kv[0][0], 99), kv[0][0], kv[0][1])):
            priced = "claude" if service == "openai_compat" and prices else service  # --- openai_compat ---
            features.append({"feature": feature, "label": FEATURES.get(feature, feature), "service": service,
                             "service_label": SERVICES.get(service, service), **_finish(agg, priced)})
        people = []
        for uid, agg in sorted(by_user.items(), key=lambda kv: (kv[0] is None, -kv[1]["cost"], -kv[1]["calls"])):
            name = users.get(uid, f"(削除された利用者 {uid})") if uid is not None else "(共通の処理)"
            people.append({"user_id": uid, "name": name, **_finish(agg, "claude" if agg["cost_calls"] or agg["no_cost_calls"] else "")})
        out.append({"key": key, "label": label, "since": since, "features": features, "users": people,
                    "total": _finish(total, "claude" if total["cost_calls"] or total["no_cost_calls"] else "")})
    return out


def _finish(agg: dict, service: str) -> dict:
    d = dict(agg)
    d["models"] = sorted(agg["models"])
    # 概算費用: Claude の呼び出しがあるときだけ。単価表に無いモデルだけなら「概算なし」
    # (Web 検索をしていれば、その分だけを「検索分のみ」として示す)
    if service != "claude":
        d["cost_label"] = "—"
    elif agg["cost_calls"] == 0 and not agg["search_only_cost"]:
        d["cost_label"] = "概算なし"
    else:
        d["cost_label"] = f"${agg['cost']:,.4f}" if agg["cost"] < 1 else f"${agg['cost']:,.2f}"
        if agg["cost_calls"] == 0:
            d["cost_label"] += "(検索分のみ)"
        elif agg["no_cost_calls"] or agg.get("unpriced_calls"):
            d["cost_label"] += "(一部概算なし)"
    return d
