"""バックアップ・復元の不具合修正の回帰テスト。"""
import dataclasses
import errno
import gzip
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from newsreader import __main__ as cli
from newsreader import auth, backup
from newsreader.app import create_app
from newsreader.config import load_settings
from newsreader.db import Database

from .conftest import make_user
from .test_backup import _close

ROOT = Path(__file__).resolve().parent.parent


def _stopped(monkeypatch, settings):
    monkeypatch.setattr(cli, "settings", settings)
    monkeypatch.setattr(backup, "service_active", lambda unit="kiji": False)


# --- restore に渡すファイル名(#2) -------------------------------------------------------------

def test_bare_name_prefers_backup_dir(db, settings, tmp_path, monkeypatch):
    b = backup.run_backup(settings, db)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / b.name).write_bytes(b"other")
    assert backup.resolve_backup_path(settings, b.name, str(cwd)) == b.path
    # スラッシュを含む相対パスは呼び出した場所から探す
    assert backup.resolve_backup_path(settings, "./" + b.name, str(cwd)) == cwd / b.name


def _deny(monkeypatch, denied: Path, real=os.stat):
    def fake_stat(p, *a, **k):
        if str(p).startswith(str(denied)):
            raise PermissionError(errno.EACCES, "Permission denied", str(p))
        return real(p, *a, **k)
    monkeypatch.setattr(backup.os, "stat", fake_stat)


def test_unreadable_caller_dir_gives_clear_message(settings, tmp_path, monkeypatch):
    home = tmp_path / "root"
    home.mkdir()
    (home / "copy.db.gz").write_bytes(b"x")
    _deny(monkeypatch, home)
    with pytest.raises(backup.BackupError, match="kiji ユーザーで読めません") as e:
        backup.resolve_backup_path(settings, "copy.db.gz", str(home))
    assert str(settings.backup_dir) in str(e.value)


def test_unreadable_file_gives_clear_message(settings, tmp_path, monkeypatch):
    f = tmp_path / "copy.db.gz"
    f.write_bytes(b"x")
    real_open = open

    def fake_open(p, *a, **k):
        if str(p) == str(f):
            raise PermissionError(errno.EACCES, "Permission denied", str(p))
        return real_open(p, *a, **k)
    monkeypatch.setattr(backup, "open", fake_open, raising=False)
    with pytest.raises(backup.BackupError, match="kiji ユーザーで読めません"):
        backup.resolve_backup_path(settings, str(f))


def test_cli_restore_unreadable_path_exits_without_traceback(settings, tmp_path, monkeypatch):
    _stopped(monkeypatch, settings)
    home = tmp_path / "root"
    home.mkdir()
    _deny(monkeypatch, home)
    monkeypatch.setenv("KIJI_CALLER_CWD", str(home))
    with pytest.raises(SystemExit) as e:
        cli.main(["restore", "news-20260101-000000.db.gz", "--yes"])
    assert "kiji ユーザーで読めません" in str(e.value)


# --- 置き場所の権限(#3, #6) ---------------------------------------------------------------------

def test_existing_backup_dir_permissions_unchanged(db, settings):
    settings.backup_dir.mkdir(mode=0o755)
    os.chmod(settings.backup_dir, 0o755)
    backup.run_backup(settings, db)
    assert stat.S_IMODE(os.stat(settings.backup_dir).st_mode) == 0o755


def test_unwritable_backup_dir_is_reported(db, settings, monkeypatch):
    make_user(db, "kanri")
    settings.backup_dir.mkdir()
    real_open = os.open

    def fake_open(p, *a, **k):
        if str(p).endswith(".lock"):
            raise PermissionError(errno.EACCES, "Permission denied", str(p))
        return real_open(p, *a, **k)
    monkeypatch.setattr(backup.os, "open", fake_open)
    with pytest.raises(backup.BackupError, match="書き込めません"):
        backup.run_backup(settings, db)
    assert "書き込めません" in backup.status(db, settings)["error"]


