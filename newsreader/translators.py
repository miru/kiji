"""翻訳サービスごとの呼び出し(Claude・DeepL・Google 翻訳・OpenAI・Gemini・OpenAI 互換)。

Claude は既存の anthropic SDK を使い、ほかは HTTP API を直接呼ぶ。
- 大規模言語モデル(Claude・OpenAI・Gemini・OpenAI 互換 API): 指示文と JSON スキーマで見出し・本文を訳させる。
  OpenAI 互換は openai_compat.py(Ollama などの Chat Completions API)を使う。
- 機械翻訳(DeepL・Google 翻訳): 見出しはテキストとして、本文は HTML のタグを保ったまま訳す。
API キーは利用者ごとに登録したもの(settings は aikeys.for_user の結果)を使い、ログやエラー表示には出さない。
"""
from __future__ import annotations

import copy
import html as htmllib
import json
import logging
import re

import httpx
from lxml import html as lxml_html

from . import netguard, openai_compat, recommend, usage
from .config import Settings

log = logging.getLogger(__name__)

PROVIDERS = [
    ("claude", "Claude"),
    ("deepl", "DeepL"),
    ("google", "Google 翻訳"),
    ("openai", "OpenAI"),
    ("gemini", "Gemini"),
    ("openai_compat", "OpenAI 互換"),  # --- openai_compat ---
]
LABELS = dict(PROVIDERS)
LLM_PROVIDERS = {"claude", "openai", "gemini", "openai_compat"}

# 1 リクエストの上限(DeepL は 128 KiB、Google 翻訳 Basic は 100K バイト)より少し小さく区切る
_DEEPL_MAX_BYTES = 100_000
_GOOGLE_MAX_BYTES = 80_000
_GOOGLE_MAX_SEGMENTS = 128
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_GEMINI_MODEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class TranslateError(Exception):
    """利用者に見せてよい短い説明を持つ翻訳の失敗。"""


def configured(settings: Settings, name: str) -> bool:
    if name == "claude":
        # Claude の API キーがあり、AI が有効なとき。AI 機能を OpenAI 互換 API で動かしているときは
        # recommend._create が Claude に送らないので、Claude では訳せない
        return bool(settings.ai_enabled) and not openai_compat.active(settings)
    if name == "deepl":
        return bool(settings.deepl_api_key)
    if name == "google":
        return bool(settings.google_translate_api_key)
    if name == "openai":
        return bool(settings.openai_api_key)
    if name == "gemini":
        return bool(settings.gemini_api_key)
    if name == "openai_compat":  # --- openai_compat ---
        return openai_compat.configured(settings)
    return False


def available(settings: Settings) -> list[str]:
    return [name for name, _ in PROVIDERS if configured(settings, name)]


# --- HTTP --------------------------------------------------------------------

def http_client() -> httpx.Client:
    """テストで差し替えられるように関数にしておく。接続先は各サービスの決まった API だけ。"""
    netguard.install_log_redaction()  # httpx のログに URL の中の秘密の値を出さない
    return httpx.Client(timeout=httpx.Timeout(300.0, connect=15.0), follow_redirects=False)


def _scrub_error_text(text: str, headers: dict | None) -> str:
    """エラー応答本文をログに書く前に API キー等の秘密を伏せる。"""
    out = netguard.redact(text[:300])
    for v in (headers or {}).values():
        secret = str(v).strip()
        for token in (secret, secret.split()[-1] if secret else ""):
            if len(token) >= 8 and token in out:
                out = out.replace(token, "***")
    return out


def _post(service: str, url: str, *, headers: dict | None = None, body: dict | None = None,
          params: dict | None = None) -> dict:
    what = LABELS[service]
    try:
        with http_client() as c:
            with c.stream("POST", url, headers=headers, json=body, params=params) as r:
                status = r.status_code
                buf = bytearray()
                for chunk in r.iter_bytes():
                    buf += chunk
                    if len(buf) > MAX_RESPONSE_BYTES:
                        raise TranslateError(f"{what} の応答が大きすぎます。")
    except TranslateError:
        raise
    except httpx.HTTPError as e:
        log.warning("%s request failed: %s", what, type(e).__name__)
        raise TranslateError(f"{what} に接続できませんでした。") from None
    if status >= 400:
        # キーが原因のときの本文は、送ったキー(の一部)を含むことがあるので、ログに出さない。
        # それ以外のエラーでも API キーや URL 内の秘密を伏せてからログに出す。
        err_text = buf.decode("utf-8", "replace")
        bad_key = usage.key_error(service, status, err_text[:2000])
        log.warning("%s HTTP %s: %s", what, status, "(API キーのエラー)" if bad_key else _scrub_error_text(err_text, headers))
        hint = ""
        if bad_key and status in (400, 401, 403):
            hint = "(API キーを確認してください)"
        elif status == 456 or status == 429:
            hint = "(利用上限に達したか、混み合っています)"
        raise TranslateError(f"{what} がエラーを返しました(HTTP {status}){hint}。")
    try:
        return json.loads(buf)
    except ValueError:
        raise TranslateError(f"{what} の応答を読み取れませんでした。") from None


