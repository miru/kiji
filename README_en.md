# kiji — a self-hosted news reader where AI picks your recommendations

[日本語](README_ja.md)

kiji is a web app that regularly fetches the RSS/Atom feeds you subscribe to, removes advertorial articles and ad and tracking elements,
and puts the articles each user is likely to be interested in at the top.

## Features

- **Account management**: An administrator issues accounts (with a temporary password; the user must change it at first login). Issuing an account, enabling or disabling one, and reissuing a password require the administrator's own password (and a code if they use two-factor authentication). Subscribed feeds, read status, reactions, interest profiles, and AI API keys are kept separate for each user.
- **Feed subscriptions**: Import and export OPML (including OPML exported from Feedly), add a feed by URL, and organize feeds into folders. If the same feed appears in several folders in an OPML file, it is merged into one. If you enter the URL of a site page instead of a feed, kiji looks for the feed in the page and in common locations (such as `/feed`) and registers it (if there are several candidates, you can choose one). Sites where no feed is found can be subscribed to with "page monitoring" (see "Subscribing to sites without a feed" below).
- **Ad removal**
  - Advertorial articles are detected by labels in the title such as "PR", "広告" (ad), or "Sponsored", by ad categories, and by links to ad networks, and are excluded from the list (you can review them under "Articles excluded as ads (広告として除外した記事)").
  - Scripts, iframes, ad slots, affiliate links, and 1px tracking images are removed from the article HTML.
  - "Fetch full text (本文を取得)" extracts only the body text from the original article page (leaving out navigation, ads, and related articles). This happens automatically when the feed's summary is short.
- **Recommendations**
  - Local scoring (always on): Learns from the text of your interest profile and from your reactions (Interested (興味あり) / Not interested (興味なし) / Read later (あとで読む) / Read (既読)).
  - AI scoring (when you have registered a Claude API key or can use an OpenAI-compatible API): Based on your interest profile and recent reactions, each article gets a score from 0 to 100 and a reason, which are combined with the local score.
  - Articles without an AI reason still show a reason from local scoring ("一致: 語A・語B" (matched: term A, term B) or "よく読むフィード" (a feed you often read)).
  - **Watch words**: If you register words, one per line, under Settings → Watch words (設定 → 注目語), articles containing them get a "注目" (watch) badge and up to 6 of them are placed at the top of the recommendations (words to hide take precedence).
  - "Rewrite with AI from recent reactions (最近の反応から AI で書き直す)" updates your interest profile.
