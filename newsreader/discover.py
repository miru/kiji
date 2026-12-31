"""サイトの URL からフィード(RSS / Atom / JSON Feed)を探す。

購読フィードの追加で、フィードではなくサイトのページ(HTML)の URL が入力されたときに使う。

1. 入力された URL を取得し、Content-Type と中身でフィードかどうかを判定する(フィードならそのまま)。
   先頭だけでは判定できない XML や JSON は、feedparser と JSON の解析で確かめる
2. HTML なら <link rel="alternate" type="application/rss+xml" など> を探す(<base href> と相対 URL を考慮)
3. 見つからなければ /feed、/rss などのよくある場所を少数だけ試す

取得は netguard の仕組み(リダイレクト先を含む内部アドレスの拒否・受信サイズの上限)を通し、タイムアウトは短めにする。
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import feedparser
import httpx
import lxml.etree
import lxml.html

from . import extract, fetcher, netguard
from .config import Settings

log = logging.getLogger(__name__)

# 入力されたページ・試しに取得するフィードの大きさの上限(先頭だけを見る)
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_PROBE_BYTES = 1024 * 1024
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
PROBE_TIMEOUT = httpx.Timeout(5.0, connect=3.0)
# 全体の待ち時間の上限(秒)。よくある場所を試す分を含む
PROBE_TOTAL_SECONDS = 8.0
# 入力されたページの取得にかける時間の上限(秒)。少しずつ送り続けるサーバでも待ち続けないようにする
PAGE_TOTAL_SECONDS = 12.0
# discover 全体の時間の上限(秒)。上の 2 つを合わせた分に余裕を持たせた安全装置
DISCOVER_TOTAL_SECONDS = 25.0
MAX_REDIRECTS = 5
MAX_CANDIDATES = 10

# <link rel="alternate" type="..."> でフィードとみなす種類
LINK_TYPES = {
    "application/rss+xml": "RSS",
    "application/atom+xml": "Atom",
    "application/feed+json": "JSON Feed",
    "application/rdf+xml": "RSS",
}
# 見つからないときに試す場所(サイトのルートからのパス)
COMMON_PATHS = ("/feed", "/rss", "/index.xml", "/atom.xml", "/feed.xml", "/rss.xml")

_FEED_CT = ("application/rss+xml", "application/atom+xml", "application/feed+json", "application/rdf+xml")
_HTML_CT = ("text/html", "application/xhtml+xml")

# テストで httpx.MockTransport に差し替える
_transport: httpx.AsyncBaseTransport | None = None


@dataclass
class Candidate:
    url: str
    title: str = ""
    kind: str = ""


@dataclass
class Result:
    # feed: 入力そのものがフィード / found: 候補が見つかった / none: 見つからない
    # unknown: 取得できたがフィードとも Web ページとも判定できない
    # blocked: 内部アドレスなどで拒否 / invalid: URL の形式が正しくない / error: 取得できなかった
    kind: str
    url: str = ""
    candidates: list[Candidate] = field(default_factory=list)
    message: str = ""
    status_code: int | None = None


def make_client(settings: Settings, timeout: httpx.Timeout = TIMEOUT) -> httpx.AsyncClient:
    # サーバー自身・LAN・Tailscale のネットワークへの取得を止める(リダイレクト先も含む。接続時にも確かめる)
    return netguard.client(
        settings.allow_private_fetch,
        follow_redirects=True,
        max_redirects=MAX_REDIRECTS,
        timeout=timeout,
        headers={"User-Agent": settings.user_agent,
                 "Accept": "text/html,application/xhtml+xml,application/rss+xml,application/atom+xml,"
                           "application/feed+json,application/xml;q=0.9,*/*;q=0.8"},
        transport=_transport,
    )


# --- 判定 -----------------------------------------------------------------------

_PROLOG = re.compile(rb"^(?:\s+|<\?.*?\?>|<!--.*?-->|<!doctype[^>]*>)", re.S | re.I)
_ROOT = re.compile(rb"^<([A-Za-z_][\w:.-]*)")


def _root_tag(body: bytes) -> str:
    """XML / HTML の最初の要素名(小文字)。BOM・XML 宣言・コメント・DOCTYPE は飛ばす。"""
    head = body[:8192]
    for bom in (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff"):
        if head.startswith(bom):
            head = head[len(bom):]
            break
    while True:
        m = _PROLOG.match(head)
        if not m or not m.group(0):
            break
        head = head[m.end():]
    m = _ROOT.match(head)
    return m.group(1).decode("ascii", "replace").lower() if m else ""


def _content_type(resp: httpx.Response) -> str:
    return (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()


def looks_like_feed(content_type: str, body: bytes) -> bool:
    """取得した内容がフィードか(Content-Type と中身で判定する)。"""
    root = _root_tag(body)
    if root:
        local = root.rsplit(":", 1)[-1]
        if local in ("rss", "feed") or root == "rdf:rdf":
            return True
        if local == "html":
            return False
    stripped = body[:4096].lstrip(b"\xef\xbb\xbf \t\r\n")
    if stripped.startswith(b"{"):
        # JSON Feed は "version": "https://jsonfeed.org/version/1.1" を持つ
        return b"jsonfeed.org/version" in body[:4096] or content_type == "application/feed+json"
    if content_type in _HTML_CT:
        return False
    if content_type in _FEED_CT:
        return True
    return False


def _parse_feed(body: bytes):
    """feedparser で本文を解析する。

    bytes をそのまま渡すと、feedparser は中身をファイル名とみなしてローカルのファイルを開こうとするので、
    必ずストリームにして渡す。危険な実体(ENTITY)宣言を含む XML は解析しない。
    """
    if fetcher.unsafe_xml_entity(body):
        return feedparser.FeedParserDict(bozo=True, entries=[], feed={})
    return feedparser.parse(io.BytesIO(body))


def sniff_feed(body: bytes) -> bool:
    """先頭だけでは判定できなかった内容が、フィードとして読めるか(時間がかかるのでスレッドで呼ぶ)。

    長いコメントや DOCTYPE の内部サブセットが先頭にある RSS / Atom、"version" が後ろにある JSON Feed など。
    """
    stripped = body.lstrip(b"\xef\xbb\xbf \t\r\n")
    if stripped.startswith(b"{"):
        try:
            data = json.loads(stripped)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return False
        version = data.get("version") if isinstance(data, dict) else None
        return isinstance(version, str) and "jsonfeed.org/version" in version
    try:
        parsed = _parse_feed(body)
    except Exception:  # 壊れた内容で feedparser が例外を出しても、判定できなかったとして扱う
        return False
    return bool(parsed.get("version")) or bool(parsed.get("entries"))


def looks_like_html(content_type: str, body: bytes) -> bool:
    if content_type in _HTML_CT:
        return True
    root = _root_tag(body)
    return root in ("html", "head", "body") or b"<html" in body[:2048].lower()


# --- HTML から探す ----------------------------------------------------------------

def _http_url(url: str) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and bool(p.hostname)


def valid_url(url: str) -> bool:
    """http(s) の URL として取得できる形か(制御文字・不正なホスト名・ポート番号などを拒否する)。

    取得に失敗したときに入力をそのまま登録するので、形式の正しくない URL はここで止める。
    """
    if not _http_url(url) or any(ord(c) < 0x20 or ord(c) == 0x7F for c in url):
        return False
    try:
        urlparse(url).port  # 範囲外のポート番号は ValueError
        u = httpx.URL(url)
        host = u.host  # 国際化ドメイン名(IDNA)の検査も行われる
    except (httpx.InvalidURL, ValueError, UnicodeError):
        return False
    if u.scheme not in ("http", "https") or not host:
        return False
    return not any(c in host for c in "%/\\@") and not any(c.isspace() for c in host)


def find_links(html: bytes, page_url: str) -> tuple[list[Candidate], str]:
    """HTML の <link rel="alternate"> からフィードの候補を集める。ページのタイトルも返す。"""
    try:
        doc = lxml.html.document_fromstring(html)
    except (ValueError, lxml.etree.ParserError):
        return [], ""
    base = page_url
    for b in doc.iter("base"):
        href = (b.get("href") or "").strip()
        if href:
            joined = urljoin(page_url, href)
            if _http_url(joined):
                base = joined
            break
    page_title = ""
    t = doc.find(".//title")
    if t is not None and t.text:
        page_title = " ".join(t.text.split())[:200]
    out: list[Candidate] = []
    seen: set[str] = set()
    for link in doc.iter("link"):
        rels = (link.get("rel") or "").lower().split()
        ctype = (link.get("type") or "").split(";", 1)[0].strip().lower()
        href = (link.get("href") or "").strip()
        if "alternate" not in rels or ctype not in LINK_TYPES or not href:
            continue
        url = urljoin(base, href)
        if not valid_url(url) or url in seen:
            continue
        seen.add(url)
        title = " ".join((link.get("title") or "").split())[:200]
        out.append(Candidate(url, title, LINK_TYPES[ctype]))
        if len(out) >= MAX_CANDIDATES:
            break
    return out, page_title


def _feed_title(body: bytes) -> tuple[str, str]:
    parsed = _parse_feed(body)
    title = " ".join((parsed.feed.get("title") or "").split())[:200]
    version = parsed.get("version") or ""
    kind = "Atom" if version.startswith("atom") else "JSON Feed" if version.startswith("json") else "RSS"
    return title, kind


# --- 取得 -------------------------------------------------------------------------

async def _get(client: httpx.AsyncClient, url: str, limit: int) -> tuple[httpx.Response, bytes]:
    async with client.stream("GET", url) as resp:
        body = await netguard.read_limited(resp, limit, truncate=True) if resp.status_code < 400 else b""
    return resp, body


async def _probe(client: httpx.AsyncClient, url: str) -> Candidate | None:
    try:
        resp, body = await _get(client, url, MAX_PROBE_BYTES)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, UnicodeError):
        # リダイレクト先が不正な URL のときなども、候補にしないだけにする
        return None
    if resp.status_code >= 400 or not looks_like_feed(_content_type(resp), body):
        return None
    loop = asyncio.get_running_loop()
    title, kind = await loop.run_in_executor(extract._extract_pool, _feed_title, body)
    return Candidate(str(resp.url), title, kind)


async def _probe_common(settings: Settings, page_url: str) -> list[Candidate]:
    p = urlparse(page_url)
    origin = f"{p.scheme}://{p.netloc}"
    urls = [origin + path for path in COMMON_PATHS]
    async with make_client(settings, PROBE_TIMEOUT) as client:
        tasks = [asyncio.create_task(_probe(client, u)) for u in urls]
        done, pending = await asyncio.wait(tasks, timeout=PROBE_TOTAL_SECONDS)
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    out: list[Candidate] = []
    seen: set[str] = set()
    for t in tasks:  # 試した順に並べる
        if t in done and not t.cancelled() and t.exception() is None and (c := t.result()) and c.url not in seen:
            seen.add(c.url)
            out.append(c)
    return out


def _check_host(url: str) -> str:
    try:
        return netguard.check_host(url)
    except (ValueError, UnicodeError):  # 名前解決に渡せないホスト名(念のため)
        return "blocked"


async def _drop_internal(settings: Settings, cands: list[Candidate]) -> list[Candidate]:
    """候補のうち、内部アドレスを指すものを除く(購読しても取得できないため)。"""
    if settings.allow_private_fetch:
        return cands
    results = await asyncio.gather(*(asyncio.to_thread(_check_host, c.url) for c in cands))
    return [c for c, r in zip(cands, results) if r != "blocked"]


_TIMEOUT_MESSAGE = "タイムアウトしました(サイトの応答が遅すぎます)。"


async def discover(url: str, settings: Settings) -> Result:
    """URL がフィードならそのまま、サイトのページならフィードの候補を探す。"""
    if not _http_url(url):
        return Result("invalid", message="http:// または https:// で始まる URL を入力してください。")
    if not valid_url(url):
        return Result("invalid", message="URL の形式が正しくありません(ホスト名・ポート番号・使えない文字を確かめてください)。")
    try:
        return await asyncio.wait_for(_discover(url, settings), DISCOVER_TOTAL_SECONDS)
    except asyncio.TimeoutError:
        return Result("error", message=_TIMEOUT_MESSAGE)


async def _fetch_page(settings: Settings, url: str) -> tuple[httpx.Response, bytes]:
    async with make_client(settings) as client:
        return await _get(client, url, MAX_PAGE_BYTES)


async def _discover(url: str, settings: Settings) -> Result:
    try:
        resp, body = await asyncio.wait_for(_fetch_page(settings, url), PAGE_TOTAL_SECONDS)
    except asyncio.TimeoutError:
        return Result("error", message=_TIMEOUT_MESSAGE)
    except netguard.BlockedAddress:
        return Result("blocked", message="内部ネットワークのアドレスへの接続は許可されていません。")
    except httpx.TooManyRedirects:
        return Result("error", message="リダイレクトが多すぎます。")
    except httpx.HTTPError as e:
        return Result("error", message=f"接続エラー: {type(e).__name__}")
    except (httpx.InvalidURL, ValueError, UnicodeError):
        # リダイレクト先(Location)が不正な URL のときなど
        return Result("error", message="リダイレクト先などの URL が不正なため、ページを確認できませんでした。")
    if resp.status_code >= 400:
        return Result("error", message=f"HTTP {resp.status_code}", status_code=resp.status_code)

    ctype = _content_type(resp)
    if looks_like_feed(ctype, body):
        return Result("feed", url=url)
    # 先頭だけでは判定できなかったもの(HTML と明示されていないもの)は、解析して確かめる
    loop = asyncio.get_running_loop()
    if ctype not in _HTML_CT and await loop.run_in_executor(extract._extract_pool, sniff_feed, body):
        return Result("feed", url=url)
    if not looks_like_html(ctype, body):
        # フィードの形が変わっているだけかもしれないので、入力された URL をそのまま登録してもらう
        # (問題があれば、取得のときにフィードの状態としてエラーが表示される)
        return Result("unknown", url=url, message="フィードかどうかを判定できませんでした。")

    final_url = str(resp.url)
    cands, page_title = await loop.run_in_executor(extract._extract_pool, find_links, body, final_url)
    if not cands:
        cands = await _probe_common(settings, final_url)
    cands = await _drop_internal(settings, cands)
    for c in cands:
        if not c.title:
            c.title = page_title
    if not cands:
        return Result("none", url=final_url)
    return Result("found", url=final_url, candidates=cands)
