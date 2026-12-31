"""SQLite データベースの自動バックアップと復元。

稼働中でも安全に複製できるよう、sqlite3 の Connection.backup(オンラインバックアップ API)を使う。
sqlite3 コマンドは使わない。複製は gzip で圧縮し、置き場所(NEWS_BACKUP_DIR、既定は
データディレクトリの backups)に news-YYYYMMDD-HHMMSS.db.gz の名前で保存する。
新しいものから NEWS_BACKUP_KEEP 世代(既定 7)を残し、古いものは消す(0 で自動バックアップを無効)。
置き場所のディレクトリは、無いときだけ kiji ユーザーだけが読み書きできる形(0700)で作る。既にあるディレクトリの
権限は変えない(ほかの用途と共有している置き場所を壊さないため)。

ファイル名(作業用の名前を含む)は日時から決まるので、ほかのユーザーが置き場所に書き込めると、先にシンボリックリンクを
置いて kiji ユーザーのファイル(データベースなど)を上書きさせることができる。そのため、置き場所とその上のディレクトリを
kiji ユーザーと root 以外が書き換えられないこと(unsafe_dir_reason)を確かめてから書き込み、作るファイルは
O_EXCL | O_NOFOLLOW で開く(既にあるファイルやリンクを開かない)。

毎日の実行は systemd のタイマー(deploy/kiji-backup.timer)が `python -m newsreader backup --scheduled`
を起動して行う。結果は job_log(kind = 'backup')に記録し、管理画面に表示する。
"""
from __future__ import annotations

import contextlib
import fcntl
import grp
import gzip
import json
import os
import pwd
import re
import shutil
import sqlite3
import stat
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings
from .db import Database, now_iso

# バックアップのファイル名(この形のものだけを世代管理の対象にする)
NAME_RE = re.compile(r"^news-(\d{8})-(\d{6})\.db(\.gz)?$")
# 途中で止まったときに残る作業用ファイル(バックアップの置き場所)
TEMP_RE = re.compile(r"^\.news-\d{8}-\d{6}\.db\.gz\.(?:tmp\.db(?:-journal|-wal|-shm)?|part)$")
# 途中で止まったときに残る復元の作業用ファイル(データベースと同じディレクトリ)
RESTORE_TEMP_RE = re.compile(r"^\.restore-\d+\.db(?:-journal|-wal|-shm)?$")
# 作業用ファイルを消すまでの時間(実行中のものを消さないよう長めにする)
TEMP_MAX_AGE_SECONDS = 24 * 3600
# 復元前に退避したデータベースを残す数(新しいものから)
KEEP_PRE_RESTORE = 3
# 空き容量の確認で、必要な見込みに上乗せする割合
SPACE_MARGIN = 1.2
# 管理画面で「古すぎる」と警告するまでの時間(毎日 1 回 + 実行時刻のぶれ)
STALE_HOURS = 36


class BackupError(Exception):
    pass


class _Busy(BackupError):
    """ほかのバックアップまたは復元が実行中(その実行が自分の結果を記録するので、ここでは記録しない)。"""


@dataclass
class RestoreResult:
    saved: Path | None  # 復元前のデータベースを退避した先(戻す前にデータベースが無ければ None)
    removed: list[str]  # 古い退避を消したファイル名
    sessions_cleared: int  # 消したログイン状態(セッション)の数


@dataclass
class BackupFile:
    path: Path
    size: int
    taken_at: datetime  # ファイル名の日時(サーバのローカル時刻)

    @property
    def name(self) -> str:
        return self.path.name


def backup_dir(settings: Settings) -> Path:
    return settings.backup_dir


def _group_has_others(gid: int, uid: int) -> bool:
    """グループ gid に、uid と root のほかの利用者が入っているか(分からないときは入っているとみなす)。"""
    try:
        group = grp.getgrgid(gid)
    except KeyError:
        return True
    try:
        me = pwd.getpwuid(uid).pw_name
    except KeyError:
        me = None
    if any(m not in (me, "root") for m in group.gr_mem):
        return True
    try:
        return any(pw.pw_gid == gid and pw.pw_uid not in (uid, 0) for pw in pwd.getpwall())
    except OSError:
        return True


