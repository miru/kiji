"""動いている版の情報(版番号・コミット・設置日時・起動日時)。

- 版番号は newsreader/__init__.py の __version__。
- コミットと設置日時は、deploy/install.sh が配置先(/opt/kiji/app)に書く INSTALL_INFO.json から読む。
  git の作業フォルダから設置したときだけコミットが入る(tar 展開から設置したときは無い)。
- サーバは起動時に、自分の版と PID を NEWS_DATA_DIR の running.json に書く。
  `python -m newsreader version`(`sudo kiji-admin version`)はこれを読み、設置済みのファイルの版と比べる。

どのファイルも、読めない・形が違うときは「情報なし」として扱い、例外を外に出さない。
"""
from __future__ import annotations

import json
import logging
import os
import platform
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__

log = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))

APP_DIR = Path(__file__).resolve().parent.parent
INSTALL_FILE = "INSTALL_INFO.json"
RUNNING_FILE = "running.json"
_MAX_BYTES = 4096
_COMMIT_RE = re.compile(r"^[0-9a-f]{7,64}$")
_VERSION_RE = re.compile(r"^[0-9A-Za-z.+\-]{1,32}$")
_PYTHON_RE = re.compile(r"^[0-9]{1,2}\.[0-9]{1,3}\.[0-9]{1,3}[a-z0-9]{0,8}$")
_VERSION_IN_INIT = re.compile(r'^__version__\s*=\s*"([^"]+)"', re.M)


@dataclass(frozen=True)
class BuildInfo:
    version: str
    commit: str | None = None
    dirty: bool = False
    installed_at: str | None = None

    @property
    def short_commit(self) -> str | None:
        return self.commit[:7] if self.commit else None

    def same_code(self, other: "BuildInfo") -> bool:
        """同じ版・同じコミットか(コミットが片方にしか無いときは版番号だけで比べる)。"""
        if self.version != other.version:
            return False
        if self.commit and other.commit:
            return self.commit == other.commit and self.dirty == other.dirty
        return True

    def label(self) -> str:
        """例: v0.1.20(コミット abc1234)"""
        s = f"v{self.version}"
        if self.commit:
            s += f"(コミット {self.short_commit}{'・未コミットの変更あり' if self.dirty else ''})"
        return s


def _read_json(path: Path) -> dict | None:
    try:
        with open(path, "rb") as fh:
            raw = fh.read(_MAX_BYTES + 1)
    except OSError:
        return None
    if len(raw) > _MAX_BYTES:
        log.warning("%s が大きすぎるため読みません", path)
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        log.warning("%s を JSON として読めません", path)
        return None
    return data if isinstance(data, dict) else None


def _iso(value) -> str | None:
    """タイムゾーン付きの ISO 8601 の日時だけを通す。"""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.isoformat() if dt.tzinfo else None


def _commit(value) -> str | None:
    if isinstance(value, str) and _COMMIT_RE.match(value.strip().lower()):
        return value.strip().lower()
    return None


def _version(value) -> str | None:
    return value if isinstance(value, str) and _VERSION_RE.match(value) else None


def read_install_info(app_dir: Path = APP_DIR) -> dict:
    """INSTALL_INFO.json の中身(commit・dirty・installed_at)。無ければ空の dict。"""
    data = _read_json(app_dir / INSTALL_FILE) or {}
    commit = _commit(data.get("commit"))
    return {"commit": commit, "dirty": bool(commit and data.get("dirty") is True),
            "installed_at": _iso(data.get("installed_at"))}


def disk_version(app_dir: Path = APP_DIR) -> str | None:
    """ディスク上の newsreader/__init__.py に書かれている版(このプロセスが読み込んだ後に入れ替わっていることがある)。"""
    try:
        text = (app_dir / "newsreader" / "__init__.py").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    m = _VERSION_IN_INIT.search(text)
    return _version(m.group(1)) if m else None


def current() -> BuildInfo:
    """このプロセスが読み込んだコードの版(設置の情報はこの時点のファイルから読む)。"""
    return BuildInfo(version=__version__, **read_install_info())


