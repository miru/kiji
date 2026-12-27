"""OpenAI 互換の Chat Completions API(Ollama・LM Studio・vLLM・llama.cpp server・OpenRouter など)で AI 機能を動かす。

recommend._create から呼ばれ、Claude の応答と同じ形(stop_reason・content[].text・usage・model)の
オブジェクトを返す。recommend._response_json や利用量の記録は、そのまま使える。

- API キーは利用者ごとに登録したもの(aikeys.py)。接続先は利用者には変えさせない。
- 接続先(NEWS_OPENAI_COMPAT_BASE_URL)は管理者が設定するもので、多くはサーバー自身・LAN・Tailscale 上にあるため、
  netguard(フィード取得用の SSRF 対策)は掛けない。その代わり、http(s) だけを受け付け、利用者情報(user:pass@)・
  クエリ・フラグメントを含む URL は設定の時点で拒否し(config.py)、リダイレクトは追わない。API キーは
  「接続先 + /chat/completions」への要求にだけ付けるので、ほかのホストへ送られることはない。
  平文の http の接続先では環境変数のプロキシを使わない(API キーをプロキシに見せないため)。
- 構造化出力(NEWS_OPENAI_COMPAT_JSON):
    schema      response_format: json_schema(strict)。サーバーが 400/422/501 で、しかもエラーの本文が
                response_format・JSON スキーマに触れているときだけ json_object、それも断られたら指示文だけ、の順に
                自動で切り替え、切り替えた方式で JSON を受け取れたらそれを覚えておく(プロセスごと)。
                ほかの 400(文脈長の超過・引数の誤りなど)は送り直さず、原因の分かる説明を付けてエラーにする。
    json_object response_format: json_object(断られたら指示文だけ)。スキーマは指示文に入れる。
    prompt      response_format を送らない。スキーマは指示文に入れる。
- 応答の文字列は、まずそのまま JSON として読み、読めなければ JSON の前の <think>…</think> やコードブロックの囲みを取り除いて
  JSON を取り出し、スキーマで
  最低限の検査をする(必須項目・型。配列の中の形が合わない要素は捨てる)。合わなければ解析失敗(None)と同じ扱い。
- Claude 専用の引数は送らない: effort は NEWS_OPENAI_COMPAT_REASONING を設定したときだけ reasoning_effort に、
  cache_control は無視する(system のブロックは連結して 1 つの system メッセージにする)。
- 待ち時間(NEWS_OPENAI_COMPAT_TIMEOUT)は 1 回の呼び出し全体(方式の切り替えによる送り直しを含む)の上限。
  時間切れ・接続できなかったときは、しばらく(待ち時間と同じ。60〜600 秒)呼び出さずにすぐ失敗にする。
- 利用量は usage.prompt_tokens / completion_tokens(prompt_tokens_details.cached_tokens)を
  サービス "openai_compat" として記録する。
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from . import usage
from .config import Settings

log = logging.getLogger(__name__)

LABEL = "OpenAI 互換"
JSON_MODES = ("schema", "json_object", "prompt")
REASONING_VALUES = ("none", "minimal", "low", "medium", "high")
MAX_TOKENS_PARAMS = ("max_tokens", "max_completion_tokens")
# 応答の大きさの上限(壊れたサーバーや誤った接続先から巨大な応答を受け取らないように)
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
# この状態コードで、しかもエラーの本文が response_format / JSON スキーマに触れているときだけ、
# 構造化出力に対応していないとみなして次の方式で送り直す(文脈長の超過などほかの 400 では送り直さない)
_FORMAT_REJECTED = {400, 422, 501}
_FORMAT_HINT_RE = re.compile(r"response[_ ]?format|json[_ ]?schema|json[_ ]?object|schema|structured[_ ]?output"
                             r"|guided[_ ]?json|grammar", re.I)
_MAXTOK_HINT_RE = re.compile(r"max_completion_tokens|max_tokens", re.I)
_UNSUPPORTED_RE = re.compile(r"unsupported|not supported|unrecognized|unknown|not allowed|extra (?:fields|inputs)"
                             r"|not permitted|invalid", re.I)
_REASONING_HINT_RE = re.compile(r"reasoning[_ ]?effort", re.I)
_CONTEXT_HINT_RE = re.compile(r"context[_ ]?(?:length|window|size)|maximum context|too many tokens|prompt is too long"
                              r"|input is too long|num_ctx|exceeds? the (?:maximum|max)", re.I)
_MODEL_HINT_RE = re.compile(r"model[^.\n]{0,80}(?:not found|does not exist|not exist|unknown|invalid)|model_not_found"
                            r"|no such model|unknown model|invalid model", re.I)
# 時間切れ・接続できなかったあと、この秒数(待ち時間の上限と同じ。最短 60 秒・最長 600 秒)は呼び出さずにすぐ失敗にする。
# 定期処理(見出しの翻訳・脆弱性の要約・利用者ごとのおすすめ判定)が、止まったサーバーを相手に
# 1 回ずつ待ち時間の上限まで待ち続けないように
_COOLDOWN_MIN, _COOLDOWN_MAX = 60.0, 600.0

_mode_lock = threading.Lock()
# (接続先, モデル) → うまくいった構造化出力の方式
_learned_mode: dict[tuple[str, str], str] = {}
# 接続先 → 呼び出しを控える期限(time.monotonic())
_down_until: dict[str, float] = {}


class OpenAICompatError(Exception):
    """接続や応答の失敗(利用者に見せてよい短い説明。API キーや応答本文は含めない)。"""


def configured(settings: Settings) -> bool:
    return bool(getattr(settings, "openai_compat_base_url", "") and getattr(settings, "openai_compat_model", ""))


def active(settings: Settings) -> bool:
    """AI 機能(recommend._create)を OpenAI 互換 API で動かす設定か。"""
    return getattr(settings, "ai_provider", "claude") == "openai_compat"


def base_host(settings: Settings) -> str:
    try:
        return urlsplit(settings.openai_compat_base_url).netloc
    except ValueError:
        return ""


def describe(settings: Settings) -> dict:
    """管理画面・設定画面に出す、いま使っている AI の説明。"""
    if active(settings):
        return {"provider": "openai_compat", "label": LABEL, "model": settings.openai_compat_model,
                "host": base_host(settings), "enabled": bool(settings.ai_enabled)}
    return {"provider": "claude", "label": "Claude", "model": settings.anthropic_model, "host": "",
            "enabled": bool(settings.ai_enabled)}


# --- HTTP --------------------------------------------------------------------

def http_client(settings: Settings) -> httpx.Client:
    """テストで差し替えられるように関数にしておく。リダイレクトは追わない。
    待ち時間は要求ごとに、呼び出し全体の残り時間から決める(_post_once)。"""
    timeout = max(1.0, float(settings.openai_compat_timeout or 300))
    plain_http = settings.openai_compat_base_url.lower().startswith("http://")
    return httpx.Client(timeout=httpx.Timeout(timeout, connect=min(15.0, timeout)), follow_redirects=False,
                        trust_env=not plain_http)


def endpoint(settings: Settings) -> str:
    return settings.openai_compat_base_url.rstrip("/") + "/chat/completions"


class _FormatRejected(Exception):
    pass


class _Unreachable(OpenAICompatError):
    """時間切れ・接続できない(しばらく呼び出しを控える)。"""


class CallTimeout(_Unreachable):
    """呼び出しの期限までに応答が返らなかった。"""


_TIMEOUT_MSG = "OpenAI 互換 API の応答が時間内に返りませんでした。"


def _call_timeout(settings: Settings) -> float:
    return max(1.0, float(settings.openai_compat_timeout or 300))


def _redact(settings: Settings, text: str) -> str:
    if settings.openai_compat_api_key:  # 応答が API キーをそのまま返してきてもログ・メッセージに残さない
        text = text.replace(settings.openai_compat_api_key, "***")
    return text


def _error_message(settings: Settings, status: int, text: str) -> str:
    """HTTP エラーの、利用者に見せてよい説明(サーバーの応答本文はそのまま出さず、分かる原因だけを示す)。"""
    head = f"OpenAI 互換 API がエラーを返しました(HTTP {status})。"
    if status in (401, 403):
        return head + "API キーを確認してください(設定の「AI の API キー」)。"
    if _MAXTOK_HINT_RE.search(text) and (_UNSUPPORTED_RE.search(text) or "max_completion_tokens" in text.lower()):
        other = "max_tokens" if settings.openai_compat_max_tokens_param == "max_completion_tokens" else "max_completion_tokens"
        return head + (f"出力の上限(max_tokens など)の指定が受け付けられませんでした。NEWS_OPENAI_COMPAT_MAX_TOKENS_PARAM={other} にするか、"
                       "NEWS_OPENAI_COMPAT_MAX_TOKENS=0 にしてください。")
    if _REASONING_HINT_RE.search(text):
        return head + "reasoning_effort を受け付けていません。NEWS_OPENAI_COMPAT_REASONING を空にしてください。"
    if _CONTEXT_HINT_RE.search(text):
        return head + ("入力がモデルの文脈長を超えています。サーバー側で文脈長を大きくしてください"
                       "(Ollama なら OLLAMA_CONTEXT_LENGTH か Modelfile の num_ctx)。")
    if status == 404 or _MODEL_HINT_RE.search(text):
        return head + "接続先の URL(/v1 まで)とモデル名(NEWS_OPENAI_COMPAT_MODEL)を確認してください。"
    if status == 429:
        return head + "混み合っているか、利用の上限に達しています。しばらくしてから試してください。"
    if status >= 500:
        return head + "サーバー側の問題です。サーバーのログを確認してください。"
    return head + "詳しくはサーバーのログを確認してください。"


def _is_format_rejection(status: int, text: str, body: dict) -> bool:
    """response_format(構造化出力)を断られたか。ほかの原因(出力上限の引数・reasoning_effort・文脈長・モデル名)
    がはっきりしているときは違う。"""
    if "response_format" not in body or status not in _FORMAT_REJECTED:
        return False
    if (_MAXTOK_HINT_RE.search(text) or _REASONING_HINT_RE.search(text) or _CONTEXT_HINT_RE.search(text)
            or _MODEL_HINT_RE.search(text)):
        return False
    return bool(_FORMAT_HINT_RE.search(text))


def _post_once(settings: Settings, body: dict, deadline: float) -> dict:
    """1 回の要求。httpx の各段階の待ち時間は呼び出し全体の期限(deadline)までの残り。
    呼び出し元は期限で待つのをやめる(_post)。このスレッド自体も、本文を少しずつ送り続けるサーバーなどで
    いつまでも残らないように、期限からさらに待ち時間の上限を過ぎたら読むのをやめる
    (その手前で読み終えた遅い応答は、利用量を記録するために最後まで読む)。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CallTimeout(_TIMEOUT_MSG)
    give_up = deadline + _call_timeout(settings)
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if settings.openai_compat_api_key:
        headers["Authorization"] = f"Bearer {settings.openai_compat_api_key}"
    timeout = httpx.Timeout(remaining, connect=min(15.0, remaining))
    try:
        with http_client(settings) as c:
            with c.stream("POST", endpoint(settings), headers=headers, json=body, timeout=timeout) as r:
                status = r.status_code
                chunks, size = [], 0
                for chunk in r.iter_bytes():
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise OpenAICompatError("OpenAI 互換 API の応答が大きすぎます。")
                    if time.monotonic() > give_up:
                        raise httpx.ReadTimeout("deadline exceeded")
                    chunks.append(chunk)
                raw = b"".join(chunks)
    except httpx.TimeoutException:
        log.warning("OpenAI-compatible API timed out (%s)", base_host(settings))
        raise CallTimeout(_TIMEOUT_MSG) from None
    except httpx.HTTPError as e:
        log.warning("OpenAI-compatible API request failed (%s): %s", base_host(settings), type(e).__name__)
        raise _Unreachable("OpenAI 互換 API に接続できませんでした。") from None
    if 300 <= status < 400:
        # リダイレクト先には送らない(API キーを別のホストに渡さないため)
        log.warning("OpenAI-compatible API returned a redirect (HTTP %s); not followed", status)
        raise OpenAICompatError(f"OpenAI 互換 API がリダイレクトを返しました(HTTP {status})。接続先の URL を確認してください。")
    if status >= 400:
        text = _redact(settings, raw[:4000].decode("utf-8", "replace"))
        # キーが原因のときの本文は、キーの一部を含むことがあるので、ログに出さない
        bad_key = usage.key_error("openai_compat", status)
        log.warning("OpenAI-compatible API HTTP %s: %s", status, "(API key error)" if bad_key else text[:500])
        if _is_format_rejection(status, text, body):
            raise _FormatRejected(status, text)
        raise OpenAICompatError(_error_message(settings, status, text))
    try:
        data = json.loads(raw)
    except ValueError:
        raise OpenAICompatError("OpenAI 互換 API の応答を読み取れませんでした。") from None
    if not isinstance(data, dict):
        raise OpenAICompatError("OpenAI 互換 API の応答を読み取れませんでした。")
    return data


