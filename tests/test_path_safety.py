"""ファイルパスの扱い(シンボリックリンク・置き場所の権限・管理コマンドのファイル)の試験(v0.1.33 の監査)。"""
import dataclasses
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from newsreader import __main__ as cli
from newsreader import backup, buildinfo
from newsreader.db import Database

from .conftest import make_user

ROOT = Path(__file__).resolve().parent.parent
FIXED = datetime(2026, 12, 20, 12, 0, 0)


class _FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FIXED if tz is None else FIXED.replace(tzinfo=tz)


def _close(db):
    conn = getattr(db._local, "conn", None)
    if conn is not None:
        conn.close()
        db._local.conn = None


def _victim(tmp_path) -> Path:
    v = tmp_path / "victim.txt"
    v.write_bytes(b"keep me")
    return v


# --- 置き場所の安全確認 ------------------------------------------------------------------


def test_private_dir_is_safe(tmp_path):
    d = tmp_path / "b"
    d.mkdir(mode=0o700)
    assert backup.unsafe_dir_reason(d) is None


@pytest.mark.parametrize("mode", [0o777, 0o1777, 0o703])
def test_world_writable_dir_is_unsafe_even_with_sticky_bit(tmp_path, mode):
    d = tmp_path / "shared"
    d.mkdir()
    os.chmod(d, mode)
    assert "ほかのユーザーが書き込めます" in backup.unsafe_dir_reason(d)


def test_sticky_parent_is_allowed_but_plain_writable_parent_is_not(tmp_path):
    parent = tmp_path / "p"
    parent.mkdir()
    child = parent / "b"
    child.mkdir(mode=0o700)
    os.chmod(parent, 0o1777)  # /tmp と同じ形: ほかの人は child を消したり名前を変えたりできない
    assert backup.unsafe_dir_reason(child) is None
    os.chmod(parent, 0o777)  # スティッキービットが無いと child を差し替えられる
    assert str(parent) in backup.unsafe_dir_reason(child)


def test_group_writable_dir_depends_on_other_members(tmp_path, monkeypatch):
    d = tmp_path / "g"
    d.mkdir()
    os.chmod(d, 0o770)
    monkeypatch.setattr(backup, "_group_has_others", lambda gid, uid: False)
    assert backup.unsafe_dir_reason(d) is None  # 自分だけのグループ(kiji グループなど)
    monkeypatch.setattr(backup, "_group_has_others", lambda gid, uid: True)
    assert "グループのほかの利用者" in backup.unsafe_dir_reason(d)


def test_symlinked_dir_is_checked_at_its_target(tmp_path):
    target = tmp_path / "t"
    target.mkdir()
    os.chmod(target, 0o777)
    link = tmp_path / "link"
    link.symlink_to(target)
    assert backup.unsafe_dir_reason(link) is not None


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="所有者を変えるには root が要る")
def test_dir_owned_by_another_user_is_unsafe(tmp_path):
    d = tmp_path / "other"
    d.mkdir(mode=0o700)
    os.chown(d, 65534, 65534)
    assert "所有者" in backup.unsafe_dir_reason(d)


# --- バックアップ ------------------------------------------------------------------------


def test_backup_refuses_shared_dir_without_writing(db, settings, tmp_path):
    make_user(db, "kanri")
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o777)
    s = dataclasses.replace(settings, backup_dir=shared)
    with pytest.raises(backup.BackupError, match="安全ではない"):
        backup.run_backup(s, db)
    assert list(shared.iterdir()) == []  # .lock も作らない
    row = db.one("SELECT detail FROM job_log WHERE kind = 'backup'")
    assert '"ok": false' in row["detail"]
    st = backup.status(db, s)
    assert st["dir_unsafe"] and "ほかのユーザー" in st["dir_unsafe"]


def test_lock_symlink_is_not_followed(db, settings, tmp_path):
    make_user(db, "kanri")
    settings.backup_dir.mkdir(mode=0o700)
    victim = _victim(tmp_path)
    (settings.backup_dir / ".lock").symlink_to(victim)
    with pytest.raises(backup.BackupError):
        backup.run_backup(settings, db)
    assert victim.read_bytes() == b"keep me"


@pytest.mark.parametrize("suffix", [".tmp.db", ".part"])
def test_planted_temp_symlink_is_not_followed(db, settings, tmp_path, monkeypatch, suffix):
    make_user(db, "kanri")
    monkeypatch.setattr(backup, "datetime", _FixedDateTime)
    d = settings.backup_dir
    d.mkdir(mode=0o700)
    victim = _victim(tmp_path)
    planted = d / f".news-{FIXED:%Y%m%d-%H%M%S}.db.gz{suffix}"
    planted.symlink_to(victim)
    with pytest.raises(backup.BackupError, match="既にあります"):
        backup.run_backup(settings, db)
    assert victim.read_bytes() == b"keep me"
    assert planted.is_symlink()  # 自分で作っていないものは消さない
    # 作業用の複製は残さない(リンクが .part のときは、先に作った .tmp.db を消している)
    assert {p.name for p in d.iterdir()} == {".lock", planted.name}


def test_backup_still_works_and_is_readable(db, settings):
    make_user(db, "kanri")
    b = backup.run_backup(settings, db)
    import gzip
    with gzip.open(b.path, "rb") as f:
        assert f.read(16) == b"SQLite format 3\x00"
    assert sorted(p.name for p in settings.backup_dir.iterdir()) == sorted([b.name, ".lock"])


