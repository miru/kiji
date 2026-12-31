"""環境変数から読み込む設定値。"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    db_path: Path
    # フィード取得の間隔(分)
    fetch_interval_min: int
    # 同時に取得するフィード数
    fetch_concurrency: int
    # 記事の保持日数(「あとで読む」に入れた記事は残す)
    retention_days: int
    # おすすめ対象にする期間(時間)
    pick_window_hours: int
    # Claude API
    anthropic_model: str
    # AI 機能を使うか。load_settings() の値は管理者の停止スイッチ(NEWS_AI_ENABLED)で、利用者ごとに実際に使えるかは
    # aikeys.for_user() が、その人のキーの有無と合わせて決める
    ai_enabled: bool
    ai_batch_size: int
    ai_max_articles_per_run: int
    # 利用者 1 人あたり 24 時間で AI 判定する記事数の上限(費用の上限)
    ai_daily_limit: int
    # 本文の翻訳: 利用者 1 人あたり 24 時間の上限(保存済みの翻訳の表示は数えない)
    translate_daily_limit: int
    # 見出しの翻訳: 利用者 1 人(1 つの API キー)あたり 24 時間の上限
    title_translate_daily_limit: int
    # 脆弱性まとめ: AI で要約などを付ける記事数の 24 時間の上限(利用者 1 人あたり。0 で AI を使わない)
    vuln_ai_daily_limit: int
    # 脆弱性まとめに表示する期間の既定(日)
    vuln_digest_days: int
    # Web 検索でおすすめを集める: 1 人あたり 24 時間の検索回数の上限(0 で機能を使わない)、
    # 1 回の実行での検索回数の上限、自動で再検索するまでの間隔(時間)、1 回で保存する記事数の上限、モデル
    web_search_daily_limit: int
    web_search_per_run: int
    web_search_interval_hours: float
    web_search_picks: int
    web_search_model: str
    # Claude 以外の翻訳サービスのモデル(API キーは下の「利用者ごとの API キー」)
    openai_model: str
    gemini_model: str
    # 利用者が設定画面で選ぶまでの既定の翻訳サービス(claude / deepl / google / openai / gemini / openai_compat)
    translate_provider: str
    # Cookie に Secure 属性を付ける(HTTPS 配下で運用するとき true)
    cookie_secure: bool
    # リバースプロキシでサブパス(例 /kiji)の下に置くときの接頭辞。ルートに置くときは空文字
    root_path: str
    # 待ち受けるアドレスとポート(python -m newsreader serve の既定値)
    listen_host: str
    listen_port: int
    # X-Forwarded-Proto / X-Forwarded-For を信用する送信元(プロキシ)のアドレス。カンマ区切り、* はすべて
    forwarded_allow_ips: str
    session_days: int
    user_agent: str
    # 起動時にバックグラウンド取得を開始するか(テスト用に無効化できる)
    background_jobs: bool
    # フィード・本文の取得でサーバ自身・LAN・Tailscale のネットワークへのアクセスを許可する(通常は false)
    allow_private_fetch: bool
    # データベースの自動バックアップ: 置き場所と残す世代数(0 で自動バックアップを無効)
    backup_dir: Path
    backup_keep: int
    # 記事の要点(AI): 1 人あたり 24 時間の上限(0 で機能を使わない。保存済みの要点の表示は数えない)とモデル
    summary_daily_limit: int = 100
    summary_model: str = "claude-opus-5-5"
    # 要注意の脆弱性の通知(ntfy・Discord・Slack): 1 人あたり 24 時間に通知するトピック数の上限(0 で機能を使わない)
    vuln_notify_daily_limit: int = 20
    # 通知に付けるリンクの元になる、利用者がブラウザで開くアドレス(例 https://kiji.example.ts.net)。空ならリンクなし
    base_url: str = ""
    # CISA の「悪用が確認された脆弱性」(KEV)の一覧の取得元。空なら取得しない
    kev_url: str = ""
    # --- openai_compat ---
    # AI 機能(おすすめの AI 判定・プロファイルの書き直し・要点・脆弱性の要約など)に使うサービス(claude / openai_compat)。
    # load_settings() の値は、利用者が選んでいないときの既定
    ai_provider: str = "claude"
    # --- 利用者ごとの API キー --- load_settings() では常に空。aikeys.for_user() が、その利用者のキーだけを入れる
    anthropic_api_key: str = field(default="", repr=False)
    has_anthropic_key: bool = False  # Claude のキーがあるか(Web 検索は Claude でだけ使える)
    openai_compat_api_key: str = field(default="", repr=False)
    deepl_api_key: str = field(default="", repr=False)
    google_translate_api_key: str = field(default="", repr=False)
    openai_api_key: str = field(default="", repr=False)
    gemini_api_key: str = field(default="", repr=False)
    # OpenAI 互換 Chat Completions API の接続先(例 http://127.0.0.1:11434/v1)・モデルと、
    # 使うのに利用者ごとの API キーが要る接続先か(偽なら、キーを登録していない利用者も使える)
    openai_compat_base_url: str = ""
    openai_compat_model: str = ""
    openai_compat_key_required: bool = False
    # 1 回の呼び出しの待ち時間の上限(秒)
    openai_compat_timeout: float = 300.0
    # 構造化出力の方式(schema / json_object / prompt)
    openai_compat_json: str = "schema"
    # reasoning_effort を送るか(空: 送らない、auto: 機能ごとの値、none/minimal/low/medium/high: 固定)
    openai_compat_reasoning: str = ""
    # max_tokens(0 なら送らない。サーバーの既定に任せる)
    openai_compat_max_tokens: int = 0
    # 出力の上限を送る引数名(max_tokens / max_completion_tokens。OpenAI の新しいモデルは後者だけを受け付ける)
    openai_compat_max_tokens_param: str = "max_tokens"
    # 概算費用の単価(USD / 100 万トークン)。両方 None なら費用は表示しない
    openai_compat_price_in: float | None = None
    openai_compat_price_out: float | None = None
    # --- /openai_compat ---
    # --- pagefeed ---
    # ページ監視: AI で読み取り方を作る・作り直す回数の 24 時間の上限(全体。0 で AI を使わない)
    page_ai_daily_limit: int = 20
    # --- /pagefeed ---
    # --- digest ---
    # 未読ダイジェスト: AI でまとめる回数の 1 人あたり 24 時間の上限(0 で AI を使わない。AI なしのまとめは作れる)、
    # 1 回にまとめる記事数の上限、モデル
    digest_daily_limit: int = 5
    digest_max_articles: int = 300
    digest_model: str = "claude-opus-5-5"
    # --- /digest ---
    # --- passkey ---
    # パスキー(WebAuthn)を使うアドレス(origin。例 https://kiji.example.ts.net)と RP ID(既定は最初の origin のホスト名)。
    # 空ならパスキーを使わない
    passkey_origins: tuple = ()
    passkey_rp_id: str = ""
    # --- /passkey ---
    # --- mcp --- MCP(Claude などの AI アプリからの接続。POST /mcp と設定画面の「AI アプリから使う(MCP)」)を使うか
    mcp_enabled: bool = True
    # --- oauth --- claude.ai などから OAuth で /mcp を使う(公開の受け口。oauth.py・public.py)
    mcp_public_url: str = ""          # インターネットに公開する入口(例 https://mcp.example.com/kiji)。空なら OAuth は無効
    public_port: int = 0              # 公開の受け口(/mcp と OAuth だけに答える)を待ち受けるポート。0 なら待ち受けない
    oauth_clients: tuple = ()         # 接続を許す OAuth クライアント(Client ID Metadata Document の URL)
    public_allow_ips: tuple = ()      # 公開の受け口に接続できる送信元(ipaddress のネットワーク)。空なら制限しない
    # --- thumbs --- 記事一覧のサムネイル(縮小した画像)の置き場所の合計の上限(MB)。超えた分は古いものから消す
    thumb_cache_mb: int = 1000


def _int_env(name: str, default: int, minimum: int = 0) -> int:
    """整数の環境変数。空なら既定値、整数でなければ警告を出して既定値にする(起動を止めない)。minimum 未満は minimum。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("%s の値が整数ではないため、既定値 %s を使います: %r", name, default, raw)
        return default
    return max(minimum, value)