# --- 大規模言語モデル -----------------------------------------------------------

def llm_json(provider: str, settings: Settings, system: str, user_text: str, schema: dict, name: str,
             long: bool = False, client=None) -> dict | None:
    """指示文と入力を渡し、スキーマに沿った JSON を返す。拒否・打ち切り・解析失敗は None。"""
    if provider == "claude":
        client = client or recommend._client(settings)
        sys_blocks = [{"type": "text", "text": system}]
        resp = _claude_stream(client, settings, sys_blocks, user_text, schema) if long else \
            recommend._create(client, settings, sys_blocks, user_text, schema, "low")
        return recommend._response_json(resp)
    if provider == "openai":
        return _openai(settings, system, user_text, schema, name, long)
    if provider == "gemini":
        return _gemini(settings, system, user_text, schema)
    # --- openai_compat ---
    if provider == "openai_compat":
        try:
            return openai_compat.chat_json(settings, system, user_text, schema, name)
        except openai_compat.OpenAICompatError as e:
            raise TranslateError(str(e)) from None
    # --- /openai_compat ---
    raise ValueError(provider)


def _claude_stream(client, settings: Settings, system: list, user_text: str, schema: dict):
    """長い出力になるので、ストリーミングで受け取って最終メッセージを返す。"""
    kwargs = dict(
        model=settings.anthropic_model,
        max_tokens=64000,
        system=system,
        messages=[{"role": "user", "content": user_text}],
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
    )
    if settings.anthropic_model in recommend._FALLBACK_MODELS:
        ctx = client.beta.messages.stream(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
    else:
        ctx = client.messages.stream(**kwargs)
    with usage.claude_key_errors(), ctx as stream:
        resp = stream.get_final_message()
    usage.claude(resp, settings.anthropic_model)
    return resp


def _parse_json(what: str, text: str | None) -> dict | None:
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        log.warning("%s response was not valid JSON", what)
        return None


def _openai(settings: Settings, system: str, user_text: str, schema: dict, name: str, long: bool) -> dict | None:
    """OpenAI Responses API(構造化出力)。"""
    data = _post(
        "openai", "https://api.openai.com/v1/responses",
        headers={"Authorization": f"Bearer {settings.openai_api_key}"},
        body={
            "model": settings.openai_model,
            "input": [{"role": "system", "content": system}, {"role": "user", "content": user_text}],
            "text": {"format": {"type": "json_schema", "name": name, "schema": schema, "strict": True}},
            "max_output_tokens": 64000 if long else 16000,
        },
    )
    usage.openai(data, settings.openai_model)
    if data.get("status") != "completed":
        log.warning("OpenAI response not completed: %s %s", data.get("status"), data.get("incomplete_details"))
        return None
    texts = []
    for item in data.get("output", []):
        if item.get("type") != "message":
            continue
        for part in item.get("content", []):
            if part.get("type") == "refusal":
                log.warning("OpenAI refused the request")
                return None
            if part.get("type") == "output_text":
                texts.append(part.get("text", ""))
    return _parse_json("OpenAI", "".join(texts))


def _strip_additional_properties(schema):
    """Gemini の JSON スキーマに渡すとき、対応していない場合がある additionalProperties を除く。"""
    s = copy.deepcopy(schema)

    def walk(node):
        if isinstance(node, dict):
            node.pop("additionalProperties", None)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(s)
    return s


def _gemini(settings: Settings, system: str, user_text: str, schema: dict) -> dict | None:
    """Gemini API の generateContent(構造化出力)。"""
    model = (settings.gemini_model or "").strip()
    if not _GEMINI_MODEL_RE.fullmatch(model):
        raise TranslateError("Gemini のモデル名が不正です。")
    data = _post(
        "gemini",
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        headers={"x-goog-api-key": settings.gemini_api_key},
        body={
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user_text}]}],
            "generationConfig": {
                "responseFormat": {"text": {"mimeType": "APPLICATION_JSON",
                                            "schema": _strip_additional_properties(schema)}},
            },
        },
    )
    usage.gemini(data, settings.gemini_model)
    block = (data.get("promptFeedback") or {}).get("blockReason")
    if block:
        log.warning("Gemini blocked the prompt: %s", block)
        return None
    cands = data.get("candidates") or []
    if not cands:
        return None
    if cands[0].get("finishReason") not in (None, "STOP"):
        log.warning("Gemini finished with %s", cands[0].get("finishReason"))
        return None
    parts = (cands[0].get("content") or {}).get("parts") or []
    return _parse_json("Gemini", "".join(p.get("text", "") for p in parts if not p.get("thought")))


