"""SQLite のスキーマと接続ヘルパー。"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    interest_profile TEXT NOT NULL DEFAULT '',
    profile_updated_at TEXT,
    mark_read_on_scroll INTEGER NOT NULL DEFAULT 1,
    translate_titles INTEGER NOT NULL DEFAULT 1,
    translate_body_auto INTEGER NOT NULL DEFAULT 0,
    vuln_digest INTEGER NOT NULL DEFAULT 1,
    web_search INTEGER NOT NULL DEFAULT 0,   -- 1: Web 検索でおすすめを集める
    web_search_daily INTEGER,                -- 24 時間の検索回数の上限(NULL はサーバーの既定値)
    notify_service TEXT NOT NULL DEFAULT '', -- 要注意の脆弱性の通知先('' はしない / ntfy / discord / slack)
    notify_url TEXT NOT NULL DEFAULT '',     -- 通知先の URL(Webhook の URL か ntfy のトピックの URL。秘密の値)
    notify_token TEXT NOT NULL DEFAULT '',   -- ntfy のアクセストークン(任意。秘密の値)
    notify_level TEXT NOT NULL DEFAULT 'critical',  -- exploited: 悪用ありだけ / critical: 悪用ありと緊急
    notify_since TEXT,                       -- 通知を始めた時刻(これより前に取得した記事は通知しない)
    notify_last_at TEXT,                     -- 最後に送った(または失敗した)時刻
    notify_last_error TEXT,                  -- 最後の送信の失敗の内容(成功したら NULL)
    -- --- twofa ---
    totp_enabled INTEGER NOT NULL DEFAULT 0, -- 1: 2 段階認証(TOTP)が有効
    totp_secret TEXT,                        -- TOTP の秘密鍵(Base32。NEWS_SECRET_KEY があれば enc1: で暗号化)
    totp_last_step INTEGER,                  -- 最後に受け付けたコードの時刻ステップ(再利用の防止)
    totp_enabled_at TEXT,
    totp_pending_secret TEXT,                -- 設定中(コードで確かめる前)の秘密鍵
    totp_pending_at TEXT,
    totp_pending_session TEXT,               -- 設定を始めたセッションのトークンの SHA-256(他のセッションでは有効にできない)
    failed_logins INTEGER NOT NULL DEFAULT 0, -- 前回ログインしてからのパスワード・確認コードの誤りの回数
    failed_login_at TEXT,                    -- その最後の時刻
    login_notice TEXT,                       -- ログイン直後に一度だけ出すお知らせ(JSON: 誤りの回数と最後の時刻)
    -- --- /twofa ---
    -- --- display-prefs --- 表示の設定(display.py)
    pref_font TEXT NOT NULL DEFAULT 'm',             -- 本文の文字の大きさ s / m / l / xl
    pref_line_height TEXT NOT NULL DEFAULT 'normal', -- 本文の行間 compact / normal / relaxed
    pref_width TEXT NOT NULL DEFAULT 'standard',     -- 本文の幅 narrow / standard / wide
    pref_theme TEXT NOT NULL DEFAULT 'auto',         -- 配色 auto / light / dark
    -- --- /display-prefs ---
    watch_words TEXT NOT NULL DEFAULT '',    -- --- watch --- 注目語(1 行 1 語)
    share_mastodon TEXT NOT NULL DEFAULT '', -- --- share --- 共有に使う Mastodon のサーバー名
    passkey_handle TEXT,                     -- --- passkey --- パスキーに入れる利用者の ID(ランダム 32 バイトの base64url)
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

-- --- twofa ---
-- 2 段階認証のリカバリーコード(ハッシュだけを保存。used_at が入ったものは使用済み)
CREATE TABLE IF NOT EXISTS totp_recovery_codes (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    used_at TEXT,
    UNIQUE (user_id, code_hash)
);

-- パスワードが合った後、2 段階目の確認を待っているログイン(token はハッシュ。5 分で期限切れ)
CREATE TABLE IF NOT EXISTS login_challenges (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf TEXT NOT NULL,
    next TEXT NOT NULL DEFAULT '/',
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
-- --- /twofa ---

-- --- passkey --- 登録したパスキー(WebAuthn の公開鍵。passkey.py)
CREATE TABLE IF NOT EXISTS passkeys (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    credential_id TEXT NOT NULL UNIQUE,      -- 認証器が作った ID(base64url)
    public_key BLOB NOT NULL,                -- COSE 形式の公開鍵
    sign_count INTEGER NOT NULL DEFAULT 0,   -- 認証器の署名回数(巻き戻りは複製の疑いとして拒否する)
    rp_id TEXT NOT NULL,                     -- 登録したときの RP ID(NEWS_PASSKEY_ORIGIN のホスト名)
    name TEXT NOT NULL DEFAULT '',           -- 利用者が付けた名前
    transports TEXT NOT NULL DEFAULT '[]',   -- 認証器との接続方法(JSON 配列)
    aaguid TEXT NOT NULL DEFAULT '',
    multi_device INTEGER NOT NULL DEFAULT 0, -- 1: 端末間で同期されうるパスキー
    backed_up INTEGER NOT NULL DEFAULT 0,    -- 1: バックアップ(同期)済み
    created_at TEXT NOT NULL,
    last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_passkeys_user ON passkeys(user_id);

-- パスキーの登録のチャレンジ(1 回だけ・5 分以内に使える。token はセッションと利用者から作ったハッシュ)
CREATE TABLE IF NOT EXISTS passkey_challenges (
    token TEXT PRIMARY KEY,
    purpose TEXT NOT NULL,                   -- register(ログインのチャレンジは署名した Cookie に入れ、ここには置かない)
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,  -- register のときだけ
    challenge TEXT NOT NULL,                 -- base64url
    next TEXT NOT NULL DEFAULT '/',          -- (使っていない)
    name TEXT NOT NULL DEFAULT '',           -- 登録するパスキーの名前
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
-- 使用済みのログインのチャレンジ(SHA-256)。同じ応答を 2 度使わせない。チャレンジの期限が過ぎたら消す
CREATE TABLE IF NOT EXISTS passkey_used_challenges (
    digest TEXT PRIMARY KEY,
    expires_at TEXT NOT NULL
);
-- --- /passkey ---

-- 利用者ごとの AI・翻訳サービスの API キー(aikeys.py)。sealed は暗号化した値で、鍵はデータベースには入れない
CREATE TABLE IF NOT EXISTS user_ai_keys (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    service TEXT NOT NULL,                   -- claude / openai_compat / deepl / google / openai / gemini
    sealed TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_error TEXT,                         -- サービスがこのキーを受け付けなかったときの説明(使えたら NULL に戻す)
    last_error_at TEXT,
    PRIMARY KEY (user_id, service)
);

CREATE TABLE IF NOT EXISTS login_failures (
    username TEXT PRIMARY KEY,
    count INTEGER NOT NULL DEFAULT 0,
    last_at TEXT NOT NULL,
    -- --- twofa --- ロック(auth.py)
    locked_until TEXT,                       -- ロックが解ける時刻(NULL はロックしていない)
    lock_level INTEGER NOT NULL DEFAULT 0    -- 続けてロックした回数(ロックの時間を倍にしていく)
);

CREATE TABLE IF NOT EXISTS feeds (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL DEFAULT '',
    site_url TEXT NOT NULL DEFAULT '',
    etag TEXT,
    last_modified TEXT,
    status TEXT NOT NULL DEFAULT 'new',      -- new / ok / error / dead / disabled
    last_error TEXT,
    error_count INTEGER NOT NULL DEFAULT 0,
    last_fetched_at TEXT,
    last_success_at TEXT,
    last_entry_at TEXT,
    next_fetch_at TEXT,
    created_at TEXT NOT NULL,
    -- --- pagefeed ---
    kind TEXT NOT NULL DEFAULT 'feed'        -- feed: RSS/Atom など / page: フィードの無いページの監視(pagefeed.py)
    -- --- /pagefeed ---
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    feed_id INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
    folder TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    keep_until TEXT,                         -- 「整理の候補」で「残す」を選んだら、この時刻まで候補に出さない
    UNIQUE (user_id, feed_id)
);

CREATE TABLE IF NOT EXISTS articles (
    id INTEGER PRIMARY KEY,
    url_key TEXT NOT NULL UNIQUE,            -- 行を一意に決めるキー("f<フィード ID>:" + 正規化した URL など。urls.py)
    url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    summary_html TEXT NOT NULL DEFAULT '',
    text_snippet TEXT NOT NULL DEFAULT '',
    image_url TEXT,
    full_html TEXT,
    full_status TEXT,                        -- NULL / ok / failed
    full_fetched_at TEXT,
    is_ad INTEGER NOT NULL DEFAULT 0,
    ad_reason TEXT,
    lang TEXT,                               -- ja / foreign(NULL は未判定)
    title_ja TEXT,                           -- 見出しの日本語訳
    title_ja_at TEXT,                        -- 見出しの翻訳を試みた時刻
    trans_html TEXT,                         -- 本文の日本語訳(無害化済み)
    trans_hash TEXT,                         -- 翻訳したときの見出し+本文のハッシュ
    trans_at TEXT,
    trans_provider TEXT,                     -- 本文を翻訳したサービス(claude / deepl など)
    vuln INTEGER,                            -- 1: 脆弱性関連のニュース(NULL は未判定)
    vuln_ver INTEGER,                        -- 判定したときのルールの版(vuln.VERSION)
    vuln_ai TEXT,                            -- AI による要約・製品・深刻度など(JSON)
    vuln_ai_at TEXT,
    -- --- later_add ---
    owner_id INTEGER REFERENCES users(id) ON DELETE CASCADE,  -- URL を指定して入れた利用者(その利用者だけの記事。NULL はフィードの記事)
    url_base TEXT                            -- フィードの記事の URL(urls.article_key)。同じ URL の記事を探すのに使う
);
CREATE INDEX IF NOT EXISTS idx_articles_published ON articles(published_at);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS translation_log (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    article_id INTEGER NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_translation_log ON translation_log(user_id, at);

CREATE TABLE IF NOT EXISTS article_feeds (
    article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    feed_id INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
    guid TEXT NOT NULL,
    PRIMARY KEY (article_id, feed_id)
);
CREATE INDEX IF NOT EXISTS idx_article_feeds_feed ON article_feeds(feed_id);

-- 保持日数を過ぎて消した記事のうち、フィードにまだ載っているかもしれないもの(fetcher.purge_old が書く)。
-- 日時の無い記事が、消した後の取得で新着として戻らないようにする
CREATE TABLE IF NOT EXISTS purged_entries (
    feed_id INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
    guid TEXT NOT NULL,
    entry_date TEXT,                        -- フィードに書いてあった日時(消したときは記事の公開日時)
    last_seen_at TEXT NOT NULL,             -- 最後にフィードに載っていた時刻
    PRIMARY KEY (feed_id, guid)
) WITHOUT ROWID;
CREATE UNIQUE INDEX IF NOT EXISTS idx_article_feeds_guid ON article_feeds(feed_id, guid);

CREATE TABLE IF NOT EXISTS user_articles (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    ai_score REAL,
    ai_reason TEXT,
    ai_scored_at TEXT,
    local_score REAL,
    score REAL,
    read_at TEXT,
    orig_opened_at TEXT,                     -- 一覧の「元記事を開く」で元記事を開いた最初の時刻(フィードの整理に使う)
    starred INTEGER NOT NULL DEFAULT 0,      -- 1: 「あとで読む」に入れた
    starred_at TEXT,                         -- 「あとで読む」に入れた時刻
    later_done_at TEXT,                      -- 「あとで読む」で読み終えた時刻(NULL はこれから読む)
    feedback INTEGER NOT NULL DEFAULT 0,     -- 1: 興味あり / -1: 興味なし
    hidden INTEGER NOT NULL DEFAULT 0,
    opened_at TEXT,                          -- --- read-history --- 記事画面で最後に開いた時刻
    local_reason TEXT,                       -- --- local_reason --- ローカル判定の理由(「一致: 語A・語B」など)
    -- --- later_add ---
    url_added_at TEXT,                       -- URL を指定して「あとで読む」に入れた時刻(この利用者にだけ記事を見せる目印)
    PRIMARY KEY (user_id, article_id)
);
CREATE INDEX IF NOT EXISTS idx_user_articles_score ON user_articles(user_id, score);

-- --- read-history ---
-- 「すべて既読にする」で既読にした記事(1 回分ずつ。「元に戻す」に使う。history.py が利用者ごとに 20 件・7 日まで残す)
CREATE TABLE IF NOT EXISTS read_batches (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    article_ids TEXT NOT NULL,               -- 既読にした記事の ID(JSON の配列)
    undone_at TEXT                           -- 取り消した時刻(NULL はまだ取り消していない)
);
CREATE INDEX IF NOT EXISTS idx_read_batches_user ON read_batches(user_id, id);
CREATE INDEX IF NOT EXISTS idx_user_articles_read ON user_articles(user_id, read_at);
-- --- /read-history ---

-- Web 検索でおすすめを集めた実行の記録(検索回数の上限と再検索の間隔に使う)
CREATE TABLE IF NOT EXISTS web_search_runs (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,                    -- running / ok / error
    max_uses INTEGER NOT NULL DEFAULT 0,     -- この実行で許した検索回数
    searches INTEGER NOT NULL DEFAULT 0,     -- 実際の検索回数(課金対象)
    found INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_web_search_runs ON web_search_runs(user_id, started_at);

-- Web 検索で見つけた記事(購読フィードの記事とは別に、利用者ごとに持つ)
CREATE TABLE IF NOT EXISTS web_picks (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    run_id INTEGER,
    url TEXT NOT NULL,
    url_key TEXT NOT NULL,
    title TEXT NOT NULL,
    title_ja TEXT,
    source TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    page_age TEXT,
    found_at TEXT NOT NULL,
    opened_at TEXT,
    dismissed_at TEXT,
    UNIQUE (user_id, url_key)
);

CREATE TABLE IF NOT EXISTS job_log (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    detail TEXT
);

-- 全文検索の索引(article_fts、search.py)にまだ反映していない記事
CREATE TABLE IF NOT EXISTS search_pending (
    article_id INTEGER PRIMARY KEY
);

-- ミュート(表示しない語)を含む記事(利用者ごと。mute.py が維持する)
CREATE TABLE IF NOT EXISTS mute_hits (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, article_id)
);
CREATE INDEX IF NOT EXISTS idx_mute_hits_article ON mute_hits(article_id);
-- --- watch ---
-- 注目語を含む記事(利用者ごと。watch.py が維持する。mute_hits と同じ作り)
CREATE TABLE IF NOT EXISTS watch_hits (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, article_id)
);
CREATE INDEX IF NOT EXISTS idx_watch_hits_article ON watch_hits(article_id);
-- --- /watch ---
-- 外部 AI・翻訳 API の呼び出しごとの利用量(管理画面の「AI の利用量」。usage.RETENTION_DAYS 日で消す)
-- トークン数などは応答から分かったものだけ入れる(分からないものは NULL)
CREATE TABLE IF NOT EXISTS ai_usage (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    feature TEXT NOT NULL,                   -- recommend / profile / title_translate / body_translate / vuln / web_search / summary
    service TEXT NOT NULL,                   -- claude / openai / gemini / deepl / google
    model TEXT NOT NULL DEFAULT '',
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- NULL は利用者に結び付かない処理(見出しの翻訳など)
    input_tokens INTEGER,                    -- Claude はキャッシュを除いた入力
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,              -- 5 分・1 時間の合計
    cache_write_1h_tokens INTEGER,
    web_searches INTEGER,
    chars INTEGER                            -- 機械翻訳に送った文字数
);

-- 要注意の脆弱性を通知した記録(同じ CVE などを二度通知しない。notify.py が古いものを消す)
-- key は「CVE-2026-1234」「a:<記事 id>」「p:<製品名>」
CREATE TABLE IF NOT EXISTS vuln_notified (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);

-- CISA の「悪用が確認された脆弱性」(KEV)の一覧(kev.py が 1 日 1 回入れ替える)
CREATE TABLE IF NOT EXISTS kev (
    cve TEXT PRIMARY KEY,                    -- 大文字の CVE 番号
    vendor TEXT NOT NULL DEFAULT '',
    product TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    date_added TEXT NOT NULL DEFAULT ''
);

-- 記事の要点(AI)を作った記録(1 人あたり 24 時間の上限に使う。2 日より古いものは消す)
-- --- later_add ---
-- URL を指定して「あとで読む」に入れるときにページを取得した記録(1 人あたり 1 時間の上限に使う。1 日より古いものは消す)
CREATE TABLE IF NOT EXISTS later_add_log (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_later_add_log ON later_add_log(user_id, at);

CREATE TABLE IF NOT EXISTS summary_log (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    article_id INTEGER NOT NULL,
    at TEXT NOT NULL
);

-- --- share ---
-- 記事の共有先(Discord・Slack の Incoming Webhook。利用者ごと。webhook_url は秘密なので画面には伏せて出す)
CREATE TABLE IF NOT EXISTS share_destinations (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,                      -- discord / slack
    webhook_url TEXT NOT NULL,               -- share.validate_webhook で確かめて組み立て直した URL
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    last_status TEXT,                        -- ok / error
    UNIQUE (user_id, webhook_url)
);
-- Webhook に送った記録(1 時間あたりの回数制限に使う。share.LOG_KEEP_DAYS 日より古いものは消す)
CREATE TABLE IF NOT EXISTS share_log (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    destination_id INTEGER,
    article_id INTEGER,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_share_log ON share_log(user_id, at);
-- --- /share ---
-- --- pagefeed ---
-- ページ監視(kind = 'page' のフィード)で記事を読み取る XPath のルール(pagefeed.py。フィードごとに 1 つ)
CREATE TABLE IF NOT EXISTS page_rules (
    feed_id INTEGER PRIMARY KEY REFERENCES feeds(id) ON DELETE CASCADE,
    rule TEXT NOT NULL,                      -- JSON {item, link, title, date?}
    source TEXT NOT NULL,                    -- heuristic / ai
    version INTEGER NOT NULL DEFAULT 1,      -- 作り直すたびに 1 増える
    created_at TEXT NOT NULL,                -- 今のルールを作った時刻
    last_ok_at TEXT,                         -- 最後に問題なく読み取れた時刻
    last_item_count INTEGER NOT NULL DEFAULT 0,
    last_links TEXT NOT NULL DEFAULT '[]',   -- 最後に読み取れた記事のキー(JSON。連続性の判定に使う)
    fail_count INTEGER NOT NULL DEFAULT 0,   -- 作り直しに続けて失敗した回数
    ai_attempt_at TEXT,                      -- 最後に AI で作り直しを試した時刻
    ai_attempts_day INTEGER NOT NULL DEFAULT 0,
    note TEXT,                               -- 利用者に見せる直近の変更(例: AI で読み取り方を更新しました)
    changed_at TEXT,
    prev_rule TEXT,                          -- 仮のルール(tentative)のときの前のルール(JSON。戻すために残す)
    prev_source TEXT,
    tentative_since TEXT                     -- 仮のルールにした時刻(確定したら NULL)
);
-- ページ監視で AI を使った記録(全体の 24 時間の上限・フィードごとの間隔・利用者ごとの上限に使う。2 日で消す)
CREATE TABLE IF NOT EXISTS page_ai_log (
    feed_id INTEGER,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    at TEXT NOT NULL,
    refunded INTEGER NOT NULL DEFAULT 0      -- 1: AI が答える前に時間切れになり、全体・利用者ごとの回数に数えない
);
CREATE INDEX IF NOT EXISTS idx_page_ai_log ON page_ai_log(at);
-- --- /pagefeed ---

-- --- digest --- 未読ダイジェスト(digest.py)。sections は記事の ID と AI が書いた文章だけの JSON
CREATE TABLE IF NOT EXISTS digests (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,                    -- running / ok / error
    folder TEXT,                             -- 対象のフォルダ(NULL はすべてのフォルダ)
    hours INTEGER NOT NULL,                  -- 対象の期間(時間)
    use_ai INTEGER NOT NULL DEFAULT 0,       -- 1: AI でまとめる
    charged INTEGER NOT NULL DEFAULT 0,      -- 1: 24 時間の回数に数える(AI の応答が 1 つも無ければ 0 に戻す)
    upto INTEGER,                            -- 作り始めたときの、対象の記事の最大の ID
    total_unread INTEGER NOT NULL DEFAULT 0, -- 作り始めたときの、期間内の未読の数
    article_count INTEGER NOT NULL DEFAULT 0, -- まとめた記事の数
    progress_done INTEGER NOT NULL DEFAULT 0,
    progress_total INTEGER NOT NULL DEFAULT 0,
    ai_failed INTEGER NOT NULL DEFAULT 0,    -- AI でまとめられなかったフォルダの数
    ai_responses INTEGER NOT NULL DEFAULT 0, -- AI の応答が返った回数(0 なら費用がかかっていないので回数に数えない)
    sections TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_digests_user ON digests(user_id, created_at);
-- --- /digest ---

-- --- mcp --- MCP(AI アプリからの接続)のアクセストークン(mcptoken.py)
CREATE TABLE IF NOT EXISTS mcp_tokens (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL DEFAULT '',
    token_hash TEXT NOT NULL UNIQUE,         -- トークンの SHA-256(16 進)。トークンそのものは保存しない
    hint TEXT NOT NULL DEFAULT '',           -- 見分けるための末尾 4 文字
    can_write INTEGER NOT NULL DEFAULT 0,    -- 1: 「あとで読む」への追加も許す
    created_at TEXT NOT NULL,
    expires_at TEXT,                         -- NULL は無期限
    last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_mcp_tokens_user ON mcp_tokens(user_id);
-- --- /mcp ---

-- --- oauth --- claude.ai などの OAuth での接続(oauth.py)。トークンと認可コードはハッシュだけを保存する
CREATE TABLE IF NOT EXISTS oauth_grants (            -- 利用者が許可した接続(リフレッシュトークン 1 つにつき 1 行)
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    client_id TEXT NOT NULL,                 -- クライアントの Client ID Metadata Document の URL
    client_host TEXT NOT NULL,               -- 画面に出す、client_id のホスト名
    client_name TEXT NOT NULL DEFAULT '',    -- クライアントが名乗った名前(自己申告)
    redirect_uri TEXT NOT NULL,
    can_write INTEGER NOT NULL DEFAULT 0,
    refresh_hash TEXT NOT NULL UNIQUE,       -- 今のリフレッシュトークンの SHA-256
    prev_refresh_hash TEXT,                  -- 1 つ前のリフレッシュトークン(使い回しの検出)
    rotated_at TEXT,
    refresh_expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_oauth_grants_user ON oauth_grants(user_id);
CREATE INDEX IF NOT EXISTS idx_oauth_grants_prev ON oauth_grants(prev_refresh_hash);
CREATE TABLE IF NOT EXISTS oauth_codes (             -- 認可コード(5 分、1 回だけ)
    code_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    client_id TEXT NOT NULL,
    client_host TEXT NOT NULL,
    client_name TEXT NOT NULL DEFAULT '',
    redirect_uri TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    can_write INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT,                            -- 使った時刻(2 度目の使用を検出して、その接続を取り消す)
    grant_id INTEGER                         -- このコードから作った接続
);
CREATE TABLE IF NOT EXISTS oauth_access (            -- アクセストークン(1 時間)
    id INTEGER PRIMARY KEY,
    grant_id INTEGER NOT NULL REFERENCES oauth_grants(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    can_write INTEGER NOT NULL DEFAULT 0,    -- このトークンで書き込めるか(更新でスコープを狭めたときは 0)
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oauth_access_grant ON oauth_access(grant_id);
-- --- /oauth ---
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# 既存のデータベースに後から足した列(CREATE TABLE IF NOT EXISTS では追加されないため)
_ADDED_COLUMNS = [
    ("users", "mark_read_on_scroll", "INTEGER NOT NULL DEFAULT 1"),
    ("users", "translate_titles", "INTEGER NOT NULL DEFAULT 1"),
    ("users", "translate_body_auto", "INTEGER NOT NULL DEFAULT 0"),
    ("articles", "lang", "TEXT"),
    ("articles", "title_ja", "TEXT"),
    ("articles", "title_ja_at", "TEXT"),
    ("articles", "trans_html", "TEXT"),
    ("articles", "trans_hash", "TEXT"),
    ("articles", "trans_at", "TEXT"),
    ("users", "vuln_digest", "INTEGER NOT NULL DEFAULT 1"),
    ("articles", "vuln", "INTEGER"),
    ("articles", "vuln_ver", "INTEGER"),
    ("articles", "vuln_ai", "TEXT"),
    ("articles", "vuln_ai_at", "TEXT"),
    ("articles", "trans_provider", "TEXT"),
    ("user_articles", "starred_at", "TEXT"),
    ("user_articles", "later_done_at", "TEXT"),
    ("users", "web_search", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "web_search_daily", "INTEGER"),
    ("users", "mute_words", "TEXT NOT NULL DEFAULT ''"),  # 表示しない語(1 行 1 語)
    ("articles", "norm_text", "TEXT"),  # ミュート判定用に見出し・訳・本文冒頭を正規化したもの(mute.py)
    ("articles", "ai_summary", "TEXT"),            # 記事の要点(AI)。日本語 3 項目の JSON 配列
    ("articles", "ai_summary_hash", "TEXT"),       # 要点を作ったときの見出し+本文のハッシュ(変わったら作り直す)
    ("articles", "ai_summary_at", "TEXT"),
    ("users", "summary_auto", "INTEGER NOT NULL DEFAULT 0"),  # 1: 記事を開いたら要点を自動で表示する
    ("articles", "cluster_id", "INTEGER"),            # 同じニュースのまとまりの ID(cluster.py。NULL はまとめない)
    ("articles", "cluster_ver", "INTEGER"),           # まとめる判定をしたときのルールの版(cluster.VERSION)
    ("users", "cluster_news", "INTEGER NOT NULL DEFAULT 1"),  # 1: 同じニュースを一覧でまとめる
    ("users", "list_order", "TEXT NOT NULL DEFAULT 'new'"),   # 一覧の並び順: new(公開の新しい順)/ old(古い順)
    # --- twofa ---
    ("users", "totp_enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "totp_secret", "TEXT"),
    ("users", "totp_last_step", "INTEGER"),
    ("users", "totp_enabled_at", "TEXT"),
    ("users", "totp_pending_secret", "TEXT"),
    ("users", "totp_pending_at", "TEXT"),
    ("users", "totp_pending_session", "TEXT"),
    ("users", "failed_logins", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "failed_login_at", "TEXT"),
    ("users", "login_notice", "TEXT"),
    ("login_failures", "locked_until", "TEXT"),
    ("login_failures", "lock_level", "INTEGER NOT NULL DEFAULT 0"),
    # --- /twofa ---
    # --- read-history ---
    ("user_articles", "opened_at", "TEXT"),           # 記事画面で最後に開いた時刻(「最近読んだ」の「開いた記事」)
    # --- display-prefs ---
    ("users", "pref_font", "TEXT NOT NULL DEFAULT 'm'"),
    ("users", "pref_line_height", "TEXT NOT NULL DEFAULT 'normal'"),
    ("users", "pref_width", "TEXT NOT NULL DEFAULT 'standard'"),
    ("users", "pref_theme", "TEXT NOT NULL DEFAULT 'auto'"),
    # --- /display-prefs ---
    # --- watch ---
    ("users", "watch_words", "TEXT NOT NULL DEFAULT ''"),     # 注目語(1 行 1 語。watch.py)
    # --- local_reason ---
    ("user_articles", "local_reason", "TEXT"),                # ローカル判定の理由(recommend.local_reason)
    # --- later_add ---
    ("user_articles", "url_added_at", "TEXT"),  # URL を指定して「あとで読む」に入れた時刻(later_add.py)
    ("articles", "owner_id", "INTEGER REFERENCES users(id) ON DELETE CASCADE"),  # URL で入れた利用者だけの記事
    ("articles", "url_base", "TEXT"),  # フィードの記事の URL(urls.article_key)
    # --- share ---
    ("users", "share_mastodon", "TEXT NOT NULL DEFAULT ''"),  # 共有に使う Mastodon のサーバー名(例 mastodon.social)
    # --- /share ---
    # --- pagefeed ---
    ("feeds", "kind", "TEXT NOT NULL DEFAULT 'feed'"),  # page: フィードの無いページの監視(pagefeed.py)
    ("page_rules", "prev_rule", "TEXT"),        # 仮のルールのときの前のルール
    ("page_rules", "prev_source", "TEXT"),
    ("page_rules", "tentative_since", "TEXT"),  # 仮のルールにした時刻
    ("page_ai_log", "refunded", "INTEGER NOT NULL DEFAULT 0"),  # 時間切れで返した AI の枠(回数に数えない)
    # --- /pagefeed ---
    ("user_articles", "orig_opened_at", "TEXT"),      # 一覧の「元記事を開く」で元記事を開いた最初の時刻(フィードの整理の候補に使う)
    ("subscriptions", "keep_until", "TEXT"),          # 「整理の候補」で「残す」を選んだときの期限
    ("users", "notify_service", "TEXT NOT NULL DEFAULT ''"),
    ("users", "notify_url", "TEXT NOT NULL DEFAULT ''"),
    ("users", "notify_token", "TEXT NOT NULL DEFAULT ''"),
    ("users", "notify_level", "TEXT NOT NULL DEFAULT 'critical'"),
    ("users", "notify_since", "TEXT"),
    ("users", "notify_last_at", "TEXT"),
    ("users", "notify_last_error", "TEXT"),
    ("users", "passkey_handle", "TEXT"),  # --- passkey --- パスキーに入れる利用者の ID
    # --- thumbs --- 記事一覧のサムネイル(thumbs.py)
    ("users", "show_thumbs", "INTEGER NOT NULL DEFAULT 1"),  # 1: 一覧に画像(無ければ NO IMAGE)を出す
    ("articles", "thumb_state", "TEXT"),   # ok / none(画像が無い)/ failed(取れなかった)/ NULL(未確認)
    ("articles", "thumb_key", "TEXT"),     # 保存した画像のキー(元の画像の URL の SHA-256)
    ("articles", "thumb_at", "TEXT"),
    # --- aikeys --- 利用者ごとの API キー(aikeys.py)
    ("users", "ai_provider", "TEXT NOT NULL DEFAULT ''"),         # AI 機能に使うサービス(空は自動)
    ("users", "translate_provider", "TEXT NOT NULL DEFAULT ''"),  # 翻訳エンジン(空は自動)
    ("articles", "title_ja_by", "INTEGER"),  # 見出しの翻訳に API キーを使った利用者(24 時間の上限の計算に使う)
    ("articles", "vuln_ai_by", "INTEGER"),   # 脆弱性の AI の補足に API キーを使った利用者(同上)
]


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, decl in _ADDED_COLUMNS:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            if (table, column) == ("users", "translate_provider"):
                # 以前の版で管理者が選んだ全員共通の翻訳エンジンを、それぞれの利用者の選択として引き継ぐ
                conn.execute("UPDATE users SET translate_provider = COALESCE("
                             "(SELECT value FROM app_settings WHERE key = 'translate_provider'), '')")
    # 後から足した列を使う索引
    conn.execute("CREATE INDEX IF NOT EXISTS idx_articles_vuln ON articles(vuln, published_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_articles_later ON user_articles(user_id, starred, starred_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_usage_at ON ai_usage(at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_summary_log ON summary_log(user_id, at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_articles_cluster ON articles(cluster_id)")
    # 記事を消すとき、利用者ごとの記録も消す(外部キー)。記事の側から引く索引が無いと、1 件ごとに表全体を読む
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_articles_article ON user_articles(article_id)")
    # 「開いた」記録を取り始めた時刻(フィードの整理で「読まれていない」と判断するのは、この時刻から一定期間たってから)
    conn.execute("INSERT OR IGNORE INTO app_settings(key, value) VALUES ('open_tracking_since', ?)", (now_iso(),))
    # --- passkey --- ユーザー名を入力しないログインで、パスキーの持ち主を一意に決めるため
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_passkey_handle ON users(passkey_handle) "
                 "WHERE passkey_handle IS NOT NULL")
    # --- read-history ---
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_articles_opened ON user_articles(user_id, opened_at)")
    # 以前のスターは「あとで読む」に入れた時刻が無いので、移行した時刻を入れておく(並び順に使う)
    conn.execute("UPDATE user_articles SET starred_at = ? WHERE starred = 1 AND starred_at IS NULL", (now_iso(),))
    # 記事の全文検索の索引(FTS5)とトリガー
    from . import search
    search.setup(conn)
    # ミュート(表示しない語)の判定用の列の索引とトリガー
    from . import mute
    mute.setup(conn)
    # --- later_add --- URL で入れた利用者だけの記事(利用者の削除で消す外部キーの索引)と、以前の版の記事の移行
    conn.execute("CREATE INDEX IF NOT EXISTS idx_articles_owner ON articles(owner_id) WHERE owner_id IS NOT NULL")
    from . import later_add
    later_add.migrate(conn)
    # フィードの記事の URL(url_base)。以前の版のフィードの記事は url_key が URL そのもの("//" で始まる)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_articles_url_base ON articles(url_base) WHERE url_base IS NOT NULL")
    conn.execute("""UPDATE articles SET url_base = url_key
                    WHERE url_base IS NULL AND owner_id IS NULL AND url_key LIKE '//%'""")


# 問い合わせの計画に使う統計(ANALYZE)を取り直す間隔と、取り始める記事の件数、索引 1 つで調べる行数の目安
ANALYZE_INTERVAL = timedelta(days=1)
ANALYZE_MIN_ARTICLES = 1000
ANALYZE_LIMIT = 400


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._lock = threading.RLock()
        self._local = threading.local()
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            _migrate(conn)
        self.analyze()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            self._local.conn = conn
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """スレッドごとの接続を返す。ブロック終了時にコミットする。"""
        conn = self._conn()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def query(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(sql, params).fetchone()

    def execute(self, sql: str, params: tuple | dict = ()) -> int:
        with self.connect() as conn:
            cur = conn.execute(sql, params)
            # INSERT は追加した行の id、それ以外(UPDATE・DELETE)は変更した行数を返す。
            # sqlite3 の lastrowid は接続で最後に INSERT した行のままなので、DELETE などでは使わない。
            if sql.lstrip().upper().startswith(("INSERT", "REPLACE")):
                return cur.lastrowid or cur.rowcount
            return cur.rowcount

    def analyze(self) -> bool:
        """問い合わせの計画に使う統計を取り直す(1 日 1 回まで。取ったら True)。

        統計が無いと、記事が増えたときに SQLite が遠回りの読み方を選ぶ(脆弱性まとめや検索が遅くなる)。
        統計は接続を開いたときに読まれるので、起動時(ほかの接続を開く前)と定期処理で取る。
        """
        row = self.one("SELECT value FROM app_settings WHERE key = 'analyzed_at'")
        if row and row["value"] > (datetime.now(timezone.utc) - ANALYZE_INTERVAL).isoformat():
            return False
        if self.one("SELECT COUNT(*) AS n FROM (SELECT 1 FROM articles LIMIT ?)", (ANALYZE_MIN_ARTICLES,))["n"] < ANALYZE_MIN_ARTICLES:
            return False
        with self.connect() as conn:
            conn.execute(f"PRAGMA analysis_limit = {int(ANALYZE_LIMIT)}")
            conn.execute("ANALYZE")
            conn.execute("INSERT OR REPLACE INTO app_settings(key, value) VALUES ('analyzed_at', ?)", (now_iso(),))
        return True