def _check_stat_safe(p: Path, st: os.stat_result, uid: int, *, allow_sticky: bool) -> str | None:
    if st.st_uid not in (uid, 0):
        return f"{p} の所有者が kiji ユーザーでも root でもありません"
    others = bool(st.st_mode & stat.S_IWOTH)
    group = bool(st.st_mode & stat.S_IWGRP) and _group_has_others(st.st_gid, uid)
    if (others or group) and not (allow_sticky and st.st_mode & stat.S_ISVTX):
        who = "ほかのユーザー" if others else "グループのほかの利用者"
        return f"{p} に{who}が書き込めます"
    return None


def unsafe_dir_reason(path: Path) -> str | None:
    """path(未解決の経路と実体のパスの両方)とその上のディレクトリを、自分(kiji ユーザー)と root のほかに
    書き換えられる利用者がいれば、その理由を返す。いなければ None。

    - 所有者は自分か root であること(ほかの所有者は中身を自由に差し替えられる)。
    - ほかの人(others)が書き込めないこと。グループが書き込めるときは、そのグループに自分と root のほかの利用者が
      いないこと。
    - ただし上のディレクトリは、スティッキービット(/tmp など)があれば書き込めてもよい(ほかの利用者は、自分の作った
      ディレクトリを消したり名前を変えたりできない)。置き場所そのものは、スティッキービットがあってもだめ
      (先に作業用の名前のリンクを置かれると、SQLite がそのリンクをたどってジャーナルを書く)。
    - 未解決の経路上にシンボリックリンクがある場合、そのリンク自身が他人から差し替えられないことも確かめる。
    """
    uid = os.geteuid()
    # 1. 未解決の経路上のシンボリックリンクと親ディレクトリを確かめる
    abs_path = Path(os.path.abspath(path))
    for p in reversed((abs_path, *abs_path.parents)):
        try:
            lst = os.lstat(p)
        except OSError as e:
            return f"{p} を確かめられません: {e}"
        if stat.S_ISLNK(lst.st_mode):
            if lst.st_uid not in (uid, 0):
                return f"{p} のシンボリックリンクの所有者が kiji ユーザーでも root でもありません"
            # シンボリックリンクが置かれた親ディレクトリが他人から書き込み可能なら、リンクを差し替えられ得る
            if p.parent != p:
                try:
                    pst = os.stat(p.parent)
                except OSError as e:
                    return f"{p.parent} を確かめられません: {e}"
                if err := _check_stat_safe(p.parent, pst, uid, allow_sticky=False):
                    return err
        else:
            if err := _check_stat_safe(p, lst, uid, allow_sticky=(p != abs_path)):
                return err

    # 2. 実体のパスとその上のディレクトリを確かめる
    real = Path(os.path.realpath(path))
    for p in (real, *real.parents):
        try:
            st = os.stat(p)
        except OSError as e:
            return f"{p} を確かめられません: {e}"
        if err := _check_stat_safe(p, st, uid, allow_sticky=(p != real)):
            return err
    return None


def check_dir_safe(path: Path) -> None:
    """unsafe_dir_reason があれば BackupError にする(書き込む前に呼ぶ)。"""
    reason = unsafe_dir_reason(path)
    if reason:
        raise BackupError(f"バックアップの置き場所 {path} は安全ではないため使いません({reason})。"
                          "kiji ユーザーだけが書き込めるディレクトリ(例: 0700・kiji:kiji)を NEWS_BACKUP_DIR に"
                          "指定してください。")


def _create_new(path: Path) -> int:
    """path を新しく作って書き込み用に開く(既にあるファイルやシンボリックリンクは開かない)。"""
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)


def _touch_new(path: Path) -> None:
    """SQLite に渡す前に、空のファイルとして新しく作っておく(リンクや既存のファイルを SQLite に開かせない)。"""
    os.close(_create_new(path))


def _check_existing_ancestors_safe(path: Path) -> None:
    """作成前のディレクトリについて、すでに存在する最も近い親ディレクトリとその祖先が安全か確かめる。"""
    uid = os.geteuid()
    cur = Path(os.path.abspath(path))
    while not cur.exists() and not cur.is_symlink() and cur.parent != cur:
        cur = cur.parent
    if cur.is_symlink():
        raise BackupError(f"バックアップの置き場所 {path} の途中にシンボリックリンク {cur} があるため使いません。")
    real = Path(os.path.realpath(cur))
    for p in (real, *real.parents):
        try:
            st = os.stat(p)
        except OSError as e:
            raise BackupError(f"バックアップの置き場所 {path} の親ディレクトリ {p} を確かめられません: {e}") from e
        if err := _check_stat_safe(p, st, uid, allow_sticky=True):
            raise BackupError(f"バックアップの置き場所 {path} は安全ではないため使いません({err})。")


