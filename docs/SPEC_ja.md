# kiji 仕様書

[English](SPEC_en.md)

この文書は、同じリポジトリにあるコードの動きを説明します(コードと一緒に更新します。版ごとの変更は [changelog.md](../changelog.md))。

コードを読む開発者(人と AI)向けに、構成と振る舞いをまとめたものです。利用者向けの説明と設置手順は [README_ja.md](../README_ja.md) にあります。構成やツール仕様を変えたら、この文書も更新してください(更新の決まりは「版番号と更新の決まり」の章)。

## 概要

### 何をするアプリか

kiji は、登録した RSS/Atom フィードを定期的に取得し、利用者ごとに「興味を持ちそうな記事」を上位に並べる、セルフホスト型のニュースリーダー(Web アプリ)です。主な機能は次のとおりです。

- フィードの取得と記事の保存(複数のフィードに出る同じ記事は 1 件にまとめる)
- 広告記事の判定と、記事 HTML からの広告・トラッキング要素の除去
- 元記事ページからの本文抽出
- おすすめの判定(ローカル判定と、Claude API または OpenAI 互換 API による AI 判定)。AI の理由が無いときはローカル判定の理由を出す
- 注目語(登録した語を含む記事に印を付け、おすすめの先頭に置く)と、記事画面の関連記事
- 外国語記事の見出し・本文の日本語訳(Claude・DeepL・Google 翻訳・OpenAI・Gemini)
- 脆弱性関連ニュースのまとめ(脆弱性まとめ)
- Claude API の Web 検索ツールで、購読外のサイトからおすすめ記事を探す機能
- 記事の全文検索と、表示しない語(ミュート)の登録
- AI による記事の要点(日本語 3 項目)
- 溜まった未読記事を、フォルダごと・話題ごとに AI がまとめた記事にする「未読ダイジェスト」(元記事へのリンク付き)
- 読んだ記事の履歴と、「すべて既読にする」の取り消し
- 表示の設定(文字の大きさ・行間・本文の幅・配色)
- 購読していないページを「あとで読む」に入れる機能(ブックマークレット・Android の共有・iPhone のショートカット・貼り付け)
- 記事の共有(X・Bluesky・Mastodon・リンクのコピー、Discord・Slack の Incoming Webhook)
- 2 段階認証(TOTP とリカバリーコード)
- パスキー(WebAuthn)でのログイン(ユーザー名・パスワードの入力なし)
- フィードの無いサイトのページ監視(記事一覧の読み取り方を推定し、構成が変わったら推定と AI で作り直す)
- 別々のサイトが報じた同じニュースを、一覧で 1 件にまとめる機能
- 「あとで読む」の記事を端末に保存して、オフラインで読む機能(Service Worker)
- 外部 AI・翻訳 API の利用量と概算費用の記録(管理画面)
- データベースの毎日の自動バックアップと復元
- サイトの URL からのフィードの自動発見
- 「あとで読む」、スクロールでの既読、OPML の取り込み・書き出し

### 対象利用者

管理者が発行したアカウントで使う、少人数(家族や知人など)での利用を想定しています。利用者ごとに購読・既読・反応・興味プロファイルを分けて持ちます。利用者の自己登録の機能はありません。

### 公開の前提

- 実装は Python 3.11 以上(設置先は 3.14 を想定し、3.14 で全試験が通ることを確かめています)・FastAPI・SQLite(1 ファイル)です。コンテナは使わず、Python の仮想環境(venv)と systemd で動かします。
- 既定では `127.0.0.1:8000` で待ち受けます(`NEWS_HOST`・`NEWS_PORT`)。利用者は Tailscale Serve やリバースプロキシ(nginx・Caddy など)を経由して HTTPS で開く想定です。
- サブパス(例 `/kiji`)の下に置くこともできます(`NEWS_ROOT_PATH`)。

## ディレクトリとモジュール構成

### リポジトリ直下

| パス | 役割 |
|---|---|
| `newsreader/` | アプリ本体(Python パッケージ) |
| `newsreader/templates/` | Jinja2 テンプレート |
| `newsreader/static/` | CSS・JavaScript・アイコン・Web マニフェスト |
| `deploy/` | 設置スクリプト、systemd ユニット、設定ファイルの見本 |
| `tests/` | pytest の試験 |
| `tools/` | 開発用の補助スクリプト |
| `docs/` | 仕様書(この文書と英語版) |
| `changelog.md` | 開発の記録(版ごとの変更) |
| `requirements.txt` | 依存パッケージ(版を固定) |
| `README.md` / `README_ja.md` / `README_en.md` | 入口と、利用者向けの説明・設置手順 |
| `AGENTS.md` | 開発の決まり(このリポジトリに固有のもの。正本) |
| `AGENTS-miru.md` | 開発の決まり(全プロジェクト共通のもの) |
| `CLAUDE.md` | Claude Code に `AGENTS.md` を読み込ませる |
| `LICENSE` | ライセンス(Apache License 2.0)の本文 |

### newsreader/ のモジュール

| モジュール | 役割 |
|---|---|
| `__init__.py` | 版番号 `__version__` |
| `__main__.py` | コマンドライン(`python -m newsreader <サブコマンド>`) |
| `config.py` | 環境変数から設定を読む(`Settings`、`load_settings()`、`normalize_root_path()`、`normalize_base_url()`)。読み込み時に `settings` を作る |
| `db.py` | SQLite のスキーマ、列の追加によるマイグレーション、スレッドごとの接続(`Database`)、`now_iso()` |
| `auth.py` | パスワードのハッシュ、セッション、CSRF トークンの照合、ログイン失敗の制限(試行の予約・ロックの延長・失敗のお知らせ、送信元ごとの制限 `LoginThrottle`)、ユーザー名・パスワードの長さの上限、画面のお知らせの署名(`flash_url()`・`read_flash()`) |
| `app.py` | FastAPI アプリ(`create_app()`)。画面・API のルート、セキュリティヘッダー、サブパス対応の `RootPathMiddleware`、テンプレートのフィルター |
| `jobs.py` | 定期ジョブ(`scheduler()`)と 1 回分の処理(`run_cycle()`) |
| `fetcher.py` | フィードの取得、記事の保存、失敗時の間隔の延長、古い記事の削除(`purge_old()`) |
| `adfilter.py` | 広告記事の判定(`detect_ad()`)と HTML の掃除・無害化(`clean_html()`) |
| `extract.py` | 元記事ページからの本文抽出(trafilatura) |
| `netguard.py` | 外部 URL 取得時の SSRF 対策(外部へ接続するクライアントを作る `client()`。接続時に名前解決して確かめたアドレスへ接続する `GuardedBackend`、要求ごとの名前解決の確認と応答時の接続先アドレスの確認の `event_hooks()`)、受信サイズの上限(`read_limited()`)、ログの秘密の値を伏せるフィルター(`install_log_redaction()`) |
| `urls.py` | URL の正規化(フィード URL、記事の重複判定キー、追跡用パラメータの除去) |
| `opml.py` | OPML の取り込み・書き出し |
| `recommend.py` | おすすめのローカル判定(理由 `local_reason` を含む)と AI 判定、興味プロファイルの AI による書き直し、AI 呼び出しの共通部分(`_create()`。OpenAI 互換のときは `openai_compat.py` に回す) |
| `aikeys.py` | 利用者ごとの API キー(暗号化しての保存、その利用者のキーだけを入れた設定を返す `for_user()`、以前の版の全体のキーの移行) |
| `aikeys_web.py` | 「AI の API キー」の設定画面とルート(登録・変更・削除、AI のサービスの選択) |
| `translate.py` | 言語判定、翻訳サービスの選択、見出し・本文の翻訳と保存 |
| `translators.py` | 翻訳サービスごとの呼び出し(Claude・DeepL・Google 翻訳・OpenAI・Gemini・OpenAI 互換) |
| `vuln.py` | 脆弱性関連ニュースの判別、AI による補足、まとめの組み立て |
| `kev.py` | CISA の「悪用が確認された脆弱性」(KEV)の一覧の取得と保存 |
| `notify.py` | 要注意の脆弱性の通知(ntfy・Discord・Slack への送信、対象の選び方、通知先の検証) |
| `feedcleanup.py` | 読んでいないフィードの整理の提案(設定画面の「整理の候補」) |
| `websearch.py` | Web 検索によるおすすめ(Claude API の Web 検索ツール。Claude のときだけ) |
| `search.py` | 記事の全文検索(SQLite FTS5 の索引 `article_fts` の維持と、検索の条件) |
| `mute.py` | ミュート(表示しない語)の判定と、語を含む記事の記録(`mute_hits`)。語の保存の回数制限と、照合の小分けの作り直し(注目語と共通) |
| `watch.py` | 注目語の保存と、語を含む記事の記録(`watch_hits`)、おすすめの先頭に置く記事の選択 |
| `terms.py` | ローカル判定の理由に使う、人が読める語(英数字の語・カタカナ語・漢字の語)の取り出し |
| `related.py` | 記事画面の関連記事(全文検索の候補と TF-IDF の似ている度合い) |
| `history.py` | 読んだ記事の履歴の一覧の条件と、「すべて既読にする」の記録(`read_batches`)と取り消し |
| `display.py` | 表示の設定(文字の大きさ・行間・本文の幅・配色)の選択肢と読み出し |
| `later_add.py` | 購読していないページを「あとで読む」に入れる処理(URL の検査、取得、本文の抽出、利用者ごとの記事の行、移行) |
| `share.py` | 記事の共有(SNS のリンク、Discord・Slack の Webhook の検査と送信、回数制限、URL の伏せ字) |
| `twofa.py` | 2 段階認証(TOTP、秘密鍵の暗号化、リカバリーコード、ログインの確認待ち) |
| `twofa_web.py` | 2 段階認証の画面とルート(ログインの 2 段階目、設定、管理者による解除) |
| `passkey.py` | パスキー(WebAuthn)。設定値の解釈、チャレンジ、登録とログインの検証(検証の手順は `webauthn` パッケージ) |
| `passkey_web.py` | パスキーの画面とルート(ログイン、設定での登録・削除、管理者による削除) |
| `mcp_server.py` | MCP サーバー(`/mcp`。JSON-RPC の処理、版の取り決め、ツールの定義と実装、トークンの確認と回数制限) |
| `mcp_web.py` | MCP のトークンの設定画面(発行・失効)と中継スクリプトのダウンロード |
| `mcptoken.py` | MCP のアクセストークン(発行、ハッシュでの照合、失効、期限切れの削除、トークンごとの回数制限) |
| `oauth.py` | claude.ai などから /mcp を使うための OAuth 2.1 の認可サーバー(メタデータ、Client ID Metadata Document の取得と確認、認可コード、トークンの発行・更新・確認・取り消し) |
| `oauth_web.py` | OAuth のルート(メタデータ、接続の許可の画面、トークンエンドポイント、設定画面での取り消し) |
| `public.py` | インターネットに公開する受け口(`NEWS_PUBLIC_PORT`)。/mcp と OAuth に要るパスだけを通す ASGI のラッパーと、画面の待ち受けと一緒に動かす処理 |
| `mcp_stdio.py` | Claude Desktop などのローカル(stdio)の MCP クライアントと `/mcp` をつなぐ中継スクリプト(標準ライブラリだけ。kiji の他のモジュールを読み込まない) |
| `openai_compat.py` | OpenAI 互換 Chat Completions API の呼び出し(構造化出力の方式の切り替え、期限、応答の JSON の取り出しと検査) |
| `pagefeed.py` | フィードの無いページの監視(購読、定期取得、読み取り方の作成・作り直し・仮のルール、AI の上限) |
| `pagerule.py` | ページ監視の読み取り方の言語(XPath の部分集合)の検査と組み立て、推定、評価(子プロセスで時間・メモリの上限付き) |
| `summarize.py` | 記事の要点(AI) |
| `digest.py` | 未読ダイジェスト(候補の選び方、AI でのまとめ、AI なしのまとめ、表示用の組み立て) |
| `digest_web.py` | 未読ダイジェストの画面と操作 |
| `cluster.py` | 同じニュースのまとめ(見出しの似ている度合いでの判定と、一覧でのまとめ) |
| `discover.py` | サイトの URL からのフィードの自動発見 |
| `usage.py` | 外部 AI・翻訳 API の利用量の記録と集計、Claude の単価表と OpenAI 互換の単価(設定時)による概算費用 |
| `backup.py` | データベースのバックアップ・世代の管理・復元 |
| `buildinfo.py` | 動いている版の情報(版番号、`INSTALL_INFO.json` のコミットと設置日時、`running.json` の読み書き、`version` サブコマンドの表示) |
| `thumbs.py` | 記事一覧のサムネイル(画像の候補の選び方、og:image の読み取り、SSRF 対策付きの取得、縮小の子プロセスの呼び出し、保存と削除) |
| `thumbwork.py` | サムネイルの縮小を行う子プロセスの本体(メモリ・CPU 時間を絞ってから Pillow で解析し、WebP にする) |

### templates/

| ファイル | 役割 |
|---|---|
| `base.html` | 共通の枠(上部バーと検索窓、CSS・JS の読み込み、`csrf-token`・`kiji-root`・`kiji-user` の meta) |
| `_sidebar.html` | サイドバー(おすすめと未読、すべての記事、あとで読む、最近読んだ、脆弱性まとめ、フォルダ) |
| `_macros.html` | 記事カード・行・操作ボタンのマクロ |
| `_vuln.html` | 脆弱性まとめの表示部品 |
| `_webpicks.html` | 「Web で見つけたおすすめ」欄(単独でも返す) |
| `_undo_read.html` | 「すべて既読にする」の後の「元に戻す」ボタン |
| `_share_menu.html` | 記事画面の「共有」メニュー |
| `_share_settings.html` | 設定画面の「共有」欄(Mastodon のサーバー名、Discord・Slack の共有先) |
| `home.html` | トップページと各一覧(未読・すべて・広告・あとで読む・最近読んだ・フォルダ・フィード) |
| `reader.html` | 記事画面(共有メニュー、関連記事を含む) |
| `vuln.html` | 脆弱性まとめの画面 |
| `digest.html` | 未読ダイジェストの画面 |
| `search.html` | 記事の検索と検索結果 |
| `muted.html` | ミュートで隠した記事の一覧 |
| `discover.html` | フィードの候補が複数見つかったときに選ぶ画面 |
| `page_offer.html` | フィードが見つからないときの「このページを監視して購読する」確認画面 |
| `later_add.html` | URL を「あとで読む」に入れる確認画面・貼り付け欄と、ブックマークレット・Android・iPhone の案内 |
| `settings.html` | 設定画面(興味プロファイル、読み方、表示、注目語、表示しない語、Web 検索、共有、脆弱性の通知、整理の候補、購読フィード、2 段階認証の状態、AI アプリから使う(MCP)、OPML、いちばん下に版番号) |
| `aikeys_settings.html` | 「AI の API キー」の設定画面(サービスごとの登録の状態、登録・変更・削除、AI のサービスの選択、自分のキーの利用量) |
| `twofa_settings.html` | 2 段階認証の設定画面(QR コード、リカバリーコード、作り直し、解除) |
| `admin.html` | 管理画面(アカウントと 2 段階認証の状態、動いている版と更新処理と最後のバックアップ、AI のサービス、フィードの状態、AI の利用量) |
| `login.html` / `password.html` | ログイン、パスワード変更 |
| `login_2fa.html` | ログインの 2 段階目(確認コードかリカバリーコードの入力) |
| `passkey_settings.html` | パスキーの設定画面(登録済みの一覧、追加、削除。未設定のサーバーでは設定の案内) |
| `oauth_consent.html` / `oauth_error.html` | AI アプリからの接続の許可の画面(OAuth)と、接続できないときの画面 |
| `mcp_settings.html` | AI アプリから使う(MCP)の設定画面(claude.ai からの接続の案内、接続中のアプリ、接続先、トークンの一覧・発行・失効、発行直後の接続手順) |

### static/

| ファイル | 役割 |
|---|---|
| `style.css` | 画面のスタイル |
| `passkey.js` | ログイン画面の「パスキーでログイン」と、設定画面でのパスキーの追加(`navigator.credentials` を呼び、結果を JSON で送る) |
| `app.js` | 画面の動き(反応ボタン、スクロールでの既読、本文取得と翻訳、要点(AI)、Web 検索の状態確認、履歴の未読に戻す、共有メニュー、キーボード操作など) |
| `later_add.js` | 「あとで読む」に入れる画面で、ブックマークレットと iPhone 用のアドレスを組み立てる |
| `offline.js` | Service Worker の登録と「この端末に保存」(オフライン中の操作の停止、保存したものの削除) |
| `sw.js` | Service Worker(`/sw.js` から配信。静的ファイルと保存した記事ページのキャッシュ) |
| `manifest.webmanifest` | Web マニフェスト(`start_url`・`scope` は相対の `../`。Android の共有の送り先 `share_target` は `../share`) |
| `icon.svg` | アイコンの元データ |
| `favicon.ico` / `favicon-32.png` / `apple-touch-icon.png` / `icon-192.png` / `icon-512.png` | アイコンの書き出し |
| `noimage.svg` | 画像の無い記事に一覧で出す「NO IMAGE」の絵(雉のマスコット。アイコンと同じ 5 色、背景は透明) |

### deploy/

| ファイル | 役割 |
|---|---|
| `install.sh` | 設置・更新スクリプト(root で実行) |
| `kiji.service` | systemd ユニット |
| `kiji-backup.service` / `kiji-backup.timer` | 毎日のバックアップの systemd ユニットとタイマー |
| `kiji.env.example` | 設定ファイルの見本(初回設置時に `/etc/kiji/kiji.env` に写す) |
| `kiji-admin` | 本番の設定・実行ユーザーで CLI を動かすラッパー |
| `profile.txt` | 初期の興味プロファイル(架空の見本) |
| `nginx-kiji-mcp.conf` / `nginx-kiji-mcp-proxy.conf` | 公開の受け口を nginx から出す設定例(MCP と OAuth のパスの `location`、Anthropic の接続元の制限と転送。install.sh は使わない) |

### tests/ と tools/

| パス | 役割 |
|---|---|
| `tests/conftest.py` | 試験用のフィード配信サーバー、設定・DB のフィクスチャ、利用者作成の補助 |
| `tests/test_*.py` | 機能ごとの試験(「試験」の章) |
| `tools/make_favicon.py` | `static/` の PNG から `favicon.ico` を作る(標準ライブラリのみ) |
| `tools/check_docs.py` | 文書の整合チェック(「試験」の章) |
| `tests/test_docs.py` | `tools/check_docs.py` を pytest から実行する |

## 設置と配置

### 配置先

| パス | 内容 |
|---|---|
| `/opt/kiji/app` | プログラム(`newsreader/`・`deploy/`・`docs/`・`requirements.txt`・`README*.md`・`changelog.md` を写したもの) |
| `/opt/kiji/app/INSTALL_INFO.json` | 設置の記録(コミット・未コミットの変更の有無・設置日時。`install.sh` が書く) |
| `/opt/kiji/app.old` | 直前の版 |
| `/opt/kiji/venv` | Python 仮想環境 |
| `/opt/kiji/venv.old` | 直前の仮想環境(Python の版が変わって作り直したときだけ) |
| `/etc/kiji/kiji.env` | 設定(所有 root:kiji、0640) |
| `/var/lib/kiji/news.db` | データ(`NEWS_DATA_DIR` の下の `news.db`) |
| `/var/lib/kiji/running.json` | 動いているサーバの版・コミット・起動日時・PID(サーバが起動時に書く、0640) |
| `/var/lib/kiji/backups` | バックアップ(`NEWS_BACKUP_DIR`、0700、kiji:kiji) |
| `/var/lib/kiji/ai-keys.secret` | 利用者ごとの API キーを暗号化する鍵(0600。`NEWS_SECRET_KEY` が無いときに、最初のキーの登録で自動で作る。バックアップには入れない) |
| `/var/lib/kiji/thumbs` | 記事一覧のサムネイル(縮小した WebP。`<キーの先頭 2 文字>/<キー>.webp`、0700。バックアップには入れない) |
| `/etc/systemd/system/kiji.service` | systemd ユニット |
| `/etc/systemd/system/kiji-backup.service` / `kiji-backup.timer` | 毎日のバックアップのユニットとタイマー |
| `/usr/local/bin/kiji-admin` | 管理コマンド |

### install.sh が行うこと

`sudo bash deploy/install.sh` で実行します。root でなければ終了します。設置と更新は同じ手順です。

1. Python 3.11 以上を探します(`KIJI_PYTHON` があればそれ、なければ `python3.14`〜`python3.11`、`python3` の順。新しい版を先に使う)。3.10 は、依存の Pillow 13 が対応しないので使いません。`venv` と `ensurepip` が使えなければ終了します。
2. システムユーザー `kiji` が無ければ作ります(ホーム `/var/lib/kiji`、ログインシェルなし)。
3. `/opt/kiji`(0755)、`/var/lib/kiji`(0750、kiji:kiji)、`/etc/kiji`(0750、root:kiji)を作ります。
4. コードを入れ替えます: `newsreader`・`deploy`・`docs`・`requirements.txt`・`README*.md`・`changelog.md`・`LICENSE`・`NOTICE` を `app.new` に写し、`__pycache__` を除き、設置の記録 `INSTALL_INFO.json` を書き、古い `app.old` を消して、今の `app` を `app.old` に、`app.new` を `app` に移します。`app` は root 所有で、全員が読めるようにします。設置の記録には設置日時(UTC)と、`deploy/` の親が git の作業フォルダで `git` があれば、`HEAD` のコミットと未コミットの変更(追跡していないファイルは除く)の有無を入れます。git は root で他人の作業フォルダを読むため、`-c safe.directory=<シンボリックリンクを解決したパス>`・`-c core.fsmonitor=false`・`--no-optional-locks` を付けて呼び、作業フォルダの索引などを書き換えません。
5. 仮想環境が無ければ作り、pip を更新して `requirements.txt` を入れます。仮想環境の Python の版(major.minor)が 1. で見つけた Python と違えば、前の仮想環境を `venv.old` に移して作り直します(Python を上げたときに古い版の仮想環境を使い続けないように。前の `venv.old` は消す)。
6. `/etc/kiji/kiji.env` が無ければ `kiji.env.example` から作ります(既にあれば上書きしません)。`kiji-admin` を `/usr/local/bin` に置きます。
7. `kiji.env` の `NEWS_HOST`・`NEWS_PORT` を Python の安全なパーサーで読み(シェル実行はしない)、動作確認とプロキシ転送先に使うアドレスを決めます(`0.0.0.0` は `127.0.0.1`、`::` は `[::1]` に置き換え)。
8. バックアップの置き場所(`kiji.env` の `NEWS_BACKUP_DIR`。未設定なら `<NEWS_DATA_DIR>/backups`、相対パスは `NEWS_DATA_DIR` の下)が無ければ、0700・kiji:kiji で作ります。既定の置き場所は kiji ユーザーが書き込める `/var/lib/kiji` の中なので、途中の親ディレクトリに root 以外が所有するシンボリックリンクが無いことを確かめたうえで、リンクをたどらない `mkdir -m 0700` で作り、所有者は `chown -h` で変えます(`install -d -o kiji` は、確かめてから作るまでのあいだに置かれたシンボリックリンクの先を kiji の所有に変えてしまう)。同じ名前のリンク先の無いシンボリックリンクがあれば、作らずに警告します。既にあるディレクトリの所有者と権限は変えません。
9. systemd があれば `kiji.service`・`kiji-backup.service`・`kiji-backup.timer` を置き、`kiji` とタイマーを `enable` して、タイマーと `kiji` を `restart` し、`/healthz` が応答するまで最大 30 秒待ちます。応答しなければ終了コード 1 で終えます。応答したら `kiji-admin version` で、動いているサーバがいま設置した版かを表示します(違っていても終了はせず、注意を出します)。
10. 利用者が 0 人なら、管理者(`KIJI_ADMIN_USER`、既定 `admin`)を仮パスワードで作り、`deploy/profile.txt` を興味プロファイルに設定します。
11. `tailscale` コマンドがあれば `tailscale serve --bg --https=<ポート> <転送先>` を実行します(転送先は既定ではポート番号だけ)。ポートは `NEWS_TS_SERVE_PORT`、無ければ 443(Tailscale Funnel で 443 番を公開に使うときだけ 8443 などに変えます)。`NEWS_PUBLIC_PORT` を設定しているときは、公開の受け口のアドレスと nginx の設定例の場所を表示します(nginx や Funnel の設定は install.sh では行いません)。

### systemd ユニット(kiji.service)

| 項目 | 値 |
|---|---|
| 実行ユーザー・グループ | `kiji` / `kiji` |
| 作業ディレクトリ | `/opt/kiji/app` |
| 設定 | `EnvironmentFile=/etc/kiji/kiji.env` |
| 起動コマンド | `/opt/kiji/venv/bin/python -m newsreader serve` |
| 再起動 | `Restart=on-failure`、`RestartSec=5` |
| データ | `StateDirectory=kiji`(`/var/lib/kiji`、0750) |
| 保護 | `UMask=0077`、`NoNewPrivileges`、`PrivateTmp`、`PrivateDevices`、`ProtectSystem=strict`、`ProtectHome`、`ProtectKernelTunables`、`ProtectKernelModules`、`ProtectControlGroups`、`RestrictSUIDSGID`、`LockPersonality` |
| 権限 | `CAP_NET_BIND_SERVICE` のみ(1024 未満のポートで待ち受けるため) |

### 毎日のバックアップ(kiji-backup.service と kiji-backup.timer)

| 項目 | 値 |
|---|---|
| 起動の時刻 | `kiji-backup.timer`: `OnCalendar=*-*-* 04:30:00`(サーバの時刻)、`RandomizedDelaySec=30min`(最大 30 分ずらす)、`Persistent=true`(止まっていて実行できなかった分は、次に起動したときに実行) |
| 実行 | `Type=oneshot`、実行ユーザー `kiji`、`/opt/kiji/venv/bin/python -m newsreader backup --scheduled` |
| 設定 | `Environment=NEWS_DATA_DIR=/var/lib/kiji`(既定値)のあとに `EnvironmentFile=/etc/kiji/kiji.env`(kiji.env の値が優先) |
| ファイルの権限と優先度 | `UMask=0077`、`Nice=10`、`IOSchedulingClass=idle` |
| 保護 | `ProtectSystem=full`(`NEWS_BACKUP_DIR` を `/var/lib/kiji` の外にしても書けるように)、`ProtectHome`(`/home` の下には置けない)、ネットワークは使えない、`CapabilityBoundingSet=` は空、ほかは kiji.service と同じ |

### kiji-admin

`sudo kiji-admin <サブコマンド>` で、`python -m newsreader` を本番の設定・実行ユーザーで動かします。root でなければ終了します。`/etc/kiji/kiji.env` は root 権限のシェルで `source` せず、API キー等の秘密もコマンドライン引数(`/proc/<pid>/cmdline`)に載せないよう、`/opt/kiji/app` に移って `setsid runuser -u kiji -- env KIJI_ENV_FILE=/etc/kiji/kiji.env KIJI_DEFAULT_DATA_DIR=/var/lib/kiji KIJI_CALLER_CWD=... HOME=/var/lib/kiji /opt/kiji/venv/bin/python -m newsreader "$@"` を実行し、kiji ユーザーで動く `config.py` が `kiji.env` を安全に解析して読み込みます。`setsid` で新しいセッションにするので、kiji ユーザーのプロセスは root の端末を制御端末として持ちません(持っていると、kiji ユーザーを乗っ取った攻撃者がそのプロセスに入り込み、`ioctl(TIOCSTI)` で root の端末に入力を差し込める)。標準入出力はそのまま渡すので、確認の質問やパイプからの入力は使えます。新しいセッションには端末の Ctrl-C が届かないため、kiji-admin が受けた INT・TERM・HUP を `runuser` に TERM として伝え、終わるまで待ってその終了コードで終えます。`restore`・`import-opml`・`set-profile` に相対パスで渡したファイルを、呼び出したディレクトリから探せるよう、そのディレクトリを `KIJI_CALLER_CWD` で渡します。

## 設定

設定は環境変数から `config.load_settings()` で読みます(`settings` はモジュールの読み込み時に 1 回作るので、変更には再起動が必要です)。本番では `/etc/kiji/kiji.env` に書きます。このファイルは systemd の `EnvironmentFile` と、install.sh・`kiji-admin` の bash の両方が読むので、1 行に `名前=値` を 1 つ書き、値に空白があればダブルクォートで囲み、コメントは行の頭の `#` だけにします(systemd は行の途中の `#` を値に含めます)。`tools/check_docs.py` は `kiji.env.example` と文書の例がこの形かを確かめます。

- 真偽値は `1`・`true`・`yes`・`on`(大文字小文字を問わない)を真、それ以外を偽とします。
- 整数の変数に数字以外を入れると、起動時に `ValueError` で止まります。

### 環境変数の一覧

