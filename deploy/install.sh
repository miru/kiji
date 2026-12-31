#!/usr/bin/env bash
# kiji をコンテナを使わずに設置・更新する(Python 仮想環境 + systemd)
#   使い方: tar xzf kiji-x.y.z.tar.gz && cd kiji && sudo bash deploy/install.sh
#   更新するときも同じコマンドを実行します(データと設定は残ります)。
set -euo pipefail

SRC="$(cd "$(dirname "$0")/.." && pwd)"
PREFIX=/opt/kiji
ETC=/etc/kiji
DATA=/var/lib/kiji
ADMIN_USER="${KIJI_ADMIN_USER:-admin}"
ADMIN_NAME="${KIJI_ADMIN_NAME:-管理者}"

if [ "$(id -u)" -ne 0 ]; then
  echo "sudo bash deploy/install.sh として実行してください。" >&2
  exit 1
fi

# --- Python の確認 -------------------------------------------------------------
PY="${KIJI_PYTHON:-}"
if [ -z "$PY" ]; then
  # 新しい版から探す(設置先の想定は 3.14。3.11 未満は Pillow 13 が対応しないので使わない)
  for c in python3.14 python3.13 python3.12 python3.11 python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
      PY="$(command -v "$c")"
      break
    fi
  done
fi
if [ -z "$PY" ]; then
  echo "Python 3.11 以上が見つかりません。Ubuntu/Debian なら: sudo apt install python3 python3-venv" >&2
  exit 1
fi
if ! "$PY" -c 'import venv, ensurepip' >/dev/null 2>&1; then
  ver="$("$PY" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
  echo "venv が使えません。Ubuntu/Debian なら: sudo apt install python${ver}-venv" >&2
  exit 1
fi
echo "Python: $PY ($("$PY" --version))"

# --- 実行ユーザーとディレクトリ -------------------------------------------------
if ! id kiji >/dev/null 2>&1; then
  useradd --system --home-dir "$DATA" --no-create-home --shell /usr/sbin/nologin kiji
  echo "システムユーザー kiji を作成しました。"
fi
install -d -m 0755 "$PREFIX"
install -d -m 0750 -o kiji -g kiji "$DATA"
install -d -m 0750 -o root -g kiji "$ETC"

# --- コードの配置(入れ替え) ------------------------------------------------------
rm -rf "$PREFIX/app.new"
mkdir -p "$PREFIX/app.new"
cp -r "$SRC/newsreader" "$SRC/deploy" "$SRC/docs" "$SRC/requirements.txt" "$SRC"/README*.md "$SRC/changelog.md" "$SRC/LICENSE" "$PREFIX/app.new/"
[ -f "$SRC/NOTICE" ] && cp "$SRC/NOTICE" "$PREFIX/app.new/"
find "$PREFIX/app.new" -name __pycache__ -prune -exec rm -rf {} +
# 設置する版の記録(管理画面と kiji-admin version が、コミットと設置日時を表示するのに使う)。
# git の作業フォルダから設置したときだけコミットを記録する。root で他人の作業フォルダを読むので safe.directory を
# このフォルダに限って指定し、索引などは書き換えない(--no-optional-locks)。
COMMIT=""
DIRTY=false
if command -v git >/dev/null 2>&1 && [ -e "$SRC/.git" ]; then
  SRC_REAL="$(cd "$SRC" && pwd -P)"  # safe.directory はシンボリックリンクを解決したパスで比べられる
  GIT=(git -c safe.directory="$SRC_REAL" -c core.fsmonitor=false --no-optional-locks -C "$SRC_REAL")
  COMMIT="$("${GIT[@]}" rev-parse --verify -q HEAD 2>/dev/null || true)"
  [[ "$COMMIT" =~ ^[0-9a-f]{7,64}$ ]] || COMMIT=""
  if [ -n "$COMMIT" ] && [ -n "$("${GIT[@]}" status --porcelain --untracked-files=no 2>/dev/null || true)" ]; then
    DIRTY=true
  fi
