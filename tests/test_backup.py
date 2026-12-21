"""データベースの自動バックアップ(backup.py と管理コマンド・管理画面)のテスト。"""
import dataclasses
import gzip
import os
import sqlite3
import stat
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from newsreader import __main__ as cli
from newsreader import backup
from newsreader.app import create_app
from newsreader.db import Database

from .conftest import make_user


def _close(db):
    conn = getattr(db._local, "conn", None)
    if conn is not None:
        conn.close()
        db._local.conn = None


def _names(settings):
    return [b.name for b in backup.list_backups(settings)]


def _unpack(path, dest):
    with gzip.open(path, "rb") as fin, open(dest, "wb") as fout:
        fout.write(fin.read())
    return sqlite3.connect(dest)


def test_backup_creates_gzip_copy_with_private_permissions(db, settings, tmp_path):
    make_user(db, "kanri")
    b = backup.run_backup(settings, db)
    assert backup.NAME_RE.match(b.name) and b.name.endswith(".db.gz")
    assert b.path.parent == settings.backup_dir
    assert stat.S_IMODE(os.stat(settings.backup_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(b.path).st_mode) == 0o600
    conn = _unpack(b.path, tmp_path / "check.db")
    assert [r[0] for r in conn.execute("SELECT username FROM users")] == ["kanri"]
    # 作業用の一時ファイルが残っていない
    assert sorted(p.name for p in settings.backup_dir.iterdir()) == sorted([b.name, ".lock"])
    # 結果を job_log に記録する
    row = db.one("SELECT detail FROM job_log WHERE kind = 'backup'")
    assert '"ok": true' in row["detail"]


def test_backup_includes_uncommitted_wal_data(db, settings, tmp_path):
    # 別の接続で書いた直後(チェックポイント前で WAL にだけある状態)でも複製に含まれる
    make_user(db, "wal-user")
    other = sqlite3.connect(settings.db_path)
    other.execute("PRAGMA journal_mode = WAL")
    other.execute("UPDATE users SET display_name = 'WAL の中' WHERE username = 'wal-user'")
    other.commit()
    b = backup.run_backup(settings, db)
    other.close()
    conn = _unpack(b.path, tmp_path / "check.db")
    assert conn.execute("SELECT display_name FROM users").fetchone()[0] == "WAL の中"


def _fake_backups(settings, days):
    settings.backup_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    for d in days:
        t = now - timedelta(days=d)
        (settings.backup_dir / f"news-{t:%Y%m%d-%H%M%S}.db.gz").write_bytes(b"x")


def test_rotation_keeps_newest_generations(db, settings):
    s = dataclasses.replace(settings, backup_keep=3)
    _fake_backups(s, [1, 2, 3, 4, 5])
    (s.backup_dir / "memo.txt").write_text("消さない")
    b = backup.run_backup(s, db)
    names = _names(s)
    assert len(names) == 3 and names[0] == b.name
    assert (s.backup_dir / "memo.txt").exists()  # 名前の形が違うファイルは対象外


def test_scheduled_backup_disabled_by_keep_zero(db, settings, monkeypatch, capsys):
    s = dataclasses.replace(settings, backup_keep=0)
    monkeypatch.setattr(cli, "settings", s)
    cli.main(["backup", "--scheduled"])
    assert "無効" in capsys.readouterr().out
    assert _names(s) == []
    # 手動では取れる(古いものは消さない)
    _fake_backups(s, [1, 2])
    cli.main(["backup"])
    assert len(_names(s)) == 3


def test_cli_backup_and_list(db, settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "settings", settings)
    cli.main(["backup"])
    out = capsys.readouterr().out
    assert "バックアップしました" in out
    cli.main(["backups"])
    out = capsys.readouterr().out
    assert str(settings.backup_dir) in out and _names(settings)[0] in out


def test_restore_saves_current_db_first(db, settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "settings", settings)
    monkeypatch.setattr(backup, "service_active", lambda unit="kiji": False)
    make_user(db, "before")
    b = backup.run_backup(settings, db)
    make_user(db, "after")
    _close(db)  # サーバを止めた状態にする
    cli.main(["restore", b.name, "--yes"])
    out = capsys.readouterr().out
    assert "退避しました" in out
    fresh = Database(settings.db_path)
    assert [r["username"] for r in fresh.query("SELECT username FROM users ORDER BY id")] == ["before"]
    saved = [p for p in settings.data_dir.iterdir() if p.name.startswith("news.db.pre-restore-")]
    assert len(saved) == 1
    assert stat.S_IMODE(os.stat(saved[0]).st_mode) == 0o600
    conn = sqlite3.connect(saved[0])
    assert {r[0] for r in conn.execute("SELECT username FROM users")} == {"before", "after"}


def test_restore_refuses_while_service_running(db, settings, monkeypatch):
    monkeypatch.setattr(cli, "settings", settings)
    monkeypatch.setattr(backup, "service_active", lambda unit="kiji": True)
    b = backup.run_backup(settings, db)
    with pytest.raises(SystemExit) as e:
        cli.main(["restore", b.name, "--yes"])
    assert "systemctl stop kiji" in str(e.value)


def test_restore_refuses_while_db_in_use(db, settings):
    # systemd を使っていない環境で、サーバが開いたまま戻そうとしたとき
    make_user(db, "busy")
    b = backup.run_backup(settings, db)
    with pytest.raises(backup.BackupError, match="サーバを止めて"):
        backup.restore(settings, b.path)
    assert db.one("SELECT username FROM users")["username"] == "busy"
    assert not [p for p in settings.data_dir.iterdir() if "pre-restore" in p.name]


def test_restore_rejects_broken_file(db, settings, tmp_path):
    make_user(db, "keep-me")
    bad = tmp_path / "news-20260101-000000.db.gz"
    bad.write_bytes(gzip.compress(b"not a database" * 100))
    with pytest.raises(backup.BackupError):
        backup.restore(settings, bad)
    other = tmp_path / "other.db"
    sqlite3.connect(other).execute("CREATE TABLE t(x)")
    with pytest.raises(backup.BackupError, match="kiji のデータベースではありません"):
        backup.restore(settings, other)
    # 元のデータベースはそのまま
    assert db.one("SELECT username FROM users")["username"] == "keep-me"


def test_failed_backup_is_recorded_and_shown(db, settings, monkeypatch):
    make_user(db, "kanri")
    monkeypatch.setattr(backup, "_copy_db", lambda *a: (_ for _ in ()).throw(OSError("ディスクがいっぱい")))
    with pytest.raises(OSError):
        backup.run_backup(settings, db)
    st = backup.status(db, settings)
    assert st["error"] and "ディスクがいっぱい" in st["error"]
    with TestClient(create_app(settings, db)) as client:
        client.post("/login", data={"username": "kanri", "password": "correct-horse-1"})
        html = client.get("/admin").text
    assert "バックアップに失敗しました" in html and "ディスクがいっぱい" in html


def test_admin_page_shows_last_backup(db, settings):
    make_user(db, "kanri")
    with TestClient(create_app(settings, db)) as client:
        client.post("/login", data={"username": "kanri", "password": "correct-horse-1"})
        assert "最後のバックアップ" in client.get("/admin").text
        b = backup.run_backup(settings, db)
        html = client.get("/admin").text
    assert backup.human_size(b.size) in html
    assert "まだありません" not in html
    # バックアップの記録は更新処理の一覧には出さない
    assert '"ok": true' not in html


def test_stale_backup_warning(db, settings):
    _fake_backups(settings, [3])
    st = backup.status(db, settings)
    assert st["stale"] and st["latest"] is not None
