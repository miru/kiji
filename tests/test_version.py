"""動いている版の確認(管理画面・設定画面の表示、running.json、`version` サブコマンド)。"""
import json
import platform
import subprocess
import sys
import time

import pytest
from fastapi.testclient import TestClient

from newsreader import __version__, buildinfo
from newsreader.app import create_app
from newsreader.buildinfo import BuildInfo

from .conftest import make_user

COMMIT = "0123456789abcdef0123456789abcdef01234567"


def _login(client, username="sato"):
    r = client.post("/login", data={"username": username, "password": "correct-horse-1"}, follow_redirects=False)
    assert r.status_code == 303


# --- INSTALL_INFO.json ----------------------------------------------------------------

def test_install_info_valid(tmp_path):
    (tmp_path / "INSTALL_INFO.json").write_text(json.dumps(
        {"commit": COMMIT, "dirty": True, "installed_at": "2026-12-19T22:44:00+00:00"}))
    info = buildinfo.read_install_info(tmp_path)
    assert info == {"commit": COMMIT, "dirty": True, "installed_at": "2026-12-19T22:44:00+00:00"}


@pytest.mark.parametrize("content", [
    "",
    "not json",
    "[1, 2]",
    json.dumps({"commit": "<script>alert(1)</script>", "dirty": True, "installed_at": "yesterday"}),
    json.dumps({"commit": "abc", "installed_at": "2026-12-19T22:44:00"}),  # 短すぎる・タイムゾーンなし
    json.dumps({"commit": COMMIT, "pad": "x" * 5000}),  # 大きすぎる
])
def test_install_info_invalid_is_ignored(tmp_path, content):
    (tmp_path / "INSTALL_INFO.json").write_text(content)
    info = buildinfo.read_install_info(tmp_path)
    assert info == {"commit": None, "dirty": False, "installed_at": None}


def test_install_info_missing(tmp_path):
    assert buildinfo.read_install_info(tmp_path) == {"commit": None, "dirty": False, "installed_at": None}


def test_disk_version(tmp_path):
    (tmp_path / "newsreader").mkdir()
    (tmp_path / "newsreader" / "__init__.py").write_text('"""x"""\n__version__ = "9.9.9"\n')
    assert buildinfo.disk_version(tmp_path) == "9.9.9"
    assert buildinfo.on_disk(tmp_path) == BuildInfo(version="9.9.9")
    assert buildinfo.disk_version(tmp_path / "nothing") is None
    assert buildinfo.on_disk(tmp_path / "nothing") is None


def test_repository_disk_version_matches_import():
    assert buildinfo.disk_version() == __version__


def test_label_and_same_code():
    a = BuildInfo("0.1.20", COMMIT)
    assert a.label() == "v0.1.20(コミット 0123456)"
    assert BuildInfo("0.1.20", COMMIT, dirty=True).label() == "v0.1.20(コミット 0123456・未コミットの変更あり)"
    assert BuildInfo("0.1.20").label() == "v0.1.20"
    assert a.same_code(BuildInfo("0.1.20", COMMIT, installed_at="2026-12-19T00:00:00+00:00"))
    assert a.same_code(BuildInfo("0.1.20"))  # コミットが片方にしか無いときは版番号で比べる
    assert not a.same_code(BuildInfo("0.1.21", COMMIT))
    assert not a.same_code(BuildInfo("0.1.20", "f" * 40))
    assert not a.same_code(BuildInfo("0.1.20", COMMIT, dirty=True))


# --- running.json -----------------------------------------------------------------------

def test_process_alive():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "newsreader", "serve"])
    try:
        time.sleep(0.2)
        assert buildinfo._process_alive(proc.pid)
    finally:
        proc.kill()
        proc.wait()
    assert not buildinfo._process_alive(proc.pid)  # 終了したプロセス
    import os
    assert not buildinfo._process_alive(os.getpid())  # 動いているが kiji のサーバではない(PID の再利用)
    assert not buildinfo._process_alive(0)
    assert not buildinfo._process_alive(-1)


def test_running_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(buildinfo, "_process_alive", lambda pid: pid == 4242)
    build = BuildInfo("0.1.20", COMMIT, installed_at="2026-12-19T22:44:00+00:00")
    buildinfo.write_running(tmp_path, build, "2026-12-19T22:45:00+00:00", pid=4242)
    path = tmp_path / "running.json"
    assert oct(path.stat().st_mode & 0o777) == "0o640"
    assert not list(tmp_path.glob(".running.json.*"))  # 一時ファイルが残らない
    r = buildinfo.read_running(tmp_path)
    assert r == {"build": build, "started_at": "2026-12-19T22:45:00+00:00", "pid": 4242, "alive": True,
                 "python": platform.python_version()}