def _unreadable_dir(monkeypatch, settings):
    real = Path.iterdir

    def fake(self):
        if self == settings.backup_dir:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real(self)
    monkeypatch.setattr(Path, "iterdir", fake)


def test_unreadable_backup_dir_in_status_and_admin(db, settings, monkeypatch):
    make_user(db, "kanri")
    settings.backup_dir.mkdir()
    _unreadable_dir(monkeypatch, settings)
    with pytest.raises(backup.BackupError, match="読めません"):
        backup.list_backups(settings)
    st = backup.status(db, settings)
    assert st["dir_error"] and st["latest"] is None
    with TestClient(create_app(settings, db)) as client:
        client.post("/login", data={"username": "kanri", "password": "correct-horse-1"})
        r = client.get("/admin")
    assert r.status_code == 200
    assert "置き場所を読めません" in r.text and "まだありません" not in r.text


def test_cli_backups_unreadable_dir(settings, monkeypatch):
    monkeypatch.setattr(cli, "settings", settings)
    settings.backup_dir.mkdir()
    _unreadable_dir(monkeypatch, settings)
    with pytest.raises(SystemExit) as e:
        cli.main(["backups"])
    assert "読めません" in str(e.value)


# --- 復元の表示と --force(#7, #8) ---------------------------------------------------------------

def test_restore_without_current_db_does_not_claim_saved(db, settings, monkeypatch, capsys):
    _stopped(monkeypatch, settings)
    make_user(db, "only")
    b = backup.run_backup(settings, db)
    _close(db)
    for p in settings.data_dir.glob("news.db*"):
        p.unlink()
    cli.main(["restore", b.name, "--yes"])
    out = capsys.readouterr().out
    assert "退避しました" not in out and "退避はしていません" in out
    assert not [p for p in settings.data_dir.iterdir() if "pre-restore" in p.name]
    assert Database(settings.db_path).one("SELECT username FROM users")["username"] == "only"


def test_force_still_refuses_when_db_in_use(db, settings, monkeypatch):
    monkeypatch.setattr(cli, "settings", settings)
    monkeypatch.setattr(backup, "service_active", lambda unit="kiji": True)
    make_user(db, "busy")
    b = backup.run_backup(settings, db)
    with pytest.raises(SystemExit) as e:
        cli.main(["restore", b.name, "--yes", "--force"])
    assert "サーバを止めて" in str(e.value)
    assert db.one("SELECT username FROM users")["username"] == "busy"


# --- データベースが無いときの管理コマンド(#9) ------------------------------------------------------

def test_cli_backup_without_db_does_not_create_it(settings, monkeypatch):
    monkeypatch.setattr(cli, "settings", settings)
    assert not settings.db_path.exists()
    with pytest.raises(SystemExit) as e:
        cli.main(["backup"])
    assert "データベースが見つかりません" in str(e.value)
    cli.main(["backups"])
    assert not settings.db_path.exists()


def test_cli_backup_records_result_in_db(db, settings, monkeypatch):
    monkeypatch.setattr(cli, "settings", settings)
    make_user(db, "kanri")
    cli.main(["backup"])
    row = db.one("SELECT detail FROM job_log WHERE kind = 'backup'")
    assert row and '"ok": true' in row["detail"]