def _port(value: str) -> int:
    value = (value or "").strip()
    if not value:
        return 8000
    if not value.isdigit() or not 1 <= int(value) <= 65535:
        raise ValueError(f"NEWS_PORT の値が不正です: {value!r}(1〜65535)")
    return int(value)


def normalize_root_path(value: str) -> str:
    """NEWS_ROOT_PATH を「/kiji」の形(先頭にスラッシュ、末尾なし)にそろえる。ルートなら空文字。"""
    value = (value or "").strip().strip("/")
    if not value:
        return ""
    if any(c in value for c in "?#%\\ \t\r\n\"'<>") or any(seg in ("", ".", "..") for seg in value.split("/")):
        raise ValueError(f"NEWS_ROOT_PATH の値が不正です: {value!r}(例: /kiji)")
    return "/" + value


def _backup_dir(value: str, data_dir: Path) -> Path:
    """NEWS_BACKUP_DIR(絶対パスで指定する)。相対パスは、実行する場所によって変わらないよう
    NEWS_DATA_DIR からの相対として扱い、警告を出す(deploy/install.sh も同じ扱い)。"""
    value = (value or "").strip()
    if not value:
        return (data_dir / "backups").resolve()
    p = Path(value)
    if not p.is_absolute():
        p = data_dir / p
        logging.getLogger(__name__).warning(
            "NEWS_BACKUP_DIR は絶対パスで指定してください。%r は NEWS_DATA_DIR からの相対パスとして %s を使います。",
            value, p)
    return p.resolve()


KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"


def normalize_base_url(value: str) -> str:
    """NEWS_BASE_URL を「https://host[:port][/path]」(末尾のスラッシュなし)にそろえる。空なら空文字。

    通知のリンクに使うだけなので、形式が正しくなければ警告を出して空にする(起動は止めない)。
    """
    from urllib.parse import urlsplit
    value = (value or "").strip().rstrip("/")
    if not value:
        return ""
    try:
        p = urlsplit(value)
        ok = (p.scheme in ("http", "https") and bool(p.hostname) and not p.query and not p.fragment
              and not p.username and not p.password
              and not any(c in value for c in " \t\r\n\"'<>|\\"))
        p.port  # ポート番号が不正なら ValueError
    except ValueError:
        ok = False
    if not ok:
        log.warning("NEWS_BASE_URL の値が不正なため使いません(例: https://kiji.example.ts.net): %r", value)
        return ""
    return value


# --- openai_compat ---
# --- oauth ---
# 既定で接続を許す OAuth クライアント: claude.ai・Claude Desktop・スマートフォンのアプリと、Claude Code
DEFAULT_OAUTH_CLIENTS = ("https://claude.ai/oauth/mcp-oauth-client-metadata",
                         "https://claude.ai/oauth/claude-code-client-metadata")


def normalize_public_url(value: str) -> str:
    """NEWS_MCP_PUBLIC_URL を「https://host」か「https://host/path」(末尾のスラッシュなし)にそろえる。
    空・不正なら空文字(OAuth は無効)。

    claude.ai は 443 番の https にしか接続しないので、ポート番号は付けられない。パス(例 /kiji)を付けると、
    入口は https://host/kiji/mcp になる(public.py が受け口のパスに読み替える)。
    """
    from urllib.parse import urlsplit
    value = (value or "").strip().rstrip("/")
    if not value:
        return ""
    try:
        p = urlsplit(value)
        path = p.path
        ok = (p.scheme == "https" and bool(p.hostname) and p.port in (None, 443)
              and not p.query and not p.fragment and not p.username and not p.password
              and not any(c in value for c in " \t\r\n\"'<>|\\%?#;")
              and (not path or all(seg and seg not in (".", "..") and seg.isascii()
                                   for seg in path.split("/")[1:])))
    except ValueError:
        ok = False
    if not ok:
        log.warning("NEWS_MCP_PUBLIC_URL の値が不正なため使いません(例: https://mcp.example.com/kiji。"
                    "https で、ポート番号を付けない): %r", value)
        return ""
    return f"https://{p.hostname.lower()}{path}"


def _public_port(value: str) -> int:
    value = (value or "").strip()
    if not value:
        return 0
    if not value.isdigit() or not 0 <= int(value) <= 65535:
        raise ValueError(f"NEWS_PUBLIC_PORT の値が不正です: {value!r}(1〜65535。0 か空なら使わない)")
    return int(value)


def _oauth_clients(value: str | None) -> tuple:
    """NEWS_OAUTH_CLIENTS(空白かカンマで区切った https の URL)。未設定なら DEFAULT_OAUTH_CLIENTS。"""
    from urllib.parse import urlsplit
    if value is None:
        return DEFAULT_OAUTH_CLIENTS
    out = []
    for item in value.replace(",", " ").split():
        try:
            p = urlsplit(item)
            ok = p.scheme == "https" and bool(p.hostname) and bool(p.path.strip("/")) and not p.fragment \
                and not p.username and not p.password and len(item) <= 500
        except ValueError:
            ok = False
        if ok:
            out.append(item)
        else:
            log.warning("NEWS_OAUTH_CLIENTS の値のうち、https の URL でないものを使いません: %r", item)
    return tuple(dict.fromkeys(out))