def test_running_python_version_is_checked(tmp_path, monkeypatch):
    # 動いているサーバの Python の版も記録する(設置先の Python を確かめられるように)。形の違う値は使わない
    monkeypatch.setattr(buildinfo, "_process_alive", lambda pid: True)
    for value, expected in (("3.14.6", "3.14.6"), ("3.15.0a1", "3.15.0a1"), ("<b>3</b>", None), (314, None), (None, None)):
        (tmp_path / "running.json").write_text(json.dumps({"version": "0.1.38", "pid": 12, "python": value}))
        assert buildinfo.read_running(tmp_path)["python"] == expected


@pytest.mark.parametrize("content", [
    "garbage",
    json.dumps({"version": "0.1.20"}),  # PID なし
    json.dumps({"version": "0.1.20", "pid": "12"}),
    json.dumps({"version": "0.1.20", "pid": True}),
    json.dumps({"version": "<b>x</b>", "pid": 12}),
])
def test_running_invalid(tmp_path, content):
    (tmp_path / "running.json").write_text(content)
    assert buildinfo.read_running(tmp_path) is None


def test_write_running_failure_does_not_raise(tmp_path):
    buildinfo.write_running(tmp_path / "missing-dir", BuildInfo("0.1.20"), "2026-12-19T22:45:00+00:00")


# --- version サブコマンドの表示 -------------------------------------------------------------

def _running(tmp_path, monkeypatch, build, alive=True):
    monkeypatch.setattr(buildinfo, "_process_alive", lambda pid: alive)
    buildinfo.write_running(tmp_path, build, "2026-12-19T22:45:00+00:00", pid=4242)


def test_report_same(tmp_path, monkeypatch):
    installed = BuildInfo("0.1.20", COMMIT, installed_at="2026-12-19T22:44:00+00:00")
    _running(tmp_path, monkeypatch, installed)
    lines, ok = buildinfo.report(tmp_path, installed)
    assert ok
    assert lines[0] == "設置済みのファイル: v0.1.20(コミット 0123456)、2026/12/20 07:44 に設置"
    assert lines[1] == "動いているサーバ: v0.1.20(コミット 0123456)、2026/12/20 07:45 に起動(PID 4242)"
    assert "同じ版" in lines[2]
    assert lines[3] == f"動いているサーバの Python: {platform.python_version()}"


def test_report_needs_restart(tmp_path, monkeypatch):
    _running(tmp_path, monkeypatch, BuildInfo("0.1.19"))
    lines, ok = buildinfo.report(tmp_path, BuildInfo("0.1.20", COMMIT))
    assert not ok
    assert "版が違います" in lines[-1] and "systemctl restart kiji" in lines[-1]


def test_report_not_running(tmp_path, monkeypatch):
    _running(tmp_path, monkeypatch, BuildInfo("0.1.20"), alive=False)
    lines, ok = buildinfo.report(tmp_path, BuildInfo("0.1.20"))
    assert not ok
    assert "見つかりません" in lines[1]


def test_report_no_info(tmp_path):
    lines, ok = buildinfo.report(tmp_path, BuildInfo("0.1.20"))
    assert not ok
    assert "情報がありません" in lines[1]


def test_version_command_exit_code(settings, monkeypatch, capsys):
    from newsreader import __main__ as cli
    monkeypatch.setattr(cli, "settings", settings)
    with pytest.raises(SystemExit) as e:
        cli.main(["version"])
    assert e.value.code == 1  # サーバが動いていない
    assert "情報がありません" in capsys.readouterr().out
    monkeypatch.setattr(buildinfo, "_process_alive", lambda pid: True)
    buildinfo.write_running(settings.data_dir, buildinfo.current(), "2026-12-19T22:45:00+00:00")
    with pytest.raises(SystemExit) as e:
        cli.main(["version"])
    assert e.value.code == 0
    assert f"v{__version__}" in capsys.readouterr().out


# --- 画面 ------------------------------------------------------------------------------

def test_server_writes_running_file_and_pages_show_version(settings, db):
    make_user(db, "sato", admin=True)
    make_user(db, "yamada", admin=False)
    with TestClient(create_app(settings, db)) as c:
        r = buildinfo.read_running(settings.data_dir)
        assert r is not None and r["build"].version == __version__
        assert "kiji v" not in c.get("/login").text  # 未ログインには出さない
        _login(c)
        assert f"kiji v{__version__}" in c.get("/settings").text
        admin = c.get("/admin").text
        assert f"動いている版: <strong>v{__version__}" in admin
        assert f"Python {platform.python_version()}" in admin
        assert "再起動されていません" not in admin
    with TestClient(create_app(settings, db)) as c:
        _login(c, "yamada")
        assert f"kiji v{__version__}" in c.get("/settings").text
        assert c.get("/admin", follow_redirects=False).status_code in (303, 403)


def test_admin_warns_when_files_changed(settings, db, monkeypatch):
    make_user(db, "sato", admin=True)
    with TestClient(create_app(settings, db)) as c:
        _login(c)
        monkeypatch.setattr(buildinfo, "on_disk", lambda: BuildInfo("9.9.9", COMMIT))
        admin = c.get("/admin").text
        assert "設置済みのファイルは v9.9.9(コミット 0123456)" in admin
        assert "sudo systemctl restart kiji" in admin
