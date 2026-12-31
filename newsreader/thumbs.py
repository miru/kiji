"""記事一覧のサムネイル画像。

一覧に出す画像は、サーバーが元の画像を取ってきて縮小し(WebP、長い辺 480px まで)、データディレクトリの
thumbs/ に保存して /thumb/{記事 ID} から配信する。ブラウザは外部のサイトに直接接続しない(閲覧の追跡や
混在コンテンツを避ける)。

- 取りに行くのは、一覧でその記事の画像が初めて表示されたとき(<img loading="lazy">)。全記事を先に取ると、
  読まない記事の分まで外部へ接続し、ディスクを使うため。
- 画像の候補は、フィードの画像(media:thumbnail・media:content・画像の enclosure・要約の最初の画像。
  fetcher._entry_image が articles.image_url に入れる)→ 取得済みの本文の最初の画像 → 元記事のページの
  og:image(twitter:image・link rel=image_src)の順。広告・トラッキングのホスト(adfilter)は使わない。
- 取得は netguard の SSRF 対策を通し(内部ネットワークへは接続しない)、画像は MAX_IMAGE_BYTES、ページは
  MAX_PAGE_BYTES(先頭だけ)まで、全体の時間も区切る。
- 縮小は別のプロセス(thumbwork.py)で、メモリ・CPU 時間を絞って行う。JPEG・PNG・GIF・WebP 以外、
  小さすぎる(1px の計測用など)・細長すぎる・画素数の多すぎる画像は使わない。
- 結果は articles.thumb_state に記録する: ok(thumb_key に画像の URL の SHA-256)/ none(画像が無い。取り直さない)
  / failed(時間切れなどで取れなかった。RETRY_FAILED_SECONDS 後に取り直す)/ NULL(まだ調べていない)。
- 同じ画像の URL は 1 つのファイルを共有する。使われなくなったファイルと、置き場所の合計が
  NEWS_THUMB_CACHE_MB を超えた分(古いものから)は、定期処理(jobs.run_cycle → purge)で消す。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
from starlette.concurrency import run_in_threadpool

from . import adfilter, netguard
from .config import Settings
from .db import Database, now_iso

log = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 6 * 1024 * 1024   # 元の画像の大きさの上限(縮小前)
MAX_PAGE_BYTES = 768 * 1024         # og:image を探すときに読むページの先頭の大きさ
MAX_URL = 2000
FETCH_TIMEOUT = 20.0                # 1 回の取得(接続から読み終えるまで)にかける時間の上限(秒)
SHRINK_TIMEOUT = 15.0               # 縮小の子プロセスを待つ時間の上限(秒)
RETRY_FAILED_SECONDS = 6 * 3600     # 取得に失敗した記事を取り直すまでの時間
MAX_CANDIDATES = 3                  # 1 件の記事で試す画像の数
FETCH_CONCURRENCY = 4               # 外部への取得を同時に行う数
SHRINK_CONCURRENCY = 2              # 縮小の子プロセスを同時に動かす数
TEMP_GRACE_SECONDS = 3600           # 書きかけの一時ファイル・記録前のファイルを消すまでの猶予
THUMB_MAX_SIDE = 480

_KEY_RE = re.compile(r"[0-9a-f]{64}")
_IMAGE_ACCEPT = "image/webp,image/png,image/jpeg,image/gif;q=0.9,image/*;q=0.5"


class Unavailable(Exception):
    """取れない(404・大きすぎる・内部アドレスなど)。取り直しても変わらない。"""


class Retry(Exception):
    """時間切れ・接続の失敗・5xx など。時間をおけば取れるかもしれない。"""


# --- 候補 --------------------------------------------------------------------------

def candidate_ok(url: str | None) -> bool:
    """サムネイルの元として取りに行ってよい URL か(http(s)・ホスト名あり・広告やトラッキングのホストでない)。"""
    if not url or len(url) > MAX_URL:
        return False
    try:
        p = urlparse(url)
    except ValueError:
        return False
    if p.scheme.lower() not in ("http", "https") or not p.hostname:
        return False
    return not (adfilter._host_matches(url, adfilter.TRACKING_HOSTS) or adfilter._host_matches(url, adfilter.AD_HOSTS))


_META_KEYS = ("og:image:secure_url", "og:image", "og:image:url", "twitter:image", "twitter:image:src")


def og_image(body: bytes, base_url: str) -> str | None:
    """ページの HTML から代表の画像(og:image・twitter:image・link rel=image_src)の URL を探す。"""
    if not body or not body.strip():
        return None
    from lxml import etree, html as lxml_html
    try:
        doc = lxml_html.document_fromstring(body[:MAX_PAGE_BYTES])
    except (etree.ParserError, ValueError):
        return None
    found: dict[str, str] = {}
    for meta in doc.iter("meta"):
        key = (meta.get("property") or meta.get("name") or "").strip().lower()
        value = (meta.get("content") or "").strip()
        if key in _META_KEYS and value and key not in found:
            found[key] = value
    for link in doc.iter("link"):
        if "image_src" in (link.get("rel") or "").lower().split() and link.get("href"):
            found.setdefault("image_src", link.get("href").strip())
    for key in (*_META_KEYS, "image_src"):
        value = found.get(key)
        if not value:
            continue
        try:
            url = urljoin(base_url, value)
        except ValueError:
            continue
        if candidate_ok(url):
            return url
    return None


# --- 保存 --------------------------------------------------------------------------

def key_for(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8", "surrogatepass")).hexdigest()


def thumbs_dir(settings: Settings) -> Path:
    return settings.data_dir / "thumbs"


def path_for(settings: Settings, key: str) -> Path:
    """保存先のパス。key は 16 進 64 文字だけを受け付ける(パスの組み立てに外部の値を使わない)。"""
    if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
        raise ValueError("invalid thumbnail key")
    return thumbs_dir(settings) / key[:2] / f"{key}.webp"


def _read(settings: Settings, key: str) -> bytes | None:
    try:
        path = path_for(settings, key)
        if path.is_symlink():
            return None
        return path.read_bytes()
    except (OSError, ValueError):
        return None


def _write(settings: Settings, key: str, data: bytes) -> None:
    path = path_for(settings, key)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- 取得と縮小 -------------------------------------------------------------------

def default_fetch(settings: Settings):
    """URL を取得する関数(試験では差し替える)。(本文, 最終 URL) を返し、取れなければ Unavailable / Retry。"""
    async def fetch(url: str, limit: int, *, page: bool) -> tuple[bytes, str]:
        if not settings.allow_private_fetch and not await asyncio.to_thread(netguard.is_public_host, url):
            raise Unavailable("internal address")
        headers = {"User-Agent": settings.user_agent,
                   "Accept": "text/html,application/xhtml+xml" if page else _IMAGE_ACCEPT}

        async def run() -> tuple[bytes, str]:
            async with netguard.client(settings.allow_private_fetch, follow_redirects=True,
                                       timeout=httpx.Timeout(15.0, connect=10.0), headers=headers) as client:
                async with client.stream("GET", url) as resp:
                    if resp.status_code >= 500 or resp.status_code == 429:
                        raise Retry(f"HTTP {resp.status_code}")
                    if resp.status_code >= 400:
                        raise Unavailable(f"HTTP {resp.status_code}")
                    body = await netguard.read_limited(resp, limit, truncate=page)
                    return body, str(resp.url)
        try:
            return await asyncio.wait_for(run(), FETCH_TIMEOUT)
        except (asyncio.TimeoutError, httpx.TimeoutException) as e:
            raise Retry("timeout") from e
        except (netguard.BlockedAddress, netguard.TooLarge) as e:
            raise Unavailable(type(e).__name__) from e
        except httpx.HTTPError as e:
            raise Retry(type(e).__name__) from e
    return fetch


_BOOT = "import sys; sys.path.insert(0, sys.argv[1]); from newsreader.thumbwork import main; sys.exit(main())"
_ROOT = str(Path(__file__).resolve().parent.parent)


def _looks_like_image(data: bytes) -> bool:
    """縮小の子プロセスを起こす前の、先頭のバイトによる簡単な確認(JPEG・PNG・GIF・WebP)。"""
    return (data.startswith(b"\xff\xd8\xff") or data.startswith(b"\x89PNG\r\n\x1a\n")
            or data[:6] in (b"GIF87a", b"GIF89a") or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"))


async def shrink(data: bytes) -> bytes | None:
    """画像を別のプロセスで確かめて縮小し、WebP のバイト列を返す。使えない画像なら None。

    子プロセスを起こせない・時間内に終わらない(サーバーが混んでいる)ときは、画像のせいとは限らないので Retry。
    """
    if not data or not _looks_like_image(data):
        return None
    async with _sem("shrink", SHRINK_CONCURRENCY):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-B", "-c", _BOOT, _ROOT,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=env, close_fds=True)
        except OSError:
            log.exception("thumbnail worker could not start")
            raise Retry("worker could not start") from None
        try:
            out, err = await asyncio.wait_for(proc.communicate(data), SHRINK_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            log.info("thumbnail worker timed out")
            raise Retry("worker timed out") from None
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
    if proc.returncode != 0:
        if proc.returncode != 2:  # 2 は画像を断ったとき。それ以外(強制終了など)は記録しておく
            log.info("thumbnail worker exited with %s: %s", proc.returncode, err[:200].decode("utf-8", "replace"))
        return None
    if not (out[:4] == b"RIFF" and out[8:12] == b"WEBP"):
        return None
    return out


# イベントループごとの同時実行数の制限(試験ではループが毎回変わるため、ループごとに作る)
_sems: dict[tuple[int, str], asyncio.Semaphore] = {}
# 取得中の記事((ループ, データベース, 記事 ID) → 終わったら完了する Future)
_inflight: dict[tuple[int, str, int], asyncio.Future] = {}


def _sem(name: str, n: int) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    key = (id(loop), name)
    sem = _sems.get(key)
    if sem is None:
        if len(_sems) > 64:
            _sems.clear()
        sem = _sems[key] = asyncio.Semaphore(n)
    return sem


def _recent(at: str | None, seconds: int) -> bool:
    if not at:
        return False
    try:
        t = datetime.fromisoformat(at)
    except (TypeError, ValueError):
        return False
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return abs((datetime.now(timezone.utc) - t).total_seconds()) < seconds


def _mark(db: Database, article_id: int, state: str, key: str | None = None) -> None:
    """結果を記録する。書き込みの順番待ちで画面全体を止めないよう、スレッドで呼ぶ。"""
    db.execute("UPDATE articles SET thumb_state = ?, thumb_key = ?, thumb_at = ? WHERE id = ?",
               (state, key, now_iso(), article_id))


async def ensure(db: Database, settings: Settings, article_id: int, *, fetch=None) -> bytes | None:
    """記事のサムネイル(WebP)を返す。無ければ取得・縮小して保存する。画像が無い・取れなければ None。

    呼び出し元で、利用者がこの記事を見られることを確かめておくこと。"""
    row = db.one("SELECT id, url, image_url, full_html, full_status, thumb_state, thumb_key, thumb_at "
                 "FROM articles WHERE id = ?", (article_id,))
    if row is None:
        return None
    state = row["thumb_state"]
    if state == "ok" and row["thumb_key"]:
        data = await asyncio.to_thread(_read, settings, row["thumb_key"])
        if data:
            return data
    elif state == "none":
        return None
    elif state == "failed" and _recent(row["thumb_at"], RETRY_FAILED_SECONDS):
        return None
    loop = asyncio.get_running_loop()
    ikey = (id(loop), str(db.path), article_id)
    running = _inflight.get(ikey)
    if running is not None:
        # 同じ記事を取得中なら、もう一度取りに行かずに、その結果を待って使う
        await asyncio.shield(running)
        row = db.one("SELECT thumb_state, thumb_key FROM articles WHERE id = ?", (article_id,))
        if row is not None and row["thumb_state"] == "ok" and row["thumb_key"]:
            return await asyncio.to_thread(_read, settings, row["thumb_key"])
        return None
    done = loop.create_future()
    _inflight[ikey] = done
    try:
        return await _resolve(db, settings, row, fetch or default_fetch(settings))
    finally:
        _inflight.pop(ikey, None)
        if not done.done():
            done.set_result(None)


async def _resolve(db: Database, settings: Settings, row, fetch) -> bytes | None:
    article_id = row["id"]
    tried: set[str] = set()
    retry = False

    async def attempt(url: str | None) -> bytes | None:
        nonlocal retry
        if not candidate_ok(url) or url in tried or len(tried) >= MAX_CANDIDATES:
            return None
        tried.add(url)
        key = key_for(url)
        data = await asyncio.to_thread(_read, settings, key)
        if data is None:
            # 取得から縮小完了までの同時実行数に上限を設け、未縮小の大きな画像バッファがメモリに溜まらないようにする
            async with _sem("total", FETCH_CONCURRENCY + SHRINK_CONCURRENCY):
                try:
                    async with _sem("fetch", FETCH_CONCURRENCY):
                        raw, _ = await fetch(url, MAX_IMAGE_BYTES, page=False)
                except Retry:
                    retry = True
                    return None
                except Unavailable:
                    return None
                try:
                    data = await shrink(raw)
                except Retry:
                    retry = True
                    return None
            if data is None:
                return None
            try:
                await asyncio.to_thread(_write, settings, key, data)
            except OSError:
                # 空き容量が無いなど、画像のせいではないので、後で取り直す(「画像が無い」とは記録しない)
                log.exception("thumbnail could not be saved")
                retry = True
                return None
        await run_in_threadpool(_mark, db, article_id, "ok", key)
        return data

    candidates = [row["image_url"]]
    if row["full_status"] == "ok" and row["full_html"]:
        candidates.append(adfilter.first_image(row["full_html"]))
    for url in candidates:
        data = await attempt(url)
        if data:
            return data
    # 元記事のページの og:image
    page_url = row["url"]
    if candidate_ok(page_url) and len(tried) < MAX_CANDIDATES:
        try:
            async with _sem("fetch", FETCH_CONCURRENCY):
                body, final_url = await fetch(page_url, MAX_PAGE_BYTES, page=True)
        except Retry:
            retry = True
        except Unavailable:
            pass
        else:
            url = await asyncio.to_thread(og_image, body, final_url)
            data = await attempt(url)
            if data:
                return data
    await run_in_threadpool(_mark, db, article_id, "failed" if retry else "none")
    return None


# --- 削除 --------------------------------------------------------------------------

def purge(db: Database, settings: Settings) -> dict:
    """使われなくなった画像・書きかけの一時ファイルを消し、合計が上限を超えた分を古いものから消す。"""
    base = thumbs_dir(settings)
    out = {"removed": 0, "evicted": 0, "bytes": 0}
    if not base.is_dir():
        return out
    used = {r["thumb_key"] for r in db.query(
        "SELECT DISTINCT thumb_key FROM articles WHERE thumb_state = 'ok' AND thumb_key IS NOT NULL")}
    now = time.time()
    files: list[tuple[float, int, str, Path]] = []
    for sub in base.iterdir():
        if sub.is_symlink() or not sub.is_dir() or not re.fullmatch(r"[0-9a-f]{2}", sub.name):
            continue
        for p in sub.iterdir():
            try:
                st = p.lstat()
            except OSError:
                continue
            old = now - st.st_mtime > TEMP_GRACE_SECONDS
            m = re.fullmatch(r"([0-9a-f]{64})\.webp", p.name)
            key = m.group(1) if m else None
            if p.is_symlink() or not p.is_file() or key is None or key[:2] != sub.name:
                if old:  # 書きかけの一時ファイルなど
                    _unlink(p, out)
                continue
            if key not in used:
                if old:  # 書いた直後で、まだ記事の行に記録されていないものは残す
                    _unlink(p, out)
                continue
            files.append((st.st_mtime, st.st_size, key, p))
    total = sum(f[1] for f in files)
    limit = settings.thumb_cache_mb * 1024 * 1024
    if total > limit:
        target = int(limit * 0.9)
        evicted: list[str] = []
        for _, size, key, p in sorted(files):
            if total <= target:
                break
            if _unlink(p, out):
                total -= size
                evicted.append(key)
        for i in range(0, len(evicted), 500):
            chunk = evicted[i:i + 500]
            db.execute(f"UPDATE articles SET thumb_state = NULL, thumb_key = NULL, thumb_at = NULL "
                       f"WHERE thumb_key IN ({','.join('?' * len(chunk))})", tuple(chunk))
        out["evicted"] = len(evicted)
    out["bytes"] = total
    return out


def _unlink(p: Path, out: dict) -> bool:
    try:
        p.unlink()
    except OSError:
        return False
    out["removed"] += 1
    return True