- **Easy-to-read UI**: Recommendation cards plus a list of new articles, an article reader, dark mode, smartphone support, and keyboard shortcuts (j/k to move, o to open, s to save for later). Articles that scroll off the top of the screen in the article list are automatically marked as read (you can turn this off under Settings → Reading (設定 → 読み方)). Article lists are not split into pages: when you scroll to the bottom, the next articles are loaded and added (if you open an article and come back with "Back", the loaded articles and your position are restored as well; with JavaScript disabled, "Next (次へ)" moves to the next page). Lists can be ordered newest first or oldest first, also under Settings → Reading. "Mark all as read (すべて既読にする)" marks every unread article in the list you are viewing (a folder, a feed, and so on) as read at once, across all pages (in folder and feed lists, the button appears next to the heading). The "Undo (元に戻す)" button shown right after it undoes that batch within 24 hours.
- **Recently read**: "Recently read (最近読んだ)" in the sidebar lists the articles you have read (all of them / those you opened on the article screen), newest first, and each row can be marked unread again.
- **Display settings**: Under Settings → Display (設定 → 表示), each user can choose the font size, line height, and width of the body, and the color theme (follow the device / light / dark).
- **Related articles**: Below the article, up to 5 similar articles from your subscribed feeds are shown (no AI is used).
- **Read later**: Press the bookmark button (or s on the keyboard) in a list or on an article screen to put an article you are interested in into "Read later (あとで読む)". Choose "Read later" in the sidebar to read them together in the order you added them. They do not disappear when they are marked as read (including marking as read by scrolling); they stay until you move them to "Finished (読み終えた)" with "Done, next (読み終えて次へ)" on the article screen or with ✓ in the list. "Done, next" opens the next article right away, which is handy for reading several in a row. Saved articles are not deleted even after the retention period has passed. In each of the "To read (これから読む)" and "Finished" lists, you can download the article URLs as a text file with one URL per line, and remove them all at once with "Delete all (すべて削除)" (with a confirmation; the articles themselves are not deleted).
- **Read later for pages you do not subscribe to**: Add any page with a bookmarklet, the Android share menu, an iPhone Shortcut, or the paste field on the "Read later" list. kiji fetches the page, extracts the body, and saves it as an article visible only to you (see "Adding to Read later from a phone or browser" below).
- **Sharing**: "Share (共有)" on the article screen opens the post screen of X, Bluesky, or Mastodon, copies the link, or opens the device's share menu. You can also send the article with a comment to Discord or Slack channels (Incoming Webhooks) registered in the settings.
- **Japanese translation** (requires an API key for one of Claude, DeepL, Google Translate, OpenAI, or Gemini, or an OpenAI-compatible API): Headlines of articles in foreign languages are automatically translated into Japanese when they are fetched, and shown next to the original title. The body text is translated with "Translate into Japanese (日本語に翻訳)" on the article screen, and the result is saved and reused (it is translated again if the body text changes). Under Settings → Reading, you can turn off headline translation or choose to translate the body text automatically when you open an article.
- **Vulnerability digest**: Articles whose headline or opening text contains words such as "脆弱性" (vulnerability), a CVE number, "zero-day", or "Patch Tuesday" are identified, taken out of the regular lists and recommendations, and gathered in the "Vulnerability digest (脆弱性まとめ)". For each day (Japan time), articles with the same CVE number are grouped into one topic, and topics that are being exploited or are critical (such as CVSS 9 or higher) are listed first. The home page shows a card with the unread count and the topics that need attention. With a Claude API key, each article also gets a one-line summary in Japanese, the affected products, the severity, and whether it is being exploited, and articles about the same product are grouped together. These articles still appear as before in a list for a selected feed and in "Read later", and you can turn off the digest under Settings → Reading.
- **Recommendations found on the web** (requires a Claude API key; off by default): When you turn this on under Settings → Web search (Web 検索), kiji uses Claude's web search tool to look for recent articles, including from sites you do not subscribe to, based on your interest profile and recent reactions, and shows them on the top page under "Recommendations found on the web (Web で見つけたおすすめ)" (in a separate section from articles from your subscribed feeds, marked with a web label). The search starts in the background when you open the top page; the page is shown right away with a "Searching (検索中)" indicator, and only that section is replaced when the search finishes. It does not search again automatically until `NEWS_WEB_SEARCH_INTERVAL_HOURS` (default 6 hours) have passed since the last search (except with the "Search now (今すぐ探す)" button). Each user can set the number of searches per 24 hours, and the server-side limit is `NEWS_WEB_SEARCH_DAILY_LIMIT` (default 10). Only article URLs that actually appeared in the search results are used, and articles already fetched from your subscribed feeds are not shown.
- **Article search**: With the search box at the top (press `/` on any page to move to it), you can search the articles from your subscribed feeds by words in the headline (original and translation) and the body. Articles that contain all the space-separated words are shown newest first, and you can narrow the search to a folder. Differences in letter case and in full-width/half-width forms are ignored. Articles detected as ads and articles you hid are not searched. The search index makes the database file larger (see "Operations").
- **Words to hide (mute)**: If you register words, one per line, under Settings → Words to hide (設定 → 表示しない語), articles whose headline or opening text contains one of them are removed from lists, unread counts, recommendations, the vulnerability digest, and the recommendations found on the web (letter case and full-width/half-width forms are ignored). They are still shown in "Read later" and in search results (marked in search results). You can review the removed articles from a link below the list.
- **Key points (AI)** (requires a Claude API key or an OpenAI-compatible API): "Key points (AI) (要点(AI))" on the article screen summarizes the article into three lines in Japanese and shows them above the body (foreign-language articles are also summarized in Japanese). The key points are saved and reused for everyone, and made again if the article changes. Under Settings → Reading, you can also have them shown automatically when you open an article. Each user can have up to `NEWS_SUMMARY_DAILY_LIMIT` (default 100) new summaries made per 24 hours.
- **Unread digest**: when unread articles have piled up and you have no time, "Unread digest (未読ダイジェスト)" in the sidebar lets you read them grouped by folder (category) and by topic. With AI features (a Claude API key or an OpenAI-compatible API), AI writes a summary article (headline, body, importance) for each topic and lists the important topics first. Each topic links to its original articles (the reader screen and the original site). Without AI, articles on the same story are grouped and listed by headline. A digest is made only when you press the button, and reading it does not mark articles as read. Summarizing with AI is limited to `NEWS_DIGEST_DAILY_LIMIT` (default 5) per user per 24 hours.
- **Thumbnails in article lists**: Lists show a small image of each article on the right. The server fetches the feed's image, or the original article's main image (og:image) when the feed has none, shrinks it, and serves it itself (your browser does not connect to the original site). Articles without an image get a "NO IMAGE" pheasant mascot. You can turn this off under Settings → Reading.
- **Grouping the same news**: When several sites you subscribe to report the same story, the list shows it as one item (the article that reported it first), and you can open the other sites' articles from "N more (ほか N 件)". Grouped articles are marked as read together with the representative article by scrolling or by "Mark the articles shown as read (表示中の記事を既読にする)". Because stories are matched by how similar the headlines are, some may not be grouped. You can turn this off under Settings → Reading.
- **Reading offline**: Press "Save on this device (この端末に保存)" on the "Read later" list to save the articles you have yet to read (up to 100, in list order) in your device's browser, so you can read them where there is no signal. For articles whose body is only a summary, the full text is fetched from the original article before saving. While offline, actions such as marking as read and "Read later" are not available. This works only when the app is opened over HTTPS (through Tailscale Serve or a reverse proxy) or on localhost (the button does not appear when the app is opened directly over HTTP). Logging out, or opening the login page, deletes the articles saved on that device. Articles saved more than 30 days ago are not shown offline.
- **OpenAI-compatible API**: Instead of Claude, the AI features (AI scoring, rewriting the interest profile, key points, vulnerability summaries, page monitoring) and translation can run on an OpenAI-compatible API such as Ollama, LM Studio, vLLM, llama.cpp server, or OpenRouter. On your own GPU, no articles are sent outside (recommendations found on the web need Claude).
- **Subscribing to sites without a feed (page monitoring)**: Even for sites without RSS, kiji reads the article list page periodically and imports new articles. When a site's layout changes and the list can no longer be read, kiji rebuilds the way it reads the page automatically, with help from AI when available.
- **Two-factor authentication**: A 6-digit code from an authenticator app (TOTP) is required in addition to the password. Recovery codes and a reset by the administrator are available.
- **Passkeys**: Log in with a fingerprint, face recognition, or a PIN, without entering a user name or password (requires the server to be opened over HTTPS and `NEWS_PASSKEY_ORIGIN` to be set).
- **Use from AI apps (MCP)**: Connect AI apps such as Claude Code and Claude Desktop over MCP (Model Context Protocol), and the AI searches and reads kiji's articles to answer requests like "summarize today's important news". Each user connects with their own access token (issued and revoked on the settings screen), and the AI sees only that user's articles. claude.ai (browser) and the mobile apps can connect with OAuth when only the MCP and OAuth paths are published on the internet with nginx or similar (the screens and login stay inside Tailscale; see "Using kiji from AI apps (MCP)" and "Using kiji from claude.ai and the mobile apps" below).
- **Per-user API keys**: Each user registers their own API keys for AI and translation services on the settings screen, and the costs go to their own contracts. Keys are stored encrypted and used only for that user's actions and for processing the feeds that user subscribes to (see "AI settings" below).
- **AI usage** (administrators): Under "AI usage (AI の利用量)" in the admin screen, you can check the number of calls, tokens, web searches, and characters for Claude, the OpenAI-compatible API, and the translation services, for today, the past 7 days, and the past 30 days, by feature and by user (users can check their own part on the "AI API keys" screen). For Claude, an estimated cost is also shown (for the OpenAI-compatible API, when prices are set).
- **Automatic backups**: The database is backed up once a day, and the 7 newest backups are kept. The admin screen shows the last backup and warns you if backups seem to have stopped (see "Operations").
- **Notifications for noteworthy vulnerabilities**: If you pick one of ntfy, Discord, or Slack under Settings → Vulnerability notifications (設定 → 脆弱性の通知) and save its URL, kiji notifies you when news arrives in your subscribed feeds about a vulnerability that is actually being exploited (as stated in the article, judged by AI, or listed in CISA's Known Exploited Vulnerabilities (KEV) catalog) or whose severity is critical (you can also choose "exploited only"). News with the same CVE number is notified only once; each time articles are fetched, everything new is sent together in one message, and at most `NEWS_VULN_NOTIFY_DAILY_LIMIT` (default 20) items are notified per 24 hours. Articles you have already read in the app and articles containing words to hide are not notified. "Send a test (テスト送信)" checks that notifications arrive. To add a link to the app in notifications, write `NEWS_BASE_URL=https://<machine name>.<tailnet name>.ts.net` in `/etc/kiji/kiji.env`. On the public ntfy.sh server, anyone who knows the topic name can read the notifications, so use a long name that is hard to guess.
- **Suggesting cleanup of unread feeds**: Under "Cleanup suggestions (整理の候補)" in settings, kiji lists, with the reason, feeds that have not been fetchable for a while, feeds that have not been updated for a long time (90 days or more), and feeds from which 10 or more articles arrived in the past 30 days without you opening any of them (and without putting any in "Read later" or marking any as "Interested"). You can choose "Unsubscribe (購読を解除)" or "Keep (残す)" (not suggested again for 90 days). Nothing is unsubscribed automatically. Articles opened on the article screen or with "Open the original article (元記事を開く)" in a list count as "read"; articles only marked as read by scrolling or by "Mark all as read" do not count. The record of original articles opened from lists starts in 0.1.23, so the "not read" check starts 30 days after you update.
- **Feed health monitoring**: Feeds that keep failing to fetch are fetched less often, and after 10 failures in a row they are set to "Stopped (停止)" (they are still retried once a day). You can see them in a list in the admin screen.

## Architecture

Python 3.11 or later (tested on 3.14) / FastAPI / SQLite (a single file). It does not use containers; it runs in a Python virtual environment under systemd.
By default the app listens only on the server itself (127.0.0.1:8000), and it can be opened over HTTPS through Tailscale Serve only from devices connected to Tailscale (it is not exposed to the internet). You can change the listen address and port in the settings (see [Changing the listen address](#changing-the-listen-address)).

| Location | Contents |
|---|---|
| `/opt/kiji/app` | The program (replaced on update; the previous version is kept in `app.old`) |
| `/opt/kiji/venv` | Python virtual environment (recreated when the Python version changes; the previous one is kept in `venv.old`) |
| `/etc/kiji/kiji.env` | Settings (AI and translation API keys do not go here; each user registers them on screen) |
| `/var/lib/kiji/news.db` | Data (SQLite) |
| `/var/lib/kiji/backups` | Daily backups |
| `/var/lib/kiji/ai-keys.secret` | The key that encrypts the registered API keys (created automatically; if deleted, everyone has to register their keys again) |
| `/var/lib/kiji/thumbs` | Thumbnails for article lists (shrunk images; if deleted, they are fetched again the next time they are shown) |
| `/etc/systemd/system/kiji.service` | Service definition (runs as the user `kiji`) |
| `/etc/systemd/system/kiji-backup.service` / `kiji-backup.timer` | Definition and timer for the daily backup |
| `/usr/local/bin/kiji-admin` | Admin command |

## Installing on a VPS

Prerequisites: Linux running systemd (such as Ubuntu 22.04 or later), with Tailscale installed. Enable MagicDNS and HTTPS certificates in the Tailscale admin console beforehand.

### 1. Required packages

```bash
sudo apt install python3 python3-venv curl
```

### 2. Install

```bash
tar xzf kiji-<version>.tar.gz     # not needed if you got the repository with git
cd kiji
sudo bash deploy/install.sh
```

The script does all of the following:

- Creates the system user `kiji`, places the code in `/opt/kiji`, and creates the virtual environment
- Creates `/etc/kiji/kiji.env` (first time only)
- Registers and starts the systemd service `kiji`
- Registers the daily backup timer `kiji-backup.timer` and creates the backup location `/var/lib/kiji/backups`
- Creates the administrator account `admin` (first time only; a temporary password is shown) and sets up the initial interest profile
- Publishes the app with `tailscale serve --bg 8000` (open the `https://<machine-name>.<tailnet-name>.ts.net` URL that is shown; this step is skipped if Tailscale is not installed)

### 3. Log in and import your subscriptions

Open the URL that was shown, log in as `admin` with the temporary password, and set a new password.
Under Settings → Import/Export (設定 → 取り込み・書き出し), import the OPML file you exported from Feedly. From the same place (or with "Export as OPML (OPML で書き出す)" in the "Subscribed feeds (購読フィード)" section), you can download your subscribed feeds as OPML with their folder structure and move them to another RSS reader.
Settings → Interest profile (設定 → 興味プロファイル) contains a sample (`deploy/profile.txt`, a fictional example); rewrite it to describe your own interests.

### 4. AI settings (optional)

Each user registers their own AI and translation API keys under Settings → AI API keys (設定 → AI の API キー) (registering, changing, and deleting a key require your current password, and a code if you use two-factor authentication).
You can register keys for Claude, the OpenAI-compatible API, DeepL, Google Translate, OpenAI, and Gemini, and the costs are billed to the contract of the person who registered the key. Without a key, recommendations still work with local scoring only.

- A key is used only for its owner's actions and for processing new articles of the feeds its owner subscribes to (AI scoring, headline translation, vulnerability annotation, and rebuilding page-monitoring rules). When several people subscribe to the same feed, the key of the one who has used it least goes first.
- Translations, key points, and vulnerability annotations are saved with the article and also shown to the other users who can read the same article (including those without a key, at no extra cost).
- Keys are stored encrypted and never shown on screen after they are registered. However, whoever administers the server can technically get at the keys. We recommend creating a key just for this app in each service and setting a spending limit on it.
- To turn off AI for the whole server, the administrator writes `NEWS_AI_ENABLED=false` in `/etc/kiji/kiji.env`.

To use an OpenAI-compatible API (such as Ollama) instead of Claude, the administrator writes the endpoint and the model name in `/etc/kiji/kiji.env` and runs `sudo systemctl restart kiji` (example for Ollama):

```bash
NEWS_AI_PROVIDER=openai_compat
NEWS_OPENAI_COMPAT_BASE_URL=http://127.0.0.1:11434/v1
NEWS_OPENAI_COMPAT_MODEL=<model-name>
# NEWS_OPENAI_COMPAT_KEY_REQUIRED=true   # whether each user needs an API key (if empty, decided from the endpoint)
```

- An endpoint of your own (the same server, LAN, or Tailscale) can be used by everyone without registering a key. A service on the internet (such as OpenRouter) can be used by each user who registers a key under Settings → AI API keys.
- Ollama's default context length can be short, and then the input for AI scoring and body translation gets truncated. Set `OLLAMA_CONTEXT_LENGTH=32768` for the Ollama service (`sudo systemctl edit ollama`, and `Environment="OLLAMA_CONTEXT_LENGTH=32768"` under `[Service]`), or use a model created from a Modelfile with `PARAMETER num_ctx 32768`.
- A local GPU can be slow, so the default time limit is 300 seconds (`NEWS_OPENAI_COMPAT_TIMEOUT`). With a server that does not support JSON schemas, kiji switches to another mode automatically.
- Only when page monitoring builds its way of reading a page with AI, kiji waits at most about 65 seconds when adding a subscription and about 125 seconds in a periodic fetch, regardless of this setting. Slow models (for example, running on CPU only) may not finish in time, and then only the inference from the page structure is used (such attempts do not count toward the AI limits).
- The endpoint may be on the LAN or Tailscale (the ban on internal addresses for feed fetching does not apply here). To use it for translation too, choose "OpenAI 互換" (OpenAI-compatible) under Settings → Reading → Translation engine (per user).
- Recommendations found on the web work only with Claude. For other settings, see the `openai_compat` section of `deploy/kiji.env.example`.

For translation only, you can also use services other than Claude. Register a key for DeepL, Google Translate, OpenAI, or Gemini, and choose the engine under Settings → Reading → Translation engine (設定 → 読み方 → 翻訳エンジン) (per user).

The server-wide API keys written in `/etc/kiji/kiji.env` for earlier versions (up to 0.1.41) are no longer used. At the first start after updating, they are moved to the administrator's account if there is exactly one administrator.
If there are several administrators, they are not moved automatically, so run `sudo kiji-admin import-ai-keys <username>` to move them to the account of the person who will use them.
After checking under Settings → AI API keys that they were moved, delete the API key lines from `kiji.env` and restart (while they remain, the admin screen shows "要対応" (action needed)). Other users cannot use AI until they register their own keys.

### 5. Add users

Issue accounts under "Accounts (アカウント)" in the admin screen. The temporary password is shown only on the screen right after the account is issued.
To use AI and translation, they also register their own API keys (see "AI settings" above).
The other person's device must also be connected to the same Tailscale network (you can invite them with Tailscale's sharing feature).

## Tips

### Two-factor authentication

- Under Settings → Two-factor authentication (設定 → 2 段階認証), press "Start setup (設定を始める)" (your password is required), scan the QR code with an authenticator app (Google Authenticator, Microsoft Authenticator, 1Password, and so on), and enter the 6-digit code to turn it on.
- The 10 recovery codes shown at that time are shown only once. Print them or otherwise keep them somewhere safe. If you cannot use the authenticator app, you can log in with a recovery code instead of a code (each works once).
- If both the authenticator app and the recovery codes are lost, an administrator can turn it off with "2 段階認証を解除" (turn off two-factor authentication) on the admin screen (the administrator's own password is required). If the administrator is locked out, run `sudo kiji-admin reset-2fa <username>` on the server.
- Too many wrong passwords or codes lock the login, and repeated locks last longer (up to 24 hours). To remove a lock right away, run `sudo kiji-admin unlock-login <username>`.
- Setting `NEWS_SECRET_KEY` in `/etc/kiji/kiji.env` (for example, a value made with `openssl rand -base64 32`) encrypts the two-factor secrets inside the database. Do not change or remove it after setting it (no one's codes could be verified any more, and registered AI API keys would have to be registered again).

### Passkeys

- To use them, make the app reachable over HTTPS with a host name, write that address in `NEWS_PASSKEY_ORIGIN` in `/etc/kiji/kiji.env`, and restart with `sudo systemctl restart kiji`. They do not work with an IP address or over http (except localhost).
- If you open the app through Tailscale Serve, turn on MagicDNS and HTTPS Certificates on the DNS page of the Tailscale admin console and set up `tailscale serve` on the server; the app is then at `https://<machine name>.<tailnet name>.ts.net`. In that case use `NEWS_PASSKEY_ORIGIN=https://<machine name>.<tailnet name>.ts.net` (issuing an HTTPS certificate puts the machine name in the public Certificate Transparency logs).
- Check the setting with `sudo kiji-admin passkey-check`.
- Under "設定 → パスキー" (Settings → Passkeys), enter your current password (and a code if you use two-factor authentication), press "パスキーを追加" (add a passkey), and follow your device's prompts. You can add one for each device or password manager you use.
- Press "パスキーでログイン" (log in with a passkey) on the login screen and choose your passkey to log in. Because user verification on the device (biometrics or a PIN) is required, no two-factor code is asked. Password login keeps working too.
- If you lose a device, log in from another device and delete that passkey (your current password is required; sessions other than the current device are logged out too). Administrators can delete all of a user's passkeys with "パスキーを削除" (delete passkeys) on the admin screen, or with `sudo kiji-admin reset-passkeys <username>` on the server.
- Passkeys are bound to the host name of `NEWS_PASSKEY_ORIGIN`. If you change the address, registered passkeys stop working (register them again).

### Adding to Read later from a phone or browser

- Open "ブックマークレット・共有から追加" (add from a bookmarklet or share) above the "Read later" list (`/later/add`) to see the instructions and the bookmarklet. Drag the bookmarklet to your bookmarks bar, and you can add the page you are viewing after a confirmation screen.
- Android: Install kiji with "Add to Home screen" in Chrome, and kiji appears in other apps' share menus.
- iPhone and iPad: In the Shortcuts app, make a shortcut "URL Encode" → "Text" (`https://<kiji address>/later/add?url=` + the encoded URL) → "Open URLs", and show it in the share sheet (the steps are also on the `/later/add` screen).
- You can also paste a URL into the field on the "Read later" list. Added articles are visible only to you, up to 60 per user per hour.

### Sharing to Discord or Slack

- Register, with a name, under Settings → Share (設定 → 共有) the URL made under "Integrations → Webhooks" in the Discord channel settings, or the URL made with the Incoming Webhooks app in Slack.
- Choose the destination with "Share" on the article screen, add an optional comment, and send. Mentions such as `@everyone` are disabled in what is sent.
- Anyone who knows a webhook URL can post with it, so it is a secret. The screen shows only part of it, and it is not written to the logs (it is stored in the database and its backups). Each user can send up to 30 times per hour.
- To share to Mastodon through its post screen, enter your server name (for example `mastodon.social`) under Settings → Share.

### Subscribing to sites without a feed

- Enter the URL of a site page under Settings → Subscribed feeds (設定 → 購読フィード), and when no feed is found, press "Monitor this page and subscribe (このページを監視して購読する)". Use a page that lists articles (a news list, an announcements list, and so on).
- The page is fetched at the same interval as feeds, and new articles are imported. If the site's layout changes and the page can no longer be read, the way it is read is rebuilt after 2 failures in a row (with AI when available) and checked against articles read before switching. The subscription list in the settings shows a "ページ監視" (page monitoring) badge and recent changes.
- Pages rendered by JavaScript and pages that need a login cannot be read. AI rebuilds are limited to `NEWS_PAGE_AI_DAILY_LIMIT` (default 20) per 24 hours in total.

### Using kiji from AI apps (MCP)

kiji is an MCP server that offers AI apps these tools: article search, the unread list, recommendations, an article's text, the folder list, the unread digest, and the Read later list and adding to it (adding only with tokens that allow it). The AI reading an article does not mark it as read.

AI apps that can connect (Claude as of December 2026):

| AI app | Connects | How |
|---|---|---|
| Claude Code (on a device that can reach kiji) | Yes | Directly over HTTP |
| Claude Desktop (on a device that can reach kiji) | Yes | Register the bridge script as a "local MCP server" in its configuration file |
| claude.ai (browser), the mobile apps, "custom connectors" (claude.ai and Claude Desktop) | Yes, with a public entrance | They connect from Anthropic's servers, so they need HTTPS (port 443) published on the internet. Publish only the MCP and OAuth paths with nginx or similar and connect with OAuth ("Using kiji from claude.ai and the mobile apps" below) |

Steps:

1. Under Settings → Use from AI apps (MCP) (設定 → AI アプリから使う(MCP)), enter your current password (and a code if you use two-factor authentication) and issue a token. The token is shown only on that screen (the server stores only its hash). Issue one per AI app or device so that you can revoke just one. The screen also shows the two settings below with the token filled in.
2. The endpoint is the address you open kiji at plus `/mcp` (for example `https://kiji.example.ts.net/mcp`). To make sure the screen shows the right address, set `NEWS_BASE_URL` in `/etc/kiji/kiji.env`.
3. Claude Code: run the following in a terminal and check that `claude mcp list` shows "Connected" (the token is saved in `~/.claude.json`).

```bash
claude mcp add --transport http --scope user kiji https://kiji.example.ts.net/mcp \
  --header "Authorization: Bearer <token>"
```

4. Claude Desktop: put the bridge script `kiji_mcp_stdio.py` (downloadable from the settings screen; the same as `newsreader/mcp_stdio.py` in the repository; it needs only the standard library of Python 3.9 or later) on your Mac, save the token as a one-line file (`chmod 600`), register it as below in `claude_desktop_config.json` (opened from Claude Desktop's Settings → Developer → Edit Config), and restart Claude Desktop.

```json
{
  "mcpServers": {
    "kiji": {
      "command": "/usr/bin/python3",
      "args": ["/Users/<you>/.config/kiji/kiji_mcp_stdio.py",
               "--url", "https://kiji.example.ts.net/mcp",
               "--token-file", "/Users/<you>/.config/kiji/mcp-token"]
    }
  }
}
```

- Revoke tokens you no longer use, or that may have leaked, on the settings screen. Tokens also stop working when the user is disabled or must change their password (for example after an administrator reissues it). Changing your password does not delete tokens, so check that there are none you do not recognize.
- Each token is limited to 120 requests a minute. A client that sends 30 invalid tokens within 10 minutes is refused for a while (requests through the public entrance are not counted, because their source is always the proxy in front).
- Article content comes from third-party sites and may contain hidden instructions for the AI. kiji tells the AI to treat articles as data, not instructions, but do not trust the AI's answers blindly. Articles passed to an AI app are sent to that app's provider (Anthropic for Claude).
- An administrator can turn this feature off with `NEWS_MCP_ENABLED=false` in `/etc/kiji/kiji.env`.

### Using kiji from claude.ai and the mobile apps (published with nginx)

claude.ai (browser) and the Claude mobile apps connect to kiji from Anthropic's servers, so they need an entrance reachable from the internet on port 443 (they cannot connect to URLs with other port numbers). kiji publishes only its "public entrance" on the internet through an nginx that already runs with your own domain and certificate, and keeps the screens and login inside Tailscale as before.

| Entrance | Visible to | What it serves |
|---|---|---|
| `https://mcp.example.com/kiji/…` (nginx) | The internet (Anthropic's addresses only) | Only `/kiji/mcp`, the OAuth metadata (`/.well-known/oauth-protected-resource/kiji/mcp` and `/.well-known/oauth-authorization-server/kiji`), and token issuing (`/kiji/oauth/token`) |
| `https://kiji.example.ts.net/` (Tailscale Serve) | Your tailnet only | Everything as before: the screens, login, the connection approval screen (`/oauth/authorize`) |

The public entrance is a separate listener inside kiji (`NEWS_PUBLIC_PORT`, on 127.0.0.1 only) that answers only the paths above. It also drops browser cookies, so login sessions cannot be used through the public entrance. With `NEWS_PUBLIC_ALLOW_IPS`, requests whose source passed by nginx (the rightmost `X-Forwarded-For` value) is not in the list get 403 (a second layer on top of nginx's restriction).

How connecting works (OAuth): when you add the connector in claude.ai and click "Connect", the browser goes to kiji's connection approval screen (at the screens' address inside Tailscale). Enter your password (and a code if you use two-factor authentication) and click "Allow" (許可する), and claude.ai receives an access token from kiji. The screen is inside Tailscale, so do this on a device connected to Tailscale. Once approved, the mobile apps can use it too. No token needs to be issued.

Steps (replace `mcp.example.com` with your own domain on nginx, and `kiji.example.ts.net` with the address of kiji's screens):

1. Add the following to `/etc/kiji/kiji.env`. You can choose the path in `NEWS_MCP_PUBLIC_URL` (`/kiji`) freely; the URL you enter in claude.ai is that plus `/mcp` (`https://mcp.example.com/kiji/mcp`). `NEWS_BASE_URL` is the screens' address and is where the approval screen lives; if the screens' address changes, update it and restart kiji. `NEWS_PUBLIC_ALLOW_IPS` holds the addresses Anthropic publishes ([IP addresses](https://platform.claude.com/docs/en/api/ip-addresses), as of December 2026). install.sh and other scripts read `kiji.env` with bash, so put double quotes around a value that contains spaces.

```bash
NEWS_MCP_PUBLIC_URL=https://mcp.example.com/kiji
NEWS_PUBLIC_PORT=8001
NEWS_PUBLIC_ALLOW_IPS="160.79.104.0/21 153.61.208.0/20"
NEWS_BASE_URL=https://kiji.example.ts.net
```

2. Run `sudo bash deploy/install.sh` (kiji restarts; the screens stay on Tailscale Serve port 443 as before).
3. Install the nginx examples, add the single line `include /etc/nginx/snippets/kiji-mcp.conf;` inside your existing port 443 server block (the one with `server_name mcp.example.com`), and reload. If you chose a path other than `/kiji` or a port other than 8001, edit the installed files too.

```bash
sudo cp /opt/kiji/app/deploy/nginx-kiji-mcp.conf /etc/nginx/snippets/kiji-mcp.conf
sudo cp /opt/kiji/app/deploy/nginx-kiji-mcp-proxy.conf /etc/nginx/snippets/kiji-mcp-proxy.conf
sudo nginx -t && sudo systemctl reload nginx
```

4. Check: nginx lets only Anthropic's addresses through, so opening it from your own device gives 403. On the server, open the public entrance directly: if the first command prints the metadata JSON and the second gives 401, it is ready. If the third (from your own device) gives 403, nginx's restriction works.

```bash
curl -H 'X-Forwarded-For: 160.79.104.1' http://127.0.0.1:8001/.well-known/oauth-protected-resource/kiji/mcp
curl -i -X POST -H 'X-Forwarded-For: 160.79.104.1' http://127.0.0.1:8001/kiji/mcp
curl -i https://mcp.example.com/kiji/mcp
```

5. In a browser on a computer connected to Tailscale, open claude.ai and choose "Add custom connector" under Customize → Connectors. Enter `https://mcp.example.com/kiji/mcp` as the URL and add it (if asked to choose an OAuth client, pick "Use Claude's published identity"), then click "Connect". On kiji's connection approval screen, enter your password and click "Allow" (許可する).
6. Turn kiji on under "+" → Connectors in a conversation and ask something like "summarize today's important news from kiji". The mobile apps work too with the same account.

- ModSecurity (optional): the end of `nginx-kiji-mcp-proxy.conf` has the lines to turn it on (commented out). If you use OWASP CRS 4, also uncomment the three `SecRuleUpdateTargetById 930120 …` lines there. Claude sends items such as `claudecode/toolUseId` in the request's `_meta`; ModSecurity flattens the JSON into names such as `json.params._meta.claudecode/…`, and rule 930120 (OS file access) falsely flags the `.claude` in them and blocks tool calls (claude.ai shows Bad Gateway). If connecting works but no articles come back, check the audit log for the rule that matched.
- If you use something that bans sources automatically from logs such as ModSecurity's (fail2ban, CrowdSec, and so on), exclude Anthropic's addresses (`160.79.104.0/21` and `153.61.208.0/20`) from banning (`ignoreip` in fail2ban). A single false positive can get Anthropic's addresses banned, and then every connection from claude.ai times out (nothing reaches nginx's access log either).
- If a CDN or another proxy sits in front of nginx, the source nginx sees is not Anthropic's address and the source restriction refuses the request. In that case, recover the real source with nginx's `real_ip` settings.
- If Anthropic's addresses change, update both the `allow` lines in `nginx-kiji-mcp-proxy.conf` and `NEWS_PUBLIC_ALLOW_IPS`.
- Revoking a connection: revoke it under "Connected apps" (接続中のアプリ) in "Use from AI apps (MCP)" in the settings. Remove the connector on the claude.ai side too.
- To stop publishing: remove the `include` line from the server block and run `sudo systemctl reload nginx`; it is then unreachable from the internet. To turn it off in kiji too, remove `NEWS_PUBLIC_PORT`, `NEWS_MCP_PUBLIC_URL`, and `NEWS_PUBLIC_ALLOW_IPS` from `kiji.env` and run `sudo systemctl restart kiji`.
- Things to know: the public entrance's domain and path, and the screens' address written in the metadata (`….ts.net`), become public. Anthropic's addresses are shared by all Claude users, so the source restriction is not a substitute for authentication (requests without an access token get 401). Articles passed to claude.ai are sent to Anthropic. Only claude.ai and Claude Code (`NEWS_OAUTH_CLIENTS`) are allowed as clients; connections from unknown apps are refused before the approval screen.
- Access tokens expire after 1 hour, and refresh tokens 30 days after last use (claude.ai renews them automatically). They also stop working when the user is disabled or must change their password. Changing your password does not remove connections, so check for connections you do not recognize.
- Without your own domain: Tailscale Funnel can also publish the public entrance. Tailscale cannot split one port between "tailnet only" and "public", though, so the screens move to port 8443 (put `NEWS_TS_SERVE_PORT=8443`, `NEWS_BASE_URL=https://kiji.example.ts.net:8443`, `NEWS_MCP_PUBLIC_URL=https://kiji.example.ts.net`, and `NEWS_PUBLIC_PORT=8001` in `kiji.env`, run `sudo bash deploy/install.sh`, then `sudo tailscale serve --https=443 off` and `sudo tailscale funnel --bg --https=443 http://127.0.0.1:8001`). Funnel must be allowed under Access controls in the admin console, and no source restriction can be applied (leave `NEWS_PUBLIC_ALLOW_IPS` empty). There is also no request-rate limit or cutoff for connections that send slowly, as nginx has, so kiji only limits how many it handles at once (64). If you worry about sustained attacks, choose the setup with a reverse proxy such as nginx in front.

## Running behind a reverse proxy (nginx, Caddy, and so on)

Instead of Tailscale Serve, or in front of it, you can also use nginx, Caddy, or a similar proxy. The app listens on 127.0.0.1:8000 by default, so put the proxy on the same server (to put it on a different server, see "Changing the listen address" below).

- **At the root (`https://example.jp/`)**: No app settings need to change. All redirect targets and links are relative and do not include the host name, so they do not depend on the values of `Host` or `X-Forwarded-Proto`.
- **Under a subpath (`https://example.jp/kiji/`)**: Write `NEWS_ROOT_PATH=/kiji` in `/etc/kiji/kiji.env` and run `sudo systemctl restart kiji`. `/kiji` is then added to links, forms, JavaScript requests, redirect targets, and the Path of the login cookie. It works whether the proxy strips the `/kiji` prefix before forwarding or forwards it unchanged. Opening just `/kiji` redirects to `/kiji/`. You cannot use a name that matches one of the app's own paths, such as `/a`, `/api`, `/static`, or `/settings` (it causes an error at startup).
- When serving over HTTPS, use `NEWS_COOKIE_SECURE=true` (as in the default kiji.env). Over plain HTTP, the browser cannot store the cookie marked Secure, and you cannot log in.
- OPML imports can be up to 2MB, and translating the body text of a long article takes about a minute, so raise the proxy's request size limit and timeout.

nginx example (subpath; to serve at the root, use `location /` and leave `NEWS_ROOT_PATH` empty):

```nginx
location /kiji/ {
    proxy_pass http://127.0.0.1:8000/;   # the trailing / strips the prefix before forwarding (it also works without stripping)
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    client_max_body_size 3m;
    proxy_read_timeout 180s;
}
```

Caddy example (subpath):

```
example.jp {
    handle_path /kiji/* {
        reverse_proxy 127.0.0.1:8000
    }
    redir /kiji /kiji/
}
```

To serve under a subpath with Tailscale Serve, use a command such as `sudo tailscale serve --bg --set-path=/kiji 8000` (`NEWS_ROOT_PATH=/kiji` is also required).

## Changing the listen address

Write the settings in `/etc/kiji/kiji.env` and run `sudo systemctl restart kiji` (re-running `sudo bash deploy/install.sh` also applies them).

| Setting | Default | Description |
|---|---|---|
| `NEWS_HOST` | `127.0.0.1` | The address to listen on. `0.0.0.0` means all IPv4 addresses, `::` means all IPv6 addresses (not including IPv4), and you can also give a specific address (a LAN or tailnet IP) |
| `NEWS_PORT` | `8000` | The port to listen on. Ports below 1024, such as 80, can also be used |
| `NEWS_FORWARDED_ALLOW_IPS` | `127.0.0.1` | Addresses of proxies whose `X-Forwarded-Proto` and similar headers are trusted (comma-separated). Set this to the proxy's address when the proxy is on a different server |

Example: opening the app directly from devices on the LAN at `http://<server-address>:8000/`, without Tailscale or a proxy

```bash
NEWS_HOST=0.0.0.0
NEWS_PORT=8000
# this is not HTTPS, so you cannot log in unless this is false
NEWS_COOKIE_SECURE=false
```

Notes:

- If you open the app directly without HTTPS, passwords and cookies are sent unencrypted. Do not expose it directly to the internet; keep it inside your LAN, or put an HTTPS reverse proxy in front of it. On a VPS, use a firewall (`ufw` or your cloud provider's settings) to limit the open ports and the allowed sources.
- If you specify a particular address (such as a tailnet IP), the service fails to start until that address becomes available, and it tries to restart every 5 seconds.
- Even if you change the listen address, `install.sh` still sets up Tailscale Serve as before when Tailscale is installed.

## Operations

```bash
sudo systemctl status kiji             # status
sudo journalctl -u kiji -f             # logs
sudo kiji-admin fetch --all            # fetch all feeds now
sudo kiji-admin feed-report            # list feeds that cannot be fetched
sudo kiji-admin create-user taro --display-name Taro
sudo kiji-admin rename-user <old-name> <new-name>            # change a user name (data is kept)
sudo kiji-admin import-opml admin /path/to/feedly.opml   # put the file where the kiji user can read it
sudo kiji-admin backup                 # back up now
sudo kiji-admin backups                # list backups
sudo kiji-admin version                # installed version and running server version
sudo kiji-admin import-ai-keys <username> # move the server-wide API keys of earlier versions to that account
sudo kiji-admin reset-2fa <username>      # turn off two-factor authentication (when the app and recovery codes are lost)
sudo kiji-admin unlock-login <username>   # remove a lock caused by failed logins
sudo kiji-admin reset-passkeys <username> # delete all passkeys (when a device is lost)
sudo kiji-admin passkey-check            # check the passkey settings
```

- Update: Extract the new version (or run `git pull` if you cloned it with git) and re-run `sudo bash deploy/install.sh` (data and settings are kept). At the end it shows the version of the running server.
- Checking the running version: the version number appears at the bottom of the settings screen. The admin screen shows the version, commit, install time, and start time under "Update processing", and warns if new files were installed but the server has not been restarted. On the server, `sudo kiji-admin version` compares the installed files with the running server (the commit is also shown when installed from a git working tree).
- Backup: Every day at around 4:30 (shifted by up to 30 minutes; server time), a backup named `news-<date>-<time>.db.gz` is taken in `/var/lib/kiji/backups`, and the 7 newest are kept. A backup missed while the server was down is taken at the next boot. The copy is made safely while the app is running, so you do not need to stop the service (and the `sqlite3` command is not needed). You can change the location with `NEWS_BACKUP_DIR` and the number kept with `NEWS_BACKUP_KEEP` (0 turns off automatic backups). If you change the location, re-run `sudo bash deploy/install.sh` (it cannot be under `/home`). The location and the directories above it must not be writable by any user other than the kiji user and root (if other users can write there, files could be swapped, so no backup is taken; the reason is shown on the admin page). To be safe against disk failure, also copy the backups to another place from time to time.
- Restore: Stop the service with `sudo systemctl stop kiji`, run `sudo kiji-admin restore <file>` (a name shown by `backups`, or a path), and when it finishes, start the service with `sudo systemctl start kiji`. You cannot restore while the service is running. Before restoring, the current database is saved in the same place as `news.db.pre-restore-<date>-<time>` (the 3 newest are kept). A restore revokes all login sessions, MCP tokens, and OAuth app connections, so users must log in again and reissue or reconnect them (passwords also go back to what they were when the backup was taken). A bare file name is looked for in the backup location.
- Restoring also brings passkeys back to the time of the backup (passkeys deleted after that come back too, so check "設定 → パスキー" (Settings → Passkeys)).
- Backups also contain the two-factor secrets (unencrypted unless `NEWS_SECRET_KEY` is set) and the Discord and Slack webhook URLs. Keep them away from other people when you copy them elsewhere.
- Backups also contain the encrypted AI API keys, but not the key that encrypts them (`/var/lib/kiji/ai-keys.secret`, or `NEWS_SECRET_KEY`). When you restore on another server, move this key too, or register the API keys again.
- Disk usage: The index for article search is kept inside the database, so the file gets larger by that amount (the more articles whose full text was fetched or translated, the larger it gets). Thumbnails for article lists (`/var/lib/kiji/thumbs`, a few tens of KB each) are kept up to `NEWS_THUMB_CACHE_MB` in total (1000MB by default), and anything over that is deleted oldest first.
- Uninstall: After `sudo systemctl disable --now kiji kiji-backup.timer && sudo tailscale serve reset`, delete the locations in the table above and run `sudo userdel kiji`

## Estimated cost of AI scoring

AI scoring sends only the title and the first 160 characters of new articles, in batches of 40, and never scores the same article twice.
The default model is `claude-opus-5-5` (input $4 / output $20 per 1M tokens), with effort set to low.
Our rough estimate is about 2 to 3 dollars per 1,000 articles, but this has not been measured with real article volumes. Check your usage in the Claude Console after you start using it.
The number of articles scored per user in 24 hours is capped by `NEWS_AI_DAILY_LIMIT` (default 1,500). Articles over the limit are ranked by local scoring only.
To reduce costs, you can change the model to `NEWS_AI_MODEL=claude-haiku-5-5` in `/etc/kiji/kiji.env`.

When the translation engine is Claude, translation uses the same model. Headlines are limited to `NEWS_TITLE_TRANSLATE_DAILY_LIMIT` (default 2,000) per user per 24 hours, and body text to `NEWS_TRANSLATE_DAILY_LIMIT` (default 100) per user per 24 hours. Simply showing a saved translation does not count.
Because translating body text produces long output, a long article is expected to cost about a few dozen yen each (a rough estimate, not measured).
DeepL and Google Translate charge by character count (Google Translate Basic has a free tier of up to 500,000 characters per month, and HTML tags are also counted as characters).
OpenAI and Gemini charge by tokens, and you can change the models with `NEWS_OPENAI_MODEL` and `NEWS_GEMINI_MODEL`.
Even if you switch engines, articles that have already been translated show the saved translation (they are not translated again).
The AI summaries in the vulnerability digest also use the same model: the headline and first 400 characters of articles identified as vulnerability articles are sent in batches of 40, and each article is summarized only once (shared among users).
This is limited to `NEWS_VULN_AI_DAILY_LIMIT` (default 300; 0 disables AI) per user per 24 hours. Our rough estimate is around 4 dollars per 1,000 articles, but this has not been measured.
For users who have the digest turned on, vulnerability articles are left out of AI scoring for recommendations, which reduces that part of the scoring cost.
For recommendations found on the web, web search in the Claude API costs 10 dollars per 1,000 searches (1 cent per search), plus token charges for reading the search results (the model is `NEWS_WEB_SEARCH_MODEL`, which defaults to the same as `NEWS_AI_MODEL`).
Searches are limited to `NEWS_WEB_SEARCH_PER_RUN` (default 3) per run and `NEWS_WEB_SEARCH_DAILY_LIMIT` (default 10) per user per 24 hours, so the search fee itself is capped at 10 cents per user per day.
Token charges depend on the amount of search results and have not been measured. Once you start using it, check your usage in the Claude Console. No searches are made on days when the top page is not opened.
Key points (AI) sends the headline and body (up to 12,000 characters) of the article where you pressed the button (or of each article you open, if they are shown automatically), and receives three lines of key points. The model is `NEWS_SUMMARY_MODEL` (by default the same as `NEWS_AI_MODEL`). The saved key points of an article are reused for everyone, so there is no cost from the second time on.
Each user can have up to `NEWS_SUMMARY_DAILY_LIMIT` (default 100; 0 disables the feature) new summaries made per 24 hours. With the default model, a long article is expected to cost a few cents each (a rough estimate, not measured). If you have key points shown automatically, a summary is made for each article you open, so the cost goes up.
The unread digest, when summarizing with AI, calls AI once per folder (up to the 12 folders with the most articles) and sends the headline, first 360 characters and saved key points of the representative article of each topic, plus the interest profile. One digest covers up to `NEWS_DIGEST_MAX_ARTICLES` (default 300) articles, and each user can make up to `NEWS_DIGEST_DAILY_LIMIT` (default 5) per 24 hours. With the default model (`NEWS_DIGEST_MODEL`, by default the same as `NEWS_AI_MODEL`), summarizing 300 articles is expected to cost around 1 USD each time (a rough estimate, not measured). To keep costs down, set a cheaper model in `NEWS_DIGEST_MODEL`, or narrow the period or folder.
Page monitoring for sites without a feed uses AI only when building the way to read a page and when rebuilding it after the site's layout changes (sending the page outline, up to 30,000 characters), up to `NEWS_PAGE_AI_DAILY_LIMIT` (default 20) times per 24 hours in total and 10 times per user.
The cost of running on an OpenAI-compatible API depends on the service (with a local Ollama, only electricity). If you write prices (USD per 1M tokens) in `NEWS_OPENAI_COMPAT_PRICE_IN` and `NEWS_OPENAI_COMPAT_PRICE_OUT`, the admin screen shows an estimated cost.
You can check how much has actually been used under "AI usage (AI の利用量)" in the admin screen. For Claude, it also shows an estimated cost calculated from the recorded token counts and web searches and a price table (for DeepL, Google Translate, OpenAI, and Gemini, only the amounts are shown). Check the exact charges in each service's console.
The costs go to the contract of the person who registered the API key. Because the limits are per user, the total used by the server grows as more people register keys.
Recommendations for users without an API key use local scoring only, without AI scoring.

## Icon

The icon is a flat, stylized design of a pheasant (kiji, 雉) in five colors. The source is `newsreader/static/icon.svg`, and the other files are exported from it.

| File | Use |
|---|---|
| `newsreader/static/icon.svg` | Source. Browser tab (in browsers that support SVG), the logo at the top left of the screen, and the login screen |
| `newsreader/static/favicon.ico` | The favicon served at `/favicon.ico` (contains 32px and 192px PNGs) |
| `newsreader/static/favicon-32.png` | Source image for favicon.ico |
| `newsreader/static/apple-touch-icon.png` | iPhone and iPad home screen (180px) |
| `newsreader/static/icon-192.png` / `icon-512.png` | Home screen on Android and other platforms (web manifest) |

To replace the icon, export PNGs in each size from the SVG, then rebuild favicon.ico with `python tools/make_favicon.py`.

## Development

The development workflow and rules are in [AGENTS.md](AGENTS.md), the architecture and specification are in [docs/SPEC_en.md](docs/SPEC_en.md), and the change history is in [changelog.md](changelog.md). AGENTS.md and changelog.md are written in Japanese.

Development happens on the `develop` branch, and the `main` branch holds released versions only. Use `main` to install and update, and open pull requests against `develop`.

```bash
python -m venv venv && . venv/bin/activate
pip install -r requirements.txt pytest
python -m pytest
NEWS_DATA_DIR=./data python -m newsreader create-user admin --admin
NEWS_DATA_DIR=./data python -m newsreader serve --port 8000   # http://127.0.0.1:8000 (--host / --port take precedence over NEWS_HOST / NEWS_PORT)
```

## License

kiji is licensed under the [Apache License 2.0](LICENSE) (see [NOTICE](NOTICE) for attribution and third-party dependency notes).

- **Third-party content and translation APIs**: kiji is designed as a self-hosted reader for personal, family, or small-group use. Full-text extraction, page monitoring, and thumbnail fetching do not automatically parse `robots.txt`, so operators should respect target sites' terms of service and keep fetch intervals (`NEWS_FETCH_INTERVAL_MIN`) reasonable. In multi-user deployments, fetched article bodies, translations, and AI summaries are shared among users subscribed to the same article. When using Google Cloud Translation, the body translation view shows the provider label, while translated headlines (`title_ja`) in article lists do not display a provider label; review the [Cloud Translation Attribution Requirements](https://cloud.google.com/translate/attribution) for your deployment.