def _networks(value: str) -> tuple:
    """NEWS_PUBLIC_ALLOW_IPS(空白かカンマで区切った IP アドレスか CIDR)。不正な値があれば起動しない
    (守りの設定を黙って緩めないため)。"""
    import ipaddress
    out = []
    for item in (value or "").replace(",", " ").split():
        try:
            out.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            raise ValueError(f"NEWS_PUBLIC_ALLOW_IPS の値が不正です: {item!r}(例: 160.79.104.0/21)") from None
    return tuple(out)
# --- /oauth ---


def _compat_base_url(value: str) -> str:
    """NEWS_OPENAI_COMPAT_BASE_URL。http(s) で、利用者情報・クエリ・フラグメントを含まないものだけ。
    不正なら警告を出して空(使わない)にする。末尾の / は除く。"""
    from urllib.parse import urlsplit

    value = (value or "").strip()
    if not value:
        return ""
    try:
        u = urlsplit(value)
        port_ok = u.port is None or 1 <= u.port <= 65535
    except ValueError:
        u, port_ok = None, False
    if (u is None or u.scheme.lower() not in ("http", "https") or not u.hostname or not port_ok
            or "@" in u.netloc or u.query or u.fragment or any(c.isspace() for c in value)):
        log.warning("NEWS_OPENAI_COMPAT_BASE_URL の値が不正なため、OpenAI 互換 API は使いません"
                    "(http(s) の URL で、ユーザー名・パスワード・クエリを含めないでください)")
        return ""
    return value.rstrip("/")


def _float_env(name: str, default: float | None, minimum: float = 0.0) -> float | None:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        log.warning("%s の値が数値ではないため、既定値 %s を使います: %r", name, default, raw)
        return default
    if value != value or value in (float("inf"), float("-inf")):  # NaN・無限大
        return default
    return max(minimum, value)


def _ai_provider(raw: str) -> str:
    """利用者が選んでいないときの既定。空なら claude(Claude のキーが無い利用者は、使えれば OpenAI 互換になる。
    aikeys.for_user)。"""
    raw = (raw or "").strip().lower().replace("-", "_")
    if raw in ("claude", "openai_compat"):
        return raw
    if raw:
        log.warning("NEWS_AI_PROVIDER の値が不正なため、既定を使います: %r(claude / openai_compat)", raw)
    return "claude"


def _on_private_host(url: str) -> bool:
    """接続先が手元のサーバー(このサーバー・LAN・Tailscale)か。ホスト名の形とアドレスだけで決める(名前は引かない)。"""
    import ipaddress
    from urllib.parse import urlsplit
    host = (urlsplit(url).hostname or "").rstrip(".")
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return "." not in host or host.endswith((".localhost", ".local", ".lan", ".internal", ".home.arpa", ".ts.net"))


def _choice_env(name: str, allowed: tuple, default: str) -> str:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw not in allowed:
        log.warning("%s の値が不正なため、既定値 %s を使います: %r", name, default or "(空)", raw)
        return default
    return raw
# --- /openai_compat ---


def parse_env_file(path: Path) -> dict[str, str]:
    """systemd の EnvironmentFile 形式(KEY=VALUE)をシェル実行なしで安全に読み込む。"""
    out: dict[str, str] = {}
    text = path.read_text(encoding="utf-8")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not key or not all(c.isalnum() or c == "_" for c in key) or key[0].isdigit():
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            quote = val[0]
            val = val[1:-1]
            if quote == '"':
                val = val.replace('\\"', '"').replace("\\\\", "\\")
        out[key] = val
    return out


def _load_env_file() -> None:
    """KIJI_ENV_FILE が指定されているとき(kiji-admin 経由など)、kiji.env を安全に環境変数へ読み込む。"""
    env_file = (os.environ.get("KIJI_ENV_FILE") or "").strip()
    if env_file:
        p = Path(env_file)
        try:
            for k, v in parse_env_file(p).items():
                os.environ.setdefault(k, v)
        except OSError as e:
            log.warning("環境変数ファイル %s を読み込めませんでした: %s", env_file, e)
    default_data = (os.environ.get("KIJI_DEFAULT_DATA_DIR") or "").strip()
    if default_data:
        os.environ.setdefault("NEWS_DATA_DIR", default_data)


