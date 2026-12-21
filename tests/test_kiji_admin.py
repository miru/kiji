"""deploy/kiji-admin(root で起動し、kiji ユーザーで python -m newsreader を動かす入口)の試験。

kiji-admin は root の端末から呼ばれる。kiji ユーザーで動くプロセスが root の端末を制御端末として持っていると、
kiji ユーザーを乗っ取った攻撃者がそのプロセスに入り込み(同じ利用者なので ptrace できる環境がある)、ioctl(TIOCSTI) で
root の端末に入力を差し込める(su・runuser で知られた問題)。kiji ユーザーのプロセスが制御端末を持たないことを確かめる。

root・kiji ユーザー・script(util-linux)・setsid が無い環境では飛ばす。kiji-admin の本番のパス(/etc/kiji、/opt/kiji)は
一時ディレクトリに置き換え、python の代わりに調べるためのスクリプトを動かす。
"""
import os
import pwd
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() != 0 or sys.platform != "linux"
    or not all(shutil.which(c) for c in ("script", "setsid", "runuser")),
    reason="root・Linux・script・setsid・runuser が要る")


@pytest.fixture
def admin():
    """本番のパスを一時ディレクトリに置き換えた kiji-admin と、python の代わりのスクリプト。

    kiji ユーザーが読めるよう、pytest の一時ディレクトリ(root だけが開ける)ではなく /tmp の下に作る。
    調べるスクリプトは標準ライブラリだけを使い、kiji ユーザーが実行できる python3 で動かす。
    """
    try:
        pwd.getpwnam("kiji")
    except KeyError:
        pytest.skip("kiji ユーザーが無い")
    python = shutil.which("python3", path="/usr/bin:/usr/local/bin:/bin")
    if not python:
        pytest.skip("python3 が無い")
    tmp_path = Path(tempfile.mkdtemp(prefix="kiji-admin-test-", dir="/tmp"))
    os.chmod(tmp_path, 0o755)
    marks = tmp_path / "marks"
    marks.mkdir()
    os.chmod(marks, 0o777)
    env_file = tmp_path / "kiji.env"
    env_file.write_text("NEWS_DATA_DIR=/nonexistent\n")
    app = tmp_path / "app"
    app.mkdir(mode=0o755)
    probe = tmp_path / "probe.py"
    probe.write_text(textwrap.dedent(f"""\
        import fcntl, os, sys, termios, time
        # /proc/self/stat の 7 番目(tty_nr)が 0 なら制御端末が無い
        tty_nr = int(open("/proc/self/stat").read().rsplit(")", 1)[1].split()[4])
        injected = []
        for fd in (0, 1, 2):
            if os.isatty(fd):
                try:
                    fcntl.ioctl(fd, termios.TIOCSTI, b"#")
                    injected.append(fd)
                except OSError:
                    pass
        args = sys.argv[3:]  # -m newsreader の後ろ
        print(f"uid={{os.getuid()}} tty_nr={{tty_nr}} injected={{injected}} args={{args}} "
              f"cwd_env={{os.environ.get('KIJI_CALLER_CWD')}}", flush=True)
        if args[:1] == ["ask"]:
            print("answer=" + input("? "), flush=True)
        if args[:1] == ["sleep"]:
            open({str(marks / 'started')!r}, "w").close()
            time.sleep(30)
            open({str(marks / 'not-stopped')!r}, "w").close()
        sys.exit(int(args[1]) if args[:1] == ["exit"] else 0)
        """))
    probe.chmod(0o755)
    text = (ROOT / "deploy" / "kiji-admin").read_text()
    for old, new in (("/etc/kiji/kiji.env", str(env_file)), ("cd /opt/kiji/app", f"cd {app}"),
                     ("/opt/kiji/venv/bin/python", f"{python} -I {probe}")):
        assert old in text
        text = text.replace(old, new)
    script = tmp_path / "kiji-admin"
    script.write_text(text)
    script.chmod(0o755)
    try:
        yield script, tmp_path
    finally:
        shutil.rmtree(tmp_path, ignore_errors=True)


def _run_in_pty(command: str, stdin: str = "", timeout: int = 30) -> subprocess.CompletedProcess:
    """script で疑似端末を作り、その中で command を動かす(root が端末から kiji-admin を呼ぶのと同じ形)。"""
    return subprocess.run(["script", "-qec", command, "/dev/null"], input=stdin, capture_output=True,
                          text=True, timeout=timeout)


def _line(out: str) -> str:
    # 差し込みに成功すると、差し込んだ文字が端末の入力として先に表示されるので、行の途中から探す
    line = next(line for line in out.splitlines() if "uid=" in line)
    return line[line.index("uid="):]


def test_kiji_process_has_no_controlling_terminal(admin):
    script, _ = admin
    r = _run_in_pty(f"{script} version")
    line = _line(r.stdout)
    assert f"uid={pwd.getpwnam('kiji').pw_uid} " in line
    assert "tty_nr=0 " in line, line  # root の端末を制御端末として持たない
    assert "injected=[]" in line, line  # root の端末に入力を差し込めない


def test_kiji_process_has_no_controlling_terminal_when_output_is_piped(admin):
    script, _ = admin
    r = _run_in_pty(f"{script} version | cat")
    line = _line(r.stdout)
    assert "tty_nr=0 " in line and "injected=[]" in line, line


def test_arguments_exit_code_and_caller_dir_are_passed(admin, tmp_path):
    script, _ = admin
    r = subprocess.run(["sh", "-c", f'cd {tmp_path} && {script} exit 3 "a b"'], capture_output=True, text=True,
                       timeout=30)
    assert r.returncode == 3
    line = _line(r.stdout)
    assert "args=['exit', '3', 'a b']" in line and f"cwd_env={tmp_path}" in line


def test_interactive_answer_still_works(admin):
    script, _ = admin
    r = _run_in_pty(f"{script} ask", stdin="y\n")
    assert "answer=y" in r.stdout, r.stdout


def test_piped_stdin_still_works(admin):
    script, _ = admin
    r = subprocess.run([str(script), "ask"], input="yes\n", capture_output=True, text=True, timeout=30)
    assert "answer=yes" in r.stdout, r.stdout + r.stderr


@pytest.mark.parametrize("how", ["ctrl-c", "kill"])
def test_interrupt_stops_the_kiji_process(admin, how):
    """kiji-admin を止めたら(端末の Ctrl-C・kill)、kiji ユーザーで動いているほうも止まる(別のセッションに残らない)。"""
    script, tmp = admin
    # 端末の Ctrl-C は、前面のプロセスグループ全体に SIGINT を送る。そのために新しいグループで動かす
    p = subprocess.Popen([str(script), "sleep"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         start_new_session=True)
    try:
        for _ in range(100):
            if (tmp / "marks" / "started").exists():
                break
            time.sleep(0.1)
        assert (tmp / "marks" / "started").exists()
        if how == "ctrl-c":
            os.killpg(p.pid, signal.SIGINT)
        else:
            p.send_signal(signal.SIGTERM)
        p.wait(timeout=15)
        time.sleep(1)
        out = subprocess.run(["pgrep", "-u", "kiji", "-f", str(tmp / "probe.py")], capture_output=True, text=True)
        assert out.stdout.strip() == "", "kiji ユーザーのプロセスが残っている"
        assert not (tmp / "marks" / "not-stopped").exists()
        assert p.returncode != 0
    finally:
        if p.poll() is None:
            p.kill()
        subprocess.run(["pkill", "-u", "kiji", "-f", str(tmp / "probe.py")], capture_output=True)
