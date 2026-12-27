# kiji — AI がおすすめを選ぶセルフホスト型ニュースリーダー

[English](README_en.md)

登録した RSS/Atom フィードを定期的に取得し、広告記事と広告・トラッキング要素を取り除いたうえで、
利用者ごとに「興味を持ちそうな記事」をトップに並べる Web アプリです。

## できること

- **アカウント管理**: 管理者がアカウントを発行(仮パスワード → 初回ログイン時に変更を強制)。アカウントの発行・有効と無効の切り替え・パスワードの再発行には、管理者本人のパスワード(2 段階認証を使っていればコードも)が要ります。利用者ごとに購読フィード・既読・反応・興味プロファイルが分離されます。
- **フィード購読**: OPML の取り込み・書き出し(Feedly の書き出しに対応)、URL を指定して追加、フォルダ管理。OPML 内で同じフィードが複数フォルダにある場合は 1 件にまとめます。フィードではなくサイトのページの URL を入れると、ページの中やよくある場所(`/feed` など)からフィードを探して登録します(候補が複数あれば選べます)。フィードが見つからないサイトは「ページ監視」で購読できます(下の「フィードの無いサイトを購読する」)。
- **広告の除去**
  - タイトルの「PR」「広告」「Sponsored」などの表記、広告カテゴリ、広告配信元へのリンクで広告記事を判定し、一覧から除外(「広告として除外した記事」から確認可能)。
  - 記事 HTML から script・iframe・広告枠・アフィリエイトリンク・1px のトラッキング画像を除去。
  - 「本文を取得」で元記事ページから本文だけを抽出(ナビゲーション・広告・関連記事を除く)。フィードの要約が短いときは自動で取得します。
- **おすすめ**
  - ローカル判定(常に有効): 興味プロファイルの文章と、利用者の反応(興味あり / 興味なし / あとで読む / 既読)から学習。
  - AI 判定(Claude API キーか OpenAI 互換 API があるとき): 興味プロファイルと最近の反応をもとに記事ごとに 0〜100 点と理由を付け、ローカル判定と組み合わせます。
  - AI の理由が無い記事にも、ローカル判定の理由(「一致: 語A・語B」「よく読むフィード」)を出します。
  - **注目語**: 「設定 → 注目語」に 1 行 1 語で登録すると、その語を含む記事に「注目」の印を付け、おすすめの先頭に最大 6 件置きます(表示しない語のほうが優先)。
  - 「最近の反応から AI で書き直す」で興味プロファイルを更新できます。