def load_settings() -> Settings:
    _load_env_file()
    from .passkey import parse_config as _passkey_config
    passkey_origins, passkey_rp_id = _passkey_config(os.environ.get("NEWS_PASSKEY_ORIGIN", ""),
                                                     os.environ.get("NEWS_PASSKEY_RP_ID", ""))
    data_dir = Path(os.environ.get("NEWS_DATA_DIR", "./data")).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    # --- openai_compat ---
    compat_url = _compat_base_url(os.environ.get("NEWS_OPENAI_COMPAT_BASE_URL", ""))
    compat_model = (os.environ.get("NEWS_OPENAI_COMPAT_MODEL") or "").strip()
    compat_key = (os.environ.get("NEWS_OPENAI_COMPAT_API_KEY") or "").strip()
    if compat_url and not compat_model:
        log.warning("NEWS_OPENAI_COMPAT_MODEL が空のため、OpenAI 互換 API は使いません")
    # インターネット上のサービスなら利用者ごとの API キーが要る、手元のサーバー(Ollama など)なら要らない、を既定にする
    if (os.environ.get("NEWS_OPENAI_COMPAT_KEY_REQUIRED") or "").strip():
        compat_key_required = _bool("NEWS_OPENAI_COMPAT_KEY_REQUIRED", True)
    else:
        compat_key_required = bool(compat_url) and not _on_private_host(compat_url)
    if compat_url and (compat_key or compat_key_required) and compat_url.startswith("http://"):
        from urllib.parse import urlparse as _urlparse
        _chost = (_urlparse(compat_url).hostname or "").lower()
        if _chost not in ("localhost", "127.0.0.1", "::1"):
            log.warning("OpenAI 互換 API キーが暗号化されない HTTP 接続先(%s)へ送信される設定です。HTTPS の使用を推奨します。", _chost)
    # --- /openai_compat ---
    return Settings(
        data_dir=data_dir,
        db_path=data_dir / "news.db",
        fetch_interval_min=int(os.environ.get("NEWS_FETCH_INTERVAL_MIN", "30")),
        fetch_concurrency=max(1, int(os.environ.get("NEWS_FETCH_CONCURRENCY", "8"))),
        retention_days=int(os.environ.get("NEWS_RETENTION_DAYS", "60")),
        pick_window_hours=int(os.environ.get("NEWS_PICK_WINDOW_HOURS", "72")),
        anthropic_model=os.environ.get("NEWS_AI_MODEL", "claude-opus-5-5"),
        ai_enabled=_bool("NEWS_AI_ENABLED", True),
        ai_batch_size=int(os.environ.get("NEWS_AI_BATCH_SIZE", "40")),
        ai_max_articles_per_run=int(os.environ.get("NEWS_AI_MAX_PER_RUN", "400")),
        ai_daily_limit=int(os.environ.get("NEWS_AI_DAILY_LIMIT", "1500")),
        translate_daily_limit=int(os.environ.get("NEWS_TRANSLATE_DAILY_LIMIT", "100")),
        title_translate_daily_limit=int(os.environ.get("NEWS_TITLE_TRANSLATE_DAILY_LIMIT", "2000")),
        vuln_ai_daily_limit=int(os.environ.get("NEWS_VULN_AI_DAILY_LIMIT", "300")),
        vuln_digest_days=int(os.environ.get("NEWS_VULN_DIGEST_DAYS", "7")),
        web_search_daily_limit=int(os.environ.get("NEWS_WEB_SEARCH_DAILY_LIMIT", "10")),
        web_search_per_run=max(1, int(os.environ.get("NEWS_WEB_SEARCH_PER_RUN", "3"))),
        web_search_interval_hours=float(os.environ.get("NEWS_WEB_SEARCH_INTERVAL_HOURS", "6")),
        web_search_picks=max(1, int(os.environ.get("NEWS_WEB_SEARCH_PICKS", "6"))),
        web_search_model=(os.environ.get("NEWS_WEB_SEARCH_MODEL", "").strip()
                          or os.environ.get("NEWS_AI_MODEL", "claude-opus-5-5")),
        openai_model=os.environ.get("NEWS_OPENAI_MODEL", "gpt-6.2-sol"),
        gemini_model=os.environ.get("NEWS_GEMINI_MODEL", "gemini-3.8-flash"),
        translate_provider=os.environ.get("NEWS_TRANSLATE_PROVIDER", "").strip().lower(),
        cookie_secure=_bool("NEWS_COOKIE_SECURE", False),
        root_path=normalize_root_path(os.environ.get("NEWS_ROOT_PATH", "")),
        listen_host=os.environ.get("NEWS_HOST", "").strip() or "127.0.0.1",
        listen_port=_port(os.environ.get("NEWS_PORT", "")),
        forwarded_allow_ips=os.environ.get("NEWS_FORWARDED_ALLOW_IPS", "").strip() or "127.0.0.1",
        session_days=int(os.environ.get("NEWS_SESSION_DAYS", "30")),
        user_agent=os.environ.get(
            "NEWS_USER_AGENT",
            "Mozilla/5.0 (compatible; kiji-news-reader/1.0; personal RSS reader)",
        ),
        background_jobs=_bool("NEWS_BACKGROUND_JOBS", True),
        allow_private_fetch=_bool("NEWS_ALLOW_PRIVATE_FETCH", False),
        backup_dir=_backup_dir(os.environ.get("NEWS_BACKUP_DIR", ""), data_dir),
        backup_keep=max(0, int(os.environ.get("NEWS_BACKUP_KEEP", "").strip() or "7")),
        summary_daily_limit=_int_env("NEWS_SUMMARY_DAILY_LIMIT", 100),
        summary_model=((os.environ.get("NEWS_SUMMARY_MODEL") or "").strip()
                       or (os.environ.get("NEWS_AI_MODEL") or "").strip() or "claude-opus-5-5"),
        vuln_notify_daily_limit=_int_env("NEWS_VULN_NOTIFY_DAILY_LIMIT", 20),
        base_url=normalize_base_url(os.environ.get("NEWS_BASE_URL", "")),
        kev_url=(os.environ.get("NEWS_KEV_URL", KEV_URL) or "").strip(),
        # --- openai_compat ---
        ai_provider=_ai_provider(os.environ.get("NEWS_AI_PROVIDER", "")),
        openai_compat_base_url=compat_url,
        openai_compat_model=compat_model,
        openai_compat_key_required=compat_key_required,
        openai_compat_timeout=_float_env("NEWS_OPENAI_COMPAT_TIMEOUT", 300.0, minimum=1.0),
        openai_compat_json=_choice_env("NEWS_OPENAI_COMPAT_JSON", ("schema", "json_object", "prompt"), "schema"),
        openai_compat_reasoning=_choice_env("NEWS_OPENAI_COMPAT_REASONING",
                                            ("", "off", "auto", "none", "minimal", "low", "medium", "high"), ""),
        openai_compat_max_tokens=_int_env("NEWS_OPENAI_COMPAT_MAX_TOKENS", 0),
        openai_compat_max_tokens_param=_choice_env("NEWS_OPENAI_COMPAT_MAX_TOKENS_PARAM",
                                                   ("max_tokens", "max_completion_tokens"), "max_tokens"),
        openai_compat_price_in=_float_env("NEWS_OPENAI_COMPAT_PRICE_IN", None),
        openai_compat_price_out=_float_env("NEWS_OPENAI_COMPAT_PRICE_OUT", None),
        # --- /openai_compat ---
        # --- pagefeed ---
        page_ai_daily_limit=_int_env("NEWS_PAGE_AI_DAILY_LIMIT", 20),
        # --- /pagefeed ---
        # --- digest ---
        digest_daily_limit=_int_env("NEWS_DIGEST_DAILY_LIMIT", 5),
        digest_max_articles=min(1000, _int_env("NEWS_DIGEST_MAX_ARTICLES", 300, minimum=10)),
        digest_model=((os.environ.get("NEWS_DIGEST_MODEL") or "").strip()
                      or (os.environ.get("NEWS_AI_MODEL") or "").strip() or "claude-opus-5-5"),
        # --- /digest ---
        passkey_origins=passkey_origins,
        passkey_rp_id=passkey_rp_id,
        mcp_enabled=_bool("NEWS_MCP_ENABLED", True),  # --- mcp ---
        mcp_public_url=normalize_public_url(os.environ.get("NEWS_MCP_PUBLIC_URL", "")),  # --- oauth ---
        public_port=_public_port(os.environ.get("NEWS_PUBLIC_PORT", "")),
        oauth_clients=_oauth_clients(os.environ.get("NEWS_OAUTH_CLIENTS")),
        public_allow_ips=_networks(os.environ.get("NEWS_PUBLIC_ALLOW_IPS", "")),
        thumb_cache_mb=_int_env("NEWS_THUMB_CACHE_MB", 1000, minimum=50),  # --- thumbs ---
    )


settings = load_settings()