| 名前 | 既定値(コード) | 意味 |
|---|---|---|
| `NEWS_DATA_DIR` | `./data`(作業ディレクトリ基準で絶対パスに直し、無ければ作る) | データの置き場所。DB は `<NEWS_DATA_DIR>/news.db` |
| `NEWS_HOST` | `127.0.0.1`(空も同じ) | `serve` の待ち受けアドレス |
| `NEWS_PORT` | `8000`(空も同じ) | `serve` の待ち受けポート。1〜65535 以外は起動時にエラー |
| `NEWS_FORWARDED_ALLOW_IPS` | `127.0.0.1`(空も同じ) | uvicorn が `X-Forwarded-*` を信用する送信元(カンマ区切り、`*` はすべて) |
| `NEWS_ROOT_PATH` | 空(ルートに置く) | サブパスの接頭辞(例 `/kiji`)。`/kiji` の形にそろえ、`? # % \ 空白 " ' < >` や空・`.`・`..` の区間を含むとエラー。アプリのパスの先頭(`a`・`api`・`static`・`settings` など)と重なる名前もエラー |
| `NEWS_COOKIE_SECURE` | `false` | セッション Cookie に Secure を付ける |
| `NEWS_SESSION_DAYS` | `30` | セッションの有効日数 |
| `NEWS_USER_AGENT` | `Mozilla/5.0 (compatible; kiji-news-reader/1.0; personal RSS reader)` | フィード・本文取得時の User-Agent |
| `NEWS_BACKGROUND_JOBS` | `true` | 起動時に定期ジョブを始める(試験では無効にする) |
| `NEWS_ALLOW_PRIVATE_FETCH` | `false` | フィード・本文の取得で、サーバー自身・LAN・Tailscale などの内部アドレスへの接続を許す |
| `NEWS_FETCH_INTERVAL_MIN` | `30` | フィードの取得間隔(分) |
| `NEWS_FETCH_CONCURRENCY` | `8` | 同時に取得するフィード数 |
| `NEWS_RETENTION_DAYS` | `60` | 記事の保持日数 |
| `NEWS_PICK_WINDOW_HOURS` | `72` | おすすめ・見出し翻訳の対象期間(時間) |
| `ANTHROPIC_API_KEY` | 空 | Claude の API キー。以前の版の全体のキー。**使わない**。残っていれば、更新後の最初の起動で利用者のアカウントに移す(「利用者ごとの API キー」) |
| `ANTHROPIC_AUTH_TOKEN` | 空 | 以前の版の全体の認証トークン。**使わない**(API キーではないので、アカウントにも移せない)。残っていれば警告する |
| `NEWS_AI_ENABLED` | `true` | AI を使う機能(AI 判定・興味プロファイルの書き直し・Claude での翻訳・脆弱性の AI 補足・要点・未読ダイジェストの AI・ページ監視の AI・Web 検索)を、管理者がサーバー全体で止めるためのスイッチ。`true` でも、AI を使えるのは使える API キーがある利用者だけ(「利用者ごとの API キー」) |
| `NEWS_AI_MODEL` | `claude-opus-5-5` | Claude API のモデル(OpenAI 互換のときは使わず、`NEWS_OPENAI_COMPAT_MODEL` を全機能で使う) |
| `NEWS_AI_PROVIDER` | 空 | 利用者が選んでいないときに AI 機能に使うサービスの既定(`claude`・`openai_compat`)。空なら `claude`。その利用者が使えなければ、使えるほうになる。不正な値は警告して空と同じ扱い |
| `NEWS_OPENAI_COMPAT_BASE_URL` | 空 | OpenAI 互換 API の接続先(`/chat/completions` の手前まで。例 `http://127.0.0.1:11434/v1`)。http(s) のみで、ユーザー名・パスワード・クエリ・フラグメント・範囲外のポートを含むと警告して使わない。末尾の `/` は除く |
| `NEWS_OPENAI_COMPAT_MODEL` | 空 | OpenAI 互換 API のモデル名。接続先と両方そろったときだけ OpenAI 互換を使える |
| `NEWS_OPENAI_COMPAT_API_KEY` | 空 | OpenAI 互換 API のキー。以前の版の全体のキー。**使わない**。残っていれば、更新後の最初の起動で利用者のアカウントに移す(「利用者ごとの API キー」) |
| `NEWS_OPENAI_COMPAT_KEY_REQUIRED` | 接続先がインターネット上なら `true`、手元なら `false` | OpenAI 互換 API を使うのに、利用者ごとの API キーを必要とするか。`false` なら、キーを登録していない利用者も、`Authorization` なしでこの接続先を使う。手元とみなすのは、インターネット上でない IP アドレス(ループバック・LAN・Tailscale など)、`localhost` などドットの無い名前、`.localhost`・`.local`・`.lan`・`.internal`・`.home.arpa`・`.ts.net` で終わる名前(名前解決はしない) |
| `NEWS_OPENAI_COMPAT_TIMEOUT` | `300`(秒、小数可、1 未満は 1) | 1 回の呼び出し全体の待ち時間(構造化出力の方式を切り替えて送り直す分を含む。接続は最大 15 秒)。時間切れ・接続失敗の後は `min(600, max(60, この値))` 秒その接続先を呼び出さない |
| `NEWS_OPENAI_COMPAT_JSON` | `schema` | 構造化出力の方式(`schema`・`json_object`・`prompt`)。不正な値は既定 |
| `NEWS_OPENAI_COMPAT_REASONING` | 空 | `reasoning_effort` を送るか(空・`off`: 送らない、`auto`: 機能ごとの effort、`none`・`minimal`・`low`・`medium`・`high`: 固定) |
| `NEWS_OPENAI_COMPAT_MAX_TOKENS` | `0` | 出力の上限。0 なら送らない(サーバーの既定に任せる) |
| `NEWS_OPENAI_COMPAT_MAX_TOKENS_PARAM` | `max_tokens` | 出力の上限を送る引数名(`max_tokens`・`max_completion_tokens`)。不正な値は警告して既定 |
| `NEWS_OPENAI_COMPAT_PRICE_IN` / `NEWS_OPENAI_COMPAT_PRICE_OUT` | 空 | OpenAI 互換の入力・出力の単価(USD / 100 万トークン)。管理画面の概算費用に使う。空なら費用は「—」 |
| `NEWS_AI_BATCH_SIZE` | `40` | AI 判定で 1 回に送る記事数 |
| `NEWS_AI_MAX_PER_RUN` | `400` | AI 判定の 1 回の実行・1 人あたりの上限 |
| `NEWS_AI_DAILY_LIMIT` | `1500` | AI 判定の 1 人あたり 24 時間の上限 |
| `NEWS_TRANSLATE_DAILY_LIMIT` | `100` | 本文翻訳の 1 人あたり 24 時間の上限(保存済みの訳の表示は数えない) |
| `NEWS_TITLE_TRANSLATE_DAILY_LIMIT` | `2000` | 見出し翻訳の 1 人(1 人の API キー)あたり 24 時間の上限 |
| `NEWS_TRANSLATE_PROVIDER` | 空 | 利用者が画面で選ぶまでの既定の翻訳サービス(`claude`・`deepl`・`google`・`openai`・`gemini`・`openai_compat`)。小文字にそろえる |
| `DEEPL_API_KEY` | 空 | DeepL の API キー。以前の版の全体のキー。**使わない**。残っていれば、更新後の最初の起動で利用者のアカウントに移す(「利用者ごとの API キー」) |
| `GOOGLE_TRANSLATE_API_KEY` | 空 | Google Cloud Translation(v2)の API キー。以前の版の全体のキー。**使わない**。残っていれば、更新後の最初の起動で利用者のアカウントに移す(「利用者ごとの API キー」) |
| `OPENAI_API_KEY` | 空 | OpenAI の API キー。以前の版の全体のキー。**使わない**。残っていれば、更新後の最初の起動で利用者のアカウントに移す(「利用者ごとの API キー」) |
| `NEWS_OPENAI_MODEL` | `gpt-6.2-sol` | OpenAI のモデル |
| `GEMINI_API_KEY` | 空 | Gemini API のキー。以前の版の全体のキー。**使わない**。残っていれば、更新後の最初の起動で利用者のアカウントに移す(「利用者ごとの API キー」) |
| `NEWS_GEMINI_MODEL` | `gemini-3.8-flash` | Gemini のモデル |
| `NEWS_VULN_AI_DAILY_LIMIT` | `300` | 脆弱性の AI 補足の 1 人(1 人の API キー)あたり 24 時間の上限(0 で AI を使わない) |
| `NEWS_VULN_DIGEST_DAYS` | `7` | 脆弱性まとめの既定の表示期間(日) |
| `NEWS_WEB_SEARCH_DAILY_LIMIT` | `10` | Web 検索の 1 人あたり 24 時間の検索回数の上限(サーバー側。0 で機能を使わない) |
| `NEWS_WEB_SEARCH_PER_RUN` | `3`(1 未満は 1) | 1 回の実行での検索回数の上限 |
| `NEWS_WEB_SEARCH_INTERVAL_HOURS` | `6`(小数可) | 自動で再検索するまでの間隔(時間) |
| `NEWS_WEB_SEARCH_PICKS` | `6`(1 未満は 1) | 1 回の実行で保存する記事数の上限 |
| `NEWS_WEB_SEARCH_MODEL` | 空(空なら `NEWS_AI_MODEL` の値) | Web 検索に使うモデル |
| `NEWS_SUMMARY_DAILY_LIMIT` | `100`(負の値は 0) | 要点(AI)を新しく作る、1 人あたり 24 時間の上限(保存済みの要点の表示は数えない。0 で機能を使わない) |
| `NEWS_SUMMARY_MODEL` | 空(空なら `NEWS_AI_MODEL` の値) | 要点(AI)に使うモデル(Claude のとき) |
| `NEWS_DIGEST_DAILY_LIMIT` | `5`(負の値は 0) | 未読ダイジェストを AI でまとめる、1 人あたり 24 時間の回数の上限(0 で AI を使わない。AI なしのまとめは作れる) |
| `NEWS_DIGEST_MAX_ARTICLES` | `300`(10〜1000) | 未読ダイジェスト 1 回にまとめる記事数の上限 |
| `NEWS_DIGEST_MODEL` | 空(空なら `NEWS_AI_MODEL` の値) | 未読ダイジェストに使うモデル(Claude のとき) |
| `NEWS_PAGE_AI_DAILY_LIMIT` | `20`(負の値は 0) | ページ監視で AI に読み取り方を作らせる回数の、全体での 24 時間の上限(購読の追加と自動の作り直しの合計。0 で AI を使わない) |
| `NEWS_SECRET_KEY` | 空 | 設定すると、2 段階認証の秘密鍵(設定中のものを含む)を DB の中で暗号化して保存する。空なら Base32 の平文。利用者ごとの API キーの暗号化にも使う(空なら鍵ファイル `ai-keys.secret`)。設定後に変える・消すと TOTP を確かめられなくなり(「2 段階認証」)、それまでに登録した API キーは登録し直しになる。`config.Settings` ではなく `twofa.py` が使うときに環境変数から読む |
| `NEWS_PASSKEY_ORIGIN` | 空 | パスキーを使うときに、ブラウザで開くアドレス(origin。例 `https://kiji.example.ts.net`)。カンマ区切りで複数可。https のホスト名だけ(http は localhost だけ、IP アドレス・パスは不可)。空・不正ならパスキーを使わない(不正なら警告) |
| `NEWS_PASSKEY_RP_ID` | 空(空なら `NEWS_PASSKEY_ORIGIN` の最初のホスト名) | パスキーを結び付けるドメイン(RP ID)。各 origin のホスト名と同じか、その親のドメインであること |
| `NEWS_MCP_ENABLED` | `true` | AI アプリから使う(MCP)の有効・無効。`false` なら `/mcp` は 404 を返し、トークンの発行もできない(失効はできる) |
| `NEWS_MCP_PUBLIC_URL` | 空 | インターネットに公開する入口(`https://ホスト名` か `https://ホスト名/パス`。例 `https://mcp.example.com/kiji`。claude.ai は 443 番にしか接続しないのでポート番号は付けない。クエリ・`.`・`..`・空の区切り・ASCII 以外の文字は不可)。claude.ai に入れる URL はこれに `/mcp` を付けたもの。空か不正なら OAuth での接続は無効(不正なら警告)。`NEWS_BASE_URL` も要る |
| `NEWS_PUBLIC_PORT` | 空(使わない) | 公開の受け口(/mcp と OAuth に要るパスだけ)を 127.0.0.1 で待ち受けるポート。`NEWS_PORT` と同じ値は起動時にエラー |
| `NEWS_OAUTH_CLIENTS` | claude.ai と Claude Code の Client ID Metadata Document の URL | 接続を許す OAuth クライアント(https の URL を空白かカンマで区切る)。ほかの client_id は取得もせずに断る |
| `NEWS_THUMB_CACHE_MB` | `1000`(50 未満は 50) | 記事一覧のサムネイルの置き場所(`<データディレクトリ>/thumbs`)の合計の上限(MB)。超えた分は古いものから消し、その記事は次に一覧に出たときに取り直す |
| `NEWS_PUBLIC_ALLOW_IPS` | 空(制限しない) | 公開の受け口に接続できる送信元(IP アドレスか CIDR を空白かカンマで区切る。例 `160.79.104.0/21 153.61.208.0/20`)。送信元は `X-Forwarded-For` のいちばん右の値で、無い・読めない・範囲外なら 403。不正な値があれば起動しない |
| `NEWS_TS_SERVE_PORT` | 443 | install.sh が画面を出す Tailscale Serve のポート(アプリは読まない)。Tailscale Funnel で 443 番を公開に使うときだけ変える |
| `NEWS_BACKUP_DIR` | 空(空なら `<NEWS_DATA_DIR>/backups`) | バックアップの置き場所。相対パスは `NEWS_DATA_DIR` の下として扱う |
| `NEWS_BACKUP_KEEP` | `7`(空も同じ、負の値は 0) | 新しいものから残すバックアップの世代数。0 なら毎日の自動バックアップをせず、古いものも消さない(手動の `backup` はできる) |
| `NEWS_VULN_NOTIFY_DAILY_LIMIT` | `20`(負の値は 0) | 要注意の脆弱性の通知で、1 人あたり 24 時間に知らせるトピック数の上限(0 で機能を使わない。設定画面の欄も出さない) |
| `NEWS_BASE_URL` | 空 | 利用者がブラウザで開くアドレス(例 `https://kiji.example.ts.net`、サブパスに置くなら接頭辞も含める)。通知に付けるリンク(`<NEWS_BASE_URL>/vuln`)に使う。http(s) でない・クエリや認証情報を含むなど形式が正しくなければ、警告を出して使わない |
| `NEWS_KEV_URL` | `https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json` | CISA KEV の一覧(JSON)の取得元。空にすると取得しない |

`deploy/install.sh` だけが読む変数として、`KIJI_PYTHON`(使う Python)、`KIJI_ADMIN_USER`(最初の管理者のユーザー名、既定 `admin`)、`KIJI_ADMIN_NAME`(その表示名)があります。

### kiji.env.example とコードの既定値の違い

| 名前 | kiji.env.example | コードの既定値 |
|---|---|---|
| `NEWS_DATA_DIR` | `/var/lib/kiji` | `./data` |
| `NEWS_COOKIE_SECURE` | `true`(HTTPS の Tailscale Serve 配下を想定) | `false` |

ほかの変数は、kiji.env.example ではコメントにしてあり、書かれた値はコードの既定値と同じです(`NEWS_OPENAI_COMPAT_BASE_URL` には Ollama の例 `http://127.0.0.1:11434/v1` を書いていますが、コメントなので既定は空です)。`NEWS_AI_ENABLED`・`NEWS_AI_BATCH_SIZE`・`NEWS_AI_MAX_PER_RUN`・`NEWS_BACKGROUND_JOBS`・`NEWS_FETCH_CONCURRENCY`・`NEWS_SESSION_DAYS`・`NEWS_USER_AGENT` と、以前の版の全体の API キー(`ANTHROPIC_API_KEY`・`ANTHROPIC_AUTH_TOKEN`・`NEWS_OPENAI_COMPAT_API_KEY`・`DEEPL_API_KEY`・`GOOGLE_TRANSLATE_API_KEY`・`OPENAI_API_KEY`・`GEMINI_API_KEY`)は kiji.env.example に載っていません。

## データモデル

### 接続とマイグレーション

- DB は `<NEWS_DATA_DIR>/news.db` の 1 ファイルです。`Database` はスレッドごとに接続を持ち、接続ごとに `journal_mode = WAL`・`foreign_keys = ON`・`busy_timeout = 30000` を設定します。`connect()` のブロックを抜けるとコミット、例外ならロールバックします。
- 起動時(`Database()` の作成時)に `SCHEMA` を `CREATE TABLE IF NOT EXISTS` で流し、続けて `_migrate()` を実行します。
- `Database.analyze()` は、問い合わせの計画に使う統計を `ANALYZE`(`analysis_limit = 400`)で取ります。起動時と定期処理の最後に、記事が 1,000 件以上あり、前回から 1 日たっていれば取り直します。統計が無いと、記事が増えたときに SQLite が遠回りの読み方を選び、トップページ・脆弱性まとめ・検索が遅くなるためです。
- 既読などの反応・サムネイルの記録・本文の保存の書き込みはスレッドで行い、ほかの処理の書き込みを待つ間に、ほかの要求への応答を止めないようにします。
- `_migrate()` は `_ADDED_COLUMNS`(表・列・定義の一覧)を見て、`PRAGMA table_info` に無い列を `ALTER TABLE ... ADD COLUMN` で足します。後から足した列や表を使う索引(`idx_articles_vuln`、`idx_user_articles_later`、`idx_articles_cluster`、`idx_ai_usage_at`、`idx_summary_log`、`idx_user_articles_opened`、`idx_user_articles_article`、部分索引 `idx_articles_owner`)もここで作ります。`app_settings` に `open_tracking_since`(一覧の「元記事を開く」で元記事を開いた記録を取り始めた時刻)が無ければ、その時の時刻を入れます(0.1.23 に上げて最初に起動した時刻になる)。あわせて、以前のスターで `starred_at` が空のものに移行時刻を入れ、`search.setup()`(全文検索の索引とトリガー)と `mute.setup()`(ミュートの判定のトリガーと索引)を呼び、`later_add.migrate()` で以前の版で URL を指定して入れた記事を利用者ごとの行に移します(1 回だけ。済んだ印は `app_settings` の `later_add_owner_v1`)。`users.translate_provider` を足したときは、以前の版で管理者が選んだ全員共通の翻訳サービスを、全利用者の選択として写します。
- 列を足すときは、`SCHEMA` の `CREATE TABLE` と `_ADDED_COLUMNS` の両方に書きます。列の削除・型の変更の仕組みはありません。
- 時刻は `now_iso()`(UTC、秒まで、ISO 8601)の文字列で保存し、文字列のまま比較します。

### テーブル

| テーブル | 主な列 | 用途 |
|---|---|---|
| `users` | `username`(一意)、`display_name`、`password_hash`、`is_admin`、`is_active`、`must_change_password`、`interest_profile`、`profile_updated_at`、`mark_read_on_scroll`、`translate_titles`、`translate_body_auto`、`vuln_digest`、`web_search`、`web_search_daily`、`mute_words`、`summary_auto`、`cluster_news`、`list_order`、`watch_words`、`pref_font`・`pref_line_height`・`pref_width`・`pref_theme`、`share_mastodon`、`totp_enabled`・`totp_secret`・`totp_last_step`・`totp_enabled_at`、`totp_pending_secret`・`totp_pending_at`・`totp_pending_session`、`failed_logins`・`failed_login_at`・`login_notice`、`notify_service`、`notify_url`、`notify_token`、`notify_level`、`notify_since`、`notify_last_at`、`notify_last_error`、`show_thumbs`、`ai_provider`、`translate_provider` | 利用者と個人設定。`web_search_daily` が NULL ならサーバーの既定値。`mute_words` は表示しない語、`watch_words` は注目語(どちらも 1 行 1 語)。`pref_*` は表示の設定。`totp_*` は 2 段階認証(`totp_pending_session` は設定を始めたセッションのトークンの SHA-256)。`failed_logins` 以下はログイン後に一度だけ出す失敗のお知らせ。`notify_*` は要注意の脆弱性の通知(`notify_url`・`notify_token` は秘密の値)。`show_thumbs` は一覧にサムネイルを出すか(既定 1)。`ai_provider` は AI 機能に使うサービス、`translate_provider` は翻訳サービス(どちらも空は自動) |
| `sessions` | `token`(トークンの SHA-256)、`user_id`、`csrf`、`created_at`、`expires_at` | ログインセッションと、セッションごとの CSRF トークン |
| `login_failures` | `username`、`count`、`last_at`、`locked_until`、`lock_level` | ログイン失敗の回数とロック(`lock_level` は続けてロックした回数で、ロックの時間を倍にしていく) |
| `login_challenges` | `token`(トークンの SHA-256)、`user_id`、`csrf`、`next`、`attempts`、`created_at`、`expires_at` | ログインの 2 段階目の確認待ち(5 分、利用者ごとに 1 つ) |
| `user_ai_keys` | `user_id`、`service`(組で主キー。`claude`・`openai_compat`・`deepl`・`google`・`openai`・`gemini`)、`sealed`(暗号化したキー)、`created_at`、`updated_at`、`last_error`・`last_error_at`(サービスがキーを受け付けなかったときの説明。使えたら NULL に戻す) | 利用者ごとの API キー(利用者を消すと消える。「利用者ごとの API キー」) |
| `passkeys` | `user_id`、`credential_id`(base64url、一意)、`public_key`(COSE)、`sign_count`、`rp_id`、`name`、`transports`、`aaguid`、`multi_device`、`backed_up`、`created_at`、`last_used_at` | 登録したパスキー(公開鍵だけ。利用者を消すと消える) |
| `passkey_challenges` | `token`(セッションと利用者から作った SHA-256)、`purpose`(`register`)、`user_id`、`challenge`、`next`(未使用)、`name`、`created_at`、`expires_at` | パスキーの登録のチャレンジ(5 分、1 回だけ。セッションごとに 1 つ) |
| `passkey_used_challenges` | `digest`(チャレンジの SHA-256)、`expires_at` | 検証が通ったログインのチャレンジ(同じ応答の 2 度目を断る) |
| `mcp_tokens` | `user_id`、`name`、`token_hash`(トークンの SHA-256、一意)、`hint`(末尾 4 文字)、`can_write`、`created_at`、`expires_at`(NULL は無期限)、`last_used_at` | MCP のアクセストークン(利用者を消すと消える) |
| `oauth_grants` | `user_id`、`client_id`、`client_host`、`client_name`、`redirect_uri`、`can_write`、`refresh_hash`(今のリフレッシュトークンの SHA-256、一意)、`prev_refresh_hash`・`rotated_at`(1 つ前のもの。使い回しの検出)、`refresh_expires_at`、`created_at`、`last_used_at` | OAuth で許可した接続(利用者を消すと消える) |
| `oauth_codes` | `code_hash`(主キー)、`user_id`、`client_id`、`client_host`、`client_name`、`redirect_uri`、`code_challenge`、`can_write`、`created_at`、`expires_at`、`used_at`、`grant_id` | 認可コード(5 分、1 回だけ。2 度目の使用でその接続を取り消す) |
| `oauth_access` | `grant_id`(接続を消すと消える)、`token_hash`(一意)、`can_write`、`expires_at` | OAuth のアクセストークン(1 時間) |
| `totp_recovery_codes` | `user_id`、`code_hash`(組で一意)、`created_at`、`used_at` | リカバリーコード(利用者 ID を混ぜた SHA-256 だけを保存。1 回だけ使える) |
| `feeds` | `url`(一意、正規化済み)、`title`、`site_url`、`etag`、`last_modified`、`status`、`last_error`、`error_count`、`last_fetched_at`、`last_success_at`、`last_entry_at`、`next_fetch_at`、`kind` | フィード(利用者間で共有)。`status` は `new`・`ok`・`error`・`dead`・`disabled`。`kind` は `feed`(RSS・Atom など)か `page`(ページ監視) |
| `page_rules` | `feed_id`(主キー)、`rule`(JSON)、`source`(`heuristic`・`ai`)、`version`、`created_at`、`last_ok_at`、`last_item_count`、`last_links`、`fail_count`、`ai_attempt_at`、`ai_attempts_day`、`note`、`changed_at`、`prev_rule`、`prev_source`、`tentative_since` | ページ監視の読み取り方(フィードごとに 1 行)。`last_links` は今のルールが最後に読めた記事のキー(200 件まで)、`note` は利用者に見せる直近の変更、`prev_*`・`tentative_since` は仮のルールのときの前のルール |
| `page_ai_log` | `feed_id`、`user_id`、`at`、`refunded` | ページ監視で AI を使った記録(全体・フィードごと・利用者ごとの上限に使う)。`refunded = 1` は AI が答える前に時間切れになって返した枠で、全体・利用者ごとの回数には数えず、フィードごとの間隔には数える |
| `subscriptions` | `user_id`、`feed_id`(組で一意)、`folder`、`title`、`created_at`、`keep_until` | 利用者ごとの購読。フォルダと表示名を持つ。`keep_until` は「整理の候補」で「残す」を選んだときの期限 |
| `articles` | `url_key`(一意)、`url_base`、`url`、`title`、`author`、`published_at`、`fetched_at`、`summary_html`、`text_snippet`、`image_url`、`full_html`、`full_status`、`is_ad`、`ad_reason`、`lang`、`title_ja`、`title_ja_at`、`trans_html`、`trans_hash`、`trans_at`、`trans_provider`、`vuln`、`vuln_ver`、`vuln_ai`、`vuln_ai_at`、`norm_text`、`ai_summary`、`ai_summary_hash`、`ai_summary_at`、`cluster_id`、`cluster_ver`、`owner_id`、`thumb_state`、`thumb_key`、`thumb_at`、`title_ja_by`、`vuln_ai_by` | 記事(利用者間で共有)。`title_ja_by`・`vuln_ai_by` は、見出しの翻訳・脆弱性の補足に API キーを使った利用者(24 時間の上限の計算に使い、画面には出さない)。本文抽出・翻訳・脆弱性判定・ミュート判定用の正規化した文字列・要点(AI)・同じニュースのまとまりも記事ごとに持つ。`owner_id` は URL を指定して入れた利用者だけの記事の行(`url_key` は `u<利用者 ID>:` で始まる)で、フィードの記事は NULL。フィードの記事は `url_key` が `f<最初に配信したフィードの ID>:` + URL のキー(0.1.25 までに取り込んだ記事は URL のキーそのもの)、`url_base` が URL のキー(`urls.article_key()`。同じ URL の記事を探す索引付きの列。利用者が入れた記事は NULL)。`thumb_*` は一覧のサムネイル(「記事一覧のサムネイル」) |
| `article_feeds` | `article_id`、`feed_id`、`guid` | 記事とフィードの対応。`(feed_id, guid)` は一意 |
| `purged_entries` | `feed_id`、`guid`(組で主キー)、`entry_date`(フィードに書いてあった日時)、`last_seen_at` | 保持日数を過ぎて消した記事の記録。フィードにまだ載っている記事を、新着として取り込み直さないために使う(「フィードの取得」と「記事の保持と削除」) |
| `user_articles` | `user_id`、`article_id`(主キー)、`ai_score`、`ai_reason`、`ai_scored_at`、`local_score`、`local_reason`、`score`、`read_at`、`opened_at`、`orig_opened_at`、`starred`、`starred_at`、`later_done_at`、`url_added_at`、`feedback`、`hidden` | 利用者ごとの記事の状態とおすすめの点数。`starred` が「あとで読む」、`feedback` は 1・0・-1。`local_reason` はローカル判定の理由、`opened_at` は記事画面で最後に開いた時刻、`orig_opened_at` は一覧の「元記事を開く」で元記事を最初に開いた時刻(既読にはしない)、`url_added_at` は URL を指定して入れた時刻(`articles.owner_id` が同じ利用者のときだけ有効) |
| `read_batches` | `user_id`、`created_at`、`article_ids`(JSON)、`undone_at` | 「すべて既読にする」で既読にした記事の記録(取り消し用。1 人 20 件・7 日) |
| `watch_hits` | `user_id`、`article_id`(主キー) | 利用者の注目語を含む記事 |
| `later_add_log` | `user_id`、`at` | URL を指定してページを取得した記録(1 時間の上限に使う) |
| `share_destinations` | `user_id`、`name`、`kind`(`discord`・`slack`)、`webhook_url`(利用者ごとに一意)、`created_at`、`last_used_at`、`last_status` | 共有先の Incoming Webhook |
| `share_log` | `user_id`、`destination_id`、`article_id`、`at` | Webhook への送信の記録(1 時間の上限に使う) |
| `translation_log` | `user_id`、`article_id`、`at` | 本文翻訳の実行記録(1 人あたりの上限に使う) |
| `app_settings` | `key`、`value` | サーバー全体の設定と状態、移行の印。`ai_keys_imported`(以前の版の全体の API キーを利用者のアカウントに移した時刻)、`translate_provider`(以前の版で管理者が選んだ翻訳サービス。今は使わない)、`search_index_ver`、`later_add_owner_v1`、`open_tracking_since`(元記事を開いた記録を始めた時刻)、`kev_tried_at`・`kev_fetched_at`・`kev_last_ok`(KEV の一覧を最後に取りに行った時刻・取得できた時刻・成否)、`analyzed_at`(問い合わせの統計を最後に取った時刻) |
| `web_search_runs` | `user_id`、`started_at`、`finished_at`、`status`、`max_uses`、`searches`、`found`、`error` | Web 検索の実行記録。`status` は `running`・`ok`・`error` |
| `web_picks` | `user_id`、`run_id`、`url`、`url_key`(利用者ごとに一意)、`title`、`title_ja`、`source`、`summary`、`reason`、`page_age`、`found_at`、`opened_at`、`dismissed_at` | Web 検索で見つけた記事(利用者ごと、`articles` とは別) |
| `job_log` | `kind`、`started_at`、`finished_at`、`detail`(JSON) | 定期ジョブとバックアップの実行記録。`kind` は `cycle`(更新処理)か `backup` |
| `search_pending` | `article_id`(主キー) | 全文検索の索引にまだ反映していない記事 |
| `article_fts` | `title`、`body`(rowid は記事の ID) | 全文検索の索引(FTS5 の仮想テーブル、`tokenize = 'trigram'`)。見出し(原題・訳)と本文のテキストを正規化して持つ |
| `mute_hits` | `user_id`、`article_id`(主キー) | 利用者のミュート語を含む記事 |
| `ai_usage` | `at`、`feature`、`service`、`model`、`user_id`、`input_tokens`、`output_tokens`、`cache_read_tokens`、`cache_write_tokens`、`cache_write_1h_tokens`、`web_searches`、`chars` | 外部 AI・翻訳 API の呼び出しごとの利用量。応答から分からない項目は NULL。`user_id` は API キーを使った利用者(以前の版の見出しの翻訳など、利用者に結び付かなかった記録は NULL) |
| `summary_log` | `user_id`、`article_id`、`at` | 要点(AI)を作った記録(1 人あたりの上限に使う) |
| `digests` | `user_id`、`created_at`、`finished_at`、`status`(running / ok / error)、`folder`(NULL はすべて)、`hours`、`use_ai`、`charged`、`upto`、`total_unread`、`article_count`、`progress_done`、`progress_total`、`ai_failed`、`ai_responses`、`sections`(JSON) | 未読ダイジェスト。`sections` には記事の ID と AI が書いた文章だけを保存する |
| `vuln_notified` | `user_id`、`key`(組で主キー)、`at` | 要注意の脆弱性を通知した記録。`key` は CVE 番号・`a:<記事 id>`・`p:<製品名>`・`t:<代表の記事 id>`(1 トピックに 1 つ。24 時間の上限に数える) |
| `kev` | `cve`(主キー、大文字)、`vendor`、`product`、`name`、`date_added` | CISA KEV の一覧(取得のたびに入れ替える) |

`users` を消すと、外部キーの `ON DELETE CASCADE` で関連する行(その利用者が URL で入れた記事の行を含む)も消えます(`ai_usage` と `page_ai_log` は `ON DELETE SET NULL` で残す)。ただし利用者を削除する機能はありません(無効化のみ)。`translation_log.article_id` と `summary_log.article_id` には外部キーがありません。

トリガーは次のとおりです。SQL だけで書いているので、古い版のコードに戻しても動きます。

- `article_fts_ins`・`article_fts_upd`: 記事の追加と、見出し・見出しの訳・本文冒頭・本文・取得した本文・訳文の更新で、記事を `search_pending` に積む。
- `article_fts_del`: 記事の削除で、索引と `search_pending` から消す。
- `article_norm_upd`: 見出し・見出しの訳・本文冒頭の更新で、`norm_text` を NULL に戻す(ミュートの判定をやり直す)。

SQLite が FTS5 の trigram に対応していなければ `article_fts` とそのトリガーを作らず、検索は簡易検索になります(「記事の検索」)。

## 処理の流れ

### バックグラウンドジョブ

- `NEWS_BACKGROUND_JOBS` が真なら、アプリの起動時(lifespan)に `jobs.scheduler()` を始めます。5 秒待ってから `run_cycle()` を繰り返し、間に `max(60, NEWS_FETCH_INTERVAL_MIN × 60 ÷ 3)` 秒待ちます(既定 600 秒)。各フィードの取得時刻はフィードごとに管理します。
- `run_cycle()` は `asyncio.Lock` で同時に 1 つだけ動きます。順番は次のとおりです。
  1. `fetcher.fetch_due_feeds()`(フィードの取得。ページ監視のフィードは `pagefeed.fetch_page_feed()`)
  2. `translate.translate_titles_all()`(見出しの翻訳。利用者それぞれの API キーで)
  3. `vuln.ensure_classified()`(脆弱性の判別)
  4. `vuln.ai_annotate_all()`(脆弱性の AI 補足。利用者それぞれの API キーで)
  5. `kev.refresh()`(CISA KEV の一覧の取得。1 日 1 回)と `notify.run()`(要注意の脆弱性の通知)
  6. `cluster.assign()`(同じニュースのまとめの判定)
  7. `recommend.rescore_all()`(全員のおすすめの再計算。AI 判定はそれぞれ本人の API キーで)
  8. `fetcher.purge_old()` と `websearch.purge()`(古いデータの削除)
  9. `search.refresh()`(全文検索の索引への反映)と `mute.refresh()`(ミュートの判定)
  10. `usage.purge()`・`summarize.purge_log()`・`history.purge()`・`auth.purge_expired()`・`translate.purge_log()`・`notify.purge()`・`mcptoken.purge()`・`oauth.purge()`(古い利用量の記録、古い要点の記録、古い「すべて既読」の記録、期限切れのセッションとログインの確認待ち、古いログイン失敗の記録、古い本文翻訳の記録、古い通知の記録、期限切れから 30 日たった MCP のトークン、期限切れの OAuth の認可コード・アクセストークン・接続の削除)
- 翻訳・脆弱性の AI 補足・KEV の取得・通知・まとめの判定・索引とミュートの更新は、失敗してもログに残して次へ進みます。
- 結果は `job_log` に `kind = 'cycle'` の JSON で残し、更新処理の記録のうち最新から約 500 件より古いものを消します(バックアップの記録は消しません)。
- バックアップは定期ジョブではなく、systemd のタイマー `kiji-backup.timer` が別のプロセスで行います(「バックアップと復元」)。
- 定期ジョブのほか、管理画面の「今すぐ全フィードを更新」(`force`)、フィードの追加とページ監視の購読(そのフィードだけ)、OPML の取り込み、`python -m newsreader fetch` からも `run_cycle()` を呼びます。画面からの起動は、実行中なら始めません。
- 起動時に `websearch.interrupt_all()` で、前回の実行中のまま残った Web 検索の記録を失敗扱いにします。

### フィードの取得

- 対象: `status` が `disabled` でなく、購読者がいて、`next_fetch_at` が空か過ぎたフィード。`force` なら時刻を問わず、`feed_ids` を指定したらそのフィードだけです。
- `NEWS_FETCH_CONCURRENCY` 件ずつ並行に取得します。httpx のクライアントは `netguard.client()` で作り、タイムアウト 20 秒(接続 10 秒)、リダイレクト追従、`NEWS_USER_AGENT`、SSRF 対策(接続時の接続先の確認と、要求ごと・応答時の確認のフック)です。httpx のタイムアウトは 1 回の読み取りごとなので、フィード 1 件の取得全体(接続から本文を読み終えるまで)も 60 秒(`fetcher.FEED_TIMEOUT`)で区切り、超えたら「取得エラー: 時間がかかりすぎました」として通常の失敗と同じに記録します(次回は間隔を空けて試す。ほかのフィードの取得は続ける)。フィードの題名(`feeds.title`)はフィード自身の `<title>`(200 文字まで)で、無ければ前回の値のままにします。サイトの URL は http(s) のリンクだけを入れます。`kind = 'page'` のフィードは同じクライアントで `pagefeed.fetch_page_feed()` に回します(「ページ監視」)。`ETag`・`Last-Modified` があれば条件付き GET にします。
- 応答の扱い:

| 応答 | 扱い |
|---|---|
| 304 | 成功(変更なし) |
| 404 | 失敗 |
| 410 | 失敗し、すぐに `dead` |
| その他 400 以上 | 失敗 |
| 本文が 10MB 超(展開後) | 失敗 |
| 解析できず記事も無い | 失敗 |
| 内部アドレスへの接続 | 失敗(「内部ネットワークのアドレスへの接続は許可されていません」) |

