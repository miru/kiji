"""コマンドライン操作。

  python -m newsreader serve [--host アドレス] [--port 番号]   # 既定は NEWS_HOST / NEWS_PORT(127.0.0.1:8000)
  python -m newsreader create-user <username> [--admin] [--display-name 名前] [--password-stdin]
  python -m newsreader import-opml <username> <file.opml>
  python -m newsreader set-profile <username> <file.txt>
  python -m newsreader fetch [--all]
  python -m newsreader feed-report
  python -m newsreader user-count
  python -m newsreader rename-user <old> <new>
  python -m newsreader reset-2fa <username> [--yes]     # 2 段階認証を解除する(認証アプリもリカバリーコードも失ったとき)
  python -m newsreader unlock-login <username>         # ログイン失敗によるロックを解除する
  python -m newsreader reset-passkeys <username> [--yes]  # パスキーをすべて削除する(端末をなくしたとき)
  python -m newsreader passkey-check                   # パスキーの設定(NEWS_PASSKEY_ORIGIN)を表示する
  python -m newsreader import-ai-keys <username>       # 設定ファイルに残る全体の API キーを、その利用者のアカウントに移す
  python -m newsreader backup [--scheduled]            # 今すぐバックアップ(--scheduled はタイマー用。NEWS_BACKUP_KEEP=0 なら何もしない)
  python -m newsreader backups                         # バックアップの一覧
  python -m newsreader restore <ファイル> [--yes]       # バックアップから戻す(戻す前に今の DB を退避。全員ログアウト)
  python -m newsreader version                         # 設置済みのファイルと、動いているサーバの版
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import stat
import sys

from . import auth, jobs, netguard, opml
from .config import settings
from .db import Database, now_iso


# 管理コマンドで読み込むファイルの大きさの上限(画面からの取り込みは OPML 2MB、プロファイル 4000 文字)
MAX_OPML_BYTES = 16 * 1024 * 1024
MAX_PROFILE_BYTES = 1024 * 1024


def _read_input_file(name: str, limit: int) -> bytes:
    """管理コマンドに渡されたファイルを読む。

    相対パスは、kiji-admin を呼び出したディレクトリ(KIJI_CALLER_CWD)からのパスとして扱う(kiji-admin は
    /opt/kiji/app に移動してから実行するので、そのままでは設置先のファイルを読んでしまう)。
    通常のファイルだけを読み(FIFO やデバイスで止まらない)、limit バイトを超えるものは読まない。
    """
    path = name
    caller = os.environ.get("KIJI_CALLER_CWD")
    if caller and not os.path.isabs(path):
        path = os.path.join(caller, path)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        sys.exit(f"ファイルが見つかりません: {path}")
    except PermissionError:
        sys.exit(f"{path} を kiji ユーザーで読めません。kiji ユーザーが読める場所(例: /tmp)にコピーしてから"
                 "指定してください。")
    except OSError as e:
        sys.exit(f"{path} を開けません: {e}")
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            sys.exit(f"{path} は通常のファイルではありません。")
        data = fh.read(limit + 1)
    if len(data) > limit:
        sys.exit(f"{path} が大きすぎます({limit // (1024 * 1024)}MB まで)。")
    return data


def _user(db: Database, username: str):
    row = db.one("SELECT * FROM users WHERE username = ?", (username,))
    if row is None:
        sys.exit(f"ユーザー {username} が見つかりません。")
    return row


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # どのコマンドでも、ログに秘密の値(Webhook の URL、クエリの key= や token=)を出さない。
    # basicConfig の後で呼んで、いま作ったハンドラーにもフィルターを付ける
    netguard.install_log_redaction()
    p = argparse.ArgumentParser(prog="newsreader")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--host", default=None, help="待ち受けるアドレス(既定: NEWS_HOST、なければ 127.0.0.1)")
    s.add_argument("--port", type=int, default=None, help="待ち受けるポート(既定: NEWS_PORT、なければ 8000)")
    c = sub.add_parser("create-user")
    c.add_argument("username")
    c.add_argument("--admin", action="store_true")
    c.add_argument("--display-name", default="")
    c.add_argument("--password-stdin", action="store_true", help="標準入力からパスワードを読む")
    i = sub.add_parser("import-opml")
    i.add_argument("username")
    i.add_argument("file")
    sp = sub.add_parser("set-profile")
    sp.add_argument("username")
    sp.add_argument("file")
    f = sub.add_parser("fetch")
    f.add_argument("--all", action="store_true", help="取得予定時刻に関係なく全フィードを取得")
    sub.add_parser("feed-report")
    sub.add_parser("user-count")
    rn = sub.add_parser("rename-user", help="ユーザー名を変える(購読・既読などのデータはそのまま)")
    rn.add_argument("old")
    rn.add_argument("new")
    # --- twofa ---
    tf = sub.add_parser("reset-2fa", help="利用者の 2 段階認証を解除する(その利用者はログアウトされる)")
    tf.add_argument("username")
    tf.add_argument("--yes", action="store_true", help="確認せずに実行する")
    ul = sub.add_parser("unlock-login", help="ログイン失敗によるロックを解除する")
    ul.add_argument("username")
    # --- /twofa ---
    # --- passkey ---
    rp = sub.add_parser("reset-passkeys", help="利用者のパスキーをすべて削除する(その利用者はログアウトされる)")
    rp.add_argument("username")
    rp.add_argument("--yes", action="store_true", help="確認せずに実行する")
    sub.add_parser("passkey-check", help="パスキーの設定(NEWS_PASSKEY_ORIGIN)を表示する")
    # --- /passkey ---
    ik = sub.add_parser("import-ai-keys",
                        help="設定ファイル(環境変数)に残る全体の API キーを、利用者のアカウントに移す")
    ik.add_argument("username")
    bk = sub.add_parser("backup", help="今すぐデータベースをバックアップする")
    bk.add_argument("--scheduled", action="store_true", help="タイマーからの実行(NEWS_BACKUP_KEEP=0 なら何もしない)")
    sub.add_parser("backups", help="バックアップの一覧")
    rs = sub.add_parser("restore", help="バックアップからデータベースを戻す")
    rs.add_argument("file", help="バックアップのファイル(一覧に出る名前、またはパス)")
    rs.add_argument("--yes", action="store_true", help="確認せずに実行する")
    rs.add_argument("--force", action="store_true",
                    help="systemctl での kiji サービスの稼働確認だけを省く(データベースを開いているプロセスがあれば、"
                         "やはり中止します)")
    sub.add_parser("version", help="設置済みのファイルと、動いているサーバの版を表示する(違えば終了コード 1)")
    args = p.parse_args(argv)

    if args.cmd == "version":
        from . import buildinfo
        lines, ok = buildinfo.report(settings.data_dir)
        print("\n".join(lines))
        sys.exit(0 if ok else 1)

    if args.cmd in ("backup", "backups", "restore"):
        _backup_command(args)
        return

    if args.cmd == "serve":
        import uvicorn
        from . import backup
        from .app import create_app
        # データのディレクトリをほかの利用者が書き換えられると、データベースを差し替えられる(起動は止めずに警告する)
        if reason := backup.unsafe_dir_reason(settings.data_dir):
            logging.getLogger("newsreader").warning(
                "データのディレクトリ %s はほかの利用者が書き換えられます(%s)。kiji ユーザーだけが書き込めるようにしてください。",
                settings.data_dir, reason)
        host, port = args.host or settings.listen_host, args.port or settings.listen_port
        netguard.install_access_log_filter()  # アクセスログに URL のクエリ(閲覧の内容)を残さない
        if settings.public_port:  # --- oauth --- 公開の受け口(/mcp と OAuth だけ)も一緒に待ち受ける
            if settings.public_port == port:
                sys.exit("NEWS_PUBLIC_PORT には NEWS_PORT と違うポートを指定してください。")
            from . import public
            public.run(create_app(), settings, host=host, port=port, proxy_headers=True,
                       forwarded_allow_ips=settings.forwarded_allow_ips)
            return
        uvicorn.run(create_app(), host=host, port=port,
                    proxy_headers=True, forwarded_allow_ips=settings.forwarded_allow_ips)
        return

    db = Database(settings.db_path)
    if args.cmd == "create-user":
        if err := auth.validate_username(args.username):
            sys.exit(err)
        if db.one("SELECT 1 FROM users WHERE username = ?", (args.username,)):
            sys.exit("そのユーザー名は既に存在します。")
        if args.password_stdin:
            password = sys.stdin.readline().rstrip("\n")
            temp = False
        else:
            password = auth.generate_temp_password()
            temp = True
        if not temp and (err := auth.validate_new_password(password)):
            sys.exit(err)
        db.execute(
            """INSERT INTO users(username, display_name, password_hash, is_admin, must_change_password, created_at)
               VALUES (?,?,?,?,?,?)""",
            (args.username, args.display_name or args.username, auth.hash_password(password),
             1 if args.admin else 0, 1 if temp else 0, now_iso()),
        )
        print(f"ユーザー {args.username} を作成しました({'管理者' if args.admin else '利用者'})。")
        if temp:
            print(f"仮パスワード: {password}")
            print("初回ログイン時にパスワードの変更を求めます。")
    elif args.cmd == "import-opml":
        user = _user(db, args.username)
        result = opml.import_opml(db, user["id"], _read_input_file(args.file, MAX_OPML_BYTES))
        print(result.summary())
        for line in result.duplicates + result.skipped:
            print("  -", line)
    elif args.cmd == "set-profile":
        user = _user(db, args.username)
        try:
            text = _read_input_file(args.file, MAX_PROFILE_BYTES).decode("utf-8").replace("\r\n", "\n").strip()
        except UnicodeDecodeError:
            sys.exit(f"{args.file} を UTF-8 のテキストとして読めません。")
        db.execute("UPDATE users SET interest_profile = ?, profile_updated_at = ? WHERE id = ?",
                   (text, now_iso(), user["id"]))
        print("興味プロファイルを設定しました。")
    elif args.cmd == "fetch":
        detail = asyncio.run(jobs.run_cycle(db, settings, force=args.all))
        print({k: v for k, v in detail.items() if k != "scores"})
    elif args.cmd == "user-count":
        print(db.one("SELECT COUNT(*) AS n FROM users")["n"])
    elif args.cmd == "rename-user":
        user = _user(db, args.old)
        new = args.new.strip()
        if err := auth.validate_username(new):
            sys.exit(err)
        if db.one("SELECT 1 FROM users WHERE username = ?", (new,)):
            sys.exit("そのユーザー名は既に存在します。")
        db.execute("UPDATE users SET username = ? WHERE id = ?", (new, user["id"]))
        print(f"ユーザー名を {args.old} から {new} に変更しました。次回から {new} でログインしてください。")
    # --- twofa ---
    elif args.cmd == "reset-2fa":
        from . import twofa
        user = _user(db, args.username)
        if not twofa.is_enabled(user) and not user["totp_pending_secret"]:
            print(f"{args.username} の 2 段階認証は有効になっていません。")
            return
        if not args.yes:
            try:
                answer = input(f"{args.username} の 2 段階認証を解除し、ログイン状態も解除します。実行しますか? [y/N] ")
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                sys.exit("中止しました。")
        twofa.reset_for_user(db, user["id"])
        auth.clear_failures(db, user["username"])  # ロックで締め出されていても入れるように
        print(f"{args.username} の 2 段階認証を解除しました。パスワードだけでログインできます"
              "(ログイン後に設定画面から設定し直してください)。")
    elif args.cmd == "unlock-login":
        # 存在しない名前でもロックの記録はあり得るので、利用者の有無は問わない
        if db.one("SELECT 1 FROM login_failures WHERE username = ?", (args.username,)) is None:
            print(f"{args.username} はロックされていません。")
            return
        auth.clear_failures(db, args.username)
        print(f"{args.username} のログインのロックを解除しました。")
    # --- /twofa ---
    # --- passkey ---
    elif args.cmd == "reset-passkeys":
        from . import passkey
        user = _user(db, args.username)
        n = passkey.count_for_user(db, user["id"])
        if n == 0:
            print(f"{args.username} はパスキーを登録していません。")
            return
        if not args.yes:
            try:
                answer = input(f"{args.username} のパスキー {n} 個を削除し、ログイン状態も解除します。実行しますか? [y/N] ")
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                sys.exit("中止しました。")
        passkey.delete_all(db, user["id"])
        auth.delete_user_sessions(db, user["id"])
        print(f"{args.username} のパスキー {n} 個を削除しました。")
    elif args.cmd == "passkey-check":
        from . import passkey
        if not passkey.available(settings):
            print("パスキーは無効です(NEWS_PASSKEY_ORIGIN が未設定か、値が不正です。不正なときは上に警告が出ます)。")
            sys.exit(1)
        print("パスキーは有効です。")
        print("  ブラウザで開くアドレス: " + ", ".join(settings.passkey_origins))
        print("  RP ID: " + settings.passkey_rp_id)
    # --- /passkey ---
    elif args.cmd == "import-ai-keys":  # --- aikeys ---
        from . import aikeys
        user = _user(db, args.username)
        if not aikeys.legacy_keys():
            sys.exit("設定ファイルに API キーがありません。キーは設定画面の「AI の API キー」で登録できます。")
        done, skipped = aikeys.import_legacy(db, settings, user["id"])
        for s in done:
            print(f"{aikeys.LABELS[s]}: {args.username} のアカウントに移しました。")
        for s in skipped:
            print(f"{aikeys.LABELS[s]}: 移しませんでした(登録済みか、キーの形式が正しくありません)。")
        print("設定ファイルの API キーの行(" + "・".join(aikeys.legacy_state(db)["names"]) + ")は、もう使わないので消してください。")
    elif args.cmd == "feed-report":
        rows = db.query("SELECT status, title, url, last_error, error_count FROM feeds ORDER BY status, title")
        for r in rows:
            print(f"[{r['status']:8}] {r['title'][:40]:40} {r['url']}" + (f"  ← {r['last_error']}" if r["last_error"] else ""))
        counts: dict[str, int] = {}
        for r in rows:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print(counts)


def _backup_command(args) -> None:
    from . import backup

    if args.cmd == "backup":
        if args.scheduled and settings.backup_keep <= 0:
            print("自動バックアップは無効です(NEWS_BACKUP_KEEP=0)。")
            return
        if not settings.db_path.is_file():
            # Database を作ると空のデータベースができてしまうので、先に確かめる
            sys.exit(f"バックアップに失敗しました: データベースが見つかりません: {settings.db_path}")
        try:
            # 記録はデータベースのファイルに直接書く(ロックを取ってから開く。移行処理などは走らせない)
            b = backup.run_backup(settings, settings.db_path)
        except Exception as e:  # 理由をそのまま表示して終了コード 1 にする
            sys.exit(f"バックアップに失敗しました: {e}")
        print(f"バックアップしました: {b.path}({backup.human_size(b.size)})")
        if settings.backup_keep > 0:
            print(f"新しいものから {settings.backup_keep} 世代を残します。")
        else:
            print("NEWS_BACKUP_KEEP=0 のため、古いバックアップは消しません。")
    elif args.cmd == "backups":
        print(f"置き場所: {settings.backup_dir}"
              f"(残す世代数: {settings.backup_keep if settings.backup_keep > 0 else '自動バックアップ無効'})")
        try:
            files = backup.list_backups(settings)
        except backup.BackupError as e:
            sys.exit(str(e))
        if not files:
            print("バックアップはまだありません。")
        for b in files:
            print(f"  {b.name}  {b.taken_at:%Y/%m/%d %H:%M:%S}  {backup.human_size(b.size):>9}")
        st = backup.status(None, settings)  # データベースが無くても作らない
        if st["dir_unsafe"]:
            print(f"注意: 置き場所をほかの利用者が書き換えられるため、バックアップと復元は行いません({st['dir_unsafe']})。")
        if st["error"]:
            print(f"最後の実行は失敗しました({st['error_at']}): {st['error']}")
    elif args.cmd == "restore":
        try:
            src = backup.resolve_backup_path(settings, args.file, os.environ.get("KIJI_CALLER_CWD"))
        except backup.BackupError as e:
            sys.exit(str(e))
        if backup.service_active() and not args.force:
            sys.exit("kiji サービスが動いています。先に sudo systemctl stop kiji で止めてから実行してください。\n"
                     "(戻したあとは sudo systemctl start kiji)")
        print(f"{src} を {settings.db_path} に戻します。今のデータベースは別名で退避します。")
        print("戻すとログイン状態・MCP トークン・OAuth アプリ接続はすべて解除され、パスワードもバックアップを取った時点のものに戻ります。")
        # --force でも、データベースを開いているプロセスがあれば復元の処理の中で中止する
        print("サーバ(python -m newsreader serve)が動いている場合は、先に止めてください。")
        if not args.yes:
            try:
                answer = input("実行しますか? [y/N] ").strip().lower()
            except EOFError:
                answer = ""
            if answer not in ("y", "yes"):
                sys.exit("中止しました。")
        try:
            result = backup.restore(settings, src)
        except Exception as e:  # 理由をそのまま表示して終了コード 1 にする
            sys.exit(f"復元に失敗しました: {e}")
        if result.saved:
            print(f"復元前のデータベースを {result.saved} に退避しました。")
        else:
            print("復元前のデータベースが無かったため、退避はしていません。")
        if result.removed:
            print(f"古い退避を消しました(新しいものから {backup.KEEP_PRE_RESTORE} 個を残します): "
                  + "、".join(result.removed))
        print("復元しました。サーバを起動してください(systemd で動かしているなら sudo systemctl start kiji)。")
        print("注意: ログイン状態・MCP トークン・OAuth アプリ接続はすべて解除したので、全員がログインし直す必要があります"
              "(MCP トークン・OAuth 接続も再発行・再接続が必要です)。"
              "パスワードもバックアップを取った時点のものに戻っています(その後に変えたパスワードは使えません)。")


if __name__ == "__main__":
    main()