def on_disk(app_dir: Path = APP_DIR) -> BuildInfo | None:
    """今ディスクにあるコードの版。読めなければ None。"""
    version = disk_version(app_dir)
    if version is None:
        return None
    return BuildInfo(version=version, **read_install_info(app_dir))


def write_running(data_dir: Path, build: BuildInfo, started_at: str, pid: int | None = None) -> None:
    """サーバの起動時に、動いている版を running.json に書く(失敗してもサーバは止めない)。"""
    data = {**asdict(build), "started_at": started_at, "pid": pid or os.getpid(),
            "python": platform.python_version()}
    path = Path(data_dir) / RUNNING_FILE
    tmp = path.with_name(f".{RUNNING_FILE}.{os.getpid()}.tmp")
    try:
        # 作業用の名前にリンクが置かれていても、たどらない
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o640)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        log.warning("%s に動いている版を書けませんでした", path, exc_info=True)
        try:
            tmp.unlink()
        except OSError:
            pass


def _process_alive(pid: int) -> bool:
    """pid のプロセスが kiji のサーバとして動いているか(PID の再利用はコマンドラインで見分ける)。"""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # 別のユーザーのプロセス。下のコマンドラインで判断する
    except OSError:
        return False
    cmdline = Path(f"/proc/{pid}/cmdline")
    if not Path("/proc/self").exists():
        return True  # /proc の無い環境では、プロセスがあることだけで判断する
    try:
        args = cmdline.read_bytes().split(b"\0")
    except OSError:
        return False
    return b"newsreader" in args and b"serve" in args


def read_running(data_dir: Path) -> dict | None:
    """running.json の中身と、そのプロセスが今も動いているか(alive)。無い・読めないときは None。"""
    data = _read_json(Path(data_dir) / RUNNING_FILE)
    if not data:
        return None
    version = _version(data.get("version"))
    pid = data.get("pid")
    if version is None or not isinstance(pid, int) or isinstance(pid, bool):
        return None
    commit = _commit(data.get("commit"))
    build = BuildInfo(version=version, commit=commit, dirty=bool(commit and data.get("dirty") is True),
                      installed_at=_iso(data.get("installed_at")))
    python = data.get("python")
    return {"build": build, "started_at": _iso(data.get("started_at")), "pid": pid,
            "alive": _process_alive(pid),
            "python": python if isinstance(python, str) and _PYTHON_RE.match(python) else None}


def _jst(iso: str | None) -> str:
    if not iso:
        return "不明"
    return datetime.fromisoformat(iso).astimezone(JST).strftime("%Y/%m/%d %H:%M")


def report(data_dir: Path, installed: BuildInfo | None = None) -> tuple[list[str], bool]:
    """`version` サブコマンドの表示。設置済みのファイルと動いているサーバの版を並べ、同じなら True を返す。"""
    installed = installed or current()
    lines = [f"設置済みのファイル: {installed.label()}"
             + (f"、{_jst(installed.installed_at)} に設置" if installed.installed_at else "")]
    running = read_running(data_dir)
    if running is None:
        lines.append("動いているサーバ: 情報がありません(まだ起動していないか、この機能より前の版のまま動いています)。")
        lines.append("sudo systemctl restart kiji で再起動してから、もう一度確かめてください。")
        return lines, False
    build = running["build"]
    if not running["alive"]:
        lines.append(f"動いているサーバ: 見つかりません(最後に起動したのは {build.label()}、"
                     f"{_jst(running['started_at'])} に起動、PID {running['pid']})。")
        lines.append("sudo systemctl status kiji で状態を確かめてください。")
        return lines, False
    lines.append(f"動いているサーバ: {build.label()}、{_jst(running['started_at'])} に起動(PID {running['pid']})")
    if build.same_code(installed):
        lines.append("動いているサーバは、設置済みのファイルと同じ版です。")
        if running["python"]:
            lines.append(f"動いているサーバの Python: {running['python']}")
        return lines, True
    lines.append("動いているサーバは、設置済みのファイルと版が違います。sudo systemctl restart kiji で再起動してください。")
    return lines, False
