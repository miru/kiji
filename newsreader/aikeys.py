"""AI・翻訳サービスの API キーを、利用者ごとに登録して使う。

- キーは利用者が設定画面で登録し、その人の操作・その人の購読のためにだけ使う。サーバー全体で使うキーは無い。
- 使う側(おすすめ・翻訳・要点など)は、for_user() が返す「その利用者のキーだけを入れた Settings」を受け取って動く。
  load_settings() が作る全体の Settings にはキーが入らないので、for_user() を通し忘れても、ほかの人のキーが使われる
  ことはなく、AI が使えないだけになる。
- 保存: 表 user_ai_keys に、AES-256-GCM で暗号化して入れる(利用者 ID とサービス名を認証の対象に含めるので、行を
  入れ替えても復号できない)。暗号鍵は NEWS_SECRET_KEY があればそこから、無ければデータの置き場所に自動で作る鍵
  ファイル(KEY_FILE、本人だけが読める)から作る。データベースのバックアップには鍵が入らないので、バックアップだけを
  見られてもキーは分からない。鍵ファイルを失うと復号できないので、そのときは登録し直す。
- 以前の版の全体のキー(環境変数)は、更新後の最初の起動で、ただ一人の管理者のアカウントへ移す(startup)。
"""
from __future__ import annotations

import base64
import dataclasses
import logging
import os
import re
import secrets
import stat
from pathlib import Path

from . import openai_compat
from .config import Settings
from .db import Database, now_iso

log = logging.getLogger(__name__)

# サービス → (表示名, Settings の項目, 以前の版の環境変数)
_SERVICES = {
    "claude": ("Claude", "anthropic_api_key", "ANTHROPIC_API_KEY"),
    "openai_compat": ("OpenAI 互換", "openai_compat_api_key", "NEWS_OPENAI_COMPAT_API_KEY"),
    "deepl": ("DeepL", "deepl_api_key", "DEEPL_API_KEY"),
    "google": ("Google 翻訳", "google_translate_api_key", "GOOGLE_TRANSLATE_API_KEY"),
    "openai": ("OpenAI", "openai_api_key", "OPENAI_API_KEY"),
    "gemini": ("Gemini", "gemini_api_key", "GEMINI_API_KEY"),
}
SERVICES = tuple(_SERVICES)
LABELS = {name: v[0] for name, v in _SERVICES.items()}
LEGACY_ENV = {name: v[2] for name, v in _SERVICES.items()}
AI_PROVIDERS = ("claude", "openai_compat")

KEY_FILE = "ai-keys.secret"
_KEY_BYTES = 32
_NONCE_BYTES = 12
# 暗号化したキーの先頭に付ける目印(どの鍵で暗号化したか)
_BY_ENV, _BY_FILE = "e1:", "f1:"
# 要求のヘッダーにそのまま入れる値なので、空白・改行・日本語などを含むものは受け付けない
_KEY_RE = re.compile(r"[!-~]{8,500}")
_IMPORTED = "ai_keys_imported"


class KeyUnavailable(Exception):
    """保存したキーを復号できない(暗号鍵が無い・変わった・データが壊れた)。"""


# --- 暗号化 -------------------------------------------------------------------

def _read_key_file(path: Path) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as e:  # シンボリックリンク・権限など
        raise KeyUnavailable(f"鍵ファイルを開けません({type(e).__name__})") from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise KeyUnavailable("鍵ファイルが通常のファイルではありません")
        if st.st_mode & 0o077:
            log.warning("%s をほかの利用者が読める状態だったので、本人だけに直します", path.name)
            os.fchmod(f.fileno(), 0o600)
        data = f.read(_KEY_BYTES + 1)
    if len(data) != _KEY_BYTES:
        raise KeyUnavailable("鍵ファイルの大きさが不正です")
    return data


