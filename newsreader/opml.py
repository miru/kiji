"""OPML の取り込みと書き出し。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from email.utils import formatdate
from urllib.parse import urlparse
from xml.sax.saxutils import quoteattr

from lxml import etree

from .db import Database, now_iso
from .urls import normalize_feed_url

PAGE_TYPE = "kiji-page"  # --- pagefeed --- ページ監視の outline の type
# --- pagefeed --- フィードらしい URL(拡張子・よくある名前)。type="kiji-page" でもページ監視にはしない
_FEEDISH_PATH = re.compile(r"(\.(xml|rss|rdf|atom)|/(feed|rss|rss2|atom))/?$", re.I)
_FEEDISH_QUERY = re.compile(r"(^|&)(feed|format|type)=(rss2?|atom|xml|rdf)(&|$)", re.I)

MAX_FEEDS_PER_IMPORT = 500          # 1 回の取り込みで新しく購読に加える件数の上限
MAX_SUBSCRIPTIONS_PER_USER = 2000   # 取り込みで増やせる、1 人あたりの購読の件数の上限
MAX_URL_LEN = 2048
MAX_TITLE_LEN = 200                 # 題名・フォルダ名の長さ(画面からの追加と同じ)


def looks_like_feed_url(url: str) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    return bool(_FEEDISH_PATH.search(p.path or "") or _FEEDISH_QUERY.search(p.query or ""))


@dataclass
class OpmlFeed:
    url: str
    title: str
    site_url: str
    folder: str
    kind: str = "feed"   # --- pagefeed --- page: ページ監視(type="kiji-page")


@dataclass
class ImportResult:
    added: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)   # OPML 内の重複(別フォルダに同じフィード)
    skipped: list[str] = field(default_factory=list)       # URL のない項目・空フォルダ・URL が正しくない項目
    invalid: int = 0              # URL が正しくない(http・https 以外など)ので取り込まなかった件数(skipped にも入る)
    over_limit: int = 0           # 1 回の上限(MAX_FEEDS_PER_IMPORT)を超えたので取り込まなかった件数
    over_subscriptions: int = 0   # 購読の上限(MAX_SUBSCRIPTIONS_PER_USER)を超えるので取り込まなかった件数

    @property
    def skipped_total(self) -> int:
        return len(self.skipped) + self.over_limit + self.over_subscriptions

    def summary(self) -> str:
        """取り込みの結果を伝える文(画面とコマンドラインで使う)。"""
        msg = (f"取り込み完了: 追加 {len(self.added)} 件、登録済み {len(self.already)} 件、"
               f"OPML 内の重複 {len(self.duplicates)} 件、スキップ {self.skipped_total} 件。")
        if self.invalid:
            msg += f"URL が正しくない項目(http・https 以外など){self.invalid} 件は取り込みませんでした。"
        if self.over_limit:
            msg += (f"1 回に取り込めるのは {MAX_FEEDS_PER_IMPORT} 件までのため、残りの {self.over_limit} 件は"
                    "取り込みませんでした(同じファイルをもう一度取り込むと、続きを取り込めます)。")
        if self.over_subscriptions:
            msg += (f"購読は 1 人 {MAX_SUBSCRIPTIONS_PER_USER} 件までのため、{self.over_subscriptions} 件は"
                    "取り込みませんでした。")
        return msg


def parse_opml(data: bytes) -> tuple[list[OpmlFeed], list[str]]:
    """フィード一覧と、スキップした項目の説明を返す。外部実体は展開しない。"""
    if b"<!ENTITY" in data or b"<!DOCTYPE" in data:
        raise ValueError("DOCTYPE/ENTITY を含む OPML は受け付けません。")
    # UTF-16 などで書かれていると上のバイト列の確認をすり抜けるので、解析した結果でも DTD が無いことを確かめる。
    # 実体の展開・DTD の読み込み・ネットワークへのアクセスはしない。
    parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True, huge_tree=False)
    root = etree.fromstring(data, parser)
    info = root.getroottree().docinfo
    if info.doctype or info.internalDTD is not None or info.externalDTD is not None:
        raise ValueError("DOCTYPE/ENTITY を含む OPML は受け付けません。")
    body = root.find("body")
    if body is None:
        raise ValueError("OPML に body 要素がありません。")
    feeds: list[OpmlFeed] = []
    skipped: list[str] = []

    def walk(node, folder: str) -> None:
        for child in node.findall("outline"):
            xml_url = (child.get("xmlUrl") or "").strip()
            title = (child.get("title") or child.get("text") or "").strip()
            html_url = (child.get("htmlUrl") or "").strip()
            if xml_url:
                feeds.append(OpmlFeed(xml_url, title, html_url, folder))
            # --- pagefeed ---
            # kiji が書き出したページ監視(xmlUrl が無いので、ほかの RSS リーダーは取り込まない)
            elif (child.get("type") or "").strip().lower() == PAGE_TYPE and html_url.lower().startswith(("http://", "https://")):
                # フィードらしい URL はページ監視にしない(ほかの人の通常の購読を壊さないように)。
                # 種類の最終的な判定は最初の取得で行う(フィードが返ればフィードに切り替える。pagefeed.convert_to_feed)
                kind = "feed" if looks_like_feed_url(html_url) else "page"
                feeds.append(OpmlFeed(html_url, title, "" if kind == "feed" else html_url, folder, kind))
            # --- /pagefeed ---
            else:
                kids = child.findall("outline")
                if kids:
                    walk(child, title or folder)
                else:
                    skipped.append(f"空のフォルダまたは URL なし: {title or '(無題)'}")

    walk(body, "")
    return feeds, skipped


def _valid_url(url: str) -> bool:
    """購読として登録してよい URL か(画面からフィードを追加するときと同じ検査。http・https だけ)。"""
    from . import discover
    return len(url) <= MAX_URL_LEN and discover.valid_url(url)


def import_opml(db: Database, user_id: int, data: bytes) -> ImportResult:
    """OPML の購読を取り込む。

    - URL は http・https の正しい形のものだけ(javascript: や file: などは取り込まない)。
    - 新しく購読に加えるのは 1 回に MAX_FEEDS_PER_IMPORT 件まで、購読の合計は MAX_SUBSCRIPTIONS_PER_USER 件まで
      (大きな OPML で、取得するフィードを際限なく増やせないように)。すでに購読しているものは数えない。
    - feeds の行は同じ URL を購読する全員が共有するので、OPML に書かれた名前(利用者が付けた名前かもしれない)は
      その人の subscriptions.title にだけ入れる。feeds.title はフィード自身の題名で、最初の取得のときに入る。
    """
    feeds, skipped = parse_opml(data)
    result = ImportResult(skipped=skipped)
    seen: dict[str, str] = {}
    with db.connect() as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM subscriptions WHERE user_id = ?", (user_id,)).fetchone()["n"]
        for f in feeds:
            title, folder = f.title[:MAX_TITLE_LEN], f.folder[:MAX_TITLE_LEN]
            if not _valid_url(f.url):
                result.invalid += 1
                result.skipped.append(f"URL が正しくない: {title[:80] or '(無題)'}")
                continue
            key = normalize_feed_url(f.url)
            label = f"{title} ({folder or 'フォルダなし'})"
            if key in seen:
                result.duplicates.append(f"{title}: 「{seen[key]}」と「{folder}」に重複。最初のフォルダに登録")
                continue
            seen[key] = folder
            row = conn.execute("SELECT id FROM feeds WHERE url = ?", (key,)).fetchone()
            if row is not None and conn.execute(
                "SELECT 1 FROM subscriptions WHERE user_id = ? AND feed_id = ?", (user_id, row["id"])
            ).fetchone():
                result.already.append(label)
                continue
            # ここから先は新しい購読。上限を超える分は数えるだけで、何も作らない
            if total >= MAX_SUBSCRIPTIONS_PER_USER:
                result.over_subscriptions += 1
                continue
            if len(result.added) >= MAX_FEEDS_PER_IMPORT:
                result.over_limit += 1
                continue
            if row is None:
                # --- pagefeed --- ページ監視は kind = 'page' で登録する(読み取り方は最初の取得のときに作る)
                site_url = f.site_url if _valid_url(f.site_url) else ""
                cur = conn.execute(
                    "INSERT INTO feeds(url, title, site_url, kind, created_at) VALUES (?,?,?,?,?)",
                    (key, "", site_url, f.kind, now_iso()),
                )
                feed_id = cur.lastrowid
            else:
                feed_id = row["id"]
            conn.execute(
                "INSERT INTO subscriptions(user_id, feed_id, folder, title, created_at) VALUES (?,?,?,?,?)",
                (user_id, feed_id, folder, title, now_iso()),
            )
            total += 1
            result.added.append(label)
    return result


def export_opml(db: Database, user_id: int, username: str) -> str:
    """利用者の購読をフォルダ構成つきの OPML にする。Feedly・Inoreader などの他の RSS リーダーで取り込める形。"""
    rows = db.query(
        """SELECT s.folder, COALESCE(NULLIF(s.title, ''), NULLIF(f.title, ''), f.url) AS title, f.url, f.site_url,
                  f.kind
           FROM subscriptions s JOIN feeds f ON f.id = s.feed_id
           WHERE s.user_id = ? ORDER BY s.folder, title""",
        (user_id,),
    )
    folders: dict[str, list] = {}
    for r in rows:
        folders.setdefault(r["folder"], []).append(r)
    created = formatdate(usegmt=True)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<opml version="1.0">',
             f"  <head><title>{_esc(username)} subscriptions</title><dateCreated>{created}</dateCreated></head>",
             "  <body>"]
    for folder, items in folders.items():
        indent = "    "
        if folder:
            lines.append(f"    <outline text={quoteattr(folder)} title={quoteattr(folder)}>")
            indent = "      "
        for r in items:
            # --- pagefeed ---
            # ページ監視は xmlUrl を付けずに書き出す(ほかの RSS リーダーがフィードとして取得して失敗しないように)。
            # kiji は type="kiji-page" と htmlUrl を見てページ監視として取り込む
            if r["kind"] == "page":
                lines.append(
                    f'{indent}<outline type="{PAGE_TYPE}" text={quoteattr(r["title"])} title={quoteattr(r["title"])} '
                    f'htmlUrl={quoteattr(r["url"])}/>'
                )
                continue
            # --- /pagefeed ---
            html_url = f" htmlUrl={quoteattr(r['site_url'])}" if r["site_url"] else ""
            lines.append(
                f'{indent}<outline type="rss" text={quoteattr(r["title"])} title={quoteattr(r["title"])} '
                f'xmlUrl={quoteattr(r["url"])}{html_url}/>'
            )
        if folder:
            lines.append("    </outline>")
    lines += ["  </body>", "</opml>"]
    return "\n".join(lines) + "\n"


def subscription_limit_error(db, user_id: int) -> str | None:
    """購読が上限(MAX_SUBSCRIPTIONS_PER_USER)に達していれば、その案内の文。達していなければ None。

    取り込みだけでなく、1 件ずつの追加(URL・ページ監視)でも同じ上限を使う(上限が無いと、利用者が
    いくらでも URL を登録して、サーバーに取得させ続けられた)。
    """
    n = db.one("SELECT COUNT(*) AS n FROM subscriptions WHERE user_id = ?", (user_id,))["n"]
    if n >= MAX_SUBSCRIPTIONS_PER_USER:
        return f"購読は 1 人 {MAX_SUBSCRIPTIONS_PER_USER} 件までです。使っていない購読を解除してから追加してください。"
    return None


def export_filename(today: date) -> str:
    """書き出しファイル名。ユーザー名は日本語でもよいので、ヘッダーで壊れないよう ASCII だけにする。"""
    return f"kiji-subscriptions-{today:%Y-%m-%d}.opml"


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