def test_busy_lock_is_not_recorded(db, settings):
    import fcntl
    settings.backup_dir.mkdir()
    fd = os.open(settings.backup_dir / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(backup.BackupError, match="実行中"):
            backup.run_backup(settings, db)
    finally:
        os.close(fd)
    assert db.one("SELECT 1 FROM job_log WHERE kind = 'backup'") is None


# --- パスに ? # % があるとき(#10) -----------------------------------------------------------------

def test_paths_with_uri_special_characters(tmp_path, monkeypatch):
    data = tmp_path / "a?b#c%d"
    monkeypatch.setenv("NEWS_DATA_DIR", str(data))
    monkeypatch.delenv("NEWS_BACKUP_DIR", raising=False)
    s = dataclasses.replace(load_settings(), background_jobs=False)
    db = Database(s.db_path)
    make_user(db, "uri")
    b = backup.run_backup(s, db)
    make_user(db, "later")
    _close(db)
    r = backup.restore(s, b.path)
    assert r.saved is not None
    assert [x["username"] for x in Database(s.db_path).query("SELECT username FROM users")] == ["uri"]


# --- 空き容量と作業用ファイル(#11) ------------------------------------------------------------------

def _small_disk(monkeypatch, free):
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**12, 10**12 - free, free))


def test_backup_refuses_when_disk_is_full(db, settings, monkeypatch):
    make_user(db, "kanri")
    _small_disk(monkeypatch, 10)
    with pytest.raises(backup.BackupError, match="空き容量が足りません"):
        backup.run_backup(settings, db)
    assert [p.name for p in settings.backup_dir.iterdir()] == [".lock"]


def test_restore_refuses_when_disk_is_full(db, settings, monkeypatch):
    make_user(db, "keep")
    b = backup.run_backup(settings, db)
    make_user(db, "new")
    _close(db)
    _small_disk(monkeypatch, 10)
    with pytest.raises(backup.BackupError, match="空き容量が足りません"):
        backup.restore(settings, b.path)
    names = {r["username"] for r in Database(settings.db_path).query("SELECT username FROM users")}
    assert names == {"keep", "new"}
    assert not [p for p in settings.data_dir.iterdir() if "pre-restore" in p.name or p.name.startswith(".restore-")]


def test_gzip_size_estimate(tmp_path):
    f = tmp_path / "x.db.gz"
    f.write_bytes(gzip.compress(b"a" * 100000))
    assert backup._gzip_size(f) == 100000


def test_stale_temp_files_are_removed(db, settings):
    settings.backup_dir.mkdir()
    old = settings.backup_dir / ".news-20200101-000000.db.gz.tmp.db"
    old_part = settings.backup_dir / ".news-20200101-000000.db.gz.part"
    fresh = settings.backup_dir / ".news-20990101-000000.db.gz.part"
    other = settings.backup_dir / ".other.part"
    for p in (old, old_part, fresh, other):
        p.write_bytes(b"x")
    past = time.time() - 2 * 86400
    for p in (old, old_part, other):
        os.utime(p, (past, past))
    backup.run_backup(settings, db)
    assert not old.exists() and not old_part.exists()
    assert fresh.exists() and other.exists()


def test_keeps_only_latest_pre_restore_copies(db, settings, monkeypatch):
    make_user(db, "u")
    b = backup.run_backup(settings, db)
    _close(db)
    olds = [f"news.db.pre-restore-2026010{i}-000000" for i in range(1, 5)]
    for n in olds:
        (settings.data_dir / n).write_bytes(b"old")
    keep_other = settings.data_dir / "news.db.pre-restore-memo"
    keep_other.write_bytes(b"x")
    r = backup.restore(settings, b.path)
    left = sorted(p.name for p in settings.data_dir.iterdir() if p.name.startswith("news.db.pre-restore-2"))
    assert len(left) == backup.KEEP_PRE_RESTORE and r.saved.name in left
    assert sorted(r.removed) == olds[:2]
    assert keep_other.exists()


# --- 復元後のログイン状態(#12) ---------------------------------------------------------------------

def test_restore_clears_sessions(db, settings, monkeypatch, capsys):
    _stopped(monkeypatch, settings)
    uid = make_user(db, "sess")
    token, _ = auth.create_session(db, uid, 30)
    assert db.one("SELECT COUNT(*) AS n FROM sessions")["n"] == 1
    b = backup.run_backup(settings, db)
    _close(db)
    cli.main(["restore", b.name, "--yes"])
    out = capsys.readouterr().out
    assert "ログインし直す" in out and "パスワード" in out
    fresh = Database(settings.db_path)
    assert fresh.one("SELECT COUNT(*) AS n FROM sessions")["n"] == 0
    # バックアップの時点で有効だったセッションも使えない
    assert auth.load_session(fresh, token) is None