- 成功時は `status = ok`、`error_count = 0`、次回は `NEWS_FETCH_INTERVAL_MIN` 分後です。恒久リダイレクト(301・308)なら、ほかのフィードと重ならない限りフィードの URL を書き換えます。フィードの題名・サイト URL も更新します。
- 失敗時は `error_count` を 1 増やし、次回までの間隔を `NEWS_FETCH_INTERVAL_MIN 分 × 2^min(回数, 10)`(最大 24 時間)に延ばします。10 回続けて失敗するか 410 なら `status = dead` にします。`dead` のフィードも取得の対象から外さないので、最大 24 時間ごとに再試行します。管理画面で止めたフィードだけが `disabled` になり、取得しません(戻すと `new` になり、回数と次回時刻を消します)。
- 記事の保存(`store_entries()`):
  - 1 回に最大 100 件。リンクが http(s) でない記事は取り込みません。
  - `guid` はエントリの id、なければリンク、なければ題名の SHA-1(500 文字まで)。同じフィードで既にある `guid` は飛ばします。
  - 公開日時は published → updated → 取得時刻の順に使い、1 時間より先の未来の日時は取得時刻に直します。保持日数より古い記事は取り込みません。保持日数を過ぎて消した記事(`purged_entries`)がフィードにまだ載っているときも、取り込みません。日時の無い記事や未来の日時の記事は、公開日時が取得のたびに今になり、日時だけでは古いと分からないためです。フィードに書いてある日時が変わっていれば、出し直した記事として取り込みます。
  - 重複判定キー `urls.article_key()` は、スキーム・`www.`・末尾の `/`・追跡用パラメータ(`utm_*`・`fbclid` など)の違いを無視し、クエリを並べ替えたものです。同じフィードの中では、同じキーの記事は 1 件です(guid や内容が変わっても行を増やさない)。別のフィードが同じキーの記事を配信済みのときにその行を共有する(`article_feeds` に対応だけを足す)のは、URL・見出し・著者・公開日時・要約・画像・広告判定がすべて同じときだけで、1 つでも違えば別の行(`url_key` = `f<フィード ID>:` + キー、`url_base` = キー)にします。キーが同じというだけで共有すると、フィードが名乗った URL でほかのフィードの記事の内容(見出し・要約と、そこから作った訳や要点)が見えたり、先に偽の内容で登録して本物のフィードの購読者に見せたりできるためです。利用者が URL で入れた記事の行(`owner_id` あり)や、どのフィードにも紐付いていない行は共有に使いません。0.1.25 までに共有された行はそのままです(保持日数を過ぎると消えます)。ホスト名の無いリンクは取り込みません。
  - 表示用の URL は `clean_article_url()` で追跡用パラメータを除きます。
  - 本文は `content` と `summary` の長い方を `clean_html()` で掃除して `summary_html` に、そこから 300 文字の `text_snippet` を作ります。画像の選び方は「記事一覧のサムネイル」に書きます。
  - `store_entries()` は、まだ持っていない記事の HTML の掃除を済ませてから、まとめて書き込みます。掃除は大きなフィードで数秒かかることがあり、書き込みのロックを持ったまま行うと、ほかの利用者の既読やログインの書き込みを待たせるためです。

### 広告判定と HTML の掃除

- `adfilter.detect_ad()` は、次のどれかに当たれば理由の文字列を返し、記事を `is_ad = 1` にします。
  - 見出しの広告表記(先頭や括弧内の「PR」「広告」「Sponsored」「タイアップ」など、`Sponsored by`)
  - 広告のカテゴリ名(`pr`・`ad`・`広告`・`sponsored`・`advertorial` など)
  - リンク先が広告配信・アフィリエイトのホスト(`AD_HOSTS`)
- 広告の記事は、一覧(`view=ads` を除く)・おすすめ・見出し翻訳・脆弱性の AI 補足から外します。
- `adfilter.clean_html()` の手順:
  1. lxml で断片として読み、リンクを絶対 URL にする。
  2. `script`・`style`・`iframe`・`form`・`svg`・`aside`・`nav`・`footer` などのタグと、class・id が広告・共有ボタン・関連記事などに当たる要素を消す。
  3. 遅延読み込みの `data-src` などを `src` に移し、1px・0px の画像、トラッキングや広告のホストの画像を消す。広告リンクは、広告の画像があるものと文字の無いものを丸ごと消し、文字のリンク(計測用の画像だけが一緒に入っているものを含む)はリンクだけを外して文字を残す。
  4. nh3 で許可したタグと属性(`ALLOWED_TAGS`・`ALLOWED_ATTRS`)だけを残し、URL は http・https のみ、リンクに `rel="noopener noreferrer nofollow"` と `target="_blank"`、画像に `loading="lazy"` と `referrerpolicy="no-referrer"` を付ける。
  5. 空の `p`・`div`・`span` を消す。

### 本文の抽出

- 記事画面の「本文を取得」(`POST /api/articles/{id}/full`)で `extract.fetch_full_text()` を呼びます。フィードの本文が 600 文字未満で、まだ取得も失敗もしていなければ、記事画面を開いたときに JS が自動で呼びます。
- 取得済み(`full_status = ok`)なら保存した本文を返します。それ以外は、SSRF 対策の確認をしてから取得し(`netguard.client()`。タイムアウト 20 秒、リダイレクト先も確認、取得全体で 45 秒まで)、5MB を超える分は切り捨てます。
- trafilatura で本文を HTML として抜き出し(画像・リンク・表を含め、コメントは除く、精度優先)、`clean_html()` で掃除して `full_html` に保存します。抽出と掃除は重いので、専用のスレッド(同時に 2 件まで。`extract.EXTRACT_WORKERS`)で行います(イベントループを止めず、ほかの処理のスレッドも使い切らない)。失敗したら(時間切れ・抽出の例外も含む)`full_status = failed` にします。失敗した記事は、失敗から 10 分(`extract.RETRY_FAILED_SECONDS`)たてば、ボタンを押して再び取得を試せます(それまでは取りに行かずに失敗を返す。同じ記事への要求を繰り返して、サーバーに何度も外部へ取りに行かせることを防ぐ)。同じ記事を取得している最中の要求は、もう一度取りに行かずに、その結果を待って使います。

### おすすめのローカル判定

- 候補: `NEWS_PICK_WINDOW_HOURS` 以内に公開された、購読フィードの広告でない記事。「脆弱性まとめ」を使う利用者(`vuln_digest = 1`)には脆弱性の記事を候補にしません。候補には `user_articles` の行を作ります。
- 興味プロファイルが空なら、購読のフォルダとフィード名から作った文章を使います(`profile_from_subscriptions()`)。
- 特徴量: NFKC で正規化して小文字にし、英数字の語と、仮名・漢字の連続の 2 文字ずつ(バイグラム)。記事は「見出し 2 回 + 見出しの日本語訳 2 回 + 冒頭の文章」から作り、IDF は候補の集合から求めます(TF-IDF)。
- 好みのベクトル: 興味プロファイル(重み 3.0)と、直近 90 日の反応から作ります。

| 反応 | 好み | 嫌い |
|---|---|---|
| あとで読む | 2.0 | |
| 興味あり | 1.5 | |
| 既読 | 0.4 | |
| 興味なし | | 1.5 |
| 非表示(興味ありでないとき) | | 0.5 |

- 点数: `好みとのコサイン類似度 − 0.6 × 嫌いとのコサイン類似度` を候補内の順位(0〜1)にし、フィードごとの反応率 `(好み + 1) ÷ (好み + 嫌い + 2)` と `0.75 : 0.25` で混ぜて `local_score` にします。
- 理由(`user_articles.local_reason`): 記事の語のうち好みのベクトルと強く重なる人が読める語(`terms.terms()` が取り出す英数字の語・2 文字以上のカタカナ語・2〜10 文字の漢字語。数字だけの語やありふれた英語、ひらがな・2 文字の切れ端は使わない)を最大 3 つ「一致: 語A・語B」とします。嫌い側に強く寄る語、最も強い語の 25% 未満の語、ほかの語に含まれる語は出しません。語が無く、そのフィードへの好意的な反応が 3 以上かつ否定的な反応の 2 倍を超えるなら「よく読むフィード」とします。AI の理由が無いとき、おすすめのカードと記事画面に「理由」の印で出します。

### おすすめの AI 判定と上限

- その利用者が AI を使えるとき(「利用者ごとの API キー」)、`ai_scored_at` が空の候補を新しい順に採点します。使うのは本人の API キーと、本人が選んだサービス(Claude か OpenAI 互換。「OpenAI 互換 API」)で、呼び出しは `recommend._create()` にまとめています。件数は `min(NEWS_AI_MAX_PER_RUN, NEWS_AI_DAILY_LIMIT − 直近 24 時間に採点した件数)` までです。同じ URL の記事(フィードによって内容が違い、行が分かれたもの)は 1 件だけ採点し、結果(点数・理由)をほかの行にも入れます。採点済みの行があれば、あとから増えた同じ URL の行にはその結果を写し、AI は呼びません(`recommend._copy_twin_scores()`)。24 時間の件数も URL ごとに 1 件と数えます。
- 同じ配信元(記事を配信しているフィードの組)の記事だけを、`NEWS_AI_BATCH_SIZE` 件ずつ送ります(1 回の実行で 30 回まで。残りは次の回)。ある記事に書かれた指示で、ほかのフィードの記事の点数や理由を変えられないようにするためです。AI の理由からは URL とリンクを除きます。system は採点の指示と、利用者の文脈(興味プロファイル、興味あり・あとで読むの見出し最大 30 件、興味なしの見出し最大 30 件。キャッシュ指定あり)です。記事ごとに id・フォルダ・フィード名・見出し・冒頭 160 文字を JSON の行で送ります。
- 応答は JSON スキーマで受け取り、0〜100 の点数と 80 文字までの理由を保存します。拒否・打ち切り・解析失敗のまとまりは、採点せずに `ai_scored_at` だけを入れて再試行しません。API の例外が起きたら、その回の AI 判定をやめます。
- ミュート語を含む記事(`mute_hits`)は、その利用者の AI 判定の対象にもしません。
- 最終点 `score` は、AI の点があれば `0.65 × AI点 ÷ 100 + 0.35 × local_score`、なければ `local_score` です。
- 再計算の契機: `run_cycle()`(全員、AI あり)、`POST /api/rescore`(本人、AI あり)、興味プロファイルの保存(ローカルのみ。あわせて未読記事の AI 点を消し、次回に採点し直す)、「脆弱性まとめ」の設定の切り替え(ローカルのみ)。
- トップページのおすすめは、対象期間内の未読・非表示でない・興味なしでない・ミュート語を含まない・点数のある記事を点数順に並べ、1 フィード 2 件まで、最大 12 件です。注目語を含む記事は先頭に最大 6 件置きます(採点前の新着も含む。「注目語」)。
- おすすめに選んだ記事は、1 ページ目のおすすめ欄にだけ出し、その下の一覧からは 2 ページ目以降も含めて外します(一覧の問い合わせで外すので、1 ページ 40 件と「次へ」の有無は、おすすめを除いた記事で数えます)。フィードを選んだ一覧・「あとで読む」など、おすすめを出さない一覧からは外しません。一覧のページ番号は 1〜1,000 に丸めます。
- 一覧の並び順(`users.list_order`、設定の「読み方」): 未読・すべての記事・フォルダ・フィード・広告の一覧は、公開の新しい順(`new`、既定)か古い順(`old`)です(同じ日時なら ID の順)。おすすめ・「あとで読む」・読んだ記事の並びは変わりません。
- 一覧の「次へ」(スクロール既読のときの「次のページへ」も)は、件数(`OFFSET`)ではなく、そのページの最後の記事の位置(`after` = `並びの基準の日時~記事 ID`。未読・すべて・広告は公開日時)から続けます。未読の一覧は読むと記事が減るので、件数で読み飛ばすと、前のページで既読にした件数だけ先の記事を飛ばしてしまうためです。「あとで読む」(これから読む・読み終えた。基準は入れた日時・読み終えた日時)と、読んだ記事の履歴(既読にした日時・開いた日時)も、利用者の操作で記事が増減するので同じ方法です(`app.CURSOR_COLUMNS`。日時の無い記事は最後に並ぶ)。`after` で開いたページには「前へ」の代わりに「最初のページへ」を出します。`after` の形が違うときは無視し、`page` で数えます(以前の URL もそのまま使えます)。すべての記事・広告の一覧は、v0.1.37 までは `page` で数えていましたが、v0.1.37 から同じく位置で続けます(下の無限スクロールで、読み込みの合間に新着が届いても読み込んだ記事を重ねないため)。
- 無限スクロール(v0.1.37): 一覧の下の `.pager` に、続きを読み込む URL(`data-more` = `/?…&view=…&after=…&fragment=1`、`app.more_url()`)を書きます。`static/app.js` は、一覧の下が画面の下から 1,200px 以内に近づくと(通り過ぎた場合を含み、スクロールのたびに確かめる)その URL を `fetch`(`cache: "no-store"`)し、返った行を一覧の下に足して、次の `data-more` で続けます(1 回に 5 回まで。画面が埋まるまで)。`fragment=1` のときは `templates/_list_more.html`(`.more-chunk` の中に記事の行と次の `data-more` だけ)を返し、おすすめ・Web で見つけたおすすめ・脆弱性カード・件数・「すべて既読にする」は作りません(Web 検索も始めません)。1 ページ目のおすすめに出した記事は、続きからも外します。どの記事を出したかは、続きの URL と「次へ」の `picked`(記事 ID をコンマで並べたもの、12 件まで)で渡します。続きのたびにおすすめを選び直すと、読んだ分だけ次点の記事がおすすめに繰り上がり、どこにも出していないのに一覧から外れてしまうためです。足すときは、もう表示している記事(おすすめを含む `data-id`)を除きます。足した行は、スクロールでの既読・j/k の移動・「表示中の記事を既読にする」の対象になります。読み込めないとき(通信の失敗、`.more-chunk` が無い応答 — ログインが切れてログイン画面が返ったなど)は、お知らせと「もう一度読み込む」を出し、隠していた「次へ」を今の続きの位置に直して出します。続きが無くなったら「一覧の終わりです」を出します。JavaScript が無効なとき、オフライン中に開いたときは、これまでどおり「次へ」でページを送ります。
- 無限スクロールの位置の復元: 続きを読み込んだページは `history.scrollRestoration = "manual"` にし、スクロールのたび(0.4 秒ごと)とページを離れるときに、読み込んだ回数・スクロール位置・画面に出ていた記事(8 件まで)の id と画面上の位置を `sessionStorage`(`kiji:more:` + 一覧の URL)に残します。ブラウザの「戻る」で開き直したとき(Navigation Timing の `type` が `back_forward`)は、目印の記事が見つかるまで(残した回数まで、50 回まで)続きを読み込み、見つかった記事を同じ画面上の位置に戻します(既読になって一覧から消えた記事は目印にならないので数件残す。どれも無ければスクロール位置に戻す)。ページがそのまま残っている場合(bfcache)はブラウザに任せます。それ以外の開き方では残した記録を消します。

### 興味プロファイルの書き直し

- 設定画面で手で書いて保存できます(4,000 文字まで)。
- 「最近の反応から AI で書き直す」(`POST /settings/profile/ai`)は、今のプロファイルと反応した見出しを AI に渡し、箇条書き 800 文字以内の新しいプロファイルを受け取って保存します(effort は medium)。保存後、未読記事の AI 点を消します。
- `python -m newsreader set-profile` でファイルから設定することもできます。

### 翻訳

- 言語判定(`detect_lang()`): 文字が 8 字未満なら日本語扱い。仮名が 2 字以上かつ文字の 5% 以上なら `ja`、それ以外は `foreign`(漢字だけの文章も外国語扱い)。結果は `articles.lang` に保存します。
- 翻訳サービスの選択(`current_provider()`): 本人が設定の「読み方」で選んだもの(`users.translate_provider`)→ `NEWS_TRANSLATE_PROVIDER` → 使えるものの先頭(claude・deepl・google・openai・gemini の順)。使えるのは本人が API キーを登録したもので、Claude は `NEWS_AI_ENABLED` が真で本人の AI のサービスが `claude` のとき、OpenAI 互換(`openai_compat`、選ぶ順の最後)は接続先とモデルがあり、キーの要る接続先なら本人のキーがあるとき(`NEWS_AI_ENABLED` は問わない)です。どれも使えなければ翻訳しません。選んだサービスが使えなくなったら、自動で次のものに替わります。
- 見出し(定期ジョブ):
  - 見出し翻訳をオンにしていて、翻訳サービスを使える有効な利用者それぞれについて、その人が購読しているフィードの記事(と、本人が URL を指定して入れた記事)を、本人の API キーで訳します。同じ見出しは 1 回だけ訳し、直近 24 時間に訳した件数が少ない人から順に使います。購読していないフィードの記事に、その人のキーを使うことはありません。
  - 対象は対象期間内の外国語・広告でない・未翻訳の記事で、1 人あたり 24 時間の上限(`NEWS_TITLE_TRANSLATE_DAILY_LIMIT`、`title_ja_at` と `title_ja_by` で数える)までです。50 件ずつ訳し、300 文字までを `title_ja` に保存します。大規模言語モデル(Claude・OpenAI・Gemini・OpenAI 互換)には同じ配信元の見出しだけを 1 回に渡し(1 回の実行で 30 回まで)、URL を指定して入れた記事は 1 件ずつ訳します。訳に原文に無い URL があれば使いません。
  - 大規模言語モデル(Claude・OpenAI・Gemini・OpenAI 互換)では JSON スキーマで、機械翻訳(DeepL・Google)ではテキストとして訳します。拒否・解析失敗のまとまりは再試行しません。例外が起きたら、その回の翻訳をやめます。
  - 翻訳した見出しは、利用者の設定(`translate_titles`)がオンのときに表示し、原題も添えます。
- 本文(`POST /api/articles/{id}/translate`):
  - 元にするのは、取得済みの本文があればそれ、なければフィードの本文です。
  - 「見出し + 本文」の SHA-256 が保存した訳(`trans_hash`)と同じなら、保存した訳を返します(サービスを替えても同じ。上限にも数えない)。
  - 1 人あたり 24 時間の上限(`NEWS_TRANSLATE_DAILY_LIMIT`、`translation_log` で数える)を超えると断ります。
  - 60,000 文字を超える本文は、先頭から最上位の要素の区切りで切り詰めます(前半のみの訳と表示)。
  - Claude はストリーミング(max_tokens 64,000)、OpenAI は max_output_tokens 64,000 で、見出しと本文 HTML を JSON で受け取ります。DeepL・Google は本文を 20,000 バイト以下のかたまりに分け、HTML のタグを保ったまま訳します。
  - 訳した HTML は `clean_html()` で無害化して `trans_html` に保存し、見出しの訳がまだ無ければ `title_ja` にも入れます。
  - 利用者が「本文も自動で翻訳」をオンにしていれば、外国語の記事を開いたときに JS が自動で訳します。

### 脆弱性まとめ

- 判別(`vuln.classify()`、AI なしで常に動く): 見出しに「脆弱性」「ゼロデイ」「CVE-…」「Patch Tuesday」「セキュリティ更新」「リモートコード実行」などの強い語があるか、「欠陥」「バグ」「exploit」などの語と「攻撃」「修正」「critical」などの語が一緒にあるか、冒頭 400 文字に CVE 番号があれば、脆弱性の記事とします。結果は `articles.vuln` に、ルールの版 `vuln.VERSION` を `vuln_ver` に保存します。ルールを変えたら `VERSION` を上げると判定し直します。
- 判別は定期ジョブ(全記事)と、トップページ・脆弱性まとめの画面を開いたとき(表示期間 + 1 日分)に行います。
- AI 補足(`vuln.ai_annotate_all()`): `NEWS_VULN_AI_DAILY_LIMIT` が 1 以上のとき、まとめを使っていて AI を使える有効な利用者それぞれについて、その人が購読しているフィードの記事に、本人の API キーで付けます(同じ記事には 1 回だけ。直近 24 時間に使った件数が少ない人から順に使う)。`NEWS_VULN_DIGEST_DAYS` 以内の未補足の脆弱性記事を、1 人あたり 24 時間の上限(`vuln_ai_at` と `vuln_ai_by` で数える)まで、同じ配信元の記事だけを 40 件ずつ送り(1 回の実行で 30 回まで。見出しと冒頭 400 文字。URL を指定して入れた記事は送らない)、記事ごとに `is_vuln`・要約(200 文字まで)・製品名・深刻度・悪用の有無を JSON で `vuln_ai` に保存します。`is_vuln` が偽なら `vuln = 0` にし、判定し直しても戻しません。ただし見出しか冒頭に CVE 番号がある記事は、AI の判断だけでは外しません。要約と製品名からは URL を除きます。
- まとめ(`vuln.build_digest()`): 日本時間の日ごとに、同じ CVE 番号・同じ製品名(AI 補足があるとき)・同じ見出しの記事を 1 つのトピックにまとめます。深刻度は CVSS 9 以上か「critical」「緊急」などで critical、CVSS 7 以上か「high severity」などで high とし、AI の深刻度の方が高ければそちらを使います。トピックは「未読 → 悪用あり → 深刻度 → 記事数 → 新しさ」の順に並べます。
- まとめを使う利用者には、脆弱性の記事を、フィードを選んでいない未読・すべての一覧、フォルダの未読数、おすすめ(AI 判定を含む)から外します。フィードを選んだ一覧と「あとで読む」には出します。トップページには、未読数と要注意のトピック 3 件のカードを出します。
- 画面 `/vuln` は `view`(`unread`・`all`)、`days`(1・3・7・14・30。ほかは既定値)、`folder` で絞り込めます。
- CISA KEV(`kev.py`): `NEWS_KEV_URL` の JSON を 1 日 1 回(失敗したら 3 時間後に再び)取得し、`vulnerabilities` の `cveID` などを `kev` 表に入れ替えます。取得はフィードと同じ SSRF 対策(`netguard.client()`。接続時の確認とフック)を通し、20MB・30 秒(取得全体で 60 秒)・リダイレクト 3 回までです。形式が違う・CVE 番号が 1 件もない・取得に失敗したときは前回の一覧を使い続けます。`build_digest()` は、トピックの CVE 番号が一覧にあれば「悪用あり」にし、`kev` の印(画面の「CISA KEV」)を付けます。

### 要注意の脆弱性の通知

- 使える条件: `NEWS_VULN_NOTIFY_DAILY_LIMIT` が 1 以上。利用者が設定画面の「要注意の脆弱性の通知」で通知先(ntfy・Discord・Slack)と URL を保存すると始まります。脆弱性まとめを使うかどうか(`vuln_digest`)とは関係なく動きます。
- 通知先の検証(`notify.validate()`、保存時と送信時): URL は 500 文字まで、空白・制御文字・認証情報・`#` を含まないこと。
  - ntfy: `https://`(`NEWS_ALLOW_PRIVATE_FETCH=true` なら `http://` も)で、パスの最後がトピック名(英数字と `-` `_`、64 文字まで)、クエリなし。アクセストークン(任意、ASCII の表示文字 200 文字まで)は ntfy のときだけ。
  - Discord: `https://discord.com`・`discordapp.com`・`ptb.discord.com`・`canary.discord.com` の `/api/webhooks/<数字>/<トークン>`。
  - Slack: `https://hooks.slack.com/services/…`。
- 対象(`notify.pending_topics()`): 購読フィードの `vuln = 1` の記事のうち、広告でなく、未読で、隠していない・「興味なし」でない、ミュート語を含まない、`notify_since`(通知を始めた時刻)以降かつ直近 48 時間に取得した記事を、`vuln.build_digest()`(KEV を含む)でトピックにまとめます。`notify_level` が `exploited` なら「悪用あり」だけ、`critical`(既定)なら「悪用あり」と深刻度「緊急」を送ります。
- 二度送らない: 送ったトピックの CVE 番号・記事 id・(CVE 番号が無ければ)製品名を `vuln_notified` に記録し、どれかが記録済みのトピックは送りません(製品名は 3 日だけ見る)。日をまたいで 2 つのトピックになった同じ CVE も 1 回だけです。記録は 180 日で消します。
- 送り方(`notify.run()`、定期ジョブの 1 回ごと): まだ送っていないトピックを「悪用あり → 緊急 → 新しい順」に並べ、24 時間の残り(`NEWS_VULN_NOTIFY_DAILY_LIMIT` − 直近 24 時間に送ったトピック数)まで 1 通にまとめます。本文には 5 件まで(「【悪用あり・緊急】見出し(CVE 番号)」、見出しは制御文字を除き 150 文字まで)と「ほか N 件」、`NEWS_BASE_URL` があれば脆弱性まとめへのリンクを入れます。
  - ntfy: トピックの URL の最後の区間を除いた URL(ntfy のルート)に JSON(`topic`・`title`・`message`・`tags: ["warning"]`・`priority`(悪用ありを含めば 4、ほかは 3)・`click`)を POST し、トークンがあれば `Authorization: Bearer`。
  - Discord: Webhook の URL に `content`(2,000 文字まで)・`username: "kiji"`・`allowed_mentions: {"parse": []}`(メンションしない)・`flags: 4`(リンクのプレビューを出さない)を POST。見出しの `` \ * _ ~ ` | [ ] ( ) < > @ : `` はバックスラッシュでエスケープします。
  - Slack: Webhook の URL に `text`(`& < >` をエスケープ、リンクは `<URL|脆弱性まとめを開く>`)・`unfurl_links: false`・`unfurl_media: false` を POST。
- 送信: httpx(タイムアウト 15 秒、送信全体で 20 秒、リダイレクトはたどらない)で、`netguard` の SSRF 対策(`netguard.client()`。接続時の確認とフック)を通します。送信先の応答は 64KB までしか読みません(本文は使わない)。2xx 以外や接続エラー・時間切れは失敗とし、記録せずに `notify_last_error` に説明(URL やトークンを含めない)を残します。失敗してから 30 分は送り直しません。
- 設定画面: URL とトークンは秘密の値として扱い、画面にはホスト名と URL の末尾 4 文字だけを出します。空欄で保存すると今の値のまま(種類を変えたときは URL が必要)、種類を ntfy 以外にするとトークンを消します。「通知しない」で URL・トークン・開始時刻も消します。「テスト送信」(`POST /settings/notify/test`)は 1 人 20 秒に 1 回までです。

### 読んでいないフィードの整理の提案

- 「開いた」記録: 記事画面(`GET /a/{id}`、「この端末に保存」の取得は除く)で開くと `user_articles.opened_at`(開くたびに更新。「最近読んだ」の「開いた記事」と共用)に、一覧の「元記事を開く」(`app.js` が `POST /api/articles/{id}/opened` を `keepalive` で送る。中クリックを含む)で開くと `user_articles.orig_opened_at` に最初に開いた時刻を入れます。`orig_opened_at` は既読にせず、「開いた記事」にも出しません。スクロールでの既読・「表示中の記事を既読にする」・「すべて既読にする」ではどちらも入れません(`read_at` とは別)。
- 候補(`feedcleanup.candidates()`、設定画面を開くたびに計算。AI は使わない):
  - 取得できない: `status` が `dead`、または `error` で最後に取得できてから(一度も取得できていなければ購読してから)14 日以上。
  - 更新なし: 最新の記事(`last_entry_at`)が 90 日より前、または一度も記事が届かないまま購読から 30 日以上。
  - 読んでいない: 直近 30 日(`NEWS_RETENTION_DAYS` の方が短ければその日数)に公開された記事(広告とミュート語を含むものを除く)が 10 件以上あり、そのどれも開いていない(`opened_at`・`orig_opened_at` のどちらも無い)・「あとで読む」に入れていない・「興味あり」にしていない、かつ購読から 30 日以上。同じニュースのまとまり(`cluster_id`)で別の記事を読んでいた件数を補足に出します。同じ URL の記事を別のフィードの行で開いていれば(行が分かれているとき)、このフィードの記事も開いたものとして数えます。`open_tracking_since`(0.1.23 に上げて最初に起動した時刻)から 30 日たつまでは判定しません(それ以前は元記事を開いた記録が無いため)。
- 並びは「取得できない → 更新なし → 読んでいない(記事の多い順)」です。各候補に「購読を解除」(`POST /settings/subscriptions/{id}/delete`、`back=cleanup` で「整理の候補」へ戻る)と「残す」(`POST /settings/subscriptions/{id}/keep`、90 日間 `keep_until` まで候補に出さない)を出します。自動では解除しません。

### Web 検索によるおすすめ

- 使える条件(`websearch.available()`): `NEWS_AI_ENABLED` が真で、本人の AI のサービスが `claude` で本人の Claude の API キーがあり、`NEWS_WEB_SEARCH_DAILY_LIMIT` が 1 以上(OpenAI 互換のときは設定画面に使えない旨を出す)。利用者ごとに設定でオンにします(既定オフ)。利用者の上限 `web_search_daily` はサーバーの上限を超えられません。
- 開始: トップページ(1 ページ目、フォルダ・フィードの指定なし、未読・すべての一覧)を開いたときに `maybe_start()` を呼び、条件を満たせば別スレッドで検索を始めます。定期ジョブでは検索しません。
  - 実行中なら始めません(20 分を超えて実行中のままの記録は失敗扱いにします)。
  - 前回の開始から `NEWS_WEB_SEARCH_INTERVAL_HOURS` 時間(前回が失敗なら、それと 1 時間の短い方)たつまでは始めません。「今すぐ探す」(`POST /web-picks/search`)はこの間隔だけを無視します。
  - 1 回の検索回数は `min(NEWS_WEB_SEARCH_PER_RUN, 残り回数)` です。残り回数は「利用者の上限 − 直近 24 時間の検索回数」で、実行中の記録は `max_uses` を数えます。0 なら始めません。
- 検索(`websearch.search()`):
  - ツールは Web 検索(`web_search_20260318`、`max_uses` 指定、`allowed_callers` は `direct`)と、結果を提出する `submit_picks`(JSON スキーマ付き)です。
  - 送る内容は、日本時間の日付、提出件数の上限、利用者の文脈(興味プロファイルと反応した見出し)、購読しているサイトのホスト名(最大 80 件)、最近の Web のおすすめの見出し(最大 30 件)です。effort は medium、max_tokens は 16,000 です。
  - `pause_turn` なら応答を送り返して最大 3 回続けます。検索回数は `usage.server_tool_use.web_search_requests` で数え、無ければ検索の呼び出しの数で数えます。
- 保存(`save_picks()`): 候補の URL が http(s) で、その重複判定キーが検索結果に実際に出てきた URL と一致するものだけを、`NEWS_WEB_SEARCH_PICKS` 件まで保存します。その利用者に見える記事(購読フィードの記事と、自分が URL で入れた記事)と、その利用者に保存済みの記事は飛ばします。文字列は制御文字を除き、長さを切り詰めます。
- 実行記録は `ok`・`error` で閉じ、30 日より古い記録はその利用者の実行後に消します。
- 表示: 直近 7 日の、閉じていない記事を最大 8 件(開いていないものを先に)出します。検索中は JS が `GET /api/web-picks/status` を 4 秒から 1.3 倍ずつ(最大 15 秒)間隔を広げて最大 15 分確かめ、終わったら `GET /web-picks/section` で欄だけを差し替えます。開いた記事と閉じた記事は `POST /api/web-picks/{id}/open`・`dismiss` で記録します。

### 記事の保持と削除

| 対象 | 削除の条件 | 処理 |
|---|---|---|
| 記事(URL で入れた記事を含む) | 公開日時が `NEWS_RETENTION_DAYS` より古く、誰も「あとで読む」に入れていない | `fetcher.purge_old()`(`article_feeds`・`user_articles`・`watch_hits` は外部キーで一緒に消える。500 件ずつ書き込みを分け、消した記事を `purged_entries` に残す) |
| 消した記事の記録(`purged_entries`) | フィードに載らなくなって 30 日(`fetcher.PURGED_KEEP_DAYS`)。フィードを消したとき | `fetcher.store_entries()`(フィードの内容を受け取ったときだけ。「変更なし」が続く間は消さない) |
| Web のおすすめ | 見つけた日時が `max(NEWS_RETENTION_DAYS, 7)` 日より古い | `websearch.purge()` |
| 記事一覧のサムネイル | どの記事からも使われていない(1 時間の猶予あり)、または置き場所の合計が `NEWS_THUMB_CACHE_MB` を超えた分(古いものから) | `thumbs.purge()`(定期処理) |
| Web 検索の実行記録 | 開始から 30 日より古い | `websearch.run()` の最後 |
| 更新処理の記録(`job_log` の `cycle`) | 最新から約 500 件より古い | `run_cycle()` の最後 |
| バックアップの記録(`job_log` の `backup`) | 最新の 30 件より古い | `backup.run_backup()` |
| セッション | 期限切れ(無効な利用者のものは読み込んだときに消す) | `auth.purge_expired()`(`run_cycle()` の中) |
| ログイン失敗の記録 | 最後の失敗から 1 日より古く、ロックも 1 日以上前に解けている(ロック中の行は消さない) | `auth.purge_expired()`(ログインが済んだときにもその名前の行を消す) |
| パスキーの登録のチャレンジ・使用済みのログインのチャレンジ | 期限切れ(5 分) | `auth.purge_expired()` |
| ログインの確認待ち(2 段階目) | 期限切れ(5 分)。作るときにも、期限切れとその利用者の以前の確認待ちを消す | `auth.purge_expired()` |
| 「すべて既読」の記録 | 7 日より古いもの。利用者ごとに新しい 20 件を超えた分 | `history.purge()`(`run_cycle()` の中)、記録するとき |
| URL の追加の記録 | 1 日より古い | 追加のたびに `later_add` が消す |
| Webhook への送信の記録 | 2 日より古い | 送信のたびに `share.purge_log()` |
| ページ監視の AI の記録 | 2 日より古い | AI の枠を予約するたびに `pagefeed` が消す |
| ページ監視の読み取り方 | フィードが消えたとき | `page_rules` の外部キー |
| 本文翻訳の実行記録 | 2 日より古い(24 時間の上限の計算に使わない) | `translate.purge_log()`(`run_cycle()` の中) |
| 要点の作成記録 | 2 日より古い | `summarize.purge_log()`(`run_cycle()` の中) |
| AI の利用量の記録 | 400 日より古い(`usage.RETENTION_DAYS`) | `usage.purge()`(`run_cycle()` の中) |
| 脆弱性を通知した記録 | 180 日より古い(`notify.KEEP_DAYS`) | `notify.purge()`(`run_cycle()` の中) |
| MCP のアクセストークン | 期限が切れてから 30 日(`mcptoken.PURGE_AFTER`。それまでは一覧に「期限切れ」と出し、使えない)。失効させたものはすぐ | `mcptoken.purge()`(`run_cycle()` の中) |
| OAuth の認可コード・アクセストークン・接続 | 認可コードは期限から 1 日、アクセストークンは期限切れ(1 時間)、接続はリフレッシュトークンの期限切れ(最後に使ってから 30 日)。取り消したものはすぐ | `oauth.purge()`(`run_cycle()` の中) |
| CISA KEV の一覧 | 取得できたとき | `kev.refresh()` が入れ替える |
| 全文検索の索引・ミュートと注目語の判定 | 記事が消えたとき | トリガー `article_fts_del` と、`mute_hits`・`watch_hits` の外部キー |
| バックアップのファイル | 新しいものから `NEWS_BACKUP_KEEP` 世代を超えた分(0 なら消さない) | `backup.prune()`(バックアップの後) |
| 復元の前に退避したデータベース | 新しいものから 3 つを超えた分 | `backup.restore()` |


### スクロールでの既読

- 記事画面を開くと、その記事を既読にします。
- 一覧とトップページ、脆弱性まとめで、利用者の設定 `mark_read_on_scroll` がオンなら、`.main` に `data-scroll-read="1"` を付けます(「あとで読む」の一覧では付けません)。
- `app.js` は IntersectionObserver で記事を見張ります。記事が 60% 以上(または 160px 以上)見えたら「表示した」とし、表示した記事が画面の上端(固定ヘッダーの下)より上に出たら既読にします。一度も十分に表示されなかった記事は既読にしません。
- 既読にする記事は 1.2 秒ためてから `POST /api/mark-read` にまとめて送り、返ってきたフォルダごとの未読数・脆弱性まとめの未読数でサイドバーを直します。ページを離れるとき(`visibilitychange`・`pagehide`)は `keepalive` で送ります。失敗した分は次の機会に送り直します。「戻る」で開き直したときは、読んでいた位置に戻し終えてから見張りを始めます(先頭に届いた新着が一瞬だけ画面に入り、読んだと数えられるのを防ぐ)。
- `/api/mark-read` は 1 回 500 件まで、購読フィードの記事と自分が URL で入れた記事だけ、未読のものだけを既読にします。`ids` は整数(JSON の数値)の配列だけを受け付け、文字列・小数・真偽値や SQLite の整数に入らない値が混ざっていれば、何も既読にせず 400 を返します。
- 「表示中の記事を既読にする」は表示中の記事を同じ API で既読にします。
- 同じニュースのまとめで 1 件にまとめた記事は、代表の記事がスクロールや「表示中の記事を既読にする」で既読になると、まとめたほかの記事も既読にします(記事画面で代表の記事を開いただけでは、ほかの記事は既読にしません)。
- 同じ URL の記事が複数の行に分かれているとき(複数のフィードが違う内容で配信した同じ記事)は、購読しているフィードの行のあいだで既読をそろえます(`later_add.same_url_articles()`)。記事画面で開く・`/api/mark-read`・`/api/articles/{id}/state` の `read`・「すべて既読にする」(取り消しも)・未読ダイジェストの既読が対象で、1 件を既読にすればほかも既読になります。「興味あり」「興味なし」(取り消しも)も同じようにそろえ、同じ記事が別のフィードの行でおすすめに出ないようにします。「あとで読む」や「開いた」記録はそろえません。読んだ記事と同じ URL の記事を、購読している別のフィードがあとから違う内容で配信したときは、新しい行を既読にして作ります(`fetcher._inherit_read()`。使うのはその利用者自身の既読と購読だけです)。「すべて既読にする」のお知らせの件数は、実際に既読にした行の数です(「元に戻す」で戻る件数と同じ)。
- 「すべて既読にする」(`POST /mark-all-read`)は、今の一覧の未読を、ページをまたいで、画面を表示した時点の最大の記事 ID(`upto`)まで既読にします。実際に既読にした記事の ID を 1 回分として記録し、戻り先に `undo=<記録の ID>` を付けます(「読んだ記事の履歴と「すべて既読」の取り消し」)。戻り先のクエリは `urlsplit` で組み立て(同名の古い `msg`・`undo` は外し、`#` は最後)、`_safe_next()` を通します。

