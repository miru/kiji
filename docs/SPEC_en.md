# kiji specification

[日本語](SPEC_ja.md)

This document describes the behavior of the code in the same repository (it is updated together with the code; for changes per version, see [changelog.md](../changelog.md)).

It summarizes the structure and behavior for developers (people and AI) who read the code. The user-facing description and the installation steps are in [README_en.md](../README_en.md). When you change the structure or the tool specifications, update this document as well (the update rules are in the chapter "Version numbers and update rules").

## Overview

### What the app does

kiji is a self-hosted news reader (web app) that periodically fetches registered RSS/Atom feeds and, for each user, ranks the articles they are likely to be interested in at the top. Its main features are:

- Fetching feeds and storing articles (the same article appearing in several feeds is merged into one)
- Detecting advertisement articles, and removing ad and tracking elements from article HTML
- Extracting the full text from the original article page
- Recommendation scoring (local scoring, and AI scoring with the Claude API or an OpenAI-compatible API). When there is no AI reason, the reason from local scoring is shown
- Watch words (articles containing registered words are marked and placed at the top of the recommendations), and related articles on the article screen
- Japanese translation of headlines and bodies of foreign-language articles (Claude, DeepL, Google Translate, OpenAI, Gemini)
- A digest of vulnerability-related news (the vulnerability digest)
- Using the Claude API web search tool to find recommended articles on sites outside the user's subscriptions
- Full-text search of articles, and registering words to hide (mute)
- Article key points by AI (three items in Japanese)
- "Unread digest": AI turns piled-up unread articles into articles written per folder and per topic (with links to the original articles)
- History of read articles, and undoing "Mark all as read"
- Display settings (font size, line height, body width, color theme)
- Adding pages outside the user's subscriptions to "Read later" (bookmarklet, Android share, iPhone Shortcuts, pasting a URL)
- Sharing articles (X, Bluesky, Mastodon, copying the link, and Discord and Slack Incoming Webhooks)
- Two-factor authentication (TOTP and recovery codes)
- Passkey (WebAuthn) login (without entering a user name or password)
- Page monitoring for sites without a feed (the way to read the article list is inferred, and rebuilt with inference and AI when the page layout changes)
- Grouping the same news reported by different sites into one item in lists
- Saving "Read later" articles on the device to read them offline (Service Worker)
- Recording the usage and estimated cost of external AI and translation APIs (admin screen)
- Daily automatic database backups, and restoring from them
- Automatic feed discovery from a site URL
- "Read later (あとで読む)", marking as read by scrolling, OPML import and export

### Intended users

It is meant for use by a small group (such as family or acquaintances), with accounts issued by an administrator. Subscriptions, read status, reactions, and the interest profile are kept separately for each user. There is no self-registration for users.

### Deployment assumptions

- It is implemented with Python 3.11 or later (the server is assumed to run 3.14, and the full test suite is checked to pass on 3.14), FastAPI, and SQLite (a single file). It does not use containers; it runs with a Python virtual environment (venv) and systemd.
- By default it listens on `127.0.0.1:8000` (`NEWS_HOST`, `NEWS_PORT`). Users are expected to open it over HTTPS through Tailscale Serve or a reverse proxy (nginx, Caddy, and so on).
- It can also be placed under a subpath (for example `/kiji`) (`NEWS_ROOT_PATH`).

## Directory and module layout

### Repository root

| Path | Role |
|---|---|
| `newsreader/` | The application itself (Python package) |
| `newsreader/templates/` | Jinja2 templates |
| `newsreader/static/` | CSS, JavaScript, icons, web manifest |
| `deploy/` | Installation script, systemd unit, sample configuration file |
| `tests/` | pytest tests |
| `tools/` | Helper scripts for development |
| `docs/` | Specification (Japanese and English versions) |
| `changelog.md` | Development log (changes for each version) |
| `requirements.txt` | Dependencies (pinned versions) |
| `README.md` / `README_ja.md` / `README_en.md` | Entry point, and the user-facing description and installation steps |
| `AGENTS.md` | Development rules specific to this repository (authoritative) |
| `AGENTS-miru.md` | Development rules shared by all projects |
| `CLAUDE.md` | Makes Claude Code load `AGENTS.md` |
| `LICENSE` | The text of the license (Apache License 2.0) |

### Modules in newsreader/