def _ensure_dir(path: Path) -> None:
    """置き場所が無ければ作る。既にあるディレクトリの所有者・権限は変えない。"""
    if path.is_symlink():
        return
    try:
        if path.is_dir():
            return
    except OSError:
        pass  # 確かめられないときは作ってみて、失敗したら理由を伝える
    _check_existing_ancestors_safe(path)
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        # 新しく作ったディレクトリだけ、リンクをたどらず権限を 0700 に揃える
        lst = os.lstat(path)
        if stat.S_ISDIR(lst.st_mode) and not stat.S_ISLNK(lst.st_mode):
            os.chmod(path, 0o700)
    except OSError as e:
        raise BackupError(f"バックアップの置き場所 {path} を作れません(kiji ユーザーの権限を確認してください): {e}") from e


@contextlib.contextmanager
def _lock(directory: Path):
    """タイマーと手動の実行、復元が同時に走らないようにする。"""
    _ensure_dir(directory)
    check_dir_safe(directory)
    real_dir = Path(os.path.realpath(directory))
    try:
        fd = os.open(real_dir / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)
    except OSError as e:
        raise BackupError(f"バックアップの置き場所 {directory} に書き込めません"
                          f"(kiji ユーザーが書き込めるか確認してください): {e}") from e
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _Busy("別のバックアップまたは復元が実行中です。しばらく待ってからやり直してください。")
        yield
    finally:
        os.close(fd)


def list_backups(settings: Settings) -> list[BackupFile]:
    """バックアップの一覧(新しい順)。置き場所を読めないときは BackupError。"""
    d = backup_dir(settings)
    try:
        if not d.is_dir():
            return []
        entries = list(d.iterdir())
    except OSError as e:
        raise BackupError(f"バックアップの置き場所 {d} を読めません: {e}") from e
    out = []
    for p in entries:
        m = NAME_RE.match(p.name)
        if not m:
            continue
        try:
            st = p.stat()
        except OSError:  # 一覧を取ったあとに消えたものなど
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        try:
            taken = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
        except ValueError:
            continue
        out.append(BackupFile(p, st.st_size, taken))
    out.sort(key=lambda b: (b.taken_at, b.name), reverse=True)
    return out


def _uri(path: Path, mode: str) -> str:
    """SQLite の URI ファイル名(パスに ? # % があっても正しく扱えるよう、URI として符号化する)。"""
    return Path(path).absolute().as_uri() + f"?mode={mode}"


def _need_space(directory: Path, need: int, what: str) -> None:
    """directory のあるディスクに need バイト以上の空きがなければ BackupError。"""
    try:
        free = shutil.disk_usage(directory).free
    except OSError:
        return  # 確かめられないときは、実際に書き込んでみて失敗したらそこで止める
    if free < need:
        raise BackupError(f"{what}のための空き容量が足りません({directory} の空き {human_size(free)}、"
                          f"必要な見込み {human_size(need)})。不要なファイルを消してからやり直してください。")


def _db_size(path: Path) -> int:
    """データベースの大きさ(WAL に残っている分を含む)。"""
    total = 0
    for p in (path, Path(str(path) + "-wal")):
        with contextlib.suppress(OSError):
            total += p.stat().st_size
    return total


def _gzip_size(path: Path) -> int:
    """gzip を展開したあとの大きさの見込み(末尾の ISIZE。4GB 以上は正しくないので圧縮後の大きさから見積もる)。"""
    size = path.stat().st_size
    if not path.name.endswith(".gz"):
        return size
    try:
        with open(path, "rb") as f:
            f.seek(-4, os.SEEK_END)
            isize = int.from_bytes(f.read(4), "little")
    except OSError:
        isize = 0
    if size >= 0xFFFFFFFF or isize < size:
        return size * 4
    return isize


def _remove_stale_temp(directory: Path, pattern: re.Pattern) -> None:
    """途中で止まったときに残った作業用ファイルのうち、1 日以上前のものを消す。"""
    limit = datetime.now().timestamp() - TEMP_MAX_AGE_SECONDS
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for p in entries:
        if not pattern.match(p.name):
            continue
        with contextlib.suppress(OSError):
            st = p.lstat()
            if stat.S_ISREG(st.st_mode) and st.st_mtime < limit:
                p.unlink()


