"""広告記事の判定と、記事 HTML から広告・トラッキング要素を取り除く処理。"""
from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

import nh3
from lxml import etree, html as lxml_html

# --- 広告記事の判定 -----------------------------------------------------------

# タイトル先頭や括弧内の広告表記
_AD_TITLE_PATTERNS = [
    re.compile(r"^\s*[\[［【(（<＜]?\s*(PR|ＰＲ|AD|ＡＤ|広告|Sponsored|SPONSORED|スポンサード|スポンサー|提供|タイアップ|Promotion)\s*[\]］】)）>＞:：]", re.I),
    re.compile(r"[【［\[(（]\s*(PR|ＰＲ|広告|Sponsored|スポンサー(ド)?|タイアップ|提供記事|プロモーション)\s*[】］\])）]", re.I),
    re.compile(r"^\s*(PR|AD)\s*[|｜]", re.I),
    re.compile(r"Sponsored by\s", re.I),
]

# 広告として扱うカテゴリ名
_AD_CATEGORIES = {"pr", "ad", "ads", "広告", "sponsored", "スポンサー", "スポンサード", "タイアップ", "プロモーション", "promotion", "advertorial"}

# 広告配信・アフィリエイト・計測のホスト(部分一致)
AD_HOSTS = (
    "doubleclick.net", "googlesyndication.com", "googleadservices.com", "adservice.google",
    "amazon-adsystem.com", "a8.net", "px.a8.net", "moshimo.com", "valuecommerce.com",
    "accesstrade.net", "afi-b.com", "felmat.net", "rentracks.jp", "linksynergy.com",
    "ad.rssad.jp", "rssad.jp/rss/ad", "adingo.jp", "i-mobile.co.jp", "microad.jp",
    "taboola.com", "outbrain.com", "popin.cc", "logly.co.jp", "uzou.jp", "fluct.jp",
    "criteo.com", "adnxs.com", "smartnews-ads.com", "yads.yahoo.co.jp",
)

# 1px 画像などのトラッキング用ホスト(部分一致)
TRACKING_HOSTS = (
    "feeds.feedburner.com/~r", "feeds.feedburner.com/~ff", "feedburner.google.com",
    "feedproxy.google.com/~r", "stats.wordpress.com", "pixel.wp.com", "rssad.jp",
    "feedsportal.com", "pheedo.com", "feeds.feedblitz.com", "statcounter.com",
    "google-analytics.com", "googletagmanager.com", "facebook.com/tr", "bat.bing.com",
)


def _host_matches(url: str, hosts: tuple[str, ...]) -> bool:
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    target = (parsed.netloc + parsed.path).lower()
    return any(h in target for h in hosts)


def detect_ad(title: str, url: str, categories: list[str] | None = None) -> str | None:
    """広告記事と判定した場合はその理由を返す。"""
    t = title or ""
    for pat in _AD_TITLE_PATTERNS:
        if pat.search(t):
            return "タイトルに広告表記"
    for c in categories or []:
        if c and c.strip().lower() in _AD_CATEGORIES:
            return f"カテゴリ「{c.strip()}」"
    if _host_matches(url, AD_HOSTS):
        return "広告配信元へのリンク"
    return None


# --- HTML のクリーンアップ ---------------------------------------------------

_DROP_TAGS = {"script", "style", "iframe", "ins", "noscript", "form", "button", "input",
              "select", "textarea", "object", "embed", "svg", "canvas", "aside", "nav", "footer"}

_AD_CLASS_RE = re.compile(
    r"(^|[\s_-])(ad|ads|adsense|adsbygoogle|advert|advertisement|advertising|sponsor|sponsored|"
    r"pr-?box|pr-?area|promo|promotion|banner|affiliate|taboola|outbrain|popin|logly|uzou|"
    r"share|sns|social|related|recommend|newsletter|subscribe)([\s_-]|$)",
    re.I,
)

ALLOWED_TAGS = {
    "a", "abbr", "b", "blockquote", "br", "code", "del", "div", "em", "figcaption", "figure",
    "h1", "h2", "h3", "h4", "h5", "h6", "hr", "i", "img", "kbd", "li", "mark", "ol", "p", "pre",
    "q", "s", "small", "span", "strong", "sub", "sup", "table", "tbody", "td", "tfoot", "th",
    "thead", "tr", "u", "ul", "dl", "dt", "dd", "picture", "source", "time", "caption",
}
ALLOWED_ATTRS = {
    "a": {"href", "title"},
    "img": {"src", "alt", "title", "width", "height"},
    "source": {"srcset", "type", "media"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan"},
    "time": {"datetime"},
    "*": set(),
}


# 1 つの記事・エントリーの HTML として扱う長さの上限(文字数)。これより長い分は解析しない
MAX_HTML_CHARS = 1_000_000
# XML として使えない文字(lxml が ValueError にする)。制御文字・サロゲート・U+FFFE/U+FFFF
_XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\ufffe\uffff]")


def _fragment(raw: str):
    """HTML の断片を lxml で解析する。XML として使えない文字(制御文字など)は先に取り除く。
    解析できなければ None。

    以前は ValueError のとき生の入力をそのまま nh3 に渡していたが、lxml の入れ子の深さの上限(255)を
    通らないため、制御文字 1 つと深い入れ子で nh3 に数十分かかった(フィードの取得が書き込みのロックを
    握ったまま止まる)。生の入力は nh3 に渡さない。
    """
    raw = _XML_INVALID.sub("", raw[:MAX_HTML_CHARS])
    if not raw.strip():
        return None
    try:
        return lxml_html.fragment_fromstring(raw, create_parent="div")
    except (etree.ParserError, ValueError):
        return None