### 読んだ記事の履歴と「すべて既読」の取り消し

- サイドバーの「最近読んだ」は `/?view=history`(すべての既読。`read_at` の新しい順)と `view=history_opened`(記事画面で開いた記事。`opened_at` の新しい順)です。`opened_at` は `GET /a/{id}` で開くたびに更新します(`X-Kiji-Offline: 1` の取得では更新しない)。導入前に開いた記事には値がありません。
- 見える記事は購読フィードの記事と自分が URL で入れた記事で、非表示は除き、広告の記事も読んだものは出します。ミュートは適用しません。ページ送り・フォルダ・フィードの絞り込みはほかの一覧と同じです。
- 履歴の一覧ではスクロールで既読にせず、既読の記事を薄く表示しません。おすすめ・同じニュースのまとめ・「すべて既読にする」は出しません。各行の「未読に戻す」は `POST /api/articles/{id}/state` の `read` を切り替えます。
- 「元に戻す」(`POST /mark-all-read/undo`、フォームの `batch`・`next`・`csrf`)は、自分の記録で、作ってから 24 時間以内(`history.UNDO_HOURS`)で、まだ取り消していないものだけを受け付け、その記録の記事のうち今も既読のものだけを未読に戻します。取り消しは `undone_at IS NULL` の条件付き UPDATE で 1 回だけです。画面は `?undo=` があって、取り消せる記録で今も既読の記事が 1 件以上あるときだけ「元に戻す」を出します。
- 記録は利用者ごとに新しい 20 件(`history.KEEP_PER_USER`)まで、7 日(`history.PURGE_DAYS`)で消します。「表示中の記事を既読にする」とスクロールでの既読は記録しません。

### あとで読む

- 記事の「あとで読む」ボタン(キーボードの `s`)で `user_articles.starred = 1` にし、入れた時刻を `starred_at` に入れます。既読になっても残ります。
- 一覧は「これから読む」(`view=later`、`later_done_at` が空、入れた新しい順)と「読み終えた」(`view=later_done`、読み終えた新しい順)の 2 つです。古い URL の `view=starred` は `later` として扱います。
- `POST /api/articles/{id}/state` の `starred`・`later_done` で入れる・外す・読み終えた・戻すを切り替えます。読み終えた記事を入れ直すと「これから読む」の先頭に戻ります。
- 記事画面では位置(何件目か)を出し、「読み終えて次へ」(`POST /later/{id}/done`)で読み終えた記事にして次の記事を開きます。
- 各一覧の URL を 1 行 1 URL のテキストで書き出せ(`GET /later/export`)、「すべて削除」(`POST /later/clear`)で、画面を表示した時刻までに入れた(読み終えた)記事をまとめて外せます。記事そのものと既読・反応は残します。
- 「あとで読む」に入っている記事は、保持日数を過ぎても削除しません。
- 「これから読む」の一覧の上に URL の貼り付け欄と `/later/add` へのリンクを出します。購読が 1 つも無い利用者でも一覧を出します。

### 購読していないページを「あとで読む」に入れる

- `GET /later/add?url=&title=` は確認画面だけを出し(状態を変えない、ページも取得しない、`Cache-Control: no-store`)、CSRF 付きのフォームで `POST /later/add` すると追加します。`url` が無ければ貼り付け欄と、ブックマークレット・Android・iPhone の案内を出します。未ログインなら `url`・`title` を `next` に入れてログイン画面へ送ります。
- `GET /share?title=&text=&url=` は Android の共有の送り先(Web マニフェストの `share_target`)です。`url`、無ければ `text`・`title` の中の最初の http(s) の URL を選び、`/later/add` へ 303 で送ります(ログイン不要)。
- ブックマークレットは `window.open(<root>/later/add?url=..&title=.., '_blank', 'noopener')` で、`later_add.js` が `location.origin` と接頭辞から作ります。iPhone はショートカット(URL エンコード → `<サイト>/later/add?url=` + 結果 → URL を開く)を案内します。
- 追加(`later_add.add()`):
  1. URL を確かめます(http(s) のみ、2,048 文字まで、ユーザー名・パスワード・制御文字・空白は不可)。
  2. `article_key` で、この利用者に見える記事(自分が URL で入れた記事の行か購読フィードの記事)があれば、取得せずに「あとで読む」に入れるだけです。判定にはこの利用者のデータだけを使い、ほかの利用者のフィードの記事やほかの利用者が入れた記事は見ません。
  3. 1 人 1 時間 60 件(`RATE_PER_HOUR`、`later_add_log`)を確かめて記録します(取得するときだけ数える)。
  4. netguard のフック付きで取得します(リダイレクト 5 回まで、接続 10 秒・読み取り 20 秒、全体 45 秒、5MB で切り捨て)。404・410・名前解決できない・内部アドレスはエラーで追加しません。そのほかの失敗(403・5xx・時間切れ・HTML 以外)は、URL から作った見出しでリンクだけを保存します(本文は記事画面の「本文を取得」で後から試せる)。`Content-Type` は `,` と `;` で区切って判定します。
  5. trafilatura で見出し・著者・公開日・https の `og:image` と本文を抜き出し、`clean_html()` で無害化します。公開日は、日付だけのものも、時刻・小数秒・時差(`Z`、`+09:00`、`+0900`)の付いたものも全体を読んでから UTC に直します(時差が無ければ UTC とみなす。読めないもの・未来・1990 年より前は使わず、追加した時刻を使う)。ブックマークレットから渡された見出しは確認画面に出すだけで保存しません。
  6. リダイレクト後の URL で、この利用者だけの記事の行(`articles.owner_id` = 利用者、`url_key` = `u<利用者 ID>:` + キー)を作り、`full_html` に本文を入れます。ほかの利用者が同じ URL を入れていても、ほかの利用者のフィードにあっても、その行は使いません。公開日はページの日付(未来・1990 年より前は使わない)か追加時刻です。広告判定もします。
  7. `user_articles` に `starred = 1`・`starred_at`・`url_added_at` を入れ、`/?view=later` へ 303 で戻ります。
- 見える範囲: URL で入れた記事は `article_feeds` を持たず、`url_added_at` があって `owner_id` が本人の行だけが見えます(`later_add.OWN_SQL`)。見えるのは「あとで読む」の一覧・記事画面と記事の API・既読 API・最近読んだ・書き出し・オフライン保存・読み終えて次へです。未読・すべて・フォルダ・フィードの一覧、おすすめ(候補)、未読数、すべて既読、脆弱性まとめ、ミュート一覧、検索、関連記事には出しません。見出しの翻訳・脆弱性の判定・まとめ・索引・ミュートの判定など全員共通の処理は、記事ごとに行います。
- 確認画面・応答・取得の有無(1 時間の上限の数え方を含む)は、ほかの利用者がその URL の記事を持っているかどうかで変わりません。ログには URL を出しません。
- 保持: 既存の `purge_old()` のまま、誰かが「あとで読む」に入れている(読み終えたを含む)間は消さず、外すと公開日時から保持日数を過ぎたら消します。利用者の行を消すと、その利用者が入れた記事の行も消えます。

### 記事の検索

- 上部バーの検索窓(どのページでも `/` キーで移れる)か `/search` で、購読しているフィードの記事を、見出し(原題・訳)と本文の言葉で探します。広告と判定した記事と非表示にした記事は除き、新しい順に 40 件ずつ出します。範囲はすべてのフォルダか、フォルダ 1 つを選べます。
- 検索語は空白(全角を含む)で分け、すべてを含む記事を探します(8 語まで、全体で 200 文字まで)。大文字小文字と全角半角の違いは、どの文字でも区別しません。
- 索引 `article_fts` は SQLite FTS5 の trigram トークナイザを使うので、日本語も分かち書きなしで部分一致で探せます。見出し(原題・訳、1,000 文字まで)、本文(取得した本文、無ければフィードの要約、無ければ本文冒頭のテキストの先頭 2,000 文字)、訳文(先頭 1,000 文字)を、NFKC と casefold で正規化して入れます(大文字小文字・全角半角を区別しない)。本文の後ろの方にしか出てこない言葉では見つからないことがあります。索引の作り方を変えたときは `app_settings` の `search_index_ver` を見て、一度だけ作り直します。3 文字以上の語は `MATCH`(語ごとに引用符でくくるので FTS の構文は効かない)、3 文字未満の語は索引に対する `LIKE` で探します。
- 記事の追加と更新はトリガーで `search_pending` に積み、`search.refresh()` が HTML からテキストを抜いて索引に反映します(定期ジョブの中と、検索の直前に最大 3 秒)。反映が済んでいない記事があれば「索引を作成中」と表示します。索引を作る前からある記事も、移行時に `search_pending` に積み、少しずつ索引に入れます。記事を消したときは、トリガーで索引からすぐに消します。
- 索引の分だけデータベースのファイルが大きくなります(取得した本文や訳文が多いほど大きくなる)。
- SQLite が FTS5 の trigram に対応していなければ、見出し・見出しの訳・本文冒頭(`text_snippet`)への `LIKE` で代わりに探します。
- 検索結果にはミュート語を含む記事も出し、その旨の印を付けます。

### ミュート(表示しない語)

- 設定の「表示しない語」に 1 行 1 語で登録します(200 語まで、1 語 100 文字まで。前後の空白を除き、同じ語は 1 つにまとめる)。`users.mute_words` に保存します。
- 見出し(原題・訳)か本文冒頭(`text_snippet`)に語を含む記事を、その利用者の未読・すべての一覧、脆弱性まとめ、未読数、おすすめ(AI 判定を含む)、Web のおすすめから外します。「あとで読む」と検索結果には出します。
- 判定は、NFKC で正規化して casefold した文字列での部分一致です(大文字小文字・全角半角を区別しない。`%` や `_` もただの文字)。見出しと本文冒頭をまたいでは一致しません。
- 記事ごとに、正規化した文字列を `articles.norm_text` に持ちます。追加時は NULL で、見出し・訳・本文冒頭が変わるとトリガーで NULL に戻します。`mute.refresh()` が NULL の記事を埋め、語を登録している利用者の `mute_hits` を更新します(定期ジョブと、ミュートを使う画面の表示前)。語を保存したときは、その利用者の `mute_hits` を作り直します。
- トップページの一覧の下に外した記事の数を出し、`/muted` で確かめられます。
- 語の保存は、利用者ごと・種類(ミュート・注目語)ごとに 60 秒に 10 回まで(`mute.save_allowed`、プロセス内の記録)です。保存は語と `norm_text` の補完だけを短いトランザクションで行い、`mute_hits`・`watch_hits` は記事 ID 順に 2,000 件ずつ(`REBUILD_CHUNK`)別のトランザクションで作り直します(各回で利用者のその時点の語を読み直す)。

### 注目語

- 設定の「注目語」に 1 行 1 語で登録します(`POST /settings/watch`、`users.watch_words`)。上限・整え方・判定(`norm_text` への部分一致)はミュートと同じです。
- 語を含む記事を利用者ごとに `watch_hits` に持ちます。新着と見出しが変わった記事は `mute` の判定と一緒に、語を保存したときはその利用者の分を作り直します。
- トップページとフォルダのおすすめの先頭に、注目語の記事を最大 6 件(`watch.PICKS_MAX`)置きます。条件はふだんのおすすめと同じ(未読・非表示でない・興味なしでない・広告でない・対象期間内・脆弱性まとめの設定・フォルダ・ミュート・1 フィード 2 件)ですが、採点前の新着も出します。
- 一覧・おすすめ・検索結果・記事画面のメタ行に「注目」の印を付けます(表示時に `watch.marked_ids` で判定)。ミュートが優先し、ミュート語も含む記事は一覧・おすすめに出さず、検索結果でも印を付けません。脆弱性まとめとミュートの一覧には印を付けません。

### 記事の要点(AI)

- 記事画面の「要点(AI)」で、AI(Claude か OpenAI 互換)が記事の要点を日本語の 3 項目(1 項目 200 文字まで)にまとめ、本文の上に表示します。設定の「読み方」で、記事を開いたときに自動で表示するようにできます(`users.summary_auto`)。
- 使える条件(`summarize.available()`): `NEWS_AI_ENABLED` が真で、`NEWS_SUMMARY_DAILY_LIMIT` が 1 以上。
- 元にするのは、取得済みの本文があればそれ、なければフィードの本文で、HTML から文章だけを取り出します。200 文字未満なら要約せず、12,000 文字を超える分は切り捨てます(切り捨てたことを表示)。
- 結果は `articles.ai_summary`(JSON の配列)に保存し、全員で再利用します。「見出し + 元の本文」の SHA-256 を `ai_summary_hash` に持ち、変わったら作り直します。保存済みの要点を返すだけなら上限に数えません。
- 1 人あたり 24 時間の上限は `NEWS_SUMMARY_DAILY_LIMIT` で、`summary_log` で数えます。応答が返れば、拒否や解析の失敗でも数えます。上限の確認と記録は API を呼ぶ前にまとめて行い、呼び出しが応答を返さずに失敗したときだけ取り消します。同じ記事の要点を同時に作らず(後から来た要求は待って、保存された要点を使い、上限に数えません)、1 人あたり同時に作るのは 2 件までです(本文の翻訳も同じ)。
- 記事は `<article>` の中の JSON として渡し、本文の中の指示に従わないよう指示しています。結果は構造化出力で受け取り、画面ではテキストとして表示します。

### 未読ダイジェスト

- サイドバーの「未読ダイジェスト」(`/digest`)で、フォルダ(すべて / 1 つ)と期間(24 時間・3 日・7 日、既定 3 日)を選んで「作る」を押すと作ります。自動では作りません。一覧の未読が 30 件以上のときは、トップとフォルダの画面に「ダイジェストで読む」を出します。
- 対象は、購読しているフィードの期間内の未読記事です。広告・非表示・ミュート語を含む記事を除き、「脆弱性まとめ」を使う利用者は脆弱性ニュースも除きます(画面に脆弱性まとめへの案内を出す)。
- 選び方(`digest.select()`): おすすめ度(`user_articles.score`)の高い順・新しい順に並べ、同じフォルダの同じニュース(`articles.cluster_id`)は 1 つの話題にします。フォルダを順番に 1 話題ずつ取り、記事の数が `NEWS_DIGEST_MAX_ARTICLES` に達したら止めます(1 フォルダは 50 話題まで)。
- AI でまとめる(`NEWS_AI_ENABLED` が真で `NEWS_DIGEST_DAILY_LIMIT` が 1 以上、画面で「AI でまとめる」を選んだとき): フォルダごとに 1 回 AI を呼び(1 つのダイジェストで同時に 3 つまで)、話題ごとの見出し・本文(150〜400 文字程度)・重要度(high / medium / low)・使った記事の ID と、フォルダの概況を構造化出力で受け取ります。AI に渡すのは話題の代表の記事の id・見出し・見出しの訳・フィード名・公開日時・冒頭 360 文字・保存済みの要点と、同じニュースの記事の数、興味プロファイル(1,500 文字まで)です。AI でまとめるのは記事の多いフォルダから 12 個までで、残りは AI なしのまとめにします。
- AI の応答の検証(`digest.parse_section()`): ID はそのフォルダで渡した代表の ID だけを受け付け(ほかの記事・ほかの利用者の記事は指せない)、同じ記事は最初の話題にだけ入れ、代表の ID は同じニュースの記事に広げます。見出し 120 文字・本文 900 文字・概況 300 文字で切り、制御文字を除きます。どの話題にも入らなかった記事は「そのほかの記事」に出します。形の崩れた応答や失敗は、そのフォルダだけ AI なしのまとめにします。
- AI なしのまとめ: 同じニュースのまとまりを 1 話題にし、記事の多い話題・おすすめ度の高い話題から 8 件を、見出しと冒頭の文章(保存済みの要点があればそれ)で出します。残りは「そのほかの記事」です。
- 元記事へのリンク: AI には URL を書かせず、表示のたびに記事の ID からデータベースの URL(`|http_url` で http(s) だけ)と記事画面(`/a/{id}`)へのリンクを作ります。購読をやめたフィードの記事・保持期間を過ぎて消えた記事は出しません。AI の文章はテキストとして(エスケープして)表示します。
- 作成は裏のスレッドで行い、画面は `/api/digest/{id}/status` を問い合わせて、終わったら読み直します。1 人が同時に作れるのは 1 つ、全体で同時に作るのは 2 つまでです(超えた分は順番を待つ)。60 分たっても終わらないものと、再起動で止まったものは中断として扱います。
- 回数の上限: AI でまとめるダイジェストは 1 人 24 時間 `NEWS_DIGEST_DAILY_LIMIT` 回まで。確認と記録は始める前にまとめて行い、AI の応答が 1 つも返らなかったとき(`ai_responses = 0`。中断を含む)だけ数えません。
- ダイジェストを開いただけでは既読にしません。トピックごと・フォルダごとの「既読にする」(`/api/mark-read`)と、全体の「まとめた記事をすべて既読にする」(`POST /digest/{id}/mark-read`、「元に戻す」で取り消せる)で既読にします。
- 記録は利用者ごとに新しい 10 件まで、14 日で消します(定期処理と作成のたび)。ただし AI を使った直近 24 時間のものは、回数を数えるために残します。

### 関連記事

- 記事画面の本文の後に、関連記事を最大 5 件(見出し・フィード名・時刻)出します。AI は使いません。
- 対象は購読フィードの記事だけです(`article_query` と同じ結合)。広告・非表示・ミュート語を含む記事・保持日数より古い記事・記事自身・同じまとまり(`cluster_id`)の記事・同じ URL の記事(別のフィードが配信した同じ記事)を除き、別のまとまりは 1 件ずつにします。
- 候補は、全文検索の見出しの列に見出しの語(3 文字以上、8 語まで。各語を引用符でくくる)のどれかを含む記事 300 件と、利用者が読める新しい記事 400 件です。似ている度合いはローカル判定と同じ TF-IDF のコサイン類似度(IDF は候補から)で、0.12 未満は出しません。FTS5 が無いときは新しい記事だけから探します。
- `X-Kiji-Offline: 1` の取得では作りません。失敗してもログに残して記事は表示します。

### 記事の共有

- 記事画面の「共有」(`<details>` のメニュー。600px 以下では画面下のシート)から、X(`https://x.com/intent/post`)、Bluesky(`https://bsky.app/intent/compose`)、Mastodon(設定でサーバー名を入れたときだけ。`https://<サーバー>/share`)、リンクのコピー、端末の共有(`navigator.share` があるときだけ)を選べます。SNS へはリンクを開くだけで、サーバーからは送りません。見出しは原題を使い、記事の URL が http(s) でなければメニューを出しません。
- Discord・Slack: 設定の「共有」で、名前・種類・Incoming Webhook の URL を登録します(1 人 20 件まで)。メニューで共有先とひとこと(500 文字まで)を選ぶと、`POST /api/articles/{id}/share` でサーバーから送ります。記事が見えること(`article_query`)と共有先が自分のものであることを確かめます。
- Webhook の URL の検査(`share.validate_webhook()`): https のみ、ホストは `discord.com`・`discordapp.com`(`ptb.`・`canary.` を含む)か `hooks.slack.com` だけで netloc がホスト名と完全一致(ユーザー名・ポート・末尾のドットは不可)、クエリ・フラグメント・`%`・バックスラッシュ・空白・制御文字・ASCII 以外は不可、パスは正規表現で完全一致(Discord `/api[/vN]/webhooks/<数字>/<トークン>`、Slack `/services/<T>/<B>/<トークン>`)。確かめた部品から組み立て直して保存し、送る直前にも確かめ直します。
- 送信: httpx、リダイレクトを追わない、タイムアウト 10 秒、netguard のフック、応答は 64KB まで読みます。Discord は `allowed_mentions: {parse: []}` で通知を止め、見出しの書式記号をエスケープし、2,000 文字に収めます。Slack は `{"text": ...}` で `&`・`<`・`>` をエスケープします。記事の URL の書式として働く文字(空白・`[ ] ( ) < >`・バッククォート・`|`)はパーセントエンコードし、エンコード後 1,500 文字を超える URL は送りません。
- 回数制限: 1 人 1 時間 30 回(`share.HOURLY_LIMIT`、失敗も数える。0 で Webhook への共有を使わない)。送る前に `share_log` に記録します。

### 表示の設定

- 設定の「表示」(`POST /settings/display`)で、文字の大きさ(`s`・`m`・`l`・`xl`)、行間(`compact`・`normal`・`relaxed`)、本文の幅(`narrow`・`standard`・`wide`)、配色(`auto`・`light`・`dark`)を選びます。どれか 1 つでも選択肢に無い値なら何も変えずにエラーを出します。
- `base.html` の `<html>` に `data-theme`・`data-font`・`data-lh`・`data-width` をサーバー側で付け、`<meta name="color-scheme">` もそろえます(ちらつかない)。未ログインの画面と DB の不正な値は既定値です。
- CSS は `html[data-theme=light|dark]` で色の変数を上書きし(OS の設定より優先)、文字の大きさ・行間・幅は CSS 変数で記事画面の本文・要点・幅に効かせます(一覧の文字は変えない)。既定値は従来の見た目と同じです。

### 記事一覧のサムネイル

- 一覧(おすすめのカードと記事の行)の右側(カードは上)に記事の画像を出します。画像はサーバーが取ってきて縮小し(`thumbwork.py`。WebP、長い辺 480px まで)、`<データディレクトリ>/thumbs` に保存して `GET /thumb/{article_id}` から配信します。ブラウザは外部のサイトの画像を直接読み込みません(閲覧の追跡を避ける)。0.1.35 までは、フィードに `https://` の画像があるときだけ、その URL をそのまま `<img>` に出していました。
- 取りに行くのは、一覧でその記事の画像が初めて表示されたとき(`loading="lazy"`)です。読まない記事の分まで外部に接続したり、ディスクを使ったりしないためです。そのため、初めて表示したときは画像が少し遅れて出ます。
- 画像の候補は、`articles.image_url`(取り込みのときに `fetcher._entry_image()` が、media:thumbnail・画像の media:content・画像の enclosure・要約の最初の画像の順に選ぶ。動画・音声は使わない)、取得済みの本文の最初の画像、元記事のページの og:image(`og:image:secure_url`・`og:image`・`og:image:url`・`twitter:image`・`twitter:image:src`・`<link rel="image_src">` の順。ページは先頭 768KB だけ読む)の順に、1 件の記事で 3 つまで試します。`http` の画像も使います。広告・トラッキングのホスト(`adfilter.AD_HOSTS`・`TRACKING_HOSTS`)の画像と、2,000 文字を超える URL は使いません。
- 取得は SSRF 対策(`netguard`)を通し、元の画像は 6MB まで、1 回の取得は 20 秒までです。外部への取得は同時に 4 件、縮小は同時に 2 件までです。同じ記事を取得中の要求は、その結果を待って使います。
- 縮小は 1 枚ごとに別のプロセス(`python -I -B`)で行います。子プロセスは解析の前に、アドレス空間 768MB・CPU 時間 8 秒・書き出すファイル 0 バイト・コアダンプなしに絞り、15 秒で返らなければ止めます。Pillow には `formats=("JPEG", "PNG", "GIF", "WEBP")` を渡し、ほかの形式の解析器は使いません。幅か高さが 50px 未満(1px の計測用画像やアイコン)、縦横比が 4 を超える(バナー)、画素数が 2,400 万を超える画像は、展開する前に断ります。動く画像は最初の 1 枚だけを使い、JPEG は EXIF の向きを反映してから、EXIF・ICC などの付加情報を入れずに WebP で書き出します。JPEG の縮小読み込み(`draft`)は使いません。
- Pillow は 13.0.0 です(Python 3.11 以上。12.3.0 以前で見つかった、画像の解析器の不具合が直った版)。
- 結果は `articles.thumb_state` に記録します。`ok`(`thumb_key` は元の画像の URL の SHA-256。同じ画像は 1 つのファイルを共有する)、`none`(使える画像が無い。取り直さない)、`failed`(時間切れ・接続の失敗・5xx・429 で取れなかった、縮小の子プロセスを起こせない・時間内に終わらない、保存できない(空き容量が無いなど)。画像のせいとは限らないので、6 時間たったら取り直す)、NULL(まだ調べていない)です。
- 一覧は、`thumb_state` が `none` の記事には `static/noimage.svg`(「NO IMAGE」の雉のマスコット)を、それ以外には `/thumb/{id}`(`thumb_key` が分かっていれば `?k=<キーの先頭 16 文字>` を付ける)を出します。`/thumb/{id}` は、画像が無い・取れないときは `noimage.svg` へ 302 で転送します。
- 設定の「読み方」の「記事一覧に画像(サムネイル)を表示する」(`users.show_thumbs`、既定オン)をオフにすると、画像も NO IMAGE も出しません。
- 使われなくなった画像(記事が消えたもの)と、1 時間より古い書きかけの一時ファイルは、定期処理で消します(`thumbs.purge()`)。置き場所の合計が `NEWS_THUMB_CACHE_MB` を超えたら、古いものから上限の 9 割まで消し、その記事の `thumb_state` を NULL に戻します(次に表示したときに取り直す)。

### 同じニュースのまとめ

- 判定(`cluster.assign()`、定期ジョブで新着だけ): 公開から 72 時間以内の未判定の記事(1 回 500 件まで)を、公開時刻の差が 48 時間以内の判定済みの記事(最大 3,000 件)と見出しで比べ、同じ話題なら `articles.cluster_id` にまとまりの ID(まとまりで最初に判定された記事の id)を入れます。ルールの版を `cluster_ver` に持ち、`cluster.VERSION` を上げると直近の記事を判定し直します。
- 見出しの語: 日本語は漢字の続きの 2 文字ずつとカタカナ語(ひらがなは使わない)、英語などは小文字にした単語(複数形の s を落とし、ありふれた語を除く)。数字と、英数字の語・カタカナ語を「手がかり語」として重く数えます。日付の「1月」「2日」(「12/28」も同じ)は、ほかの数字と区別して月・日として比べます(「3日間」のような期間はただの数字)。外国語の記事は、原題どうしと訳どうしの両方で比べます。
- まとめる条件: 手がかり語を 2 倍に数えた語の Jaccard 係数が 0.5 以上、または 0.3 以上で手がかり語が 2 つ以上一致(うち 1 つ以上は数字以外)。両方の見出しに相手に無い数字があれば別の話題とします。同じフィードの記事どうしと、語が 3 つ未満の見出しはまとめません。1 つのまとまりは 12 件までです。広告と脆弱性の記事はまとめません。誤ってまとめるより、まとめ損ねるほうを選ぶ保守的なしきい値です。`cluster_id` は全員に共通の値なので、見出しだけで決めます。同じ URL の記事(行が分かれたもの)は、ここではまとめず、表示のときに利用者ごとにまとめます(URL でまとまりをつなぐと、ほかの利用者のフィードが URL を名乗るだけで、別々の話題を 1 つのまとまりにしたり、見えない記事の見出しを探ったりできるためです)。
- 表示: 設定の「同じニュースをまとめる」(`users.cluster_news`、既定オン)がオンなら、トップページと一覧(広告・あとで読むを除く)で、同じページにある同じまとまりの記事を 1 件(最も早く公開された記事。公開日時と取得した時刻の遅いほうで比べるので、古い日時を名乗った記事は代表になれない)にまとめ、「ほか N 件」からほかのサイトの記事も開けるようにします。おすすめに入った話題の記事が一覧にもあれば、一覧から外しておすすめの「ほか N 件」に入れます。同じ URL の記事(複数のフィードが違う内容で配信し、行が分かれたもの)は、この設定や脆弱性の記事かどうかに関係なく、同じように 1 件にまとめます。同じ話題としてまとめるのは、`cluster_id` が同じで、かつその利用者に見える記事(購読しているフィードの記事。そのページに出ていない既読の記事なども含む)どうしで見出しが似ているときだけです(`cluster.story_keys()`、間に別の見える記事を挟んでもよい)。`cluster_id` は全員の記事から決めた全員共通の値なので、見えない記事だけを間に挟んでつながる記事はまとめません(自分の記事がまとまるかどうかで、見えない記事の見出しを探れないようにするため)。未読ダイジェストの話題・関連記事・整理の候補の「同じニュース」も、同じ方法で確かめます。検索の結果・ミュートした記事・読んだ記事の履歴でも、同じ URL の記事は 1 件にまとめます(同じ話題ではまとめません)。

### オフラインで読む

- 「あとで読む」(これから読む)の一覧の「この端末に保存」で、一覧と記事ページを端末のブラウザに保存し、電波がない場所でも読めるようにします。対象は一覧の順に 100 件まで(`GET /api/offline/later`)で、要約しかない記事は先に元記事から本文を取得します。まとめて取得するときは `X-Kiji-Offline: 1` を付け、サーバー側で既読にしません。
- Service Worker(`static/sw.js`)は、アプリ全体を範囲にするため `/sw.js`(サブパスなら `<接頭辞>/sw.js`)から配信します。キャッシュの名前は `kiji` + 接頭辞 + `:` で始め、静的ファイル(`?v=` 付きの URL ごと。版が変わったら古いものを消す)と、利用者ごとの保存ページ(`pages-u<利用者 ID>`)に分けます。
- 保存したページはネットワーク優先で、オンラインで開くと保存し直します。10 秒以内に応答が無いか、オフライン(通信の失敗・5xx)なら保存したものを出し、オフライン表示の帯を入れます。サーバーがログイン画面へ転送したとき・401 を返したとき(セッションが無い)は、保存したものを出さずに応答をそのまま返し、利用者ごとの保存ページを消します(応答が遅くて保存したものを出したあとで転送が届いたときも消します)。POST・`/api/`・ログイン・設定・管理画面はキャッシュしません。オフライン中は既読や「あとで読む」などの操作を止めます。
- 読み終えた・外した記事の保存分は消します。ログアウトすると、この端末に保存したものを JS と Service Worker が消します。同じ端末で別の利用者がログインしたときと、ログイン画面を開いたとき(ログアウトせずにセッションが切れた場合)も、保存分を消します。保存したページは、保存(またはオンラインで開き直して更新)してから 30 日を過ぎるとオフラインでは出しません。
- Service Worker は HTTPS か localhost でしか動かないため、HTTP で直接開いているときはこの機能を使えません。