fi
if [ -n "$COMMIT" ]; then
  printf '{"commit": "%s", "dirty": %s, "installed_at": "%s"}\n' "$COMMIT" "$DIRTY" "$(date -u +%Y-%m-%dT%H:%M:%S+00:00)" > "$PREFIX/app.new/INSTALL_INFO.json"
else
  printf '{"installed_at": "%s"}\n' "$(date -u +%Y-%m-%dT%H:%M:%S+00:00)" > "$PREFIX/app.new/INSTALL_INFO.json"
fi
rm -rf "$PREFIX/app.old"
[ -d "$PREFIX/app" ] && mv "$PREFIX/app" "$PREFIX/app.old"
mv "$PREFIX/app.new" "$PREFIX/app"
chown -R root:root "$PREFIX/app"
chmod -R a+rX "$PREFIX/app"

# --- 仮想環境と依存パッケージ -------------------------------------------------------
# 仮想環境の Python が、見つけた Python と違う版(major.minor)なら作り直す(Python を上げたときに、古い版の
# 仮想環境を使い続けないように)。前の仮想環境は venv.old に残す(戻すときに使う)
PY_VER="$("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
if [ -x "$PREFIX/venv/bin/python" ]; then
  VENV_VER="$("$PREFIX/venv/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo "?")"
  if [ "$VENV_VER" != "$PY_VER" ]; then
    echo "仮想環境の Python($VENV_VER)を $PY_VER で作り直します(前のものは $PREFIX/venv.old に残します)。"
    rm -rf "$PREFIX/venv.old"
    mv "$PREFIX/venv" "$PREFIX/venv.old"
  fi
fi
if [ ! -x "$PREFIX/venv/bin/python" ]; then
  "$PY" -m venv "$PREFIX/venv"
fi
"$PREFIX/venv/bin/pip" install --quiet --upgrade pip
"$PREFIX/venv/bin/pip" install --quiet -r "$PREFIX/app/requirements.txt"
echo "依存パッケージを導入しました。"

# --- 設定ファイル -----------------------------------------------------------------
if [ ! -f "$ETC/kiji.env" ]; then
  install -m 0640 -o root -g kiji "$PREFIX/app/deploy/kiji.env.example" "$ETC/kiji.env"
  echo "$ETC/kiji.env を作成しました(AI の API キーは、ログインしてから「設定 → AI の API キー」で登録します)。"
fi
install -m 0755 "$PREFIX/app/deploy/kiji-admin" /usr/local/bin/kiji-admin

# kiji.env をシェル実行なしで安全に読む(systemd EnvironmentFile 形式)
kiji_env_get() {
  "$PY" -c '
import pathlib, sys
env_path, key, default = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
val = default
if env_path.is_file():
    for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")) or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() != key:
            continue
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("\"", "\x27"):
            q, v = v[0], v[1:-1]
            if q == "\"":
                v = v.replace("\\\"", "\"").replace("\\\\", "\\")
        val = v
print(val)
' "$ETC/kiji.env" "$1" "$2"
}

# --- 待ち受けアドレス(kiji.env の NEWS_HOST / NEWS_PORT) ------------------------------
HOST="$(kiji_env_get NEWS_HOST 127.0.0.1)"
PORT="$(kiji_env_get NEWS_PORT 8000)"
# 確認やプロキシの転送先に使うアドレス(全アドレスで待ち受けるときは自分自身に向ける)
case "$HOST" in
  0.0.0.0|"") LOCAL=127.0.0.1 ;;
  ::|::1|"[::]"|"[::1]") LOCAL="[::1]" ;;
  *:*) LOCAL="[$HOST]" ;;
  *) LOCAL="$HOST" ;;
