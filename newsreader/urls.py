"""URL の正規化。"""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id",
    "fbclid", "gclid", "yclid", "mc_cid", "mc_eid", "ref", "from", "rss", "feed",
    "ncid", "cmpid", "n_cid", "ref_cd",
}


def normalize_feed_url(url: str) -> str:
    """フィード URL の表記ゆれ(前後空白、ホストの大文字)だけを整える。"""
    url = url.strip()
    p = urlparse(url)
    if not p.scheme:
        p = urlparse("http://" + url)
    return urlunparse((p.scheme.lower(), p.netloc.lower(), p.path or "/", p.params, p.query, ""))


def article_key(url: str) -> str:
    """記事の重複判定用キー。スキームと追跡用パラメータの違いを無視する。"""
    p = urlparse(url.strip())
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k.lower() not in _TRACKING_PARAMS]
    path = p.path.rstrip("/") or "/"
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return urlunparse(("", host, path, "", urlencode(sorted(query)), ""))


_FEED_KEY_RE = re.compile(r"f\d+:")


def feed_article_key(feed_id: int, key: str) -> str:
    """フィードの記事の url_key("f<フィード ID>:" + article_key。最初にその記事を配信したフィードの ID)。

    記事の行は、別のフィードが同じ URL を配信しても、内容(見出し・要約・著者・日時・画像)がすべて同じとき
    だけ共有する(fetcher.store_entries)。内容が違えば別の行にするので、あるフィードが名乗った URL で、
    ほかのフィードの記事の内容(見出し・要約・翻訳・本文)が見えたり、書き換わったりすることはない。
    同じフィードの中では、同じ URL の記事は 1 件にまとまる。URL そのもの(article_key)は articles.url_base に入れる。
    article_key("//" で始まる。以前の版のフィードの記事の url_key)や、利用者が URL で入れた記事のキー
    ("u<利用者 ID>:" で始まる。later_add.own_key)とは重ならない。
    """
    return f"f{int(feed_id)}:{key}"


def base_key(url_key: str) -> str:
    """フィードの記事の url_key から、URL の部分(article_key)を取り出す。以前の版のキーはそのまま返す。"""
    m = _FEED_KEY_RE.match(url_key or "")
    return url_key[m.end():] if m else url_key


def clean_article_url(url: str) -> str:
    """表示・リンク用に追跡パラメータを取り除いた URL。"""
    p = urlparse(url.strip())
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k.lower() not in _TRACKING_PARAMS]
    return urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(query), p.fragment))