def test_restore_clears_login_challenges(db, settings, monkeypatch, capsys):
    """監査 2 回目 R6: バックアップの時点で 2 段階目を待っていたログインも、復元後には続けられない。"""
    from newsreader import twofa
    _stopped(monkeypatch, settings)
    uid = make_user(db, "chal")
    token, _ = twofa.create_challenge(db, uid, "/")
    assert twofa.load_challenge(db, token) is not None
    b = backup.run_backup(settings, db)
    _close(db)
    cli.main(["restore", b.name, "--yes"])
    capsys.readouterr()
    fresh = Database(settings.db_path)
    assert fresh.one("SELECT COUNT(*) AS n FROM login_challenges")["n"] == 0
    assert twofa.load_challenge(fresh, token) is None


# --- 設定と systemd のユニット(#14) ----------------------------------------------------------------

def test_relative_backup_dir_is_under_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("NEWS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NEWS_BACKUP_DIR", "bk")
    monkeypatch.chdir(tmp_path)
    assert load_settings().backup_dir == (tmp_path / "data" / "bk").resolve()
    monkeypatch.setenv("NEWS_BACKUP_DIR", str(tmp_path / "abs"))
    assert load_settings().backup_dir == (tmp_path / "abs").resolve()


def test_backup_service_hardening():
    text = (ROOT / "deploy" / "kiji-backup.service").read_text()
    for line in ("PrivateNetwork=true", "PrivateDevices=true", "RestrictAddressFamilies=AF_UNIX",
                 "NoNewPrivileges=true", "SystemCallFilter=@system-service"):
        assert line in text.splitlines()


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="systemd-analyze がない")
def test_backup_units_verify(tmp_path):
    svc = (ROOT / "deploy" / "kiji-backup.service").read_text()
    lines = []
    for line in svc.splitlines():
        if line.startswith("ExecStart="):
            line = "ExecStart=/usr/bin/env true"
        elif line.startswith("EnvironmentFile="):
            line = "EnvironmentFile=-" + line.split("=", 1)[1]
        elif line.startswith(("WorkingDirectory=", "User=", "Group=")):
            continue
        lines.append(line)
    (tmp_path / "kiji-backup.service").write_text("\n".join(lines) + "\n")
    shutil.copy(ROOT / "deploy" / "kiji-backup.timer", tmp_path / "kiji-backup.timer")
    r = subprocess.run(["systemd-analyze", "verify", "kiji-backup.service", "kiji-backup.timer"],
                       cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def test_install_sh_does_not_reown_existing_backup_dir():
    text = (ROOT / "deploy" / "install.sh").read_text()
    head = 'if [ ! -e "$BACKUP_DIR" ] && [ ! -L "$BACKUP_DIR" ]; then'
    assert head in text
    whole = text.split(head, 1)[1].split("\nfi\n", 1)[0]
    whole = "\n".join(line for line in whole.splitlines() if not line.lstrip().startswith("#"))
    create, rest = whole.split("\nelif ", 1)
    # 作るときだけ所有者を変える。リンクをたどる install -d -o は使わず、mkdir と chown -h で作る
    # (tests/test_path_safety.py に、リンクに差し替えられてもリンク先を変えないことの試験がある)
    assert "install -d" not in whole
    assert 'mkdir -m 0700 -- "$BACKUP_DIR"' in create and 'chown -h kiji:kiji -- "$BACKUP_DIR"' in create
    # 既存のディレクトリ(とリンク)に対しては、所有者・権限を変えない
    assert "chown" not in rest and "chmod" not in rest and "mkdir" not in rest