def _post(settings: Settings, body: dict, deadline: float) -> dict:
    """_post_once を別のスレッドで動かし、期限が来たら待つのをやめる(接続・送信・待機・受信のどの段階でも、
    呼び出し全体が NEWS_OPENAI_COMPAT_TIMEOUT を超えないように)。置き去りにしたスレッドも httpx の待ち時間で
    終わる。期限の後に応答が届いたら、費用がかかった分として利用量だけ記録する。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CallTimeout(_TIMEOUT_MSG)
    box: dict = {}
    lock = threading.Lock()
    done = threading.Event()

    def work():
        try:
            box["data"] = _post_once(settings, body, deadline)
        except BaseException as e:  # noqa: BLE001 呼び出し元のスレッドで出し直す
            box["error"] = e
        with lock:
            done.set()
            late = box.get("abandoned", False)
        if late and "data" in box:
            record_usage(box["data"], settings.openai_compat_model)

    ctx = contextvars.copy_context()  # 利用量の記録(@usage.tracked)の文脈を引き継ぐ
    threading.Thread(target=ctx.run, args=(work,), name="openai-compat", daemon=True).start()
    done.wait(remaining + 0.2)
    with lock:
        if not done.is_set():
            box["abandoned"] = True
            log.warning("OpenAI-compatible API call exceeded the deadline (%s)", base_host(settings))
            raise CallTimeout(_TIMEOUT_MSG)
    if "error" in box:
        raise box["error"]
    return box["data"]


# --- 応答 ---------------------------------------------------------------------

@dataclass
class _Text:
    text: str
    type: str = "text"


@dataclass
class CompatResponse:
    """Claude の Message に似せた応答(recommend._response_json が読める形)。"""
    stop_reason: str
    content: list
    model: str
    usage: dict = field(default_factory=dict)
    data: dict | None = None


_REASONING_TAG_RE = re.compile(r"[{\[]|<(think|thinking|reasoning)>|</(?:think|thinking|reasoning)>", re.I)
_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.S)


def _strip_reasoning_prefix(text: str) -> str:
    """JSON が始まる前(最初の { か [ より前)にある思考(<think>…</think>、閉じタグだけ残った思考)を除く。
    JSON の値の中の "</think>" などの文字列には触れない。"""
    pos = 0
    while True:
        m = _REASONING_TAG_RE.search(text, pos)
        if m is None or m.group(0) in "{[":
            return text[pos:]
        if m.group(1):  # 開きタグ: 対応する閉じタグの後ろまで飛ばす(中の { や [ は思考の一部)
            close = re.search(r"</%s>" % m.group(1), text[m.end():], re.I)
            if close is None:  # 閉じていない思考の後ろには使える JSON は無いとみなす(途中で切れた応答など)
                return text[m.end():]
            pos = m.end() + close.end()
        else:  # 閉じタグだけ(開きタグはテンプレート側で消えている): その前は思考
            pos = m.end()


def _loads(text: str):
    try:
        return json.loads(text), True
    except (ValueError, RecursionError):
        return None, False


def extract_json(text: str | None):
    """モデルの出力から JSON の値を取り出す(<think> やコードブロックの囲み、前後の説明文を除く)。失敗は None。
    まず全体をそのまま JSON として読む(値の中に "</think>" などがあっても壊さない)。"""
    if not text:
        return None
    raw = text.strip()
    value, ok = _loads(raw)
    if ok:
        return value
    t = _strip_reasoning_prefix(text).strip()
    for c in [t, *(m.strip() for m in _FENCE_RE.findall(t))]:
        value, ok = _loads(c)
        if ok:
            return value
    # 前後に説明文がある場合: 最初の { または [ から読めるところまで
    dec = json.JSONDecoder()
    for i, ch in enumerate(t):
        if ch in "{[":
            try:
                value, _ = dec.raw_decode(t, i)
                return value
            except (ValueError, RecursionError):
                continue
    return None


class SchemaMismatch(ValueError):
    pass


def conform(value, schema: dict, lenient: bool = False):
    """JSON スキーマ(このアプリで使う範囲: type・properties・required・items・enum・additionalProperties)に
    合わせた値を返す。整数の文字列などは直す。配列の要素で合わないものは捨てる。直せなければ SchemaMismatch。
    lenient(サーバーがスキーマを強制しない json_object / prompt のとき): 文字列の null は ""、配列の null は [] にする。"""
    if not isinstance(schema, dict) or not schema:
        return value
    typ = schema.get("type")
    if isinstance(typ, list):
        for t in typ:
            try:
                return conform(value, {**schema, "type": t}, lenient)
            except SchemaMismatch:
                continue
        raise SchemaMismatch(f"none of {typ}")
    if "enum" in schema and value not in schema["enum"]:
        raise SchemaMismatch("enum")
    if typ == "object":
        if not isinstance(value, dict):
            raise SchemaMismatch("object expected")
        props = schema.get("properties") or {}
        out = {}
        for k, v in value.items():
            if k in props:
                out[k] = conform(v, props[k], lenient)
            elif schema.get("additionalProperties", True) is not False:
                out[k] = v
        for k in schema.get("required") or []:
            if k not in out:
                raise SchemaMismatch(f"missing {k}")
        return out
    if lenient and value is None and typ in ("string", "array"):
        value = "" if typ == "string" else []
    if typ == "array":
        if not isinstance(value, list):
            raise SchemaMismatch("array expected")
        item_schema = schema.get("items") or {}
        out = []
        for v in value:
            try:
                out.append(conform(v, item_schema, lenient))
            except SchemaMismatch:
                continue
        return out
    if typ == "string":
        if isinstance(value, str):
            return value
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
        raise SchemaMismatch("string expected")
    if typ == "integer":
        if isinstance(value, bool):
            raise SchemaMismatch("integer expected")
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and re.fullmatch(r"\s*-?\d{1,12}\s*", value):
            return int(value)
        raise SchemaMismatch("integer expected")
    if typ == "number":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                pass
        raise SchemaMismatch("number expected")
    if typ == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            return value.strip().lower() == "true"
        raise SchemaMismatch("boolean expected")
    if typ == "null":
        if value is None:
            return None
        raise SchemaMismatch("null expected")
    return value


def _message_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # 部分の配列で返すサーバーもある
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") in (None, "text", "output_text"))
    return ""


def _to_response(data: dict, settings: Settings, schema: dict, lenient: bool = False) -> CompatResponse:
    served = data.get("model")
    model = served if isinstance(served, str) and served else settings.openai_compat_model
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise OpenAICompatError("OpenAI 互換 API の応答を読み取れませんでした(choices がありません)。")
    choice = choices[0]
    message = choice.get("message")
    if message is None:
        message = {}
    if not isinstance(message, dict):
        raise OpenAICompatError("OpenAI 互換 API の応答を読み取れませんでした(message の形が違います)。")
    finish = choice.get("finish_reason")
    u = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    if message.get("refusal"):
        return CompatResponse("refusal", [], model, u)
    if finish == "length":
        return CompatResponse("max_tokens", [], model, u)
    if finish == "content_filter":
        return CompatResponse("refusal", [], model, u)
    value = extract_json(_message_text(message))
    parsed = None
    if value is None:
        log.warning("OpenAI-compatible response was not valid JSON")
    else:
        try:
            parsed = conform(value, schema, lenient)
        except SchemaMismatch as e:
            log.warning("OpenAI-compatible response did not match the schema: %s", e)
    text = json.dumps(parsed, ensure_ascii=False) if parsed is not None else ""
    return CompatResponse("end_turn", [_Text(text)], model, u, parsed)


def record_usage(data: dict, model: str | None) -> None:
    try:
        u = data.get("usage") or {}
        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens")
        served = data.get("model")
        kw = dict(input_tokens=usage._without_cached(u.get("prompt_tokens"), cached),
                  output_tokens=u.get("completion_tokens"), cache_read=cached)
        model = served if isinstance(served, str) and served else model
    except Exception as e:
        log.warning("AI usage parse failed: %s", e)
        kw = {}
    usage.record("openai_compat", model, **kw)


# --- 呼び出し -----------------------------------------------------------------

def _system_text(system) -> str:
    if isinstance(system, str):
        return system
    parts = []
    for b in system or []:
        if isinstance(b, dict):
            parts.append(str(b.get("text", "")))
        else:
            parts.append(str(getattr(b, "text", "")))
    return "\n\n".join(p for p in parts if p)


def _schema_instruction(schema: dict) -> str:
    return ("\n\n出力は次の JSON スキーマに従う JSON だけにしてください。説明文・コードブロック・思考過程は書かないでください。\n"
            "<json_schema>\n" + json.dumps(schema, ensure_ascii=False) + "\n</json_schema>")


def _body(settings: Settings, system: str, user_text: str, schema: dict, mode: str, effort: str | None,
          name: str) -> dict:
    sys_text = system + (_schema_instruction(schema) if mode != "schema" else "\n\n出力は JSON だけにしてください。")
    body: dict = {
        "model": settings.openai_compat_model,
        "messages": [{"role": "system", "content": sys_text}, {"role": "user", "content": user_text}],
        "stream": False,
    }
    if mode == "schema":
        body["response_format"] = {"type": "json_schema",
                                   "json_schema": {"name": name, "schema": schema, "strict": True}}
    elif mode == "json_object":
        body["response_format"] = {"type": "json_object"}
    if settings.openai_compat_max_tokens > 0:
        param = getattr(settings, "openai_compat_max_tokens_param", "max_tokens")
        body[param if param in MAX_TOKENS_PARAMS else "max_tokens"] = settings.openai_compat_max_tokens
    reasoning = settings.openai_compat_reasoning
    if reasoning == "auto" and effort:
        body["reasoning_effort"] = effort
    elif reasoning in REASONING_VALUES:
        body["reasoning_effort"] = reasoning
    return body


def _modes(settings: Settings) -> list[str]:
    start = settings.openai_compat_json if settings.openai_compat_json in JSON_MODES else "schema"
    with _mode_lock:
        learned = _learned_mode.get((settings.openai_compat_base_url, settings.openai_compat_model))
    if learned and JSON_MODES.index(learned) > JSON_MODES.index(start):
        start = learned
    return list(JSON_MODES[JSON_MODES.index(start):])


def reset_learned_modes() -> None:
    with _mode_lock:
        _learned_mode.clear()
        _down_until.clear()


def _check_cooldown(settings: Settings) -> None:
    with _mode_lock:
        until = _down_until.get(settings.openai_compat_base_url, 0.0)
    left = until - time.monotonic()
    if left > 0:
        raise OpenAICompatError("OpenAI 互換 API が直前に応答しなかったため、呼び出しを控えています"
                                f"(あと約 {int(left) + 1} 秒)。")


def _mark_down(settings: Settings) -> None:
    pause = min(_COOLDOWN_MAX, max(_COOLDOWN_MIN, _call_timeout(settings)))
    with _mode_lock:
        _down_until[settings.openai_compat_base_url] = time.monotonic() + pause


def create(settings: Settings, system, user_text: str, schema: dict, effort: str | None = None,
           name: str = "kiji_response", timeout: float | None = None) -> CompatResponse:
    """Chat Completions を呼んで CompatResponse を返す。失敗は OpenAICompatError(期限切れは CallTimeout)。
    構造化出力の方式を切り替えて送り直す場合も含めて、呼び出し全体で NEWS_OPENAI_COMPAT_TIMEOUT を超えない。
    timeout を渡すと、この呼び出しだけ期限をそれより短くする(ページ監視など、処理全体に時間の上限がある呼び出し元)。
    短くした期限で時間切れになったときは、接続先が応答しないとはみなさない(ほかの機能の呼び出しを控えない)。"""
    if not configured(settings):
        raise OpenAICompatError("OpenAI 互換 API の接続先またはモデルが設定されていません。")
    _check_cooldown(settings)
    limit = _call_timeout(settings)
    shortened = timeout is not None and timeout < limit
    deadline = time.monotonic() + (max(0.0, timeout) if shortened else limit)
    name = re.sub(r"[^A-Za-z0-9_-]", "_", name)[:64] or "kiji_response"
    sys_text = _system_text(system)
    modes = _modes(settings)
    for i, mode in enumerate(modes):
        try:
            data = _post(settings, _body(settings, sys_text, user_text, schema, mode, effort, name), deadline)
        except _FormatRejected as e:
            if i + 1 < len(modes):
                log.info("OpenAI-compatible API rejected response_format=%s (HTTP %s); retrying with %s",
                         mode, e.args[0], modes[i + 1])
                continue
            raise OpenAICompatError(_error_message(settings, e.args[0], e.args[1])) from None  # pragma: no cover
        except _Unreachable as e:
            if not (shortened and isinstance(e, CallTimeout)):
                _mark_down(settings)
            raise
        record_usage(data, settings.openai_compat_model)
        resp = _to_response(data, settings, schema, lenient=(mode != "schema"))
        if i > 0 and resp.data is not None:
            # 切り替えた方式は、その方式で JSON を受け取れたときだけ覚える(1 回きりの失敗で格下げしない)
            with _mode_lock:
                _learned_mode[(settings.openai_compat_base_url, settings.openai_compat_model)] = mode
        return resp
    raise OpenAICompatError("OpenAI 互換 API を呼び出せませんでした。")  # pragma: no cover


def chat_json(settings: Settings, system, user_text: str, schema: dict, name: str = "kiji_response") -> dict | None:
    """create を呼び、スキーマに合った JSON(dict)を返す。拒否・打ち切り・解析失敗は None。"""
    resp = create(settings, system, user_text, schema, None, name)
    if resp.stop_reason != "end_turn":
        log.warning("OpenAI-compatible response stopped: %s", resp.stop_reason)
        return None
    return resp.data if isinstance(resp.data, dict) else None