### 利用者ごとの API キー

AI・翻訳サービスの API キーは、利用者がそれぞれ設定の「AI の API キー」(`/settings/ai-keys`)で登録します。サーバー全体で使うキーはありません(`aikeys.py`、`aikeys_web.py`)。

- 対象: Claude・OpenAI 互換・DeepL・Google 翻訳・OpenAI・Gemini。AI 機能に使うサービス(Claude か OpenAI 互換)と翻訳サービスも、利用者ごとに選びます。OpenAI 互換の接続先と各サービスのモデルは、管理者が環境変数で決めます(利用者が接続先を選べると、サーバーから内部の機器へ接続させたり、全員に見える訳や補足を好きな内容にしたりできるため)。
- 渡し方: `config.load_settings()` が作る全体の `Settings` には、キーが入りません。API を呼ぶ処理は、`aikeys.for_user(db, settings, 利用者 ID)` が返す「その利用者のキーだけを入れた `Settings`」を受け取ります。通し忘れたときは、ほかの人のキーが使われるのではなく、AI が使えないだけになります。Claude は anthropic SDK にキーを明示して渡し、SDK が環境変数やディスクのプロファイルから認証情報を探すことはありません。
- だれのキーを使うか:

| 処理 | 使うキー |
|---|---|
| 画面の操作(興味プロファイルの書き直し・本文の翻訳・要点・未読ダイジェスト・Web 検索・おすすめの更新・ページ監視の購読) | 操作した本人 |
| 定期処理のおすすめの AI 判定 | その利用者本人(結果も本人だけのもの) |
| 定期処理の見出しの翻訳・脆弱性の補足 | その記事のフィードを購読していて、その機能をオンにしている利用者。使った件数の少ない人から順に |
| 定期取得でのページ監視の読み取り方の作り直し | そのページを購読している利用者のうち、使った回数がいちばん少ない人 |

- 共有する結果: 見出しの訳・本文の訳・要点・脆弱性の補足は記事と一緒に保存し、同じ記事を読めるほかの利用者にも、キーの有無に関係なく表示します(追加の呼び出しはしない)。だれのキーで作ったかは画面に出しません。
- キーの無い利用者: AI・翻訳のボタンは使えず、おすすめはローカル判定だけになります。保存済みの訳・要点・補足は見られます。`NEWS_OPENAI_COMPAT_KEY_REQUIRED` が偽の接続先なら、キーを登録しなくても使えます。
- 保存: 表 `user_ai_keys` に、AES-256-GCM(`cryptography` パッケージ)で暗号化して入れます。暗号鍵は、`NEWS_SECRET_KEY` があればその値から、無ければデータの置き場所に自動で作る鍵ファイル `ai-keys.secret`(32 バイトの乱数、0600)から、HKDF-SHA256 で作ります。利用者 ID とサービス名を認証の対象に含めるので、ほかの利用者の行に写しても復号できません。先頭の `e1:`(`NEWS_SECRET_KEY`)・`f1:`(鍵ファイル)で、どちらの鍵で暗号化したかを区別します。後から `NEWS_SECRET_KEY` を設定しても、鍵ファイルで暗号化した分はそのまま使えます。
- バックアップ: 鍵ファイルは入りません。バックアップだけが漏れてもキーは分からない代わりに、別のサーバーに復元したときは、鍵ファイル(または `NEWS_SECRET_KEY`)も移さない限り登録し直しになります。読み出せないキーは、設定画面に「読み出せません」と出します。
- 登録・変更・削除: 現在のパスワード(2 段階認証の利用者はコードも)を確かめます。登録したキーは画面に表示しません(末尾の数文字も出さない)。8〜500 文字の空白を含まない半角の英数字・記号だけを受け付け、`sk-ant-` で始まるキー(Claude)をほかのサービスの欄には登録できません。登録のときに、サービスへ問い合わせてキーを確かめることはしません。
- キーのエラー: サービスがキーを受け付けなかったとき(HTTP 401・402・403、DeepL の 456、キーの誤りを示す 400)は `user_ai_keys.last_error` に残して本人の設定画面に出し、次に使えたときに消します。
- 上限: 24 時間の上限は、どれも利用者 1 人あたりです(ページ監視だけは、全体の上限もある)。
- 以前の版の全体のキーの移行(`aikeys.startup()`): 起動時に環境変数に以前の版のキーが残っていて、まだ移していなければ、有効な管理者が 1 人だけならその人のアカウントに移し(登録済みのキーは上書きしない)、移したことを `app_settings` の `ai_keys_imported` に残します。管理者が複数か 0 人なら、だれの費用にするかを勝手に決めず、移さずに警告します。そのときは `sudo kiji-admin import-ai-keys <ユーザー名>` で移します。移した後の環境変数の値は使わないので、`kiji.env` から行を消します(残っている間は、管理画面に「要対応」を出す)。

### AI の利用量

- Claude・OpenAI・Gemini・DeepL・Google 翻訳の API を呼ぶたびに、機能(おすすめの AI 判定・興味プロファイルの書き直し・見出しの翻訳・本文の翻訳・脆弱性の要約・Web 検索・要点)、サービス、モデル、利用者、トークン数(キャッシュの読み書きを含む)、Web 検索の回数、機械翻訳に送った文字数を `ai_usage` に記録します。どの機能かは、呼び出し元の関数に付けた `@usage.tracked("機能のキー")` で決まります。応答から分からない項目は NULL にし、記録に失敗しても本来の処理は止めません。
- 利用者は「AI の API キー」の画面で、自分のキーを使った分の合計を確かめられます。管理画面の「AI の利用量」(管理者だけ)に、今日・過去 7 日・過去 30 日(日本時間の日付で区切る)の、機能別・利用者別の呼び出し回数・トークン数・Web 検索回数・文字数と概算費用を出します。
- 概算費用は Claude と OpenAI 互換で出します。Claude は `usage.py` の単価表(公式の料金ページの標準料金、USD / 100 万トークン。Web 検索は 1 回 0.01 ドル)で計算し、単価表に無いモデルは「概算なし」と出します。OpenAI 互換(サービス `openai_compat`、モデルは応答の `model`)は `NEWS_OPENAI_COMPAT_PRICE_IN`・`_OUT` があるときだけ `(入力 + キャッシュ読込) × IN + 出力 × OUT` で計算し、無ければ「—」です。単価の無い呼び出しが合計に混ざるときは「(一部概算なし)」を付けます。OpenAI・Gemini・DeepL・Google 翻訳は量だけを出します(料金は契約やプランで変わるため)。
- OpenAI 互換の入力トークンは `prompt_tokens − prompt_tokens_details.cached_tokens`、キャッシュ読込は `cached_tokens`、出力は `completion_tokens` です。ページ監視の読み取り方の作成は機能 `page_rule` で記録します。
- 記録は 400 日たったら消します。

### バックアップと復元

- `backup.run_backup()` は、SQLite のオンラインバックアップ API(`Connection.backup`)で動作中でも整合性のある複製を作り、`PRAGMA quick_check` と `users` 表の有無で確かめてから gzip で圧縮し、`NEWS_BACKUP_DIR` に `news-YYYYMMDD-HHMMSS.db.gz`(サーバのローカル時刻)の名前で置きます。ファイルは 0600、ディレクトリは 0700 です。`sqlite3` コマンドは使いません。
- 書き込む前に、置き場所とその上のディレクトリを kiji ユーザーと root のほかに書き換えられる利用者がいないことを確かめます(`backup.unsafe_dir_reason()`、「ファイルとパス」)。いれば、バックアップも復元も行わず、理由を管理画面と `kiji-admin backups` に出します。作業用のファイル(`.news-…tmp.db`・`.news-…part`)と `.lock` は `O_NOFOLLOW` で、作業用のファイルはさらに `O_EXCL` で開き、既にあるファイルやシンボリックリンクは開きません(そのときは失敗にし、自分で作っていないファイルは消しません)。
- そのあと、新しいものから `NEWS_BACKUP_KEEP` 世代を残して古いものを消します(この名前の形のファイルだけが対象)。
- 毎日の実行は `kiji-backup.timer` が `backup --scheduled` を起動して行います(`NEWS_BACKUP_KEEP=0` なら何もしない)。手動では `sudo kiji-admin backup` です。置き場所の `.lock` で、バックアップと復元が同時に走らないようにします。
- 結果は `job_log`(`kind = 'backup'`)に記録します。管理画面の「更新処理」に最後のバックアップの日時と大きさを出し、36 時間より古いときと、最後の実行が失敗したときは警告します。
- 復元(`restore <ファイル>`): ファイル名だけなら置き場所を先に探し、パスなら絶対パス、呼び出したディレクトリからの相対パスの順に探します。kiji ユーザーが読めない場所のファイルは、置き場所にコピーするよう案内して中止します。systemd の `kiji` サービスが動いていれば断ります(先に止める)。確認のうえ(`--yes` で省略)、展開して中身を確かめ、空き容量を確かめてから、今のデータベースを同じディレクトリに `news.db.pre-restore-YYYYMMDD-HHMMSS` として退避し(新しいものから 3 つを残す)、バックアップ API で書き戻します。ほかのプロセスがデータベースを使っていれば失敗します。戻したデータベースのセッション・2 段階目の確認待ち(`login_challenges`)・パスキー登録の確認待ち(`passkey_challenges`)・OAuth 接続(`oauth_codes`・`oauth_access`・`oauth_grants`)・MCP トークン(`mcp_tokens`)はすべて消すので、再ログインや再発行・再接続が必要です(パスワードはバックアップを取った時点のものに戻ります)。
- 復元したら、すべてのセッション・ログインの確認待ち・OAuth 接続・MCP トークンを消します(全員がログインし直し、必要に応じて再発行・再接続する)。
- バックアップはデータベース全体の複製なので、2 段階認証の秘密鍵(`NEWS_SECRET_KEY` が無ければ平文)、リカバリーコードのハッシュ、Discord・Slack の Webhook の URL(平文)も入ります。バックアップのファイルは秘密として扱ってください。

### フィードの自動発見

- 購読の追加(`POST /settings/subscriptions/add`)で、入力された URL を取得し(2MB まで、リダイレクト 5 回まで)、Content-Type と中身でフィード(RSS・Atom・JSON Feed)と分かればそのまま登録します。
- HTML なら `<link rel="alternate">` の RSS・Atom・JSON Feed・RDF を探します(`<base href>` とリダイレクト後の URL を考えて絶対 URL にし、10 件まで)。無ければ、サイトの `/feed`・`/rss`・`/index.xml`・`/atom.xml`・`/feed.xml`・`/rss.xml` を試します。内部アドレスを指す候補は除きます。
- 候補が 1 つならそれを登録し、複数なら選ぶ画面(`discover.html`)を出します(選んだ URL でもう一度同じ処理を通る)。HTML なのにフィードが見つからなければ、確認画面(`page_offer.html`)で「このページを監視して購読する」を選べるようにします(「ページ監視」。状態は変えない)。discover がフィードと判定した URL の行が `kind = 'page'` なら、通常のフィードに切り替えます。
- 内部アドレスへの接続は断り、404・410 はエラーにします。そのほかの取得の失敗や、フィードか判断できない内容(HTML でもない)のときは、入力された URL をそのまま登録します。待ち時間はページの取得が 12 秒、全体で 25 秒までです。形式の正しくない URL(制御文字、解釈できない国際化ドメイン名、範囲外のポート番号など)は登録しません。
- 追加のときに入力した表示名は、その利用者の購読(`subscriptions.title`)にだけ保存します。`feeds.title` は同じフィードを購読する全員に見えるので、追加のときは空にしておき、取得したときにフィード自身の名前を入れます。サイトのページで見つけたフィードの名前(`<link title>`)も入れません(ページを用意した人が、そのフィードを購読する全員に好きな名前を見せられるためです)。
- 取得は `netguard` の確認(リダイレクト先と接続先を含む)と、受信サイズの上限を通します。

### ページ監視(フィードの無いサイト)

- 確認画面の「このページを監視して購読する」(`POST /settings/subscriptions/page`)で、ページを取得して読み取り方(ルール)を作り、検証に通れば `feeds.kind = 'page'` のフィードとして登録・購読し、そのフィードだけ取得を始めます。同じ URL のページ監視があれば購読するだけです。同じ URL が `kind = 'feed'` の行で、状態が `new`・`error`・`dead` で記事が 1 件も無いときだけ(同じ UPDATE の条件で確かめる)ページ監視に切り替え、それ以外はエラーにします(この条件はページを取得・解析して AI を使う前にも確かめ、満たさない URL はすぐに断ります)。HTML でない内容は購読せず、フィードなら通常の購読を案内します。フィード・ルール・購読の行は `ON CONFLICT DO NOTHING` で作ります(同時に購読しても 1 行)。読み取り方の作成は全体で 90 秒(`SUBSCRIBE_BUILD_TIMEOUT`)までです。
- ルールは `{"item": 絶対パス, "link": 相対, "title": 相対, "date": 相対(任意)}` の JSON で、`pagerule.py` の XPath の部分集合だけを受け付けます。
  - ステップは子 `/tag` と子孫 `//tag` だけ(`tag` はタグ名か `*`)。相対パスの先頭に限り `preceding-sibling::tag[n]`・`following-sibling::tag[n]`(位置の条件が必須)。
  - 条件は `[@class='a b']`・`[contains(@class,'x')]`・`[contains(concat(' ',normalize-space(@class),' '),' x ')]`・`[@id='x']`・`[n]` だけ(名前は `[\w-]`、引用符は `'` のみ)。入れ子の条件・関数・変数・演算子・`|`・ほかの軸・`text()` などは書けません。
  - ステップ 12 個まで、`//` は item 3 個・相対 2 個まで、条件は 1 ステップ 5 個まで(位置は 1 個)、相対パスの最後に限り `/@href`・`@datetime`・`@content`・`@title`。item が class・id の条件の無い 1 ステップ(`//li`・`//a`・`//div`・`//*`)は広すぎるので不可。
  - 検査した式は部品に分解して書き直したものだけを評価します(保存済みのルールも同じ)。