def _file_secret(data_dir: Path, create: bool) -> bytes | None:
    path = Path(data_dir) / KEY_FILE
    data = _read_key_file(path)
    if data is not None or not create:
        return data
    # 書きかけのファイルをほかのプロセスに読ませないよう、別名で書いてから名前を付ける(先に作られていればそれを使う)
    tmp = path.with_name(f".{KEY_FILE}.{secrets.token_hex(8)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(secrets.token_bytes(_KEY_BYTES))
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
    finally:
        os.unlink(tmp)
    return _read_key_file(path)


def _derive(secret: bytes, source: str) -> bytes:
    from cryptography.hazmat.primitives.hashes import SHA256
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return HKDF(algorithm=SHA256(), length=32, salt=None, info=b"kiji-ai-keys-v1|" + source.encode()).derive(secret)


def _env_secret() -> bytes | None:
    return os.environ.get("NEWS_SECRET_KEY", "").strip().encode() or None


def _aad(user_id: int, service: str) -> bytes:
    return f"kiji-ai-key|{int(user_id)}|{service}".encode()


def seal(settings: Settings, user_id: int, service: str, key: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    secret, prefix = _env_secret(), _BY_ENV
    if secret is None:
        secret, prefix = _file_secret(settings.data_dir, create=True), _BY_FILE
    nonce = secrets.token_bytes(_NONCE_BYTES)
    ct = AESGCM(_derive(secret, prefix)).encrypt(nonce, key.encode("ascii"), _aad(user_id, service))
    return prefix + base64.b64encode(nonce + ct).decode("ascii")


def unseal(settings: Settings, user_id: int, service: str, sealed: str) -> str:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    prefix = sealed[:3]
    if prefix == _BY_ENV:
        secret = _env_secret()
    elif prefix == _BY_FILE:
        secret = _file_secret(settings.data_dir, create=False)
    else:
        raise KeyUnavailable("形式が不正です")
    if secret is None:
        raise KeyUnavailable("暗号化に使った鍵がありません")
    try:
        blob = base64.b64decode(sealed[3:], validate=True)
        return AESGCM(_derive(secret, prefix)).decrypt(
            blob[:_NONCE_BYTES], blob[_NONCE_BYTES:], _aad(user_id, service)).decode("ascii")
    except (ValueError, InvalidTag):
        raise KeyUnavailable("暗号鍵が違うか、データが壊れています") from None


# --- 登録・削除 -----------------------------------------------------------------

def problem(service: str, key: str) -> str | None:
    """登録できないキーなら、利用者向けの理由(入力された値は含めない)。"""
    if service not in _SERVICES:
        return "サービスの指定が不正です。"
    if not _KEY_RE.fullmatch(key):
        return "API キーの形式が正しくありません(8〜500 文字の半角の英数字・記号で、空白を含まないもの)。"
    if service != "claude" and key.startswith("sk-ant-"):
        return f"これは Claude の API キーのようです。{LABELS[service]} の欄には登録できません。"
    return None


def save(db: Database, settings: Settings, user_id: int, service: str, key: str) -> None:
    """登録または変更する(problem() で確かめた値を渡す)。"""
    ts = now_iso()
    db.execute(
        """INSERT INTO user_ai_keys(user_id, service, sealed, created_at, updated_at) VALUES (?,?,?,?,?)
           ON CONFLICT(user_id, service) DO UPDATE SET sealed = excluded.sealed, updated_at = excluded.updated_at,
               last_error = NULL, last_error_at = NULL""",
        (user_id, service, seal(settings, user_id, service, key), ts, ts))


def delete(db: Database, user_id: int, service: str) -> bool:
    return db.execute("DELETE FROM user_ai_keys WHERE user_id = ? AND service = ?", (user_id, service)) > 0


def _load(db: Database, settings: Settings, user_id: int) -> tuple[dict[str, str], set[str]]:
    """({サービス: キー}, 復号できなかったサービス)。"""
    keys, broken = {}, set()
    for r in db.query("SELECT service, sealed FROM user_ai_keys WHERE user_id = ?", (user_id,)):
        try:
            keys[r["service"]] = unseal(settings, user_id, r["service"], r["sealed"])
        except KeyUnavailable as e:
            broken.add(r["service"])
            log.warning("API キーを読み出せません(利用者 %s・%s): %s", user_id, r["service"], e)
    return keys, broken


# --- 使う -------------------------------------------------------------------------

def _compat_usable(settings: Settings, keys: dict) -> bool:
    """OpenAI 互換 API を使えるか(管理者が接続先を設定していて、キーが要る接続先なら本人のキーがある)。"""
    return openai_compat.configured(settings) and (
        "openai_compat" in keys or not settings.openai_compat_key_required)


def for_user(db: Database, settings: Settings, user_id: int | None) -> Settings:
    """settings に、この利用者のキー・選んだサービスを入れたもの。渡した settings のキーは引き継がない。

    user_id が None(使える利用者がいない)なら、キーの無い、AI が使えない状態を返す。
    """
    user = None if user_id is None else db.one(
        "SELECT ai_provider, translate_provider FROM users WHERE id = ?", (user_id,))
    keys = _load(db, settings, user_id)[0] if user is not None else {}
    usable = {"claude": "claude" in keys, "openai_compat": user is not None and _compat_usable(settings, keys)}
    choice = user["ai_provider"] if user is not None else ""
    provider = next((p for p in (choice, settings.ai_provider, *AI_PROVIDERS) if usable.get(p)), None)
    changes = {field: keys.get(name, "") for name, (_, field, _env) in _SERVICES.items()}
    if not usable["openai_compat"]:
        changes["openai_compat_base_url"] = ""  # キーの要る接続先に、キーなしで送らない
    return dataclasses.replace(
        settings, **changes, has_anthropic_key="claude" in keys, ai_provider=provider or "claude",
        ai_enabled=bool(settings.ai_enabled and provider),
        translate_provider=(user["translate_provider"] if user is not None else "") or settings.translate_provider)


def each_user(db: Database, settings: Settings, flag: str | None = None, feed_id: int | None = None):
    """定期処理で AI・翻訳を使える候補として、有効な利用者を (id, for_user の結果) で順に返す。

    flag は users の列名(1 の人だけ)、feed_id はそのフィードを購読している人だけ。
    """
    sql, params = "SELECT id FROM users WHERE is_active = 1", []
    if flag is not None:
        sql += f" AND {flag} = 1"  # 列名はコードの中の定数だけを渡す
    if feed_id is not None:
        sql += " AND id IN (SELECT user_id FROM subscriptions WHERE feed_id = ?)"
        params.append(feed_id)
    for r in db.query(sql + " ORDER BY id", tuple(params)):
        yield r["id"], for_user(db, settings, r["id"])


# --- 設定画面 -----------------------------------------------------------------------

def set_ai_provider(db: Database, user_id: int, name: str) -> bool:
    """AI 機能に使うサービスを選ぶ(空文字は自動)。"""
    if name and name not in AI_PROVIDERS:
        return False
    db.execute("UPDATE users SET ai_provider = ? WHERE id = ?", (name, user_id))
    return True


def overview(db: Database, settings: Settings, user_id: int) -> dict:
    """設定画面に出す登録の状態(キーそのものは含めない)。"""
    rows = {r["service"]: r for r in db.query(
        "SELECT service, created_at, updated_at, last_error, last_error_at FROM user_ai_keys WHERE user_id = ?",
        (user_id,))}
    keys, broken = _load(db, settings, user_id)
    compat = openai_compat.configured(settings)
    services = []
    for name in SERVICES:
        if name == "openai_compat" and not compat and name not in rows:
            continue  # 管理者が接続先を設定していない
        r = rows.get(name)
        services.append({"name": name, "label": LABELS[name], "registered": r is not None, "broken": name in broken,
                         "updated_at": r["updated_at"] if r else None,
                         "error": r["last_error"] if r else None, "error_at": r["last_error_at"] if r else None})
    mine = for_user(db, settings, user_id)
    if mine.ai_enabled:
        reason = ""
    elif not settings.ai_enabled:
        reason = "管理者がサーバーの設定(NEWS_AI_ENABLED)で AI を止めています"
    elif broken & set(AI_PROVIDERS):
        reason = "登録した API キーを読み出せません。登録し直してください"
    else:
        reason = "AI の API キーが未登録です"
    choice = db.one("SELECT ai_provider FROM users WHERE id = ?", (user_id,))["ai_provider"]
    return {"services": services, "choice": choice, "compat": compat,
            "compat_key_required": settings.openai_compat_key_required,
            "usable": {"claude": "claude" in keys, "openai_compat": _compat_usable(settings, keys)},
            "provider": mine.ai_provider, "ready": mine.ai_enabled, "reason": reason}


# --- 以前の版の全体のキー(環境変数)からの移行 ------------------------------------------

def legacy_keys() -> dict[str, str]:
    """環境変数に残っている、以前の版の全体のキー。"""
    found = {name: (os.environ.get(var) or "").strip() for name, var in LEGACY_ENV.items()}
    return {name: key for name, key in found.items() if key}


def legacy_state(db: Database) -> dict:
    """管理画面に出す、環境変数に残っているキーの名前と、移し終えたか。"""
    names = [LEGACY_ENV[s] for s in legacy_keys()]
    if (os.environ.get("ANTHROPIC_AUTH_TOKEN") or "").strip():
        names.append("ANTHROPIC_AUTH_TOKEN")
    return {"names": names, "imported": _imported(db)}


def _imported(db: Database) -> bool:
    return db.one("SELECT 1 FROM app_settings WHERE key = ?", (_IMPORTED,)) is not None


def import_legacy(db: Database, settings: Settings, user_id: int) -> tuple[list[str], list[str]]:
    """環境変数のキーを利用者のアカウントに移す。(移したサービス, 移さなかったサービス) を返す。

    本人が登録済みのキーは上書きしない。
    """
    done, skipped = [], []
    have = {r["service"] for r in db.query("SELECT service FROM user_ai_keys WHERE user_id = ?", (user_id,))}
    for name, key in legacy_keys().items():
        if name in have or problem(name, key) is not None:
            skipped.append(name)
            continue
        save(db, settings, user_id, name, key)
        done.append(name)
    db.execute("INSERT INTO app_settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
               (_IMPORTED, now_iso()))
    return done, skipped


def startup(db: Database, settings: Settings) -> None:
    """サーバーの起動時に 1 回: 以前の版の全体のキーを、ただ一人の管理者のアカウントへ移す。

    管理者が 0 人・複数なら、だれの費用になるかを勝手に決めず、移さずに警告する(kiji-admin import-ai-keys で移せる)。
    """
    state = legacy_state(db)
    if not state["names"]:
        return
    names = "・".join(state["names"])
    if state["imported"]:
        log.warning("設定ファイルの %s は使っていません(API キーは利用者ごとの登録に移りました)。行を消してください", names)
        return
    if "ANTHROPIC_AUTH_TOKEN" in state["names"]:
        log.warning("ANTHROPIC_AUTH_TOKEN は使えなくなりました。設定画面の「AI の API キー」で API キーを登録してください")
    if not legacy_keys():
        return
    admins = db.query("SELECT id, username FROM users WHERE is_active = 1 AND is_admin = 1")
    if len(admins) != 1:
        log.warning("設定ファイルの %s は、有効な管理者が %s 人のため自動では移していません。"
                    "sudo kiji-admin import-ai-keys <ユーザー名> で、そのキーを使う人のアカウントに移してください",
                    names, len(admins))
        return
    done, skipped = import_legacy(db, settings, admins[0]["id"])
    log.warning("設定ファイルの API キーを、管理者のアカウント(ID %s)に移しました: %s%s。設定ファイルの %s の行は消してください",
                admins[0]["id"], "・".join(LABELS[s] for s in done) or "なし",
                f"(移さなかったもの: {'・'.join(LABELS[s] for s in skipped)})" if skipped else "", names)