def _is_tracking_img(el) -> bool:
    src = el.get("src") or ""
    w, h = el.get("width"), el.get("height")
    if w in ("1", "0") or h in ("1", "0"):
        return True
    return _host_matches(src, TRACKING_HOSTS) or _host_matches(src, AD_HOSTS)


_SRCSET_DESC_RE = re.compile(r"^(?:\d+w|\d+(?:\.\d+)?x)$", re.I)


def parse_srcset(raw: str | None) -> list[tuple[str, str]]:
    """srcset を (URL, 幅や倍率の記述) の一覧に分ける。URL の中のカンマ(w_300,h_200 など)では区切らない。"""
    raw = raw or ""
    out: list[tuple[str, str]] = []
    i, n = 0, len(raw)
    while i < n:
        while i < n and (raw[i].isspace() or raw[i] == ","):
            i += 1
        if i >= n:
            break
        start = i
        while i < n and not raw[i].isspace():
            i += 1
        url = raw[start:i]
        desc = ""
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            dstart = i
            parens = 0
            while i < n:
                ch = raw[i]
                if ch == "(":
                    parens += 1
                elif ch == ")" and parens > 0:
                    parens -= 1
                elif ch == "," and parens == 0:
                    break
                i += 1
            desc = " ".join(raw[dstart:i].split())
            if i < n and raw[i] == ",":
                i += 1
        if url:
            out.append((url, desc))
    return out


def _clean_srcset(raw: str, base_url: str | None) -> str:
    """<source srcset> を検証し、安全な http(s) 絶対 URL の候補だけを残す。"""
    out: list[str] = []
    for url, desc in parse_srcset(raw):
        resolved = urljoin(base_url, url) if base_url else url
        try:
            p = urlparse(resolved)
        except ValueError:
            continue
        if p.scheme not in ("http", "https") or not p.hostname:
            continue
        if _host_matches(resolved, AD_HOSTS) or _host_matches(resolved, TRACKING_HOSTS):
            continue
        if desc and _SRCSET_DESC_RE.match(desc):
            out.append(f"{resolved} {desc}")
        else:
            out.append(resolved)
    return ", ".join(out)


def clean_html(raw: str, base_url: str | None = None) -> str:
    """記事 HTML から広告・トラッキング・危険な要素を取り除く。"""
    if not raw or not raw.strip():
        return ""
    doc = _fragment(raw)
    if doc is None:
        return ""

    # 遅延読み込みの実 URL は make_links_absolute より前に src へ昇格し、相対パスが同一オリジンに
    # 向かないようにする
    for img in doc.iter("img"):
        cur = (img.get("src") or "").strip()
        if not cur.startswith(("http://", "https://")):
            for attr in ("data-src", "data-original", "data-lazy-src"):
                val = (img.get(attr) or "").strip()
                if val:
                    img.set("src", val)
                    break

    if base_url:
        try:
            doc.make_links_absolute(base_url, resolve_base_href=True)
        except ValueError:
            pass

    for el in list(doc.iter()):
        if not isinstance(el.tag, str):
            continue
        parent = el.getparent()
        if parent is None:
            continue
        tag = el.tag.lower()
        cls = " ".join(filter(None, [el.get("class"), el.get("id")]))
        if tag in _DROP_TAGS or (cls and _AD_CLASS_RE.search(cls)):
            el.drop_tree()
            continue
        if tag == "img":
            if _is_tracking_img(el):
                el.drop_tree()
                continue
        if tag == "source":
            cleaned_srcset = _clean_srcset(el.get("srcset") or "", base_url)
            if not cleaned_srcset:
                el.drop_tree()
                continue
            el.set("srcset", cleaned_srcset)
        if tag == "a":
            href = el.get("href") or ""
            if _host_matches(href, AD_HOSTS) or _host_matches(href, TRACKING_HOSTS):
                # 広告の画像(バナー)や文字の無いリンクは丸ごと、文字のリンクはリンクだけを外して文字を残す。
                # アフィリエイトのリンクは計測用の画像を文字と一緒に入れていることが多く、丸ごと消すと文が欠ける
                # (計測用の画像は、この後の img の処理で消える)
                if (any(not _is_tracking_img(img) for img in el.iter("img"))
                        or not (el.text_content() or "").strip()):
                    el.drop_tree()
                else:
                    el.drop_tag()
                continue

    html_str = lxml_html.tostring(doc, encoding="unicode")
    cleaned = nh3.clean(
        html_str,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        url_schemes={"http", "https"},
        url_relative="deny",
        link_rel="noopener noreferrer nofollow",
        set_tag_attribute_values={
            "a": {"target": "_blank"},
            "img": {"loading": "lazy", "referrerpolicy": "no-referrer"},
        },
    )
    # 空の段落・div を整理
    cleaned = re.sub(r"<(p|div|span)>\s*(<br>\s*)*</\1>", "", cleaned)
    return cleaned.strip()


def html_to_text(raw: str, limit: int = 400) -> str:
    if not raw:
        return ""
    doc = _fragment(raw)
    if doc is not None:
        text = doc.text_content()
    else:
        text = _XML_INVALID.sub("", re.sub(r"<[^>]+>", " ", raw[:MAX_HTML_CHARS]))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def first_image(raw: str) -> str | None:
    if not raw:
        return None
    doc = _fragment(raw)
    if doc is None:
        return None
    for img in doc.iter("img"):
        src = img.get("src") or ""
        # http の画像も使う(サムネイルはサーバーが取ってきて配信する。thumbs.py)
        if src.startswith(("https://", "http://")) and not _is_tracking_img(img):
            return src
    return None