| Module | Role |
|---|---|
| `__init__.py` | Version number `__version__` |
| `__main__.py` | Command line (`python -m newsreader <サブコマンド>`) |
| `config.py` | Reads settings from environment variables (`Settings`, `load_settings()`, `normalize_root_path()`, `normalize_base_url()`). Creates `settings` when the module is loaded |
| `db.py` | SQLite schema, migration by adding columns, per-thread connections (`Database`), `now_iso()` |
| `auth.py` | Password hashing, sessions, CSRF token checks, login failure limits (reserving attempts, extending the lock, failure notices, the per-client limit `LoginThrottle`), length limits for user names and passwords, signing of on-screen notices (`flash_url()`, `read_flash()`) |
| `app.py` | FastAPI app (`create_app()`). Routes for screens and the API, security headers, `RootPathMiddleware` for subpath support, template filters |
| `jobs.py` | Periodic job (`scheduler()`) and the processing of one run (`run_cycle()`) |
| `fetcher.py` | Fetching feeds, storing articles, extending the interval after failures, deleting old articles (`purge_old()`) |
| `adfilter.py` | Ad article detection (`detect_ad()`) and HTML cleaning and sanitizing (`clean_html()`) |
| `extract.py` | Full-text extraction from the original article page (trafilatura) |
| `netguard.py` | SSRF protection when fetching external URLs (`client()`, which builds every client that connects outside; `GuardedBackend`, which resolves the name at connect time and connects to the validated address; `event_hooks()`, which checks name resolution for every request and the connected peer address on response), the size limit on received data (`read_limited()`), and the filter that masks secrets in logs (`install_log_redaction()`) |
| `urls.py` | URL normalization (feed URLs, the duplicate-detection key for articles, removal of tracking parameters) |
| `opml.py` | OPML import and export |
| `recommend.py` | Local recommendation scoring (including the reason `local_reason`) and AI scoring, AI rewriting of the interest profile, shared code for AI calls (`_create()`; routed to `openai_compat.py` for the OpenAI-compatible backend) |
| `aikeys.py` | Per-user API keys (storing them encrypted, `for_user()` which returns the settings with only that user's keys, moving the server-wide keys of earlier versions) |
| `aikeys_web.py` | The "AI API keys" settings screen and its routes (register, change, delete, choose the AI service) |
| `translate.py` | Language detection, choosing the translation service, translating and storing headlines and bodies |
| `translators.py` | Calls to each translation service (Claude, DeepL, Google Translate, OpenAI, Gemini, OpenAI-compatible) |
| `vuln.py` | Identifying vulnerability-related news, AI annotation, building the digest |
| `kev.py` | Fetching and storing CISA's Known Exploited Vulnerabilities (KEV) catalog |
| `notify.py` | Notifications for noteworthy vulnerabilities (sending to ntfy, Discord, and Slack, choosing what to send, validating the destination) |
| `feedcleanup.py` | Suggesting cleanup of unread feeds ("Cleanup suggestions (整理の候補)" on the settings screen) |
| `websearch.py` | Recommendations from web search (the Claude API web search tool; Claude only) |
| `search.py` | Full-text search of articles (maintaining the SQLite FTS5 index `article_fts`, and the search conditions) |
| `mute.py` | Mute (words to hide) matching, and recording the articles that contain the words (`mute_hits`). Rate limit on saving words and rebuilding the matches in chunks (shared with watch words) |
| `watch.py` | Saving watch words, recording the articles that contain them (`watch_hits`), and choosing the articles placed at the top of the recommendations |
| `terms.py` | Extracting human-readable terms (alphanumeric words, katakana words, kanji words) for the reason from local scoring |
| `related.py` | Related articles on the article screen (candidates from full-text search and TF-IDF similarity) |
| `history.py` | Conditions for the list of read articles, and recording (`read_batches`) and undoing "Mark all as read" |
| `display.py` | Choices for the display settings (font size, line height, body width, color theme) and reading them |
| `later_add.py` | Adding a page outside the subscriptions to "Read later" (URL check, fetching, extracting the body, per-user article rows, migration) |
| `share.py` | Sharing articles (SNS links, checking and sending to Discord and Slack webhooks, rate limit, masking URLs) |
| `twofa.py` | Two-factor authentication (TOTP, encrypting the secret, recovery codes, pending login challenges) |
| `twofa_web.py` | Screens and routes for two-factor authentication (the second login step, settings, reset by an administrator) |
| `passkey.py` | Passkeys (WebAuthn). Parsing the settings, challenges, verifying registration and login (the verification steps are done by the `webauthn` package) |
| `passkey_web.py` | Screens and routes for passkeys (login, registering and deleting in settings, deletion by an administrator) |
| `mcp_server.py` | The MCP server (`/mcp`: JSON-RPC handling, version negotiation, tool definitions and implementations, token checks and rate limits) |
| `mcp_web.py` | The MCP token settings screen (issuing and revoking) and the bridge script download |
| `mcptoken.py` | MCP access tokens (issuing, matching by hash, revoking, deleting expired tokens, per-token rate limits) |
| `oauth.py` | OAuth 2.1 authorization server for using /mcp from claude.ai and others (metadata, fetching and checking Client ID Metadata Documents, authorization codes, issuing, refreshing, checking, and revoking tokens) |
| `oauth_web.py` | OAuth routes (metadata, the connection approval screen, the token endpoint, revoking in settings) |
| `public.py` | The public entrance published on the internet (`NEWS_PUBLIC_PORT`): an ASGI wrapper that passes only the paths /mcp and OAuth need, and running it together with the screens' listener |
| `mcp_stdio.py` | Bridge script connecting local (stdio) MCP clients such as Claude Desktop to `/mcp` (standard library only; imports no other kiji module) |
| `openai_compat.py` | Calls to an OpenAI-compatible Chat Completions API (switching the structured-output mode, deadline, extracting and checking the JSON in the response) |
| `pagefeed.py` | Monitoring pages without a feed (subscribing, periodic fetch, building and rebuilding the rule, tentative rules, AI limits) |
| `pagerule.py` | The rule language for page monitoring (a subset of XPath): checking and building, inference, and evaluation (in a child process with time and memory limits) |
| `summarize.py` | Article key points (AI) |
| `digest.py` | Unread digest (choosing candidates, summarizing with AI, summarizing without AI, building the view) |
| `digest_web.py` | Unread digest screen and actions |
| `cluster.py` | Grouping the same news (deciding by headline similarity, and grouping in lists) |
| `discover.py` | Automatic feed discovery from a site URL |
| `usage.py` | Recording and totaling the usage of external AI and translation APIs, estimated cost from the Claude price table and the OpenAI-compatible prices (when set) |
| `backup.py` | Database backup, generation management, and restore |
| `buildinfo.py` | Information about the running version (version number, commit and install time from `INSTALL_INFO.json`, reading and writing `running.json`, output of the `version` subcommand) |
| `thumbs.py` | Thumbnails in article lists (choosing image candidates, reading og:image, fetching with SSRF protection, calling the shrinking child process, saving and deleting) |
| `thumbwork.py` | The child process that shrinks thumbnails (limits memory and CPU time, then decodes with Pillow and writes WebP) |

### templates/

| File | Role |
|---|---|
| `base.html` | Common frame (top bar with the search box, loading CSS and JS, the `csrf-token`, `kiji-root`, and `kiji-user` meta tags) |
| `_sidebar.html` | Sidebar (recommendations and unread, all articles, read later, recently read, vulnerability digest, folders) |
| `_macros.html` | Macros for article cards, rows, and action buttons |
| `_vuln.html` | Display parts for the vulnerability digest |
| `_webpicks.html` | The "Recommendations found on the web (Web で見つけたおすすめ)" section (can also be returned on its own) |
| `_undo_read.html` | The "Undo (元に戻す)" button after "Mark all as read" |
| `_share_menu.html` | The "Share (共有)" menu on the article screen |
| `_share_settings.html` | The "Share" section of the settings screen (Mastodon server name, Discord and Slack destinations) |
| `home.html` | Top page and each list (unread, all, ads, read later, recently read, folder, feed) |
| `reader.html` | Article screen (including the share menu and related articles) |
| `vuln.html` | Vulnerability digest screen |
| `digest.html` | Unread digest screen |
| `search.html` | Article search and search results |
| `muted.html` | List of articles hidden by mute |
| `discover.html` | Screen for choosing a feed when several candidates are found |
| `page_offer.html` | Confirmation screen "Monitor this page and subscribe (このページを監視して購読する)" when no feed is found |
| `later_add.html` | Confirmation screen and paste field for adding a URL to "Read later", and guides for the bookmarklet, Android, and iPhone |
| `settings.html` | Settings screen (interest profile, reading, display, watch words, words to hide, web search, share, vulnerability notifications, cleanup suggestions, subscribed feeds, two-factor authentication status, use from AI apps (MCP), OPML, the version number at the bottom) |
| `aikeys_settings.html` | The "AI API keys" settings screen (state per service, register, change, delete, choosing the AI service, usage of your own keys) |
| `twofa_settings.html` | Two-factor authentication settings screen (QR code, recovery codes, regenerating, turning off) |
| `admin.html` | Admin screen (accounts and their two-factor authentication status, the running version, update processing and the last backup, the AI service, feed status, AI usage) |
| `login.html` / `password.html` | Login, password change |
| `login_2fa.html` | Second login step (entering a verification code or a recovery code) |
| `passkey_settings.html` | Passkey settings screen (the registered passkeys, adding, deleting; setup instructions on a server where passkeys are not configured) |
| `oauth_consent.html` / `oauth_error.html` | Approval screen for connections from AI apps (OAuth), and the screen shown when connecting is not possible |
| `mcp_settings.html` | Use from AI apps (MCP) settings screen (how to connect from claude.ai, connected apps, endpoint, listing, issuing and revoking tokens, connection steps right after issuing) |

### static/

| File | Role |
|---|---|
| `style.css` | Screen styles |
| `passkey.js` | "パスキーでログイン" (log in with a passkey) on the login screen, and adding a passkey on the settings screen (calls `navigator.credentials` and sends the result as JSON) |
| `app.js` | Screen behavior (reaction buttons, marking as read by scrolling, fetching and translating the full text, key points (AI), checking web search status, marking unread from the history, the share menu, keyboard controls, and so on) |
| `later_add.js` | Builds the bookmarklet and the address for iPhone on the screen for adding to "Read later" |
| `offline.js` | Registering the Service Worker and "Save on this device (この端末に保存)" (stopping actions while offline, deleting saved data) |
| `sw.js` | Service Worker (served from `/sw.js`; caches static files and saved article pages) |
| `manifest.webmanifest` | Web manifest (`start_url` and `scope` are the relative `../`; the Android share target `share_target` is `../share`) |
| `icon.svg` | Source data for the icon |
| `favicon.ico` / `favicon-32.png` / `apple-touch-icon.png` / `icon-192.png` / `icon-512.png` | Exported icons |
| `noimage.svg` | The "NO IMAGE" picture shown in lists for articles without an image (a pheasant mascot in the same 5 colors as the icon, with a transparent background) |

### deploy/

| File | Role |
|---|---|
| `install.sh` | Install and update script (run as root) |
| `kiji.service` | systemd unit |
| `kiji-backup.service` / `kiji-backup.timer` | systemd unit and timer for the daily backup |
| `kiji.env.example` | Sample configuration file (copied to `/etc/kiji/kiji.env` at the first installation) |
| `kiji-admin` | Wrapper that runs the CLI with the production settings and run-as user |
| `profile.txt` | Initial interest profile (a fictional sample) |
| `nginx-kiji-mcp.conf` / `nginx-kiji-mcp-proxy.conf` | Example nginx configuration that publishes the public entrance (`location` blocks for the MCP and OAuth paths, the restriction to Anthropic's addresses, and the forwarding; install.sh does not use them) |

### tests/ and tools/

| Path | Role |
|---|---|
| `tests/conftest.py` | Feed-serving server for tests, fixtures for settings and the DB, helpers for creating users |
| `tests/test_*.py` | Tests for each feature (the chapter "Tests") |
| `tools/make_favicon.py` | Builds `favicon.ico` from the PNGs in `static/` (standard library only) |
| `tools/check_docs.py` | Document consistency check (the chapter "Tests") |
| `tests/test_docs.py` | Runs `tools/check_docs.py` from pytest |

## Installation and layout

### Installed locations

| Path | Contents |
|---|---|
| `/opt/kiji/app` | The program (a copy of `newsreader/`, `deploy/`, `docs/`, `requirements.txt`, `README*.md`, `changelog.md`) |
| `/opt/kiji/app/INSTALL_INFO.json` | Install record (commit, whether there were uncommitted changes, install time; written by `install.sh`) |
| `/opt/kiji/app.old` | The previous version |
| `/opt/kiji/venv` | Python virtual environment |
| `/opt/kiji/venv.old` | The previous virtual environment (only after it was recreated because the Python version changed) |
| `/etc/kiji/kiji.env` | Settings (owner root:kiji, 0640) |
| `/var/lib/kiji/news.db` | Data (`news.db` under `NEWS_DATA_DIR`) |
| `/var/lib/kiji/running.json` | Version, commit, start time, and PID of the running server (written by the server at startup, 0640) |
| `/var/lib/kiji/backups` | Backups (`NEWS_BACKUP_DIR`, 0700, kiji:kiji) |
| `/var/lib/kiji/ai-keys.secret` | The key that encrypts users' API keys (0600; created automatically when the first key is registered, if `NEWS_SECRET_KEY` is not set; not included in backups) |
| `/var/lib/kiji/thumbs` | Thumbnails for article lists (shrunk WebP files, `<first 2 characters of the key>/<key>.webp`, 0700; not included in backups) |
| `/etc/systemd/system/kiji.service` | systemd unit |
| `/etc/systemd/system/kiji-backup.service` / `kiji-backup.timer` | Unit and timer for the daily backup |
| `/usr/local/bin/kiji-admin` | Admin command |

### What install.sh does

Run it with `sudo bash deploy/install.sh`. It exits if not run as root. Installation and update use the same steps.

1. Looks for Python 3.11 or later (`KIJI_PYTHON` if set, otherwise `python3.14` down to `python3.11`, then `python3`; newer versions first). 3.10 is not used because the Pillow 13 dependency does not support it. Exits if `venv` and `ensurepip` are not available.
2. Creates the system user `kiji` if it does not exist (home `/var/lib/kiji`, no login shell).
3. Creates `/opt/kiji` (0755), `/var/lib/kiji` (0750, kiji:kiji), and `/etc/kiji` (0750, root:kiji).
4. Replaces the code: copies `newsreader`, `deploy`, `docs`, `requirements.txt`, `README*.md`, `changelog.md`, `LICENSE`, and `NOTICE` to `app.new`, removes `__pycache__`, writes the install record `INSTALL_INFO.json`, deletes the old `app.old`, moves the current `app` to `app.old`, and moves `app.new` to `app`. `app` is owned by root and readable by everyone. The install record holds the install time (UTC) and, when the parent of `deploy/` is a git working tree and `git` is available, the `HEAD` commit and whether there are uncommitted changes (untracked files are ignored). Because git reads another user's working tree as root, it is called with `-c safe.directory=<path with symlinks resolved>`, `-c core.fsmonitor=false`, and `--no-optional-locks`, so it does not rewrite the index or anything else in the working tree.
5. Creates the virtual environment if it does not exist, upgrades pip, and installs `requirements.txt`. If the virtual environment's Python version (major.minor) differs from the Python found in step 1, the old virtual environment is moved to `venv.old` and a new one is created (so that an old Python's virtual environment is not kept after Python is upgraded; an earlier `venv.old` is removed).
6. Creates `/etc/kiji/kiji.env` from `kiji.env.example` if it does not exist (an existing file is not overwritten). Places `kiji-admin` in `/usr/local/bin`.
7. Reads `NEWS_HOST` and `NEWS_PORT` from `kiji.env` using a safe Python parser (without shell execution) and decides the address used for the health check and as the proxy forwarding target (`0.0.0.0` is replaced with `127.0.0.1`, and `::` with `[::1]`).
8. Creates the backup location (`NEWS_BACKUP_DIR` in `kiji.env`; if unset, `<NEWS_DATA_DIR>/backups`; a relative path is taken as under `NEWS_DATA_DIR`) with 0700 and kiji:kiji if it does not exist. The default location is inside `/var/lib/kiji`, which the kiji user can write to, so after verifying that no ancestor directory on the path is a non-root-owned symbolic link, it creates the directory with `mkdir -m 0700` (not following links) and changes the owner with `chown -h` (`install -d -o kiji` would hand the target of a symbolic link placed between the check and the creation over to kiji). If a dangling symbolic link has the same name, it does not create anything and warns. The owner and permissions of an existing directory are not changed.
9. If systemd is present, installs `kiji.service`, `kiji-backup.service`, and `kiji-backup.timer`, runs `enable` for `kiji` and the timer, runs `restart` for the timer and `kiji`, and waits up to 30 seconds for `/healthz` to respond. If it does not respond, it ends with exit code 1. If it responds, it runs `kiji-admin version` to show whether the running server is the version just installed (if not, it prints a warning but does not exit).
10. If there are 0 users, creates an administrator (`KIJI_ADMIN_USER`, default `admin`) with a temporary password and sets `deploy/profile.txt` as the interest profile.
11. If the `tailscale` command is present, runs `tailscale serve --bg --https=<port> <target>` (the forwarding target is, by default, just the port number). The port is `NEWS_TS_SERVE_PORT`, or 443 if unset (change it to 8443 or similar only when Tailscale Funnel uses port 443 for publishing). When `NEWS_PUBLIC_PORT` is set, it prints the public entrance's address and where the nginx examples are (install.sh does not configure nginx or Funnel).

### systemd unit (kiji.service)

| Item | Value |
|---|---|
| Run-as user and group | `kiji` / `kiji` |
| Working directory | `/opt/kiji/app` |
| Settings | `EnvironmentFile=/etc/kiji/kiji.env` |
| Start command | `/opt/kiji/venv/bin/python -m newsreader serve` |
| Restart | `Restart=on-failure`, `RestartSec=5` |
| Data | `StateDirectory=kiji` (`/var/lib/kiji`, 0750) |
| Protection | `UMask=0077`, `NoNewPrivileges`, `PrivateTmp`, `PrivateDevices`, `ProtectSystem=strict`, `ProtectHome`, `ProtectKernelTunables`, `ProtectKernelModules`, `ProtectControlGroups`, `RestrictSUIDSGID`, `LockPersonality` |
| Capabilities | `CAP_NET_BIND_SERVICE` only (to listen on ports below 1024) |

### Daily backup (kiji-backup.service and kiji-backup.timer)

| Item | Value |
|---|---|
| Start time | `kiji-backup.timer`: `OnCalendar=*-*-* 04:30:00` (server time), `RandomizedDelaySec=30min` (shifted by up to 30 minutes), `Persistent=true` (a run missed while the machine was off runs at the next boot) |
| Run | `Type=oneshot`, run-as user `kiji`, `/opt/kiji/venv/bin/python -m newsreader backup --scheduled` |
| Settings | `Environment=NEWS_DATA_DIR=/var/lib/kiji` (default) followed by `EnvironmentFile=/etc/kiji/kiji.env` (values in kiji.env take precedence) |
| File permissions and priority | `UMask=0077`, `Nice=10`, `IOSchedulingClass=idle` |
| Protection | `ProtectSystem=full` (so that it can write even if `NEWS_BACKUP_DIR` is outside `/var/lib/kiji`), `ProtectHome` (backups cannot be placed under `/home`), no network access, an empty `CapabilityBoundingSet=`, and otherwise the same as kiji.service |

### kiji-admin

`sudo kiji-admin <サブコマンド>` runs `python -m newsreader` with the production settings and run-as user (`<サブコマンド>` is the subcommand). It exits if not run as root. It does not source `/etc/kiji/kiji.env` in a root shell and does not place secrets such as API keys on the command line (`/proc/<pid>/cmdline`); instead, it changes to `/opt/kiji/app` and runs `setsid runuser -u kiji -- env KIJI_ENV_FILE=/etc/kiji/kiji.env KIJI_DEFAULT_DATA_DIR=/var/lib/kiji KIJI_CALLER_CWD=... HOME=/var/lib/kiji /opt/kiji/venv/bin/python -m newsreader "$@"`, where `config.py` running as the `kiji` user safely parses and loads `kiji.env`. Because `setsid` starts a new session, the kiji user's process does not have root's terminal as its controlling terminal (if it did, an attacker who took over the kiji user could get into that process and inject input into root's terminal with `ioctl(TIOCSTI)`). Standard input and output are passed through as they are, so confirmation questions and piped input still work. Since Ctrl-C on the terminal does not reach the new session, kiji-admin passes INT, TERM, and HUP it receives on to `runuser` as TERM, waits for it to finish, and exits with its exit code. So that a file passed to `restore`, `import-opml`, or `set-profile` as a relative path is looked up from the directory it was called from, it passes that directory in `KIJI_CALLER_CWD`.

## Configuration

Settings are read from environment variables by `config.load_settings()` (`settings` is created once when the module is loaded, so a restart is needed for changes to take effect). In production they are written in `/etc/kiji/kiji.env`. Both systemd's `EnvironmentFile` and bash (install.sh and `kiji-admin`) read this file, so write one `NAME=value` per line, put double quotes around a value that contains spaces, and use `#` comments only at the start of a line (systemd keeps a `#` in the middle of a line as part of the value). `tools/check_docs.py` checks that `kiji.env.example` and the examples in the documents follow this form.

- For booleans, `1`, `true`, `yes`, and `on` (case-insensitive) are true; anything else is false.
- If a non-numeric value is given for an integer variable, startup stops with a `ValueError`.

### Environment variables

| Name | Default (in code) | Meaning |
|---|---|---|
| `NEWS_DATA_DIR` | `./data` (made absolute relative to the working directory, and created if missing) | Where data is kept. The DB is `<NEWS_DATA_DIR>/news.db` |
| `NEWS_HOST` | `127.0.0.1` (same when empty) | Listen address for `serve` |
| `NEWS_PORT` | `8000` (same when empty) | Listen port for `serve`. Anything outside 1–65535 is an error at startup |
| `NEWS_FORWARDED_ALLOW_IPS` | `127.0.0.1` (same when empty) | Sources from which uvicorn trusts `X-Forwarded-*` (comma-separated, `*` means all) |
| `NEWS_ROOT_PATH` | Empty (placed at the root) | Subpath prefix (for example `/kiji`). Normalized to the form `/kiji`; it is an error if it contains `? # % \ 空白 " ' < >` (空白 = whitespace) or an empty, `.`, or `..` segment. A name that collides with the start of an app path (`a`, `api`, `static`, `settings`, and so on) is also an error |
| `NEWS_COOKIE_SECURE` | `false` | Adds Secure to the session cookie |
| `NEWS_SESSION_DAYS` | `30` | Number of days a session is valid |
| `NEWS_USER_AGENT` | `Mozilla/5.0 (compatible; kiji-news-reader/1.0; personal RSS reader)` | User-Agent for fetching feeds and full text |
| `NEWS_BACKGROUND_JOBS` | `true` | Starts the periodic job at startup (disabled in tests) |
| `NEWS_ALLOW_PRIVATE_FETCH` | `false` | Allows connections to internal addresses such as the server itself, the LAN, or Tailscale when fetching feeds and full text |
| `NEWS_FETCH_INTERVAL_MIN` | `30` | Feed fetch interval (minutes) |
| `NEWS_FETCH_CONCURRENCY` | `8` | Number of feeds fetched at the same time |
| `NEWS_RETENTION_DAYS` | `60` | Number of days articles are kept |
| `NEWS_PICK_WINDOW_HOURS` | `72` | Time window for recommendations and headline translation (hours) |
| `ANTHROPIC_API_KEY` | Empty | Claude API key. A server-wide key from earlier versions. **Not used.** If it is still set, it is moved to a user's account at the first start after updating (see "Per-user API keys") |
| `ANTHROPIC_AUTH_TOKEN` | Empty | A server-wide auth token from earlier versions. **Not used** (it is not an API key, so it cannot be moved to an account either). A warning is logged if it is still set |
| `NEWS_AI_ENABLED` | `true` | The administrator's switch for turning off, for the whole server, the features that use AI (AI scoring, rewriting the interest profile, translation with Claude, AI annotation of vulnerabilities, key points, AI for the unread digest, AI for page monitoring, web search). Even when it is `true`, only users with a usable API key can use AI (see "Per-user API keys") |
| `NEWS_AI_MODEL` | `claude-opus-5-5` | Claude API model (not used for the OpenAI-compatible backend, which uses `NEWS_OPENAI_COMPAT_MODEL` for every feature) |
| `NEWS_AI_PROVIDER` | Empty | The default service for AI features (`claude`, `openai_compat`) for users who have not chosen one. If empty, `claude`. If the user cannot use it, the one they can use is used. An invalid value logs a warning and is treated as empty |
| `NEWS_OPENAI_COMPAT_BASE_URL` | Empty | Endpoint of the OpenAI-compatible API (up to just before `/chat/completions`; for example `http://127.0.0.1:11434/v1`). http(s) only; if it contains a user name, password, query, fragment, or out-of-range port, a warning is logged and it is not used. A trailing `/` is removed |
| `NEWS_OPENAI_COMPAT_MODEL` | Empty | Model name for the OpenAI-compatible API. The OpenAI-compatible backend can be used only when both the endpoint and the model are set |
| `NEWS_OPENAI_COMPAT_API_KEY` | Empty | Key for the OpenAI-compatible API. A server-wide key from earlier versions. **Not used.** If it is still set, it is moved to a user's account at the first start after updating (see "Per-user API keys") |
| `NEWS_OPENAI_COMPAT_KEY_REQUIRED` | `true` if the endpoint is on the internet, `false` if it is local | Whether each user needs their own API key to use the OpenAI-compatible API. If `false`, users who have not registered a key also use this endpoint, without `Authorization`. Local means an IP address that is not on the internet (loopback, LAN, Tailscale, and so on), a name without a dot such as `localhost`, or a name ending in `.localhost`, `.local`, `.lan`, `.internal`, `.home.arpa`, or `.ts.net` (names are not resolved) |
| `NEWS_OPENAI_COMPAT_TIMEOUT` | `300` (seconds, decimals allowed, less than 1 becomes 1) | Time limit for one whole call (including resending after switching the structured-output mode; connecting is at most 15 seconds). After a timeout or connection failure, that endpoint is not called for `min(600, max(60, this value))` seconds |
| `NEWS_OPENAI_COMPAT_JSON` | `schema` | Structured-output mode (`schema`, `json_object`, `prompt`). An invalid value uses the default |
| `NEWS_OPENAI_COMPAT_REASONING` | Empty | Whether to send `reasoning_effort` (empty or `off`: not sent; `auto`: the effort of each feature; `none`, `minimal`, `low`, `medium`, `high`: fixed) |
| `NEWS_OPENAI_COMPAT_MAX_TOKENS` | `0` | Output limit. 0 means it is not sent (the server default is used) |
| `NEWS_OPENAI_COMPAT_MAX_TOKENS_PARAM` | `max_tokens` | Parameter name used to send the output limit (`max_tokens`, `max_completion_tokens`). An invalid value logs a warning and uses the default |
| `NEWS_OPENAI_COMPAT_PRICE_IN` / `NEWS_OPENAI_COMPAT_PRICE_OUT` | Empty | Input and output prices of the OpenAI-compatible backend (USD per 1M tokens), used for the estimated cost on the admin screen. If empty, the cost is shown as "—" |
| `NEWS_AI_BATCH_SIZE` | `40` | Number of articles sent at once for AI scoring |
| `NEWS_AI_MAX_PER_RUN` | `400` | Limit for AI scoring per run, per user |
| `NEWS_AI_DAILY_LIMIT` | `1500` | Limit for AI scoring per user per 24 hours |
| `NEWS_TRANSLATE_DAILY_LIMIT` | `100` | Limit for body translation per user per 24 hours (showing a stored translation is not counted) |
| `NEWS_TITLE_TRANSLATE_DAILY_LIMIT` | `2000` | Limit for headline translation per user (per user's API key) per 24 hours |
| `NEWS_TRANSLATE_PROVIDER` | Empty | Default translation service until the user chooses one on screen (`claude`, `deepl`, `google`, `openai`, `gemini`, `openai_compat`). Converted to lowercase |
| `DEEPL_API_KEY` | Empty | DeepL API key. A server-wide key from earlier versions. **Not used.** If it is still set, it is moved to a user's account at the first start after updating (see "Per-user API keys") |
| `GOOGLE_TRANSLATE_API_KEY` | Empty | Google Cloud Translation (v2) API key. A server-wide key from earlier versions. **Not used.** If it is still set, it is moved to a user's account at the first start after updating (see "Per-user API keys") |
| `OPENAI_API_KEY` | Empty | OpenAI API key. A server-wide key from earlier versions. **Not used.** If it is still set, it is moved to a user's account at the first start after updating (see "Per-user API keys") |
| `NEWS_OPENAI_MODEL` | `gpt-6.2-sol` | OpenAI model |
| `GEMINI_API_KEY` | Empty | Gemini API key. A server-wide key from earlier versions. **Not used.** If it is still set, it is moved to a user's account at the first start after updating (see "Per-user API keys") |
| `NEWS_GEMINI_MODEL` | `gemini-3.8-flash` | Gemini model |
| `NEWS_VULN_AI_DAILY_LIMIT` | `300` | Limit for AI annotation of vulnerabilities per user (per user's API key) per 24 hours (0 means AI is not used) |
| `NEWS_VULN_DIGEST_DAYS` | `7` | Default display period of the vulnerability digest (days) |
| `NEWS_WEB_SEARCH_DAILY_LIMIT` | `10` | Limit on the number of web searches per user per 24 hours (server side; 0 means the feature is not used) |
| `NEWS_WEB_SEARCH_PER_RUN` | `3` (less than 1 becomes 1) | Limit on the number of searches in one run |
| `NEWS_WEB_SEARCH_INTERVAL_HOURS` | `6` (decimals allowed) | Interval before searching again automatically (hours) |
| `NEWS_WEB_SEARCH_PICKS` | `6` (less than 1 becomes 1) | Limit on the number of articles saved in one run |
| `NEWS_WEB_SEARCH_MODEL` | Empty (if empty, the value of `NEWS_AI_MODEL`) | Model used for web search |
| `NEWS_SUMMARY_DAILY_LIMIT` | `100` (negative values become 0) | Limit on creating new key points (AI) per user per 24 hours (showing saved key points is not counted; 0 means the feature is not used) |
| `NEWS_SUMMARY_MODEL` | Empty (if empty, the value of `NEWS_AI_MODEL`) | Model used for key points (AI) (with Claude) |
| `NEWS_DIGEST_DAILY_LIMIT` | `5` (negative values become 0) | Limit on unread digests summarized with AI, per user per 24 hours (0 means AI is not used; digests without AI can still be made) |
| `NEWS_DIGEST_MAX_ARTICLES` | `300` (10 to 1000) | Limit on the number of articles in one unread digest |
| `NEWS_DIGEST_MODEL` | Empty (if empty, the value of `NEWS_AI_MODEL`) | Model used for the unread digest (with Claude) |
| `NEWS_PAGE_AI_DAILY_LIMIT` | `20` (negative values become 0) | Overall limit per 24 hours on having AI build the rule for page monitoring (subscribing and automatic rebuilds combined; 0 means AI is not used) |
| `NEWS_SECRET_KEY` | Empty | If set, the two-factor authentication secrets (including pending ones) are encrypted inside the DB. If empty, they are stored as plain Base32. It is also used to encrypt users' API keys (if empty, the key file `ai-keys.secret` is used). Changing or removing it after it is set makes TOTP codes impossible to verify (see "Two-factor authentication"), and API keys registered until then have to be registered again. It is read from the environment by `twofa.py` when used, not through `config.Settings` |
| `NEWS_PASSKEY_ORIGIN` | Empty | The address (origin) opened in the browser when passkeys are used, for example `https://kiji.example.ts.net`. Several can be given, separated by commas. Only https with a host name (http only for localhost; no IP addresses or paths). If empty or invalid, passkeys are not used (a warning is logged if invalid) |
| `NEWS_PASSKEY_RP_ID` | Empty (if empty, the host name of the first `NEWS_PASSKEY_ORIGIN`) | The domain passkeys are bound to (RP ID). It must be the same as each origin's host name or a parent domain of it |
| `NEWS_MCP_ENABLED` | `true` | Turns use from AI apps (MCP) on or off. With `false`, `/mcp` returns 404 and tokens cannot be issued (they can still be revoked) |
| `NEWS_MCP_PUBLIC_URL` | Empty | The entrance published on the internet (`https://host` or `https://host/path`, for example `https://mcp.example.com/kiji`; no port number, because claude.ai connects only to port 443; no query, `.`, `..`, empty segments, or non-ASCII characters). The URL entered in claude.ai is this plus `/mcp`. If empty or invalid, OAuth connections are disabled (a warning is logged if invalid). `NEWS_BASE_URL` is also required |
| `NEWS_PUBLIC_PORT` | Empty (not used) | Port on 127.0.0.1 for the public entrance (only the paths /mcp and OAuth need). The same value as `NEWS_PORT` is an error at startup |
| `NEWS_OAUTH_CLIENTS` | The Client ID Metadata Document URLs of claude.ai and Claude Code | OAuth clients allowed to connect (https URLs separated by spaces or commas). Other client_ids are refused without being fetched |
| `NEWS_THUMB_CACHE_MB` | `1000` (values under 50 become 50) | Upper limit (MB) on the total size of the thumbnail store (`<data directory>/thumbs`). Anything over it is deleted oldest first, and those articles fetch their thumbnails again the next time they appear in a list |
| `NEWS_PUBLIC_ALLOW_IPS` | Empty (no restriction) | Sources allowed to reach the public entrance (IP addresses or CIDRs separated by spaces or commas, for example `160.79.104.0/21 153.61.208.0/20`). The source is the rightmost `X-Forwarded-For` value; a missing, unreadable, or out-of-range source gets 403. An invalid value stops startup |
| `NEWS_TS_SERVE_PORT` | 443 | Tailscale Serve port install.sh uses for the screens (not read by the app). Change it only when Tailscale Funnel uses port 443 for publishing |
| `NEWS_BACKUP_DIR` | Empty (if empty, `<NEWS_DATA_DIR>/backups`) | Where backups are kept. A relative path is taken as under `NEWS_DATA_DIR` |
| `NEWS_BACKUP_KEEP` | `7` (same when empty; negative values become 0) | Number of backup generations kept, newest first. 0 turns off the daily automatic backup and old backups are not deleted (a manual `backup` still works) |
| `NEWS_VULN_NOTIFY_DAILY_LIMIT` | `20` (negative values become 0) | Maximum number of topics notified per user per 24 hours by the notifications for noteworthy vulnerabilities (0 turns the feature off, and the field is not shown on the settings screen) |
| `NEWS_BASE_URL` | Empty | The address users open in the browser (for example `https://kiji.example.ts.net`; include the prefix if the app is placed under a subpath). Used for the link added to notifications (`<NEWS_BASE_URL>/vuln`). If its form is invalid, such as not being http(s) or containing a query or credentials, a warning is shown and it is not used |
| `NEWS_KEV_URL` | `https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json` | Where the CISA KEV catalog (JSON) is fetched from. If empty, it is not fetched |

Variables read only by `deploy/install.sh` are `KIJI_PYTHON` (the Python to use), `KIJI_ADMIN_USER` (user name of the first administrator, default `admin`), and `KIJI_ADMIN_NAME` (its display name).

### Differences between kiji.env.example and the code defaults

| Name | kiji.env.example | Default in code |
|---|---|---|
| `NEWS_DATA_DIR` | `/var/lib/kiji` | `./data` |
| `NEWS_COOKIE_SECURE` | `true` (assumes running behind HTTPS Tailscale Serve) | `false` |

The other variables are commented out in kiji.env.example, and the values written there are the same as the code defaults (`NEWS_OPENAI_COMPAT_BASE_URL` shows the Ollama example `http://127.0.0.1:11434/v1`, but it is commented out, so the default is empty). `NEWS_AI_ENABLED`, `NEWS_AI_BATCH_SIZE`, `NEWS_AI_MAX_PER_RUN`, `NEWS_BACKGROUND_JOBS`, `NEWS_FETCH_CONCURRENCY`, `NEWS_SESSION_DAYS`, `NEWS_USER_AGENT`, and the server-wide API keys from earlier versions (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `NEWS_OPENAI_COMPAT_API_KEY`, `DEEPL_API_KEY`, `GOOGLE_TRANSLATE_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`) are not listed in kiji.env.example.

## Data model

### Connections and migration

- The DB is a single file, `<NEWS_DATA_DIR>/news.db`. `Database` keeps one connection per thread and sets `journal_mode = WAL`, `foreign_keys = ON`, and `busy_timeout = 30000` on each connection. Leaving a `connect()` block commits; an exception rolls back.
- At startup (when `Database()` is created), it runs `SCHEMA` with `CREATE TABLE IF NOT EXISTS`, then runs `_migrate()`.
- `Database.analyze()` collects the statistics used to plan queries with `ANALYZE` (`analysis_limit = 400`). It runs at startup and at the end of the periodic job, when there are 1,000 articles or more and a day has passed since the last time. Without statistics, SQLite picks roundabout ways to read as articles increase, and the top page, vulnerability digest, and search become slow.
- Writes for reactions such as marking as read, thumbnail results, and the full text run in threads, so that waiting for another writer does not stop responses to other requests.
- `_migrate()` looks at `_ADDED_COLUMNS` (a list of table, column, and definition) and adds any column missing from `PRAGMA table_info` with `ALTER TABLE ... ADD COLUMN`. Indexes that use columns or tables added later (`idx_articles_vuln`, `idx_user_articles_later`, `idx_articles_cluster`, `idx_ai_usage_at`, `idx_summary_log`, `idx_user_articles_opened`, `idx_user_articles_article`, and the partial index `idx_articles_owner`) are also created here. If `app_settings` has no `open_tracking_since` (the time when recording of original articles opened from lists started), the current time is stored (this becomes the time of the first start after upgrading to 0.1.23). It also fills in the migration time for older stars whose `starred_at` is empty, and calls `search.setup()` (the full-text search index and its triggers) and `mute.setup()` (the trigger and index for mute matching), and `later_add.migrate()` moves articles added by URL in earlier versions to per-user rows (once only; the done flag is `later_add_owner_v1` in `app_settings`). When `users.translate_provider` is added, the translation service the administrator had chosen for everyone in earlier versions is copied to every user as their choice.
- When adding a column, write it in both the `CREATE TABLE` in `SCHEMA` and `_ADDED_COLUMNS`. There is no mechanism for dropping columns or changing types.
- Times are stored as `now_iso()` strings (UTC, to the second, ISO 8601) and compared as strings.

### Tables

| Table | Main columns | Purpose |
|---|---|---|
| `users` | `username` (unique), `display_name`, `password_hash`, `is_admin`, `is_active`, `must_change_password`, `interest_profile`, `profile_updated_at`, `mark_read_on_scroll`, `translate_titles`, `translate_body_auto`, `vuln_digest`, `web_search`, `web_search_daily`, `mute_words`, `summary_auto`, `cluster_news`, `list_order`, `watch_words`, `pref_font`, `pref_line_height`, `pref_width`, `pref_theme`, `share_mastodon`, `totp_enabled`, `totp_secret`, `totp_last_step`, `totp_enabled_at`, `totp_pending_secret`, `totp_pending_at`, `totp_pending_session`, `failed_logins`, `failed_login_at`, `login_notice`, `notify_service`, `notify_url`, `notify_token`, `notify_level`, `notify_since`, `notify_last_at`, `notify_last_error`, `show_thumbs`, `ai_provider`, `translate_provider` | Users and personal settings. If `web_search_daily` is NULL, the server default is used. `mute_words` holds the words to hide and `watch_words` the watch words (both one per line). `pref_*` are the display settings. `totp_*` are for two-factor authentication (`totp_pending_session` is the SHA-256 of the token of the session that started setup). `failed_logins` and the following columns are for the failure notice shown once after login. `notify_*` are for notifications for noteworthy vulnerabilities (`notify_url` and `notify_token` are secret values). `show_thumbs` says whether lists show thumbnails (default 1). `ai_provider` is the service for AI features and `translate_provider` the translation service (empty means automatic for both) |
| `sessions` | `token` (SHA-256 of the token), `user_id`, `csrf`, `created_at`, `expires_at` | Login sessions and the per-session CSRF token |
| `login_failures` | `username`, `count`, `last_at`, `locked_until`, `lock_level` | Number of login failures and the lock (`lock_level` is the number of consecutive locks; the lock time doubles each time) |
| `login_challenges` | `token` (SHA-256 of the token), `user_id`, `csrf`, `next`, `attempts`, `created_at`, `expires_at` | Pending second login step (5 minutes, one per user) |
| `user_ai_keys` | `user_id`, `service` (primary key together; `claude`, `openai_compat`, `deepl`, `google`, `openai`, `gemini`), `sealed` (the encrypted key), `created_at`, `updated_at`, `last_error`, `last_error_at` (the explanation when the service did not accept the key; back to NULL when it works) | Each user's API keys (deleted with the user; see "Per-user API keys") |
| `passkeys` | `user_id`, `credential_id` (base64url, unique), `public_key` (COSE), `sign_count`, `rp_id`, `name`, `transports`, `aaguid`, `multi_device`, `backed_up`, `created_at`, `last_used_at` | Registered passkeys (public keys only; deleted with the user) |
| `passkey_challenges` | `token` (SHA-256 made from the session and the user), `purpose` (`register`), `user_id`, `challenge`, `next` (unused), `name`, `created_at`, `expires_at` | Challenges for registering passkeys (5 minutes, single use, one per session) |
| `passkey_used_challenges` | `digest` (SHA-256 of the challenge), `expires_at` | Login challenges that passed verification (to refuse the same response a second time) |
| `mcp_tokens` | `user_id`, `name`, `token_hash` (SHA-256 of the token, unique), `hint` (last 4 characters), `can_write`, `created_at`, `expires_at` (NULL means no expiry), `last_used_at` | MCP access tokens (deleted with the user) |
| `oauth_grants` | `user_id`, `client_id`, `client_host`, `client_name`, `redirect_uri`, `can_write`, `refresh_hash` (SHA-256 of the current refresh token, unique), `prev_refresh_hash` and `rotated_at` (the previous one, to detect reuse), `refresh_expires_at`, `created_at`, `last_used_at` | Connections approved with OAuth (deleted with the user) |
| `oauth_codes` | `code_hash` (primary key), `user_id`, `client_id`, `client_host`, `client_name`, `redirect_uri`, `code_challenge`, `can_write`, `created_at`, `expires_at`, `used_at`, `grant_id` | Authorization codes (5 minutes, single use; a second use revokes the connection made from it) |
| `oauth_access` | `grant_id` (deleted with the connection), `token_hash` (unique), `can_write`, `expires_at` | OAuth access tokens (1 hour) |
| `totp_recovery_codes` | `user_id`, `code_hash` (unique as a pair), `created_at`, `used_at` | Recovery codes (only a SHA-256 mixed with the user ID is stored; each can be used once) |
| `feeds` | `url` (unique, normalized), `title`, `site_url`, `etag`, `last_modified`, `status`, `last_error`, `error_count`, `last_fetched_at`, `last_success_at`, `last_entry_at`, `next_fetch_at`, `kind` | Feeds (shared among users). `status` is `new`, `ok`, `error`, `dead`, or `disabled`. `kind` is `feed` (RSS, Atom, and so on) or `page` (page monitoring) |
| `page_rules` | `feed_id` (primary key), `rule` (JSON), `source` (`heuristic`, `ai`), `version`, `created_at`, `last_ok_at`, `last_item_count`, `last_links`, `fail_count`, `ai_attempt_at`, `ai_attempts_day`, `note`, `changed_at`, `prev_rule`, `prev_source`, `tentative_since` | The rule for page monitoring (one row per feed). `last_links` holds the keys of the articles the current rule last read (up to 200), `note` the latest change shown to users, and `prev_*` and `tentative_since` the previous rule while the rule is tentative |
| `page_ai_log` | `feed_id`, `user_id`, `at`, `refunded` | Record of AI use for page monitoring (used for the overall, per-feed, and per-user limits). `refunded = 1` marks a slot returned because the AI timed out before answering; it does not count toward the overall and per-user limits but still counts for the per-feed interval |
| `subscriptions` | `user_id`, `feed_id` (unique as a pair), `folder`, `title`, `created_at`, `keep_until` | Per-user subscriptions. Holds the folder and display name. `keep_until` is the end of the period after "Keep" is chosen in "Cleanup suggestions" |
| `articles` | `url_key` (unique), `url_base`, `url`, `title`, `author`, `published_at`, `fetched_at`, `summary_html`, `text_snippet`, `image_url`, `full_html`, `full_status`, `is_ad`, `ad_reason`, `lang`, `title_ja`, `title_ja_at`, `trans_html`, `trans_hash`, `trans_at`, `trans_provider`, `vuln`, `vuln_ver`, `vuln_ai`, `vuln_ai_at`, `norm_text`, `ai_summary`, `ai_summary_hash`, `ai_summary_at`, `cluster_id`, `cluster_ver`, `owner_id`, `thumb_state`, `thumb_key`, `thumb_at`, `title_ja_by`, `vuln_ai_by` | Articles (shared among users). `title_ja_by` and `vuln_ai_by` are the users whose API key was used for the headline translation and the vulnerability annotation (used to count the 24-hour limits; not shown on screen). The results of full-text extraction, translation, and vulnerability classification, the normalized text for mute matching, the key points (AI), and the same-news group are also kept per article. `owner_id` marks a row that belongs only to the user who added it by URL (its `url_key` starts with `u<user ID>:`); it is NULL for feed articles. For feed articles, `url_key` is `f<ID of the feed that delivered it first>:` + the URL key (for articles imported up to 0.1.25, the URL key itself), and `url_base` is the URL key (`urls.article_key()`; an indexed column for finding articles with the same URL; NULL for articles added by a user). `thumb_*` are for list thumbnails (see "Thumbnails in article lists") |
| `article_feeds` | `article_id`, `feed_id`, `guid` | Mapping between articles and feeds. `(feed_id, guid)` is unique |
| `purged_entries` | `feed_id`, `guid` (together the primary key), `entry_date` (the time written in the feed), `last_seen_at` | Records of articles deleted after the retention period, used so that articles the feed still lists are not imported again as new |
| `user_articles` | `user_id`, `article_id` (primary key), `ai_score`, `ai_reason`, `ai_scored_at`, `local_score`, `local_reason`, `score`, `read_at`, `opened_at`, `orig_opened_at`, `starred`, `starred_at`, `later_done_at`, `url_added_at`, `feedback`, `hidden` | Per-user article state and recommendation scores. `starred` means "Read later"; `feedback` is 1, 0, or -1. `local_reason` is the reason from local scoring, `opened_at` the last time the article screen was opened, `orig_opened_at` the first time the original article was opened with "Open the original article" in a list (does not mark it as read), and `url_added_at` the time it was added by URL (effective only when `articles.owner_id` is the same user) |
| `read_batches` | `user_id`, `created_at`, `article_ids` (JSON), `undone_at` | Record of articles marked as read by "Mark all as read" (for undo; 20 per user, 7 days) |
| `watch_hits` | `user_id`, `article_id` (primary key) | Articles that contain one of the user's watch words |
| `later_add_log` | `user_id`, `at` | Record of fetching pages added by URL (used for the hourly limit) |
| `share_destinations` | `user_id`, `name`, `kind` (`discord`, `slack`), `webhook_url` (unique per user), `created_at`, `last_used_at`, `last_status` | Incoming Webhook share destinations |
| `share_log` | `user_id`, `destination_id`, `article_id`, `at` | Record of sends to webhooks (used for the hourly limit) |
| `translation_log` | `user_id`, `article_id`, `at` | Record of body translations (used for the per-user limit) |
| `app_settings` | `key`, `value` | Server-wide settings, state, and migration flags: `ai_keys_imported` (when the server-wide API keys of earlier versions were moved to a user's account), `translate_provider` (the translation service the administrator chose in earlier versions; no longer used), `search_index_ver`, `later_add_owner_v1`, `open_tracking_since` (the time when recording of original articles opened from lists started), `kev_tried_at`, `kev_fetched_at`, `kev_last_ok` (the last time the KEV catalog was requested, the last time it was fetched, and whether that succeeded), and `analyzed_at` (the last time query statistics were collected) |
| `web_search_runs` | `user_id`, `started_at`, `finished_at`, `status`, `max_uses`, `searches`, `found`, `error` | Record of web search runs. `status` is `running`, `ok`, or `error` |
| `web_picks` | `user_id`, `run_id`, `url`, `url_key` (unique per user), `title`, `title_ja`, `source`, `summary`, `reason`, `page_age`, `found_at`, `opened_at`, `dismissed_at` | Articles found by web search (per user, separate from `articles`) |
| `job_log` | `kind`, `started_at`, `finished_at`, `detail` (JSON) | Record of periodic job and backup runs. `kind` is `cycle` (update processing) or `backup` |
| `search_pending` | `article_id` (primary key) | Articles not yet reflected in the full-text search index |
| `article_fts` | `title`, `body` (the rowid is the article ID) | Full-text search index (an FTS5 virtual table, `tokenize = 'trigram'`). Holds the normalized text of the headline (original and translation) and the body |
| `mute_hits` | `user_id`, `article_id` (primary key) | Articles that contain one of the user's mute words |
| `ai_usage` | `at`, `feature`, `service`, `model`, `user_id`, `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `cache_write_1h_tokens`, `web_searches`, `chars` | Usage of each external AI or translation API call. Items not known from the response are NULL. `user_id` is the user whose API key was used (NULL for records not tied to a user, such as headline translation in earlier versions) |
| `summary_log` | `user_id`, `article_id`, `at` | Record of key points (AI) created (used for the per-user limit) |
| `digests` | `user_id`, `created_at`, `finished_at`, `status` (running / ok / error), `folder` (NULL means all), `hours`, `use_ai`, `charged`, `upto`, `total_unread`, `article_count`, `progress_done`, `progress_total`, `ai_failed`, `ai_responses`, `sections` (JSON) | Unread digests. `sections` stores only article IDs and the text written by AI |
| `vuln_notified` | `user_id`, `key` (primary key as a pair), `at` | Record of noteworthy vulnerabilities notified. `key` is a CVE number, `a:<article id>`, `p:<product name>`, or `t:<representative article id>` (one per topic; counted for the 24-hour limit) |
| `kev` | `cve` (primary key, upper case), `vendor`, `product`, `name`, `date_added` | The CISA KEV catalog (replaced on each fetch) |

Deleting from `users` also deletes the related rows (including the article rows that user added by URL) through the foreign keys' `ON DELETE CASCADE` (`ai_usage` and `page_ai_log` rows are kept with `ON DELETE SET NULL`). However, there is no feature for deleting users (only disabling them). `translation_log.article_id` and `summary_log.article_id` have no foreign key.

The triggers are as follows. They are written in SQL only, so they keep working if you go back to an older version of the code.

- `article_fts_ins`, `article_fts_upd`: when an article is added, or its headline, headline translation, opening text, body, fetched full text, or translated body is updated, the article is queued in `search_pending`.
- `article_fts_del`: when an article is deleted, it is removed from the index and from `search_pending`.
- `article_norm_upd`: when the headline, headline translation, or opening text is updated, `norm_text` is set back to NULL (so that mute matching is done again).

If SQLite does not support the FTS5 trigram tokenizer, `article_fts` and its triggers are not created, and search falls back to a simple search (see "Article search").

## Processing flow

### Background job

- If `NEWS_BACKGROUND_JOBS` is true, `jobs.scheduler()` starts when the app starts (lifespan). It waits 5 seconds, then repeats `run_cycle()`, waiting `max(60, NEWS_FETCH_INTERVAL_MIN × 60 ÷ 3)` seconds in between (600 seconds by default). The fetch time of each feed is managed per feed.
- `run_cycle()` uses an `asyncio.Lock` so that only one runs at a time. The order is:
  1. `fetcher.fetch_due_feeds()` (fetching feeds; page-monitoring feeds go to `pagefeed.fetch_page_feed()`)
  2. `translate.translate_titles_all()` (translating headlines, with each user's own API key)
  3. `vuln.ensure_classified()` (identifying vulnerabilities)
  4. `vuln.ai_annotate_all()` (AI annotation of vulnerabilities, with each user's own API key)
  5. `kev.refresh()` (fetching the CISA KEV catalog, once a day) and `notify.run()` (notifications for noteworthy vulnerabilities)
  6. `cluster.assign()` (deciding same-news groups)
  7. `recommend.rescore_all()` (recalculating recommendations for everyone; AI scoring uses each user's own API key)
  8. `fetcher.purge_old()` and `websearch.purge()` (deleting old data)
  9. `search.refresh()` (reflecting changes in the full-text search index) and `mute.refresh()` (mute matching)
  10. `usage.purge()`, `summarize.purge_log()`, `history.purge()`, `auth.purge_expired()`, `translate.purge_log()`, `notify.purge()`, `mcptoken.purge()`, and `oauth.purge()` (deleting old usage records, old key-point records, old "Mark all as read" records, expired sessions and pending login challenges, old login-failure records, old body-translation records, old notification records, MCP tokens 30 days past their expiry, and expired OAuth authorization codes, access tokens, and connections)
- If translation, AI annotation of vulnerabilities, fetching KEV, notifications, same-news grouping, or the index and mute updates fail, the error is logged and the run continues.
- The result is recorded in `job_log` as JSON with `kind = 'cycle'`, and update-processing records older than about the latest 500 are deleted (backup records are not deleted here).
- Backups are not part of the periodic job; the systemd timer `kiji-backup.timer` runs them in a separate process (see "Backup and restore").
- Besides the periodic job, `run_cycle()` is also called by "Update all feeds now (今すぐ全フィードを更新)" on the admin screen (`force`), by adding a feed or subscribing with page monitoring (that feed only), by OPML import, and by `python -m newsreader fetch`. A start from the screen does not begin if a run is in progress.
- At startup, `websearch.interrupt_all()` marks web search records left in the running state from the previous run as failed.

### Fetching feeds

- Targets: feeds whose `status` is not `disabled`, that have subscribers, and whose `next_fetch_at` is empty or past. With `force`, the time is ignored; if `feed_ids` is given, only those feeds.
- Feeds are fetched in parallel, `NEWS_FETCH_CONCURRENCY` at a time. The httpx client is built with `netguard.client()`: a 20-second timeout (10 seconds to connect), following redirects, `NEWS_USER_AGENT`, and SSRF protection (the check of the destination at connect time, and the hooks that check every request and the peer on response). An httpx timeout applies to each read, so the whole fetch of one feed (from connecting until the body has been read) is also limited to 60 seconds (`fetcher.FEED_TIMEOUT`); when exceeded, it is recorded like any other failure as "fetch error: took too long (取得エラー: 時間がかかりすぎました)" (the next attempt is delayed, and the other feeds are still fetched). The feed title (`feeds.title`) is the feed's own `<title>` (up to 200 characters); if there is none, the previous value is kept. Only an http(s) link is stored as the site URL. Feeds with `kind = 'page'` are handed to `pagefeed.fetch_page_feed()` with the same client (see "Page monitoring"). If `ETag` or `Last-Modified` is available, a conditional GET is used.
- Handling of responses:

| Response | Handling |
|---|---|
| 304 | Success (not modified) |
| 404 | Failure |
| 410 | Failure, and immediately `dead` |
| Any other 400 or above | Failure |
| Body over 10MB (after decompression) | Failure |
| Cannot be parsed and has no articles | Failure |
| Connection to an internal address | Failure ("Connections to internal network addresses are not allowed (内部ネットワークのアドレスへの接続は許可されていません)") |

- On success: `status = ok`, `error_count = 0`, and the next fetch is `NEWS_FETCH_INTERVAL_MIN` minutes later. On a permanent redirect (301, 308), the feed URL is rewritten unless it would collide with another feed. The feed title and site URL are also updated.
- On failure: `error_count` is increased by 1, and the interval until the next fetch is extended to `NEWS_FETCH_INTERVAL_MIN 分 × 2^min(回数, 10)` (that is, `NEWS_FETCH_INTERVAL_MIN` minutes × 2^min(failure count, 10)), with a maximum of 24 hours. After 10 consecutive failures, or on 410, it becomes `status = dead`. Feeds in `dead` are not removed from the fetch targets, so they are retried at most every 24 hours. Only feeds stopped on the admin screen become `disabled` and are not fetched (resuming sets them to `new` and clears the count and the next fetch time).
- Storing articles (`store_entries()`):
  - At most 100 per run. Articles whose link is not http(s) are not imported.
  - `guid` is the entry's id, otherwise the link, otherwise the SHA-1 of the title (up to 500 characters). A `guid` that already exists for the same feed is skipped.
  - The publication time uses published → updated → fetch time, in that order; a future time more than 1 hour ahead is replaced with the fetch time. Articles older than the retention period are not imported. Articles deleted after the retention period (`purged_entries`) are not imported again while the feed still lists them: an article without a time, or with a future time, gets the current time on every fetch, so its age cannot be told from the time alone. If the time written in the feed has changed, it is imported as a republished article.
  - The duplicate-detection key `urls.article_key()` ignores differences in the scheme, `www.`, a trailing `/`, and tracking parameters (`utm_*`, `fbclid`, and so on), and sorts the query. Within one feed, articles with the same key are one row (a changed guid or content does not add rows). When another feed has already delivered an article with the same key, that row is shared (only the mapping is added to `article_feeds`) only if the URL, headline, author, publication time, summary, image, and ad decision are all the same; if any differs, a separate row is made (`url_key` = `f<feed ID>:` + key, `url_base` = key). Sharing on the key alone would let a feed that claims a URL see another feed's article content (the headline and summary, and the translation and key points made from them), or register fake content first and show it to subscribers of the real feed. Article rows added by a user by URL (with `owner_id`) and rows not linked to any feed are never used for sharing. Rows shared up to 0.1.25 stay as they are (they disappear after the retention period). Links without a host name are not imported.
  - The display URL has tracking parameters removed by `clean_article_url()`.
  - For the body, the longer of `content` and `summary` is cleaned with `clean_html()` and stored in `summary_html`, and a 300-character `text_snippet` is made from it. How the image is chosen is described in "Thumbnails in article lists".
  - `store_entries()` finishes cleaning the HTML of articles it does not have yet, and then writes them together. Cleaning can take several seconds for a large feed, and doing it while holding the write lock would keep other users' read marks and logins waiting.

### Ad detection and HTML cleaning

- `adfilter.detect_ad()` returns a reason string and sets the article to `is_ad = 1` if any of the following matches:
  - An ad marker in the headline (at the start or in brackets: "PR", "広告" (advertisement), "Sponsored", "タイアップ" (tie-up), and so on, or `Sponsored by`)
  - An ad category name (`pr`, `ad`, `広告`, `sponsored`, `advertorial`, and so on)
  - A link pointing to an ad-serving or affiliate host (`AD_HOSTS`)
- Ad articles are excluded from lists (except `view=ads`), recommendations, headline translation, and AI annotation of vulnerabilities.
- The steps of `adfilter.clean_html()`:
  1. Parse as a fragment with lxml and make links absolute URLs.
  2. Remove tags such as `script`, `style`, `iframe`, `form`, `svg`, `aside`, `nav`, and `footer`, and elements whose class or id matches ads, share buttons, related articles, and so on.
  3. Move lazy-loading attributes such as `data-src` to `src`, and remove 1px and 0px images and images from tracking or ad hosts. Ad links that contain an ad image or have no text are removed entirely; for text links (including ones whose only image is a tracking pixel), only the link is stripped and the text is kept.
  4. With nh3, keep only allowed tags and attributes (`ALLOWED_TAGS`, `ALLOWED_ATTRS`), allow only http and https URLs, add `rel="noopener noreferrer nofollow"` and `target="_blank"` to links, and add `loading="lazy"` and `referrerpolicy="no-referrer"` to images.
  5. Remove empty `p`, `div`, and `span` elements.

### Full-text extraction

- "Fetch full text (本文を取得)" on the article screen (`POST /api/articles/{id}/full`) calls `extract.fetch_full_text()`. If the feed body is shorter than 600 characters and the full text has not yet been fetched or failed, JS calls it automatically when the article screen is opened.
- If it has already been fetched (`full_status = ok`), the stored full text is returned. Otherwise, it fetches the page after the SSRF check (`netguard.client()`; 20-second timeout, redirect targets are also checked, at most 45 seconds for the whole fetch) and truncates anything over 5MB.
- trafilatura extracts the body as HTML (including images, links, and tables, excluding comments, favoring precision), which is cleaned with `clean_html()` and stored in `full_html`. Extraction and cleaning are heavy, so they run in dedicated threads (up to 2 at a time; `extract.EXTRACT_WORKERS`), which keeps the event loop unblocked and does not use up the threads of other work. On failure (including a timeout or an exception during extraction), `full_status = failed` is set. A failed article can be retried with the button once 10 minutes (`extract.RETRY_FAILED_SECONDS`) have passed since the failure (until then the failure is returned without fetching, so that repeated requests for the same article cannot make the server fetch an external page again and again). A request that arrives while the same article is being fetched does not fetch again; it waits for that result and uses it.

### Local recommendation scoring

- Candidates: articles from subscribed feeds published within `NEWS_PICK_WINDOW_HOURS` that are not ads. For users who use the "Vulnerability digest (脆弱性まとめ)" (`vuln_digest = 1`), vulnerability articles are not candidates. A `user_articles` row is created for each candidate.
- If the interest profile is empty, text built from the subscription folders and feed names is used (`profile_from_subscriptions()`).
- Features: text is normalized with NFKC and lowercased; features are alphanumeric words and 2-character pieces (bigrams) of runs of kana and kanji. An article is built from "the headline twice + the Japanese translation of the headline twice + the opening text", and IDF is computed from the set of candidates (TF-IDF).
- Preference vectors: built from the interest profile (weight 3.0) and reactions in the last 90 days.

| Reaction | Like | Dislike |
|---|---|---|
| Read later | 2.0 | |
| Interested (興味あり) | 1.5 | |
| Read (既読) | 0.4 | |
| Not interested (興味なし) | | 1.5 |
| Hidden (非表示) (when not marked Interested) | | 0.5 |

- Score: `好みとのコサイン類似度 − 0.6 × 嫌いとのコサイン類似度` (cosine similarity to likes − 0.6 × cosine similarity to dislikes) is turned into a rank within the candidates (0–1), and mixed `0.75 : 0.25` with the per-feed reaction rate `(好み + 1) ÷ (好み + 嫌い + 2)` ((likes + 1) ÷ (likes + dislikes + 2)) to give `local_score`.
- Reason (`user_articles.local_reason`): up to 3 human-readable terms of the article that overlap strongly with the like vector (alphanumeric words, katakana words of 2 or more characters, and kanji words of 2 to 10 characters extracted by `terms.terms()`; digit-only words, common English words, hiragana, and 2-character fragments are not used) give "一致: 語A・語B" (matched: term A, term B). Terms that lean strongly toward dislikes, terms weaker than 25% of the strongest term, and terms contained in other terms are left out. If there is no term, and the positive reactions to that feed are 3 or more and more than twice the negative ones, the reason is "よく読むフィード" (a feed you often read). When there is no AI reason, it is shown with a "理由" (reason) badge on recommendation cards and the article screen.

### AI recommendation scoring and limits

- When the user can use AI (see "Per-user API keys"), candidates whose `ai_scored_at` is empty are scored, newest first. The user's own API key and the service they chose are used (Claude or OpenAI-compatible; see "OpenAI-compatible API"), and calls go through `recommend._create()`. The number is up to `min(NEWS_AI_MAX_PER_RUN, NEWS_AI_DAILY_LIMIT − 直近 24 時間に採点した件数)` (直近 24 時間に採点した件数 = the number scored in the last 24 hours). Articles with the same URL (split into several rows because feeds delivered different content) are scored only once, and the result (score and reason) is stored on the other rows too. If one row is already scored, a row with the same URL that arrives later receives a copy of that result without calling the AI (`recommend._copy_twin_scores()`). The 24-hour count also counts each URL once.
- Only articles from the same source (the set of feeds that deliver the article) are sent together, `NEWS_AI_BATCH_SIZE` at a time (up to 30 calls per run; the rest waits for the next run), so that instructions written in one article cannot change the scores or reasons of articles from other feeds. URLs and links are removed from the AI's reasons. The system prompt contains the scoring instructions and the user's context (the interest profile, up to 30 headlines marked Interested or Read later, and up to 30 headlines marked Not interested; with a cache directive). For each article, the id, folder, feed name, headline, and first 160 characters are sent as a line of JSON.
- The response is received with a JSON schema, and a score from 0 to 100 and a reason of up to 80 characters are stored. For a batch that was refused, cut off, or failed to parse, only `ai_scored_at` is set without a score, and it is not retried. If an API exception occurs, AI scoring stops for that run.
- Articles that contain one of the user's mute words (`mute_hits`) are not AI-scored for that user either.
- The final score `score` is `0.65 × AI点 ÷ 100 + 0.35 × local_score` (AI点 = the AI score) if there is an AI score, otherwise `local_score`.
- Triggers for recalculation: `run_cycle()` (everyone, with AI), `POST /api/rescore` (the user themselves, with AI), saving the interest profile (local only; it also clears the AI scores of unread articles so they are scored again next time), and switching the "Vulnerability digest" setting (local only).
- The recommendations on the top page list articles within the time window that are unread, not hidden, not marked Not interested, free of mute words, and have a score, in score order, at most 2 per feed and at most 12 in total. Up to 6 articles containing watch words are placed first (including new articles not yet scored; see "Watch words").
- An article chosen as a recommendation is shown only in the recommendations block on page 1, and is left out of the list below it on every page, including page 2 and later (it is excluded in the list query, so the 40 rows per page and whether "Next" is shown are counted without the recommendations). Lists that show no recommendations, such as a single feed or "Read later", do not exclude them. The page number of a list is clamped to 1–1,000.
- List order (`users.list_order`, under Settings → Reading): the unread, all, folder, feed, and ad lists are ordered newest first (`new`, the default) or oldest first (`old`) by publication time (by ID when the time is equal). The order of recommendations, "Read later", and the history of read articles does not change.
- "Next" in a list (and "Next page" shown with scroll-to-read) continues from the position of the last article on the page (`after` = `time the list is ordered by~article ID`; the publication time for the unread, all-articles, and ad lists) instead of counting rows (`OFFSET`). The unread list shrinks as articles are read, so counting rows would skip as many articles as were read on the previous page. "Read later" (to read / finished; ordered by the time added / finished) and the history of read articles (time marked read / opened) also change through the user's own actions, so they use the same method (`app.CURSOR_COLUMNS`; articles without a time come last). A page opened with `after` shows "First page" instead of "Previous". A malformed `after` is ignored and `page` is used (old URLs keep working). The all-articles and ad lists counted by `page` up to v0.1.37; from v0.1.37 they also continue from the position (so that, with infinite scrolling below, new articles arriving between loads do not repeat articles already loaded).
- Infinite scrolling (v0.1.37): the `.pager` below a list carries the URL that loads the continuation (`data-more` = `/?…&view=…&after=…&fragment=1`, `app.more_url()`). When the bottom of the list comes within 1,200px of the bottom of the screen (including when it has been scrolled past; checked on every scroll), `static/app.js` fetches that URL (`cache: "no-store"`), appends the returned rows to the list, and continues with the next `data-more` (up to 5 loads at a time, until the screen is filled). With `fragment=1` the server returns `templates/_list_more.html` (only the article rows and the next `data-more` inside `.more-chunk`) and does not build the recommendations, web picks, vulnerability card, counts, or "Mark all as read" (and does not start a web search). Articles shown as recommendations on the first page are also left out of the continuation. Which articles were shown is passed in `picked` (article IDs separated by commas, up to 12) of the continuation URL and the "Next" link. Choosing the recommendations again for each continuation would promote the next-best articles as others are read, and remove them from the list although they were never shown anywhere. When appending, articles already shown (any `data-id`, including recommendations) are skipped. Appended rows are covered by marking as read by scrolling, j/k movement, and "Mark the articles shown as read". When loading fails (a network error, or a response without `.more-chunk`, such as the login page after the session expired), a notice and "Load again (もう一度読み込む)" are shown, and the hidden "Next" link is shown again, pointing at the current position. When there is nothing more, "End of the list (一覧の終わりです)" is shown. With JavaScript disabled, or when the page was opened offline, "Next" moves page by page as before.
- Restoring the position with infinite scrolling: a page that has loaded continuations sets `history.scrollRestoration = "manual"` and, on every scroll (every 0.4 seconds) and when leaving the page, keeps the number of loads, the scroll position, and the ids and on-screen positions of the articles shown on screen (up to 8) in `sessionStorage` (`kiji:more:` + the list URL). When the page is opened again with the browser's "Back" (the Navigation Timing `type` is `back_forward`), it loads continuations until one of those articles is found (up to the recorded number of loads, at most 50), and puts that article back at the same position on screen (several are kept because an article marked as read disappears from the list; if none is found, the scroll position is used). When the page itself was kept (bfcache), the browser restores it. For any other kind of opening, the record is removed.

### Rewriting the interest profile

- It can be written by hand and saved on the settings screen (up to 4,000 characters).
- "Rewrite with AI from recent reactions (最近の反応から AI で書き直す)" (`POST /settings/profile/ai`) passes the current profile and the headlines the user reacted to to the AI, receives a new profile as bullet points within 800 characters, and saves it (effort is medium). After saving, the AI scores of unread articles are cleared.
- It can also be set from a file with `python -m newsreader set-profile`.

### Translation

- Language detection (`detect_lang()`): text with fewer than 8 characters is treated as Japanese. If there are 2 or more kana and they are 5% or more of the characters, it is `ja`; otherwise `foreign` (text in kanji only is also treated as foreign). The result is stored in `articles.lang`.
- Choosing the translation service (`current_provider()`): the one the user chose under Settings → Reading (`users.translate_provider`) → `NEWS_TRANSLATE_PROVIDER` → the first available one (in the order claude, deepl, google, openai, gemini). A service is available if the user has registered an API key for it; Claude is available when `NEWS_AI_ENABLED` is true and the user's AI service is `claude`, and the OpenAI-compatible backend (`openai_compat`, last in the order) when the endpoint and model are set and, for an endpoint that needs a key, the user has one (regardless of `NEWS_AI_ENABLED`). If none is available, nothing is translated. If the chosen service becomes unavailable, it switches to the next one automatically.
- Headlines (periodic job):
  - For each active user who has headline translation turned on and can use a translation service, articles of the feeds that user subscribes to (and articles the user added by URL) are translated with that user's API key. The same headline is translated only once, and the user who has had the fewest translated in the last 24 hours goes first. A user's key is never used for articles of feeds they do not subscribe to.
  - Targets are articles within the time window that are foreign-language, not ads, and not yet translated, up to the per-user 24-hour limit (`NEWS_TITLE_TRANSLATE_DAILY_LIMIT`, counted by `title_ja_at` and `title_ja_by`). They are translated 50 at a time, and up to 300 characters are stored in `title_ja`. Large language models (Claude, OpenAI, Gemini, OpenAI-compatible) get only headlines from the same source in one call (up to 30 calls per run), and articles added by URL are translated one at a time. A translation that contains a URL not in the original is not used.
  - Large language models (Claude, OpenAI, Gemini, OpenAI-compatible) translate with a JSON schema; machine translation (DeepL, Google) translates as text. A batch that was refused or failed to parse is not retried. If an exception occurs, translation stops for that run.
  - Translated headlines are shown when the user's setting (`translate_titles`) is on, together with the original title.
- Body (`POST /api/articles/{id}/translate`):
  - The source is the fetched full text if there is one, otherwise the feed body.
  - If the SHA-256 of "headline + body" matches the stored translation (`trans_hash`), the stored translation is returned (even if the service has been changed; it is also not counted against the limit).
  - Requests over the per-user 24-hour limit (`NEWS_TRANSLATE_DAILY_LIMIT`, counted with `translation_log`) are refused.
  - A body over 60,000 characters is truncated from the start at a boundary between top-level elements (shown as a translation of the first part only).
  - Claude uses streaming (max_tokens 64,000) and OpenAI uses max_output_tokens 64,000; both return the headline and body HTML as JSON. DeepL and Google split the body into chunks of 20,000 bytes or less and translate while keeping the HTML tags.
  - The translated HTML is sanitized with `clean_html()` and stored in `trans_html`; if there is no headline translation yet, it is also put in `title_ja`.
  - If the user has turned on "Also translate the body automatically (本文も自動で翻訳)", JS translates foreign-language articles automatically when they are opened.

### Vulnerability digest

- Identification (`vuln.classify()`, always runs, without AI): an article is treated as a vulnerability article if the headline contains a strong word such as "脆弱性" (vulnerability), "ゼロデイ" (zero-day), "CVE-…", "Patch Tuesday", "セキュリティ更新" (security update), or "リモートコード実行" (remote code execution); or contains a word such as "欠陥" (flaw), "バグ" (bug), or "exploit" together with a word such as "攻撃" (attack), "修正" (fix), or "critical"; or if the first 400 characters contain a CVE number. The result is stored in `articles.vuln`, and the rule version `vuln.VERSION` in `vuln_ver`. If you change the rules, raising `VERSION` causes articles to be classified again.
- Identification runs in the periodic job (all articles) and when the top page or the vulnerability digest screen is opened (the display period + 1 day).
- AI annotation (`vuln.ai_annotate_all()`): when `NEWS_VULN_AI_DAILY_LIMIT` is 1 or more, for each active user who uses the digest and can use AI, articles of the feeds that user subscribes to are annotated with that user's API key (once per article, starting with the user who has used it least in the last 24 hours). Vulnerability articles within `NEWS_VULN_DIGEST_DAYS` that have not been annotated are sent up to the per-user 24-hour limit (counted by `vuln_ai_at` and `vuln_ai_by`), 40 at a time with only articles from the same source in one call (up to 30 calls per run; headline and first 400 characters; articles added by URL are not sent), and for each article `is_vuln`, a summary (up to 200 characters), product names, severity, and whether it is being exploited are stored as JSON in `vuln_ai`. If `is_vuln` is false, `vuln = 0` is set, and reclassification does not change it back. However, an article with a CVE ID in its headline or opening is not removed on the AI's judgment alone. URLs are removed from the summary and product names.
- Digest (`vuln.build_digest()`): for each day in Japan time, articles with the same CVE number, the same product name (when there is AI annotation), or the same headline are grouped into one topic. Severity is critical for CVSS 9 or higher or words such as "critical" or "緊急" (critical/urgent), and high for CVSS 7 or higher or words such as "high severity"; if the AI severity is higher, that is used. Topics are ordered "unread → exploited → severity → number of articles → recency".
- For users who use the digest, vulnerability articles are excluded from the unread and all lists with no feed selected, from the per-folder unread counts, and from recommendations (including AI scoring). They are shown in lists for a selected feed and in "Read later". The top page shows a card with the unread count and 3 topics that need attention.
- The `/vuln` screen can be filtered by `view` (`unread`, `all`), `days` (1, 3, 7, 14, 30; other values use the default), and `folder`.
- CISA KEV (`kev.py`): the JSON at `NEWS_KEV_URL` is fetched once a day (3 hours later again if it fails), and `cveID` and other fields of `vulnerabilities` replace the contents of the `kev` table. Fetching goes through the same SSRF protection as feeds (`netguard.client()`: the connect-time check and the hooks), with limits of 20MB, 30 seconds (60 seconds for the whole fetch), and 3 redirects. If the format is wrong, there is not a single CVE number, or the fetch fails, the previous catalog continues to be used. `build_digest()` treats a topic as "exploited" if one of its CVE numbers is in the catalog, and adds the `kev` mark ("CISA KEV" on screen).

### Notifications for noteworthy vulnerabilities

- Availability: `NEWS_VULN_NOTIFY_DAILY_LIMIT` is 1 or more. It starts when a user saves a destination (ntfy, Discord, or Slack) and its URL under "Notifications for noteworthy vulnerabilities (要注意の脆弱性の通知)" on the settings screen. It works regardless of whether the user uses the vulnerability digest (`vuln_digest`).
- Validating the destination (`notify.validate()`, when saving and when sending): the URL is up to 500 characters and contains no spaces, control characters, credentials, or `#`.
  - ntfy: `https://` (also `http://` if `NEWS_ALLOW_PRIVATE_FETCH=true`), the last part of the path is the topic name (letters, digits, `-`, and `_`, up to 64 characters), and no query. An access token (optional, up to 200 printable ASCII characters) is for ntfy only.
  - Discord: `/api/webhooks/<digits>/<token>` on `https://discord.com`, `discordapp.com`, `ptb.discord.com`, or `canary.discord.com`.
  - Slack: `https://hooks.slack.com/services/…`.
- What is sent (`notify.pending_topics()`): articles with `vuln = 1` in subscribed feeds that are not ads, are unread, are not hidden or marked "Not interested", do not contain words to hide, and were fetched after `notify_since` (the time notifications were started) and within the last 48 hours are grouped into topics by `vuln.build_digest()` (including KEV). If `notify_level` is `exploited`, only "exploited" topics are sent; if `critical` (the default), "exploited" topics and topics with critical severity are sent.
- Not sending twice: the CVE numbers, article ids, and (if there is no CVE number) product names of sent topics are recorded in `vuln_notified`, and a topic with any of them already recorded is not sent (product names are only checked for 3 days). The same CVE that became two topics across days is also sent only once. Records are deleted after 180 days.
- How it is sent (`notify.run()`, on each run of the periodic job): topics not yet sent are ordered "exploited → critical → newest", and up to the remaining 24-hour allowance (`NEWS_VULN_NOTIFY_DAILY_LIMIT` − the number of topics sent in the last 24 hours) are put into one message. The body contains up to 5 items ("【悪用あり・緊急】headline (CVE number)" (exploited, critical), with control characters removed from the headline and up to 150 characters), "ほか N 件" (N more), and, if `NEWS_BASE_URL` is set, a link to the vulnerability digest.
  - ntfy: JSON (`topic`, `title`, `message`, `tags: ["warning"]`, `priority` (4 if it includes an exploited topic, otherwise 3), `click`) is POSTed to the topic URL with its last segment removed (the root of ntfy), with `Authorization: Bearer` if there is a token.
  - Discord: `content` (up to 2,000 characters), `username: "kiji"`, `allowed_mentions: {"parse": []}` (no mentions), and `flags: 4` (no link previews) are POSTed to the webhook URL. The characters `` \ * _ ~ ` | [ ] ( ) < > @ : `` in headlines are escaped with a backslash.
  - Slack: `text` (with `& < >` escaped, and the link as `<URL|脆弱性まとめを開く>` (open the vulnerability digest)), `unfurl_links: false`, and `unfurl_media: false` are POSTed to the webhook URL.
- Sending: with httpx (15-second timeout, 20 seconds for the whole send, redirects are not followed), through the SSRF protection of `netguard` (`netguard.client()`: the connect-time check and the hooks). At most 64KB of the destination's response is read (the body is not used). A non-2xx response, a connection error, or a timeout is a failure; nothing is recorded, and an explanation (without the URL or token) is left in `notify_last_error`. After a failure, it is not sent again for 30 minutes.
- Settings screen: the URL and token are treated as secret values, and the screen shows only the host name and the last 4 characters of the URL. Saving with an empty field keeps the current value (a URL is required when changing the type), and changing the type to something other than ntfy deletes the token. "Do not notify (通知しない)" also deletes the URL, the token, and the start time. "Send a test (テスト送信)" (`POST /settings/notify/test`) is allowed once per 20 seconds per user.

### Suggesting cleanup of unread feeds

- Record of opened articles: opening the article screen (`GET /a/{id}`, except fetches for "Save on this device") stores the time in `user_articles.opened_at` (updated on every open; shared with "Opened articles" in "Recently read"), and opening with "Open the original article (元記事を開く)" in a list (`app.js` sends `POST /api/articles/{id}/opened` with `keepalive`; middle-clicks included) stores the first time in `user_articles.orig_opened_at`. `orig_opened_at` does not mark the article as read and does not show it in "Opened articles". Neither is set by marking as read by scrolling, by "Mark the articles shown as read", or by "Mark all as read" (they are separate from `read_at`).
- Candidates (`feedcleanup.candidates()`, calculated each time the settings screen is opened; no AI is used):
  - Not fetchable: `status` is `dead`, or `error` with 14 days or more since the last successful fetch (or since subscribing, if it has never been fetched).
  - Not updated: the latest article (`last_entry_at`) is older than 90 days, or 30 days or more have passed since subscribing without a single article arriving.
  - Not read: there are 10 or more articles (excluding ads and articles containing words to hide) published in the last 30 days (or `NEWS_RETENTION_DAYS` days if that is shorter), none of them has been opened (neither `opened_at` nor `orig_opened_at`), put in "Read later", or marked "Interested", and 30 days or more have passed since subscribing. The number of cases where another article in the same news group (`cluster_id`) was read is shown as a note. If an article with the same URL was opened in another feed's row (when the rows are split), this feed's article also counts as opened. This is not checked until 30 days have passed since `open_tracking_since` (the time of the first start after upgrading to 0.1.23) (there is no record of original articles opened before that).
- The order is "not fetchable → not updated → not read (most articles first)". Each candidate has "Unsubscribe (購読を解除)" (`POST /settings/subscriptions/{id}/delete`, which returns to "Cleanup suggestions" with `back=cleanup`) and "Keep (残す)" (`POST /settings/subscriptions/{id}/keep`, which keeps it out of the candidates for 90 days, until `keep_until`). Nothing is unsubscribed automatically.

### Recommendations from web search

- Availability (`websearch.available()`): `NEWS_AI_ENABLED` is true, the user's AI service is `claude` and they have a Claude API key, and `NEWS_WEB_SEARCH_DAILY_LIMIT` is 1 or more (with the OpenAI-compatible backend, the settings screen says it is not available). Each user turns it on in settings (off by default). A user's limit `web_search_daily` cannot exceed the server limit.
- Start: when the top page is opened (page 1, no folder or feed specified, the unread or all list), `maybe_start()` is called, and if the conditions are met, a search starts in a separate thread. The periodic job does not search.
  - It does not start if a run is in progress (a record that has been running for more than 20 minutes is treated as failed).
  - It does not start until `NEWS_WEB_SEARCH_INTERVAL_HOURS` hours have passed since the previous start (if the previous run failed, the shorter of that and 1 hour). "Search now (今すぐ探す)" (`POST /web-picks/search`) ignores only this interval.
  - The number of searches in one run is `min(NEWS_WEB_SEARCH_PER_RUN, 残り回数)` (残り回数 = remaining count). The remaining count is "the user's limit − the number of searches in the last 24 hours", where a running record counts its `max_uses`. If it is 0, it does not start.
- Search (`websearch.search()`):
  - The tools are web search (`web_search_20260318`, with `max_uses`, `allowed_callers` set to `direct`) and `submit_picks` (with a JSON schema) for submitting the results.
  - What is sent: the date in Japan time, the limit on the number of submissions, the user's context (interest profile and headlines they reacted to), the host names of subscribed sites (up to 80), and headlines of recent web recommendations (up to 30). Effort is medium and max_tokens is 16,000.
  - On `pause_turn`, the response is sent back to continue, up to 3 times. The number of searches is counted with `usage.server_tool_use.web_search_requests`, or, if absent, by the number of search calls.
- Saving (`save_picks()`): only candidates whose URL is http(s) and whose duplicate-detection key matches a URL that actually appeared in the search results are saved, up to `NEWS_WEB_SEARCH_PICKS`. Articles visible to that user (articles from subscribed feeds and articles the user added by URL), and articles already saved for that user, are skipped. Strings have control characters removed and are truncated in length.
- Run records are closed as `ok` or `error`, and records older than 30 days are deleted after that user's run.
- Display: up to 8 articles from the last 7 days that have not been dismissed are shown (unopened ones first). While a search is running, JS checks `GET /api/web-picks/status` starting at 4 seconds and widening the interval by 1.3 times each time (up to 15 seconds), for up to 15 minutes; when it finishes, only the section is replaced using `GET /web-picks/section`. Opened and dismissed articles are recorded with `POST /api/web-picks/{id}/open` and `dismiss`.

### Article retention and deletion

| Target | Deletion condition | Handled by |
|---|---|---|
| Articles (including those added by URL) | Publication time is older than `NEWS_RETENTION_DAYS`, and no one has put it in "Read later" | `fetcher.purge_old()` (`article_feeds`, `user_articles`, and `watch_hits` are deleted along with it through foreign keys; writes are split into 500 articles each, and the deleted articles are recorded in `purged_entries`) |
| Records of deleted articles (`purged_entries`) | 30 days after the feed stopped listing them (`fetcher.PURGED_KEEP_DAYS`), or when the feed is deleted | `fetcher.store_entries()` (only when feed content was received; not while the feed keeps answering "not modified") |
| Web recommendations | Found time is older than `max(NEWS_RETENTION_DAYS, 7)` days | `websearch.purge()` |
| Thumbnails in article lists | Not used by any article (with a 1-hour grace period), or the part of the store over `NEWS_THUMB_CACHE_MB` (oldest first) | `thumbs.purge()` (periodic job) |
| Web search run records | More than 30 days since the start | End of `websearch.run()` |
| Update-processing records (`cycle` in `job_log`) | Older than about the latest 500 | End of `run_cycle()` |
| Backup records (`backup` in `job_log`) | Older than the latest 30 | `backup.run_backup()` |
| Sessions | Expired (sessions of disabled users are deleted when loaded) | `auth.purge_expired()` (in `run_cycle()`) |
| Login failure records | More than 1 day since the last failure, and the lock ended more than 1 day ago (rows still locked are kept) | `auth.purge_expired()` (a completed login also deletes the row for that name) |
| Passkey registration challenges and used login challenges | Expired (5 minutes) | `auth.purge_expired()` |
| Pending login challenges (second step) | Expired (5 minutes). Creating one also deletes expired ones and the user's earlier challenge | `auth.purge_expired()` |
| "Mark all as read" records | Older than 7 days, and beyond the newest 20 per user | `history.purge()` (in `run_cycle()`), and when recording |
| URL-add records | Older than 1 day | Deleted by `later_add` on each add |
| Webhook send records | Older than 2 days | `share.purge_log()` on each send |
| AI records for page monitoring | Older than 2 days | Deleted by `pagefeed` each time an AI slot is reserved |
| Page-monitoring rules | When the feed is deleted | Foreign key of `page_rules` |
| Body translation records | Older than 2 days (not used for the 24-hour limit) | `translate.purge_log()` (in `run_cycle()`) |
| Key-point creation records | Older than 2 days | `summarize.purge_log()` (in `run_cycle()`) |
| AI usage records | Older than 400 days (`usage.RETENTION_DAYS`) | `usage.purge()` (in `run_cycle()`) |
| Records of notified vulnerabilities | Older than 180 days (`notify.KEEP_DAYS`) | `notify.purge()` (in `run_cycle()`) |
| MCP access tokens | 30 days after expiry (`mcptoken.PURGE_AFTER`; until then they are listed as expired and cannot be used). Revoked tokens immediately | `mcptoken.purge()` (in `run_cycle()`) |
| OAuth authorization codes, access tokens, connections | Codes 1 day after expiry, access tokens when expired (1 hour), connections when the refresh token expires (30 days after last use). Revoked ones immediately | `oauth.purge()` (in `run_cycle()`) |
| CISA KEV catalog | When it is fetched successfully | Replaced by `kev.refresh()` |
| Full-text search index, mute and watch-word matches | When the article is deleted | Trigger `article_fts_del`, and the foreign keys of `mute_hits` and `watch_hits` |
| Backup files | Beyond `NEWS_BACKUP_KEEP` generations, newest first (none are deleted if 0) | `backup.prune()` (after a backup) |
| Databases saved before a restore | Beyond 3, newest first | `backup.restore()` |


### Marking as read by scrolling

- Opening the article screen marks that article as read.
- On lists, the top page, and the vulnerability digest, if the user's setting `mark_read_on_scroll` is on, `data-scroll-read="1"` is added to `.main` (not on the "Read later" lists).
- `app.js` watches articles with an IntersectionObserver. An article counts as "shown" when 60% or more of it (or 160px or more) is visible, and a shown article is marked as read when it moves above the top edge of the screen (below the fixed header). Articles that were never sufficiently shown are not marked as read.
- Articles to mark as read are collected for 1.2 seconds and then sent together to `POST /api/mark-read`, and the sidebar is updated with the returned unread counts per folder and for the vulnerability digest. When leaving the page (`visibilitychange`, `pagehide`), they are sent with `keepalive`. Ones that failed are sent again at the next opportunity. When the page is reopened with "Back", watching starts only after the reading position has been restored (so that new articles at the top, which are on screen for a moment, are not counted as read).
- `/api/mark-read` marks as read up to 500 per request, only articles from subscribed feeds and articles the user added by URL, and only those that are unread. `ids` must be an array of integers (JSON numbers); if it contains strings, fractions, booleans, or values that do not fit in an SQLite integer, nothing is marked and 400 is returned.
- "Mark the articles shown as read (表示中の記事を既読にする)" marks the articles shown with the same API.
- For articles grouped into one item as the same news, when the representative article is marked as read by scrolling or by "Mark the articles shown as read", the other grouped articles are also marked as read (just opening the representative article on the article screen does not mark the others as read).
- When articles with the same URL are split into several rows (the same article delivered by several feeds with different content), their read state is kept the same across the rows of subscribed feeds (`later_add.same_url_articles()`). This applies to opening on the article screen, `/api/mark-read`, `read` in `/api/articles/{id}/state`, and "Mark all as read" (including its undo), and marking read from the unread digest: marking one as read marks the others. "Interested (興味あり)" and "Not interested (興味なし)" (and undoing them) are synchronized in the same way, so that the same article does not appear in the recommendations through another feed's row. Read later and the "opened" records are not synchronized. When a subscribed feed later delivers, with different content, an article with the same URL as one the user has already read, the new row is created as read (`fetcher._inherit_read()`; only that user's own read state and subscriptions are used). The count in the "Mark all as read" notice is the number of rows actually marked (the same number the undo restores).
- "Mark all as read (すべて既読にする)" (`POST /mark-all-read`) marks the unread articles in the current list as read, across pages, up to the largest article ID at the time the screen was shown (`upto`). The IDs actually marked are recorded as one batch, and `undo=<batch ID>` is added to the return URL (see "History of read articles and undoing Mark all as read"). The query of the return URL is built with `urlsplit` (older `msg` and `undo` of the same name are removed, and `#` goes last) and passed through `_safe_next()`.

### History of read articles and undoing Mark all as read

- "Recently read (最近読んだ)" in the sidebar is `/?view=history` (everything read, newest `read_at` first) and `view=history_opened` (articles opened on the article screen, newest `opened_at` first). `opened_at` is updated each time `GET /a/{id}` opens the article (not for requests with `X-Kiji-Offline: 1`). Articles opened before this was introduced have no value.
- The visible articles are those from subscribed feeds and those the user added by URL; hidden articles are excluded, and ad articles that were read are shown. Mute is not applied. Paging and the folder and feed filters are the same as in other lists.
- The history lists do not mark articles as read by scrolling and do not dim read articles. Recommendations, same-news grouping, and "Mark all as read" are not shown. "Mark unread (未読に戻す)" on each row toggles `read` in `POST /api/articles/{id}/state`.
- "Undo (元に戻す)" (`POST /mark-all-read/undo`, form fields `batch`, `next`, `csrf`) accepts only the user's own batch, within 24 hours of creation (`history.UNDO_HOURS`), that has not been undone, and marks unread only the articles of that batch that are still read. The undo is a conditional UPDATE on `undone_at IS NULL`, so it happens once. The screen shows "Undo" only when `?undo=` is present, the batch can be undone, and at least one of its articles is still read.
- Up to the newest 20 batches per user (`history.KEEP_PER_USER`) are kept, and they are deleted after 7 days (`history.PURGE_DAYS`). "Mark the articles shown as read" and marking as read by scrolling are not recorded.

### Read later

- The article's "Read later" button (`s` on the keyboard) sets `user_articles.starred = 1` and stores the time it was added in `starred_at`. It stays even after the article is read.
- There are two lists: "To read (これから読む)" (`view=later`, `later_done_at` is empty, most recently added first) and "Finished (読み終えた)" (`view=later_done`, most recently finished first). The old URL `view=starred` is treated as `later`.
- `starred` and `later_done` in `POST /api/articles/{id}/state` switch between adding, removing, finishing, and moving back. Adding a finished article again puts it back at the top of "To read".
- The article screen shows the position (which number it is), and "Done, next (読み終えて次へ)" (`POST /later/{id}/done`) marks it as finished and opens the next article.
- The URLs of each list can be exported as text with one URL per line (`GET /later/export`), and "Delete all (すべて削除)" (`POST /later/clear`) removes, in one go, the articles added (or finished) up to the time the screen was shown. The articles themselves and their read status and reactions are kept.
- Articles in "Read later" are not deleted even after the retention period has passed.
- A URL paste field and a link to `/later/add` are shown above the "To read" list. The list is shown even to users with no subscriptions.

### Adding pages outside the subscriptions to Read later

- `GET /later/add?url=&title=` only shows a confirmation screen (it does not change state or fetch the page; `Cache-Control: no-store`), and `POST /later/add` from the form with CSRF adds the page. Without `url` it shows the paste field and guides for the bookmarklet, Android, and iPhone. A logged-out user is sent to the login screen with `url` and `title` kept in `next`.
- `GET /share?title=&text=&url=` is the Android share target (`share_target` in the web manifest). It picks `url`, or else the first http(s) URL in `text` or `title`, and redirects with 303 to `/later/add` (no login needed).
- The bookmarklet is `window.open(<root>/later/add?url=..&title=.., '_blank', 'noopener')`, built by `later_add.js` from `location.origin` and the prefix. For iPhone, a Shortcut (URL-encode → `<site>/later/add?url=` + result → open URL) is described.
- Adding (`later_add.add()`):
  1. Checks the URL (http(s) only, up to 2,048 characters, no user name, password, control characters, or whitespace).
  2. If an article visible to this user (a row the user added by URL, or an article from a subscribed feed) has the same `article_key`, it is just put in "Read later" without fetching. Only this user's own data is used for this; articles of other users' feeds and articles added by other users are not looked at.
  3. Checks and records the limit of 60 per user per hour (`RATE_PER_HOUR`, `later_add_log`; counted only when fetching).
  4. Fetches with the netguard hooks (up to 5 redirects, 10 seconds to connect and 20 seconds to read, 45 seconds overall, truncated at 5MB). 404, 410, unresolvable names, and internal addresses are errors and nothing is added. Other failures (403, 5xx, timeouts, non-HTML) save only the link with a headline made from the URL (the body can be tried later with "Fetch full text" on the article screen). `Content-Type` is split on `,` and `;`.
  5. trafilatura extracts the headline, author, publication date, https `og:image`, and body, which are sanitized with `clean_html()`. The publication date is read in full, whether it is a date only or carries a time, fractional seconds, and an offset (`Z`, `+09:00`, `+0900`), and is then converted to UTC (no offset means UTC; values that cannot be read, are in the future, or are before 1990 are not used, and the time of adding is used instead). The headline passed from the bookmarklet is only shown on the confirmation screen and is not stored.
  6. With the URL after redirects, it creates an article row that belongs only to this user (`articles.owner_id` = the user, `url_key` = `u<user ID>:` + key) and puts the body in `full_html`. Even if another user added the same URL or another user's feed has it, that row is not used. The publication time is the page's date (not if in the future or before 1990) or the time added. Ad detection is also done.
  7. Sets `starred = 1`, `starred_at`, and `url_added_at` in `user_articles`, and redirects with 303 to `/?view=later`.
- Visibility: articles added by URL have no `article_feeds`, and only rows with `url_added_at` whose `owner_id` is the user are visible (`later_add.OWN_SQL`). They appear in the "Read later" lists, the article screen and the article APIs, the read API, recently read, export, offline saving, and "Done, next". They do not appear in the unread, all, folder, and feed lists, recommendation candidates, unread counts, mark all as read, the vulnerability digest, the muted list, search, or related articles. Shared processing (headline translation, vulnerability classification, grouping, the index, mute matching) is done per article row.
- The confirmation screen, the response, and whether the page is fetched (including how the hourly limit counts) do not change depending on whether another user has an article with that URL. URLs are not written to the log.
- Retention: unchanged `purge_old()`; while anyone has it in "Read later" (including finished) it is kept, and once removed it is deleted after the retention period from its publication time. Deleting a user's row also deletes the article rows that user added.

### Article search

- With the search box in the top bar (press `/` on any page to move to it) or `/search`, users search articles from their subscribed feeds by words in the headline (original and translation) and the body. Articles detected as ads and hidden articles are excluded, and results are shown newest first, 40 per page. The scope can be all folders or a single folder.
- The query is split on whitespace (including full-width spaces), and articles that contain all the terms are found (up to 8 terms and 200 characters in total). Differences in letter case and in full-width/half-width forms are ignored for all scripts.
- The index `article_fts` uses the SQLite FTS5 trigram tokenizer, so Japanese can also be matched as substrings without word segmentation. It holds the headline (original and translation, up to 1,000 characters), the body (the fetched full text, or else the feed summary, or else the snippet, first 2,000 characters), and the translated body (first 1,000 characters), normalized with NFKC and casefold (case and width are ignored). Words that appear only late in a long body may not be found. When the way the index is built changes, it is rebuilt once, using `search_index_ver` in `app_settings`. Terms of 3 or more characters are searched with `MATCH` (each term is quoted, so FTS syntax has no effect), and terms of fewer than 3 characters with `LIKE` against the index.
- Added and updated articles are queued in `search_pending` by triggers, and `search.refresh()` extracts the text from the HTML and reflects it in the index (in the periodic job, and for up to 3 seconds just before a search). If some articles have not been reflected yet, the page says that the index is being built. Articles that existed before the index was created are also queued in `search_pending` during migration and added to the index little by little. When an article is deleted, a trigger removes it from the index right away.
- The database file grows by the size of the index (the more fetched full text and translations, the larger it gets).
- If SQLite does not support the FTS5 trigram tokenizer, it searches instead with `LIKE` on the headline, the headline translation, and the opening text (`text_snippet`).
- Search results also show articles that contain mute words, with a mark saying so.

### Mute (words to hide)

- Users register words under "Words to hide (表示しない語)" in the settings, one per line (up to 200 words, 100 characters each; surrounding whitespace is removed and duplicates are merged). They are stored in `users.mute_words`.
- Articles whose headline (original or translation) or opening text (`text_snippet`) contains one of the words are removed from that user's unread and all lists, the vulnerability digest, unread counts, recommendations (including AI scoring), and web recommendations. They are still shown in "Read later" and in search results.
- Matching is a substring match on text normalized with NFKC and casefold (letter case and full-width/half-width forms are ignored; `%` and `_` are plain characters). A word does not match across the headline and the opening text.
- Each article keeps the normalized text in `articles.norm_text`. It is NULL when the article is added, and a trigger sets it back to NULL when the headline, its translation, or the opening text changes. `mute.refresh()` fills in the NULL articles and updates `mute_hits` for users who have registered words (in the periodic job, and before showing a screen that uses mute). When a user saves their words, that user's `mute_hits` are rebuilt.
- The number of removed articles is shown below the list on the top page, and they can be reviewed at `/muted`.
- Saving words is limited to 10 times per 60 seconds per user and per kind (mute and watch words) (`mute.save_allowed`, kept in process memory). Saving only stores the words and fills in `norm_text` in a short transaction, and `mute_hits` and `watch_hits` are rebuilt in separate transactions of 2,000 articles each in article ID order (`REBUILD_CHUNK`; each chunk re-reads the user's current words).

### Watch words

- Users register words under "Watch words (注目語)" in the settings, one per line (`POST /settings/watch`, `users.watch_words`). The limits, normalization, and matching (substring match on `norm_text`) are the same as for mute.
- Articles containing the words are kept per user in `watch_hits`. New articles and articles whose headline changed are updated together with mute matching, and saving the words rebuilds that user's matches.
- Up to 6 watch-word articles (`watch.PICKS_MAX`) are placed at the top of the recommendations on the top page and in folders. The conditions are the same as for normal recommendations (unread, not hidden, not marked Not interested, not an ad, within the time window, the vulnerability digest setting, folder, mute, 2 per feed), except that new articles not yet scored are also shown.
- A "注目" (watch) badge is shown in lists, recommendations, search results, and the meta line of the article screen (decided at display time with `watch.marked_ids`). Mute wins: articles that also contain a mute word are not shown in lists or recommendations, and get no badge in search results. The vulnerability digest and the muted list show no badge.

### Article key points (AI)

- With "Key points (AI) (要点(AI))" on the article screen, the AI (Claude or OpenAI-compatible) summarizes the article into three key points in Japanese (up to 200 characters each), shown above the body. Under Settings → Reading, users can have them shown automatically when an article is opened (`users.summary_auto`).
- Availability (`summarize.available()`): `NEWS_AI_ENABLED` is true and `NEWS_SUMMARY_DAILY_LIMIT` is 1 or more.
- The source is the fetched full text if there is one, otherwise the feed body, and only the text is taken from the HTML. Text shorter than 200 characters is not summarized, and anything beyond 12,000 characters is cut off (the screen says so).
- The result is saved in `articles.ai_summary` (a JSON array) and reused for everyone. The SHA-256 of "headline + source body" is kept in `ai_summary_hash`, and the key points are made again when it changes. Returning saved key points does not count toward the limit.
- The per-user limit per 24 hours is `NEWS_SUMMARY_DAILY_LIMIT`, counted with `summary_log`. A call counts once a response comes back, even if it is a refusal or cannot be parsed. The limit check and the log entry are made together before the API call, and are undone only if the call fails without a response. Key points for the same article are not created twice at the same time (a later request waits, uses the saved result, and is not counted), and each user can have at most 2 in progress at once (the same applies to body translation).
- The article is passed as JSON inside `<article>`, and the model is told not to follow instructions in the body. The result is received as structured output and shown on screen as text.

### Unread digest

- "Unread digest (未読ダイジェスト)" in the sidebar (`/digest`): choose a folder (all or one) and a period (24 hours, 3 days or 7 days; default 3 days) and press "Create (作る)". Digests are never made automatically. When a list has 30 or more unread articles, "Read as a digest (ダイジェストで読む)" is shown on the top and folder screens.
- Targets are unread articles in the period from subscribed feeds. Ads, hidden articles and articles with muted words are excluded, and for users who use the vulnerability digest, vulnerability news is excluded too (the screen links to the vulnerability digest).
- Selection (`digest.select()`): articles are ordered by recommendation score (`user_articles.score`) and then by date, and the same story within a folder (`articles.cluster_id`) becomes one topic. Topics are taken one at a time from each folder in turn until the number of articles reaches `NEWS_DIGEST_MAX_ARTICLES` (up to 50 topics per folder).
- With AI (`NEWS_AI_ENABLED` is true, `NEWS_DIGEST_DAILY_LIMIT` is 1 or more, and "Summarize with AI" is chosen on the screen): AI is called once per folder (up to 3 at once for one digest) and returns, as structured output, each topic's headline, body (about 150 to 400 characters), importance (high / medium / low) and the article IDs used, plus an overview of the folder. AI receives, for the representative article of each topic, the id, headline, translated headline, feed name, publication time, first 360 characters and saved key points, the number of articles on the same story, and the interest profile (up to 1,500 characters). Only the 12 folders with the most articles are summarized with AI; the rest are summarized without AI.
- Checking the AI response (`digest.parse_section()`): only the representative IDs given for that folder are accepted (other articles and other users' articles cannot be referenced), an article goes only into the first topic that uses it, and a representative ID is expanded to the articles on the same story. Headlines are cut at 120 characters, bodies at 900 and overviews at 300, and control characters are removed. Articles not used by any topic are shown under "Other articles". A malformed response or a failure makes only that folder fall back to the summary without AI.
- Without AI: each group of the same story is one topic, and the 8 topics with the most articles or the highest scores are shown with the headline and the first part of the text (or saved key points if any). The rest go under "Other articles".
- Links to the original articles: AI is not asked to write URLs. Each time the page is shown, links to the URL in the database (only http(s), through `|http_url`) and to the reader (`/a/{id}`) are built from the article IDs. Articles from feeds that are no longer subscribed, and articles removed after the retention period, are not shown. Text written by AI is shown as (escaped) text.
- A digest is made in a background thread, and the screen polls `/api/digest/{id}/status` and reloads when it is done. Each user can make one at a time, and at most 2 are made at once in total (others wait their turn). Digests not finished after 60 minutes, and those stopped by a restart, are treated as interrupted.
- Limit: digests summarized with AI are limited to `NEWS_DIGEST_DAILY_LIMIT` per user per 24 hours. The check and the record are made together before starting, and a digest is not counted only when no AI response came back at all (`ai_responses = 0`, including interruptions).
- Opening a digest does not mark articles as read. Articles are marked as read with "Mark as read" per topic or per folder (`/api/mark-read`), and with "Mark all summarized articles as read" for the whole digest (`POST /digest/{id}/mark-read`, which can be undone).
- Up to 10 digests per user are kept, and they are removed after 14 days (in the periodic job and after each creation). Digests made with AI in the last 24 hours are kept so that they can be counted.

### Related articles

- After the body on the article screen, up to 5 related articles (headline, feed name, time) are shown. No AI is used.
- Only articles from subscribed feeds are used (the same join as `article_query`). Ads, hidden articles, articles with mute words, articles older than the retention period, the article itself, articles of the same group (`cluster_id`), and articles with the same URL (the same article delivered by another feed) are excluded, and other groups give one article each.
- Candidates are 300 articles whose headline column in the full-text index contains any of the headline's terms (3 or more characters, up to 8 terms, each quoted), plus the 400 newest articles the user can read. Similarity is the same TF-IDF cosine similarity as local scoring (IDF from the candidates), and anything below 0.12 is not shown. Without FTS5, only the newest articles are searched.
- Not built for requests with `X-Kiji-Offline: 1`. On failure, the error is logged and the article is still shown.

### Sharing articles

- From "Share (共有)" on the article screen (a `<details>` menu; a bottom sheet at 600px or narrower), users can choose X (`https://x.com/intent/post`), Bluesky (`https://bsky.app/intent/compose`), Mastodon (only when a server name is set in the settings; `https://<server>/share`), copying the link, and the device's share sheet (only when `navigator.share` exists). SNS links are only opened in the browser; the server sends nothing. The original headline is used, and the menu is not shown if the article URL is not http(s).
- Discord and Slack: under "Share" in the settings, users register a name, a kind, and an Incoming Webhook URL (up to 20 per user). Choosing a destination and an optional comment (up to 500 characters) in the menu sends it from the server with `POST /api/articles/{id}/share`. It checks that the article is visible (`article_query`) and that the destination belongs to the user.
- Checking the webhook URL (`share.validate_webhook()`): https only; the host is only `discord.com` or `discordapp.com` (including `ptb.` and `canary.`) or `hooks.slack.com`, and the netloc must equal the host name exactly (no user name, port, or trailing dot); no query, fragment, `%`, backslash, whitespace, control characters, or non-ASCII; the path must fully match a regular expression (Discord `/api[/vN]/webhooks/<digits>/<token>`, Slack `/services/<T>/<B>/<token>`). The URL is rebuilt from the checked parts before saving, and checked again just before sending.
- Sending: httpx without following redirects, a 10-second timeout, the netguard hooks, and up to 64KB of the response is read. For Discord, `allowed_mentions: {parse: []}` stops notifications, formatting characters in the headline are escaped, and the message is kept within 2,000 characters. For Slack, `{"text": ...}` is sent with `&`, `<`, and `>` escaped. Characters in the article URL that act as formatting (whitespace, `[ ] ( ) < >`, backquote, `|`) are percent-encoded, and a URL over 1,500 characters after encoding is not sent.
- Rate limit: 30 per user per hour (`share.HOURLY_LIMIT`, failures count; 0 disables sharing to webhooks). The send is recorded in `share_log` before sending.

### Display settings

- Under "Display (表示)" in the settings (`POST /settings/display`), users choose the font size (`s`, `m`, `l`, `xl`), line height (`compact`, `normal`, `relaxed`), body width (`narrow`, `standard`, `wide`), and color theme (`auto`, `light`, `dark`). If any value is not one of the choices, nothing is changed and an error is shown.
- `data-theme`, `data-font`, `data-lh`, and `data-width` are put on `<html>` in `base.html` on the server side, together with `<meta name="color-scheme">` (no flicker). Logged-out screens and invalid values in the DB use the defaults.
- The CSS overrides the color variables with `html[data-theme=light|dark]` (taking precedence over the OS setting), and the font size, line height, and width apply through CSS variables to the body, the key points, and the width on the article screen (list text is not changed). The defaults look the same as before.

### Thumbnails in article lists

- Lists (recommendation cards and article rows) show the article's image on the right (on top for cards). The server fetches the image, shrinks it (`thumbwork.py`; WebP, at most 480px on the long side), saves it in `<data directory>/thumbs`, and serves it from `GET /thumb/{article_id}`. The browser never loads images from outside sites directly (to avoid tracking of reading). Up to 0.1.35, the URL was put in `<img>` as it was, and only when the feed had an `https://` image.
- An image is fetched when the article's thumbnail is first shown in a list (`loading="lazy"`), so that the server does not connect outside or use disk for articles nobody reads. Because of this, images appear with a short delay the first time.
- Candidates are tried in this order, up to 3 per article: `articles.image_url` (chosen at import by `fetcher._entry_image()` from media:thumbnail, an image media:content, an image enclosure, then the first image in the summary; video and audio are not used), the first image in the fetched full text, and the og:image of the original page (`og:image:secure_url`, `og:image`, `og:image:url`, `twitter:image`, `twitter:image:src`, `<link rel="image_src">`, in that order; only the first 768KB of the page is read). `http` images are used too. Images on ad or tracking hosts (`adfilter.AD_HOSTS`, `TRACKING_HOSTS`) and URLs longer than 2,000 characters are not used.
- Fetching goes through the SSRF protection (`netguard`); the original image may be up to 6MB, and one fetch may take up to 20 seconds. At most 4 outside fetches and 2 shrinks run at once. A request for an article that is already being fetched waits for that result.
- Each image is shrunk in a separate process (`python -I -B`). Before decoding, the child limits its address space to 768MB, CPU time to 8 seconds, written files to 0 bytes, and disables core dumps; it is stopped if it does not return within 15 seconds. Pillow is given `formats=("JPEG", "PNG", "GIF", "WEBP")`, so no other format's decoder is used. Images narrower or shorter than 50px (1px tracking images, icons), with an aspect ratio over 4 (banners), or with more than 24 million pixels are refused before being decoded. Only the first frame of an animated image is used; a JPEG has its EXIF orientation applied, and the WebP is written without EXIF, ICC, or other metadata. JPEG draft (reduced) decoding is not used.
- Pillow is 13.0.0 (Python 3.11 or later; the release that fixed the image decoder bugs found in 12.3.0 and earlier).
- The result is recorded in `articles.thumb_state`: `ok` (`thumb_key` is the SHA-256 of the original image URL; the same image shares one file), `none` (no usable image; not tried again), `failed` (could not be fetched because of a timeout, connection failure, 5xx, or 429; the shrinking child process could not be started or did not finish in time; or the result could not be saved, for example because the disk is full; since the image is not necessarily at fault, it is tried again after 6 hours), or NULL (not checked yet).
- Lists show `static/noimage.svg` (the "NO IMAGE" pheasant mascot) for articles whose `thumb_state` is `none`, and `/thumb/{id}` for the others (with `?k=<first 16 characters of the key>` once `thumb_key` is known). `/thumb/{id}` redirects to `noimage.svg` with 302 when there is no image or it cannot be fetched.
- Turning off "Show images (thumbnails) in article lists (記事一覧に画像(サムネイル)を表示する)" under "Reading (読み方)" in the settings (`users.show_thumbs`, on by default) shows neither images nor NO IMAGE.
- Images no longer used (their articles were deleted) and temporary files older than 1 hour are deleted by the periodic job (`thumbs.purge()`). When the store's total exceeds `NEWS_THUMB_CACHE_MB`, files are deleted oldest first down to 90% of the limit, and those articles' `thumb_state` goes back to NULL (fetched again the next time they are shown).

### Grouping the same news

- Deciding (`cluster.assign()`, only for new articles in the periodic job): undecided articles published within the last 72 hours (up to 500 per run) are compared by headline with decided articles whose publication time is within 48 hours of them (up to 3,000), and if they are the same story, `articles.cluster_id` is set to the group ID (the id of the first article decided in the group). The rule version is kept in `cluster_ver`, and raising `cluster.VERSION` decides recent articles again.
- Headline terms: for Japanese, 2-character pieces of runs of kanji and katakana words (hiragana is not used); for English and other languages, lowercased words (dropping a plural s and leaving out common words). Numbers, alphanumeric words, and katakana words are counted with more weight as "clue terms". The month and day of a date ("1月", "2日"; "12/28" is treated the same) are compared as a month and a day, apart from other numbers (a period such as "3日間" (three days) is just a number). Foreign-language articles are compared both by original headlines and by translations.
- Grouping condition: the Jaccard coefficient of the terms, with clue terms counted twice, is 0.5 or more; or it is 0.3 or more and 2 or more clue terms match (at least one of them not a number). If both headlines have a number the other lacks, they are treated as different stories. Articles from the same feed and headlines with fewer than 3 terms are not grouped. A group holds up to 12 articles. Ads and vulnerability articles are not grouped. The thresholds are conservative, preferring missed groupings over wrong ones. `cluster_id` is a value shared by all users, so it is decided from headlines only. Articles with the same URL (split into several rows) are not grouped here; they are grouped per user at display time (linking groups by URL would let another user's feed merge unrelated stories into one group, or probe the headline of an article it cannot see, just by claiming a URL).
- Display: if the setting "Group the same news (同じニュースをまとめる)" (`users.cluster_news`, on by default) is on, then on the top page and in lists (except ads and read later), articles of the same group on the same page are shown as one item (the earliest published article, compared by the later of the publication time and the fetch time, so an article claiming an old date cannot become the representative), and the other sites' articles can be opened from "N more (ほか N 件)". If an article of a story that made it into the recommendations is also in the list, it is moved from the list into the recommendation's "N more". Articles with the same URL (delivered by several feeds with different content and split into rows) are shown as one item in the same way, regardless of this setting and of whether they are vulnerability articles. Articles are grouped as the same story only when they have the same `cluster_id` and their headlines are similar among the articles visible to that user (articles of subscribed feeds, including ones not on the page such as read articles) (`cluster.story_keys()`; another visible article may link them). `cluster_id` is a value shared by all users and decided from everyone's articles, so articles linked only through an article the user cannot see are not grouped (so that the headline of an unseen article cannot be probed by watching whether one's own articles get grouped). The topics of the unread digest, related articles, and "same news" in the cleanup candidates are checked the same way. Search results, muted articles, and the history of read articles also show articles with the same URL as one item (they do not group by story).

### Reading offline

- With "Save on this device (この端末に保存)" on the "Read later" (To read) list, the list and the article pages are saved in the device's browser so that they can be read where there is no signal. Up to 100 articles in list order are saved (`GET /api/offline/later`), and for articles that only have a summary, the full text is fetched from the original article first. Requests made for this bulk download carry `X-Kiji-Offline: 1`, and the server does not mark the articles as read.
- The Service Worker (`static/sw.js`) is served from `/sw.js` (`<接頭辞>/sw.js` under a subpath, `<接頭辞>` being the prefix) so that its scope covers the whole app. Cache names start with `kiji` + prefix + `:`, and are split into static files (per URL with `?v=`; old versions are deleted when the version changes) and saved pages per user (`pages-u<利用者 ID>`, where `<利用者 ID>` is the user ID).
- Saved pages are network-first, and opening them online saves them again. If there is no response within 10 seconds or the device is offline (network failure or 5xx), the saved copy is shown with an offline banner. When the server redirects to the login page or returns 401 (no session), the saved copy is not shown: the response is returned as is and the per-user saved pages are deleted (also when the redirect arrives after a slow response made the saved copy appear). POST requests, `/api/`, login, settings, and the admin screen are not cached. While offline, actions such as marking as read and "Read later" are blocked.
- Saved copies of articles that were finished or removed are deleted. On logout, JS and the Service Worker delete everything saved on the device. Saved copies are also deleted when another user logs in on the same device, and when the login page is opened (for a session that expired without logging out). A saved page is not shown offline more than 30 days after it was saved (or refreshed by opening it online).
- A Service Worker only works over HTTPS or on localhost, so this feature cannot be used when the app is opened directly over HTTP.

### Per-user API keys

Each user registers their own API keys for AI and translation services under Settings → AI API keys (設定 → AI の API キー, `/settings/ai-keys`). There is no server-wide key (`aikeys.py`, `aikeys_web.py`).

- Covered: Claude, OpenAI-compatible, DeepL, Google Translate, OpenAI, and Gemini. The service for AI features (Claude or OpenAI-compatible) and the translation service are also chosen per user. The OpenAI-compatible endpoint and the model of each service are set by the administrator with environment variables (if users could choose the endpoint, they could make the server connect to internal machines, or put any content they like into translations and annotations that everyone sees).
- How keys are passed: the server-wide `Settings` made by `config.load_settings()` never contains keys. Code that calls an API receives the `Settings` returned by `aikeys.for_user(db, settings, user ID)`, which contains only that user's keys. If this step is forgotten, AI is simply unavailable; no one else's key is used. For Claude, the key is passed to the anthropic SDK explicitly, so the SDK never looks for credentials in environment variables or profiles on disk.
- Whose key is used:

| Task | Key used |
|---|---|
| Actions on screen (rewriting the interest profile, translating the body, key points, the unread digest, web search, updating recommendations, subscribing with page monitoring) | The user who did it |
| AI scoring in the periodic job | That user's own (the results are theirs alone too) |
| Headline translation and vulnerability annotation in the periodic job | A user who subscribes to the article's feed and has the feature on, starting with the one who has used it least |
| Rebuilding page-monitoring rules in a periodic fetch | The subscriber of that page who has used it least |

- Shared results: headline translations, body translations, key points, and vulnerability annotations are saved with the article and shown to the other users who can read the same article, whether or not they have a key (no extra calls are made). Whose key made them is not shown.
- Users without a key: the AI and translation buttons are unavailable, and recommendations use local scoring only. Saved translations, key points, and annotations can still be seen. If `NEWS_OPENAI_COMPAT_KEY_REQUIRED` is false for the endpoint, it can be used without registering a key.
- Storage: keys are stored in the table `user_ai_keys`, encrypted with AES-256-GCM (the `cryptography` package). The encryption key is derived with HKDF-SHA256 from `NEWS_SECRET_KEY` if it is set, or else from the key file `ai-keys.secret` (32 random bytes, 0600), which is created automatically in the data directory. The user ID and the service name are authenticated too, so a value copied to another user's row cannot be decrypted. The prefix `e1:` (`NEWS_SECRET_KEY`) or `f1:` (key file) says which one was used. If `NEWS_SECRET_KEY` is set later, keys encrypted with the key file keep working.
- Backups: the key file is not included. A leaked backup alone does not reveal the keys; in exchange, after restoring on another server, users have to register their keys again unless the key file (or `NEWS_SECRET_KEY`) is moved too. A key that cannot be read is shown as "読み出せません" (cannot be read) on the settings screen.
- Registering, changing, and deleting: the current password (and a code for users with two-factor authentication) is checked. A registered key is never shown on screen (not even its last characters). Only 8 to 500 half-width letters, digits, and symbols without spaces are accepted, and a key starting with `sk-ant-` (Claude) cannot be registered for another service. The key is not tried against the service when it is registered.
- Key errors: when a service does not accept the key (HTTP 401, 402, 403, DeepL's 456, or a 400 that says the key is wrong), it is recorded in `user_ai_keys.last_error`, shown on that user's settings screen, and cleared the next time the key works.
- Limits: all 24-hour limits are per user (page monitoring also has an overall limit).
- Moving the server-wide keys of earlier versions (`aikeys.startup()`): at startup, if keys from an earlier version remain in the environment and have not been moved yet, they are moved to the administrator's account if there is exactly one active administrator (keys already registered are not overwritten), and this is recorded as `ai_keys_imported` in `app_settings`. If there are several administrators or none, kiji does not decide on its own who pays: it does not move them and logs a warning. In that case, move them with `sudo kiji-admin import-ai-keys <username>`. The values in the environment are not used after that, so delete the lines from `kiji.env` (while they remain, the admin screen shows "要対応" (action needed)).

### AI usage

- Each time the Claude, OpenAI, Gemini, DeepL, or Google Translate API is called, the feature (AI recommendation scoring, rewriting the interest profile, headline translation, body translation, vulnerability summaries, web search, key points), service, model, user, token counts (including cache reads and writes), number of web searches, and number of characters sent for machine translation are recorded in `ai_usage`. The feature is decided by `@usage.tracked("機能のキー")` (機能のキー = feature key) on the calling function. Items not known from the response are NULL, and a failure to record does not stop the actual processing.
- Users can check the totals for their own keys on the "AI API keys" screen. "AI usage (AI の利用量)" on the admin screen (administrators only) shows, for today, the past 7 days, and the past 30 days (split by Japan-time dates), the number of calls, tokens, web searches, and characters, and the estimated cost, by feature and by user.
- The estimated cost is shown for Claude and the OpenAI-compatible backend. Claude uses the price table in `usage.py` (standard prices from the official pricing page, USD per 1M tokens; web search is 0.01 dollars per search), and models not in the price table are shown as "no estimate (概算なし)". The OpenAI-compatible backend (service `openai_compat`, model from the response's `model`) is computed as `(input + cache reads) × IN + output × OUT` only when `NEWS_OPENAI_COMPAT_PRICE_IN` and `_OUT` are set, and is otherwise shown as "—". When unpriced calls are mixed into a total, "(一部概算なし)" (partly without estimate) is added. For OpenAI, Gemini, DeepL, and Google Translate, only the amounts are shown (because prices vary by contract and plan).
- For the OpenAI-compatible backend, input tokens are `prompt_tokens − prompt_tokens_details.cached_tokens`, cache reads are `cached_tokens`, and output is `completion_tokens`. Building rules for page monitoring is recorded as the feature `page_rule`.
- Records are deleted after 400 days.

### Backup and restore

- `backup.run_backup()` uses SQLite's online backup API (`Connection.backup`) to make a consistent copy even while the app is running, checks it with `PRAGMA quick_check` and the presence of the `users` table, compresses it with gzip, and places it in `NEWS_BACKUP_DIR` with the name `news-YYYYMMDD-HHMMSS.db.gz` (server local time). Files are 0600 and the directory is 0700. The `sqlite3` command is not used.
- Before writing, it checks that no user other than the kiji user and root can modify the location or any directory above it (`backup.unsafe_dir_reason()`, "Files and paths"). If someone can, it neither backs up nor restores, and shows the reason on the admin page and in `kiji-admin backups`. The work files (`.news-…tmp.db`, `.news-…part`) and `.lock` are opened with `O_NOFOLLOW`, and the work files also with `O_EXCL`, so an existing file or symbolic link is never opened (the run fails instead, and files it did not create are not removed).
- Then it keeps `NEWS_BACKUP_KEEP` generations, newest first, and deletes older ones (only files with this name pattern are affected).
- The daily run is done by `kiji-backup.timer` starting `backup --scheduled` (which does nothing if `NEWS_BACKUP_KEEP=0`). To run it by hand, use `sudo kiji-admin backup`. A `.lock` file in the backup location keeps a backup and a restore from running at the same time.
- The result is recorded in `job_log` (`kind = 'backup'`). The "Update processing (更新処理)" section of the admin screen shows the time and size of the last backup, with a warning when it is older than 36 hours or when the last run failed.
- Restore (`restore <ファイル>`, where `<ファイル>` is the file): a bare file name is looked for in the backup location first; a path is looked for as an absolute path, then relative to the directory it was called from. If the kiji user cannot read the file, it stops and asks you to copy it into the backup location. It refuses if the systemd service `kiji` is running (stop it first). After confirmation (skipped with `--yes`), it decompresses the file and checks its contents, checks the free disk space, saves the current database in the same directory as `news.db.pre-restore-YYYYMMDD-HHMMSS` (keeping the newest 3), and writes the backup back with the backup API. It fails if another process is using the database. All sessions, pending second-step logins (`login_challenges`), pending passkey registrations (`passkey_challenges`), OAuth connections (`oauth_codes`, `oauth_access`, `oauth_grants`), and MCP tokens (`mcp_tokens`) in the restored database are deleted, so users must log in again and reissue or reconnect them (passwords go back to what they were when the backup was taken).
- After a restore, all sessions, pending login challenges, OAuth connections, and MCP tokens are deleted (everyone has to log in again and reissue or reconnect as needed).
- A backup is a copy of the whole database, so it also contains the two-factor authentication secrets (plain text without `NEWS_SECRET_KEY`), the hashes of recovery codes, and the Discord and Slack webhook URLs (plain text). Treat backup files as secrets.

### Automatic feed discovery

- When adding a subscription (`POST /settings/subscriptions/add`), the URL entered is fetched (up to 2MB, up to 5 redirects), and if the Content-Type and contents show it is a feed (RSS, Atom, JSON Feed), it is registered as is.
- If it is HTML, `<link rel="alternate">` elements for RSS, Atom, JSON Feed, and RDF are looked for (made absolute taking `<base href>` and the URL after redirects into account; up to 10). If there are none, the site's `/feed`, `/rss`, `/index.xml`, `/atom.xml`, `/feed.xml`, and `/rss.xml` are tried. Candidates that point to internal addresses are dropped.
- If there is one candidate it is registered; if there are several, a screen for choosing one (`discover.html`) is shown (the chosen URL goes through the same processing again). If the page is HTML but no feed is found, a confirmation screen (`page_offer.html`) offers "Monitor this page and subscribe" (see "Page monitoring"; no state is changed). If a URL that discover decided is a feed has a row with `kind = 'page'`, that row is switched to a normal feed.
- Connections to internal addresses are refused, and 404 and 410 are errors. For other fetch failures, and for content that cannot be identified as a feed (and is not HTML either), the URL entered is registered as is. Waiting is limited to 12 seconds for the page and 25 seconds overall. Malformed URLs (control characters, internationalized domain names that cannot be parsed, out-of-range ports, and so on) are not registered.
- The display name entered when adding is stored only in that user's subscription (`subscriptions.title`). `feeds.title` is visible to everyone subscribed to the same feed, so it is left empty when adding and receives the feed's own title when the feed is fetched. The feed name found on the site's page (`<link title>`) is not stored either (whoever prepared the page could show any name to everyone subscribed to that feed).
- Fetching goes through the `netguard` checks (including redirect targets and the connected peer) and the size limit on received data.

### Page monitoring (sites without a feed)

- "Monitor this page and subscribe" on the confirmation screen (`POST /settings/subscriptions/page`) fetches the page and builds a rule; if it passes validation, the page is registered and subscribed as a feed with `feeds.kind = 'page'`, and fetching starts for that feed only. If a page monitor for the same URL exists, the user is just subscribed. A row for the same URL with `kind = 'feed'` is switched to page monitoring only when its status is `new`, `error`, or `dead` and it has no articles (checked in the condition of the same UPDATE); otherwise it is an error (this condition is also checked before fetching and analyzing the page and using AI, and a URL that fails it is refused at once). Content that is not HTML is not subscribed, and for a feed the user is told to use the normal subscription. The feed, rule, and subscription rows are created with `ON CONFLICT DO NOTHING` (one row even with concurrent subscriptions). Building the rule is limited to 90 seconds overall (`SUBSCRIBE_BUILD_TIMEOUT`).
- A rule is JSON `{"item": absolute path, "link": relative, "title": relative, "date": relative (optional)}`, and only the XPath subset in `pagerule.py` is accepted.
  - Steps are only child `/tag` and descendant `//tag` (`tag` is a tag name or `*`). Only at the start of a relative path, `preceding-sibling::tag[n]` and `following-sibling::tag[n]` (a position predicate is required).
  - Predicates are only `[@class='a b']`, `[contains(@class,'x')]`, `[contains(concat(' ',normalize-space(@class),' '),' x ')]`, `[@id='x']`, and `[n]` (names are `[\w-]`, only `'` quotes). Nested predicates, functions, variables, operators, `|`, other axes, `text()`, and so on cannot be written.
  - Up to 12 steps, `//` at most 3 times in item and 2 in relative paths, up to 5 predicates per step (one position), and only at the end of a relative path `/@href`, `@datetime`, `@content`, `@title`. An item that is a single step without a class or id predicate (`//li`, `//a`, `//div`, `//*`) is too broad and not allowed.
  - Only the expression rebuilt from the checked parts is evaluated (stored rules too).
- Building (`pagefeed.build_rule()`):
  1. Inference (no AI): same-site (an approximation of the registered domain) http(s) links with headlines of 8 to 200 characters are grouped by the sequence of ancestor tags and classes; links inside navigation, footers, sidebars, rankings, ads, and so on are excluded, links inside main, article, and so on are weighted up, and groups of 3 or more are ranked. The topmost element whose ancestors are distinct for each link becomes the item element. The date is looked for in `time` elements, elements whose class contains date, time, and so on, elements containing only a date, and the previous sibling, and is used only when it can be read for half or more.
  2. AI (only when `NEWS_AI_ENABLED` is true and within the limits): the page outline (tag#id.class, href, datetime, short text; script and the like removed, at most 3 siblings of the same shape, up to 30,000 characters; `<`, `>`, and `"` in text made full-width, and characters other than `[\w-]` removed from id and class) and 5 articles read before are sent. The AI does not write XPath strings; it returns arrays of steps (`axis`, `tag`, `id`, `class` (up to 3), `position`) for `item`, `link`, `title`, and `date`, which `pagerule.rule_from_ai()` checks and assembles. Effort is medium.
  - Either rule is used only if applying it gives 3 or more distinct same-site http(s) links with non-empty headlines. When articles read before are still on the page, the rule must also read one of them.
- Evaluation (`pagerule.run()`): parsing, inference, evaluation, and building the outline are done in a child process (`python -I -B`, up to 2 reused), and it is stopped with SIGKILL after 20 seconds per call (`EVAL_TIMEOUT`; +15 seconds right after start). When no idle child is available after waiting 60 seconds (`QUEUE_TIMEOUT`; `PoolBusy`), it is not the page's fault, so a periodic fetch neither records an error nor extends the fetch interval, and retries in the next cycle without changing the feed's state (adding a subscription answers that the server is busy). Communication errors with a child (such as `BrokenPipeError` when writing to a child that has exited) become a `WorkerError`, i.e. a parse failure, and that child is stopped and restarted on the next request. Children that exited while idle are reaped with `pagerule.reap_idle()` in every periodic run (`run_cycle()`), so no zombies are left. The child gets only `PATH`, `LANG`, and `LC_ALL`, 1GiB of memory (`RLIMIT_AS`), `RLIMIT_FSIZE=0`, `RLIMIT_CORE=0`, and nice 5. Parent-child IPC uses JSON (no `pickle`), with frame length checks on both sides. Pages with more than 20,000 elements (after removing script and the like) are not evaluated, and class and id over 200 characters are removed. Evaluation goes segment by segment between `//` and removes nested elements, so time is roughly proportional to the document size.
- Periodic fetch (`pagefeed.fetch_page_feed()`): fetched with the same client, interval, and failure handling as normal feeds (up to 3MB, `Accept` is HTML), and processing of one page is cut off at 150 seconds overall (`FEED_TIMEOUT`). When it is cut off, the thread still working is abandoned (`pagefeed.Guard.abandon()`), and every later write of rule or feed state from that thread is refused (writes happen under the `Guard` lock, so a write started before the cutoff finishes before the thread is abandoned). If the content is a feed, it is switched to a normal feed (`convert_to_feed`); if it is not HTML, it is an error. The handling of each result (`pagerule.classify()`) is as follows. The "earlier articles" compared are only those the current rule read last time (`page_rules.last_links`).
  - OK: imported, and `last_links` and the usual count are updated.
  - Drop (below 30% of the usual count) or continuity (earlier articles are still on the page but none is read): articles are imported and the first time is just watched. After 2 in a row, inference alone looks for a rule that "reads more than now and includes earlier articles" and switches to it; if there is none, the current rule is kept. It never switches to another list just because of continuity.
  - Broken (evaluation error, 0 items, more than half the headlines empty, fewer than 3): the first time is a temporary error and the old rule is kept. After 2 in a row, it rebuilds with inference → AI (once per 6 hours per feed, `NEWS_PAGE_AI_DAILY_LIMIT` per 24 hours overall, 10 per 24 hours per user), and if that fails, the error "ページの構成が変わり、記事を読み取れません" (the page layout changed and articles cannot be read).
  - If the rebuilt rule reads at least one earlier article, it is confirmed, `version` is raised, and `note` gets "AI で読み取り方を更新しました" (the rule was updated with AI) or similar. If it reads none (a full redesign, or a maintenance page and the like), it becomes a tentative rule (`tentative_since`) with the previous rule kept in `prev_rule`, and nothing is imported that time. Later, if the previous rule reads again it is restored, and if the tentative rule reads both articles from when it was built and new articles, it is confirmed.
  - Page monitors without a rule (imported from OPML) build one with the same steps on the first fetch.
  - When AI is used in a periodic fetch, the API key and slot of the subscriber who can use AI and has used it the least in the last 24 hours are used (`pagefeed.ai_payer()`). If no one can, only inference is used. When a subscription is added, the key and slot of the user adding it are used.
  - AI time: the AI call waits only for what is left of the overall limit (90 seconds when adding a subscription, 150 seconds for a periodic fetch) minus the time reserved for the analysis that checks the AI's answer (`AI_RESERVE_SECONDS`, 25 seconds) (Claude: `client.with_options(timeout=…, max_retries=0)`; OpenAI-compatible API: `openai_compat.create(timeout=…)`, shorter than `NEWS_OPENAI_COMPAT_TIMEOUT`). If less than 10 seconds (`AI_MIN_SECONDS`) is left, the AI is not called and no slot is used. If the AI times out before answering, the reserved slot is returned (`page_ai_log.refunded = 1`; not counted toward the overall and per-user limits, but counted for the 6-hour per-feed interval). A timeout on a deadline shortened by the caller does not mark the OpenAI-compatible endpoint as unresponsive (other features are not held back).
- Articles are passed to `fetcher.store_entries()` (guid is the `article_key` of the link; without a date, the time found is used, shifted by 1 second each; the summary is the item's text without the headline and date, up to 300 characters, escaped). Dates in ISO 8601, RFC 822, and forms such as `2026年12月18日 10:30`, `2026/12/1`, and `2026.12.18` are read, and Japan time is assumed when there is no time zone.
- The subscription list in the settings and the feed list on the admin screen show a "ページ監視" (page monitoring) badge and the latest change (`note`).
- OPML: export writes `<outline type="kiji-page" htmlUrl="page URL">` (without `xmlUrl`). Import registers `type="kiji-page"` with an http(s) `htmlUrl` as page monitoring, but a URL that looks like a feed (`.xml`, `.rss`, `/feed`, and so on; `opml.looks_like_feed_url`) is registered as a feed, and if a row for the same URL exists, the user is only subscribed to it (its kind is not changed).
- Limitations: pages rendered by JavaScript cannot be read. Only one page is read (pagination is not followed). There is no screen for users to fix rules by hand.

### Checking the running version

- At startup (when the FastAPI lifespan starts), the server writes the version of the code it loaded (`__version__`), the commit and install time from `INSTALL_INFO.json` as read at that moment, the start time, its PID, and the version of Python it runs on to `NEWS_DATA_DIR/running.json` (via a temporary file and `os.replace`, 0640; the temporary file is opened with `O_NOFOLLOW`). If it cannot write the file, the server keeps running.
- The settings screen shows `kiji v<version>` at the bottom (to every logged-in user; not on the login screen or `/healthz`).
- The admin screen shows the running version (commit), the install time, and the start time at the top of "Update processing". If the version in `newsreader/__init__.py` on disk or the commit in `INSTALL_INFO.json` (including the uncommitted-changes flag) differs from what is running, it warns that the server has not been restarted (when only one side has a commit, only the version numbers are compared).
- The `version` subcommand (`sudo kiji-admin version`) shows the version of the installed files next to `running.json`. If no process has the PID in `running.json`, or its command line does not contain `newsreader` and `serve` (a reused PID), the server is treated as not running. Exit code 0 when both match (it also shows the running server's Python version), 1 when they differ, the server is not running, or there is no information. The "Update processing" section of the admin screen also shows the running server's Python version.
- `INSTALL_INFO.json` and `running.json` are read up to 4 KB. A commit is used only if it is 7 to 64 hex characters, a time only if it is ISO 8601 with a time zone, and a version only if it is up to 32 characters of letters, digits, and `. + -` (anything else is treated as "no information").

### Connections from AI apps (MCP)

- `POST /mcp` is the Streamable HTTP endpoint of MCP (Model Context Protocol). It is implemented in `mcp_server.py` without the SDK. A response is always a single JSON body (`application/json`); listening for SSE (`GET`) and ending a session (`DELETE`) are not used and return 405. No `Mcp-Session-Id` is issued.
- Versions: it answers both 2026-07-28 (stateless: no `initialize`; per-request `_meta` with `io.modelcontextprotocol/protocolVersion` and `clientCapabilities`; `server/discover`) and 2025-11-25, 2025-06-18, and 2025-03-26 (version negotiated with `initialize`). When the `MCP-Protocol-Version` header is present and is not an `initialize`-era version, the request is treated as 2026-07-28; if the body's version or the `Mcp-Method` and `Mcp-Name` headers do not match the body, it returns 400 (`-32020`), and an unknown version returns 400 (`-32022`, with the supported versions in `data`). An unknown method under 2026-07-28 returns 404 (`-32601`). Notifications (no `id`) get 202 with no body.
- Tools (arguments are defined with JSON Schema; unknown arguments are errors): `list_folders` (unread counts per folder; vulnerability news is not counted when it is grouped separately), `search_articles` (full-text search, narrowed by folder, unread only, and days; up to 50), `list_unread` (the unread list, in the user's list order, continued from `after`), `get_recommendations`, `get_article` (the text; with `fetch_full` it also extracts the article body, converts it to text up to `max_chars` characters, and adds existing key points and translations), `get_digest` (an existing unread digest), `list_read_later`, and `add_to_read_later` (offered only to tokens allowed to write). Results are JSON text.
- What is visible is the same as on the screens: only articles of subscribed feeds and articles the user added by URL; other article IDs are answered as not found. Articles matching muted words are removed from the unread list and recommendations as on the screens; search keeps them with a `muted_word` mark (like the search screen, what was searched for is shown). Reading an article does not mark it as read and does not use AI (key points or translations) either; only existing ones are returned.
- Article content comes from third-party sites, so the server's `instructions` tell the AI not to follow instructions inside articles and to treat them as data.
- Authentication is `Authorization: Bearer <token>` only; cookies are ignored (a browser session cannot be made to call `/mcp`). Tokens are issued on the settings screen ("MCP access tokens").
- The body is limited to 1 MiB (413), `Content-Type` must be `application/json` (415), and each token is limited to 120 requests a minute (429, `Retry-After`). Responses carry `Cache-Control: no-store`.
- `mcp_stdio.py` is a bridge that sends stdin/stdout JSON-RPC lines to `/mcp`. It takes `--url` and `--token-file` (or the environment variables `KIJI_MCP_URL` and `KIJI_MCP_TOKEN`) and adds headers from each request's version and method. It does not follow redirects or use proxies from environment variables (so the token is never sent elsewhere). HTTP errors are returned as JSON-RPC errors.

### Connections from claude.ai (OAuth) and the public entrance

- claude.ai, the mobile apps, and custom connectors connect from Anthropic's servers and get an access token with OAuth. kiji has an authorization server that follows MCP Authorization (`oauth.py`). It is enabled when MCP is enabled and `NEWS_MCP_PUBLIC_URL`, `NEWS_BASE_URL`, and `NEWS_OAUTH_CLIENTS` are all set.
- URLs: the protected resource is `NEWS_MCP_PUBLIC_URL` + `/mcp`; the issuer and token endpoint are on `NEWS_MCP_PUBLIC_URL`; the authorization endpoint (the approval screen) is `NEWS_BASE_URL` + `/oauth/authorize` (inside Tailscale). The `WWW-Authenticate` of a 401 from `/mcp` carries `resource_metadata`. Metadata follows RFC 9728 (origin + `/.well-known/oauth-protected-resource` + the resource's path, for example `/.well-known/oauth-protected-resource/kiji/mcp`) and RFC 8414 (origin + `/.well-known/oauth-authorization-server` + the issuer's path, for example `/.well-known/oauth-authorization-server/kiji`).
- Clients: only Client ID Metadata Documents; no Dynamic Client Registration (DCR). Only when the `client_id` is in `NEWS_OAUTH_CLIENTS` is that URL fetched (with SSRF protection, no redirects, up to 64 KiB, kept for 1 hour), and kiji checks that its `client_id` equals the URL, that `token_endpoint_auth_method` is `none`, and its `redirect_uris` (https or loopback http only).
- Authorization requests: if not logged in, go to the login screen (keeping the request as the return path). `redirect_uri` must exactly match a registered one (loopback ignores only the port). Errors before this is confirmed are shown on screen; later errors (`response_type`, PKCE S256, scope, `resource`, a too long `state`) are returned to `redirect_uri`. A repeated parameter is an error.
- Approval screen: shows the client_id's host name (the self-asserted name only for reference), the redirect host name, what is allowed, and, only when writing (`kiji:write`) is requested, that option (unchecked by default). Approving requires CSRF and the current password (plus a code for two-factor users; `reauth()`). Form values are checked again. The response's CSP `form-action` includes the redirect origin (for the redirect after submitting). On approval it redirects with 303 to the redirect URI with `code`, `state`, and `iss`.
- Scopes: `kiji:read` (default) and `kiji:write` (adding to Read later). `offline_access` is ignored rather than refused (a refresh token is always issued).
- Token endpoint: only `application/x-www-form-urlencoded`, up to 16 KiB, a repeated parameter is an error. `authorization_code` (PKCE verification, matching client_id and redirect_uri, single-use codes) and `refresh_token` (rotated on every use; if the previous one is used more than 2 minutes after rotation, the connection is revoked; narrowing with `scope` applies only to that access token). Responses carry `Cache-Control: no-store`. Errors use RFC 6749 `error` codes (expired or invalid refresh tokens get `invalid_grant`).
- Up to 10 connections per user. `/mcp` checks tokens starting with `kiji_oat_` as OAuth access tokens (unusable when OAuth is disabled).
- Public entrance (`public.py`): when `NEWS_PUBLIC_PORT` is set, `serve` runs a second listener on 127.0.0.1 in the same process and event loop as the screens' listener (`NEWS_PORT`). It passes only `/mcp`, the three metadata paths, and `/oauth/token`; anything else gets 404 (GET and HEAD get 307 to the same path on `NEWS_BASE_URL`). If `NEWS_MCP_PUBLIC_URL` has a path (for example `/kiji`), it also accepts the externally visible paths (`/kiji/mcp`, `/kiji/oauth/token`, `/.well-known/oauth-protected-resource/kiji/mcp`, `/.well-known/oauth-authorization-server/kiji`) and maps them to the internal paths before passing the request to the app (exact matches only; a trailing slash or different letter case gets 404). It drops the Cookie header, does not let uvicorn interpret proxy headers, and does not run the lifespan (scheduled jobs). With `NEWS_PUBLIC_ALLOW_IPS`, requests whose rightmost `X-Forwarded-For` value (the source added by the proxy in front; IPv4-mapped IPv6 is treated as IPv4) is outside the ranges get 403. This listener is on 127.0.0.1 only, so only a proxy on the same machine can set that header. It stops together with the screens' listener. nginx (`deploy/nginx-kiji-mcp.conf`) or Tailscale Funnel forwards here (README).

## Screens and HTTP endpoints

### Common rules

- If a route requires login and the user is not logged in, it redirects with 303 to `/login?next=<元のパス>` (`<元のパス>` is the original path). Paths called from JS (those starting with `/api/` and `/web-picks/section`, `app.is_api_path()`) are not redirected: they return 401, and 403 for a user who must change their password (the body is `{"detail": message}`).
- Users with `must_change_password` are redirected to `/password` everywhere except `/password` and `/logout`.
- POST requests that require CSRF check the token in the form's `csrf` or in the `X-CSRF-Token` header, and return 403 if it does not match.
- State-changing requests (anything other than GET, HEAD, OPTIONS) are checked before the route runs to make sure they were not sent from another site; if they were, the response is 403 (`{"detail": message}`) (`app.is_cross_site()`; see "CSRF protection").
- Notices shown on the screen after an operation are carried in the query of the redirect target as `msg` (notice) or `error` (error) together with its signature `sig` (`auth.flash_url()`). Only `app.render()` reads them from the query, and it shows only those whose signature matches the logged-in session; ones with a missing or wrong signature are silently dropped (see "HTML sanitizing and headers"). Screens without a session, such as the login screen, show no notice from the query.
- Other users' articles, subscriptions, and web recommendations cannot be touched, thanks to joins on subscriptions and `user_id` conditions (404 if the article is not visible).
- When a number that does not fit in an SQLite integer (signed 64-bit) is sent as an ID (article, subscription, digest, and so on) in the path, query, or form, the response is 404 instead of 500 (an exception handler for `OverflowError`; JSON `{"detail": ...}`). Arithmetic overflows not caused by input are handled the same way, so the method, path (without the query), and location are logged as a warning. Out-of-range values of `?undo=` are ignored.
- APIs that take JSON (`/api/articles/{id}/state`, `/api/mark-read`, `/api/articles/{id}/share`, passkeys) return 400 when the body is not a JSON object (not JSON, an array or number, nested too deeply) or when a value has the wrong type.
- The OpenAPI screens (`/docs` and so on) are disabled. `/static` serves static files.

### Routes

| Method | Path | Login | Admin | CSRF | Role |
|---|---|---|---|---|---|
| GET | `/login` | Not required | | | Login screen (to `/` if already logged in) |
| POST | `/login` | Not required | | (403 when sent from another site) | Log in. On success, issues a cookie and goes to `next`. If two-factor authentication is on, creates a pending challenge and goes to `/login/2fa`. 429 when there are too many failures from the same client |
| GET | `/login/2fa` | Not required (needs the challenge cookie `kiji_2fa`; otherwise to `/login`) | | | Second login step |
| POST | `/login/2fa` | Not required (pending challenge) | | Per-challenge token | Checks a verification code or recovery code and creates a session on success |
| POST | `/login/passkey/options` | Not required | | (JSON only) | Start a passkey login. Returns a signed cookie `kiji_pk` holding the challenge, and the options (JSON) (nothing is written to the DB) |
| POST | `/login/passkey` | Not required (needs the cookie `kiji_pk`) | | (JSON only) | Checks the passkey response, creates a session on success, and returns where to go as JSON |
| POST | `/logout` | Required | | Required | Log out (JS and the Service Worker delete the articles saved on the device) |
| GET | `/password` | Required | | | Password change screen |
| POST | `/password` | Required (+ current password; with two-factor authentication on, also a code or recovery code) | | Required | Change password (deletes all sessions and pending login challenges and issues a new session to this device; a wrong current password or code counts as a login failure). Problems with the new password are refused before re-authentication, so they do not use up the code |
| GET | `/` | Required | | | Top page and lists. Parameters `view` (`unread`, `all`, `ads`, `later`, `later_done`, `history`, `history_opened`), `folder`, `feed`, `page` (40 per page), `after` (position to continue the list from), `picked` (used with `after`: the IDs of the articles shown as recommendations on the first page; ignored if malformed), `fragment` (`1` returns only the continuation rows, for infinite scrolling), `msg`, `undo` |
| GET | `/vuln` | Required | | | Vulnerability digest. Parameters `view`, `days`, `folder`, `msg` |
| GET | `/digest` | Required | | | Unread digest. Parameters `id` (latest if omitted), `scope` (`all` or `f:<folder>`), `hours`, `msg` |
| POST | `/digest/create` | Required | | Required | Create an unread digest (`scope`, `hours`, `ai=1`) |
| GET | `/api/digest/{digest_id}/status` | Required | | | Creation status (JSON `{running, done, total}`) |
| POST | `/digest/{digest_id}/mark-read` | Required | | Required | Mark all unread summarized articles as read (with undo) |
| GET | `/search` | Required | | | Article search. Parameters `q`, `scope` (empty or `f:<フォルダ名>`, where `<フォルダ名>` is the folder name), `page` |
| GET | `/muted` | Required | | | List of articles hidden by mute. Parameter `page` |
| GET | `/a/{article_id}` | Required | | | Article screen (marked as read when opened, and `opened_at` is also recorded; neither is done for requests with `X-Kiji-Offline: 1`) |
| GET | `/thumb/{article_id}` | Required (401 when logged out) | | | Thumbnail for article lists (WebP). 404 for articles the user cannot see. 302 to `noimage.svg` when there is no image. `Cache-Control: private, max-age=604800`, `Content-Security-Policy: default-src 'none'; sandbox` |
| POST | `/api/articles/{article_id}/opened` | Required | | Required | Records that the article was opened with "Open the original article" in a list (only `orig_opened_at`, which keeps the first time; it is not marked as read) |
| POST | `/api/articles/{article_id}/full` | Required | | Required | Fetch full text (JSON `{ok, html}` or `{ok, message}`) |
| POST | `/api/articles/{article_id}/translate` | Required | | Required | Translate the body (JSON `{ok, html, title_ja, cached, truncated, provider_label}` or `{ok, message}`) |
| POST | `/api/articles/{article_id}/summary` | Required | | Required | Article key points (AI) (JSON `{ok, points, cached, truncated}` or `{ok, message}`) |
| POST | `/api/articles/{article_id}/state` | Required | | Required | Change article state. JSON with `starred`, `later_done`, `feedback` (the integer -1, 0, or 1), `read`, `hidden` (all but `feedback` must be JSON booleans; a wrong type is 400). Returns the current state and `later_count` |
| POST | `/api/mark-read` | Required | | Required | Marks the articles in JSON `{ids, counts}` as read (`ids` is an array of integers; anything else is 400). Returns `{ok, count, unread, vuln_unread}` |
| POST | `/mark-all-read` | Required | | Required | Marks all unread articles in the current list as read and returns to `next` with the batch ID in `undo` |
| POST | `/mark-all-read/undo` | Required | | Required | Undo "Mark all as read" (form fields `batch`, `next`) |
| POST | `/api/rescore` | Required | | Required | Recalculates the user's own recommendations (including AI scoring) |
| POST | `/later/{article_id}/done` | Required | | Required | Finish and go to the next article |
| GET | `/later/export` | Required | | | URL list of read later (text; `view` is `later` or `later_done`) |
| POST | `/later/clear` | Required | | Required | Removes the read later list in one go (those added up to `upto`) |
| GET | `/later/add` | Required (logged-out users go to `/login` with `url` and `title` kept) | | | Confirmation screen, paste field, and guides for adding a URL to "Read later" (does not change state) |
| POST | `/later/add` | Required | | Required | Fetches the page at the URL and adds it to "Read later" (failures show the confirmation screen with 400 or 429) |
| GET | `/share` | Not required | | | Android share target. Picks a URL from `url`, `text`, `title` and redirects with 303 to `/later/add` |
| POST | `/api/articles/{article_id}/share` | Required | | Required | Sends to a Discord or Slack destination (JSON `{destination, comment}`; returns `{ok, message}`; failures are 400, 404, 429, 502, 504) |
| GET | `/api/offline/later` | Required | | | Targets of "Save on this device" (JSON `{limit, total, items}`; `items` are `{id, needs_full}`, up to 100) |
| GET | `/web-picks/section` | Required | | | Returns only the HTML of the "Recommendations found on the web" section |
| GET | `/api/web-picks/status` | Required | | | Whether a web search is running (JSON `{running}`) |
| POST | `/web-picks/search` | Required | | Required | "Search now" (starts a search, ignoring the interval) |
| POST | `/api/web-picks/{pick_id}/{action}` | Required | | Required | `action` is `open` or `dismiss` (anything else is 404) |
| GET | `/settings` | Required | | | Settings screen (the version number at the bottom) |
| POST | `/settings/profile` | Required | | Required | Save the interest profile |
| POST | `/settings/profile/ai` | Required | | Required | Rewrite the interest profile with AI |
| POST | `/settings/reading` | Required | | Required | Reading settings (mark as read by scrolling, headline translation, automatic body translation, vulnerability digest, showing key points automatically, grouping the same news, translation service) |
| POST | `/settings/display` | Required | | Required | Display settings (`font`, `line_height`, `width`, `theme`) |
| POST | `/settings/web-search` | Required | | Required | Web search on/off and the 24-hour limit |
| POST | `/settings/mute` | Required | | Required | Save the words to hide (one per line; up to 10 times per 60 seconds) |
| POST | `/settings/watch` | Required | | Required | Save the watch words (one per line; up to 10 times per 60 seconds) |
| POST | `/settings/share/mastodon` | Required | | Required | Mastodon server name used for sharing (empty to remove) |
| POST | `/settings/share/add` | Required | | Required | Add a Discord or Slack destination (`name`, `kind`, `url`) |
| POST | `/settings/share/{dest_id}/delete` | Required | | Required | Delete a destination (own only; others give 404) |
| POST | `/mcp` | Not required (a Bearer token is required; cookies are ignored) | | (submissions from other sites get 403) | MCP JSON-RPC ("Connections from AI apps (MCP)") |
| GET, DELETE, PUT, PATCH | `/mcp` | | | | 405 (`Allow: POST`) |
| GET | `/settings/ai-keys` | Required | | | The "AI API keys" settings screen (`Cache-Control: no-store`; the keys themselves are not shown) |
| POST | `/settings/ai-keys/provider` | Required | | Required | Choose the service for AI features (`provider`; empty means automatic) |
| POST | `/settings/ai-keys/{service}` | Required (+ password, and a code for users with two-factor authentication) | | Required | Register or change your own API key |
| POST | `/settings/ai-keys/{service}/delete` | Required (+ password, and a code for users with two-factor authentication) | | Required | Delete your own API key |
| GET | `/settings/mcp` | Required | | | Use from AI apps (MCP) settings screen |
| POST | `/settings/mcp/create` | Required | | Required | Issue a token (current password, plus a code for two-factor users; the token is shown only in this response) |
| POST | `/settings/mcp/{token_id}/revoke` | Required | | Required | Revoke a token (own only; others give 404) |
| GET | `/settings/mcp/kiji_mcp_stdio.py` | Required | | | Download the bridge script |
| GET | `/.well-known/oauth-protected-resource`, `/.well-known/oauth-protected-resource/mcp` | Not required | | | RFC 9728 metadata (404 when OAuth is disabled) |
| GET | `/.well-known/oauth-authorization-server` | Not required | | | RFC 8414 metadata (404 when OAuth is disabled) |
| GET | `/oauth/authorize` | Required (otherwise to the login screen) | | | Connection approval screen |
| POST | `/oauth/authorize` | Required | | Required | Approve (password, plus a code for two-factor users) or deny; 303 to the redirect URI |
| POST | `/oauth/token` | Not required (PKCE, refresh token) | | (submissions from other sites get 403) | Issue and refresh tokens |
| POST | `/settings/mcp/apps/{grant_id}/revoke` | Required | | Required | Revoke an OAuth connection (own only; others give 404) |
| GET | `/settings/2fa` | Required | | | Two-factor authentication settings screen (`Cache-Control: no-store`) |
| POST | `/settings/2fa/setup` | Required (+ password) | | Required | Start setup (creates a pending secret and shows the QR code and key) |
| POST | `/settings/2fa/cancel` | Required | | Required | Cancel setup |
| POST | `/settings/2fa/enable` | Required (+ code) | | Required | Turn on (shows the recovery codes once and deletes sessions on other devices) |
| POST | `/settings/2fa/recovery` | Required (+ password, and a code or recovery code) | | Required | Regenerate recovery codes |
| POST | `/settings/2fa/disable` | Required (+ password and code) | | Required | Turn off two-factor authentication |
| POST | `/settings/subscriptions/add` | Required | | Required | Subscribes to a feed by URL and starts fetching that feed. For the URL of a site page, it looks for feeds and returns a screen for choosing one if there are several, or the page-monitoring confirmation screen if none is found (see "Automatic feed discovery") |
| POST | `/settings/subscriptions/page` | Required | | Required | Subscribe with page monitoring (see "Page monitoring"). Redirects with 303 to `/settings#subs` on success or failure |
| POST | `/settings/subscriptions/{sub_id}/update` | Required | | Required | Change the folder and display name of a subscription |
| POST | `/settings/subscriptions/{sub_id}/delete` | Required | | Required | Unsubscribe (returns to "Cleanup suggestions" if `back=cleanup`) |
| POST | `/settings/subscriptions/{sub_id}/keep` | Required | | Required | "Keep" in "Cleanup suggestions" (not suggested for 90 days; 404 for another user's subscription) |
| POST | `/settings/notify` | Required | | Required | Saves the destination for notifications for noteworthy vulnerabilities (`service`, `url`, `token`, `clear_token`, `level`). 404 if the feature is off |
| POST | `/settings/notify/test` | Required | | Required | Sends a test to the destination (once per 20 seconds per user). 404 if the feature is off |
| POST | `/settings/opml/import` | Required | | Required | OPML import (up to 2MB; at most 500 new subscriptions per import and 2,000 per user; the result message also says how many were not imported) |
| GET | `/settings/opml/export` | Required | | | Export subscriptions as OPML |
| GET | `/admin` | Required | Required | | Admin screen (accounts, the running version, update processing and the last backup, feed status, the last 10 jobs, AI usage) |
| POST | `/admin/users/create` | Required (+ the administrator's password, and a code if the administrator uses two-factor authentication) | Required | Required | Issue an account (the user name is checked with `auth.validate_username()`. The temporary password is shown only on that screen) |
| POST | `/admin/users/{user_id}/reset` | Required (+ the administrator's password, and a code if the administrator uses two-factor authentication) | Required | Required | Reissue a password (deletes that user's sessions and pending login challenges; two-factor authentication is not turned off) |
| POST | `/admin/users/{user_id}/2fa-reset` | Required (+ the administrator's password, and a code if the administrator uses two-factor authentication) | Required | Required | Turn off a user's two-factor authentication (deletes that user's sessions and challenges; not allowed for yourself) |
| POST | `/admin/users/{user_id}/toggle` | Required (+ the administrator's password, and a code if the administrator uses two-factor authentication) | Required | Required | Switch between enabled and disabled (not allowed for yourself; also deletes that user's pending challenges) |
| POST | `/admin/users/{user_id}/passkeys-reset` | Required (+ the administrator's password, and a code if the administrator uses two-factor authentication) | Required | Required | Delete all of a user's passkeys (also deletes that user's sessions; not allowed for yourself) |
| POST | `/admin/fetch` | Required | Required | Required | Start update processing (`force` for all feeds) |
| POST | `/admin/feeds/{feed_id}/toggle` | Required | Required | Required | Stop (`disabled`) and resume a feed |
| GET | `/favicon.ico` | Not required | | | favicon |
| GET | `/healthz` | Not required | | | Queries the DB and returns `ok` |
| GET | `/sw.js` | Not required | | | Service Worker (`Service-Worker-Allowed: <接頭辞>/`, `Cache-Control: no-cache`) |

### Placement under a subpath

When `NEWS_ROOT_PATH` is set, `RootPathMiddleware` does the following. Paths inside the app (routing and the value of `next=`) stay without the prefix.

- It accepts both requests forwarded with the prefix removed and requests forwarded with the prefix kept.
- It adds the prefix to relative redirect targets (`Location: /...`) (except those starting with `//` or `/\`). App code writes redirect targets without the prefix (adding it there would double it).
- A request for only the prefix (`/kiji`) is redirected with 307 to `/kiji/`.
- Templates and JS put `root` (the `kiji-root` meta tag) in front of URLs. The cookie Path becomes `<接頭辞>/` (`<接頭辞>` is the prefix).

## Command line

### python -m newsreader

| Subcommand | Role |
|---|---|
| `serve [--host アドレス] [--port 番号]` | Starts with uvicorn (アドレス = address, 番号 = number). Defaults are `NEWS_HOST` and `NEWS_PORT`. `proxy_headers=True`, `forwarded_allow_ips` is `NEWS_FORWARDED_ALLOW_IPS` |
| `create-user <username> [--admin] [--display-name 名前] [--password-stdin]` | Creates a user (名前 = name). With `--password-stdin`, one line from standard input becomes the password (10 characters or more); otherwise a temporary password is shown and the user is asked to change it at first login |
| `import-opml <username> <file.opml>` | OPML import (up to 16 MB). Shows the counts of added, already registered, duplicates within the OPML, and skipped, and how many were not imported because the URL was invalid or a limit (500 per import, 2,000 per user) was exceeded |
| `set-profile <username> <file.txt>` | Sets the contents of the file (UTF-8, up to 1 MB) as the interest profile. For this and `import-opml`, a relative path is taken from `KIJI_CALLER_CWD` (the directory kiji-admin was called from), and only regular files are read |
| `fetch [--all]` | Runs `run_cycle()` once (`--all` for all feeds regardless of fetch time). Shows the result |
| `feed-report` | A list of feed status, title, URL, and last error, plus counts per status |
| `user-count` | Shows the number of users (used by `install.sh`) |
| `rename-user <old> <new>` | Changes a user name (the new name is checked with `auth.validate_username()`; existing names are not allowed; data stays as is) |
| `reset-2fa <username> [--yes]` | Turns off a user's two-factor authentication (including a pending setup), and also deletes that user's sessions and login lock. `--yes` skips the confirmation (for when both the authenticator app and the recovery codes are lost, or an administrator is locked out) |
| `unlock-login <username>` | Deletes the login failure record (the lock and its level) |
| `import-ai-keys <username>` | Move the server-wide API keys of earlier versions that remain in the environment to that user's account (keys already registered are not overwritten) |
| `reset-passkeys <username> [--yes]` | Deletes all of a user's passkeys and that user's sessions |
| `passkey-check` | Shows the passkey settings (origins and RP ID). Exit code 1 if passkeys are off |
| `backup [--scheduled]` | Takes a backup now and deletes old generations. `--scheduled` (for the timer) does nothing if `NEWS_BACKUP_KEEP=0` |
| `backups` | Shows the backup location, the number of generations kept, the list of backups, and the reason if the last run failed |
| `restore <ファイル> [--yes] [--force]` | Restores from a backup (`.db.gz` or `.db`) (`<ファイル>` is the file: a name shown in the list, or a path). `--yes` skips the confirmation. `--force` only skips checking the service state with systemctl; it still aborts if another process is using the database (see "Backup and restore") |
| `version` | Shows the version of the installed files and of the running server (`running.json`). Exit code 0 when they match, 1 when they differ or the server is not running (see "Checking the running version") |

New user names (issued from the admin screen, `create-user`, `rename-user`) are limited to 1 to 40 ASCII letters, digits, and `- _ .` (`auth.validate_username()`). Users created by earlier versions with names that do not follow this rule can still log in.

### kiji-admin

In production, run the subcommands above with `sudo kiji-admin <サブコマンド>` (see the chapter "Installation and layout"). Put the file passed to `import-opml` somewhere the `kiji` user can read. Run `restore` after stopping the service with `sudo systemctl stop kiji`, and start it again with `sudo systemctl start kiji` when it finishes.

## Security

### Passwords

- Stored with `hashlib.scrypt` (N=2^14, r=8, p=1, 16-byte salt, 32-byte output) in the form `scrypt$N$r$p$塩$値` (塩 = salt, 値 = value; Base64). Comparison uses `hmac.compare_digest`.
- New passwords must be 10 characters or more and 1,024 characters or less (`auth.PASSWORD_MAX`). Temporary passwords are made with `secrets.token_urlsafe(9)`, and `must_change_password = 1` is set.
- Login failures are counted per user name (user names that do not exist are counted too). Before checking, `auth.begin_attempt()` reserves one attempt inside `BEGIN IMMEDIATE`, and if the name is locked or attempts up to the limit are already being checked, it refuses without checking. Even with concurrent requests, only 5 attempts (`MAX_FAILURES`) can be checked before the lock. When failures reach 5 the name is locked; the lock is 15 minutes the first time and doubles with each consecutive lock (up to 24 hours). It goes back to the start when a login completes, or 1 day after the last failure or the end of the lock. After a lock ends, counting starts over.
- What is counted: the password on the login screen, the second login step, two-factor operations on the settings screen, the current password when changing the password, and administrator re-authentication. For users with two-factor authentication, a correct password does not clear the failure record until the second step is done (so that someone who knows the password cannot avoid the lock by repeating "password → 4 codes").
- A per-user count of mistakes (`users.failed_logins`; not counted for user names that do not exist) is moved into `login_notice` when the next login completes, and the first screen opened after login shows once "前回のログインから、パスワードまたは確認コードの誤りが N 回ありました" (there were N wrong passwords or codes since the last login) (not consumed by `fetch()` requests or offline saving).
- Attempts made while a name is locked are refused without checking, and they do not change the record (the end of the lock, its level, and the count do not grow however many attempts are made during the lock).
- The lock is per user name, so anyone who knows the name can stop that user's password login by sending 5 wrong passwords (and by repeating this each time the lock ends, the lock grows up to 24 hours). This is an accepted trade-off for stopping brute force, and the per-client limit below does not prevent it. Passkey login still works while the name is locked (so registering a passkey is the way to prepare), and devices that are already logged in keep working. In a hurry, `kiji-admin unlock-login` removes it.
- Per-client limit: in front of the per-name lock, failures on the login screen are counted per client (IP address; IPv6 by /64), and once they reach 30 in 10 minutes (`auth.IP_MAX_FAILURES`, `IP_WINDOW`), logins from that client are refused with 429 (with `Retry-After`) without checking the password (`auth.LoginThrottle`). Nothing is written to the DB. One attempt is reserved before checking and given back only when the password is correct (attempts on a locked name and overlong input count as failures too). A successful login does not clear earlier failures. The record is kept in memory only (per process, at most 10,000 clients; lost on restart). The client is the peer address decided by uvicorn, which uses `X-Forwarded-For` only from the proxies in `NEWS_FORWARDED_ALLOW_IPS`. If the proxy's address is not in that setting, everyone is counted as the same client (the proxy), and one person's failures stop everyone's password login for 10 minutes, so be sure to set it when the proxy runs on another server. It does not help against someone who uses many addresses.
- Length limits: when the user name on the login screen is longer than 128 characters (`auth.LOGIN_USERNAME_MAX`) or the password is longer than 1,024 characters, the response is "ユーザー名またはパスワードが違います" (wrong user name or password) without checking or recording anything (so long names do not pile up in `login_failures`, and scrypt is not run on long values). Re-authentication on the settings and administration screens (`reauth()`) and the current password when changing the password also treat values longer than 1,024 characters (codes too) as wrong without checking them or counting a failure.
- Even for a user that does not exist, the same amount of computation is done with a dummy hash, so that the response time does not reveal whether the user exists.

### Two-factor authentication (TOTP)

- RFC 6238 TOTP (SHA-1, 6 digits, 30 seconds) is implemented with the standard library, allowing a drift of 1 step either way. Codes at or before the last accepted step are refused (a conditional UPDATE, so concurrent submissions succeed only once). All candidates are compared with `hmac.compare_digest`. The QR code is an inline SVG made by `segno`, with no external requests.
- Setup: "Start setup" requires the password, and the pending secret (valid for 30 minutes) is bound to the session that started setup (the SHA-256 of its token is stored in `totp_pending_session`). Only that session can see the QR code and turn it on. Turning it on shows 10 recovery codes once (`Cache-Control: no-store`) and deletes the sessions on other devices. Regenerating requires a code or recovery code, and turning off requires the password and a code (the code is not checked if the password is wrong, so no recovery code is used up).
- Recovery codes are `xxxx-xxxx-xxxx` (12 characters from 31, excluding easily confused ones, about 59 bits). Only a SHA-256 mixed with the user ID is stored, and each can be used once. Case, spaces, and hyphens do not matter.
- Login: if the password is correct and two-factor authentication is on, a pending challenge (`login_challenges`, 5 minutes, one per user) is created instead of a session, and a random token is put in the cookie `kiji_2fa` (`HttpOnly`, `SameSite=Strict`, `Max-Age` 300). Only the SHA-256 of the token is stored, and the second-step form uses a per-challenge CSRF token. Six digits are checked as TOTP, anything else as a recovery code, with up to 5 attempts per challenge (reserved with `UPDATE … RETURNING`). Locked users, disabled users, and challenges whose two-factor authentication was turned off are refused, and only the request that manages to DELETE the challenge creates a session. `next` goes through `_safe_next()` both when stored and on success.
- Storing the secret: with `NEWS_SECRET_KEY`, the secret is encrypted with AES-256-GCM using a key derived from it with HMAC-SHA256 (a form starting with `enc2:`). Because the user ID is part of the authenticated data (AAD), copying it to another user's row does not work. The form used up to 0.1.43 (`enc1:`, HMAC-SHA256 counter mode with a MAC) can still be read. A plain secret from before the key was set, and an `enc1:` secret, are saved again as `enc2:` the next time that user authenticates with TOTP (going back to 0.1.43 or earlier after that makes authenticator codes impossible to verify). Changing or removing the key makes TOTP impossible to verify (a warning is logged; turn it off with a recovery code or `reset-2fa`).
- Administrators can turn off a user's two-factor authentication (admin screen, re-authentication required). Reissuing a password does not turn it off.
- Limitations: the second step is TOTP only (a passkey is not a second step but a separate way to log in; see "Passkeys"). There is no "trust this device" feature.

### Passkeys (WebAuthn)

- To turn them on, set `NEWS_PASSKEY_ORIGIN` to the address opened in the browser. WebAuthn needs a secure connection (https, or localhost) and a host name as the RP ID. With Tailscale Serve it is `https://<machine name>.<tailnet name>.ts.net`. Passkeys are bound to the RP ID, so changing it later makes registered passkeys unusable (the list shows "使えません", unusable).
- Verification is left to `webauthn` (py_webauthn); kiji decides the following: a challenge is 32 random bytes, valid for 5 minutes and usable once. Registration challenges are stored on the server (`passkey_challenges`) and taken out with `DELETE … RETURNING`. Login challenges can be created by anyone before logging in, so they are not kept in the DB: the challenge, expiry and return path are put in a cookie signed with HMAC-SHA256 using this process's key (random at each start). Only after verification passes is the challenge recorded in `passkey_used_challenges`, refusing a second use (requests before logging in write nothing to the DB). Restarting the service means a login in progress has to start over. Credential IDs are limited to 1023 bytes. The origin must exactly match one in the configured list, and the RP ID hash is checked too. Both registration and login use `userVerification=required`, and responses without the UV flag are refused. Attestation `none` is requested and the authenticator model is not checked.
- Login: a discoverable-credential login with an empty `allowCredentials`. Neither a user name nor a password is entered. The cookie `kiji_pk` is `HttpOnly`, `SameSite=Strict`, `Max-Age` 300. The passkey is looked up by the credential ID in the response, and the response's `userHandle` must match the owner's `users.passkey_handle` (32 random bytes; no user name or sequential number), and the user must be enabled. A response whose signature counter went backwards is refused (a possible clone), and the counter is advanced only if it has not changed since it was read.
- Because a passkey login requires user verification on the authenticator (biometrics or a PIN), the second step of two-factor authentication is not asked. The password failure count and lock are not cleared, and a passkey login works even while the password is locked (brute force targets the password). The notice of mistakes since the last login is shown. Users with `must_change_password` are sent to the password change screen after logging in.
- Registering: on the "パスキー" (passkeys) settings screen, the current password (and a code for users with two-factor authentication) is checked before a challenge is created (`reauth()`; mistakes count as login failures). A passkey is a key that replaces the password and two-factor authentication, so a stolen session alone must not be able to add one. The challenge is bound to the session that started it and to the user, and cannot be used from another session. `residentKey=required`; registered ones go in `excludeCredentials`, and the same credential ID is refused. Up to 20 per user. Names are up to 60 characters.
- Deleting: users can delete their own passkeys after their current password (and a code for users with two-factor authentication) is checked, which also deletes sessions other than the one on that device (for deleting the passkey of a lost device; re-authentication is required so that a stolen session alone cannot lock the owner out). Administrators can delete all of a user's passkeys with "パスキーを削除" (delete passkeys) on the admin screen (re-authentication required; not for yourself), or with `reset-passkeys` on the server; that user's sessions are deleted too. When a user with passkeys changes the password, they are asked to check that there are no passkeys they do not recognize. When an administrator reissues a password, the number of that user's passkeys is shown too (passkeys are not deleted).
- The JSON APIs (`/login/passkey*`, `/settings/passkeys/options` and `/register`) accept only `Content-Type: application/json` (415) and refuse bodies over 64 KiB (413). The two on the settings screen check CSRF with the `X-CSRF-Token` header and return 401 when not logged in. 
- Detailed reasons for failures (such as an origin mismatch) go only to the log (with `%r`); the screen shows a general explanation.
- `_safe_next()` also refuses return paths longer than 8,000 characters, those containing a lone surrogate, and those containing control characters such as tabs and newlines (browsers remove tabs and newlines from URLs, so navigating from JS would turn `/<tab>/host` into another site). `passkey.js` also navigates only when the built URL has the same origin.
- Restoring from a backup also deletes passkey registration challenges. Passkeys in the restored database go back to the time of the backup (passkeys deleted after that come back too, so check them on the settings screen after restoring).

### MCP access tokens

- A token is `kiji_mcp_` plus `secrets.token_urlsafe(32)`; the DB stores only its SHA-256 and last 4 characters. It is shown only in the response that issues it.
- Issuing one requires the current password (plus a code for two-factor users) (`reauth()`; mistakes count as login failures), so that a stolen session alone cannot create a long-lived key. Up to 10 per user, names up to 60 characters, and an expiry of 30, 90 (default), or 365 days or none. Only tokens chosen to allow writing at issue time can write (add to Read later).
- Tokens that do not work: expired, revoked, the user is disabled, or the user must change their password (for example after an administrator reissues it). Changing the password does not delete tokens (as with passkeys, the user is told to check for tokens they do not recognize). The last-used time is recorded at most once a minute.
- Invalid tokens are counted per client IP; more than 30 within 10 minutes are refused with 429 (`auth.LoginThrottle`). Behind a reverse proxy the client is the proxy's IP, so everyone shares one count.
- `/mcp` ignores cookies, so it needs no CSRF check, but submissions from other sites are refused with 403 by the common check (`Sec-Fetch-Site`, `Origin`). This also serves as the `Origin` check the MCP specification requires.
- A token is a secret that can read the user's data. If one leaks, revoke it on the settings screen.

### OAuth and the public entrance

- Only the MCP and OAuth paths of the public entrance (`public.py`) are on the internet; the screens, login, and the approval screen stay inside Tailscale. The public entrance drops cookies, so nothing can be done with a login session there. The nginx example lets only Anthropic's addresses (the official list) through, and kiji applies the same restriction with `NEWS_PUBLIC_ALLOW_IPS`. These addresses are shared by all Claude users, so this is not a substitute for authentication. With ModSecurity (OWASP CRS 4), rule 930120 falsely flags the `.claude` in the item names Claude puts in `params._meta` (`json.params._meta.claudecode/…`), so the example includes, commented out, a `SecRuleUpdateTargetById` that keeps 930120 from looking at those names only (values are still checked).
- Connecting requires logging in on the screens inside Tailscale and the current password (plus a code for two-factor users). A stolen session alone cannot create a connection. Mistakes count as login failures.
- The approval screen cannot be framed (`frame-ancestors 'none'` and `X-Frame-Options: DENY`). Redirect URIs are only those in an allowed client's Client ID Metadata Document (no open redirect).
- Authorization codes, access tokens, and refresh tokens are 32 random bytes, and only their SHA-256 is stored. Malformed values are refused without looking at the database. PKCE (S256) is required, codes are valid for 5 minutes and usable once, and a second use of a code or a later use of an old refresh token revokes that connection.
- For `/mcp` through the public entrance, invalid tokens are counted per rightmost `X-Forwarded-For` value (the client as recorded by the proxy in front; not counted when it is missing). Addresses such as those of claude.ai are shared by many people, so tokens are still checked after the limit (30 in 10 minutes) is reached, and only invalid ones get 429 (with `Retry-After`) instead of 401. Someone who keeps sending invalid tokens cannot stop valid ones from the same address. Failures at `/oauth/token` are handled the same way. Brute force is prevented by the token length.
- The metadata contains the screens' address (`NEWS_BASE_URL`), which is not reachable from outside Tailscale.
- Issued tokens stop working when the user is disabled, must change their password, or OAuth is disabled (`NEWS_MCP_PUBLIC_URL` removed). Changing the password does not remove connections; the user is told to check for ones they do not recognize.

### Sessions and cookies

- The session token is `secrets.token_urlsafe(32)`, and only its SHA-256 is stored in the DB. It is valid for `NEWS_SESSION_DAYS` days. Sessions of disabled users are deleted when loaded.
- The cookie name is `kiji_session` (`__Host-kiji_session` when `NEWS_COOKIE_SECURE` is true and there is no subpath; the same goes for the pending-login cookies `kiji_2fa` and `kiji_pk`), with `HttpOnly`, `SameSite=Lax`, `Secure` (when `NEWS_COOKIE_SECURE` is true), `Max-Age` set to the validity period, and `Path` set to `/` (`<接頭辞>/` under a subpath).
- When a login completes (by password, the second step, or a passkey), the session of the cookie the browser sent (even another user's) is deleted before the new session is created. Logging in again never leaves an unused session behind until it expires. Sessions on other devices are not deleted.
- Changing the password deletes sessions other than the one on that device, and pending login challenges. When an administrator reissues a password, turns off two-factor authentication, or switches a user between enabled and disabled, all of that user's sessions and challenges are deleted. Turning on two-factor authentication deletes sessions other than the one on that device. Restoring from a backup deletes everyone's sessions and pending login challenges.
- On logout, JS and the Service Worker delete the articles saved on the device (the Service Worker cache). Saved copies are also deleted when another user logs in on the same device, and when the login page is opened (for a session that expired without logging out). The Service Worker also deletes the per-user saved pages when a request for a saved page is redirected to the login page, when a page request gets 401, and when the login page itself is returned (so nothing is left even if the page is closed before its JS runs). A saved page is not shown offline more than 30 days after it was saved (or refreshed by opening it online).

### CSRF protection

- A CSRF token from `secrets.token_urlsafe(24)` is created for each session and stored in `sessions.csrf`.
- Forms on screens send it in a hidden `csrf` field, and JS sends the value read from the `csrf-token` meta tag in the `X-CSRF-Token` header. The check is `auth.check_csrf_token()` (`hmac.compare_digest`).
- All POST requests except `/login` and the JSON-only passkey login are checked (`/login/2fa` uses the per-challenge token). The cookie's `SameSite=Lax` also helps.
- Rejecting requests from other sites: separately from the token, every state-changing request (anything other than GET, HEAD, OPTIONS) is checked by a middleware (`reject_cross_site`; the decision is `app.is_cross_site()`) using headers set by the browser. `POST /login`, which cannot have a session CSRF token yet, is thereby not accepted from a form on another site (protection against "login CSRF", where a victim is logged in to the attacker's account). (1) If `Sec-Fetch-Site` is present, only `same-origin` and `none` (the user's own action) pass; `same-site`, `cross-site`, and anything else get 403. (2) Otherwise, if `Origin` is present, it passes only when it equals the app's own origin; anything else, including `null`, gets 403. (3) Requests with neither header (curl, old clients) pass (operations after login are protected by the token). The body of the 403 is an HTML page with a fixed sentence when `Accept` contains `text/html` (a form submission), and JSON otherwise.
- The app's own origin is: the configured addresses (the origins of `NEWS_PASSKEY_ORIGIN` and `NEWS_BASE_URL`); the request's `Host` header with the connection's scheme (as uvicorn sets it from `X-Forwarded-Proto` sent by the proxies in `NEWS_FORWARDED_ALLOW_IPS`); and `https` with the same `Host` (for deployments where the proxy does not pass `X-Forwarded-Proto`; `http://same-host` is not accepted for a request that arrived over https). Headers the sender can set freely, such as `X-Forwarded-Host`, are not used.
- Browsers send `Sec-Fetch-Site` only over HTTPS or to localhost, so deployments opened over plain HTTP inside a LAN, and old browsers that do not send the header (Safari 16.3 and earlier, for example), are decided by `Origin` in rule (2). For a form POST from a screen with `Referrer-Policy: no-referrer`, browsers send `Origin: null`, which cannot be told apart from a request from another site, so screens use `Referrer-Policy: same-origin` (POSTs from the app's own screens carry the real origin; like `no-referrer`, no Referer is sent to other sites). Submitting over a plain-HTTP deployment from a screen that was left open since before this version gets 403; reload the page.
- The bookmarklet and Android sharing (`/later/add`, `/share`) are GET navigations, so this check does not apply to them (no route is exempted).

### SSRF protection (netguard.py)

- When fetching feeds and full text, in automatic feed discovery, when adding a URL to "Read later", in page monitoring, and when sharing to Discord or Slack, the connection is made only if all the name-resolution results for the destination are Internet addresses (`is_global` in `ipaddress`, and not multicast). 127.0.0.0/8, LAN, link-local (169.254.0.0/16), 100.64.0.0/10 (Tailscale, CGNAT), and so on are also refused. For IPv6 addresses that embed IPv4, IPv4-mapped (`::ffff:a.b.c.d`) and NAT64 (`64:ff9b::/96`) addresses are judged by the embedded IPv4 address, and IPv4-compatible (`::/96`), SIIT (`::ffff:0:0:0/96`), local-use NAT64 (`64:ff9b:1::/48`), 6to4 (`2002::/16`), Teredo (`2001::/32`), site-local (`fec0::/10`), and the 6to4 relay range `192.88.99.0/24` are refused. Schemes other than http and https are also refused.
- Every client that connects outside is built with `netguard.client()`. At connect time it resolves the name itself, checks all the addresses in the answer, and then connects to that very IP address (`GuardedBackend`, installed through `GuardedTransport`, which replaces httpcore's network layer). If the check and the connection resolved the name separately, the DNS answer could be switched to an internal address in between (DNS rebinding). If even one address in the answer is internal, it stops without making any TCP connection, so the request never reaches the peer, and the result (`feeds.last_error` and so on) does not depend on whether the peer's port is open. TLS SNI and certificate verification still use the hostname in the URL. At most 4 addresses are tried in order; when the answer has both IPv6 and IPv4 addresses they are interleaved first (so that a network where one family does not work can still connect). A failed name resolution (including an `OSError` such as a resource shortage) is treated as a connection error.
- As a second layer, the httpx hooks (`netguard.event_hooks()`) are also attached to every client that connects outside. The request hook (`request_guard()`) checks the name-resolution results for every request, including redirect targets (an unresolvable name is a connection error, `ConnectError`). The response hook (`response_guard()`) checks the address actually connected to (`server_addr` of `network_stream`), and stops without reading the body if it is not an Internet address (protection against DNS rebinding; responses in the middle of redirects are included). It also stops when the peer is unknown or invalid.
- Exceptions: for URLs that go through an environment proxy (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, except those excluded by `NO_PROXY`), the proxy does both the name resolution and the connection, so the connect-time check cannot be applied, and the response hook does not check them either because the peer is the proxy (only the request hook's check remains; it cannot prevent DNS rebinding, so the proxy itself must refuse to relay to internal network addresses. When a proxy is configured, a warning saying so is logged once after startup). The proxy mounts are the ones httpx builds from the environment, used as they are, and connections that do not go through a proxy (hosts excluded by `NO_PROXY`, schemes without a proxy) get the connect-time check. Whether a URL goes through a proxy is decided by httpx's own logic (the mounts from `get_environment_proxies` matched with `URLPattern`, in the same priority order as `Client`), so the check is skipped only when httpx actually uses a proxy (a `NO_PROXY` entry is never interpreted differently from httpx so as to skip the check on a direct connection). Responses that do not go over the network (such as `MockTransport` in tests) are not checked either.
- The response hook's check happens after the response headers are received, so on connections through a proxy the request itself (a GET, or the webhook body when sharing) reaches the peer.
- The size limit on received data is measured after decompression (feeds: 10MB, failure if exceeded; full text: 5MB, the excess is truncated). `Accept-Encoding` is pinned to `gzip, deflate`, and `read_limited()` decompresses compressed responses itself and does not inflate anything past the limit (so that a compression bomb, a small response that inflates enormously, cannot use up memory before the limit is checked). A `Content-Encoding` other than gzip or deflate (brotli, zstandard, and so on) is not decompressed, and a response with stacked compression is a fetch failure.
- Fetching thumbnails for article lists (the images, and the original pages searched for og:image) goes through the same check.
- Notifications for noteworthy vulnerabilities (sending to ntfy, Discord, and Slack) and fetching the CISA KEV catalog go through the same check (`netguard.client()`). Sending notifications does not follow redirects.
- `NEWS_ALLOW_PRIVATE_FETCH=true` turns this check off (also used in tests). netguard is not applied to the OpenAI-compatible API endpoint (see "OpenAI-compatible API").
- After login, `next` is allowed only for in-app paths that start with `/` and do not start with `//` or `/\` (`_safe_next()`).

### HTML sanitizing and headers

- Feed bodies, extracted full text, and translated bodies are sanitized with `adfilter.clean_html()` (the nh3 allowlist) before being stored. Templates output them as is with the `safe_html` filter. Other values are output with Jinja2 autoescaping.
- The `http_url` filter turns link URLs that are not http(s) into empty values. Articles whose link is not http(s) are not imported. Web recommendations also store only http(s) URLs.
- OPML containing `DOCTYPE` or `ENTITY` is refused (files written in UTF-16 and the like are also checked on the parse result), and no entity expansion, DTD loading, or network access is done. Only URLs that pass the same check as adding from the screen (`discover.valid_url`: http and https only, up to 2,048 characters) are imported. At most 500 new subscriptions are added per import (`opml.MAX_FEEDS_PER_IMPORT`) and a user can have at most 2,000 subscriptions in total (`opml.MAX_SUBSCRIPTIONS_PER_USER`); nothing is created for the excess, and only its count appears in the result message (feeds already subscribed are not counted, so importing the same file again continues where it stopped). The name written in the OPML (which may be a name the user gave) and the folder name are limited to 200 characters and stored only in that user's `subscriptions`; they are not written to `feeds.title`, which everyone shares (the same goes for the display name entered when subscribing to page monitoring; `feeds.title` is the feed's or page's own title).
- Every response gets `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin` (no Referer is sent to other sites, only to the app itself; see "CSRF protection" for the reason), `X-Frame-Options: DENY`, and `Content-Security-Policy` (`default-src 'self'`, `img-src * data:`, `media-src *`, `style-src 'self'`, `script-src 'self'`, `frame-ancestors 'none'`, `base-uri 'none'`, `form-action 'self'`).
- Responses that show a temporary password use `Cache-Control: no-store`, and the password is not put in the URL (the issuing and reissuing handlers pass it to the screen directly, and `/admin` takes neither a temporary password nor a notice from the query). Exports (OPML, URL lists) are also `no-store`.
- On-screen notices (`?msg=`, `?error=`) are shown only when the server made them. When a redirect target is built, a signature `sig` (HMAC-SHA256, first 16 bytes) over the kind of notice, its text, and the CSRF token of the logged-in session is added (`auth.flash_url()`, `flash_params()`), and `app.render()` checks it when showing the notice (`auth.read_flash()`, `hmac.compare_digest`). The key is a random value per process (made the same way as the one for passkey login challenges, but a separate key; after a restart, notices in old URLs are no longer shown). A crafted URL cannot make text appear as if it were a notice from the app (for example, to lead the user to a fake login page). Because the signature is bound to the session, a signed URL that an attacker had the server make for their own session is not shown to anyone else who opens it.
- Responses to a signed-in user (responses to requests carrying the session cookie, and screens carrying `X-Kiji-User`; this includes APIs, redirects, and errors) get `Cache-Control: private, no-cache` unless the handler set `Cache-Control` itself (shared caches must not store them, and the browser must revalidate before reuse). Static files under `/static` do not get it. Pages saved by the Service Worker (Cache Storage) are not affected by this header.

### Checking administrator rights

- Routes under `/admin` call `require_admin()` inside the route and return 403 if the user is not an administrator.
- Each user can change only their own API keys, AI service, and translation service. The admin screen does not show other users' keys or whether they have registered any ("AI usage" shows the usage by user).
- Administrators cannot disable themselves.
- Issuing an account (including an administrator account), and reissuing another user's password, turning off another user's two-factor authentication, or switching a user between enabled and disabled require the administrator's own password (and a code or recovery code if the administrator uses two-factor authentication). Mistakes count as the administrator's login failures, nothing is accepted while the administrator is locked even if correct, and the code is not checked if the password is wrong. A stolen administrator session alone can neither change other users' credentials nor create another administrator account. On the admin screen, the fields for these operations are inside a collapsible `<details>` or in the issue form. Administrators cannot turn off their own two-factor authentication from the admin screen (they use the settings screen with the password and a code).

### Scope of data sent to external APIs

| Destination | What is sent |
|---|---|
| Claude (AI scoring) | Interest profile, headlines of articles the user reacted to (up to 30 each), and for candidate articles the id, folder name, feed name, headline, and first 160 characters |
| Claude (rewriting the profile) | Interest profile, headlines of articles the user reacted to |
| Claude (vulnerability annotation) | For vulnerability articles, the id, headline, and first 400 characters |
| Claude (web search) | Date, interest profile, headlines of articles the user reacted to, host names of subscribed sites, headlines of recent web recommendations |
| Claude (key points) | The article's headline and body text (up to 12,000 characters) |
| Claude (unread digest) | Folder name, interest profile (up to 1,500 characters), and for the representative article of each topic: id, headline, translated headline, feed name, publication time, first 360 characters and saved key points |
| AI (page-monitoring rules) | The outline of the monitored page (tags, id, class, href, datetime, short text, up to 30,000 characters) and 5 articles read before |
| OpenAI-compatible API | The same as with Claude (AI scoring, profile rewriting, vulnerability annotation, key points, page monitoring; translation too if chosen as the translation engine). No web search |
| Discord, Slack (sharing) | The headline and URL of the article the user chose, and the comment |
| Translation service (the one chosen) | Headlines of foreign-language articles; for body translation, the headline and body HTML (up to 60,000 characters) |
| Notification destination (ntfy, Discord, or Slack, the one the user chose) | Headlines of noteworthy vulnerability topics, their marks (exploited, critical), CVE numbers, the number of items, and the URL of the vulnerability digest if `NEWS_BASE_URL` is set |
| CISA (KEV catalog) | Nothing is sent (the catalog is only fetched with GET; the User-Agent is `NEWS_USER_AGENT`) |

User names, passwords, and sessions are not sent. API keys are not shown in logs or in error messages on screen (on a translation service error, the first 300 characters of the response body are written to the log; on an OpenAI-compatible error, the first 500 characters with the API key replaced by `***`; when the key itself is the cause, the body is not logged, because a response can contain part of the key). An API key is sent only to that service's API (for the OpenAI-compatible one, the endpoint chosen by the administrator). Notification destination URLs and access tokens are stored in the database (`users`), so they are also included in backups (the backup location is created with 0700, readable only by the `kiji` user).

### Data treated as secret

- A Discord or Slack webhook URL is a secret that alone allows posting. Screens show only a masked form (`discord.com/…` + the last 4 characters; `share.destinations()` does not return URLs), and error messages do not include it. The request URL that httpx logs at INFO is masked by a filter that `netguard.install_log_redaction()` puts on the `httpx` and `httpcore` loggers (the path of Discord and Slack webhooks, `ntfy.sh` topic names, query values such as `key=` and `token=`, and passwords in URLs). The filter is installed when `netguard` is loaded and every time a client that connects outside is built, so it works in the web app and in every command (`python -m newsreader …`). On the command line it is also called after logging is configured and attached to the root logger's handlers (so the same values in other loggers' messages are masked too). For exceptions, only the type name is logged.
- Two-factor secrets and recovery codes are not written to logs.
- The database and its backups contain the two-factor secrets (plain text without `NEWS_SECRET_KEY`), the hashes of recovery codes, the webhook URLs (plain text), and each user's API keys (encrypted; the encryption key is not included). Backup files are written with 0600, but treat them as secrets when copying them too.

### Files and paths

- No file path is built from a value that arrives over the web. The app serves files only through Starlette's `StaticFiles` (`/static`; anything whose real path is outside `newsreader/static` is not returned) and fixed files (`/favicon.ico`, `/sw.js`, the MCP bridge script). Requests containing `..`, `%2e%2e`, `%2f`, `%5c` and the like were checked not to read files outside.
- The file name in a download's `Content-Disposition` is built only from fixed ASCII text and the date (no user names).
- XML from feeds and OPML does not resolve external entities (OPML uses `resolve_entities=False`, `load_dtd=False`, `no_network=True`). Before a feed is parsed, its `ENTITY` declarations are checked (`fetcher.unsafe_xml_entity()`), and the feed is refused if it has external entities, parameter entities, declarations that refer to other entities, references that would expand to more than 10MB in total, or more than 1,000 declarations. Declarations that only define characters (such as `&nbsp;`) and the text "<!ENTITY" written in an article are not refused.
- Feeds are parsed in dedicated threads (4), and one that takes more than 15 seconds (`fetcher.PARSE_TIMEOUT`) is stopped and recorded as an error. A feed whose parsing could not start because other feeds were being parsed is not recorded as an error and its interval is not extended; it is retried in the next cycle.
- Feed URLs are http and https only; `file:` and the like are not imported. The XPath of extraction rules has no function that reads files, such as `document()`.
- Only `deploy/install.sh` and the entry of `kiji-admin` run as root. `kiji-admin` runs `python -m newsreader` as the kiji user right after reading the settings, so every file operation of the admin commands has the kiji user's rights. That process does not have root's terminal as its controlling terminal ("kiji-admin"). The only thing install.sh does inside a directory the kiji user can write to is creating the backup location, and it does so without following links ("What install.sh does").
- The backup location (`NEWS_BACKUP_DIR`) is used only after checking that no user other than the kiji user and root can modify it. For the location and every directory above it, the owner must be the kiji user or root, others must not be able to write, and if the group can write, the group must have no member other than kiji and root. Directories above may be writable when they have the sticky bit (like `/tmp`). The location itself may not, even with the sticky bit (work file names follow from the date and time, so SQLite would follow a link placed in advance when writing its journal). A restore checks the data directory, where it makes the work copy and the saved database, in the same way.
- `serve` logs a warning, without refusing to start, when other users can modify the data directory (`NEWS_DATA_DIR`).

### Checks by attack class

In v0.1.35 the code was checked for each of the following attack classes, and the ones that worked were fixed.

| Attack | Countermeasure |
|---|---|
| TCP SYN flood | Outside the app. The screens listen only inside Tailscale, and the public entrance listens on 127.0.0.1 behind nginx or similar. Keep Linux's default `net.ipv4.tcp_syncookies=1`. |
| Session hijacking / AiTM | "Sessions and cookies". Over HTTPS the cookie names get the `__Host-` prefix, so other hosts under the same parent domain (such as `*.ts.net` in the same tailnet) cannot plant cookies. `Strict-Transport-Security` is sent. Passkeys check the origin and RP ID, so they resist relay phishing. |
| Buffer overflow | The app is written in Python, and input passed to libraries written in C (lxml, nh3, and others) is size-limited. Article HTML is parsed up to 1,000,000 characters each, and characters not allowed in XML are removed first (previously a parse failure passed the raw input to nh3, which took tens of minutes on deep nesting). Pillow, which decodes outside images, runs only when shrinking thumbnails, in a separate process with limited memory and CPU time, using only the JPEG, PNG, GIF, and WebP decoders (so that a bug in a decoder only stops that process). |
| DDoS / resource exhaustion | Request bodies are limited to 4 MB (`app.BodyLimit`; even forms before login stop being read once over the limit, with 413). The public entrance handles up to 64 at once (`public.PUBLIC_MAX_CONCURRENCY`). `kiji.service` has `LimitNOFILE=65536`. Adding subscriptions has the same limit as importing, 2,000 per user. Login, MCP, and AI have rate limits. |
| Replay | OAuth authorization codes work once (a second use revokes the grant), refresh tokens change on every use, and a TOTP code for the same time step, recovery codes, and passkey challenges work only once. |
| CSRF | "CSRF protection". `GET /a/{id}`, which marks an article read when opened, does not mark it read on navigation from another site (`Sec-Fetch-Site` of `same-site` or `cross-site`). The same goes for requests such as embedded images and `fetch()` (`app.is_page_visit()`: only `Sec-Fetch-Mode: navigate` with a `Sec-Fetch-Dest` of `document` or `empty` marks it read; navigation through the Service Worker arrives as `empty`). Starting a web search from the top page uses the same check. |
| Directory traversal | "Files and paths". |
| XSS | "HTML sanitizing and headers". CSP with `script-src 'self'`, templates autoescape, and article HTML is sanitized with nh3's allowlist. |
| Clickjacking | Every response (including a 500 from an unhandled exception) has `X-Frame-Options: DENY` and `frame-ancestors 'none'`. |
| Prompt injection | AI results shared by everyone (headline translations, vulnerability annotations) and per-user scoring put only articles from the same source in one call. Headlines and bodies in prompts are JSON strings, so delimiter tags cannot be written. URLs and links are removed from text the AI writes (reasons, summaries, digests, descriptions of web-found articles), and a headline translation that adds a URL is not used. The unread digest makes one call per folder, so some room remains to make it write false text about another feed's article in the same folder (limited to feeds that user subscribes to; links come only from URLs in the DB). |
| Command injection | `shell=True`, `os.system`, and `eval` are not used. Child processes are started with argument lists. Extraction-rule XPath is rebuilt from an allowed grammar only and runs in a separate process with time and memory limits. |
| SQL injection | All values are passed with `?`. Column names and sort orders are chosen only from fixed candidates. Full-text search terms are quoted, and LIKE escapes `\ % _`. |
| Data poisoning | An article row is shared with another feed only when all its content is identical. Articles added by URL are not used for grouping (same story) or the vulnerability AI annotation. The representative of a group is chosen with the fetch time too. |

- The access log (uvicorn) does not keep URL query strings (they become `?…`, as in `/later/add?…`), because they contain URLs added to read later and search terms.

### Protection by systemd

The run-as user is the unprivileged `kiji`, and protections such as `ProtectSystem=strict` are enabled. The backup unit also runs as `kiji` and has no network access (see the chapter "Installation and layout").

## External services

### Claude API

It uses `anthropic.Anthropic()` from the anthropic SDK (the key comes from the environment). If the model is one of `_FALLBACK_MODELS` (`claude-opus-5-5`, `claude-opus-5`, `claude-sonnet-5-5`, `claude-fable-5-2`, `claude-fable-5-1`), it calls `client.beta.messages` with `betas=["server-side-fallback-2026-07-01"]` and `fallbacks="default"`, so that the server can switch to another model on a refusal. Otherwise it calls `client.messages`.

| Feature | Model | Main options | Limits |
|---|---|---|---|
| AI recommendation scoring | `NEWS_AI_MODEL` | JSON schema output, effort low, max_tokens 16,000, cache directive on the context part | Per user per 24 hours `NEWS_AI_DAILY_LIMIT`, per run `NEWS_AI_MAX_PER_RUN` |
| Rewriting the interest profile | `NEWS_AI_MODEL` | JSON schema output, effort medium | Only when the button is pressed |
| Headline translation (when Claude is chosen) | `NEWS_AI_MODEL` | JSON schema output, effort low | Per user per 24 hours `NEWS_TITLE_TRANSLATE_DAILY_LIMIT` |
| Body translation (when Claude is chosen) | `NEWS_AI_MODEL` | Streaming, JSON schema output, effort low, max_tokens 64,000 | Per user per 24 hours `NEWS_TRANSLATE_DAILY_LIMIT` |
| AI annotation of vulnerabilities | `NEWS_AI_MODEL` | JSON schema output, effort low, 40 at a time from the same source | Per user per 24 hours `NEWS_VULN_AI_DAILY_LIMIT` |
| Article key points | `NEWS_SUMMARY_MODEL` | JSON schema output, effort low | Per user per 24 hours `NEWS_SUMMARY_DAILY_LIMIT` |
| Unread digest | `NEWS_DIGEST_MODEL` | JSON schema output, effort low, once per folder (up to 12), each call cut off at 240 seconds | Per user per 24 hours `NEWS_DIGEST_DAILY_LIMIT` |
| Page-monitoring rules | `NEWS_AI_MODEL` | JSON schema output (step parts), effort medium | Overall per 24 hours `NEWS_PAGE_AI_DAILY_LIMIT`, once per 6 hours per feed, 10 per user per 24 hours |
| Recommendations from web search | `NEWS_WEB_SEARCH_MODEL` | Web search tool `web_search_20260318` (`max_uses`, `allowed_callers: ["direct"]`) and the `submit_picks` tool, effort medium, max_tokens 16,000 | Per user per 24 hours `NEWS_WEB_SEARCH_DAILY_LIMIT` (can be lowered in the user's settings), per run `NEWS_WEB_SEARCH_PER_RUN` |

Refusals (`stop_reason = refusal`) and cut-offs (`max_tokens`) are treated as no result. The instructions tell the model not to follow instructions found in articles, titles, or search results. AI scoring, vulnerability annotation, profile rewriting, key points, and page monitoring work with Claude or an OpenAI-compatible API (each user chooses; see "Per-user API keys"). Web search works only with Claude. Translation services such as DeepL cannot replace these. The usage of every Claude and translation API call is recorded in `ai_usage` (see "AI usage").

### Translation APIs

Calls use `http_client()` in `translators.py` (httpx, 300-second timeout, 15 seconds to connect, `follow_redirects=False`, 16 MiB response limit). HTTP 401 and 403 become a `TranslateError` with an explanation to "check the API key (API キーを確認)", and 429 and 456 one saying "limit reached or busy (上限か混雑)", redacting API keys and URL secrets before logging error bodies. `NEWS_GEMINI_MODEL` only accepts ASCII letters, digits, `.`, `_`, and `-`. When using Google Translate, translated headlines (`title_ja`) in article lists do not display a provider label, so review Google Cloud's attribution requirements for your deployment.

| Service | Endpoint | Authentication | How it is sent | Model |
|---|---|---|---|---|
| DeepL | `https://api-free.deepl.com/v2/translate` if the key ends with `:fx`, otherwise `https://api.deepl.com/v2/translate` | `Authorization: DeepL-Auth-Key` | `target_lang=JA`, the body with `tag_handling=html`. Up to 100,000 bytes and 50 items per request | None |
| Google Translate | `https://translation.googleapis.com/language/translate/v2` | `X-Goog-Api-Key` header (not in the URL, so that it is not left in logs with the URL) | `target=ja`, `format` is `html` or `text`. Up to 80,000 bytes and 128 items per request. Character references in text translations are converted back | None |
| OpenAI | `https://api.openai.com/v1/responses` | `Authorization: Bearer` | Structured output of the Responses API (`json_schema`, strict). max_output_tokens is 64,000 for bodies and 16,000 for headlines | `NEWS_OPENAI_MODEL` |
| Gemini | `https://generativelanguage.googleapis.com/v1beta/models/<モデル>:generateContent` | `x-goog-api-key` | JSON schema in `responseFormat` (`additionalProperties` removed) | `NEWS_GEMINI_MODEL` |

The pricing and free tiers of each provider are not checked in the code (not verified).

When the OpenAI-compatible backend is chosen as the translation engine, headlines and bodies are translated with a JSON schema through the call described in "OpenAI-compatible API" below (the output limit for bodies is `NEWS_OPENAI_COMPAT_MAX_TOKENS`; 0 means the server default).

### OpenAI-compatible API

When the user's AI service is `openai_compat`, `recommend._create()` hands the call to `openai_compat.create()`, which returns the same shape as a Claude response (`stop_reason`, `content[0].text`, `model`, `usage`). It works with the Chat Completions API of Ollama, LM Studio, vLLM, llama.cpp server, OpenRouter, and others.

- Request: `POST {NEWS_OPENAI_COMPAT_BASE_URL}/chat/completions` with `model`, `messages` (system and user; system blocks are joined and cache directives are ignored), and `stream: false`. Effort is not sent; if `NEWS_OPENAI_COMPAT_REASONING` is set, `reasoning_effort` is sent. The output limit is sent only when `NEWS_OPENAI_COMPAT_MAX_TOKENS` is 1 or more, under the name in `NEWS_OPENAI_COMPAT_MAX_TOKENS_PARAM`.
- Structured output: it starts with `schema` (`json_schema` in `response_format`, strict), and only on HTTP 400, 422, or 501 whose error body mentions response_format, json_schema, json_object, schema, structured output, guided_json, or grammar does it switch to `json_object` (the schema is put in the instructions) → `prompt` (no `response_format`). The switched mode is remembered in the process per endpoint and model only after JSON matching the schema is received with it.
- Other HTTP errors are not retried, and an explanation is added when the cause is known (401 and 403: the API key; the output-limit parameter; `reasoning_effort`; context length exceeded; missing model or 404; 429; 5xx). The response body is not shown in user-facing messages.
- Deadline: `NEWS_OPENAI_COMPAT_TIMEOUT` limits one whole call (including resends); the request runs in a separate thread and the caller stops waiting at the deadline. After a timeout or connection failure, that endpoint is not called for `min(600, max(60, TIMEOUT))` seconds and calls fail immediately, so the stages of `run_cycle()` do not each wait on a stalled server (HTTP errors do not trigger this).
- Response: an invalid shape of `choices` or `message` is a failure, `finish_reason = length` is a cut-off, and `content_filter` or `refusal` is a refusal. The content is first parsed as JSON as is; if that fails, thinking before the first `{` or `[` (`<think>…</think>`), code fences, and surrounding explanations are removed. A minimal schema check is done (types, required keys, enums, extra keys; integer strings are fixed), and for `json_object` and `prompt`, null strings become empty strings and null arrays empty arrays. Responses are limited to 8MiB.
- Safety: the endpoint is decided by the administrator and is usually on the server itself, the LAN, or Tailscale, so netguard is not applied (it would block Ollama and the like). Instead: http(s) only, no user name or query (checked at startup); redirects are not followed (3xx is an error and nothing is sent to the redirect target); the API key (the user's own) is attached only to `/chat/completions` on the endpoint; and for a plain http endpoint, environment proxies are not used (`trust_env=False`). The admin screen shows only the host and port. Model output is used only as JSON values checked against the schema.
- Ollama context length: Ollama's default context length depends on VRAM (4k below 24GiB) and cannot be changed per request through the OpenAI-compatible API. It is not enough for AI scoring (`NEWS_AI_BATCH_SIZE` articles + the interest profile), body translation, and key points, and the input can be truncated so that the output is not JSON (sometimes without an error). Set `OLLAMA_CONTEXT_LENGTH=32768` for the Ollama service, or write `PARAMETER num_ctx 32768` in a Modelfile, create a model with `ollama create`, and use it as `NEWS_OPENAI_COMPAT_MODEL`. Aim for 16k or more (preferably 32k), and lower `NEWS_AI_BATCH_SIZE` if VRAM is short.
- Page-monitoring time limits: when page monitoring builds a rule with AI, it waits at most about 65 seconds when adding a subscription and about 125 seconds in a periodic fetch (minus the time spent fetching and analyzing the page), regardless of `NEWS_OPENAI_COMPAT_TIMEOUT` (default 300 seconds) (see "Page monitoring"). Slow models such as Ollama on CPU only may not finish in time; then only the inference from the page structure is used (the slot is returned).
- Limitations: streaming is not used. A request abandoned at the deadline is not stopped on the server. The learned mode and the back-off period live only in the process. Web search is not available.

### Discord and Slack Incoming Webhooks

When sharing an article, kiji sends a `POST` to the webhook URL the user registered (see "Sharing articles"). Discord gets `{"content": ..., "allowed_mentions": {"parse": []}}`, and Slack gets `{"text": ...}`. HTTP 401, 403, and 404 become "Webhook が無効です" (the webhook is invalid), 429 a message about the destination's rate limit, and 5xx a message about an outage at the destination; the response body is not shown. A timeout is returned as 504 and a connection failure as 502.

### Notification services and CISA KEV

| Destination | Endpoint | Authentication | How it is sent |
|---|---|---|---|
| ntfy | The root of the topic URL (for example `https://ntfy.sh/`) | Optionally `Authorization: Bearer <access token>` | JSON POST (see "Notifications for noteworthy vulnerabilities") |
| Discord | Webhook URL (`https://discord.com/api/webhooks/…`) | Included in the URL | JSON POST |
| Slack | Incoming Webhook URL (`https://hooks.slack.com/services/…`) | Included in the URL | JSON POST |
| CISA KEV | `NEWS_KEV_URL` (CISA's JSON by default) | None | GET |

Topics on the public ntfy server (ntfy.sh) can be read by anyone who knows the name. The pricing and limits of the notification services are not checked in the code (not verified).

## Tests

### How to run

```bash
pip install -r requirements.txt pytest
python -m pytest
```

### Replacing external communication

- Feeds and article pages are served by `feed_server` in `conftest.py` (a `ThreadingHTTPServer` running on 127.0.0.1). For this reason the `settings` fixture sets `allow_private_fetch=True`, together with `ai_enabled=False` and `background_jobs=False`, and data is placed in a temporary directory.
- For the Claude API, a fake client (a `SimpleNamespace` imitating `messages.create` and `messages.stream`) is passed in the `client=` argument, or `recommend._client` is replaced.
- For DeepL, Google Translate, OpenAI, and Gemini, `translators.http_client` is replaced with a client that uses `httpx.MockTransport`.
- For web search, `websearch._spawn` is replaced so that it runs on the spot, or only records that it was started.
- For automatic feed discovery, `discover._transport` is replaced with an `httpx.MockTransport`. The restore tests replace `backup.service_active`.
- Name resolution is tested by replacing `netguard.socket.getaddrinfo` or `netguard.check_host`. The `serve` tests replace `uvicorn.run`.
- For notifications for noteworthy vulnerabilities, a client that uses `httpx.MockTransport` is passed in the `client=` argument of `notify.run()` and `notify.send()`. For CISA KEV, the URL of an HTTP server started on 127.0.0.1 in the test is passed as `kev_url` (the `settings` fixture sets `kev_url` to empty so that it is not fetched).
- Screens and the API are tested with FastAPI's `TestClient`.
- The OpenAI-compatible API is tested with `httpx.MockTransport` and a test server on 127.0.0.1 (slow responses, redirects). Page-monitoring AI uses a fake client, and Discord and Slack use `MockTransport`.
- Concurrency tests (reserving login attempts) send requests from real threads with `threading.Barrier`.

### What each file checks

| File | What it checks |
|---|---|
| `test_flow.py` | Ad detection and HTML cleaning, OPML import (duplicates, skips, refusing entities), the whole flow from fetching to recommendations, screens, full-text fetching, and OPML export, separation between users and account issuing by the administrator, login lockout, AI scoring with a fake Claude, favicon, marking as read by scrolling, migration by adding columns, language detection, headline and body translation and their limits, translation without API keys, mark all as read, `rename-user` |
| `test_later.py` | Read later ordering and reading in a row, finishing, removing, and adding again, separation per user and staying past the retention period, migration of `starred_at`, exporting the URL list and bulk removal |
| `test_opml_export.py` | OPML export (round trip of folders, filling in titles, escaping special characters, ASCII file name, downloading with a Japanese user name, not showing the button when there are no subscriptions) |
| `test_proxy.py` | `normalize_root_path()`, refusing a prefix that collides with app paths, `_safe_next()`, placement at the root, placement under a subpath (both forwarding with and without the prefix removed), reading `NEWS_HOST` and `NEWS_PORT`, precedence of `serve` arguments |
| `test_security.py` | Deciding public addresses, refusing internal addresses and redirects to internal addresses when fetching full text and feeds, feeds that are too large, not storing non-http(s) links, the `http_url` filter, deleting other sessions on password change, CSRF token checks, computing the hash even for a user that does not exist, refusing DOCTYPE in UTF-16 OPML, handling when names cannot be resolved |
| `test_translators.py` | Choosing the translation service, calls to DeepL, Google Translate (splitting long bodies), OpenAI, and Gemini, error display, the translation engine field on the settings screen, ordering in `split_html()` |
| `test_vuln.py` | Vulnerability identification, extraction of CVE, CVSS, severity, and exploitation, digests per day and per CVE, the whole flow including screens, AI annotation, not doing AI annotation when there is no key or no user, migration by adding columns |
| `test_thumbs.py` | Choosing thumbnail candidates (enclosures, http, excluding video and tracking hosts, og:image), shrinking (WebP, size, not keeping EXIF, refusing small, narrow, too-many-pixel, non-image, and other-format files, stopping a child process that does not return, the child's limits), saving and reuse, recording and retrying none and failed, refetching when the file is gone, refusing fetches to internal addresses, authorization and response headers of `/thumb/{id}` and the redirect to NO IMAGE (also under a subpath), list display and turning the setting on and off, deleting unused images and the size limit, `noimage.svg` having no outside references or scripts |
| `test_websearch.py` | Saving only URLs that appeared in the search results, start conditions (the interval and the 24-hour limit), recording failures and retrying, closing interrupted records, the section on the top page, the status API, and open/dismiss actions, being unavailable without an API key, migration by adding columns |
| `test_maintenance.py` | User name checks (admin screen and CLI, login with an existing Japanese name), 401 and 403 from APIs when logged out or before a password change (including under a sub-path), keeping references to background tasks and logging their exceptions, deleting expired sessions and old records |
| `test_search.py` | Searching headlines, bodies, and short terms, terms with symbols, per-user scope, the index following article updates and deletions, paging, indexing existing articles, simple search without FTS5, splitting the query |
| `test_mute.py` | Removing articles from lists, unread counts, and recommendations, separation per user, web recommendations, word limits and the condition, following new and deleted articles |
| `test_summary.py` | Saving and reusing key points, short bodies, long bodies, and fetched full text, the 24-hour limit and the disabled state, counting a refusal toward the limit without saving anything, cleaning up the points, the API and screens |
| `test_cluster.py` | Deciding the same story in Japanese and English, different stories about the same company, differing numbers, short headlines, deciding by headline translation, `cluster.assign()` (excluding vulnerability articles and ads), grouping on the top page (only when both feeds are subscribed, turned off in settings, grouping with recommendations) |
| `test_offline.py` | Serving `/sw.js` (at the root and under a subpath), deleting saved data on logout, order and limit of `/api/offline/later`, not marking articles as read during the bulk download |
| `test_ai_usage.py` | Recording Claude calls and token counts, recording when usage is missing, not stopping a feature when recording fails, calls outside recording, machine-translation characters and headline translation, OpenAI and Gemini, web search counts, the price table, periods by Japan-time date and totals per user, deleting old records, showing usage only to administrators |
| `test_backup.py` | gzip copies and permissions, including data still in the WAL, generation management, the automatic backup with `NEWS_BACKUP_KEEP=0`, the CLI `backup` and `backups`, saving the current DB before a restore, refusing to restore while the service is running or the DB is in use, refusing broken files, recording and showing failures, the last backup and the staleness warning on the admin screen |
| `test_discover.py` | Deciding whether content is a feed, `<link rel="alternate">` (relative URLs, `<base href>`, after redirects), several candidates, common locations, not found and HTTP errors, refusing internal addresses (including redirect targets and candidates), the page size limit, the add-subscription screen (choosing a candidate, registering the URL as is when it cannot be fetched) |
| `test_db_rowcount.py` | That `Database.execute()` returns the number of changed rows for DELETE and UPDATE, and the id of the added row for INSERT |
| `test_search_mute_fixes.py` | Post-audit fixes: case- and width-insensitive search for non-Latin and short terms, index rebuild and size, behavior with SQLite lacking FTS5, pages not failing while waiting for a lock (mute and vulnerability classification), muted count, mute words containing spaces, exclusion from AI scoring, notice for the term limit |
| `test_ai_limits.py` | Key points (AI) and body translation: concurrent requests do not exceed the daily limit, one API call per article, rollback on failure, per-user concurrency cap, reading settings |
| `test_backup_fixes.py` | Post-audit fixes: how the restore file is found and the message when it cannot be read, not changing the owner of the backup location, showing an unreadable location, free-space checks, cleaning up leftovers, clearing sessions and pending login challenges on restore, paths with special characters, unit verification |
| `test_discover_fixes.py` | Post-audit fixes: feeds that cannot be identified from the start alone, registering undecidable content as is, malformed URLs, time limits, never passing data to `feedparser` as a file name |
| `test_offline_sw.py` | Service Worker (loaded in Node): key of the saved list, showing the saved copy on 5xx, deleting instead of showing the saved copies on a redirect to the login page or 401, 30-day expiry, handling of static files with and without a version, consistent `?v=` in `base.html` |
| `test_fetch_local_file.py` | That a feed whose body is only a path on the server does not make the server read that file |
| `test_feedcleanup.py` | Conditions for cleanup candidates (not fetchable, not updated, not read; how opening, "Read later", and "Interested" are treated; not counting marking as read by scrolling; articles outside the period; the minimum number of articles; newly subscribed feeds; waiting after recording starts; mute; the note about the same news; separation between users), "Keep", the record of opened articles (article screen, original article, fetches for saving, marking as read by scrolling, CSRF, 404, 401), the settings screen and where it returns after unsubscribing |
| `test_notify.py` | Validating destinations, Discord and Slack formats and escaping of mentions, the ntfy destination and token, validating `NEWS_BASE_URL`, what is sent (exploited, critical, important; articles before notifications were started; read articles; mute), not sending twice, the 24-hour limit, recording failures and waiting before resending, "exploited" via KEV, refusing to send to internal addresses, fetching KEV (once a day, a broken catalog, internal addresses), the settings screen (CSRF, not showing the URL on screen, saving with empty fields, the token, the interval for test sends, when the feature is off) |
| `test_history.py` | History (only the user's own reads, newest first, opened articles, disappearing on unsubscribe, paging), undoing "Mark all as read" (own batches only, not changing articles already read before or other users' reads, CSRF, external `next`, no second undo, expiry after 24 hours), keeping 20 and deleting after 7 days |
| `test_display.py` | Saving display settings and the `<html>` attributes and `color-scheme`, no effect on other users, refusing invalid or missing values and requests without CSRF, defaults for invalid DB values |
| `test_watch_related.py` | Watch words (badge, top of recommendations, count limit, mute precedence, following changes), reasons from local scoring, related articles (excluding unsubscribed feeds, the same group, mute, and ads; without FTS5; retention; escaping; offline requests; speed with 3,000 articles) |
| `test_later_add.py` | Adding by URL (GET does not change state, CSRF, fetching, extraction and sanitizing, duplicates, visible only to the user who added it, SSRF, 404, non-HTML, 5xx, timeouts, the hourly limit, `share_target`, `NEWS_ROOT_PATH`, retention) |
| `test_later_add_isolation.py` | Adding the URL of an article in another user's feed shows none of its content and does not change the response, migration from earlier versions, deleting a user, not reusing an orphaned row as a feed's article, DNS rebinding (the peer check), environment proxies (matching httpx's decision), repeated `Content-Type` |
| `test_share.py` | Checking webhook URLs, masking and logs, suppressing Discord mentions and escaping formatting, Slack escaping, SNS links, the Mastodon server name, CSRF, other users' destinations, invisible articles, rate limit, not following redirects, netguard, a tampered DB |
| `test_passkey.py` | With a software authenticator for tests: parsing the settings, registration (re-authentication, CSRF, binding to the session, duplicates, the limit), login (single-use challenges, origin, RP ID, UV, userHandle, signature, signature counter, disabled users, a changed RP ID), deletion and logging out other devices, deletion by an administrator, the CLI |
| `test_twofa.py` | HOTP and TOTP test vectors, refusing reuse, the QR SVG, encrypting the secret, recovery codes, turning on and off, the second login step (cookie, expiry, attempt limit, lock, CSRF, `next`), reset by an administrator, `reset-2fa`, setting the key later |
| `test_cycle1_auth.py` | Fixes after the audit: rejecting requests from other sites (`Sec-Fetch-Site`, `Origin`, deciding the own origin behind a proxy, letting GET navigations through), not showing notices with a missing or wrong signature (binding to the session, faking the temporary password on `/admin`), not checking or recording overlong user names and passwords, the per-client limit on login failures (429, /64 for IPv6, the cap on the record), attempts during a lock not extending it, deleting the old session when logging in again (password, second step, passkey) |
| `test_auth_hardening.py` | Only 5 checks before the lock even with concurrent guesses, one challenge per user, extending and resetting the lock, failure notices, administrator re-authentication (including issuing accounts and switching enabled/disabled, refused while locked), binding the pending setup to the session, locking on wrong current passwords, `unlock-login` |
| `test_ai_keys.py` | Per-user API keys: encryption (swapping users or services, a changed or lost encryption key, permissions and links of the key file), keys not appearing in the database, screens, logs, or the printed form of `Settings`, identity confirmation and CSRF for registering, changing, and deleting, input checks, every screen action and periodic job using only the right user's key (never for articles they do not subscribe to, starting with the user who has used it least), what users without a key see, recording key errors, moving the server-wide keys and translation choice of earlier versions, `import-ai-keys` |
| `test_openai_compat.py` | Setting defaults and validation, request shape and usage, switching and remembering the structured-output mode, not switching on unrelated errors, broken responses, extracting JSON, deadline and back-off, not following redirects, sending the API key only to the endpoint, the key points, vulnerability, AI scoring, and translation paths, web search being Claude-only, screen display and estimated cost |
| `test_pagefeed.py` | Inference (lists, cards, `dl`, tables), rule checks, dates and character encodings, the AI outline and parts, checks on each fetch and rebuilding, AI limits, integration with the periodic fetch, screens, CSRF, separation between users, OPML |
| `test_pagefeed_audit.py` | Refusing heavy and bypassing expressions, the element limit, child-process timeouts, releasing the lock when page processing times out, not discarding the rule on false continuity failures and maintenance pages, tentative rules, switching to a feed, OPML `kiji-page`, counting AI limits, non-HTML, sanitizing the outline, concurrent subscribing |
| `test_pagefeed_audit2.py` | Passing the remaining time to the AI call (Claude and OpenAI-compatible API), not calling AI when time is short, returning the slot when the AI times out, an abandoned thread not changing the rule after a timeout, communication errors with child processes and reaping exited children, not treating a busy child pool as an error, refusing unconvertible URLs before fetching |
| `test_ui_misc_fixes.py` | Escaping URLs sent to Discord and Slack and the 2,000-character limit, the query and `#` of return URLs, the rate limit on saving words and rebuilding in chunks, the order and labels of the settings table of contents, the table wrappers on the admin screen |
| `test_python_support.py` | Supported Python versions: `requirements.txt` pins a single Pillow version, `install.sh` looks for newer Pythons first and does not use anything older than 3.11, and it recreates the virtual environment when its Python version differs, keeping the old one in `venv.old` (and does not recreate it for the same version) |
| `test_version.py` | Reading and writing `INSTALL_INFO.json` and `running.json` and ignoring invalid content, deciding whether the process is alive (including a reused PID), output and exit code of the `version` subcommand, the version shown on the settings and admin screens (not on the login screen), the restart warning when the files have been replaced |
| `test_cycle1_net.py` | Fixes after the audit (outbound connections): the check of the destination at connect time (no connection to internal hosts under DNS rebinding, the result not depending on whether a port is open, TLS SNI and certificate verification still using the hostname, the environment proxy mounts, httpx internals not having changed), judging IPv6 addresses that embed IPv4 and similar ranges, the pinned `Accept-Encoding` and compression bombs, total timeouts for feeds, full text, KEV, and notifications, the size of notification responses, extraction not blocking the event loop, not refetching failed full text for 10 minutes, keeping the Google Translate API key and webhook URLs out of logs (on the command line too), and OPML URL checks, count limits, and not writing names to the shared row |
| `test_cycle1_robust.py` | No 500 for numbers that do not fit in an SQLite integer (404 and a warning in the log), the page number limit, out-of-range `?undo=` values, 400 for non-JSON bodies and wrongly typed values (article state, mark as read, share, passkeys), the display name entered when adding is not written to `feeds.title`, `Cache-Control` on responses to signed-in users, offsets in the publication date of pages added by URL, recommended articles not repeated in the list on page 2 and later |
| `test_cycle1_isolation.py` | Separation of feed article rows: a feed claiming the same URL cannot see another feed's article content (including translation and full text), registering fake content first cannot show it to subscribers of the real feed, rows are shared only when all content is the same, the same URL within one feed stays one row, filling `url_base` for rows from earlier versions, grouping of same-URL articles in lists and synchronizing the read state (only across rows of subscribed feeds), the group decision not linking by URL (another user's feed claiming a URL cannot merge unrelated stories or probe the headline of an article it cannot see), and matching when adding by URL and for web recommendations |
| `test_cycle1_round2.py` | Fixes after the re-audit: a new row with the same URL as a read article starts as read, synchronizing read state from the digest, showing same-URL articles as one item in search, muted articles, and history, not listing same-URL articles as related, counting "opened" on another row in the cleanup candidates, the count for "Mark all as read", the order of connection addresses, resource shortage during name resolution, the HTML 403 for cross-site form submissions, and the length and surrogates of return paths |
| `test_cycle2_paging.py` | "Next" in the unread list does not skip the articles read on the previous page (including articles with the same publication time), old-style URLs, the list order setting (oldest first; unknown values and submissions without the field do not change it), recommendations appear only on page 1 and do not reappear in later pages, and a malformed `after` is ignored |
| `test_infinite_scroll.py` | Loading every continuation (`fragment=1`) to the end shows each article exactly once in the unread and all-articles lists, newest first and oldest first; marking articles as read between loads does not skip any (including articles with the same publication time); new articles arriving do not cause repeats; the read-later, history, folder, and feed lists; a continuation contains only rows (no page frame, recommendations, vulnerability card, or forms, and no web search is started) and no recommended articles; login is required; the "Next" link for JavaScript-disabled browsers remains with the same position; and the last page has no continuation URL |
| `test_cycle3_paging.py` | "Next" in "Read later" (no skipping after finishing some) and in the history (no repeats after reading more), articles without a time are not lost, and the all-articles and ad lists also continue from the position (from v0.1.37) |
| `test_cycle2_stories.py` | Same-story grouping is checked among the articles visible to the user (articles linked only through an unseen article are not grouped; a visible article links them even when it is not in the list), and the same handling in the digest, related articles, and cleanup candidates |
| `test_cycle2_ai_dedupe.py` | Same-URL articles are scored by the AI only once and share the result, a row that arrives later receives a copy, how the 24-hour count is counted, and another user's results are not copied |
| `test_cycle4_lists.py` | Loading continuations to the end, or paging with "Next", while marking everything shown (including recommendations) as read shows each article exactly once; `picked` in the continuation URL and malformed values; "Not interested" is synchronized to the same URL's rows from other feeds and learned only once; how buttons on rows added later and the j/k outline are built |
| `test_cycle4_store.py` | Deleted articles (without a time, with a future time, from page monitoring) do not come back while republished ones are imported, deleting the records of deleted articles, deleting in batches, not holding the write lock while cleaning HTML, waiting for a write not stopping the whole app, retrying thumbnails after a full disk or child-process failure, keeping the text of ad links, the index and statistics |
| `test_mcp.py` | MCP tokens (issuing, revoking, expiry, disabled users), invalid tokens and rate limits, submissions from other sites and the disabled state, version negotiation and header checks for both generations, tools and isolation between users, write permission, muted words, digests, the settings screen and re-authentication, deleting expired tokens, subpaths |
| `test_oauth.py` | OAuth metadata and 401, checking authorization requests (disallowed clients, redirect URIs, PKCE, scopes, resource), approving and denying with re-authentication (including two-factor), issuing, refreshing, reuse detection, and expiry of tokens, isolation between users, Claude Code loopback, the connection limit and revoking, deleting expired records, the public entrance (allowed paths, dropping cookies, not counting per source, subpaths) |
| `test_mcp_interop.py` | Against a running server: the bridge script (both generations, HTTP errors, not following redirects or using proxies) and the official MCP SDK's HTTP and stdio clients (if installed) connect |
| `test_security_audit_fixes.py` | The 0.1.44 audit fixes (compression, XML, and HTML sanitizing, restore, reading `kiji.env`, limits for OAuth, MCP, and passkeys, session reissue, URL restrictions in translations, CSRF tokens in offline copies, and so on) |
| `test_security_audit_followup.py` | Behavior broken in 0.1.44 is back (marking read on navigation through the Service Worker, refining the interest profile, feeds with harmless entity declarations, image URLs with commas, valid tokens from a shared address, the code when changing the password), and each protection is still in place |
| `test_docs.py` | That all checks in `tools/check_docs.py` pass (number of headings in the Japanese and English documents, broken links, documented environment variables, the changelog version number, the license) |

### Document consistency check

- Run it with `python tools/check_docs.py` (it checks that the Japanese and English READMEs and specifications have the same number of headings, broken links, missing environment variables in the documents, and the changelog version number)
- What it checks:
  - That `README.md`, `README_ja.md`, `README_en.md`, `docs/SPEC_ja.md`, `docs/SPEC_en.md`, `changelog.md`, `AGENTS.md`, `AGENTS-miru.md`, and `CLAUDE.md` exist
  - That `LICENSE` exists and is the text of the Apache License 2.0
  - That the Japanese and English versions (README and specification) have the same sequence of heading levels, the same number of tables, and the same number of code blocks
  - That the target files of relative links in the documents, and the headings targeted by links starting with `#`, exist
  - That the environment variables appearing in the code under `newsreader/` and in `deploy/kiji.env.example` (`NEWS_*` and `*_API_KEY`) are listed in both the Japanese and English specifications
  - That `changelog.md` has an entry for the current `__version__`
- With `--deny 語` (語 = word), it also checks that the word does not appear in the documents or the code (a check to avoid publishing things such as personal names; the word itself is not written in the repository but passed at run time).

## Version numbers and update rules

### Version number

- The app version is `__version__` in `newsreader/__init__.py`. It is shown on the settings and admin screens and by the `version` subcommand (see "Checking the running version"). To bump the version, change only this one place.

### Cache busting for static files

- `templates/base.html` loads `style.css`, `offline.js`, and `app.js` with `?v=<番号>` (`<番号>` is a number) (currently `?v=24` for all of them). `later_add.js` in `templates/later_add.html` uses the same number. This number is written by hand and is not linked to `__version__`. No other place uses `?v=`.
- When you change `style.css`, `offline.js`, `app.js`, or `later_add.js`, raise the corresponding `?v=` number in `base.html` (`later_add.html` for `later_add.js`) so that browsers do not use the old file. The Service Worker saves static files per URL with `?v=`, and deletes old ones when the number changes.
- `sw.js` is served from `/sw.js` with `Cache-Control: no-cache`, so it does not get `?v=` (the browser checks it for updates).

### What to update when you make changes

- When you change the structure or the tool specifications, update both `docs/SPEC_ja.md` and `docs/SPEC_en.md`.
- Write the development log in `changelog.md` (and the version number when you raise the version).
- When you change the README, update both `README_ja.md` and `README_en.md`.
- When you add an environment variable, keep `config.py`, `deploy/kiji.env.example`, and the chapter "Configuration" in this document in sync.
- When you add a column, keep `SCHEMA` and `_ADDED_COLUMNS` in `db.py`, and the chapter "Data model" in this document, in sync. Also update the chapter "Data model" when you add a table or a trigger.
- When you add a route, update the table in the chapter "Screens and HTTP endpoints" in this document.
- Changes go into the `develop` branch. The `main` branch is for releases only, and takes only pull requests from `develop`.
- After updating, run `python -m pytest` and `python tools/check_docs.py`.