def _check_sqlite(path: Path) -> None:
    """SQLite のデータベースとして読めて、kiji のデータが入っているか確かめる。"""
    try:
        conn = sqlite3.connect(_uri(path, "ro"), uri=True)
        try:
            row = conn.execute("PRAGMA quick_check").fetchone()
            if not row or row[0] != "ok":
                raise BackupError(f"データベースが壊れています: {row[0] if row else '不明'}")
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'users'").fetchone():
                raise BackupError("kiji のデータベースではありません(users テーブルがありません)。")
        finally:
            conn.close()
    except sqlite3.DatabaseError as e:
        raise BackupError(f"SQLite のデータベースとして読めません: {e}") from e


def _copy_db(src_path: Path, dst_path: Path) -> None:
    """オンラインバックアップ API で src を dst に複製する(書き込み中でも整合性のある複製になる)。"""
    src = sqlite3.connect(str(src_path), timeout=30)
    try:
        src.execute("PRAGMA busy_timeout = 30000")
        dst = sqlite3.connect(str(dst_path))
        try:
            src.backup(dst)
            # 復元先は 1 ファイルで扱えるよう、WAL ではなく通常のジャーナルにしておく
            dst.execute("PRAGMA journal_mode = DELETE")
        finally:
            dst.close()
    finally:
        src.close()


_LOG_INSERT = "INSERT INTO job_log(kind, started_at, finished_at, detail) VALUES ('backup', ?, ?, ?)"
# 記録は直近の分だけ残す
_LOG_PRUNE = """DELETE FROM job_log WHERE kind = 'backup' AND id NOT IN
                (SELECT id FROM job_log WHERE kind = 'backup' ORDER BY id DESC LIMIT 30)"""


def _record(db: Database | Path | None, started: str, detail: dict) -> None:
    """結果を job_log に記録する。

    db が Path のとき(管理コマンド)は、Database を作らずに(空のデータベースを作ったり移行処理を
    走らせたりせずに)既存のファイルにだけ書く。
    """
    if db is None:
        return
    args = (started, now_iso(), json.dumps(detail, ensure_ascii=False))
    try:
        if isinstance(db, Database):
            db.execute(_LOG_INSERT, args)
            db.execute(_LOG_PRUNE)
            return
        if not Path(db).is_file():
            return
        conn = sqlite3.connect(_uri(Path(db), "rw"), uri=True, timeout=30)
        try:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'job_log'").fetchone():
                conn.execute(_LOG_INSERT, args)
                conn.execute(_LOG_PRUNE)
                conn.commit()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        pass


def _fail_detail(e: Exception) -> dict:
    return {"ok": False, "error": str(e) or type(e).__name__}


def run_backup(settings: Settings, db: Database | Path | None = None, rotate: bool = True) -> BackupFile:
    """今すぐバックアップを取り、古い世代を消す。結果を job_log に記録する。

    db にはアプリの Database か、データベースファイルのパス(管理コマンドから)を渡す。
    記録はロックを取ったまま行う(復元と重ならないようにする)。
    """
    started = now_iso()
    src = settings.db_path
    if not src.is_file():
        # データベースが無いときは記録もしない(記録のために空のデータベースを作らない)
        raise BackupError(f"データベースが見つかりません: {src}")
    old_umask = os.umask(0o077)
    try:
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(_lock(backup_dir(settings)))
            except _Busy:
                raise  # 実行中のほうが結果を記録する
            except Exception as e:
                _record(db, started, _fail_detail(e))
                raise
            try:
                result, removed = _run_backup(settings, rotate)
            except Exception as e:
                _record(db, started, _fail_detail(e))
                raise
            _record(db, started, {"ok": True, "file": result.name, "size": result.size, "removed": removed})
            return result
    finally:
        os.umask(old_umask)