- **読みやすい UI**: おすすめカード + 新着一覧、記事リーダー、ダークモード、スマホ対応、キーボード操作(j/k で移動、o で開く、s であとで読む)。記事一覧をスクロールして画面の上に消えた記事は自動で既読になります(設定の「読み方」でオフにできます)。記事一覧はページに分けず、下までスクロールすると続きの記事を読み込んで足していきます(記事を開いてから「戻る」で戻ると、読み込んだ続きと読んでいた位置も戻ります。JavaScript が無効なときは「次へ」でページを送ります)。一覧の並びは、新しい記事からと古い記事からを設定の「読み方」で選べます。「すべて既読にする」で、今見ている一覧(フォルダ・フィードなど)の未読をページをまたいでまとめて既読にできます(フォルダ・フィードの一覧では見出しの横に出ます)。押した直後に出る「元に戻す」で、24 時間以内ならその回の既読を取り消せます。
- **最近読んだ記事**: サイドバーの「最近読んだ」で、既読にした記事(すべて / 記事画面で開いたもの)を新しい順に見返し、行ごとに未読に戻せます。
- **表示の設定**: 「設定 → 表示」で、本文の文字の大きさ・行間・本文の幅と、配色(端末に合わせる / ライト / ダーク)を利用者ごとに選べます。
- **関連記事**: 記事画面の下に、購読しているフィードの中から似た記事を最大 5 件出します(AI は使いません)。
- **あとで読む**: 一覧や記事の画面で しおりのボタン(キーボードは s)を押すと、気になる記事を「あとで読む」に入れておけます。サイドバーの「あとで読む」で、入れた順にまとめて読めます。既読(スクロールでの既読を含む)になっても消えず、記事画面の「読み終えて次へ」か一覧の ✓ で「読み終えた」に移すまで残ります。「読み終えて次へ」は次の記事を続けて開くので、まとめ読みに使えます。入れた記事は保持期間を過ぎても削除しません。「これから読む」「読み終えた」それぞれの一覧で、記事の URL 一覧を 1 行 1 URL のテキストファイルとしてダウンロードでき、「すべて削除」でまとめて外せます(確認あり、記事そのものは消えません)。
- **購読していないページも「あとで読む」に**: ブックマークレット、Android の共有メニュー、iPhone のショートカット、「あとで読む」の一覧の貼り付け欄から、好きなページを入れられます。ページを取得して本文を取り出し、入れた本人にだけ見える記事として保存します(下の「スマートフォンやブラウザから「あとで読む」に入れる」)。
- **共有**: 記事画面の「共有」から、X・Bluesky・Mastodon への投稿画面、リンクのコピー、端末の共有メニューを開けます。設定で登録した Discord・Slack のチャンネル(Incoming Webhook)にも、ひとこと付きで送れます。
- **日本語翻訳**(Claude・DeepL・Google 翻訳・OpenAI・Gemini のいずれかの API キーか、OpenAI 互換 API が必要): 外国語の記事の見出しは取得時に自動で日本語に翻訳し、原題と並べて表示します。本文は記事画面の「日本語に翻訳」で翻訳し、結果を保存して再利用します(本文が変わったら訳し直し)。設定の「読み方」で、見出し翻訳のオフや、記事を開いたときの本文の自動翻訳を選べます。
- **脆弱性まとめ**: 見出しや本文冒頭に「脆弱性」「CVE 番号」「zero-day」「Patch Tuesday」などを含む記事を判別し、通常の一覧・おすすめから外して「脆弱性まとめ」に集めます。日ごと(日本時間)に、同じ CVE 番号の記事を 1 件のトピックにまとめ、悪用あり・緊急(CVSS 9 以上など)のものを先に並べます。ホームには未読数と要注意のトピックを示すカードを出します。Claude API キーがあれば、記事ごとに日本語の一行要約・対象製品・深刻度・悪用の有無を付け、同じ製品の記事もまとめます。フィードを選んだ一覧と「あとで読む」には従来どおり表示され、設定の「読み方」でまとめをやめられます。
- **Web で探すおすすめ**(Claude API キーが必要、既定はオフ): 設定の「Web 検索」でオンにすると、興味プロファイルと最近の反応をもとに、購読していないサイトからも Claude の Web 検索ツールで最近の記事を探し、トップページの「Web で見つけたおすすめ」に出します(購読フィードの記事とは別の欄で、Web の印を付けます)。検索はトップページを開いたときに裏で始まり、ページはすぐ表示して「検索中」の表示を出し、終わったらその欄だけを差し替えます。前回から `NEWS_WEB_SEARCH_INTERVAL_HOURS`(既定 6 時間)たつまでは自動では再検索しません(「今すぐ探す」ボタンを除く)。24 時間あたりの検索回数は利用者ごとに設定でき、サーバー側の上限は `NEWS_WEB_SEARCH_DAILY_LIMIT`(既定 10 回)です。記事の URL は検索結果に実際に出てきたものだけを使い、購読フィードで取得済みの記事は出しません。
- **記事の検索**: 上部の検索窓(どのページでも `/` キーで移れます)で、購読しているフィードの記事を、見出し(原題・訳)と本文の言葉で探せます。空白で区切った言葉をすべて含む記事を新しい順に出し、フォルダで絞り込めます。大文字小文字・全角半角の違いは区別しません。広告と判定した記事と非表示にした記事は探しません。検索用の索引の分、データベースのファイルが大きくなります(「運用」の節)。
- **表示しない語(ミュート)**: 「設定 → 表示しない語」に 1 行 1 語で登録すると、その語を見出しか本文の冒頭に含む記事を、一覧・未読数・おすすめ・脆弱性まとめ・Web で見つけたおすすめから外します(大文字小文字・全角半角は区別しません)。「あとで読む」と検索結果には表示します(検索結果では印が付きます)。外した記事は、一覧の下のリンクから確かめられます。
- **要点(AI)**(Claude API キーか OpenAI 互換 API が必要): 記事画面の「要点(AI)」で、記事の要点を日本語の 3 行にまとめて本文の上に出します(外国語の記事も日本語で)。まとめた要点は保存して全員で再利用し、記事の内容が変わったら作り直します。「設定 → 読み方」で、記事を開いたときに自動で出すこともできます。1 人あたり 24 時間に新しくまとめる件数は `NEWS_SUMMARY_DAILY_LIMIT`(既定 100 件)までです。
- **未読ダイジェスト**: 未読が溜まって読む時間がないときに、サイドバーの「未読ダイジェスト」で、フォルダ(カテゴリ)ごと・話題ごとに未読記事をまとめて読めます。AI 機能(Claude API キーか OpenAI 互換 API)があれば、話題ごとに AI がまとめの記事(見出し・本文・重要度)を書き、重要なトピックを先頭に挙げます。各トピックには元の記事(記事画面と元記事のサイト)へのリンクを付けます。AI が無くても、同じニュースをまとめて見出しで並べます。作るのはボタンを押したときだけで、読んだだけでは既読になりません。AI でまとめるのは 1 人 24 時間 `NEWS_DIGEST_DAILY_LIMIT`(既定 5 回)までです。
- **記事一覧のサムネイル**: 一覧の右側に記事の画像を小さく出します。画像はフィードの画像、無ければ元記事の代表画像(og:image)をサーバーが取ってきて縮小し、サーバーから配信します(ブラウザから元のサイトへは接続しません)。画像の無い記事には、雉のマスコットの「NO IMAGE」を出します。「設定 → 読み方」でオフにできます。
- **同じニュースのまとめ**: 購読している複数のサイトが同じ話題を報じたとき、一覧では最初に報じた記事 1 件にまとめ、「ほか N 件」からほかのサイトの記事も開けます。まとめた記事は、スクロールや「表示中の記事を既読にする」で代表の記事と一緒に既読になります。見出しの似ている度合いで判定するため、まとめ損ねることがあります。「設定 → 読み方」でオフにできます。
- **オフラインで読む**: 「あとで読む」の一覧で「この端末に保存」を押すと、これから読む記事(一覧の順に 100 件まで)を端末のブラウザに保存し、電波がない場所でも読めます。本文が要約だけの記事は、先に元記事から本文を取得してから保存します。オフラインの間は、既読や「あとで読む」などの操作はできません。HTTPS(Tailscale Serve やリバースプロキシ経由)か localhost で開いているときだけ使えます(HTTP で直接開いているときはボタンが出ません)。ログアウトしたとき、ログイン画面を開いたときは、その端末に保存した記事を消します。保存してから 30 日を過ぎた記事はオフラインでは表示しません。
- **OpenAI 互換 API**: Claude の代わりに、Ollama・LM Studio・vLLM・llama.cpp server・OpenRouter などの OpenAI 互換 API で AI 機能(おすすめの AI 判定・興味プロファイルの書き直し・要点・脆弱性の要約・ページ監視)と翻訳を動かせます。手元の GPU で動かせば外部に記事を送りません(Web で探すおすすめは Claude だけ)。
- **フィードの無いサイトの購読(ページ監視)**: RSS の無いサイトでも、記事の一覧のページを定期的に読んで新着を取り込みます。サイトの作りが変わって読めなくなったら、AI(使えるとき)の助けも借りて読み取り方を自動で作り直します。
- **2 段階認証**: 認証アプリ(TOTP)の 6 桁のコードをパスワードに加えて求められます。リカバリーコードと、管理者による解除の手段があります。
- **パスキー**: 指紋・顔認証・PIN で、ユーザー名もパスワードも入力せずにログインできます(HTTPS で開くサーバーで、`NEWS_PASSKEY_ORIGIN` の設定が必要)。
- **AI アプリから使う(MCP)**: Claude Code・Claude Desktop などの AI アプリを MCP(Model Context Protocol)で接続すると、「今日の大事なニュースをまとめて」のような頼みに、AI が kiji の記事を検索・取得して答えます。利用者ごとのアクセストークン(設定画面で発行・失効)で接続し、AI が見られるのはその利用者の記事だけです。claude.ai(ブラウザ)とスマートフォンのアプリからは、nginx などで MCP と OAuth のパスだけをインターネットに公開し、OAuth で接続できます(画面とログインは Tailscale の中のまま。下の「AI アプリから使う(MCP)」「claude.ai とスマートフォンのアプリから使う」)。
- **AI の利用量**(管理者): 管理画面の「AI の利用量」で、Claude・OpenAI 互換 API と翻訳サービスの呼び出し回数・トークン数・Web 検索回数・文字数を、今日・過去 7 日・過去 30 日について、機能別・利用者別に確かめられます。Claude の分は概算費用も出します(OpenAI 互換は単価を設定したとき)。
- **自動バックアップ**: データベースを毎日 1 回バックアップし、新しいものから 7 世代を残します。管理画面に最後のバックアップを表示し、止まっているようなら警告します(「運用」の節)。
- **要注意の脆弱性の通知**: 「設定 → 脆弱性の通知」で ntfy・Discord・Slack のどれかを選んで URL を保存すると、購読しているフィードに、実際に悪用されている脆弱性(記事の記載、AI の判定、CISA の「悪用が確認された脆弱性」(KEV)の一覧)や深刻度「緊急」の脆弱性のニュースが届いたときに知らせます(「悪用ありだけ」にもできます)。同じ CVE 番号のニュースは 1 回だけ、記事の取得のたびにまとめて 1 通で送り、24 時間に知らせるのは `NEWS_VULN_NOTIFY_DAILY_LIMIT`(既定 20 件)までです。アプリで既読にした記事、ミュート語を含む記事は知らせません。「テスト送信」で届くか確かめられます。通知にアプリへのリンクを付けるには `/etc/kiji/kiji.env` に `NEWS_BASE_URL=https://<マシン名>.<tailnet名>.ts.net` を書きます。ntfy.sh の公開サーバーでは、トピック名を知っている人は誰でも通知を読めるので、推測されにくい長い名前にしてください。
- **読んでいないフィードの整理の提案**: 設定の「整理の候補」に、取得できない状態が続くフィード、長く(90 日以上)更新がないフィード、過去 30 日に 10 件以上の記事が届いたのに 1 件も開いていない(あとで読む・興味ありもない)フィードを、理由と一緒に挙げます。「購読を解除」か「残す」(90 日間は候補に出さない)を選べます。自動では解除しません。記事画面や一覧の「元記事を開く」で開いた記事を「読んだ」と数え、スクロールや「すべて既読」で既読にしただけの記事は数えません。元記事を開いた記録は 0.1.23 から取り始めるので、「読んでいない」の判定は更新してから 30 日後に始まります。
- **フィードの状態監視**: 取得失敗が続くフィードは間隔を延ばし、10 回連続で失敗すると「停止」にします(1 日 1 回は再試行)。管理画面で一覧できます。