# --- 機械翻訳 -----------------------------------------------------------------

def mt_translate(provider: str, settings: Settings, texts: list[str], is_html: bool) -> list[str]:
    """DeepL・Google 翻訳で texts を日本語に訳し、同じ順で返す。"""
    if not texts:
        return []
    out: list[str] = []
    if provider == "deepl":
        key = settings.deepl_api_key
        base = "https://api-free.deepl.com" if key.endswith(":fx") else "https://api.deepl.com"
        for batch in _batches(texts, _DEEPL_MAX_BYTES, 50):
            body = {"text": batch, "target_lang": "JA"}
            if is_html:
                body["tag_handling"] = "html"
            data = _post("deepl", f"{base}/v2/translate", headers={"Authorization": f"DeepL-Auth-Key {key}"}, body=body)
            usage.chars("deepl", batch)
            got = [t.get("text", "") for t in data.get("translations", [])]
            if len(got) != len(batch):
                raise TranslateError("DeepL の応答の件数が合いませんでした。")
            out.extend(got)
        return out
    if provider == "google":
        for batch in _batches(texts, _GOOGLE_MAX_BYTES, _GOOGLE_MAX_SEGMENTS):
            data = _post(
                "google", "https://translation.googleapis.com/language/translate/v2",
                # API キーはヘッダーで送る(クエリに付けると、httpx のログやプロキシの記録に URL ごと残る)
                headers={"X-Goog-Api-Key": settings.google_translate_api_key},
                body={"q": batch, "target": "ja", "format": "html" if is_html else "text"},
            )
            usage.chars("google", batch)
            got = [t.get("translatedText", "") for t in (data.get("data") or {}).get("translations", [])]
            if len(got) != len(batch):
                raise TranslateError("Google 翻訳の応答の件数が合いませんでした。")
            # テキストとして訳したものに文字参照(&#39; など)が残る場合があるので戻す
            out.extend(got if is_html else [htmllib.unescape(t) for t in got])
        return out
    raise ValueError(provider)


def _batches(texts: list[str], max_bytes: int, max_items: int):
    batch, size = [], 0
    for t in texts:
        n = len(t.encode())
        if batch and (size + n > max_bytes or len(batch) >= max_items):
            yield batch
            batch, size = [], 0
        batch.append(t)
        size += n
    if batch:
        yield batch


def split_html(src: str, max_bytes: int) -> list[str]:
    """HTML を段落などの要素の区切りで、max_bytes 以下のかたまりに分ける(機械翻訳の 1 件の上限対策)。"""
    try:
        root = lxml_html.fragment_fromstring(src, create_parent="div")
    except Exception:
        return [src]
    pieces: list[str] = []

    def collect(el, leading: str | None):
        if leading and leading.strip():
            pieces.append(htmllib.escape(leading, quote=False))
        for child in el:
            piece = lxml_html.tostring(child, encoding="unicode", with_tail=False)
            if len(piece.encode()) > max_bytes and len(child):
                # 大きすぎる要素は中身の要素ごとに分ける(外側のタグは外れる)
                collect(child, child.text)
            else:
                pieces.append(piece)
            if child.tail and child.tail.strip():
                pieces.append(htmllib.escape(child.tail, quote=False))

    collect(root, root.text)
    chunks, cur = [], ""
    for p in pieces:
        if cur and len((cur + p).encode()) > max_bytes:
            chunks.append(cur)
            cur = ""
        cur += p
    if cur:
        chunks.append(cur)
    return chunks or [src]