def _run_backup(settings: Settings, rotate: bool) -> tuple[BackupFile, list[str]]:
    """ロックを取った状態で呼ぶ。"""
    src = settings.db_path
    if not src.is_file():
        raise BackupError(f"データベースが見つかりません: {src}")
    d = backup_dir(settings)
    _remove_stale_temp(d, TEMP_RE)
    # 作業用の複製(データベースと同じ大きさ)と圧縮したファイルを置く分
    _need_space(d, int(_db_size(src) * SPACE_MARGIN), "バックアップ")
    now = datetime.now()
    final = d / f"news-{now:%Y%m%d-%H%M%S}.db.gz"
    tmp_db = d / f".{final.name}.tmp.db"
    tmp_gz = d / f".{final.name}.part"
    created: list[Path] = []
    try:
        try:
            _touch_new(tmp_db)
            created.append(tmp_db)
        except FileExistsError as e:
            raise BackupError(f"作業用のファイル {tmp_db} が既にあります。少し待ってからやり直してください。") from e
        _copy_db(src, tmp_db)
        _check_sqlite(tmp_db)
        try:
            fd = _create_new(tmp_gz)
        except FileExistsError as e:
            raise BackupError(f"作業用のファイル {tmp_gz} が既にあります。少し待ってからやり直してください。") from e
        created.append(tmp_gz)
        with os.fdopen(fd, "wb") as raw, open(tmp_db, "rb") as fin, \
                gzip.GzipFile(filename="", mode="wb", compresslevel=6, fileobj=raw) as fout:
            shutil.copyfileobj(fin, fout, 1024 * 1024)
        os.replace(tmp_gz, final)
        created.remove(tmp_gz)
    finally:
        # 自分で作ったものだけを消す(既にあった同じ名前のファイルは消さない)
        for p in (*created, *((Path(str(tmp_db) + "-journal"),) if tmp_db in created else ())):
            with contextlib.suppress(FileNotFoundError):
                p.unlink()
    removed = prune(settings) if rotate and settings.backup_keep > 0 else []
    return BackupFile(final, final.stat().st_size, now.replace(microsecond=0)), removed


def prune(settings: Settings) -> list[str]:
    """新しいものから backup_keep 世代を残して消す。消したファイル名を返す。"""
    keep = settings.backup_keep
    if keep <= 0:
        return []
    removed = []
    for b in list_backups(settings)[keep:]:
        with contextlib.suppress(FileNotFoundError):
            b.path.unlink()
            removed.append(b.name)
    return removed


def resolve_backup_path(settings: Settings, name: str, cwd: str | None = None) -> Path:
    """restore に渡されたファイル名を実際のパスにする。

    絶対パスならそのまま。スラッシュを含まない名前は、まずバックアップの置き場所から探す(一覧に出る名前)。
    そのあと、呼び出したときのカレントディレクトリからの相対パスとして探す。
    kiji ユーザーで読めない場所(/root や 0750 のホームディレクトリなど)は、例外にせず分かるように伝える。
    """
    p = Path(name)
    d = backup_dir(settings)
    tried: list[Path] = []
    if p.is_absolute():
        tried.append(p)
    else:
        bare = "/" not in name and os.sep not in name
        if bare:
            tried.append(d / p)
        if cwd:
            tried.append(Path(cwd) / p)
        tried.append(Path.cwd() / p)
        if not bare:
            tried.append(d / p)
    unreadable: Path | None = None
    for t in tried:
        try:
            st = os.stat(t)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:  # 途中のディレクトリを kiji ユーザーが開けない(あるかどうかも分からない)
            unreadable = unreadable or t
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        try:
            with open(t, "rb"):
                pass
        except OSError:
            unreadable = unreadable or t
            continue
        return t
    if unreadable is not None:
        raise BackupError(f"{unreadable} を kiji ユーザーで読めません(またはその場所を確かめられません)。"
                          f"バックアップの置き場所 {d} にコピーして kiji ユーザーが読めるようにしてから、"
                          f"ファイル名だけを指定してやり直してください"
                          f"(例: sudo install -m 0600 -o kiji -g kiji ファイル {d}/)。")
    raise BackupError(f"ファイルが見つかりません: {name}(kiji-admin backups で一覧を確認してください)")