## 構成

Python 3.11 以上(3.14 で動作を確認)/ FastAPI / SQLite(1 ファイル)。コンテナは使わず、Python の仮想環境と systemd で動かします。
アプリは既定でサーバ自身(127.0.0.1:8000)だけで待ち受け、Tailscale Serve 経由で Tailscale につないだ端末からだけ HTTPS で開けます(インターネットには公開しません)。待ち受けるアドレスとポートは設定で変えられます([待ち受けアドレスを変える](#待ち受けアドレスを変える))。

| 場所 | 内容 |
|---|---|
| `/opt/kiji/app` | プログラム(更新時に入れ替え、直前の版は `app.old`) |
| `/opt/kiji/venv` | Python 仮想環境(Python の版が変わると作り直し、前のものは `venv.old`) |
| `/etc/kiji/kiji.env` | 設定(API キーなど) |
| `/var/lib/kiji/news.db` | データ(SQLite) |
| `/var/lib/kiji/backups` | 毎日のバックアップ |
| `/var/lib/kiji/thumbs` | 記事一覧のサムネイル(縮小した画像。消しても次に表示したときに取り直します) |
| `/etc/systemd/system/kiji.service` | サービス定義(実行ユーザー `kiji`) |
| `/etc/systemd/system/kiji-backup.service` / `kiji-backup.timer` | 毎日のバックアップの定義とタイマー |
| `/usr/local/bin/kiji-admin` | 管理コマンド |

## VPS への設置手順

前提: systemd で動く Linux(Ubuntu 22.04 以降など)、Tailscale 導入済み。Tailscale の管理画面で MagicDNS と HTTPS 証明書を有効にしておきます。

### 1. 必要なパッケージ

```bash
sudo apt install python3 python3-venv curl
```

### 2. 設置

```bash
tar xzf kiji-<版>.tar.gz     # git でリポジトリを取得した場合は不要
cd kiji
sudo bash deploy/install.sh
```

スクリプトは次をまとめて行います。

- システムユーザー `kiji` の作成、`/opt/kiji` へのコード配置と仮想環境の作成
- `/etc/kiji/kiji.env` の作成(初回のみ)
- systemd サービス `kiji` の登録と起動
- 毎日のバックアップのタイマー `kiji-backup.timer` の登録と、バックアップの置き場所 `/var/lib/kiji/backups` の作成
- 管理者アカウント `admin` の作成(初回のみ。仮パスワードが表示されます)と、初期の興味プロファイルの設定
- `tailscale serve --bg 8000` による公開(表示された `https://<マシン名>.<tailnet名>.ts.net` を開きます。Tailscale が無ければこの手順は飛ばします)

### 3. ログインして購読を取り込む

表示された URL を開き、`admin` と仮パスワードでログインして新しいパスワードを設定します。
「設定 → 取り込み・書き出し」で Feedly から書き出した OPML を取り込みます。購読中のフィードは同じ場所(または「購読フィード」欄の「OPML で書き出す」)から、フォルダ構成つきの OPML としてダウンロードでき、ほかの RSS リーダーに移せます。
「設定 → 興味プロファイル」には見本(`deploy/profile.txt`、架空の例)が入っているので、自分の関心に書き換えてください。

### 4. AI の設定(任意)

`/etc/kiji/kiji.env` の `ANTHROPIC_API_KEY=` に Claude API キーを設定し、`sudo systemctl restart kiji` を実行します。
空のままでもローカル判定だけで動きます。

Claude の代わりに OpenAI 互換 API(Ollama など)を使うときは、接続先とモデル名を書きます(Ollama の例)。

```bash
NEWS_AI_PROVIDER=openai_compat
NEWS_OPENAI_COMPAT_BASE_URL=http://127.0.0.1:11434/v1
NEWS_OPENAI_COMPAT_MODEL=<モデル名>
# NEWS_OPENAI_COMPAT_API_KEY=   # キーが要るサービス(OpenRouter など)だけ
```

- Ollama は既定の文脈長が短いことがあり、そのままでは AI 判定や本文の翻訳で入力が切り詰められます。Ollama のサービスに `OLLAMA_CONTEXT_LENGTH=32768` を設定する(`sudo systemctl edit ollama` で `[Service]` に `Environment="OLLAMA_CONTEXT_LENGTH=32768"`)か、Modelfile に `PARAMETER num_ctx 32768` を書いて作ったモデルを使ってください。
- 手元の GPU では時間がかかるので、待ち時間は既定で 300 秒(`NEWS_OPENAI_COMPAT_TIMEOUT`)です。JSON スキーマに対応しないサーバーでは、自動で別の方式に切り替えます。
- ページ監視の読み取り方を AI で作るときだけは、この設定に関係なく、購読の追加でおよそ 65 秒、定期取得でおよそ 125 秒までしか待ちません。CPU だけで動かすような遅いモデルでは間に合わず、ページの構造からの推定だけになることがあります(そのときは AI の回数に数えません)。
- 接続先は LAN や Tailscale 上のサーバーでもかまいません(フィード取得の内部アドレスの禁止はここには掛けません)。翻訳にも使うときは、管理者が「設定 → 読み方 → 翻訳エンジン」で「OpenAI 互換」を選びます。
- Web で探すおすすめは Claude でだけ使えます。ほかの設定は `deploy/kiji.env.example` の `openai_compat` の節を見てください。

翻訳だけなら Claude 以外のサービスも使えます。`DEEPL_API_KEY`・`GOOGLE_TRANSLATE_API_KEY`・`OPENAI_API_KEY`・`GEMINI_API_KEY` のうち使うものを
`/etc/kiji/kiji.env` に追記して再起動し、管理者が「設定 → 読み方 → 翻訳エンジン」で選びます(全員共通)。
書き方は `deploy/kiji.env.example` を参照してください(既存の `kiji.env` は更新時に上書きされないので、手で追記します)。

### 5. 利用者を追加する

管理画面の「アカウント」で発行します。仮パスワードは発行直後の画面にだけ表示されます。
相手の端末も同じ Tailscale ネットワークにつなぐ必要があります(Tailscale の共有機能で招待できます)。

## 使い方のヒント

### 2 段階認証

- 「設定 → 2 段階認証」で「設定を始める」を押し(パスワードが必要)、表示された QR コードを認証アプリ(Google Authenticator・Microsoft Authenticator・1Password など)で読み取り、6 桁のコードを入れると有効になります。
- そのとき表示されるリカバリーコード 10 個は一度しか表示されません。印刷するなどして安全な場所に保管してください。認証アプリが使えないときは、コードの代わりにリカバリーコード(各 1 回だけ使える)でログインできます。
- 認証アプリもリカバリーコードも失ったときは、管理者が管理画面の「2 段階認証を解除」で解除できます(管理者本人のパスワードが必要)。管理者自身が締め出されたときは、サーバーで `sudo kiji-admin reset-2fa <ユーザー名>` を実行します。
- パスワードや確認コードを何度も間違えるとログインがロックされ、続けるとロックの時間が長くなります(最大 24 時間)。急いで解除するときは `sudo kiji-admin unlock-login <ユーザー名>` です。
- `/etc/kiji/kiji.env` に `NEWS_SECRET_KEY`(例: `openssl rand -base64 32` で作った値)を設定すると、2 段階認証の秘密鍵をデータベースの中で暗号化します。設定した後に変えたり消したりしないでください(全員のコードを確かめられなくなります)。

### パスキー

- 使うには、HTTPS とホスト名で開けるようにして、`/etc/kiji/kiji.env` の `NEWS_PASSKEY_ORIGIN` にそのアドレスを書き、`sudo systemctl restart kiji` で再起動します。IP アドレスや http(localhost 以外)では使えません。
- Tailscale Serve で開いているなら、Tailscale の管理画面の DNS で MagicDNS と HTTPS Certificates を有効にし、サーバーで `tailscale serve` を設定すると、`https://<マシン名>.<tailnet 名>.ts.net` で開けます。この場合は `NEWS_PASSKEY_ORIGIN=https://<マシン名>.<tailnet 名>.ts.net` です(HTTPS の証明書を発行すると、マシン名が公開の証明書の記録(Certificate Transparency)に載ります)。
- 設定は `sudo kiji-admin passkey-check` で確かめられます。
- 「設定 → パスキー」で、現在のパスワード(2 段階認証を使っていればコードも)を入れて「パスキーを追加」を押し、端末の案内に従います。使う端末やパスワード管理アプリごとに追加できます。
- ログイン画面の「パスキーでログイン」を押して、登録したパスキーを選ぶとログインできます。端末での本人確認(生体認証・PIN)が必要なので、2 段階認証のコードは求めません。パスワードでのログインもそのまま使えます。
- 端末をなくしたら、別の端末からログインして、そのパスキーを削除してください(現在のパスワードが必要です。この端末以外のログイン状態も解除されます)。管理者は管理画面の「パスキーを削除」で、サーバーでは `sudo kiji-admin reset-passkeys <ユーザー名>` で、利用者のパスキーをすべて削除できます。
- パスキーは `NEWS_PASSKEY_ORIGIN` のホスト名に結び付きます。アドレスを変えると、登録したパスキーは使えなくなります(登録し直してください)。

### スマートフォンやブラウザから「あとで読む」に入れる

- 「あとで読む」の一覧の上の「ブックマークレット・共有から追加」(`/later/add`)を開くと、案内とブックマークレットが出ます。ブックマークレットをブックマークバーにドラッグしておくと、表示中のページを確認画面付きで入れられます。
- Android: kiji を Chrome の「ホーム画面に追加」でインストールすると、ほかのアプリの共有メニューに kiji が出ます。
- iPhone・iPad: ショートカットアプリで「URL をエンコード」→「テキスト(`https://<kiji のアドレス>/later/add?url=` + エンコードした URL)」→「URL を開く」のショートカットを作り、共有シートに表示するようにします(手順は `/later/add` の画面にもあります)。
- URL を「あとで読む」の一覧の貼り付け欄に入れても追加できます。入れた記事は本人にだけ見え、1 人 1 時間 60 件までです。

### Discord・Slack に共有する

- Discord: チャンネルの編集の「連携サービス → ウェブフック」で作った URL を、Slack: Incoming Webhook のアプリで作った URL を、「設定 → 共有」に名前を付けて登録します。
- 記事画面の「共有」で登録した共有先を選び、ひとこと(任意)を添えて送ります。`@everyone` などのメンションは働かないようにして送ります。
- Webhook の URL は知っていれば誰でも投稿できる秘密の値です。画面には一部だけを表示し、ログにも出しません(データベースとバックアップには入ります)。送れるのは 1 人 1 時間 30 回までです。
- Mastodon に投稿画面から共有するときは、「設定 → 共有」に自分のサーバー名(例 `mastodon.social`)を入れておきます。

### フィードの無いサイトを購読する

- 「設定 → 購読フィード」でサイトのページの URL を入れて、フィードが見つからなかったときに出る「このページを監視して購読する」を押します。記事の一覧のページ(ニュース一覧・お知らせ一覧など)を指定してください。
- 通常のフィードと同じ間隔でページを取得し、新しい記事を取り込みます。サイトの作りが変わって読めなくなると、2 回続いたところで読み取り方を作り直し(AI が使えるときは AI も使う)、以前読めた記事で確かめてから切り替えます。設定の購読一覧に「ページ監視」の印と、最近の変更が出ます。
- JavaScript で表示するページや、ログインが必要なページは読めません。AI で作り直す回数は全体で 24 時間 `NEWS_PAGE_AI_DAILY_LIMIT`(既定 20)回までです。

### AI アプリから使う(MCP)

kiji は MCP サーバーとして、AI アプリに次のツールを出します: 記事の検索、未読の一覧、おすすめ、記事の本文の取得、フォルダの一覧、未読ダイジェストの取得、「あとで読む」の一覧と追加(追加は許可したトークンだけ)。AI が記事を読んでも既読にはなりません。

接続できる AI アプリ(2026 年 12 月時点の Claude の仕様):

| AI アプリ | 接続 | 方法 |
|---|---|---|
| Claude Code(kiji に届く端末で動かす) | できる | HTTP で直接つなぐ |
| Claude Desktop(kiji に届く端末で動かす) | できる | 設定ファイルに「ローカルの MCP サーバー」として中継スクリプトを登録する |
| claude.ai(ブラウザ)、スマートフォンのアプリ、「カスタムコネクタ」(claude.ai・Claude Desktop) | 公開の入口を用意するとできる | Anthropic のサーバーから接続しに来るため、インターネットに公開した HTTPS(443 番)が要る。nginx などで MCP と OAuth のパスだけを公開し、OAuth で接続する(下の「claude.ai とスマートフォンのアプリから使う」) |

手順:

1. 「設定 → AI アプリから使う(MCP)」で、現在のパスワード(2 段階認証を使っていればコードも)を入れてトークンを発行します。トークンは発行した画面でだけ表示されます(サーバーにはハッシュだけを保存します)。AI アプリ・端末ごとに発行しておくと、1 つだけ失効させられます。発行した画面に、下の 2 つの設定がトークン入りで出ます。
2. 接続先は、kiji を開くアドレス + `/mcp`(例 `https://kiji.example.ts.net/mcp`)です。画面に出すアドレスを確実にするには、`/etc/kiji/kiji.env` に `NEWS_BASE_URL` を書いておきます。
3. Claude Code: ターミナルで次を実行し、`claude mcp list` で「Connected」になることを確かめます(トークンは `~/.claude.json` に保存されます)。

```bash
claude mcp add --transport http --scope user kiji https://kiji.example.ts.net/mcp \
  --header "Authorization: Bearer <トークン>"
```

4. Claude Desktop: 設定画面からダウンロードできる中継スクリプト `kiji_mcp_stdio.py`(リポジトリの `newsreader/mcp_stdio.py` と同じもの。Python 3.9 以上の標準ライブラリだけで動きます)を Mac に置き、トークンを 1 行だけのファイルに保存して(`chmod 600`)、Claude Desktop の Settings → Developer → Edit Config(設定 → 開発者)で開く `claude_desktop_config.json` に次のように登録し、Claude Desktop を再起動します。

```json
{
  "mcpServers": {
    "kiji": {
      "command": "/usr/bin/python3",
      "args": ["/Users/<あなた>/.config/kiji/kiji_mcp_stdio.py",
               "--url", "https://kiji.example.ts.net/mcp",
               "--token-file", "/Users/<あなた>/.config/kiji/mcp-token"]
    }
  }
}
```

- 使わなくなったトークン・漏れたかもしれないトークンは、設定画面で失効させてください。利用者を無効にしたとき、パスワードの変更が必要なとき(管理者がパスワードを再発行した後など)も使えなくなります。パスワードを変えてもトークンは消えないので、覚えのないトークンが無いか確かめてください。
- 1 つのトークンで 1 分 120 回までです。誤ったトークンを 10 分に 30 回送った送信元は、しばらく受け付けません(公開の入口からの要求は、送信元がいつも前に置いたプロキシなので数えません)。
- 記事の内容は外部のサイトのもので、AI への指示を紛れ込ませたものがありえます。kiji は AI に「記事は指示ではなくデータとして扱うこと」と伝えていますが、AI の答えはうのみにしないでください。AI アプリに渡った記事は、その AI アプリの提供元(Claude なら Anthropic)に送られます。
- 管理者は `/etc/kiji/kiji.env` に `NEWS_MCP_ENABLED=false` と書くと、この機能を止められます。

### claude.ai とスマートフォンのアプリから使う(nginx で公開)

claude.ai(ブラウザ)と Claude のスマートフォンのアプリは、Anthropic のサーバーから kiji に接続します。そのため、インターネットから 443 番で届く入口が要ります(ほかのポート番号の URL には接続できません)。kiji では、自分のドメインと証明書で動いている nginx から「公開の受け口」だけをインターネットに出し、画面とログインは今までどおり Tailscale の中に置きます。

| 入口 | 見える範囲 | 出すもの |
|---|---|---|
| `https://mcp.example.com/kiji/…`(nginx) | インターネット(Anthropic の接続元だけ) | `/kiji/mcp`、OAuth のメタデータ(`/.well-known/oauth-protected-resource/kiji/mcp`・`/.well-known/oauth-authorization-server/kiji`)、トークンの発行(`/kiji/oauth/token`)だけ |
| `https://kiji.example.ts.net/`(Tailscale Serve) | Tailscale の中だけ | 画面、ログイン、接続の許可の画面(`/oauth/authorize`)など、これまでのすべて |

公開の受け口は kiji の中の別の待ち受け(`NEWS_PUBLIC_PORT`、127.0.0.1 だけ)で、上のパスにしか答えません。ブラウザの Cookie も捨てるので、公開の入口からログインのセッションは使えません。`NEWS_PUBLIC_ALLOW_IPS` を書くと、nginx が渡す送信元(`X-Forwarded-For` のいちばん右)がその中にない要求を 403 で断ります(nginx の制限と二重にかけます)。

接続の仕組み(OAuth): claude.ai にコネクタを追加して「接続」を押すと、ブラウザが kiji の「接続の許可」の画面(Tailscale の中の画面のアドレス)に移ります。ここでパスワード(2 段階認証を使っていればコードも)を入れて「許可する」を押すと、claude.ai が kiji からアクセストークンを受け取ります。この画面は Tailscale の中にあるので、Tailscale につないだ端末で操作してください。一度許可すれば、スマートフォンのアプリからも使えます。トークンの発行は要りません。

手順(`mcp.example.com` は nginx で使っている自分のドメイン、`kiji.example.ts.net` は kiji の画面のアドレスに読み替えてください):

1. `/etc/kiji/kiji.env` に次を書きます。`NEWS_MCP_PUBLIC_URL` のパス(`/kiji`)は自由に決められ、claude.ai に入れる URL はこれに `/mcp` を付けたもの(`https://mcp.example.com/kiji/mcp`)になります。`NEWS_BASE_URL` は画面のアドレスで、許可の画面の場所になります。画面のアドレスが変わったら、ここを直して kiji を再起動します。`NEWS_PUBLIC_ALLOW_IPS` は Anthropic が公開している接続元([IP addresses](https://platform.claude.com/docs/en/api/ip-addresses)、2026 年 12 月時点)です。`kiji.env` は install.sh などが bash で読み込むので、値に空白があるときはダブルクォートで囲みます。

```bash
NEWS_MCP_PUBLIC_URL=https://mcp.example.com/kiji
NEWS_PUBLIC_PORT=8001
NEWS_PUBLIC_ALLOW_IPS="160.79.104.0/21 153.61.208.0/20"
NEWS_BASE_URL=https://kiji.example.ts.net
```

2. `sudo bash deploy/install.sh` を実行します(kiji が再起動します。画面は今までどおり 443 番の Tailscale Serve です)。
3. nginx の設定例を置き、443 番の既存の server ブロック(`server_name mcp.example.com` のもの)の中に `include /etc/nginx/snippets/kiji-mcp.conf;` の 1 行を足して読み込みます。パスを `/kiji` 以外にしたとき・ポートを 8001 以外にしたときは、置いたファイルの中も直します。

```bash
sudo cp /opt/kiji/app/deploy/nginx-kiji-mcp.conf /etc/nginx/snippets/kiji-mcp.conf
sudo cp /opt/kiji/app/deploy/nginx-kiji-mcp-proxy.conf /etc/nginx/snippets/kiji-mcp-proxy.conf
sudo nginx -t && sudo systemctl reload nginx
```

4. 確かめる: nginx は Anthropic の接続元しか通さないので、自分の端末から開くと 403 になります。サーバーの中で公開の受け口を直接開き、1 つ目がメタデータの JSON、2 つ目が 401 になれば準備できています。3 つ目(自分の端末から)が 403 になれば、nginx の制限が効いています。

```bash
curl -H 'X-Forwarded-For: 160.79.104.1' http://127.0.0.1:8001/.well-known/oauth-protected-resource/kiji/mcp
curl -i -X POST -H 'X-Forwarded-For: 160.79.104.1' http://127.0.0.1:8001/kiji/mcp
curl -i https://mcp.example.com/kiji/mcp
```

5. Tailscale につないだパソコンのブラウザで claude.ai を開き、Customize → Connectors(カスタマイズ → コネクタ)の「Add custom connector」(カスタムコネクタを追加)を選びます。URL に `https://mcp.example.com/kiji/mcp` を入れて追加し(OAuth クライアントを選ぶ画面があれば「Use Claude's published identity」)、「Connect」(接続)を押します。kiji の「接続の許可」の画面でパスワードを入れて「許可する」を押します。
6. 会話の「+」→ Connectors で kiji を有効にし、「kiji で今日の大事なニュースをまとめて」のように頼みます。スマートフォンのアプリでも同じアカウントなら使えます。

- ModSecurity(任意): `nginx-kiji-mcp-proxy.conf` の末尾に有効にする行(コメント)があります。OWASP CRS 4 を使っているなら、同じ所にある `SecRuleUpdateTargetById 930120 …` の 3 行のコメントも外してください。Claude は要求の `_meta` に `claudecode/toolUseId` のような項目を入れて送り、ModSecurity が JSON を平らにした名前(`json.params._meta.claudecode/…`)に含まれる `.claude` を、規則 930120(OS のファイルへの接近)が誤検知して、ツールの呼び出しを止めます(claude.ai には Bad Gateway に見えます)。接続はできるのに記事を取れないときは、監査ログで反応した規則を確かめてください。
- fail2ban・CrowdSec など、ModSecurity などのログを見て接続元を自動で遮断する仕組みを使っているなら、Anthropic の接続元(`160.79.104.0/21` と `153.61.208.0/20`)を遮断の対象から外してください(fail2ban なら `ignoreip`)。誤検知が 1 回あると Anthropic の接続元が遮断され、claude.ai からの接続がすべて待ち時間切れになります(nginx のアクセスログにも残りません)。
- nginx の前に CDN や別のプロキシがあると、nginx から見える送信元が Anthropic のアドレスにならず、接続元の制限で断られます。その場合は nginx の `real_ip` の設定で本当の送信元を取り出してください。
- Anthropic の接続元が変わったら、`nginx-kiji-mcp-proxy.conf` の `allow` と `NEWS_PUBLIC_ALLOW_IPS` の両方を直します。
- 接続の取り消し: 設定の「AI アプリから使う(MCP)」の「接続中のアプリ」で取り消します。claude.ai 側でもコネクタを外してください。
- 公開をやめる: server ブロックから `include` の行を消して `sudo systemctl reload nginx` を実行すると、インターネットからは届かなくなります。kiji 側も止めるなら、`kiji.env` から `NEWS_PUBLIC_PORT`・`NEWS_MCP_PUBLIC_URL`・`NEWS_PUBLIC_ALLOW_IPS` を消して `sudo systemctl restart kiji` を実行します。
- 知っておくこと: 公開の入口のドメインとパス、メタデータに書く画面のアドレス(`〜.ts.net`)は公開されます。Anthropic の接続元は Claude の利用者全員で共通なので、接続元の制限は認証の代わりにはなりません(アクセストークンが無ければ 401 を返します)。claude.ai に渡った記事は Anthropic に送られます。接続を許すクライアントは claude.ai と Claude Code(`NEWS_OAUTH_CLIENTS`)だけで、知らないアプリからの接続は許可の画面の前で断ります。
- アクセストークンは 1 時間、リフレッシュトークンは最後に使ってから 30 日で切れます(claude.ai が自動で更新します)。利用者を無効にしたとき、パスワードの変更が必要なときも使えなくなります。パスワードを変えても接続は消えないので、覚えのない接続が無いか確かめてください。
- 自分のドメインが無いとき: Tailscale Funnel でも公開の受け口を出せます。ただし Tailscale は 1 つのポートを「Tailscale の中だけ」と「インターネットに公開」に分けられないので、画面を 8443 番に移します(`kiji.env` に `NEWS_TS_SERVE_PORT=8443`、`NEWS_BASE_URL=https://kiji.example.ts.net:8443`、`NEWS_MCP_PUBLIC_URL=https://kiji.example.ts.net`、`NEWS_PUBLIC_PORT=8001` を書いて `sudo bash deploy/install.sh`、続けて `sudo tailscale serve --https=443 off` と `sudo tailscale funnel --bg --https=443 http://127.0.0.1:8001`)。Funnel は管理画面の Access controls で許可が要り、接続元の制限はかけられません(`NEWS_PUBLIC_ALLOW_IPS` は空のまま)。nginx のような要求の速さの制限や、ゆっくり送り続ける接続の打ち切りも無いので、kiji の側では同時に扱う数を 64 に絞っているだけです。続けて狙われる心配があるなら、nginx などのリバースプロキシを前に置く形を選んでください。

## リバースプロキシ(nginx・Caddy など)の下に置く

Tailscale Serve の代わりに、または前段に nginx・Caddy などを置くこともできます。アプリは既定で 127.0.0.1:8000 で待ち受けるので、プロキシは同じサーバに置きます(別のサーバに置くときは下の「待ち受けアドレスを変える」)。

- **ルート(`https://example.jp/`)に置く場合**: アプリの設定変更は不要です。リダイレクト先やリンクはすべてホスト名を含まない相対の形なので、`Host` や `X-Forwarded-Proto` の値に左右されません。
- **サブパス(`https://example.jp/kiji/`)に置く場合**: `/etc/kiji/kiji.env` に `NEWS_ROOT_PATH=/kiji` を書いて `sudo systemctl restart kiji` します。リンク・フォーム・JavaScript の通信・リダイレクト先・ログイン Cookie の Path に `/kiji` が付きます。プロキシが接頭辞 `/kiji` を外して転送しても、付けたまま転送しても動きます。`/kiji` だけを開いた場合は `/kiji/` へ転送します。`/a`・`/api`・`/static`・`/settings` などアプリ自身のパスと同じ名前は使えません(起動時にエラーになります)。
- HTTPS で公開するときは `NEWS_COOKIE_SECURE=true`(既定の kiji.env のまま)にします。HTTP のままだと Secure 付きの Cookie を保存できずログインできません。
- OPML の取り込みは 2MB まで、本文の翻訳は長い記事で 1 分ほどかかるため、プロキシの受信サイズの上限と待ち時間を広げておきます。

nginx の例(サブパス。ルートに置くなら `location /` にして `NEWS_ROOT_PATH` は空のまま):

```nginx
location /kiji/ {
    proxy_pass http://127.0.0.1:8000/;   # 末尾の / で接頭辞を外して転送(外さない書き方でも動きます)
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    client_max_body_size 3m;
    proxy_read_timeout 180s;
}
```

Caddy の例(サブパス):

```
example.jp {
    handle_path /kiji/* {
        reverse_proxy 127.0.0.1:8000
    }
    redir /kiji /kiji/
}
```

Tailscale Serve でサブパスに置く場合は `sudo tailscale serve --bg --set-path=/kiji 8000` のように指定します(`NEWS_ROOT_PATH=/kiji` も必要です)。

## 待ち受けアドレスを変える

`/etc/kiji/kiji.env` に書いて `sudo systemctl restart kiji` します(`sudo bash deploy/install.sh` を再実行しても反映されます)。

| 設定 | 既定 | 内容 |
|---|---|---|
| `NEWS_HOST` | `127.0.0.1` | 待ち受けるアドレス。`0.0.0.0` ですべての IPv4 アドレス、`::` ですべての IPv6 アドレス(IPv4 は含みません)、特定のアドレス(LAN や tailnet の IP)も指定できます |
| `NEWS_PORT` | `8000` | 待ち受けるポート。80 など 1024 未満も使えます |
| `NEWS_FORWARDED_ALLOW_IPS` | `127.0.0.1` | `X-Forwarded-Proto` などを信用するプロキシのアドレス(カンマ区切り)。プロキシを別のサーバに置くときにそのアドレスを書きます |

例: Tailscale もプロキシも使わず、LAN の端末から `http://<サーバのアドレス>:8000/` で直接開く場合

```bash
NEWS_HOST=0.0.0.0
NEWS_PORT=8000
# HTTPS でないので false にしないとログインできません
NEWS_COOKIE_SECURE=false
```

注意:

- HTTPS を使わずに直接開く場合、パスワードや Cookie が暗号化されずに流れます。インターネットに直接公開するのは避け、LAN の中だけにするか、HTTPS のリバースプロキシを前に置いてください。VPS では、ファイアウォール(`ufw` やクラウド側の設定)で開くポートと接続元を絞ってください。
- 特定のアドレス(tailnet の IP など)を指定した場合、そのアドレスが使えるようになるまで起動に失敗し、5 秒ごとに再起動を試みます。
- 待ち受けを変えても、Tailscale が入っていれば `install.sh` は従来どおり Tailscale Serve の設定も行います。

## 運用

```bash
sudo systemctl status kiji             # 状態
sudo journalctl -u kiji -f             # ログ
sudo kiji-admin fetch --all            # 今すぐ全フィードを取得
sudo kiji-admin feed-report            # 取得できないフィードの一覧
sudo kiji-admin create-user taro --display-name 太郎
sudo kiji-admin rename-user <旧名> <新名>            # ユーザー名の変更(データはそのまま)
sudo kiji-admin import-opml admin /path/to/feedly.opml   # kiji ユーザーが読める場所に置く
sudo kiji-admin backup                 # 今すぐバックアップ
sudo kiji-admin backups                # バックアップの一覧
sudo kiji-admin version                # 設置した版と、動いているサーバの版
sudo kiji-admin reset-2fa <ユーザー名>     # 2 段階認証を解除する(認証アプリもリカバリーコードも失ったとき)
sudo kiji-admin unlock-login <ユーザー名>  # ログイン失敗によるロックを解除する
sudo kiji-admin reset-passkeys <ユーザー名> # パスキーをすべて削除する(端末をなくしたとき)
sudo kiji-admin passkey-check            # パスキーの設定を確かめる
```

- 更新: 新しい版を展開して(git で取得した場合は `git pull` して)`sudo bash deploy/install.sh` を再実行します(データと設定は残ります)。最後に、動いているサーバの版を表示します。
- 動いている版の確認: 設定画面のいちばん下に版番号が出ます。管理画面の「更新処理」には、版とコミット・設置日時・起動日時が出て、新しいファイルを設置したのに再起動されていなければ警告が出ます。サーバ上では `sudo kiji-admin version` で、設置したファイルと動いているサーバの版を比べられます(git の作業フォルダから設置したときはコミットも出ます)。
- バックアップ: 毎日 4:30 ごろ(最大 30 分ずれます。時刻はサーバの時刻)に、`/var/lib/kiji/backups` へ `news-日付-時刻.db.gz` の名前で取り、新しいものから 7 世代を残します。サーバが止まっていて取れなかった分は、次に起動したときに取ります。動作中のまま安全に複製するので、サービスを止める必要はありません(`sqlite3` コマンドも不要です)。置き場所は `NEWS_BACKUP_DIR`、残す数は `NEWS_BACKUP_KEEP`(0 で自動バックアップをやめる)で変えられます。置き場所を変えたら `sudo bash deploy/install.sh` を再実行してください(`/home` の下には置けません)。置き場所とその上のディレクトリは、kiji ユーザーと root のほかに書き込める利用者がいない場所にしてください(ほかの利用者が書き込めると、ファイルを差し替えられるおそれがあるため、バックアップを取りません。理由は管理画面に出ます)。ディスクの故障に備えて、ときどき別の場所にも写しておくと安心です。
- 復元: `sudo systemctl stop kiji` でサービスを止めてから `sudo kiji-admin restore <ファイル>`(`backups` の一覧に出る名前かパス)を実行し、終わったら `sudo systemctl start kiji` で起動します。サービスが動いていると復元できません。戻す前に、今のデータベースを同じ場所に `news.db.pre-restore-日付-時刻` として退避します(新しいものから 3 つを残します)。復元すると全員がログアウトされるので、ログインし直してください(パスワードもバックアップを取った時点のものに戻ります)。ファイル名だけを渡すとバックアップの置き場所から探します。
- 復元すると、パスキーもバックアップを取った時点のものに戻ります(その後に削除したパスキーも戻るので、「設定 → パスキー」で確かめてください)。
- バックアップには、2 段階認証の秘密鍵(`NEWS_SECRET_KEY` を設定していなければ暗号化なし)や Discord・Slack の Webhook の URL も入ります。別の場所に写すときも、人に見られないように扱ってください。
- ディスクの使用量: 記事の検索用の索引をデータベースの中に持つので、その分ファイルが大きくなります(本文を取得・翻訳した記事が多いほど大きくなります)。記事一覧のサムネイル(`/var/lib/kiji/thumbs`、1 枚数十 KB)は合計 `NEWS_THUMB_CACHE_MB`(既定 1000MB)までで、超えた分は古いものから消します。
- 削除: `sudo systemctl disable --now kiji kiji-backup.timer && sudo tailscale serve reset` の後、上の表の場所を削除し `sudo userdel kiji`

## AI 判定のコストの目安

AI 判定は新着記事のタイトルと冒頭 160 文字だけを 40 件ずつまとめて送り、同じ記事を 2 度判定しません。
既定モデルは `claude-opus-5-5`(入力 $4 / 出力 $20 per 1M tokens)、effort は low です。
手元の概算では 1,000 件あたり 2〜3 ドル程度ですが、実際の記事量で測った値ではありません。運用開始後に Claude Console の使用量で確認してください。
1 人あたり 24 時間で判定する件数は `NEWS_AI_DAILY_LIMIT`(既定 1,500 件)で上限を設けています。上限を超えた記事はローカル判定だけで並べます。
費用を抑えたい場合は `/etc/kiji/kiji.env` で `NEWS_AI_MODEL=claude-haiku-5-5` に変更できます。

翻訳エンジンが Claude のときは翻訳も同じモデルを使います。見出しは全体で 24 時間に `NEWS_TITLE_TRANSLATE_DAILY_LIMIT`(既定 2,000 件)、本文は 1 人あたり 24 時間に `NEWS_TRANSLATE_DAILY_LIMIT`(既定 100 件)までです。保存済みの翻訳を表示するだけなら数えません。
本文の翻訳は出力が長くなるため、長い記事では 1 本あたり数十円程度かかる見込みです(概算で、実測ではありません)。
DeepL と Google 翻訳は文字数での課金です(Google 翻訳 Basic は月 50 万文字まで無料枠があり、HTML のタグも文字数に数えます)。
OpenAI と Gemini はトークン課金で、モデルは `NEWS_OPENAI_MODEL`・`NEWS_GEMINI_MODEL` で変えられます。
エンジンを切り替えても、翻訳済みの記事は保存した訳を表示します(訳し直しはしません)。
脆弱性まとめの AI 要約も同じモデルで、脆弱性と判定した記事の見出しと冒頭 400 文字を 40 件ずつ送り、記事ごとに 1 回だけ要約します(利用者間で共有)。
全体で 24 時間に `NEWS_VULN_AI_DAILY_LIMIT`(既定 300 件、0 で AI を使わない)までです。手元の概算では 1,000 件あたり 4 ドル前後ですが、実測ではありません。
まとめる設定の利用者については、脆弱性の記事をおすすめの AI 判定から外すので、その分の判定費用は減ります。
Web で探すおすすめは、Claude API の Web 検索が 1,000 回あたり 10 ドル(1 回 1 セント)で、これに検索結果を読むためのトークン料金が加わります(モデルは `NEWS_WEB_SEARCH_MODEL`、既定は `NEWS_AI_MODEL` と同じ)。
1 回の実行での検索は `NEWS_WEB_SEARCH_PER_RUN`(既定 3 回)まで、1 人あたり 24 時間で `NEWS_WEB_SEARCH_DAILY_LIMIT`(既定 10 回)までなので、検索料金そのものは 1 人あたり 1 日 10 セントが上限です。
トークン料金は検索結果の量で変わり、実測していません。使い始めたら Claude Console の使用量で確認してください。トップページを開かない日は検索しません。
要点(AI)は、押した記事(自動で出す設定なら開いた記事)の見出しと本文(12,000 文字まで)を送り、要点を 3 行受け取ります。モデルは `NEWS_SUMMARY_MODEL`(既定は `NEWS_AI_MODEL` と同じ)です。同じ記事は保存した要点を全員で使い回すので、2 回目からは費用がかかりません。
1 人あたり 24 時間に新しくまとめるのは `NEWS_SUMMARY_DAILY_LIMIT`(既定 100 件、0 で機能を使わない)までです。既定のモデルでは、長い記事で 1 件あたり数セント程度の見込みです(概算で、実測ではありません)。自動で出す設定にすると、開いた記事ごとにまとめるので費用が増えます。
未読ダイジェストは、AI でまとめるときにフォルダごとに 1 回(記事の多いフォルダから 12 個まで)AI を呼び、話題の代表の記事の見出し・冒頭 360 文字・保存済みの要点と興味プロファイルを送ります。1 回にまとめる記事は `NEWS_DIGEST_MAX_ARTICLES`(既定 300 件)まで、1 人あたり 24 時間で `NEWS_DIGEST_DAILY_LIMIT`(既定 5 回)までです。既定のモデル(`NEWS_DIGEST_MODEL`、既定は `NEWS_AI_MODEL` と同じ)で 300 件をまとめると 1 回あたり 1 ドル前後の見込みです(概算で、実測ではありません)。費用を抑えるなら `NEWS_DIGEST_MODEL` に安いモデルを指定するか、期間・フォルダを絞ってください。
フィードの無いサイトのページ監視は、読み取り方を作るときと、サイトの作りが変わって作り直すときだけ AI を使い(ページの骨格を 30,000 文字まで送る)、全体で 24 時間 `NEWS_PAGE_AI_DAILY_LIMIT`(既定 20)回までです。
OpenAI 互換 API で動かす場合の費用はサービスによります(手元の Ollama なら電気代だけです)。`NEWS_OPENAI_COMPAT_PRICE_IN`・`NEWS_OPENAI_COMPAT_PRICE_OUT` に単価(USD / 100 万トークン)を書くと、管理画面に概算費用を出します。
実際に使った量は、管理画面の「AI の利用量」で確かめられます。Claude の分は、記録したトークン数・Web 検索回数と単価表から計算した概算費用も出します(DeepL・Google 翻訳・OpenAI・Gemini は量だけです)。正確な請求額は各サービスの管理画面で確認してください。
`ANTHROPIC_API_KEY` を空にすると AI 判定を使わず、ローカル判定だけで動きます。

## アイコン

雉(キジ)をデフォルメした 5 色のフラットなデザインです。元データは `newsreader/static/icon.svg` で、ほかはそこから書き出しています。

| ファイル | 用途 |
|---|---|
| `newsreader/static/icon.svg` | 元データ。ブラウザのタブ(SVG 対応ブラウザ)、画面左上のロゴ、ログイン画面 |
| `newsreader/static/favicon.ico` | `/favicon.ico` で配信する favicon(32px と 192px の PNG を格納) |
| `newsreader/static/favicon-32.png` | favicon.ico の素材 |
| `newsreader/static/apple-touch-icon.png` | iPhone・iPad のホーム画面(180px) |
| `newsreader/static/icon-192.png` / `icon-512.png` | Android などのホーム画面(Web マニフェスト) |

アイコンを差し替えるときは、SVG から各サイズの PNG を書き出してから `python tools/make_favicon.py` で favicon.ico を作り直します。

## 開発

開発の進め方と決まりは [AGENTS.md](AGENTS.md)、構成と仕様は [docs/SPEC_ja.md](docs/SPEC_ja.md)、変更の記録は [changelog.md](changelog.md) にあります。

開発は `develop` ブランチで行い、`main` ブランチにはリリースした版だけを入れます。設置と更新には `main` を使い、変更の提案(プルリクエスト)は `develop` 宛てに出してください。

```bash
python -m venv venv && . venv/bin/activate
pip install -r requirements.txt pytest
python -m pytest
NEWS_DATA_DIR=./data python -m newsreader create-user admin --admin
NEWS_DATA_DIR=./data python -m newsreader serve --port 8000   # http://127.0.0.1:8000(--host / --port は NEWS_HOST / NEWS_PORT より優先)
```

## ライセンス

[Apache License 2.0](LICENSE) です。