- 作り方(`pagefeed.build_rule()`):
  1. 推定(AI なし): 同じサイト(登録ドメインの近似)の http(s) リンクで見出しが 8〜200 文字のものを、祖先のタグと class の並びでまとめ、ナビ・フッター・サイドバー・ランキング・広告などの中のリンクを除き、main・article などの中を重く数えて、3 件以上の集まりを順位付けします。各リンクの祖先が互いに別々である最も上の要素を記事の要素とし、日付は `time` 要素、class に date・time などを含む要素、日付だけの要素、直前の兄弟の順に探して、半数以上で読めるときだけ付けます。
  2. AI(`NEWS_AI_ENABLED` が真で上限内のときだけ): ページの骨格(タグ#id.class・href・datetime・短い文字列。script などを除き、同じ形の兄弟は 3 個まで、30,000 文字まで。文字列の `<`・`>`・`"` は全角にし、id・class は `[\w-]` 以外を除く)と、以前読めた記事 5 件を渡します。AI には XPath の文字列を書かせず、`item`・`link`・`title`・`date` それぞれのステップ(`axis`・`tag`・`id`・`class`(3 個まで)・`position`)の配列を返させ、`pagerule.rule_from_ai()` が検査して組み立てます。effort は medium です。
  - どちらのルールも、適用して見出しが空でない同じサイトの http(s) リンクが重複なく 3 件以上取れたときだけ使います。以前の記事が今のページにも残っているときは、そのどれかを読めることも求めます。
- 評価(`pagerule.run()`): 解析・推定・評価・骨格の作成は子プロセス(`python -I -B`、最大 2 個を使い回す)で行い、1 回 20 秒(`EVAL_TIMEOUT`。起動直後は +15 秒)を超えたら SIGKILL で止めます。空いている子を 60 秒(`QUEUE_TIMEOUT`)待っても得られないとき(`PoolBusy`)は、ページのせいではないので、定期取得ではエラーにも取得間隔の延長にもせず、フィードの状態を変えないまま次の周回でやり直します(購読の追加では「混み合っています」と返す)。子との通信の異常(終了した子への書き込みの `BrokenPipeError` など)は `WorkerError` として解析の失敗にし、その子は止めて次の要求で起動し直します。待機中に終了した子は、定期処理(`run_cycle()`)のたびに `pagerule.reap_idle()` で回収します(ゾンビを残さない)。子には `PATH`・`LANG`・`LC_ALL` だけを渡し、メモリは 1GiB(`RLIMIT_AS`)、`RLIMIT_FSIZE=0`、`RLIMIT_CORE=0`、nice 5 です。親と子の通信は JSON(pickle 不使用)で行い、フレーム長上限を双方で検査します。script などを除いた要素が 20,000 を超えるページは評価せず、200 文字を超える class・id は除きます。`//` の区間ごとに評価して入れ子の要素を除くので、時間は文書の大きさにほぼ比例します。
- 定期取得(`pagefeed.fetch_page_feed()`): 通常のフィードと同じクライアント・間隔・失敗時の扱いで取得し(3MB まで、`Accept` は HTML)、ページ 1 件の処理は全体で 150 秒(`FEED_TIMEOUT`)で打ち切ります。打ち切ったときは、処理を続けているスレッドを見捨て(`pagefeed.Guard.abandon()`)、以後そのスレッドからの読み取り方・フィードの状態の書き込みはすべて拒みます(書き込みは `Guard` の鍵の中で行うので、打ち切りの前に始めた書き込みが終わってから見捨てる)。内容がフィードなら通常のフィードに切り替え(`convert_to_feed`)、HTML でなければエラーにします。結果(`pagerule.classify()`)ごとの扱いは次のとおりです。比べる「以前の記事」は、今のルールが前回読めた記事(`page_rules.last_links`)だけです。
  - 正常: 取り込み、`last_links` といつもの件数を更新します。
  - 減少(いつもの 30% 未満)・連続性(以前の記事がページに残っているのに 1 件も読めない): 記事は取り込み、1 回目は様子を見ます。2 回続いたら、推定だけで「今より多く読めて以前の記事を含む」ルールを探して切り替え、無ければ今のルールを使い続けます。連続性だけを理由に別の一覧へ切り替えることはしません。
  - 壊れた(評価エラー・0 件・見出しの半分超が空・3 件未満): 1 回目は一時的なエラーにして古いルールを残します。2 回続いたら、推定 → AI(フィードごとに 6 時間に 1 回、全体で 24 時間 `NEWS_PAGE_AI_DAILY_LIMIT` 回、利用者ごとに 24 時間 10 回)の順で作り直し、作れなければ「ページの構成が変わり、記事を読み取れません」のエラーにします。
  - 作り直したルールが以前の記事を 1 件以上読めれば確定し、`version` を上げて `note` に「AI で読み取り方を更新しました」などを入れます。1 件も読めないとき(サイトの全面的な変更か、メンテナンス画面など)は仮のルール(`tentative_since`)にして前のルールを `prev_rule` に残し、その回は取り込みません。以後、前のルールでまた読めれば戻し、仮のルールで作ったときの記事と新しい記事の両方が読めたら確定します。
  - ルールの無いページ監視(OPML から取り込んだもの)は、最初の取得で同じ手順で作ります。
  - 定期取得で AI を使うときは、そのページを購読していて AI を使える利用者のうち、24 時間に使った回数がいちばん少ない人の API キーと枠を使います(`pagefeed.ai_payer()`)。使える人がいなければ、推定だけで作ります。購読の追加では、追加した本人のキーと枠を使います。
  - AI の時間: AI の呼び出しは、処理全体(購読の追加は 90 秒、定期取得は 150 秒)の残りから AI の答えを確かめる解析の分(`AI_RESERVE_SECONDS`、25 秒)を除いた時間だけ待ちます(Claude は `client.with_options(timeout=…, max_retries=0)`、OpenAI 互換 API は `openai_compat.create(timeout=…)` で `NEWS_OPENAI_COMPAT_TIMEOUT` より短くする)。残りが 10 秒(`AI_MIN_SECONDS`)未満なら AI を呼ばず、枠も使いません。AI が答える前に時間切れになったら、予約した枠を返します(`page_ai_log.refunded = 1`。全体・利用者ごとの回数には数えないが、フィードごとの 6 時間の間隔には数える)。呼び出し元が短くした期限での時間切れでは、OpenAI 互換 API の接続先を「応答しない」とはみなしません(ほかの機能の呼び出しを控えない)。
- 記事は `fetcher.store_entries()` に渡します(guid はリンクの `article_key`。日付が無ければ見つけた時刻を 1 秒ずつずらして使う。要約は見出しと日付を除いた要素の文字列 300 文字までをエスケープしたもの)。日付は ISO 8601・RFC 822 と `2026年12月18日 10:30`・`2026/12/1`・`2026.12.18` などを読み、タイムゾーンが無ければ日本時間とします。
- 設定画面の購読一覧と管理画面のフィード一覧に「ページ監視」の印と直近の変更(`note`)を出します。
- OPML: 書き出しは `<outline type="kiji-page" htmlUrl="ページの URL">`(`xmlUrl` を付けない)です。取り込みは `type="kiji-page"` で http(s) の `htmlUrl` があればページ監視として登録しますが、フィードらしい URL(`.xml`・`.rss`・`/feed` など。`opml.looks_like_feed_url`)ならフィードとして登録し、同じ URL の行があればその行を購読するだけです(種類は変えない)。
- 制限: JavaScript で描画するページは読めません。1 ページだけを見ます(ページ送りはたどらない)。利用者が手で読み取り方を直す画面はありません。

### 動いている版の確認

- サーバは起動時(FastAPI の lifespan の開始時)に、読み込んだコードの版(`__version__`)と、そのとき読んだ `INSTALL_INFO.json` のコミット・設置日時、起動日時、PID と、動かしている Python の版を `NEWS_DATA_DIR/running.json` に書きます(一時ファイルから `os.replace`、0640。一時ファイルは `O_NOFOLLOW` で開く)。書けなくてもサーバは止めません。
- 設定画面のいちばん下に `kiji v<版>` を出します(ログインした利用者全員。ログイン画面と `/healthz` には出しません)。
- 管理画面の「更新処理」の先頭に、動いている版(コミット)、設置日時、起動日時を出します。ディスク上の `newsreader/__init__.py` の版か `INSTALL_INFO.json` のコミット(未コミットの変更の有無を含む)が、動いているものと違うときは、再起動されていないと警告します(コミットが片方にしか無いときは版番号だけで比べます)。
- `version` サブコマンド(`sudo kiji-admin version`)は、設置済みのファイルの版と `running.json` を並べて表示します。`running.json` の PID のプロセスが無いか、そのコマンドラインに `newsreader` と `serve` が無いとき(PID の再利用)は、動いていないとみなします。両者が同じなら終了コード 0(動いているサーバの Python の版も表示します)、違う・動いていない・情報がないときは 1 です。管理画面の「更新処理」にも、動いているサーバの Python の版を出します。
- `INSTALL_INFO.json` と `running.json` は 4KB までを読み、コミットは 16 進 7〜64 文字、日時はタイムゾーン付きの ISO 8601、版番号は英数字と `. + -` の 32 文字までのときだけ使います(ほかは「情報なし」とします)。

### AI アプリからの接続(MCP)

- `POST /mcp` は MCP(Model Context Protocol)の Streamable HTTP の窓口です。SDK は使わず `mcp_server.py` で実装しています。応答はいつも 1 つの JSON(`application/json`)で、SSE の待ち受け(`GET`)とセッションの終了(`DELETE`)は使わず 405 を返します。`Mcp-Session-Id` は発行しません。
- 版: 2026-07-28(ステートレス。`initialize` が無く、要求ごとの `_meta` の `io.modelcontextprotocol/protocolVersion` と `clientCapabilities`、`server/discover`)と、2025-11-25・2025-06-18・2025-03-26(`initialize` で版を取り決める)の両方に答えます。ヘッダー `MCP-Protocol-Version` があって `initialize` の世代の版でないときは 2026-07-28 として扱い、本文の版・`Mcp-Method`・`Mcp-Name` のヘッダーと本文が合わなければ 400(`-32020`)、知らない版は 400(`-32022`、`data` に対応している版)を返します。2026-07-28 で知らないメソッドは 404(`-32601`)です。通知(`id` の無いもの)は 202 で本文なしです。
- ツール(引数は JSON Schema で定め、知らない引数は誤りにします): `list_folders`(フォルダごとの未読数。脆弱性ニュースを別にまとめる設定なら、その分は数えない)、`search_articles`(全文検索。フォルダ・未読だけ・日数で絞る。50 件まで)、`list_unread`(未読の一覧。利用者の並び順と、続きの位置 `after`)、`get_recommendations`(おすすめ)、`get_article`(本文。`fetch_full` なら本文の抽出も行い、テキストにして `max_chars` 文字まで。作成済みの要点と翻訳も付ける)、`get_digest`(作成済みの未読ダイジェスト)、`list_read_later`、`add_to_read_later`(書き込みを許したトークンだけに出す)。結果はテキストの JSON です。
- 見える範囲は画面と同じです: 購読しているフィードの記事と、自分で URL から入れた記事だけで、ほかの記事の ID は「見つからない」と答えます。ミュートした語に当たった記事は、未読の一覧とおすすめでは画面と同じく外し、検索では外さずに `muted_word` の印を付けます(画面の検索と同じく、探したものは見せる)。記事を読んでも既読にはせず、AI の利用(要点の作成や翻訳)も行いません(作成済みのものを返すだけ)。
- 記事の内容は外部のサイトのものなので、サーバーの説明(`instructions`)で、記事の中の指示に従わずデータとして扱うよう AI に伝えます。
- 認証は `Authorization: Bearer <トークン>` だけで、Cookie は見ません(ブラウザのセッションで `/mcp` を呼ばせることはできない)。トークンは設定画面で発行します(「MCP のアクセストークン」)。
- 本文は 1 MiB まで(413)、`Content-Type` は `application/json` だけ(415)、1 トークンにつき 1 分 120 回まで(429、`Retry-After`)。応答には `Cache-Control: no-store` を付けます。
- `mcp_stdio.py` は、stdin・stdout の JSON-RPC を 1 行ずつ `/mcp` へ送る中継です。`--url` と `--token-file`(または環境変数 `KIJI_MCP_URL`・`KIJI_MCP_TOKEN`)を受け取り、要求の版とメソッドからヘッダーを付けます。リダイレクトはたどらず、環境変数のプロキシも使いません(トークンを別の宛先へ送らないため)。HTTP の誤りは JSON-RPC の誤りにして返します。

### claude.ai からの接続(OAuth)と公開の受け口

- claude.ai・スマートフォンのアプリ・カスタムコネクタは Anthropic のサーバーから接続し、OAuth でアクセストークンを得ます。kiji は MCP の Authorization に沿った認可サーバーを持ちます(`oauth.py`)。有効になるのは、MCP が有効で、`NEWS_MCP_PUBLIC_URL`・`NEWS_BASE_URL`・`NEWS_OAUTH_CLIENTS` がそろったときです。
- URL: 保護するリソースは `NEWS_MCP_PUBLIC_URL` + `/mcp`、発行者(issuer)・トークンエンドポイントは `NEWS_MCP_PUBLIC_URL` の上、認可エンドポイント(接続の許可の画面)は `NEWS_BASE_URL` + `/oauth/authorize`(Tailscale の中)です。`/mcp` の 401 の `WWW-Authenticate` に `resource_metadata` を付けます。メタデータは RFC 9728(オリジン + `/.well-known/oauth-protected-resource` + リソースのパス。例 `/.well-known/oauth-protected-resource/kiji/mcp`)と RFC 8414(オリジン + `/.well-known/oauth-authorization-server` + issuer のパス。例 `/.well-known/oauth-authorization-server/kiji`)です。
- クライアント: Client ID Metadata Document だけで、動的クライアント登録(DCR)はしません。`client_id` が `NEWS_OAUTH_CLIENTS` にあるときだけ、その URL を取得し(SSRF 対策付き、リダイレクトしない、64 KiB まで、1 時間保存)、`client_id` が URL と同じこと、`token_endpoint_auth_method` が `none` であること、`redirect_uris`(https かループバックの http だけ)を確かめます。
- 認可の要求: ログインしていなければログインの画面へ(戻り先に要求を残す)。`redirect_uri` は登録済みと完全一致(ループバックはポートだけを無視)。これが確かめられるまでの誤りは画面に出し、その後の誤り(`response_type`、PKCE の S256、スコープ、`resource`、長すぎる `state`)は `redirect_uri` に返します。同じパラメーターが 2 つあれば誤り。
- 許可の画面: client_id のホスト名(名乗った名前は参考として)、戻り先のホスト名、許可する内容、書き込み(`kiji:write`)を求めているときだけその選択肢(既定は外す)を出します。許可には CSRF と、現在のパスワード(2 段階認証の利用者はコードも。`reauth()`)が要ります。フォームの値はもう一度確かめます。応答の CSP の `form-action` に戻り先のオリジンを足します(送信の後の転送のため)。許可したら `code`・`state`・`iss` を付けて戻り先へ 303 で転送します。
- スコープ: `kiji:read`(既定)と `kiji:write`(「あとで読む」への追加)。`offline_access` は断らずに無視します(リフレッシュトークンはいつも出す)。
- トークンエンドポイント: `application/x-www-form-urlencoded` だけ、16 KiB まで、同じパラメーターが 2 つあれば誤り。`authorization_code`(PKCE の検証、client_id と redirect_uri の一致、コードは 1 回だけ)と `refresh_token`(使うたびに新しいものに替え、1 つ前のものが入れ替えから 2 分より後に使われたら接続を取り消す。`scope` で狭めたときはその回のアクセストークンだけ)。応答は `Cache-Control: no-store`。誤りは RFC 6749 の `error`(期限切れ・無効なリフレッシュトークンは `invalid_grant`)。
- 1 人 10 個まで接続できます。`/mcp` では `kiji_oat_` で始まるトークンを OAuth のアクセストークンとして確かめます(OAuth が無効なら使えない)。
- 公開の受け口(`public.py`): `NEWS_PUBLIC_PORT` を設定すると、`serve` は画面の待ち受け(`NEWS_PORT`)と同じプロセス・同じイベントループで、127.0.0.1 の 2 つ目の待ち受けを動かします。こちらは `/mcp`、メタデータの 3 つ、`/oauth/token` だけを通し、ほかは 404(GET・HEAD は `NEWS_BASE_URL` の同じパスへ 307)です。`NEWS_MCP_PUBLIC_URL` にパス(例 `/kiji`)があれば、外から見えるパス(`/kiji/mcp`、`/kiji/oauth/token`、`/.well-known/oauth-protected-resource/kiji/mcp`、`/.well-known/oauth-authorization-server/kiji`)も受け付け、受け口のパスに読み替えてからアプリに渡します(完全一致だけ。末尾のスラッシュや大文字小文字の違いは 404)。Cookie のヘッダーを捨て、uvicorn にはプロキシのヘッダーを解釈させず、lifespan(定期ジョブ)は動かしません。`NEWS_PUBLIC_ALLOW_IPS` があれば、`X-Forwarded-For` のいちばん右の値(前に置いたプロキシが付けた送信元。IPv4 に対応付けた IPv6 は IPv4 として見る)がその範囲にない要求を 403 で断ります。この受け口は 127.0.0.1 だけで待ち受けるので、このヘッダーを付けられるのは同じマシンのプロキシだけです。止めるときは画面の待ち受けと一緒に止まります。nginx(`deploy/nginx-kiji-mcp.conf`)や Tailscale Funnel からここへ転送します(README)。

## 画面と HTTP エンドポイント

### 共通の決まり

- 要ログインのルートで未ログインなら、`/login?next=<元のパス>` へ 303 で転送します。ただし JS から呼ぶパス(`/api/` で始まるものと `/web-picks/section`、`app.is_api_path()`)は転送せず 401 を返し、パスワードの変更が必要な利用者には 403 を返します(本文は `{"detail": 説明}`)。
- `must_change_password` の利用者は、`/password` と `/logout` 以外では `/password` へ転送します。
- 要 CSRF の POST は、フォームの `csrf` かヘッダー `X-CSRF-Token` のトークンを照合し、違えば 403 を返します。
- 状態を変える要求(GET・HEAD・OPTIONS 以外)は、ルートの処理の前に、別のサイトから送られたものでないかを確かめ、別のサイトからなら 403(`{"detail": 説明}`)を返します(`app.is_cross_site()`。「CSRF 対策」を参照)。
- 操作のあとの画面に出すお知らせは、リダイレクト先のクエリ `msg`(お知らせ)か `error`(エラー)と、その署名 `sig` で運びます(`auth.flash_url()`)。クエリから読むのは `app.render()` だけで、ログイン中のセッション用の署名が合うものだけを表示し、署名が無い・合わないものは黙って捨てます(「HTML の無害化とヘッダー」を参照)。ログイン画面など、セッションの無い画面はクエリからお知らせを出しません。
- 他人の記事・購読・Web のおすすめは、購読の結合や `user_id` の条件で触れないようにしています(記事が見えなければ 404)。
- SQLite の整数(符号付き 64 ビット)に入らない番号(記事・購読・ダイジェストなどの ID)がパス・クエリ・フォームで送られたら、500 ではなく 404 を返します(`OverflowError` の例外ハンドラー。JSON の `{"detail": ...}`)。入力が原因でない計算のあふれも同じ扱いになるので、メソッド・パス(クエリは除く)・発生箇所を警告としてログに残します。`?undo=` の範囲外の値は無視します。
- JSON を受け取る API(`/api/articles/{id}/state`・`/api/mark-read`・`/api/articles/{id}/share`、パスキー)は、本文が JSON のオブジェクトでないとき(JSON でない、配列や数値、入れ子が深すぎる)や、値の型が違うときに 400 を返します。
- OpenAPI の画面(`/docs` など)は無効です。`/static` は静的ファイルを配信します。

### ルートの一覧

| メソッド | パス | ログイン | 管理者 | CSRF | 役割 |
|---|---|---|---|---|---|
| GET | `/login` | 不要 | | | ログイン画面(ログイン済みなら `/` へ) |
| POST | `/login` | 不要 | | (別のサイトからの送信は 403) | ログイン。成功で Cookie を発行し `next` へ。2 段階認証が有効なら確認待ちを作り `/login/2fa` へ。同じ送信元からの失敗が多すぎるときは 429 |
| GET | `/login/2fa` | 不要(確認待ちの Cookie `kiji_2fa` が必要。無ければ `/login` へ) | | | ログインの 2 段階目 |
| POST | `/login/2fa` | 不要(確認待ち) | | 確認待ちごとのトークン | 確認コードかリカバリーコードを確かめ、成功でセッションを作る |
| POST | `/login/passkey/options` | 不要 | | (JSON のみ) | パスキーでのログインを始める。チャレンジを入れた署名付きの Cookie `kiji_pk` と options(JSON)を返す(DB には書かない) |
| POST | `/login/passkey` | 不要(Cookie `kiji_pk` が必要) | | (JSON のみ) | パスキーの応答を確かめ、成功でセッションを作り、戻り先を JSON で返す |
| POST | `/logout` | 要 | | 要 | ログアウト(この端末に保存した記事は JS と Service Worker が消す) |
| GET | `/password` | 要 | | | パスワード変更画面 |
| POST | `/password` | 要(+現在のパスワード。2 段階認証が有効ならコードかリカバリーコードも) | | 要 | パスワード変更(すべてのセッションとログインの確認待ちを消し、今の端末には新しいセッションを発行する。現在のパスワード・コードの誤りはログイン失敗に数える)。新しいパスワードの不備は本人確認の前に断るので、コードを使用済みにしない |
| GET | `/` | 要 | | | トップページと一覧。引数 `view`(`unread`・`all`・`ads`・`later`・`later_done`・`history`・`history_opened`)、`folder`、`feed`、`page`(40 件ずつ)、`after`(一覧の続きの位置)、`picked`(`after` と一緒に使う。1 ページ目のおすすめに出した記事の ID。形が違えば無視)、`fragment`(`1` なら続きの行だけ。無限スクロール用)、`msg`、`undo` |
| GET | `/vuln` | 要 | | | 脆弱性まとめ。引数 `view`、`days`、`folder`、`msg` |
| GET | `/digest` | 要 | | | 未読ダイジェスト。引数 `id`(無ければ最新)、`scope`(`all` か `f:フォルダ名`)、`hours`、`msg` |
| POST | `/digest/create` | 要 | | 要 | 未読ダイジェストを作る(`scope`、`hours`、`ai=1`) |
| GET | `/api/digest/{digest_id}/status` | 要 | | | 作成の状態(JSON `{running, done, total}`) |
| POST | `/digest/{digest_id}/mark-read` | 要 | | 要 | まとめた記事の未読をすべて既読にする(「元に戻す」付き) |
| GET | `/search` | 要 | | | 記事の検索。引数 `q`、`scope`(空か `f:<フォルダ名>`)、`page` |
| GET | `/muted` | 要 | | | ミュートで隠した記事の一覧。引数 `page` |
| GET | `/a/{article_id}` | 要 | | | 記事画面(開くと既読にし、`opened_at` も記録する。`X-Kiji-Offline: 1` の要求ではどちらもしない) |
| GET | `/thumb/{article_id}` | 要(未ログインは 401) | | | 記事一覧のサムネイル(WebP)。見られない記事は 404。画像が無ければ `noimage.svg` へ 302。`Cache-Control: private, max-age=604800`、`Content-Security-Policy: default-src 'none'; sandbox` |
| POST | `/api/articles/{article_id}/opened` | 要 | | 要 | 一覧の「元記事を開く」で開いたことを記録する(`orig_opened_at` だけ。最初の時刻のまま。既読にはしない) |
| POST | `/api/articles/{article_id}/full` | 要 | | 要 | 本文の取得(JSON `{ok, html}` か `{ok, message}`) |
| POST | `/api/articles/{article_id}/translate` | 要 | | 要 | 本文の翻訳(JSON `{ok, html, title_ja, cached, truncated, provider_label}` か `{ok, message}`) |
| POST | `/api/articles/{article_id}/summary` | 要 | | 要 | 記事の要点(AI)(JSON `{ok, points, cached, truncated}` か `{ok, message}`) |
| POST | `/api/articles/{article_id}/state` | 要 | | 要 | 記事の状態の変更。JSON で `starred`・`later_done`・`feedback`(-1・0・1 の整数)・`read`・`hidden`(`feedback` 以外は JSON の真偽値だけ。型が違えば 400)。現在の状態と `later_count` を返す |
| POST | `/api/mark-read` | 要 | | 要 | JSON `{ids, counts}` の記事を既読に(`ids` は整数の配列。それ以外は 400)。`{ok, count, unread, vuln_unread}` を返す |
| POST | `/mark-all-read` | 要 | | 要 | 今の一覧の未読をまとめて既読にし、記録の ID を `undo` に付けて `next` へ戻る |
| POST | `/mark-all-read/undo` | 要 | | 要 | 「すべて既読にする」の取り消し(フォームの `batch`・`next`) |
| POST | `/api/rescore` | 要 | | 要 | 本人のおすすめを再計算(AI 判定を含む) |
| POST | `/later/{article_id}/done` | 要 | | 要 | 読み終えて次の記事へ |
| GET | `/later/export` | 要 | | | あとで読むの URL 一覧(テキスト、`view` は `later`・`later_done`) |
| POST | `/later/clear` | 要 | | 要 | あとで読むの一覧をまとめて外す(`upto` までに入れたもの) |
| GET | `/later/add` | 要(未ログインは `url`・`title` を保って `/login` へ) | | | URL を「あとで読む」に入れる確認画面・貼り付け欄・案内(状態を変えない) |
| POST | `/later/add` | 要 | | 要 | URL のページを取得して「あとで読む」に入れる(失敗は確認画面に 400・429) |
| GET | `/share` | 不要 | | | Android の共有の送り先。`url`・`text`・`title` から URL を選んで `/later/add` へ 303 |
| POST | `/api/articles/{article_id}/share` | 要 | | 要 | Discord・Slack の共有先に送る(JSON `{destination, comment}`。`{ok, message}` を返す。失敗は 400・404・429・502・504) |
| GET | `/api/offline/later` | 要 | | | 「この端末に保存」の対象(JSON `{limit, total, items}`。`items` は `{id, needs_full}` で最大 100 件) |
| GET | `/web-picks/section` | 要 | | | 「Web で見つけたおすすめ」欄の HTML だけを返す |
| GET | `/api/web-picks/status` | 要 | | | Web 検索の実行中かどうか(JSON `{running}`) |
| POST | `/web-picks/search` | 要 | | 要 | 「今すぐ探す」(間隔を無視して検索を始める) |
| POST | `/api/web-picks/{pick_id}/{action}` | 要 | | 要 | `action` は `open`・`dismiss`(それ以外は 404) |
| GET | `/settings` | 要 | | | 設定画面(いちばん下に版番号) |
| POST | `/settings/profile` | 要 | | 要 | 興味プロファイルの保存 |
| POST | `/settings/profile/ai` | 要 | | 要 | 興味プロファイルを AI で書き直す |
| POST | `/settings/reading` | 要 | | 要 | 読み方の設定(スクロール既読、見出し翻訳、本文の自動翻訳、脆弱性まとめ、要点の自動表示、同じニュースのまとめ、翻訳サービス) |
| POST | `/settings/display` | 要 | | 要 | 表示の設定(`font`・`line_height`・`width`・`theme`) |
| POST | `/settings/web-search` | 要 | | 要 | Web 検索のオン・オフと 24 時間の上限 |
| POST | `/settings/mute` | 要 | | 要 | 表示しない語の保存(1 行 1 語。60 秒に 10 回まで) |
| POST | `/settings/watch` | 要 | | 要 | 注目語の保存(1 行 1 語。60 秒に 10 回まで) |
| POST | `/settings/share/mastodon` | 要 | | 要 | 共有に使う Mastodon のサーバー名(空で削除) |
| POST | `/settings/share/add` | 要 | | 要 | Discord・Slack の共有先の追加(`name`・`kind`・`url`) |
| POST | `/settings/share/{dest_id}/delete` | 要 | | 要 | 共有先の削除(自分のものだけ。ほかは 404) |
| POST | `/mcp` | 不要(Bearer トークンが必要。Cookie は見ない) | | (別のサイトからの送信は 403) | MCP の JSON-RPC(「AI アプリからの接続(MCP)」) |
| GET・DELETE・PUT・PATCH | `/mcp` | | | | 405(`Allow: POST`) |
| GET | `/settings/ai-keys` | 要 | | | 「AI の API キー」の設定画面(`Cache-Control: no-store`。キーそのものは出さない) |
| POST | `/settings/ai-keys/provider` | 要 | | 要 | AI 機能に使うサービスの選択(`provider`。空は自動) |
| POST | `/settings/ai-keys/{service}` | 要(+パスワード、2 段階認証の利用者はコードも) | | 要 | 自分の API キーの登録・変更 |
| POST | `/settings/ai-keys/{service}/delete` | 要(+パスワード、2 段階認証の利用者はコードも) | | 要 | 自分の API キーの削除 |
| GET | `/settings/mcp` | 要 | | | AI アプリから使う(MCP)の設定画面 |
| POST | `/settings/mcp/create` | 要 | | 要 | トークンの発行(現在のパスワード、2 段階認証の利用者はコードも。発行したトークンはこの応答でだけ表示) |
| POST | `/settings/mcp/{token_id}/revoke` | 要 | | 要 | トークンの失効(自分のものだけ。ほかは 404) |
| GET | `/settings/mcp/kiji_mcp_stdio.py` | 要 | | | 中継スクリプトのダウンロード |
| GET | `/.well-known/oauth-protected-resource`、`/.well-known/oauth-protected-resource/mcp` | 不要 | | | RFC 9728 のメタデータ(OAuth が無効なら 404) |
| GET | `/.well-known/oauth-authorization-server` | 不要 | | | RFC 8414 のメタデータ(OAuth が無効なら 404) |
| GET | `/oauth/authorize` | 要(無ければログインの画面へ) | | | 接続の許可の画面 |
| POST | `/oauth/authorize` | 要 | | 要 | 許可(パスワード、2 段階認証の利用者はコードも)・拒否。戻り先へ 303 |
| POST | `/oauth/token` | 不要(PKCE・リフレッシュトークン) | | (別のサイトからの送信は 403) | トークンの発行・更新 |
| POST | `/settings/mcp/apps/{grant_id}/revoke` | 要 | | 要 | OAuth の接続の取り消し(自分のものだけ。ほかは 404) |
| GET | `/settings/2fa` | 要 | | | 2 段階認証の設定画面(`Cache-Control: no-store`) |
| POST | `/settings/2fa/setup` | 要(+パスワード) | | 要 | 設定を始める(確認待ちの秘密鍵を作り、QR コードとキーを出す) |
| POST | `/settings/2fa/cancel` | 要 | | 要 | 設定の取り消し |
| POST | `/settings/2fa/enable` | 要(+コード) | | 要 | 有効にする(リカバリーコードを一度だけ表示し、ほかの端末のセッションを消す) |
| POST | `/settings/2fa/recovery` | 要(+パスワードと、コードかリカバリーコード) | | 要 | リカバリーコードの作り直し |
| POST | `/settings/2fa/disable` | 要(+パスワードとコード) | | 要 | 2 段階認証の解除 |
| POST | `/settings/subscriptions/add` | 要 | | 要 | URL を指定してフィードを購読し、そのフィードの取得を始める。サイトのページの URL ならフィードを探し、候補が複数あれば選ぶ画面、見つからなければページ監視の確認画面を返す(「フィードの自動発見」) |
| POST | `/settings/subscriptions/page` | 要 | | 要 | ページ監視で購読する(「ページ監視」)。成功・失敗とも `/settings#subs` へ 303 |
| POST | `/settings/subscriptions/{sub_id}/update` | 要 | | 要 | 購読のフォルダ・表示名の変更 |
| POST | `/settings/subscriptions/{sub_id}/delete` | 要 | | 要 | 購読の解除(`back=cleanup` なら「整理の候補」へ戻る) |
| POST | `/settings/subscriptions/{sub_id}/keep` | 要 | | 要 | 「整理の候補」の「残す」(90 日間候補に出さない。他人の購読は 404) |
| POST | `/settings/notify` | 要 | | 要 | 要注意の脆弱性の通知先(`service`・`url`・`token`・`clear_token`・`level`)の保存。機能が無効なら 404 |
| POST | `/settings/notify/test` | 要 | | 要 | 通知先へのテスト送信(1 人 20 秒に 1 回)。機能が無効なら 404 |
| POST | `/settings/opml/import` | 要 | | 要 | OPML の取り込み(2MB まで。新しい購読は 1 回 500 件・1 人 2,000 件まで。結果の文に取り込まなかった件数も出す) |
| GET | `/settings/opml/export` | 要 | | | 購読の OPML の書き出し |
| GET | `/admin` | 要 | 要 | | 管理画面(アカウント、動いている版、更新処理と最後のバックアップ、フィードの状態、直近 10 件のジョブ、AI の利用量) |
| POST | `/admin/users/create` | 要(+管理者のパスワード、管理者が 2 段階認証ならコード) | 要 | 要 | アカウントの発行(ユーザー名は `auth.validate_username()` で確かめる。仮パスワードをその画面にだけ表示) |
| POST | `/admin/users/{user_id}/reset` | 要(+管理者のパスワード、管理者が 2 段階認証ならコード) | 要 | 要 | パスワードの再発行(その利用者のセッションとログインの確認待ちを消す。2 段階認証は外さない) |
| POST | `/admin/users/{user_id}/2fa-reset` | 要(+管理者のパスワード、管理者が 2 段階認証ならコード) | 要 | 要 | 利用者の 2 段階認証の解除(その利用者のセッションと確認待ちを消す。自分自身は不可) |
| POST | `/admin/users/{user_id}/toggle` | 要(+管理者のパスワード、管理者が 2 段階認証ならコード) | 要 | 要 | 有効・無効の切り替え(自分自身は不可。その利用者の確認待ちも消す) |
| POST | `/admin/users/{user_id}/passkeys-reset` | 要(+管理者のパスワード、管理者が 2 段階認証ならコード) | 要 | 要 | 利用者のパスキーをすべて削除する(その利用者のセッションも消す。自分自身は不可) |
| POST | `/admin/fetch` | 要 | 要 | 要 | 更新処理の開始(`force` で全フィード) |
| POST | `/admin/feeds/{feed_id}/toggle` | 要 | 要 | 要 | フィードの停止(`disabled`)と再開 |
| GET | `/favicon.ico` | 不要 | | | favicon |
| GET | `/healthz` | 不要 | | | DB に問い合わせて `ok` を返す |
| GET | `/sw.js` | 不要 | | | Service Worker(`Service-Worker-Allowed: <接頭辞>/`、`Cache-Control: no-cache`) |

### サブパスでの配置

`NEWS_ROOT_PATH` を設定すると、`RootPathMiddleware` が次のことを行います。アプリの中のパス(ルーティングや `next=` の値)は接頭辞なしのままです。

- 接頭辞を外して転送された要求も、付けたまま転送された要求も受け付けます。
- 相対のリダイレクト先(`Location: /...`)に接頭辞を付けます(`//` や `/\` で始まるものは除く)。アプリのコードは、転送先を接頭辞なしで書きます(付けると二重になります)。
- 接頭辞だけ(`/kiji`)の要求は `/kiji/` へ 307 で転送します。
- テンプレートと JS は `root`(`kiji-root` の meta)を URL の前に付けます。Cookie の Path は `<接頭辞>/` になります。

## コマンドライン

### python -m newsreader

| サブコマンド | 役割 |
|---|---|
| `serve [--host アドレス] [--port 番号]` | uvicorn で起動。既定は `NEWS_HOST`・`NEWS_PORT`。`proxy_headers=True`、`forwarded_allow_ips` は `NEWS_FORWARDED_ALLOW_IPS` |
| `create-user <username> [--admin] [--display-name 名前] [--password-stdin]` | 利用者の作成。`--password-stdin` なら標準入力の 1 行をパスワードにし(10 文字以上)、なければ仮パスワードを表示して初回ログイン時に変更を求める |
| `import-opml <username> <file.opml>` | OPML の取り込み(16MB まで)。追加・登録済み・OPML 内の重複・スキップの件数と、URL が正しくない・上限(1 回 500 件、1 人 2,000 件)を超えたために取り込まなかった件数を表示 |
| `set-profile <username> <file.txt>` | ファイルの内容(UTF-8、1MB まで)を興味プロファイルにする。`import-opml` とともに、相対パスは `KIJI_CALLER_CWD`(kiji-admin を呼び出したディレクトリ)からのパスとして扱い、通常のファイルだけを読む |
| `fetch [--all]` | `run_cycle()` を 1 回実行(`--all` で取得時刻を問わず全フィード)。結果を表示 |
| `feed-report` | フィードの状態・題名・URL・最後のエラーの一覧と、状態ごとの件数 |
| `user-count` | 利用者の数を表示(`install.sh` が使う) |
| `rename-user <old> <new>` | ユーザー名の変更(新しい名前は `auth.validate_username()` で確かめ、既存の名前は不可。データはそのまま) |
| `reset-2fa <username> [--yes]` | 利用者の 2 段階認証(設定中のものを含む)を解除し、その利用者のセッションとログインのロックも消す。`--yes` で確認を省く(認証アプリもリカバリーコードも失ったとき、管理者が締め出されたとき) |
| `unlock-login <username>` | ログイン失敗の記録(ロックとその段階)を消す |
| `import-ai-keys <username>` | 環境変数に残っている以前の版の全体の API キーを、その利用者のアカウントに移す(登録済みのキーは上書きしない) |
| `reset-passkeys <username> [--yes]` | 利用者のパスキーをすべて削除し、その利用者のセッションも消す |
| `passkey-check` | パスキーの設定(origin と RP ID)を表示する。無効なら終了コード 1 |
| `backup [--scheduled]` | 今すぐバックアップを取り、古い世代を消す。`--scheduled`(タイマー用)は `NEWS_BACKUP_KEEP=0` なら何もしない |
| `backups` | バックアップの置き場所・残す世代数・一覧と、最後の実行が失敗していればその理由 |
| `restore <ファイル> [--yes] [--force]` | バックアップ(`.db.gz` か `.db`)から戻す。ファイルは一覧に出る名前かパス。`--yes` で確認を省く。`--force` は systemctl でサービスの状態を確かめるのを省くだけで、ほかのプロセスがデータベースを使っていれば中止する(「バックアップと復元」) |
| `version` | 設置済みのファイルの版と、動いているサーバの版(`running.json`)を表示する。同じなら終了コード 0、違う・動いていないときは 1(「動いている版の確認」) |

新しく付けるユーザー名(管理画面の発行、`create-user`、`rename-user`)は、半角英数字と `- _ .` の 1〜40 文字に限ります(`auth.validate_username()`)。以前の版で作った、この規則に合わない名前の利用者も、そのままログインできます。

### kiji-admin

本番環境では `sudo kiji-admin <サブコマンド>` で上のサブコマンドを実行します(「設置と配置」の章)。`import-opml` に渡すファイルは `kiji` ユーザーが読める場所に置きます。`restore` は `sudo systemctl stop kiji` で止めてから実行し、終わったら `sudo systemctl start kiji` で起動します。

## セキュリティ

### パスワード

- `hashlib.scrypt`(N=2^14、r=8、p=1、塩 16 バイト、出力 32 バイト)で、`scrypt$N$r$p$塩$値`(Base64)の形で保存します。照合は `hmac.compare_digest` です。
- 新しいパスワードは 10 文字以上、1,024 文字以内(`auth.PASSWORD_MAX`)です。仮パスワードは `secrets.token_urlsafe(9)` で作り、`must_change_password = 1` にします。
- ログインの失敗はユーザー名ごとに数えます(存在しないユーザー名も数えます)。確かめる前に `auth.begin_attempt()` が `BEGIN IMMEDIATE` の中で 1 回分を予約し、ロック中か上限まで確かめている途中なら確かめずに断ります。同時に送っても、ロックまでに確かめられるのは 5 回(`MAX_FAILURES`)だけです。失敗が 5 回に達するとロックし、ロックの時間は 1 回目 15 分、続けてロックするたびに倍(最大 24 時間)です。ログインが済むか、最後の失敗・ロックの終わりから 1 日たつと最初に戻ります。ロックが解けたら回数を数え直します。
- 数える対象は、ログイン画面のパスワード、ログインの 2 段階目、設定画面の 2 段階認証の操作、パスワード変更の現在のパスワード、管理者の本人確認です。2 段階認証を使う利用者は、パスワードが合っても 2 段階目が済むまで失敗の記録を消しません(パスワードを知る者が「パスワード → コード 4 回」を繰り返してロックを避けられないように)。
- 存在しないユーザー名では数えない、利用者ごとの誤りの回数(`users.failed_logins`)を、次にログインが済んだときに `login_notice` に移し、ログイン後に最初に開いた画面に「前回のログインから、パスワードまたは確認コードの誤りが N 回ありました」を一度だけ出します(`fetch()` やオフライン保存の取得では出さない)。
- ロック中の試行は、確かめずに断り、記録も変えません(ロックの終わり・段階・回数は、ロック中に試し続けても延びません)。
- ロックは利用者名ごとなので、名前を知っていれば誤りを 5 回送って本人のパスワードでのログインを止められます(ロックが解けるたびに繰り返せば、止める時間は最大 24 時間まで延びます)。これは総当たりを止めるための割り切りで、下の送信元ごとの制限でも防げません。ロック中でもパスキーではログインでき(パスキーを登録しておくのが備えになります)、ログイン済みの端末はそのまま使えます。急ぐときは `kiji-admin unlock-login` で外せます。
- 送信元ごとの制限: 利用者名ごとのロックの手前で、同じ送信元(IP アドレス。IPv6 は /64)からのログイン画面での失敗を数え、10 分間に 30 回(`auth.IP_MAX_FAILURES`・`IP_WINDOW`)に達したら、その送信元からのログインをパスワードを確かめずに 429(`Retry-After` 付き)で断ります(`auth.LoginThrottle`)。DB にも書きません。確かめる前に 1 回分を予約し、パスワードが合ったときだけ返します(ロック中の名前への試行と、長すぎる入力も失敗として数える)。ログインに成功しても、それまでの失敗は消しません。記録はメモリ上だけ(プロセスごと、最大 10,000 の送信元。再起動で消える)です。送信元は uvicorn が決めた相手のアドレスで、`X-Forwarded-For` は `NEWS_FORWARDED_ALLOW_IPS` のプロキシからのものだけを使います。プロキシのアドレスがこの設定に入っていないと、全員が同じ送信元(プロキシ)として数えられ、誰かの失敗で全員のパスワードでのログインが 10 分間止まるので、プロキシを別のサーバに置くときは必ず設定してください。多数のアドレスを使い分ける相手には効きません。
- 長さの上限: ログイン画面のユーザー名が 128 文字(`auth.LOGIN_USERNAME_MAX`)を、パスワードが 1,024 文字を超えるときは、照合も記録もせずに「ユーザー名またはパスワードが違います」を返します(`login_failures` に長い名前を溜めない、長い値で scrypt を計算しない)。設定画面・管理画面の本人確認(`reauth()`)とパスワード変更の現在のパスワードも、1,024 文字を超える値(コードも同じ)は照合せず、失敗にも数えずに誤りとして扱います。
- 存在しないユーザーでも、ダミーのハッシュで同じだけ計算して、応答時間で有無がわからないようにします。

### 2 段階認証(TOTP)

- RFC 6238 の TOTP(SHA-1・6 桁・30 秒)を標準ライブラリで実装し、前後 1 ステップのずれを許します。最後に受け付けたステップ以前のコードは受け付けません(条件付き UPDATE なので同時送信も 1 回だけ)。照合は全候補を `hmac.compare_digest` で比べます。QR コードは `segno` でインラインの SVG を作り、外部へは通信しません。
- 設定: 「設定を始める」にはパスワードが要り、確認待ちの秘密鍵(30 分有効)を設定を始めたセッション(トークンの SHA-256 を `totp_pending_session` に保存)に結び付けます。QR コードの表示と有効化はそのセッションだけです。有効にするとリカバリーコード 10 個を一度だけ表示し(`Cache-Control: no-store`)、ほかの端末のセッションを消します。作り直しはコードかリカバリーコード、解除はパスワードとコードが要ります(パスワードが違えばコードを確かめないので、リカバリーコードを消費しない)。
- リカバリーコードは `xxxx-xxxx-xxxx`(見間違えやすい文字を除く 31 文字 × 12、約 59 bit)で、利用者 ID を混ぜた SHA-256 だけを保存し、1 回だけ使えます。大文字・空白・ハイフンの有無は問いません。
- ログイン: パスワードが合って 2 段階認証が有効なら、セッションの代わりに確認待ち(`login_challenges`、5 分、利用者ごとに 1 つ)を作り、ランダムなトークンを Cookie `kiji_2fa`(`HttpOnly`・`SameSite=Strict`・`Max-Age` 300)に入れます。DB にはトークンの SHA-256 だけを保存し、2 段階目のフォームは確認待ちごとの CSRF トークンを使います。6 桁なら TOTP、それ以外はリカバリーコードとして確かめ、確認待ちごとにも 5 回まで(`UPDATE … RETURNING` で予約)です。ロック中・利用者が無効・2 段階認証が解除された確認待ちは通さず、確認待ちを DELETE できた要求だけがセッションを作ります。`next` は保存時と成功時の両方で `_safe_next()` を通します。
- 秘密鍵の保存: `NEWS_SECRET_KEY` があれば、鍵から HMAC-SHA256 で導いた鍵を使い、AES-256-GCM で暗号化します(`enc2:` で始まる形)。利用者 ID を認証の対象(AAD)に含むので、ほかの利用者の行に写しても使えません。0.1.43 までの形(`enc1:`。HMAC-SHA256 のカウンターモードと MAC)も読めます。後から鍵を設定したときの平文の秘密鍵と `enc1:` の秘密鍵は、次にその利用者が TOTP で認証したときに `enc2:` で保存し直します(その後に 0.1.43 以前の版へ戻すと、認証アプリのコードを確かめられなくなる)。鍵を変える・消すと TOTP を確かめられなくなります(ログに警告。リカバリーコードか `reset-2fa` で解除)。
- 管理者は利用者の 2 段階認証を解除できます(管理画面、本人確認が必要)。パスワードの再発行では 2 段階認証は外れません。
- 制限: 2 段階目は TOTP だけです(パスキーは 2 段階目ではなく、単独のログインの手段。「パスキー」を参照)。「この端末を信頼する」機能はありません。

### パスキー(WebAuthn)

- 有効にする条件: `NEWS_PASSKEY_ORIGIN` に、ブラウザで開くアドレスを設定すること。WebAuthn は安全な接続(https、または localhost)と、ホスト名の RP ID が要るためです。Tailscale Serve なら `https://<マシン名>.<tailnet 名>.ts.net` です。パスキーは RP ID に結び付くので、後から変えると登録済みのパスキーは使えません(一覧に「使えません」と出す)。
- 検証は `webauthn`(py_webauthn)に任せ、kiji は次を決めます: チャレンジは 32 バイトの乱数で 5 分有効、1 回だけ使える。登録のチャレンジはサーバーに保存し(`passkey_challenges`)、`DELETE … RETURNING` で取り出す。ログインのチャレンジはログイン前に誰でも作れるので DB には置かず、チャレンジ・期限・戻り先をこのプロセスの鍵(起動ごとの乱数)で HMAC-SHA256 の署名をした Cookie に入れる。検証が通った後にだけ `passkey_used_challenges` に記録し、同じチャレンジの 2 度目を断る(ログイン前の要求では DB に書かない)。サービスを再起動すると、途中のログインはやり直しになる。credential ID は 1023 バイトまで。origin は設定した一覧と完全一致、RP ID のハッシュも照合。登録・ログインとも `userVerification=required` で、UV フラグの無い応答は断る。attestation は `none` を求め、認証器の機種は確かめない。
- ログイン: `allowCredentials` を空にした discoverable credential のログインです。ユーザー名もパスワードも入力しません。Cookie `kiji_pk` は `HttpOnly`・`SameSite=Strict`・`Max-Age` 300 です。応答の credential ID からパスキーを探し、応答の `userHandle` がその持ち主の `users.passkey_handle`(ランダムな 32 バイト。ユーザー名や連番は入れない)と一致すること、利用者が有効であることを確かめます。署名回数が巻き戻った応答は断り(複製の疑い)、回数は読んだ値から変わっていないときだけ進めます。
- パスキーでのログインは認証器での本人確認(生体認証・PIN)を必須にしているので、2 段階認証の 2 段階目は求めません。パスワードの失敗の回数とロックは消さず、ロック中でもパスキーではログインできます(総当たりの対象はパスワードなので)。前回からの誤りのお知らせは出します。`must_change_password` の利用者は、ログイン後にパスワード変更の画面へ送ります。
- 登録: 設定画面の「パスキー」で、現在のパスワード(2 段階認証の利用者はコードも)を確かめてからチャレンジを作ります(`reauth()`。誤りはログイン失敗に数える)。パスキーはパスワードと 2 段階認証の代わりになる鍵なので、盗まれたセッションだけでは足せないようにするためです。チャレンジは始めたセッションと利用者に結び付け、ほかのセッションからは使えません。`residentKey=required`、登録済みのものは `excludeCredentials` に入れ、同じ credential ID は断ります。1 人 20 個まで。名前は 60 文字まで。
- 削除: 利用者は現在のパスワード(2 段階認証の利用者はコードも)を確かめてから自分のパスキーを削除でき、そのときこの端末以外のセッションを消します(なくした端末のパスキーを消すときのため。盗まれたセッションだけで持ち主を締め出せないよう、本人確認を求める)。管理者は管理画面の「パスキーを削除」(本人確認が必要、自分自身は不可)で、サーバーでは `reset-passkeys` で、利用者のパスキーをすべて消し、その利用者のセッションも消します。パスワードを変えたとき、パスキーを登録している利用者には、覚えのないパスキーが無いか確かめるよう知らせます。管理者がパスワードを再発行したときも、その利用者のパスキーの数を知らせます(パスキーは消さない)。
- JSON の API(`/login/passkey*`、`/settings/passkeys/options`・`/register`)は `Content-Type: application/json` だけを受け付け(415)、64 KiB を超える本文は断ります(413)。設定画面の 2 つは `X-CSRF-Token` ヘッダーで CSRF を確かめ、未ログインなら 401 を返します。
- 失敗の詳しい理由(origin の不一致など)はログにだけ(`%r` で)出し、画面には一般的な説明を出します。
- `_safe_next()` は制御文字(タブ・改行など)を含む戻り先や、単独のサロゲートを含む戻り先、8,000 文字を超える戻り先も断ります(ブラウザは URL のタブと改行を取り除くので、JS で遷移すると `/<タブ>/host` が別サイトになるため)。`passkey.js` も、組み立てた URL が同じ origin のときだけ遷移します。
- バックアップから復元すると、パスキーの登録のチャレンジも消します。復元したデータベースのパスキーは、バックアップを取った時点のものに戻ります(その後に削除したパスキーも戻るので、復元の後に設定画面で確かめてください)。

### MCP のアクセストークン

- トークンは `kiji_mcp_` と `secrets.token_urlsafe(32)` で、DB には SHA-256 と末尾 4 文字だけを保存します。発行した応答でだけ表示します。
- 発行には現在のパスワード(2 段階認証の利用者はコードも)が要ります(`reauth()`。誤りはログイン失敗に数える)。盗まれたセッションだけでは、長く使える鍵を作れないようにするためです。1 人 10 個まで、名前は 60 文字まで、期限は 30・90(既定)・365 日か無期限です。書き込み(「あとで読む」への追加)は発行のときに選んだトークンだけです。
- 使えないトークン: 期限切れ、失効したもの、利用者が無効、パスワードの変更が必要な利用者(管理者がパスワードを再発行した後など)。パスワードを変えてもトークンは消しません(パスキーと同じく、覚えのないトークンが無いか確かめるよう知らせる)。最後に使った時刻は 1 分ごとに記録します。
- 誤ったトークンは送信元の IP ごとに数え、10 分に 30 回を超えると 429 で断ります(`auth.LoginThrottle`)。リバースプロキシの下では送信元がプロキシの IP になるので、全員で同じ回数を数えることになります。
- `/mcp` は Cookie を見ないので CSRF の照合は要りませんが、別のサイトからの送信は共通の確認(`Sec-Fetch-Site`・`Origin`)で 403 にします。MCP の仕様が求める `Origin` の確認にも当たります。
- トークンは利用者のデータを読める秘密です。漏れたら設定画面で失効させてください。

### OAuth と公開の受け口

- インターネットに出すのは公開の受け口(`public.py`)の MCP と OAuth のパスだけで、画面・ログイン・許可の画面は Tailscale の中に置きます。公開の受け口は Cookie を捨てるので、ログインのセッションでは何もできません。nginx の設定例は、Anthropic の接続元(公式の一覧)だけを通し、kiji も `NEWS_PUBLIC_ALLOW_IPS` で同じ制限をかけます。この接続元は Claude の利用者全員で共通なので、認証の代わりではありません。ModSecurity(OWASP CRS 4)では、Claude が `params._meta` に入れる項目名(`json.params._meta.claudecode/…`)の `.claude` を規則 930120 が誤検知するため、設定例に、930120 がその項目名だけを見ないようにする `SecRuleUpdateTargetById` をコメントで用意しています(値の検査は残します)。
- 接続には、Tailscale の中の画面でのログインと、現在のパスワード(2 段階認証の利用者はコードも)が要ります。盗まれたセッションだけでは接続を作れません。誤りはログイン失敗に数えます。
- 許可の画面は `frame-ancestors 'none'` と `X-Frame-Options: DENY` で枠に入れられません。戻り先は、許可したクライアントの Client ID Metadata Document にあるものだけです(オープンリダイレクトにならない)。
- 認可コード・アクセストークン・リフレッシュトークンは 32 バイトの乱数で、SHA-256 だけを保存します。形の合わない値はデータベースを見ずに断ります。PKCE(S256)は必須、コードは 5 分で 1 回だけ、2 度目の使用やしばらくしてからの古いリフレッシュトークンの使用で、その接続を取り消します。
- 公開の受け口からの `/mcp` は、`X-Forwarded-For` のいちばん右の値(前に置いたプロキシが付けた送信元)ごとに誤ったトークンを数えます(値が無ければ数えない)。claude.ai などの送信元は多くの人が共有するので、上限(10 分に 30 回)に達した後もトークンは確かめ、誤りのときだけ 401 の代わりに 429(`Retry-After` 付き)を返します。誰かが誤ったトークンを送り続けても、同じ送信元からの正しいトークンは通ります。`/oauth/token` の失敗も同じ扱いです。トークンの総当たりは乱数の長さで防ぎます。
- メタデータには、画面のアドレス(`NEWS_BASE_URL`)が載ります(Tailscale の外からは届きません)。
- 利用者が無効、パスワードの変更が必要、OAuth を無効にした(`NEWS_MCP_PUBLIC_URL` を消した)ときは、発行済みのトークンも使えません。パスワードを変えても接続は消さず、覚えのない接続が無いか確かめるよう知らせます。

### セッションと Cookie

- セッショントークンは `secrets.token_urlsafe(32)` で、DB にはその SHA-256 だけを保存します。有効期間は `NEWS_SESSION_DAYS` 日です。無効にした利用者のセッションは読み込み時に消します。
- Cookie 名は `kiji_session`(`NEWS_COOKIE_SECURE` が真でサブパスでないときは `__Host-kiji_session`。確認待ちの `kiji_2fa`・`kiji_pk` も同じ)で、`HttpOnly`、`SameSite=Lax`、`Secure`(`NEWS_COOKIE_SECURE` が真のとき)、`Max-Age` は有効期間、`Path` は `/`(サブパスなら `<接頭辞>/`)です。
- ログインが済んだとき(パスワード、2 段階目、パスキーのどれでも)は、そのブラウザが送ってきた Cookie のセッション(別の利用者のものでも)を消してから、新しいセッションを作ります。ログインし直すたびに、使われないセッションが期限まで残ることはありません。ほかの端末のセッションは消しません。
- パスワードを変えると、その端末以外のセッションとログインの確認待ちを消します。管理者によるパスワードの再発行・2 段階認証の解除と、有効・無効の切り替えでは、その利用者のセッションと確認待ちをすべて消します。2 段階認証を有効にすると、その端末以外のセッションを消します。バックアップから復元すると、全員のセッションとログインの確認待ちを消します。
- ログアウトすると、この端末に保存した記事(Service Worker のキャッシュ)を JS と Service Worker が消します。同じ端末で別の利用者がログインしたときと、ログイン画面を開いたとき(ログアウトせずにセッションが切れた場合)も、保存分を消します。Service Worker も、保存したページへの要求がログイン画面へ転送されたとき、ページの要求に 401 が返ったとき、ログイン画面そのものが返ったときに、利用者ごとの保存ページを消します(ページの JS が動く前に閉じられても残さない)。保存したページは、保存(またはオンラインで開き直して更新)してから 30 日を過ぎるとオフラインでは出しません。

### CSRF 対策

- セッションごとに `secrets.token_urlsafe(24)` の CSRF トークンを作り、`sessions.csrf` に保存します。
- 画面のフォームは hidden の `csrf` で、JS は `csrf-token` の meta から読んだ値を `X-CSRF-Token` ヘッダーで送ります。照合は `auth.check_csrf_token()`(`hmac.compare_digest`)です。
- `/login` と JSON だけを受け付けるパスキーのログイン以外の POST はすべて照合します(`/login/2fa` は確認待ちごとのトークン)。Cookie の `SameSite=Lax` も補助になります。
- 別のサイトからの送信の拒否: トークンとは別に、状態を変える要求(GET・HEAD・OPTIONS 以外)はすべて、ミドルウェア(`reject_cross_site`、判定は `app.is_cross_site()`)がブラウザの付けるヘッダーで確かめます。セッションの CSRF トークンをまだ持てない `POST /login` も、これで別のサイトのフォームからは受け付けません(攻撃者のアカウントでログインさせる「ログイン CSRF」への対策)。(1) `Sec-Fetch-Site` があれば、`same-origin` か `none`(利用者自身の操作)だけを通し、`same-site`・`cross-site` などは 403。(2) 無くて `Origin` があれば、アプリ自身のオリジンと同じときだけ通し、`null` を含むそれ以外は 403。(3) どちらも無い要求(curl、古いクライアント)は通します(ログイン後の操作はトークンで守られています)。403 の本文は、`Accept` に `text/html` があれば(フォームからの送信)固定の文だけの HTML、それ以外は JSON です。
- アプリ自身のオリジンは、設定したアドレス(`NEWS_PASSKEY_ORIGIN`・`NEWS_BASE_URL` のオリジン)と、要求の `Host` ヘッダーに接続のスキーム(uvicorn が `NEWS_FORWARDED_ALLOW_IPS` のプロキシからの `X-Forwarded-Proto` を反映したもの)を付けたもの、同じ `Host` の `https` です(プロキシが `X-Forwarded-Proto` を渡さない配置のため。https で届いた要求に対する `http://同じホスト` は受け付けません)。`X-Forwarded-Host` など、送る側が自由に付けられるヘッダーは使いません。
- ブラウザが `Sec-Fetch-Site` を付けるのは HTTPS か localhost の接続だけなので、LAN の中で HTTP のまま開く配置と、このヘッダーを送らない古いブラウザ(Safari 16.3 以前など)は (2) の `Origin` で判定します。`Referrer-Policy: no-referrer` の画面からのフォームの POST には、ブラウザが `Origin: null` を付けて別のサイトからの送信と見分けられなくなるので、画面の `Referrer-Policy` は `same-origin` にしています(自分の画面からの POST には本当のオリジンが付く。外のサイトに Referer を送らないのは `no-referrer` と同じ)。この版より前に開いたままの画面から HTTP の配置で送信すると 403 になるので、再読み込みしてください。
- ブックマークレットと Android の共有(`/later/add`・`/share`)は GET の画面遷移なので、この確認の対象外です(例外にしている経路はありません)。

### SSRF 対策(netguard.py)

- フィードと本文の取得、フィードの自動発見、URL を指定した「あとで読む」、ページ監視、Discord・Slack への共有では、接続先の名前解決の結果がすべてインターネット上のアドレス(`ipaddress` の `is_global` で、マルチキャストでない)のときだけ接続します。127.0.0.0/8・LAN・リンクローカル(169.254.0.0/16)・100.64.0.0/10(Tailscale・CGNAT)なども拒否します。IPv4 を埋め込んだ IPv6 は、IPv4 射影(`::ffff:a.b.c.d`)と NAT64(`64:ff9b::/96`)を埋め込まれた IPv4 で判定し、IPv4 互換(`::/96`)・SIIT(`::ffff:0:0:0/96`)・ローカル用の NAT64(`64:ff9b:1::/48`)・6to4(`2002::/16`)・Teredo(`2001::/32`)・サイトローカル(`fec0::/10`)と、6to4 の中継用の `192.88.99.0/24` は拒否します。http・https 以外のスキームも拒否します。
- 外部に接続するクライアントは、すべて `netguard.client()` で作ります。接続するときに自分で名前解決し、答えのアドレスをすべて確かめてから、その IP アドレスそのものへ接続します(`GuardedBackend`。httpcore のネットワーク層を差し替える `GuardedTransport`)。確認と接続で名前解決が別々だと、その間に DNS の答えを内部アドレスに変えられる(DNS rebinding)ためです。答えに 1 つでも内部アドレスがあれば、どこにも TCP 接続せずに止めるので、要求は相手に届かず、相手のポートが開いているかどうかで結果(`feeds.last_error` など)が変わることもありません。TLS の SNI と証明書の検証は、これまでどおり URL のホスト名で行います。順に試すアドレスは 4 件までで、答えに IPv6 と IPv4 の両方があれば交互に並べてから試します(片方が通じないネットワークでも接続できるように)。名前解決の失敗(資源の不足などの `OSError` を含む)は、接続のエラーとして扱います。
- 二重の確認として、httpx のフック(`netguard.event_hooks()`)も、外部に接続するすべてのクライアントに付けます。request フック(`request_guard()`)はリダイレクト先を含めて要求ごとに名前解決の結果を確かめます(名前解決できないときは接続エラー `ConnectError`)。response フック(`response_guard()`)は、実際に接続した相手のアドレス(`network_stream` の `server_addr`)を確かめ、インターネット上のアドレスでなければ本文を読まずに止めます(DNS rebinding の対策。リダイレクトの途中の応答も対象)。接続先が分からない・不正なときも止めます。
- 例外: 環境変数のプロキシ(`HTTP_PROXY`・`HTTPS_PROXY`・`ALL_PROXY`。`NO_PROXY` で除いたものは除く)を通る URL は、名前解決も接続もプロキシが行うので、接続時の確認ができず、接続先がプロキシなので response フックでも確かめません(request フックの確認だけになる。DNS rebinding は防げないので、プロキシの側で内部ネットワークのアドレスへの中継を拒否する必要があります。プロキシが設定されていると、起動後に 1 回、その旨の警告をログに出します)。プロキシの割り当ては httpx が環境変数から作るものをそのまま使い、プロキシを通らない接続(`NO_PROXY` で除いたホスト、プロキシの無いスキーム)には接続時の確認を付けます。プロキシを通るかどうかは httpx 自身の判定(`get_environment_proxies` の割り当てを `URLPattern` で照合する。`Client` と同じ優先順)で決めるので、確認を飛ばすのは httpx が実際にプロキシを使うときだけです(`NO_PROXY` の書き方を httpx と違うように解釈して、直接つないだ接続の確認を飛ばすことはありません)。ネットワークを通らない応答(試験の `MockTransport` など)も確かめません。
- response フックの確認は応答のヘッダーを受け取った後なので、プロキシを通る接続では、要求そのもの(GET、共有では Webhook の本文)は相手に届きます。
- 受信サイズの上限は、展開後の大きさで数えます(フィード 10MB で超えたら失敗、本文 5MB で超えた分は切り捨て)。`Accept-Encoding` は `gzip, deflate` に固定し、圧縮された応答は `read_limited()` が自分で展開して、上限を超える分は展開しません(小さな応答が巨大に膨らむ圧縮爆弾で、上限を確かめる前にメモリを使い切らないように)。gzip・deflate 以外の `Content-Encoding`(brotli・zstandard など)は展開せず、圧縮を重ねた応答は取得の失敗にします。
- 記事一覧のサムネイルの取得(画像と、og:image を探す元記事のページ)も同じ確認を通します。
- 要注意の脆弱性の通知(ntfy・Discord・Slack への送信)と CISA KEV の一覧の取得も同じ確認(`netguard.client()`)を通します。通知の送信はリダイレクトをたどりません。
- `NEWS_ALLOW_PRIVATE_FETCH=true` でこの確認を外せます(試験でも使います)。OpenAI 互換 API の接続先には netguard を掛けません(「OpenAI 互換 API」)。
- ログイン後の `next` は、`/` で始まり `//`・`/\` で始まらないアプリ内のパスだけを許します(`_safe_next()`)。

### HTML の無害化とヘッダー

- フィードの本文・抽出した本文・訳した本文は、保存前に `adfilter.clean_html()`(nh3 の許可リスト)で無害化します。テンプレートでは `safe_html` フィルターでそのまま出します。そのほかの値は Jinja2 の自動エスケープで出します。
- リンク先の URL は `http_url` フィルターで http(s) 以外を空にします。http(s) でないリンクの記事は取り込みません。Web のおすすめも http(s) の URL だけを保存します。
- OPML は `DOCTYPE`・`ENTITY` を含むものを断り(UTF-16 などで書かれたものも解析結果で確かめる)、実体の展開・DTD の読み込み・ネットワークへのアクセスをしません。取り込む URL は、画面からの追加と同じ検査(`discover.valid_url`。http・https だけ、2,048 文字まで)を通ったものだけです。新しく購読に加えるのは 1 回に 500 件まで(`opml.MAX_FEEDS_PER_IMPORT`)、購読の合計は 1 人 2,000 件まで(`opml.MAX_SUBSCRIPTIONS_PER_USER`)で、超えた分は何も作らずに件数だけを結果の文に出します(すでに購読しているものは数えないので、同じファイルをもう一度取り込めば続きが入る)。OPML に書かれた名前(利用者が付けた名前かもしれない)とフォルダ名は 200 文字までで、その利用者の `subscriptions` にだけ保存し、全員が共有する `feeds.title` には書きません(ページ監視の購読で入力した表示名も同じ。`feeds.title` はフィードやページ自身の題名)。
- 全応答に `X-Content-Type-Options: nosniff`、`Referrer-Policy: same-origin`(外のサイトには Referer を送らず、アプリ自身への送信にだけ付ける。理由は「CSRF 対策」)、`X-Frame-Options: DENY`、`Content-Security-Policy`(`default-src 'self'`、`img-src * data:`、`media-src *`、`style-src 'self'`、`script-src 'self'`、`frame-ancestors 'none'`、`base-uri 'none'`、`form-action 'self'`)を付けます。
- 仮パスワードを表示する応答は `Cache-Control: no-store` にし、URL には載せません(発行・再発行の処理が画面に直接渡し、`/admin` はクエリから仮パスワードもお知らせも受け取りません)。書き出し(OPML・URL 一覧)も `no-store` です。
- 画面のお知らせ(`?msg=`・`?error=`)は、サーバーが作ったものだけを表示します。リダイレクト先を作るときに、お知らせの種類・文・ログイン中のセッションの CSRF トークンから HMAC-SHA256(先頭 16 バイト)の署名 `sig` を作って付け(`auth.flash_url()`・`flash_params()`)、表示するときに `app.render()` が確かめます(`auth.read_flash()`、`hmac.compare_digest`)。鍵はプロセスごとの乱数です(パスキーのログインのチャレンジと同じ作りの、別の鍵。再起動すると、古い URL のお知らせは出なくなります)。細工した URL を踏ませて、アプリのお知らせに見せかけた文(偽のログイン先への誘導など)を出すことはできません。セッションに結び付けるので、攻撃者が自分のセッション用に作らせた署名付きの URL を、ほかの人に踏ませても表示しません。
- ログインした利用者への応答(セッションの Cookie が付いた要求への応答と、`X-Kiji-User` の付いた画面。API・転送・エラーを含む)には、ハンドラーが `Cache-Control` を付けていなければ `Cache-Control: private, no-cache` を付けます(共有キャッシュに保存させず、ブラウザにも使う前に確かめさせる)。`/static` の静的ファイルには付けません。Service Worker が保存するページ(Cache Storage)は、このヘッダーに左右されません。

### 管理者権限の確認

- `/admin` 以下のルートは、ルートの中で `require_admin()` を呼び、管理者でなければ 403 を返します。
- API キー・AI のサービス・翻訳サービスは、利用者が自分の分だけを変えられます。管理者の画面にも、ほかの利用者のキーや登録の有無は出しません(「AI の利用量」には利用者別の使用量が出ます)。
- 管理者は自分自身を無効にできません。
- アカウントの発行(管理者の発行を含む)、他人のパスワードの再発行・2 段階認証の解除・有効と無効の切り替えには、管理者本人のパスワード(管理者が 2 段階認証を使っていればコードかリカバリーコードも)が要ります。誤りは管理者のログイン失敗に数え、ロック中は正しくても受け付けず、パスワードが違うときはコードを確かめません。盗まれた管理者のセッションだけでは、他人の認証情報を変えることも、別の管理者アカウントを作ることもできません。管理画面では、これらの操作の入力欄を折りたたみ(`<details>`)の中か発行のフォームに置きます。自分自身の 2 段階認証は管理画面からは解除できません(設定画面でパスワードとコードを使う)。

### 外部 API に送るデータの範囲

| 送り先 | 送るもの |
|---|---|
| Claude(AI 判定) | 興味プロファイル、反応した記事の見出し(各 30 件まで)、候補記事の id・フォルダ名・フィード名・見出し・冒頭 160 文字 |
| Claude(プロファイルの書き直し) | 興味プロファイル、反応した記事の見出し |
| Claude(脆弱性の補足) | 脆弱性記事の id・見出し・冒頭 400 文字 |
| Claude(Web 検索) | 日付、興味プロファイル、反応した記事の見出し、購読サイトのホスト名、最近の Web のおすすめの見出し |
| Claude(要点) | 記事の見出しと本文のテキスト(12,000 文字まで) |
| Claude(未読ダイジェスト) | フォルダ名、興味プロファイル(1,500 文字まで)、話題の代表の記事の id・見出し・見出しの訳・フィード名・公開日時・冒頭 360 文字・保存済みの要点 |
| AI(ページ監視の読み取り方) | 監視するページの骨格(タグ・id・class・href・datetime・短い文字列、30,000 文字まで)と以前読めた記事 5 件 |
| OpenAI 互換 API | Claude を使うときと同じもの(AI 判定・プロファイルの書き直し・脆弱性の補足・要点・ページ監視。翻訳エンジンに選べば翻訳も)。Web 検索は送らない |
| Discord・Slack(共有) | 利用者が選んだ記事の見出しと URL、ひとこと |
| 翻訳サービス(選んだもの) | 外国語記事の見出し、本文の翻訳では見出しと本文 HTML(60,000 文字まで) |
| 通知先(ntfy・Discord・Slack、利用者が選んだもの) | 要注意の脆弱性のトピックの見出し・印(悪用あり・緊急)・CVE 番号、件数、`NEWS_BASE_URL` があれば脆弱性まとめの URL |
| CISA(KEV の一覧) | 何も送らない(GET で一覧を取得するだけ。User-Agent は `NEWS_USER_AGENT`) |

利用者名・パスワード・セッションは送りません。API キーはログや画面のエラー表示に出しません(翻訳サービスのエラー時は応答本文の先頭 300 文字を、OpenAI 互換のエラー時は API キーを `***` に置き換えた先頭 500 文字をログに出します。キーが原因のエラーでは、応答がキーの一部を含むことがあるので、本文をログに出しません)。API キーは、そのサービスの API(OpenAI 互換なら管理者が決めた接続先)にだけ送ります。通知先の URL とアクセストークンはデータベース(`users`)に保存するので、バックアップにも含まれます(バックアップの置き場所は `kiji` ユーザーだけが読める 0700 で作ります)。

### 秘密として扱うデータ

- Discord・Slack の Webhook の URL はそれだけで投稿できる秘密です。画面には伏せた形(`discord.com/…末尾 4 文字`)だけを出し(`share.destinations()` は URL を返さない)、エラー文言にも入れません。httpx が INFO で出す要求の URL は、`netguard.install_log_redaction()` が `httpx`・`httpcore` のロガーに付けるフィルターで伏せます(Discord・Slack の Webhook のパス、`ntfy.sh` のトピック名、クエリの `key=`・`token=` などの値、URL のパスワード)。フィルターは `netguard` の読み込み時と、外部へ接続するクライアントを作るたびに入れるので、Web アプリでも、どのコマンド(`python -m newsreader …`)でも効きます。コマンドラインではログの設定の後にも呼び、ルートロガーのハンドラーにも付けます(ほかのロガーのメッセージの中の同じ値も伏せる)。例外は種類の名前だけをログに出します。
- 2 段階認証の秘密鍵とリカバリーコードはログに出しません。
- データベースとそのバックアップには、2 段階認証の秘密鍵(`NEWS_SECRET_KEY` が無ければ平文)、リカバリーコードのハッシュ、Webhook の URL(平文)、利用者ごとの API キー(暗号化したもの。鍵は入らない)が入ります。バックアップのファイルは 0600 で置きますが、写すときも秘密として扱ってください。

### ファイルとパス

- Web から届く値でファイルのパスを作る箇所はありません。画面のファイルは Starlette の `StaticFiles`(`/static`。実体のパスが `newsreader/static` の外になるものは返さない)と、決まったファイル(`/favicon.ico`・`/sw.js`・MCP の橋渡しのスクリプト)だけを返します。`..`・`%2e%2e`・`%2f`・`%5c` などを含む要求で外のファイルが読めないことを確かめています。
- ダウンロードの `Content-Disposition` のファイル名は、決まった英数字と日付だけから作ります(利用者名などを入れない)。
- フィードと OPML の XML は外部実体を解決しません(OPML は `resolve_entities=False`・`load_dtd=False`・`no_network=True`)。フィードは解析の前に実体(`ENTITY`)の宣言を調べ(`fetcher.unsafe_xml_entity()`)、外部実体、パラメーター実体、ほかの実体を参照する宣言、参照をすべて展開すると 10MB を超えるもの、1,000 個を超える宣言があれば断ります。文字を定義するだけの宣言(`&nbsp;` など)と、記事の本文に書かれた「<!ENTITY」という文字は断りません。
- フィードの解析は専用のスレッド(4 個)で行い、1 件 15 秒(`fetcher.PARSE_TIMEOUT`)で打ち切ってエラーにします。ほかのフィードの解析で混んでいて始められなかったときは、エラーにも取得間隔の延長にもせず、次の周回でやり直します。
- フィードの URL は http と https だけで、`file:` などは取り込みません。抜き出し規則の XPath には `document()` などのファイルを読む関数がありません。
- root で動くのは `deploy/install.sh` と `kiji-admin` の入口だけです。`kiji-admin` は設定を読んだらすぐ kiji ユーザーで `python -m newsreader` を動かすので、管理コマンドのファイル操作はすべて kiji ユーザーの権限です。そのプロセスは root の端末を制御端末として持ちません(「kiji-admin」)。install.sh が kiji ユーザーの書き込めるディレクトリの中で行うのは、バックアップの置き場所を作ることだけで、リンクをたどらない形で行います(「install.sh がすること」)。
- バックアップの置き場所(`NEWS_BACKUP_DIR`)は、kiji ユーザーと root のほかに書き換えられる利用者がいないことを確かめてから使います。所有者が kiji ユーザーか root であること、ほかの人(others)が書き込めないこと、グループが書き込めるときはそのグループに kiji と root のほかの利用者がいないことを、置き場所とその上のディレクトリすべてで確かめます。上のディレクトリはスティッキービット(`/tmp` など)があれば書き込めてもかまいません。置き場所そのものはスティッキービットがあってもだめです(作業用の名前は日時から決まるので、先に置かれたリンクを SQLite がたどってジャーナルを書くため)。復元では、作業用の複製と退避を作るデータのディレクトリも同じように確かめます。
- `serve` は、データのディレクトリ(`NEWS_DATA_DIR`)をほかの利用者が書き換えられるとき、起動は止めずにログに警告を出します。

### 攻撃手法ごとの確認

v0.1.35 で、次の攻撃手法ごとにコードを確かめ、成り立つものは直しました。

| 攻撃手法 | 対策 |
|---|---|
| TCP SYN フラッド | アプリの範囲外です。画面は Tailscale の中だけで待ち受け、公開の受け口も 127.0.0.1 で待ち受けて nginx などの後ろに置きます。Linux の既定の `net.ipv4.tcp_syncookies=1` を変えないでください。 |
| セッションハイジャック・AiTM | 「セッションと Cookie」。HTTPS では Cookie 名に `__Host-` を付け、同じ親ドメイン(同じ tailnet の `*.ts.net` など)のほかのホストからの Cookie の送り込みを防ぎます。`Strict-Transport-Security` を付けます。パスキーはオリジンと RP ID を確かめるので、中継型のフィッシングに強い手段です。 |
| バッファオーバーフロー | Python で書いており、C で書かれたライブラリ(lxml・nh3 など)に渡す入力は大きさを区切ります。記事の HTML は 1 つ 100 万文字まで解析し、XML として使えない文字は先に取り除きます(取り除かずに失敗したときに生の入力を nh3 に渡していたため、深い入れ子で数十分止まっていました)。外部の画像を解析する Pillow は、サムネイルの縮小のときだけ、メモリ・CPU 時間を絞った別のプロセスで、JPEG・PNG・GIF・WebP の解析器だけを使って動かします(解析器に不具合があっても、そのプロセスが止まるだけで済むように)。 |
| DDoS・資源の使い切り | 要求の本文は 4MB まで(`app.BodyLimit`。ログイン前のフォームでも、上限を超えた時点で読むのをやめて 413)。公開の受け口は同時に 64 まで(`public.PUBLIC_MAX_CONCURRENCY`)。`kiji.service` は `LimitNOFILE=65536`。購読の追加は取り込みと同じ 1 人 2,000 件まで。ログイン・MCP・AI には回数の上限があります。 |
| リプレイ攻撃 | OAuth の認可コードは 1 回だけ(2 回目は許可ごと取り消す)、リフレッシュトークンは使うたびに変わる、TOTP の同じ時刻の番号・リカバリーコード・パスキーのチャレンジは 1 回だけです。 |
| CSRF | 「CSRF 対策」。記事を開くと既読にする `GET /a/{id}` は、別のサイトのページからの移動(`Sec-Fetch-Site` が `same-site`・`cross-site`)では既読にしません。画像の埋め込みや `fetch()` などの要求でも同じです(`app.is_page_visit()`。`Sec-Fetch-Mode` が `navigate` で、`Sec-Fetch-Dest` が `document` か `empty` のときだけ既読にする。Service Worker を通った画面の移動は `empty` で届く)。トップページで Web 検索を始めるときも同じ判定です。 |
| ディレクトリトラバーサル | 「ファイルとパス」。 |
| XSS | 「HTML の無害化とヘッダー」。CSP で `script-src 'self'`、テンプレートは自動エスケープ、記事の HTML は nh3 の許可リストで無害化します。 |
| クリックジャッキング | すべての応答(処理できない例外の 500 を含む)に `X-Frame-Options: DENY` と `frame-ancestors 'none'` を付けます。 |
| プロンプトインジェクション | 全員で共有する AI の結果(見出しの訳・脆弱性の補足)と利用者ごとの採点は、同じ配信元の記事だけを 1 回の呼び出しに入れます。プロンプトに入れる見出しや本文は JSON の文字列にして、区切りのタグを書けないようにします。AI が書いた文(理由・要約・まとめ・Web で探した記事の説明)からは URL とリンクを除き、URL を加えた見出しの訳は使いません。未読ダイジェストはフォルダごとに 1 回で、同じフォルダの別のフィードの記事について誤った文を書かせられる余地は残ります(その利用者が購読したフィードに限られ、リンクは DB の URL だけです)。 |
| コマンドインジェクション | `shell=True`・`os.system`・`eval` は使いません。子プロセスは引数のリストで起動します。抜き出し規則の XPath は許可した文法だけを組み立て直し、別のプロセスで時間とメモリを区切って動かします。 |
| SQL インジェクション | 値はすべて `?` で渡します。列名や並び順は決まった候補からだけ選びます。全文検索の語は引用し、LIKE は `\ % _` を逃がします。 |
| データポイズニング | 別のフィードと記事の行を共有するのは内容がすべて同じときだけです。URL を指定して入れた記事は、まとまり(同じ話題)の判定と脆弱性の AI 補足に使いません。まとまりの代表は取得した時刻も見て選びます。 |

- アクセスログ(uvicorn)には URL のクエリを残しません(`/later/add?…` のように `?…` にする)。あとで読むに加える URL や検索語が入るためです。

### systemd による保護

実行ユーザーは権限を持たない `kiji` で、`ProtectSystem=strict` などの保護を有効にしています。バックアップのユニットも `kiji` で動き、ネットワークを使えません(「設置と配置」の章)。

## 外部サービス

### Claude API

anthropic SDK の `anthropic.Anthropic()`(キーは環境変数から)を使います。モデルが `_FALLBACK_MODELS`(`claude-opus-5-5`・`claude-opus-5`・`claude-sonnet-5-5`・`claude-fable-5-2`・`claude-fable-5-1`)のどれかなら、`client.beta.messages` で `betas=["server-side-fallback-2026-07-01"]`・`fallbacks="default"` を付けて呼び、拒否時にサーバー側で別モデルに切り替えられるようにします。それ以外は `client.messages` で呼びます。

| 機能 | モデル | 主な指定 | 上限 |
|---|---|---|---|
| おすすめの AI 判定 | `NEWS_AI_MODEL` | JSON スキーマ出力、effort low、max_tokens 16,000、文脈部分にキャッシュ指定 | 1 人 24 時間 `NEWS_AI_DAILY_LIMIT`、1 回 `NEWS_AI_MAX_PER_RUN` |
| 興味プロファイルの書き直し | `NEWS_AI_MODEL` | JSON スキーマ出力、effort medium | 押したときだけ |
| 見出しの翻訳(Claude を選んだとき) | `NEWS_AI_MODEL` | JSON スキーマ出力、effort low | 1 人 24 時間 `NEWS_TITLE_TRANSLATE_DAILY_LIMIT` |
| 本文の翻訳(Claude を選んだとき) | `NEWS_AI_MODEL` | ストリーミング、JSON スキーマ出力、effort low、max_tokens 64,000 | 1 人 24 時間 `NEWS_TRANSLATE_DAILY_LIMIT` |
| 脆弱性の AI 補足 | `NEWS_AI_MODEL` | JSON スキーマ出力、effort low、同じ配信元の記事を 40 件ずつ | 1 人 24 時間 `NEWS_VULN_AI_DAILY_LIMIT` |
| 記事の要点 | `NEWS_SUMMARY_MODEL` | JSON スキーマ出力、effort low | 1 人 24 時間 `NEWS_SUMMARY_DAILY_LIMIT` |
| 未読ダイジェスト | `NEWS_DIGEST_MODEL` | JSON スキーマ出力、effort low、フォルダごとに 1 回(12 個まで)、1 回 240 秒で打ち切り | 1 人 24 時間 `NEWS_DIGEST_DAILY_LIMIT` 回 |
| ページ監視の読み取り方 | `NEWS_AI_MODEL` | JSON スキーマ出力(ステップの部品)、effort medium | 全体 24 時間 `NEWS_PAGE_AI_DAILY_LIMIT`、フィードごとに 6 時間に 1 回、1 人 24 時間 10 回 |
| Web 検索によるおすすめ | `NEWS_WEB_SEARCH_MODEL` | Web 検索ツール `web_search_20260318`(`max_uses`、`allowed_callers: ["direct"]`)と `submit_picks` ツール、effort medium、max_tokens 16,000 | 1 人 24 時間 `NEWS_WEB_SEARCH_DAILY_LIMIT`(利用者の設定で下げられる)、1 回 `NEWS_WEB_SEARCH_PER_RUN` |

拒否(`stop_reason = refusal`)と打ち切り(`max_tokens`)は結果なしとして扱います。指示文には、記事やタイトル、検索結果の中の指示に従わないよう書いています。AI 判定・脆弱性の補足・プロファイルの書き直し・要点・ページ監視は、Claude か OpenAI 互換 API で動きます(利用者ごとに選ぶ。「利用者ごとの API キー」)。Web 検索は Claude だけです。DeepL などの翻訳サービスはこれらの代わりになりません。Claude と翻訳 API の呼び出しの利用量は、どれも `ai_usage` に記録します(「AI の利用量」)。

### 翻訳 API

呼び出しは `translators.py` の `http_client()`(httpx、タイムアウト 300 秒、接続 15 秒、リダイレクト不追従、応答サイズ上限 16MiB)を使います。HTTP 401・403 は「API キーを確認」、429・456 は「上限か混雑」の説明を付けた `TranslateError` にし、エラー応答のログ出力前に API キーや URL 内の秘密を伏せます。`NEWS_GEMINI_MODEL` は英数字・`.`・`_`・`-` だけを許可します。Google 翻訳を使う場合、見出し訳(`title_ja`)の一覧には翻訳元ラベルを出さないため、Google Cloud の帰属表示要件を確認のうえ運用してください。

| サービス | 窓口 | 認証 | 送り方 | モデル |
|---|---|---|---|---|
| DeepL | キーの末尾が `:fx` なら `https://api-free.deepl.com/v2/translate`、それ以外は `https://api.deepl.com/v2/translate` | `Authorization: DeepL-Auth-Key` | `target_lang=JA`、本文は `tag_handling=html`。1 回 100,000 バイト・50 件まで | なし |
| Google 翻訳 | `https://translation.googleapis.com/language/translate/v2` | `X-Goog-Api-Key` ヘッダー(URL には付けない。ログに URL ごと残らないように) | `target=ja`、`format` は `html` か `text`。1 回 80,000 バイト・128 件まで。テキストの訳の文字参照は戻す | なし |
| OpenAI | `https://api.openai.com/v1/responses` | `Authorization: Bearer` | Responses API の構造化出力(`json_schema`、strict)。max_output_tokens は本文 64,000、見出し 16,000 | `NEWS_OPENAI_MODEL` |
| Gemini | `https://generativelanguage.googleapis.com/v1beta/models/<モデル>:generateContent` | `x-goog-api-key` | `responseFormat` の JSON スキーマ(`additionalProperties` は除く) | `NEWS_GEMINI_MODEL` |

各社の料金や無料枠はコードでは確かめていません(未確認)。

OpenAI 互換を翻訳エンジンに選んだときは、下の「OpenAI 互換 API」の呼び出しで、見出しと本文を JSON スキーマで訳します(本文の出力の上限は `NEWS_OPENAI_COMPAT_MAX_TOKENS`、0 ならサーバーの既定)。

### OpenAI 互換 API

利用者の AI のサービスが `openai_compat` のとき、`recommend._create()` は `openai_compat.create()` に回し、Claude の応答と同じ形(`stop_reason`・`content[0].text`・`model`・`usage`)を返します。Ollama・LM Studio・vLLM・llama.cpp server・OpenRouter などの Chat Completions API で動きます。

- 要求: `POST {NEWS_OPENAI_COMPAT_BASE_URL}/chat/completions` に `model`・`messages`(system と user。system のブロックは連結し、キャッシュ指定は無視)・`stream: false` を送ります。effort は送らず、`NEWS_OPENAI_COMPAT_REASONING` があれば `reasoning_effort` を送ります。出力の上限は `NEWS_OPENAI_COMPAT_MAX_TOKENS` が 1 以上のときだけ、`NEWS_OPENAI_COMPAT_MAX_TOKENS_PARAM` の名前で送ります。
- 構造化出力: `schema`(`response_format` の `json_schema`、strict)から始め、HTTP 400・422・501 でエラーの本文が response_format・json_schema・json_object・schema・structured output・guided_json・grammar に触れているときだけ `json_object`(スキーマを指示文に入れる)→ `prompt`(`response_format` なし)と切り替えます。切り替えた方式は、その方式でスキーマに合う JSON を受け取れたときだけ、接続先とモデルごとにプロセス内で覚えます。
- ほかの HTTP エラーは送り直さず、原因が分かれば説明を付けます(401・403 は API キー、出力の上限の引数、`reasoning_effort`、文脈長の超過、モデルが無い・404、429、5xx)。応答の本文は利用者向けのメッセージには出しません。
- 期限: `NEWS_OPENAI_COMPAT_TIMEOUT` は 1 回の呼び出し全体(送り直しを含む)の上限で、要求は別のスレッドで動かし、期限で待つのをやめます。時間切れ・接続失敗の後は、その接続先を `min(600, max(60, TIMEOUT))` 秒呼び出さずにすぐ失敗にするので、`run_cycle()` の各段階が止まったサーバーを 1 回ずつ待つことはありません(HTTP のエラーでは控えない)。
- 応答: `choices`・`message` の形が不正なら失敗、`finish_reason = length` は打ち切り、`content_filter`・`refusal` は拒否として扱います。本文はまずそのまま JSON として読み、読めなければ最初の `{`・`[` より前の思考(`<think>…</think>`)、コードフェンス、前後の説明を除いて取り出します。スキーマで最低限の検査(型・必須・列挙・余分なキー。整数の文字列は直す)をし、`json_object`・`prompt` のときは文字列の null を空文字、配列の null を空の配列に直します。応答は 8MiB までです。
- 安全: 接続先は管理者が決めるもので、多くはサーバー自身・LAN・Tailscale 上にあるため netguard は掛けません(掛けると Ollama などに届かない)。代わりに、http(s) のみ・ユーザー名とクエリは不可(設定時)、リダイレクトを追わない(3xx はエラーで、リダイレクト先には何も送らない)、API キー(利用者本人のもの)は接続先の `/chat/completions` にだけ付ける、平文の http の接続先では環境変数のプロキシを使わない(`trust_env=False`)、とします。管理画面に出すのはホストとポートだけです。モデルの出力はスキーマで検査した JSON の値としてだけ使います。
- Ollama の文脈長: Ollama の既定の文脈長は VRAM に応じて決まり(24GiB 未満なら 4k)、OpenAI 互換 API からは要求ごとに変えられません。AI 判定(`NEWS_AI_BATCH_SIZE` 件ずつ + 興味プロファイル)・本文の翻訳・要点では足りず、入力が切り詰められて JSON にならないことがあります(エラーにならない場合もある)。Ollama のサービスに `OLLAMA_CONTEXT_LENGTH=32768` を設定するか、Modelfile に `PARAMETER num_ctx 32768` を書いて `ollama create` したモデルを `NEWS_OPENAI_COMPAT_MODEL` にします。16k 以上(できれば 32k)が目安で、VRAM が足りなければ `NEWS_AI_BATCH_SIZE` を小さくします。
- ページ監視の時間の上限: ページ監視の読み取り方を AI で作るときは、`NEWS_OPENAI_COMPAT_TIMEOUT`(既定 300 秒)に関係なく、購読の追加では最長でおよそ 65 秒、定期取得ではおよそ 125 秒(ページの取得・解析にかかった時間を除いた残り)しか待ちません(「ページ監視」)。CPU だけで動かす Ollama など遅いモデルでは間に合わないことがあり、そのときはページの構造からの推定だけになります(使った枠は返します)。
- 制限: ストリーミングは使いません。期限で待つのをやめた要求はサーバー側では止まりません。学習した方式と控える期間はプロセス内だけです。Web 検索は使えません。

### Discord・Slack の Incoming Webhook

記事の共有で、利用者が登録した Webhook の URL に `POST` します(「記事の共有」)。Discord は `{"content": ..., "allowed_mentions": {"parse": []}}`、Slack は `{"text": ...}` です。HTTP 401・403・404 は「Webhook が無効です」、429 は送信先の回数制限、5xx は送信先の障害の説明に変え、応答の本文は出しません。時間切れは 504、接続の失敗は 502 で返します。

### 通知サービスと CISA KEV

| 送り先 | 窓口 | 認証 | 送り方 |
|---|---|---|---|
| ntfy | トピックの URL のルート(例 `https://ntfy.sh/`) | 任意で `Authorization: Bearer <アクセストークン>` | JSON の POST(「要注意の脆弱性の通知」) |
| Discord | Webhook の URL(`https://discord.com/api/webhooks/…`) | URL に含まれる | JSON の POST |
| Slack | Incoming Webhook の URL(`https://hooks.slack.com/services/…`) | URL に含まれる | JSON の POST |
| CISA KEV | `NEWS_KEV_URL`(既定は CISA の JSON) | なし | GET |

ntfy の公開サーバー(ntfy.sh)のトピックは、名前を知っている人なら誰でも読めます。通知サービスの料金や制限はコードでは確かめていません(未確認)。

## 試験

### 実行方法

```bash
pip install -r requirements.txt pytest
python -m pytest
```

### 外部との通信の差し替え

- フィードと記事ページは、`conftest.py` の `feed_server`(127.0.0.1 で動く `ThreadingHTTPServer`)が配信します。そのため `settings` フィクスチャは `allow_private_fetch=True` にし、あわせて `ai_enabled=False`・`background_jobs=False` にして、データは一時ディレクトリに置きます。
- Claude API は、`client=` 引数に偽のクライアント(`SimpleNamespace` で `messages.create`・`messages.stream` を模したもの)を渡すか、`recommend._client` を差し替えます。
- DeepL・Google 翻訳・OpenAI・Gemini は、`translators.http_client` を `httpx.MockTransport` を使うクライアントに差し替えます。
- Web 検索は、`websearch._spawn` を差し替えてその場で実行するか、開始したことだけを記録します。
- フィードの自動発見は、`discover._transport` を `httpx.MockTransport` に差し替えます。復元の試験では `backup.service_active` を差し替えます。
- 名前解決は `netguard.socket.getaddrinfo` や `netguard.check_host` を差し替えて確かめます。`serve` の試験では `uvicorn.run` を差し替えます。
- 要注意の脆弱性の通知は、`notify.run()`・`notify.send()` の `client=` に `httpx.MockTransport` を使うクライアントを渡します。CISA KEV は、試験の中で 127.0.0.1 に立てた HTTP サーバーの URL を `kev_url` に渡します(`settings` フィクスチャは `kev_url` を空にして、取りに行かない)。
- 画面と API は FastAPI の `TestClient` で試します。
- OpenAI 互換 API は `httpx.MockTransport` と、127.0.0.1 で動かす試験用のサーバー(遅い応答・リダイレクト)で試します。ページ監視の AI は偽のクライアント、Discord・Slack は `MockTransport` です。
- 同時に送る試験(ログインの失敗の予約)は、実際のスレッドと `threading.Barrier` で送ります。

### 各ファイルが確かめること

| ファイル | 確かめること |
|---|---|
| `test_flow.py` | 広告判定と HTML の掃除、OPML の取り込み(重複・スキップ・実体の拒否)、取得からおすすめ・画面・本文取得・OPML 書き出しまでの一連の流れ、利用者の分離と管理者による発行、ログインのロック、偽の Claude による AI 判定、favicon、スクロールでの既読、列の追加のマイグレーション、言語判定、見出し・本文の翻訳と上限、API キーなしの翻訳、すべて既読にする、`rename-user` |
| `test_later.py` | あとで読むの順番とまとめ読み、読み終えた・外す・入れ直す、利用者ごとの分離と保持期間を過ぎても残ること、`starred_at` の移行、URL 一覧の書き出しと一括削除 |
| `test_opml_export.py` | OPML の書き出し(フォルダの往復、題名の補い、特殊文字のエスケープ、ASCII のファイル名、日本語のユーザー名でのダウンロード、購読が無いときにボタンを出さない) |
| `test_proxy.py` | `normalize_root_path()`、アプリのパスと重なる接頭辞の拒否、`_safe_next()`、ルートでの配置、サブパスでの配置(接頭辞を外す・外さない転送の両方)、`NEWS_HOST`・`NEWS_PORT` の読み込み、`serve` の引数の優先 |
| `test_security.py` | 公開アドレスの判定、本文取得とフィード取得での内部アドレス・内部へのリダイレクトの拒否、大きすぎるフィード、http(s) でないリンクを保存しないこと、`http_url` フィルター、パスワード変更でほかのセッションを消すこと、CSRF トークンの照合、存在しないユーザーでもハッシュを計算すること、UTF-16 の OPML の DOCTYPE の拒否、名前解決できないときの扱い |
| `test_translators.py` | 翻訳サービスの選択、DeepL・Google 翻訳(長い本文の分割)・OpenAI・Gemini の呼び出し、エラーの表示、設定画面の翻訳エンジン欄、`split_html()` の順序 |
| `test_vuln.py` | 脆弱性の判別、CVE・CVSS・深刻度・悪用の抽出、日ごと・CVE ごとのまとめ、画面を含む一連の流れ、AI 補足、キーや利用者がいないときに AI 補足をしないこと、列の追加のマイグレーション |
| `test_thumbs.py` | サムネイルの候補の選び方(enclosure・http・動画と計測用ホストの除外、og:image)、縮小(WebP、大きさ、EXIF を残さないこと、小さい・細長い・画素数の多すぎる・画像でない・ほかの形式の拒否、返ってこない子プロセスの停止、子プロセスの制限)、保存と再利用・none と failed の記録と取り直し・ファイルが消えたときの取り直し、内部アドレスへの取得の拒否、`/thumb/{id}` の認可と応答ヘッダー・NO IMAGE への転送(サブパスでも)、一覧の表示と設定のオン・オフ、使われない画像と容量の上限の削除、`noimage.svg` に外部の参照やスクリプトが無いこと |
| `test_websearch.py` | 検索結果に出た URL だけを保存すること、開始の条件(間隔と 24 時間の上限)、失敗の記録と再試行、中断した記録を閉じること、トップページの欄・状態 API・開く/閉じる操作、API キーがないとき使えないこと、列の追加のマイグレーション |
| `test_maintenance.py` | ユーザー名の確認(管理画面・CLI、既存の日本語名のログイン)、未ログイン・パスワード変更前の API の 401・403(サブパスを含む)、裏の処理の参照の保持と例外の記録、期限切れのセッション・古い記録の削除 |
| `test_search.py` | 見出し・本文・短い語の検索、記号を含む語、利用者ごとの範囲、記事の更新と削除への索引の追従、ページ送り、既存の記事の索引作成、FTS5 が無いときの簡易検索、検索語の分け方 |
| `test_mute.py` | 一覧・未読数・おすすめから外すこと、利用者ごとの分離、Web のおすすめ、語の上限と条件、新しい記事と記事の削除への追従 |
| `test_summary.py` | 要点の保存と再利用、短い本文・長い本文・取得した本文、24 時間の上限と機能が無効のとき、拒否でも上限に数えて保存しないこと、要点の整形、API と画面 |
| `test_cluster.py` | 日本語・英語の同じ話題の判定、同じ会社の別の話題、数字の違い、短い見出し、見出しの訳での判定、`cluster.assign()`(脆弱性・広告を除く)、トップページでのまとめ(両方を購読しているときだけ、設定でオフ、おすすめとのまとめ) |
| `test_offline.py` | `/sw.js` の配信(ルートとサブパス)、ログアウトで保存したものを消すこと、`/api/offline/later` の順番と上限、まとめて取得するときに既読にしないこと |
| `test_ai_usage.py` | Claude の呼び出しとトークン数の記録、usage が無いときの記録、記録の失敗で機能を止めないこと、記録の対象外の呼び出し、機械翻訳の文字数と見出しの翻訳、OpenAI・Gemini、Web 検索の回数、単価表、日本時間の日付での期間と利用者別の集計、古い記録の削除、管理者だけに表示すること |
| `test_backup.py` | gzip の複製と権限、WAL に残った分を含むこと、世代の管理、`NEWS_BACKUP_KEEP=0` での自動バックアップ、CLI の `backup`・`backups`、復元前の退避、サービスが動いているときと DB を使っているときの復元の拒否、壊れたファイルの拒否、失敗の記録と表示、管理画面の最後のバックアップと古すぎる警告 |
| `test_discover.py` | フィードかどうかの判定、`<link rel="alternate">`(相対 URL、`<base href>`、リダイレクト後)、複数の候補、よくある場所、見つからないときと HTTP エラー、内部アドレス(リダイレクト先・候補を含む)の拒否、ページの大きさの上限、購読の追加画面(候補の選択、取得できないときにそのまま登録) |
| `test_db_rowcount.py` | `Database.execute()` が DELETE・UPDATE では変更した行数、INSERT では追加した行の id を返すこと |
| `test_search_mute_fixes.py` | 監査後の修正: 英字以外や短い語でも大文字小文字・全角半角を区別しない検索、索引の作り直しと大きさ、FTS5 が無い SQLite での動作、ロック待ちで画面をエラーにしないこと(ミュート・脆弱性の判定)、ミュート件数、空白を含むミュート語、AI 判定から外すこと、検索語の数の上限の表示 |
| `test_ai_limits.py` | 要点(AI)と本文の翻訳で、要求が重なっても 1 日の上限を超えないこと、同じ記事で API を 1 回だけ呼ぶこと、失敗したときの取り消し、1 人あたりの同時実行の上限、設定値の読み込み |
| `test_backup_fixes.py` | 監査後の修正: 復元するファイルの探し方と読めないときの案内、置き場所の所有者を変えないこと、読めない置き場所の表示、空き容量の確認、残りファイルの掃除、復元でセッションとログインの確認待ちを消すこと、パスに記号を含む場合、ユニットの検証 |
| `test_discover_fixes.py` | 監査後の修正: 先頭だけでは判定できないフィード、判断できない内容をそのまま登録すること、形式の正しくない URL、待ち時間の上限、`feedparser` にファイル名として渡さないこと |
| `test_offline_sw.py` | Service Worker(Node で読み込む): 保存した一覧のキー、5xx のときの保存分の表示、ログイン画面への転送・401 で保存分を出さずに消すこと、30 日の期限、版番号の有無による静的ファイルの扱い、`base.html` の `?v=` がそろっていること |
| `test_fetch_local_file.py` | フィードの本文がサーバ上のファイルのパスだけのとき、そのファイルを読み込まないこと |
| `test_feedcleanup.py` | 整理の候補の条件(取得できない・更新なし・読んでいない、開いた・あとで読む・興味ありの扱い、スクロールでの既読を数えないこと、期間外の記事、件数の下限、購読したばかりのフィード、記録を始めてからの待ち、ミュート、同じニュースの補足、利用者ごとの分離)、「残す」、「開いた」記録(記事画面・元記事・保存のための取得・スクロール既読・CSRF・404・401)、設定画面と解除後の戻り先 |
| `test_notify.py` | 通知先の検証、Discord・Slack の書式とメンションのエスケープ、ntfy の送り先とトークン、`NEWS_BASE_URL` の検証、送る対象(悪用あり・緊急・重要、通知を始める前の記事、既読、ミュート)、二度送らないこと、24 時間の上限、失敗の記録と送り直しの待ち、KEV での「悪用あり」、内部アドレスへの送信の拒否、KEV の取得(1 日 1 回、壊れた一覧、内部アドレス)、設定画面(CSRF、URL を画面に出さない、空欄で保存、トークン、テスト送信の間隔、機能が無効のとき) |
| `test_history.py` | 履歴(自分の既読だけ・新しい順・開いた記事・購読解除で消える・ページ送り)、「すべて既読」の取り消し(自分の記録だけ、事前に既読だった記事・他人の既読は変えない、CSRF、外部の `next`、2 回目は不可、24 時間で期限切れ)、20 件の保持と 7 日での削除 |
| `test_display.py` | 表示の設定の保存と `<html>` の属性・`color-scheme`、ほかの利用者に影響しない、不正な値・欠けた値・CSRF なしの拒否、DB の不正な値は既定値 |
| `test_watch_related.py` | 注目語(タグ・おすすめの先頭・件数の上限・ミュートの優先・追従)、ローカル判定の理由、関連記事(購読外・同じまとまり・ミュート・広告の除外、FTS5 なし、保持期間、エスケープ、オフライン取得、3,000 件での速さ) |
| `test_later_add.py` | URL の追加(GET で状態を変えない、CSRF、取得と抽出と無害化、重複、入れた人だけに見える、SSRF、404・HTML 以外・5xx・時間切れ、1 時間の上限、`share_target`、`NEWS_ROOT_PATH`、保持期間) |
| `test_later_add_isolation.py` | ほかの利用者のフィードの記事の URL を入れても内容が見えず応答も変わらないこと、以前の版の移行、利用者の削除、孤立した行をフィードの記事に使い回さないこと、DNS rebinding(接続先の確認)、環境変数のプロキシ(httpx の判定と一致すること)、重なった `Content-Type` |
| `test_share.py` | Webhook の URL の検査、伏せ字とログ、Discord のメンションの抑止と書式のエスケープ、Slack のエスケープ、SNS のリンク、Mastodon のサーバー名、CSRF、他人の共有先、見えない記事、回数制限、リダイレクトを追わない、netguard、DB の改ざん |
| `test_passkey.py` | 試験用のソフトウェア認証器で、設定値の解釈、登録(本人確認・CSRF・セッションへの結び付け・重複・上限)、ログイン(1 回だけのチャレンジ、origin・RP ID・UV・userHandle・署名・署名回数・無効な利用者・RP ID の変更)、削除と他の端末のログアウト、管理者による削除、CLI |
| `test_twofa.py` | HOTP・TOTP の試験ベクトル、再利用の拒否、QR の SVG、秘密鍵の暗号化、リカバリーコード、有効化と解除、ログインの 2 段階目(Cookie・期限・試行の上限・ロック・CSRF・`next`)、管理者による解除、`reset-2fa`、鍵の後からの設定 |
| `test_cycle1_auth.py` | 監査後の修正: 別のサイトからの送信の拒否(`Sec-Fetch-Site`・`Origin`、プロキシ配下でのオリジンの判定、GET の画面遷移は通すこと)、署名の無い・合わないお知らせを表示しないこと(セッションへの結び付け、`/admin` の仮パスワードの偽装)、長すぎるユーザー名・パスワードを照合も記録もしないこと、送信元ごとのログイン失敗の制限(429、IPv6 の /64、記録の上限)、ロック中の試行でロックが延びないこと、ログインし直したときに古いセッションを消すこと(パスワード・2 段階目・パスキー) |
| `test_auth_hardening.py` | 同時の推測でもロックまでに 5 回だけ確かめること、確認待ちは利用者ごとに 1 つ、ロックの延長と戻り、失敗のお知らせ、管理者の本人確認(アカウントの発行・有効と無効の切り替えを含み、ロック中は受け付けない)、設定の確認待ちとセッションの結び付き、パスワード変更の誤りのロック、`unlock-login` |
| `test_ai_keys.py` | 利用者ごとの API キー: 暗号化(利用者・サービスの入れ替え、鍵の変更・消失、鍵ファイルの権限とリンク)、キーがデータベース・画面・ログ・`Settings` の表示に出ないこと、登録・変更・削除の本人確認と CSRF、入力の検査、画面の操作・定期処理のどれも本人のキーだけを使うこと(購読していない記事には使わない、使った件数の少ない人から使う)、キーの無い利用者の表示、キーのエラーの記録、以前の版の全体のキーと翻訳サービスの選択の移行、`import-ai-keys` |
| `test_openai_compat.py` | 設定の既定と検証、要求の形と利用量、構造化出力の方式の切り替えと記憶、関係の無いエラーで切り替えないこと、壊れた応答、JSON の取り出し、期限と控える期間、リダイレクトを追わない、API キーを接続先にだけ送る、要点・脆弱性・AI 判定・翻訳の経路、Web 検索が Claude だけ、画面の表示と概算費用 |
| `test_pagefeed.py` | 推定(一覧・カード・`dl`・表)、ルールの検査、日付と文字コード、AI の骨格と部品、取得のたびの確認と作り直し、AI の上限、定期取得との統合、画面・CSRF・利用者の分離、OPML |
| `test_pagefeed_audit.py` | 重い式・すり抜ける式の拒否、要素数の上限、子プロセスの時間切れ、ページ処理の時間切れでロックを放すこと、連続性の誤判定とメンテナンス画面でルールを捨てないこと、仮のルール、フィードへの切り替え、OPML の `kiji-page`、AI の上限の数え方、HTML 以外、骨格の無害化、同時購読 |
| `test_pagefeed_audit2.py` | AI の呼び出しに残り時間を渡すこと(Claude・OpenAI 互換 API)、時間が足りなければ AI を呼ばないこと、AI の時間切れで枠を返すこと、時間切れで見捨てたスレッドが読み取り方を変えないこと、子プロセスとの通信の異常と終了した子の回収、子プロセスが空かないときにエラーにしないこと、切り替えられない URL を取得の前に断ること |
| `test_ui_misc_fixes.py` | Discord・Slack に送る URL のエスケープと 2,000 文字、戻り先のクエリと `#`、語の保存の回数制限と小分けの作り直し、設定の目次の順とラベル、管理画面の表の包み |
| `test_python_support.py` | 対応する Python の版: `requirements.txt` の Pillow が 1 つの版だけであること、`install.sh` が新しい Python から探し 3.11 未満を使わないこと、仮想環境の Python の版が違えば作り直して前のものを `venv.old` に残すこと(同じ版なら作り直さない) |
| `test_version.py` | `INSTALL_INFO.json`・`running.json` の読み書きと不正な内容の無視、プロセスの生存の判定(PID の再利用を含む)、`version` サブコマンドの表示と終了コード、設定画面・管理画面の版の表示(ログイン画面には出さない)、ファイルが入れ替わったときの再起動の警告 |
| `test_cycle1_net.py` | 監査後の修正(外部への接続): 接続時の接続先の確認(DNS rebinding で内部に接続しないこと、ポートの開閉で結果が変わらないこと、TLS の SNI と証明書の検証がホスト名のままであること、環境変数のプロキシの割り当て、httpx の内部の作りが変わっていないこと)、IPv4 を埋め込んだ IPv6 などの判定、`Accept-Encoding` の固定と圧縮爆弾、フィード・本文・KEV・通知の全体の時間切れ、通知の応答の大きさ、本文の抽出でイベントループを止めないこと、失敗した本文を 10 分は取り直さないこと、Google 翻訳の API キーと Webhook の URL をログに出さないこと(コマンドラインも)、OPML の URL の検査・件数の上限・名前を共有の行に書かないこと |
| `test_cycle1_robust.py` | SQLite の整数に入らない番号で 500 にしないこと(404 と警告のログ)、ページ番号の上限、`?undo=` の範囲外の値、JSON でない本文・型の違う値の 400(記事の状態・既読・共有・パスキー)、追加のときの表示名を `feeds.title` に入れないこと、ログインした利用者への応答の `Cache-Control`、URL で入れたページの公開日の時差、おすすめの記事を 2 ページ目以降の一覧に出さないこと |
| `test_cycle1_isolation.py` | フィードの記事の行の分離: 別のフィードが同じ URL を名乗っても記事の内容(訳・本文を含む)が見えないこと、先に偽の内容で登録しても本物のフィードの購読者に見せられないこと、内容がすべて同じときだけ行を共有すること、同じフィードの同じ URL は 1 件のままであること、以前の版の行への `url_base` の補完、同じ URL の記事の一覧でのまとめ・既読の連動(購読しているフィードの行だけ)、まとまりの判定を URL でつながないこと(ほかの利用者のフィードが URL を名乗っても別々の話題がまとまらない・見えない記事の見出しの手がかりにならない)、URL からの追加と Web のおすすめでの照合 |
| `test_cycle1_round2.py` | 再監査後の修正: 読んだ記事と同じ URL の新しい行が既読で始まること、ダイジェストの既読の連動、検索・ミュートした記事・履歴で同じ URL の記事を 1 件にまとめること、関連記事に同じ URL の記事を出さないこと、整理の候補での別の行の「開いた」の扱い、「すべて既読にする」の件数、接続先のアドレスの並べ方、名前解決の資源の不足、別のサイトからのフォーム送信への HTML の 403、戻り先の長さとサロゲート |
| `test_cycle2_paging.py` | 未読の一覧の「次へ」が、読んで減った分を飛ばさないこと(公開日時が同じ記事を含む)、以前の形の URL、一覧の並び順の設定(古い順、知らない値・欄の無い送信では変えない)、おすすめが 1 ページ目だけに出て続きのページの一覧にも重ならないこと、形の違う `after` を無視すること |
| `test_infinite_scroll.py` | 無限スクロールの続き(`fragment=1`)を最後まで読み込むと、未読・すべて・新しい順・古い順のどれも各記事がちょうど 1 回ずつ出ること、読み込みの合間に既読にしても飛ばさないこと(公開日時が同じ記事を含む)、新着が届いても重ねないこと、あとで読む・履歴・フォルダ・フィードの一覧、続きには行だけを入れ(枠・おすすめ・脆弱性カード・フォームなし、Web 検索を始めない)おすすめの記事を出さないこと、ログインが要ること、JavaScript 無効のための「次へ」が同じ位置で残ること、最後のページに続きの URL が無いこと |
| `test_cycle3_paging.py` | 「あとで読む」(読み終えて減っても飛ばさない)と履歴(読んで増えても重ねない)の「次へ」、日時の無い記事が抜けないこと、すべての記事・広告の一覧も位置で続けること(v0.1.37 から) |
| `test_cycle2_stories.py` | 同じ話題のまとめを利用者に見える記事どうしで確かめること(見えない記事だけを挟んでつながる記事はまとめない、見える記事なら一覧に無くてもつなぐ)、ダイジェスト・関連記事・整理の候補での同じ扱い |
| `test_cycle2_ai_dedupe.py` | 同じ URL の記事を AI で 1 回だけ採点して結果を共有すること、あとから増えた行に結果を写すこと、24 時間の件数の数え方、ほかの利用者の結果を写さないこと |
| `test_cycle4_lists.py` | おすすめを含めて既読にしながら続きを最後まで読み込んでも、「次へ」で送っても、どの記事もちょうど 1 回ずつ出ること、続きの URL の `picked` とその誤った値、「興味なし」を同じ URL の別のフィードの行にそろえ、学習では 1 回だけ数えること、後から足した行のボタンと j/k の枠の作り |
| `test_cycle4_store.py` | 消した記事(日時の無い記事、未来の日時、ページの監視)が戻らないことと、出し直した記事は取り込むこと、消した記録の削除、分けて消すこと、HTML の掃除の間に書き込みのロックを持たないこと、書き込みを待つ間に画面全体を止めないこと、サムネイルの空き容量不足・子プロセスの失敗の取り直し、広告リンクの文字を残すこと、索引と統計 |
| `test_mcp.py` | MCP のトークン(発行・失効・期限・無効な利用者)、誤ったトークンと回数の制限、別のサイトからの送信と無効のとき、両方の世代の版の取り決めとヘッダーの照合、ツールと利用者間の分離、書き込みの許可、ミュート、ダイジェスト、設定画面と本人確認、期限切れの削除、サブパス |
| `test_oauth.py` | OAuth のメタデータと 401、許可の要求の確認(許可していないクライアント、戻り先、PKCE、スコープ、resource)、許可・拒否と本人確認(2 段階認証を含む)、トークンの発行・更新・使い回しの検出・期限、利用者間の分離、Claude Code のループバック、接続の上限と取り消し、期限切れの削除、公開の受け口(通すパス、Cookie を捨てる、送信元ごとに数えない、サブパス) |
| `test_mcp_interop.py` | 実際に起動したサーバーに対して、中継スクリプト(両方の世代、HTTP の誤り、リダイレクトとプロキシを使わないこと)と、公式の MCP SDK(入っていれば)の HTTP と stdio のクライアントがつながること |
| `test_security_audit_fixes.py` | 0.1.44 の監査修正(圧縮・XML・HTML の無害化、復元、`kiji.env` の読み取り、OAuth・MCP・パスキーの回数制限、セッションの再発行、翻訳の URL の制限、オフライン保存の CSRF トークンなど) |
| `test_security_audit_followup.py` | 0.1.44 で壊れた動作が戻っていること(Service Worker を通った画面の移動での既読、興味プロファイルの更新、無害な実体宣言のあるフィード、カンマを含む画像の URL、共有の送信元からの正しいトークン、パスワード変更のコード)と、それぞれの守りが残っていること |
| `test_docs.py` | `tools/check_docs.py` の確認(日英の文書の見出しの数、リンク切れ、環境変数の記載、changelog の版番号、ライセンス)がすべて通ること |

### 文書の整合チェック

- `python tools/check_docs.py` で実行します(README・仕様書の日英の見出し数の一致、リンク切れ、環境変数の記載漏れ、changelog の版番号を確かめる)
- 確かめる内容:
  - `README.md`・`README_ja.md`・`README_en.md`・`docs/SPEC_ja.md`・`docs/SPEC_en.md`・`changelog.md`・`AGENTS.md`・`AGENTS-miru.md`・`CLAUDE.md` があること
  - `LICENSE` があり、Apache License 2.0 の本文であること
  - 日本語版と英語版(README・仕様書)で、見出しの階層の並び・表の数・コードブロックの数が同じこと
  - 文書の中の相対リンクの行き先のファイルと、`#` で始まる見出しへのリンクがあること
  - `newsreader/` のコードと `deploy/kiji.env.example` に出てくる環境変数(`NEWS_*` と `*_API_KEY`)が、仕様書の日英両方に載っていること
  - `changelog.md` に今の `__version__` の項目があること
- `--deny 語` を付けると、その語が文書とコードに含まれていないことも確かめます(個人の名前などを公開しないための確認。語そのものはリポジトリに書かずに、実行時に渡します)。

## 版番号と更新の決まり

### 版番号

- アプリの版は `newsreader/__init__.py` の `__version__` です。設定画面・管理画面と `version` サブコマンドに出します(「動いている版の確認」)。版を上げるときは、この 1 か所だけを書き換えます。

### 静的ファイルのキャッシュ対策

- `templates/base.html` で `style.css`・`offline.js`・`app.js` を `?v=<番号>` 付きで読み込みます(現在はすべて `?v=24`)。`templates/later_add.html` の `later_add.js` も同じ番号です。この番号は手で書いた値で、`__version__` とは連動していません。ほかに `?v=` を付けている場所はありません。
- `style.css`・`offline.js`・`app.js`・`later_add.js` を変えたら、ブラウザに古いファイルを使わせないよう、`base.html`(`later_add.js` は `later_add.html`)の該当する `?v=` の番号を上げてください。Service Worker は静的ファイルを `?v=` 付きの URL ごとに保存し、番号が変わると古いものを消します。
- `sw.js` は `/sw.js` から `Cache-Control: no-cache` で配信するので、`?v=` は付けません(ブラウザが更新を確かめます)。

### 変更したときに更新するもの

- 構成やツール仕様を変えたら、`docs/SPEC_ja.md` と `docs/SPEC_en.md` の両方を更新します。
- 開発の記録を `changelog.md` に書きます(版を上げたら版番号も)。
- README を変えるときは `README_ja.md` と `README_en.md` の両方を更新します。
- 環境変数を足したら、`config.py`、`deploy/kiji.env.example`、この文書の「設定」の章をそろえます。
- 列を足したら、`db.py` の `SCHEMA` と `_ADDED_COLUMNS`、この文書の「データモデル」の章をそろえます。表やトリガーを足したときも「データモデル」の章を更新します。
- ルートを足したら、この文書の「画面と HTTP エンドポイント」の表を更新します。
- 変更は `develop` ブランチに入れます。`main` ブランチはリリース専用で、`develop` からのプルリクエストだけを入れます。
- 更新したら `python -m pytest` と `python tools/check_docs.py` を実行します。