def service_active(unit: str = "kiji") -> bool:
    """systemd で kiji が動いているか(systemd が無ければ False)。"""
    if not shutil.which("systemctl"):
        return False
    try:
        r = subprocess.run(["systemctl", "is-active", "--quiet", unit], timeout=10, check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def restore(settings: Settings, source: Path) -> RestoreResult:
    """バックアップ(.db.gz または .db)を現在のデータベースに戻す。

    戻す前に、今のデータベースを同じディレクトリに news.db.pre-restore-YYYYMMDD-HHMMSS として退避する
    (新しいものから KEEP_PRE_RESTORE 個を残す)。戻したデータベースのログイン状態(セッション)はすべて消す
    (バックアップを取ったあとにログアウトしたセッションが使えるようにならないため)。
    サーバ(kiji サービス)は止めてから実行すること。
    """
    dest = settings.db_path
    d = backup_dir(settings)
    old_umask = os.umask(0o077)
    try:
        with _lock(d):
            # 作業用の複製と退避はデータベースと同じディレクトリに作るので、そこもほかの利用者が書き換えられないこと
            reason = unsafe_dir_reason(dest.parent)
            if reason:
                raise BackupError(f"データのディレクトリ {dest.parent} は安全ではないため復元しません({reason})。"
                                  "kiji ユーザーだけが書き込めるようにしてからやり直してください。")
            _remove_stale_temp(dest.parent, RESTORE_TEMP_RE)
            tmp = dest.parent / f".restore-{os.getpid()}.db"
            # 同じ PID で途中で止まったときの残り(とリンク)を消してから、新しく作る
            for p in (tmp, *(Path(str(tmp) + x) for x in ("-journal", "-wal", "-shm"))):
                with contextlib.suppress(FileNotFoundError):
                    p.unlink()
            try:
                # 1. 展開して中身を確かめる(壊れたファイルで上書きしない)
                try:
                    _need_space(dest.parent, int(_gzip_size(source) * SPACE_MARGIN), "バックアップの展開")
                    with os.fdopen(_create_new(tmp), "wb") as fout:
                        if source.name.endswith(".gz"):
                            with gzip.open(source, "rb") as fin:
                                shutil.copyfileobj(fin, fout, 1024 * 1024)
                        else:
                            with open(source, "rb") as fin:
                                shutil.copyfileobj(fin, fout, 1024 * 1024)
                except (OSError, EOFError) as e:
                    raise BackupError(f"バックアップを読めません: {e}") from e
                _check_sqlite(tmp)
                # 2. 戻す内容から、ログイン状態を消しておく
                cleared = _clear_sessions(tmp)
                saved = None
                if dest.is_file():
                    # ほかのプロセスが使っていないか先に確かめる(退避より前に止める)
                    conn = sqlite3.connect(str(dest), timeout=5)
                    try:
                        _leave_wal(conn)
                    finally:
                        conn.close()
                    # 退避の複製と、書き戻すときのジャーナル・増える分
                    current = _db_size(dest)
                    _need_space(dest.parent, int((current + max(current, tmp.stat().st_size)) * SPACE_MARGIN),
                                "復元前のデータベースの退避と書き戻し")
                    # 3. 今のデータベースを退避する(WAL に残っている分も含めて複製する)
                    saved = dest.parent / f"{dest.name}.pre-restore-{datetime.now():%Y%m%d-%H%M%S}"
                    try:
                        _touch_new(saved)
                    except FileExistsError as e:
                        saved = None
                        raise BackupError(f"退避先 {e.filename} が既にあります。1 秒待ってからやり直してください。") from e
                    try:
                        _copy_db(dest, saved)
                        os.chmod(saved, 0o600)
                    except BaseException:
                        # 途中までの退避は残さない(元のデータベースはまだそのまま)
                        with contextlib.suppress(FileNotFoundError):
                            saved.unlink()
                        raise
                # 4. バックアップ API で書き戻す(ファイルを置き換えないので、所有者・権限・WAL の扱いがそのまま)
                _copy_into(tmp, dest)
            finally:
                for p in (tmp, *(Path(str(tmp) + x) for x in ("-journal", "-wal", "-shm"))):
                    with contextlib.suppress(FileNotFoundError):
                        p.unlink()
            removed = _prune_pre_restore(dest) if saved is not None else []
            return RestoreResult(saved, removed, cleared)
    finally:
        os.umask(old_umask)


def _clear_sessions(path: Path) -> int:
    """戻す内容(作業用の複製)からログイン状態(セッション)・確認待ち・OAuth 接続・MCP トークンを
    すべて消す(バックアップ後に失効・取り消し済みの資格情報が復活しないように)。消したセッションの数を返す。"""
    try:
        conn = sqlite3.connect(str(path))
        try:
            targets = (
                "sessions", "login_challenges", "passkey_challenges",
                "oauth_codes", "oauth_access", "oauth_grants", "mcp_tokens",
            )
            placeholders = ", ".join("?" * len(targets))
            tables = {r[0] for r in conn.execute(
                f"SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ({placeholders})", targets)}
            if not tables:
                return 0
            n = conn.execute("DELETE FROM sessions").rowcount if "sessions" in tables else 0
            for tbl in ("login_challenges", "passkey_challenges", "oauth_codes", "oauth_access", "oauth_grants", "mcp_tokens"):
                if tbl in tables:
                    conn.execute(f"DELETE FROM {tbl}")
            conn.commit()
            # 書き戻すときに読み取り専用で開けるよう、通常のジャーナルにしておく
            conn.execute("PRAGMA journal_mode = DELETE")
            return max(n, 0)
        finally:
            conn.close()
    except sqlite3.Error as e:
        raise BackupError(f"戻す内容からログイン状態を消せません: {e}") from e


def _prune_pre_restore(dest: Path) -> list[str]:
    """復元前に退避したデータベースを、新しいものから KEEP_PRE_RESTORE 個だけ残す。"""
    pattern = re.compile(rf"^{re.escape(dest.name)}\.pre-restore-\d{{8}}-\d{{6}}$")
    try:
        names = sorted((p.name for p in dest.parent.iterdir() if pattern.match(p.name)), reverse=True)
    except OSError:
        return []
    removed = []
    for name in names[KEEP_PRE_RESTORE:]:
        with contextlib.suppress(FileNotFoundError):
            (dest.parent / name).unlink()
            removed.append(name)
    return removed


def _leave_wal(conn: sqlite3.Connection) -> None:
    """ページの大きさが違っても書き戻せるよう、いったん通常のジャーナルにする。

    ほかのプロセス(動いているサーバなど)が開いているとここで失敗するので、書き戻す前に止められる。
    """
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
    except sqlite3.OperationalError as e:
        raise BackupError("データベースを使っているプロセスがあります。kiji のサーバを止めてから"
                          f"やり直してください({e})。") from e


def _copy_into(src_path: Path, dest_path: Path) -> None:
    src = sqlite3.connect(_uri(src_path, "ro"), uri=True)
    try:
        dst = sqlite3.connect(str(dest_path), timeout=30)
        try:
            dst.execute("PRAGMA busy_timeout = 30000")
            _leave_wal(dst)
            src.backup(dst)
            dst.execute("PRAGMA journal_mode = WAL")
            dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            dst.close()
    finally:
        src.close()


def _last_log(db: Database | None, settings: Settings):
    sql = "SELECT finished_at, detail FROM job_log WHERE kind = 'backup' ORDER BY id DESC LIMIT 1"
    if db is not None:
        return db.one(sql)
    # 管理コマンドから: Database を作らず(空のデータベースを作らず)、あるときだけ読み取り専用で読む
    path = settings.db_path
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(_uri(path, "ro"), uri=True, timeout=10)
        try:
            conn.row_factory = sqlite3.Row
            return conn.execute(sql).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def status(db: Database | None, settings: Settings) -> dict:
    """管理画面に出す、最後のバックアップの状況。"""
    dir_error = None
    try:
        files = list_backups(settings)
    except BackupError as e:
        files = []
        dir_error = str(e)
    # 置き場所がほかの利用者に書き換えられる(バックアップを取らない)ときの理由
    dir_unsafe = None
    with contextlib.suppress(OSError):
        if settings.backup_dir.is_dir():
            dir_unsafe = unsafe_dir_reason(settings.backup_dir)
    latest = files[0] if files else None
    last = _last_log(db, settings)
    error = None
    error_at = None
    if last and last["detail"]:
        try:
            d = json.loads(last["detail"])
        except ValueError:
            d = {}
        if not d.get("ok", True):
            error = d.get("error") or "不明なエラー"
            error_at = last["finished_at"]
    stale = False
    if latest is not None:
        age_h = (datetime.now() - latest.taken_at).total_seconds() / 3600
        stale = age_h > STALE_HOURS
        latest_iso = latest.taken_at.astimezone().astimezone(timezone.utc).isoformat()
    else:
        latest_iso = None
    return {
        "enabled": settings.backup_keep > 0,
        "keep": settings.backup_keep,
        "dir": str(settings.backup_dir),
        "latest": latest,
        "latest_at": latest_iso,
        "count": len(files),
        "error": error,
        "error_at": error_at,
        "stale": stale,
        # 置き場所を読めない(権限など)ときの理由
        "dir_error": dir_error,
        "dir_unsafe": dir_unsafe,
    }


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"