# --- 復元 ---------------------------------------------------------------------------------


def test_restore_does_not_follow_planted_work_file(db, settings, tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "service_active", lambda unit="kiji": False)
    make_user(db, "before")
    b = backup.run_backup(settings, db)
    make_user(db, "after")
    _close(db)
    victim = _victim(tmp_path)
    planted = settings.db_path.parent / f".restore-{os.getpid()}.db"
    planted.symlink_to(victim)
    backup.restore(settings, b.path)
    assert victim.read_bytes() == b"keep me"
    assert not planted.exists() and not planted.is_symlink()
    fresh = Database(settings.db_path)
    assert [r["username"] for r in fresh.query("SELECT username FROM users")] == ["before"]


def test_restore_refuses_shared_data_dir(db, settings, monkeypatch, tmp_path_factory):
    monkeypatch.setattr(backup, "service_active", lambda unit="kiji": False)
    # バックアップの置き場所はデータのディレクトリの外(下にあると、置き場所の確認のほうで先に止まる)
    settings = dataclasses.replace(settings, backup_dir=tmp_path_factory.mktemp("bk") / "backups")
    make_user(db, "before")
    b = backup.run_backup(settings, db)
    _close(db)
    os.chmod(settings.data_dir, 0o777)
    try:
        with pytest.raises(backup.BackupError, match="データのディレクトリ"):
            backup.restore(settings, b.path)
    finally:
        os.chmod(settings.data_dir, 0o700)


# --- 動いている版の記録 ----------------------------------------------------------------------


def test_write_running_does_not_follow_temp_symlink(tmp_path):
    victim = _victim(tmp_path)
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    (data / f".{buildinfo.RUNNING_FILE}.{os.getpid()}.tmp").symlink_to(victim)
    buildinfo.write_running(data, buildinfo.current(), "2026-12-20T00:00:00+00:00")
    assert victim.read_bytes() == b"keep me"


# --- 管理コマンドに渡すファイル -----------------------------------------------------------


def test_cli_relative_file_is_read_from_callers_directory(db, settings, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "settings", settings)
    make_user(db, "kanri")
    caller = tmp_path / "caller"
    caller.mkdir()
    (caller / "profile.txt").write_text("呼び出した場所のプロファイル\r\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"  # kiji-admin が移動する先(/opt/kiji/app)の代わり
    elsewhere.mkdir()
    (elsewhere / "profile.txt").write_text("設置先のプロファイル", encoding="utf-8")
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("KIJI_CALLER_CWD", str(caller))
    cli.main(["set-profile", "kanri", "profile.txt"])
    row = Database(settings.db_path).one("SELECT interest_profile FROM users WHERE username = 'kanri'")
    assert row["interest_profile"] == "呼び出した場所のプロファイル"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO が作れない")
def test_cli_refuses_non_regular_file_without_blocking(tmp_path, monkeypatch):
    monkeypatch.delenv("KIJI_CALLER_CWD", raising=False)
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    with pytest.raises(SystemExit, match="通常のファイルではありません"):
        cli._read_input_file(str(fifo), 1024)


def test_cli_refuses_too_large_file(tmp_path, monkeypatch):
    monkeypatch.delenv("KIJI_CALLER_CWD", raising=False)
    big = tmp_path / "big.opml"
    big.write_bytes(b"x" * 2048)
    with pytest.raises(SystemExit, match="大きすぎます"):
        cli._read_input_file(str(big), 1024)
    assert cli._read_input_file(str(big), 4096) == b"x" * 2048


# --- install.sh(root で実行する部分) ---------------------------------------------------------


def _backup_dir_block() -> str:
    text = (ROOT / "deploy" / "install.sh").read_text()
    head = 'if [ ! -e "$BACKUP_DIR" ] && [ ! -L "$BACKUP_DIR" ]; then'
    return head + text.split(head, 1)[1].split("\nfi\n", 1)[0] + "\nfi\n"


@pytest.mark.skipif(shutil.which("bash") is None or not hasattr(os, "geteuid") or os.geteuid() != 0
                    or shutil.which("chown") is None, reason="root と bash が要る")
@pytest.mark.parametrize("case", ["missing", "symlink-to-dir", "dangling-symlink"])
def test_install_sh_backup_dir_creation_does_not_follow_links(tmp_path, case):
    """install.sh の置き場所を作る部分を root で実行し、リンクの先の所有者・権限を変えないことを確かめる。"""
    import pwd
    try:
        pwd.getpwnam("kiji")
    except KeyError:
        pytest.skip("kiji ユーザーが無い")
    data = tmp_path / "data"
    data.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir(mode=0o755)
    b = data / "backups"
    if case == "symlink-to-dir":
        b.symlink_to(victim)
    elif case == "dangling-symlink":
        b.symlink_to(tmp_path / "nothere")
    script = tmp_path / "block.sh"
    script.write_text(_backup_dir_block())
    r = subprocess.run(["bash", "-c", 'set -euo pipefail; BACKUP_DIR="$1"; . "$2"', "x", str(b), str(script)],
                       capture_output=True, text=True, timeout=30, env={**os.environ, "PY": sys.executable})
    assert r.returncode == 0, r.stderr
    st = victim.stat()
    assert (st.st_uid, st.st_mode & 0o7777) == (0, 0o755)
    assert not (tmp_path / "nothere").exists()
    if case == "missing":
        st = b.lstat()
        assert pwd.getpwuid(st.st_uid).pw_name == "kiji" and st.st_mode & 0o7777 == 0o700
