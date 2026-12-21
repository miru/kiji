"""対応する Python の版(3.11 以上。設置先の想定は 3.14)と、それに合わせた設置スクリプト・依存の書き方。"""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALL = (ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")


def test_requirements_pin_one_pillow_for_all_supported_pythons():
    req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    pillow = [line for line in req.splitlines() if line.lower().startswith("pillow")]
    # 13.0.0 は 3.11 以上に対応する。古い版(既知の不具合あり)に分ける書き方はしない
    assert pillow == ["pillow==13.0.0"]


def test_install_prefers_newest_python_and_requires_311():
    loop = re.search(r"for c in ([^;]+); do", INSTALL).group(1).split()
    assert loop[0] == "python3.14" and loop[-1] == "python3"
    assert "python3.10" not in loop
    assert "sys.version_info >= (3, 11)" in INSTALL and "(3, 10)" not in INSTALL
    assert "Python 3.11 以上が見つかりません" in INSTALL


def _venv_block() -> str:
    start = INSTALL.index("# --- 仮想環境と依存パッケージ")
    end = INSTALL.index("echo \"依存パッケージを導入しました。\"")
    return INSTALL[start:end]


def test_install_recreates_venv_when_python_changes(tmp_path):
    # 仮想環境の Python と、見つけた Python の版(major.minor)が違えば、仮想環境を作り直す(前のものは venv.old に残す)
    prefix = tmp_path / "opt"
    venv_bin = prefix / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    old_py = venv_bin / "python"
    old_py.write_text("#!/bin/sh\necho 3.10\n")
    old_py.chmod(0o755)
    fake = tmp_path / "py"
    fake.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"-c\" ]; then echo 3.14; exit 0; fi\n"
        "if [ \"$1\" = \"-m\" ] && [ \"$2\" = \"venv\" ]; then mkdir -p \"$3/bin\"; "
        "printf '#!/bin/sh\\necho 3.14\\n' > \"$3/bin/python\"; chmod 755 \"$3/bin/python\"; "
        "printf '#!/bin/sh\\nexit 0\\n' > \"$3/bin/pip\"; chmod 755 \"$3/bin/pip\"; exit 0; fi\n"
        "exit 1\n")
    fake.chmod(0o755)
    script = f'set -euo pipefail\nPREFIX="{prefix}"\nPY="{fake}"\n' + _venv_block()
    subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True)
    assert (prefix / "venv.old" / "bin" / "python").read_text().endswith("echo 3.10\n")
    assert (prefix / "venv" / "bin" / "python").read_text().endswith("echo 3.14\n")
    # 同じ版なら作り直さない
    (prefix / "venv" / "marker").write_text("x")
    subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True)
    assert (prefix / "venv" / "marker").exists()