esac
LOCAL_URL="http://$LOCAL:$PORT"
# Tailscale Serve の転送先(既定の 127.0.0.1 なら従来どおりポート番号だけ)
if [ "$LOCAL" = 127.0.0.1 ]; then TS_TARGET="$PORT"; else TS_TARGET="$LOCAL_URL"; fi
# --- oauth --- 画面を出す Tailscale Serve のポート(kiji.env の NEWS_TS_SERVE_PORT。既定 443)。
# Tailscale Funnel で 443 番を公開に使うときだけ、8443 などに変える
SERVE_PORT="$(kiji_env_get NEWS_TS_SERVE_PORT 443)"
PUBLIC_PORT="$(kiji_env_get NEWS_PUBLIC_PORT "")"
if [ "$PUBLIC_PORT" = 0 ]; then PUBLIC_PORT=""; fi

# --- バックアップの置き場所(kiji.env の NEWS_BACKUP_DIR。既定 /var/lib/kiji/backups) -----------
DATA_DIR_ENV="$(kiji_env_get NEWS_DATA_DIR "$DATA")"
BACKUP_DIR="$(kiji_env_get NEWS_BACKUP_DIR "")"
case "$BACKUP_DIR" in
  "") BACKUP_DIR="$DATA_DIR_ENV/backups" ;;
  /*) ;;
  *)
    # アプリ(newsreader/config.py)と同じく、相対パスは NEWS_DATA_DIR からの相対として扱う
    echo "注意: NEWS_BACKUP_DIR は絶対パスで指定してください。$DATA_DIR_ENV からの相対パスとして $DATA_DIR_ENV/$BACKUP_DIR を使います。" >&2
    BACKUP_DIR="$DATA_DIR_ENV/$BACKUP_DIR" ;;
esac
if [ ! -e "$BACKUP_DIR" ] && [ ! -L "$BACKUP_DIR" ]; then
  # 無いときだけ、kiji ユーザーだけが読み書きできるディレクトリとして作る。
  # 既定の置き場所は kiji ユーザーが書き込める /var/lib/kiji の中なので、root で「install -d -o kiji」を使うと、
  # 確かめてから作るまでのあいだに置かれたシンボリックリンクをたどって、リンク先(/etc など)を kiji の所有に
  # 変えてしまう。リンクをたどらない mkdir で作り、所有者は chown -h(リンクそのものだけを変える)で変える。
  # さらに、途中の親ディレクトリに root 以外が所有するシンボリックリンクがあれば作成を中止する。
  if "$PY" -c '
import os, pathlib, stat, sys
p = pathlib.Path(os.path.abspath(sys.argv[1])).parent
for anc in reversed((p, *p.parents)):
    try:
        st = os.lstat(anc)
    except FileNotFoundError:
        continue
    if stat.S_ISLNK(st.st_mode) and st.st_uid != 0:
        sys.exit(1)
' "$BACKUP_DIR"; then
    mkdir -p -- "$(dirname -- "$BACKUP_DIR")"
    if mkdir -m 0700 -- "$BACKUP_DIR" && chown -h kiji:kiji -- "$BACKUP_DIR"; then
      :
    else
      echo "警告: バックアップの置き場所 $BACKUP_DIR を作れませんでした。" >&2
    fi
  else
    echo "警告: バックアップの置き場所 $BACKUP_DIR の経路上に root 以外が所有するシンボリックリンクがあるため作成しません。" >&2
  fi
elif [ -L "$BACKUP_DIR" ] && [ ! -e "$BACKUP_DIR" ]; then
  echo "警告: バックアップの置き場所 $BACKUP_DIR はリンク先の無いシンボリックリンクです。中身を確かめてください(root では作りません)。" >&2
elif [ ! -d "$BACKUP_DIR" ]; then
  echo "警告: バックアップの置き場所 $BACKUP_DIR はディレクトリではありません。kiji.env の NEWS_BACKUP_DIR を確認してください。" >&2
elif [ "$(stat -c %U "$BACKUP_DIR")" != kiji ]; then
  # ほかの用途と共有しているディレクトリかもしれないので、所有者と権限は変えない
  echo "注意: バックアップの置き場所 $BACKUP_DIR は kiji ユーザーの所有ではないため、所有者と権限は変えません。" >&2
  echo "      kiji ユーザーが書き込めないとバックアップは失敗します(管理画面と sudo kiji-admin backups で確認できます)。" >&2
fi

# --- systemd -----------------------------------------------------------------------
if [ -d /run/systemd/system ]; then
  install -m 0644 "$PREFIX/app/deploy/kiji.service" /etc/systemd/system/kiji.service
  # 毎日のバックアップ(更新のたびに入れ直し、タイマーを登録し直す)
  install -m 0644 "$PREFIX/app/deploy/kiji-backup.service" /etc/systemd/system/kiji-backup.service
  install -m 0644 "$PREFIX/app/deploy/kiji-backup.timer" /etc/systemd/system/kiji-backup.timer
  systemctl daemon-reload
  systemctl enable kiji >/dev/null 2>&1
  systemctl enable kiji-backup.timer >/dev/null 2>&1
  systemctl restart kiji-backup.timer
  echo "毎日のバックアップを登録しました(置き場所 $BACKUP_DIR。次回: $(systemctl show -P NextElapseUSecRealtime kiji-backup.timer 2>/dev/null || echo 不明))。"
  systemctl restart kiji
  echo "起動を待っています..."
  for _ in $(seq 1 30); do
    if curl -fsS "$LOCAL_URL/healthz" >/dev/null 2>&1; then break; fi
    sleep 1
  done
  if curl -fsS "$LOCAL_URL/healthz" >/dev/null 2>&1; then
    echo "kiji が起動しました($HOST:$PORT で待ち受け)。"
    # 動いているサーバが、いま設置した版かどうかを確かめて表示する
    if ! /usr/local/bin/kiji-admin version; then
      echo "注意: 動いているサーバの版を確かめられませんでした。sudo kiji-admin version で確認してください。" >&2
    fi
  else
    echo "起動を確認できませんでした。sudo journalctl -u kiji -n 50 でログを確認してください。" >&2
    exit 1
  fi
else
  echo "systemd が見つからないため、サービスと毎日のバックアップの登録をスキップしました(手動なら sudo kiji-admin backup)。" >&2
fi

# --- 最初の管理者 -------------------------------------------------------------------
users="$(/usr/local/bin/kiji-admin user-count 2>/dev/null || echo 0)"
if [ "$users" = "0" ]; then
  /usr/local/bin/kiji-admin create-user "$ADMIN_USER" --admin --display-name "$ADMIN_NAME"
  /usr/local/bin/kiji-admin set-profile "$ADMIN_USER" /opt/kiji/app/deploy/profile.txt
fi

# --- Tailscale Serve ----------------------------------------------------------------
if command -v tailscale >/dev/null 2>&1; then
  if tailscale serve --bg --https="$SERVE_PORT" "$TS_TARGET"; then
    echo
    tailscale serve status || true
    echo
    echo "上に表示された https://....ts.net の URL を、Tailscale につないだ端末のブラウザで開いてください。"
    if [ -n "$PUBLIC_PORT" ]; then
      echo "公開専用の受け口(/mcp と OAuth だけ)は 127.0.0.1:$PUBLIC_PORT です。nginx などからここへ転送してください
  (deploy/nginx-kiji-mcp.conf、README の「claude.ai とスマートフォンのアプリから使う」)。"
    fi
  else
    echo "tailscale serve に失敗しました。Tailscale の管理画面で MagicDNS と HTTPS 証明書を有効にしてから、sudo tailscale serve --bg --https=$SERVE_PORT $TS_TARGET を実行してください。" >&2
  fi
else
  echo "tailscale コマンドが見つかりません。Tailscale を導入後に sudo tailscale serve --bg --https=$SERVE_PORT $TS_TARGET を実行してください。
  Tailscale を使わない場合は、kiji.env の NEWS_HOST / NEWS_PORT で待ち受けアドレスを変えるか、リバースプロキシを置いてください(README 参照)。" >&2
fi
echo "完了しました。ログイン後、設定 → OPML から Feedly の OPML を取り込めます。"
