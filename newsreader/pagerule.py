"""ページ監視の「読み取り方(ルール)」の言語・HTML の解析・ルールの評価(副作用なし)。

ルールは XPath の形の文字列 {item, link, title, date?} で保存するが、受け付けるのは次の小さな部分集合だけ
(重い式・外部への参照・入れ子の条件を書けないようにする):

- ステップは子(/tag)か子孫(//tag)だけ。tag はタグ名か *。
  相対パス(link / title / date)の先頭に限り preceding-sibling::tag[n] / following-sibling::tag[n] を使える
- 条件は [@class='a b'] / [contains(@class,'x')] / [contains(concat(' ',normalize-space(@class),' '),' x ')] /
  [@id='x'] / [n](位置)だけ。入れ子の条件・関数・変数・演算子・他の軸は不可
- ステップは 12 個まで、// は item で 3 個・相対パスで 2 個まで、条件は 1 ステップに 5 個まで
- 相対パスの最後に限り /@href・/@datetime・/@content・/@title
- item は 1 ステップだけで class / id の条件が無いもの(//li・//a・//div など)を不可(広すぎる)

検査した式は部品(Step)に分解してから書き直したものだけを評価する。AI には XPath の文字列を書かせず、
部品の JSON(rule_from_ai)を返させてここで XPath にする。

評価は「// で区切った区間」ごとに lxml に渡し、区間の間では入れ子になった要素を除いてから次の区間を各要素から
評価する(libxml2 の // の重複除去が要素数の 2 乗になるのを避ける)。文書の要素数・属性の長さにも上限を設ける。

pagefeed からは run() で別プロセス(serve())に評価させ、時間の上限を超えたらプロセスごと止める
(XPath の評価は Python から中断できないため)。
"""
from __future__ import annotations

import atexit
import base64
import json
import os
import queue
import re
import select
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from urllib.parse import urljoin, urlparse

import lxml.etree
import lxml.html

from .urls import article_key

# 文書の大きさの上限(script・style などを除いた要素の数)。超えたら評価しない
MAX_PAGE_ELEMENTS = 20000
# class / id がこれより長い要素は、その属性を取り除く(条件の評価が重くならないように)
MAX_ATTR_LEN = 200
# ルール 1 回の評価で見る要素の数・取り出す記事数の上限
MAX_ITEM_NODES = 300
MAX_ITEMS = 100
# 検証: 最低限読み取れなければならない記事数
MIN_ITEMS = 3
# 見出しとみなす長さ(ヒューリスティック)
TITLE_MIN, TITLE_MAX = 8, 200
# 健康診断: いつもの件数に対してこの割合を下回ったら件数の減少とみなす
HEALTH_RATIO = 0.3
# AI に渡すページの骨格の大きさの上限(文字)
OUTLINE_MAX_CHARS = 30000
# ヒューリスティックで調べるリンクの数の上限
MAX_ANCHORS = 5000
# 記事 1 件の文字列として読む長さの上限(大きな要素の文字列をまるごと作らない)
ITEM_TEXT_MAX = 2000
SUMMARY_MAX = 300

# ルールの言語の上限
MAX_XPATH_LEN = 600
MAX_STEPS = 12
MAX_DESC_ITEM = 3
MAX_DESC_REL = 2
MAX_PREDS = 5
FIELDS = ("item", "link", "title", "date")
ATTRS = ("href", "datetime", "content", "title")


class RuleError(ValueError):
    pass


class PageError(ValueError):
    pass


# --- ルールの言語 -------------------------------------------------------------------

_TAG_RE = re.compile(r"[a-z][a-z0-9-]{0,30}")
_TOKEN = r"[\w-]{1,60}"
_TOKEN_RE = re.compile(_TOKEN)
_CLASSVAL = _TOKEN + r"(?: " + _TOKEN + r"){0,7}"
_NAME_AT = re.compile(r"\*|[a-z][a-z0-9-]{0,30}")
_ATTR_AT = re.compile(r"@([a-z]{1,20})")
_PRED_RES = (
    ("class_eq", re.compile(r"\s*@class\s*=\s*'(" + _CLASSVAL + r")'\s*")),
    ("class_has", re.compile(r"\s*contains\(\s*@class\s*,\s*'(" + _TOKEN + r")'\s*\)\s*")),
    ("class_token", re.compile(r"\s*contains\(\s*concat\(\s*' '\s*,\s*normalize-space\(\s*@class\s*\)\s*,\s*' '\s*\)"
                               r"\s*,\s*' (" + _TOKEN + r") '\s*\)\s*")),
    ("id", re.compile(r"\s*@id\s*=\s*'(" + _TOKEN + r")'\s*")),
    ("pos", re.compile(r"\s*([1-9][0-9]{0,2})\s*")),
)
_SIBLING_AXES = (("prev", "preceding-sibling::"), ("next", "following-sibling::"))
_AXIS_PREFIX = {"prev": "preceding-sibling::", "next": "following-sibling::"}
_NAMED = ("id", "class_eq", "class_has", "class_token")


@dataclass(frozen=True)
class Step:
    axis: str            # child / desc / prev / next
    tag: str             # タグ名か *
    preds: tuple = ()    # (種類, 値) の並び


@dataclass(frozen=True)
class Path:
    absolute: bool
    steps: tuple = ()
    attr: str = ""


def _render_pred(p) -> str:
    kind, v = p
    if kind == "class_eq":
        return f"[@class='{v}']"
    if kind == "class_has":
        return f"[contains(@class,'{v}')]"
    if kind == "class_token":
        return f"[contains(concat(' ',normalize-space(@class),' '),' {v} ')]"
    if kind == "id":
        return f"[@id='{v}']"
    return f"[{int(v)}]"


def _render_step(st: Step) -> str:
    return _AXIS_PREFIX.get(st.axis, "") + st.tag + "".join(_render_pred(p) for p in st.preds)


def render(path: Path) -> str:
    out = ""
    for k, st in enumerate(path.steps):
        if path.absolute or k > 0:
            out += ("//" if st.axis == "desc" else "/") + _render_step(st)
        else:
            out += (".//" if st.axis == "desc" else "") + _render_step(st)
    if path.attr:
        out += ("/@" if out else "@") + path.attr
    return out or "."


def _check_limits(path: Path, relative: bool) -> None:
    if not relative and not path.steps:
        raise RuleError("item のパスが空です")
    if len(path.steps) > MAX_STEPS:
        raise RuleError("XPath のステップが多すぎます")
    if sum(1 for s in path.steps if s.axis == "desc") > (MAX_DESC_REL if relative else MAX_DESC_ITEM):
        raise RuleError("XPath の // が多すぎます")
    for k, st in enumerate(path.steps):
        if len(st.preds) > MAX_PREDS:
            raise RuleError("XPath の条件が多すぎます")
        if sum(1 for kind, _ in st.preds if kind == "pos") > 1:
            raise RuleError("XPath の位置の条件が多すぎます")
        if st.axis in ("prev", "next"):
            if not relative or k != 0:
                raise RuleError("兄弟の軸は相対パスの先頭でだけ使えます")
            if not any(kind == "pos" for kind, _ in st.preds):
                raise RuleError("兄弟の軸には位置の条件([1] など)が必要です")
    if path.attr and (not relative or path.attr not in ATTRS):
        raise RuleError("XPath で使えない属性です")
    expr = render(path)
    if len(expr) > MAX_XPATH_LEN * 2:
        raise RuleError("XPath が長すぎます")
    try:
        lxml.etree.XPath(expr)
    except lxml.etree.XPathSyntaxError as e:
        raise RuleError(f"XPath の構文が正しくありません: {e}") from None


def parse_path(expr, relative: bool) -> Path:
    """許可した部分集合の XPath を Path に分解する(だめなら RuleError)。"""
    if not isinstance(expr, str):
        raise RuleError("XPath が文字列ではありません")
    s = expr.strip()
    if not s:
        raise RuleError("XPath が空です")
    if len(s) > MAX_XPATH_LEN:
        raise RuleError("XPath が長すぎます")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        raise RuleError("XPath に制御文字があります")
    if relative:
        if s == ".":
            return Path(False)
        if s.startswith("/"):
            raise RuleError("link / title / date は item からの相対パスにしてください")
        if s.startswith(".//"):
            i, sep = 3, "//"
        elif s.startswith("./"):
            i, sep = 2, "/"
        else:
            i, sep = 0, ""
    else:
        if s.startswith("//"):
            i, sep = 2, "//"
        elif s.startswith("/"):
            i, sep = 1, "/"
        else:
            raise RuleError("item は / で始まる絶対パスにしてください")
    steps: list[Step] = []
    attr = ""
    while True:
        if s.startswith("@", i):
            m = _ATTR_AT.fullmatch(s, i)
            if not relative or sep == "//" or not m:
                raise RuleError("XPath の属性の書き方が正しくありません")
            attr = m.group(1)
            break
        axis = "desc" if sep == "//" else "child"
        if relative and not steps and sep == "":
            for ax, prefix in _SIBLING_AXES:
                if s.startswith(prefix, i):
                    axis, i = ax, i + len(prefix)
                    break
        m = _NAME_AT.match(s, i)
        if not m:
            raise RuleError("XPath で使えない書き方です")
        tag, i = m.group(0), m.end()
        preds = []
        while i < len(s) and s[i] == "[":
            j = s.find("]", i)
            if j < 0:
                raise RuleError("XPath の括弧が対応していません")
            inner = s[i + 1:j]
            if "[" in inner:
                raise RuleError("XPath の条件の入れ子は使えません")
            for kind, rx in _PRED_RES:
                pm = rx.fullmatch(inner)
                if pm:
                    v = pm.group(1)
                    preds.append((kind, int(v) if kind == "pos" else v))
                    break
            else:
                raise RuleError("XPath で使えない条件です")
            i = j + 1
        steps.append(Step(axis, tag, tuple(preds)))
        if i == len(s):
            break
        if s.startswith("//", i):
            sep, i = "//", i + 2
        elif s.startswith("/", i):
            sep, i = "/", i + 1
        else:
            raise RuleError("XPath で使えない書き方です")
        if i == len(s):
            raise RuleError("XPath が / で終わっています")
    path = Path(not relative, tuple(steps), attr)
    _check_limits(path, relative)
    return path


def check_xpath(expr, relative: bool) -> str:
    """XPath を検査し、書き直した文字列を返す(だめなら RuleError)。"""
    return render(parse_path(expr, relative))


def _too_generic(path: Path) -> bool:
    """//li・//a・//div のように、1 ステップだけで class / id の条件が無い item。"""
    return len(path.steps) == 1 and not any(kind in _NAMED for kind, _ in path.steps[0].preds)


def check_rule(rule) -> dict:
    """ルール {item, link, title, date?} を検査し、書き直したものを返す(だめなら RuleError)。"""
    if not isinstance(rule, dict):
        raise RuleError("ルールの形式が正しくありません")
    item = parse_path(rule.get("item"), relative=False)
    if _too_generic(item):
        raise RuleError("item が広すぎます(class か id の条件、または 2 ステップ以上が必要です)")
    out = {"item": render(item),
           "link": check_xpath(rule.get("link"), relative=True),
           "title": check_xpath(rule.get("title"), relative=True)}
    date = rule.get("date")
    if isinstance(date, str) and date.strip():
        out["date"] = check_xpath(date, relative=True)
    return out


def _path_from_steps(steps, relative: bool) -> Path:
    if not isinstance(steps, list) or len(steps) > MAX_STEPS:
        raise RuleError("ステップの形式が正しくありません")
    out = []
    for st in steps:
        if not isinstance(st, dict):
            raise RuleError("ステップの形式が正しくありません")
        axis = str(st.get("axis") or "").strip().lower()
        if axis not in ("child", "descendant"):
            raise RuleError("ステップの axis が正しくありません")
        tag = str(st.get("tag") or "").strip().lower() or "*"
        if tag != "*" and not _TAG_RE.fullmatch(tag):
            raise RuleError("ステップの tag が正しくありません")
        preds = []
        el_id = str(st.get("id") or "").strip().lstrip("#")
        if el_id:
            if not _TOKEN_RE.fullmatch(el_id):
                raise RuleError("ステップの id が正しくありません")
            preds.append(("id", el_id))
        classes = [c.lstrip(".") for c in str(st.get("class") or "").split()]
        if len(classes) > 3:
            raise RuleError("ステップの class が多すぎます")
        for c in classes:
            if not _TOKEN_RE.fullmatch(c):
                raise RuleError("ステップの class が正しくありません")
            preds.append(("class_token", c))
        pos = st.get("position")
        pos = "" if pos is None or isinstance(pos, bool) else str(pos).strip()
        if pos:
            if not re.fullmatch(r"[1-9][0-9]{0,2}", pos):
                raise RuleError("ステップの position が正しくありません")
            preds.append(("pos", int(pos)))
        out.append(Step("desc" if axis == "descendant" else "child", tag, tuple(preds)))
    path = Path(not relative, tuple(out))
    _check_limits(path, relative)
    return path


def rule_from_ai(data) -> dict:
    """AI が返した部品の JSON から、検査済みのルールを作る(だめなら RuleError)。XPath の文字列は受け付けない。"""
    if not isinstance(data, dict):
        raise RuleError("ルールの形式が正しくありません")
    rule = {"item": render(_path_from_steps(data.get("item"), relative=False)),
            "link": render(_path_from_steps(data.get("link") or [], relative=True)),
            "title": render(_path_from_steps(data.get("title") or [], relative=True))}
    date = data.get("date") or []
    if date:
        rule["date"] = render(_path_from_steps(date, relative=True))
    return check_rule(rule)


# --- HTML の解析 --------------------------------------------------------------------

_META_CHARSET = re.compile(rb"<meta[^>]+charset\s*=\s*['\"]?\s*([A-Za-z0-9_.:-]+)", re.I)
_DROP_TAGS = ("script", "style", "noscript", "template", "svg", "iframe", "object", "embed")


def _charset(content_type: str) -> str:
    for part in re.split(r"[;,]", content_type or "")[1:]:
        k, _, v = part.partition("=")
        if k.strip().lower() == "charset" and v.strip():
            return v.strip().strip("'\"")
    return ""


def parse_page(body: bytes, content_type: str, url: str):
    """HTML を解析し、(文書, 相対 URL の基準) を返す。script・style などは取り除く。解析できなければ (None, url)。

    要素が MAX_PAGE_ELEMENTS を超える文書は PageError(評価しない)。長すぎる class / id は取り除く。
    """
    enc = _charset(content_type)
    if not enc and not _META_CHARSET.search(body[:4096]):
        # 文字コードの指定が無いときは UTF-8、だめなら日本語のサイトに多い Shift_JIS・EUC-JP を試す
        for cand in ("utf-8", "cp932", "euc-jp"):
            try:
                body.decode(cand)
            except UnicodeDecodeError:
                continue
            enc = cand
            break
    try:
        parser = lxml.html.HTMLParser(encoding=enc or None, remove_comments=True, remove_pis=True)
    except LookupError:
        parser = lxml.html.HTMLParser(remove_comments=True, remove_pis=True)
    try:
        doc = lxml.html.document_fromstring(body, parser=parser)
    except (ValueError, LookupError, lxml.etree.ParserError):
        try:
            doc = lxml.html.document_fromstring(body, parser=lxml.html.HTMLParser(remove_comments=True,
                                                                                  remove_pis=True))
        except (ValueError, lxml.etree.ParserError):
            return None, url
    for el in doc.xpath("//" + "|//".join(_DROP_TAGS)):
        el.drop_tree()
    n = 0
    for el in doc.iter():
        if not isinstance(el.tag, str):
            # コメント・処理命令などは評価に使わない
            continue
        n += 1
        if n > MAX_PAGE_ELEMENTS:
            raise PageError("ページが大きすぎます(要素が多すぎます)")
        for a in ("class", "id"):
            v = el.get(a)
            if v is not None and len(v) > MAX_ATTR_LEN:
                del el.attrib[a]
    base = url
    for b in doc.iter("base"):
        href = (b.get("href") or "").strip()
        if href:
            joined = urljoin(url, href)
            if _is_http(joined):
                base = joined
        break
    return doc, base


def _text(el, limit: int) -> str:
    """要素の文字列を limit 文字まで(大きな要素の文字列をまるごと作らない)。"""
    out, n = [], 0
    for t in el.itertext():
        out.append(t)
        n += len(t)
        if n >= limit:
            break
    return "".join(out)[:limit]


def page_title(doc) -> str:
    t = doc.find(".//title") if doc is not None else None
    return _norm_text(_text(t, 1000) if t is not None else "")[:200]


def _is_http(url: str) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and bool(p.hostname)


_SLD = {"co", "ac", "ne", "or", "go", "gr", "ed", "lg", "com", "net", "org", "edu", "gov"}


def site_of(url: str) -> str:
    """同じサイトかどうかを比べるためのホスト名(登録ドメインのおおまかな近似)。"""
    try:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    if not host or re.fullmatch(r"[\d.]+|[0-9a-f:]+", host):
        return host
    labels = host.split(".")
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _SLD:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _norm_text(s: str) -> str:
    return " ".join((s or "").split())


def _abs_link(href: str, base: str) -> str:
    href = (href or "").strip()
    if not href or href.startswith("#") or len(href) > 4000:
        return ""
    try:
        link = urljoin(base, href)
    except ValueError:
        return ""
    link = link.split("#", 1)[0]
    if not _is_http(link) or any(ord(c) < 0x20 for c in link):
        return ""
    return link[:2000]


# --- 日付 ---------------------------------------------------------------------------

_JA_DATE = re.compile(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?(?:[^\d]{0,12}?(\d{1,2})\s*[:時]\s*(\d{2}))?")
_ISO_OR_RFC = re.compile(r"\d{4}-\d{2}-\d{2}T|[A-Za-z]{3}")
JST = timezone(timedelta(hours=9))


def parse_date(s: str) -> datetime | None:
    """ページに書かれた日付を UTC の datetime にする。タイムゾーンが無いものは日本時間とみなす。"""
    s = _norm_text(s)[:100]
    if not s:
        return None
    if _ISO_OR_RFC.search(s):
        from feedparser.datetimes import _parse_date
        try:
            st = _parse_date(s)
        except Exception:
            st = None
        if st:
            try:
                return datetime(*st[:6], tzinfo=timezone.utc)
            except ValueError:
                return None
    m = _JA_DATE.search(s)
    if not m:
        return None
    y, mo, d, hh, mm = m.groups()
    try:
        if hh is None:
            day = datetime(int(y), int(mo), int(d), tzinfo=JST)
            now = datetime.now(JST)
            # 日付だけで今日のものは、見つけた時刻を使う(一覧で新しい順に並ぶように)
            if day.date() == now.date():
                return None
            return day.astimezone(timezone.utc)
        return datetime(int(y), int(mo), int(d), int(hh), int(mm), tzinfo=JST).astimezone(timezone.utc)
    except ValueError:
        return None


# --- ルールの評価 -------------------------------------------------------------------

@dataclass
class Item:
    link: str
    title: str
    date: datetime | None = None
    text: str = ""


@dataclass
class Extraction:
    items: list = field(default_factory=list)
    nodes: int = 0             # item の XPath に当たった要素の数(祖先になっているものを除く。最大 MAX_ITEM_NODES)
    empty_titles: int = 0      # 見出しが空だった要素の数
    error: str = ""

    @property
    def keys(self) -> set:
        return {article_key(i.link) for i in self.items}


class _Index:
    """要素の文書順の位置と、その要素の子孫の最後の位置(入れ子の判定に使う)。"""

    def __init__(self, doc):
        self.pos: dict = {}
        self.end: dict = {}
        stack = []
        i = 0
        for ev, el in lxml.etree.iterwalk(doc, events=("start", "end")):
            if ev == "start":
                self.pos[el] = i
                i += 1
                stack.append(el)
            else:
                self.end[el] = i - 1
                stack.pop()

    def prune(self, nodes: list) -> list:
        """文書順に並んだ要素から、前に残した要素の子孫を除く(残るものは互いに入れ子にならない)。"""
        out = []
        last_end = -1
        for n in nodes:
            p = self.pos.get(n)
            if p is None:
                continue
            if p <= last_end:
                continue
            out.append(n)
            last_end = self.end.get(n, p)
        return out

    def leaves(self, nodes: list) -> list:
        """文書順に並んだ要素から、ほかの要素の祖先になっているものを除く(残るものは互いに入れ子にならない)。

        記事の要素が入れ子になっていると、各要素からの相対パスの評価が文書全体を何度もたどることになるため。
        一覧を包む要素(class に同じ語を含むもの)より、中の記事の要素を残す。
        """
        items = []      # [要素, 除くか]
        stack = []      # items の位置(祖先の並び)
        for n in nodes:
            p = self.pos.get(n)
            if p is None:
                continue
            while stack and p > self.end.get(items[stack[-1]][0], -1):
                stack.pop()
            # stack に残っているものはすべて n の祖先。上から順に除く印を付ける(付いていればその下も付いている)
            for i in reversed(stack):
                if items[i][1]:
                    break
                items[i][1] = True
            items.append([n, False])
            stack.append(len(items) - 1)
        return [n for n, drop in items if not drop]


@lru_cache(maxsize=512)
def _compiled(expr: str):
    return lxml.etree.XPath(expr, smart_strings=False)


def _segments(path: Path) -> list[list[Step]]:
    segs: list[list[Step]] = []
    cur: list[Step] = []
    for st in path.steps:
        if st.axis == "desc" and cur:
            segs.append(cur)
            cur = []
        cur.append(st)
    if cur:
        segs.append(cur)
    return segs


def _seg_expr(seg: list[Step], absolute: bool) -> str:
    out = ""
    for k, st in enumerate(seg):
        if k == 0:
            if absolute:
                out += ("//" if st.axis == "desc" else "/") + _render_step(st)
            else:
                out += (".//" if st.axis == "desc" else "") + _render_step(st)
        else:
            out += "/" + _render_step(st)
    return out


def _is_el(n) -> bool:
    return isinstance(getattr(n, "tag", None), str)


def evaluate(path: Path, ctx, idx: _Index) -> list:
    """Path を ctx(item は文書、相対パスは item の要素)から評価する。// の区間ごとに入れ子を除いて評価する。"""
    segs = _segments(path)
    nodes = [ctx]
    for k, seg in enumerate(segs):
        expr = _compiled(_seg_expr(seg, path.absolute and k == 0))
        if k > 0:
            nodes = idx.prune([n for n in nodes if _is_el(n)])
        out = []
        for n in nodes:
            res = expr(n)
            if isinstance(res, list):
                out.extend(res)
        nodes = out
    if path.attr:
        return [v for v in (n.get(path.attr) for n in nodes if _is_el(n)) if v is not None]
    return nodes


def _first(path: Path, node, idx: _Index):
    res = evaluate(path, node, idx)
    return res[0] if res else None


def extract(doc, rule: dict, base_url: str, idx: _Index | None = None) -> Extraction:
    """ルールでページから記事を取り出す。同じサイト内の http(s) のリンクで、見出しのあるものだけ。"""
    ex = Extraction()
    if doc is None:
        ex.error = "ページを解析できません"
        return ex
    try:
        paths = {"item": parse_path(rule["item"], relative=False),
                 "link": parse_path(rule["link"], relative=True),
                 "title": parse_path(rule["title"], relative=True)}
        if rule.get("date"):
            paths["date"] = parse_path(rule["date"], relative=True)
    except (RuleError, KeyError, TypeError) as e:
        ex.error = f"ルールが正しくありません: {e}"
        return ex
    idx = idx or _Index(doc)
    site = site_of(base_url)
    try:
        nodes = idx.leaves([n for n in evaluate(paths["item"], doc, idx) if _is_el(n)])
    except lxml.etree.XPathError as e:
        ex.error = f"item: {type(e).__name__}"
        return ex
    seen: set[str] = set()
    for node in nodes[:MAX_ITEM_NODES]:
        ex.nodes += 1
        try:
            v = _first(paths["link"], node, idx)
            if _is_el(v):
                href = v.get("href")
                if href is None and v.tag != "a":
                    a = v.find(".//a[@href]")
                    href = a.get("href") if a is not None else None
                v = href
            link = _abs_link(v if isinstance(v, str) else "", base_url)
            v = _first(paths["title"], node, idx)
            title = _norm_text(v if isinstance(v, str) else _text(v, 1000) if _is_el(v) else "")[:500]
            date_s = date_text = ""
            if "date" in paths:
                v = _first(paths["date"], node, idx)
                if isinstance(v, str):
                    date_s = v
                elif _is_el(v):
                    date_text = _norm_text(_text(v, 200))
                    date_s = v.get("datetime") or v.get("content") or date_text
        except (lxml.etree.XPathError, ValueError) as e:
            ex.error = f"{type(e).__name__}"
            return ex
        if not title:
            ex.empty_titles += 1
            continue
        if not link or site_of(link) != site:
            continue
        key = article_key(link)
        if key in seen:
            continue
        seen.add(key)
        # 記事の要素の文字列から見出しと日付の文字列を除いたものを概要にする(同じ文字列を繰り返さない)
        text = _norm_text(_text(node, ITEM_TEXT_MAX)).replace(title, " ", 1)
        if date_text:
            text = text.replace(date_text, " ", 1)
        text = _norm_text(text)
        ex.items.append(Item(link, title, parse_date(date_s) if date_s else None, text[:SUMMARY_MAX]))
        if len(ex.items) >= MAX_ITEMS:
            break
    return ex


def validate(doc, rule, base_url: str, idx: _Index | None = None) -> tuple[dict | None, Extraction]:
    """ルールを検査して適用し、3 件以上読み取れれば (整えたルール, 結果) を返す。だめならルールは None。

    検査に通らないルールは評価しない。
    """
    try:
        rule = check_rule(rule)
    except RuleError as e:
        return None, Extraction(error=str(e))
    ex = extract(doc, rule, base_url, idx)
    if ex.error or len(ex.items) < MIN_ITEMS:
        return None, ex
    return rule, ex


def page_keys(doc, base_url: str) -> set[str]:
    """ページにある全リンクの記事キー(以前の記事がページに残っているかの判定に使う)。"""
    out = set()
    if doc is None:
        return out
    for a in doc.iter("a"):
        link = _abs_link(a.get("href") or "", base_url)
        if link:
            out.add(article_key(link))
    return out


def continuity_ok(ex: Extraction, relevant: set[str]) -> bool:
    """relevant(以前読み取れた記事のうち、今のページにもあるもの)があれば、そのどれかを読み取れていること。

    ページの記事がすべて入れ替わった(relevant が空)ときは判定できないので通す。
    """
    return not relevant or bool(ex.keys & relevant)


def classify(ex: Extraction, typical: int, relevant: set[str]) -> tuple[str, str]:
    """読み取り結果の状態と理由。

    hard: 壊れている(評価エラー・0 件・見出しが空・MIN_ITEMS 未満) / drop: いつもの 30% 未満に減った /
    continuity: 以前の記事がページに残っているのに 1 件も読めない / ok: 問題なし
    """
    if ex.error:
        return "hard", ex.error
    n = len(ex.items)
    if n == 0:
        return "hard", "記事を 1 件も読み取れません"
    if ex.nodes and ex.empty_titles / ex.nodes > 0.5:
        return "hard", "見出しを読み取れません"
    if n < MIN_ITEMS:
        return "hard", f"読み取れた記事が少なすぎます({n} 件)"
    if typical >= MIN_ITEMS and n < typical * HEALTH_RATIO:
        return "drop", f"読み取れた記事が少なすぎます({n} 件、いつもは {typical} 件)"
    if not continuity_ok(ex, relevant):
        return "continuity", "以前の記事を読み取れません"
    return "ok", ""


# --- ヒューリスティック -------------------------------------------------------------

_BAD = re.compile(r"\bnav|navigation|menu|footer|global-?header|site-?header|breadcrumb|pager|pagination|sidebar|"
                  r"side-bar|widget|ranking|share|\bsns\b|social|banner|cookie|\bads?\b|advert|promo|\btags?\b|"
                  r"related|recommend|popular", re.I)
_GOOD = re.compile(r"main|content|list|news|article|post|entry|archive|topic|blog|item|card|feed|release", re.I)
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9_\-]{1,60}")
_SAFE_CLASS = re.compile(r"[A-Za-z0-9_\- ]{1,80}")
_DATE_HINT = re.compile(r"date|time|day|publish|posted|update", re.I)
_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")


def _sig(el) -> tuple[str, str]:
    return el.tag, " ".join(sorted(set((el.get("class") or "").split())))


def _tag(el) -> str:
    return el.tag if isinstance(el.tag, str) and _TAG_RE.fullmatch(el.tag) else "*"


def _step(el) -> str:
    tag = _tag(el)
    cls = " ".join((el.get("class") or "").split())
    if cls and _SAFE_CLASS.fullmatch(cls):
        return f"{tag}[@class='{cls}']"
    for tok in cls.split():
        if _SAFE_TOKEN.fullmatch(tok):
            return f"{tag}[contains(@class,'{tok}')]"
    return tag


def _rel_path(top, el) -> str:
    """top(含まない)から el(含む)までの相対パス。同じ要素なら "."。"""
    steps = []
    cur = el
    while cur is not None and cur is not top:
        steps.append(_step(cur))
        cur = cur.getparent()
    if cur is None:
        return ""
    return "/".join(reversed(steps)) or "."


def _anchor_title(a) -> tuple[str, str]:
    """リンクの見出しと、リンクから見出しへの相対パス("." はリンクそのもの)。"""
    raw = _text(a, TITLE_MAX * 4)
    text = _norm_text(raw)
    if len(raw) < TITLE_MAX * 4 and TITLE_MIN <= len(text) <= TITLE_MAX:
        return text, "."
    for h in a.iter(*_HEADINGS):
        t = _norm_text(_text(h, TITLE_MAX * 4))
        if TITLE_MIN <= len(t) <= TITLE_MAX:
            return t, ".//" + h.tag
    return "", ""


def _ancestor(el, k: int):
    for _ in range(k):
        el = el.getparent()
        if el is None:
            return None
    return el


def _weight(a) -> float | None:
    """リンクの位置の重み。ナビゲーション・フッター・サイドバー・ランキングなどの中なら None(候補にしない)。"""
    w = 1.0
    chain = list(a.iterancestors())
    # chain[i] より上(根の側)に <article> があるか(後ろから 1 回で求める)
    article_above = [False] * len(chain)
    seen = False
    for i in range(len(chain) - 1, -1, -1):
        article_above[i] = seen
        if chain[i].tag == "article":
            seen = True
    for i, el in enumerate(chain):
        tag = el.tag if isinstance(el.tag, str) else ""
        attrs = f"{el.get('id') or ''} {el.get('class') or ''} {el.get('role') or ''}"
        # 記事カードの中の <header class="entry-header"> などは記事の一部なので除かない
        if tag in ("nav", "footer", "aside") or (tag == "header" and not article_above[i]) or _BAD.search(attrs):
            return None
        if tag in ("main", "article") or _GOOD.search(attrs):
            w *= 1.3
    return min(w, 4.0)


def _item_xpath(doc, containers: list) -> str:
    """containers(同じ構造の要素の集まり)を選ぶ短い XPath を作る(広すぎる //li などは作らない)。"""
    first = containers[0]
    want = set(containers)
    best = ""
    steps: list[str] = []
    cur = first
    for _ in range(8):
        if cur is None or cur.tag in ("body", "html"):
            break
        steps.insert(0, _step(cur))
        el_id = cur.get("id")
        if el_id and _SAFE_TOKEN.fullmatch(el_id) and len(steps) > 1:
            expr = f"//*[@id='{el_id}']/" + "/".join(steps[1:])
        else:
            expr = "//" + "/".join(steps)
        if len(expr) > MAX_XPATH_LEN:
            break
        cur = cur.getparent()
        try:
            path = parse_path(expr, relative=False)
        except RuleError:
            break
        if _too_generic(path):
            continue
        try:
            found = doc.xpath(expr)
        except lxml.etree.XPathError:
            break
        got = set(found) if isinstance(found, list) else set()
        if want <= got:
            best = expr
            if len(got) <= len(want) * 1.5 + 2:
                return expr
    return best


def _indexed_path(top, el) -> str:
    """top(含まない)から el までの相対パス。同じタグの兄弟があれば位置で区別する。"""
    steps = []
    cur = el
    while cur is not None and cur is not top:
        parent = cur.getparent()
        same = [c for c in parent if c.tag == cur.tag] if parent is not None else [cur]
        tag = _tag(cur)
        steps.append(f"{tag}[{same.index(cur) + 1}]" if len(same) > 1 and tag != "*" and same.index(cur) < 999
                     else tag)
        cur = parent
    return "/".join(reversed(steps)) if cur is top else ""


def _date_xpath(container) -> str:
    for _t in container.iter("time"):
        return ".//time"
    for el in container.iter():
        if not isinstance(el.tag, str):
            continue
        for tok in (el.get("class") or "").split():
            if _DATE_HINT.search(tok) and _SAFE_TOKEN.fullmatch(tok):
                return f".//{_tag(el)}[contains(@class,'{tok}')]"
    # 日付だけが書かれた要素(表の 1 列目など)
    for el in container.iter():
        if isinstance(el.tag, str) and el is not container and len(el) == 0 and el.tag != "a":
            t = _norm_text(_text(el, 200))
            if len(t) <= 30 and _JA_DATE.search(t):
                return _indexed_path(container, el)
    # <dl> の <dt> のように、直前の兄弟要素に日付があるもの
    prev = container.getprevious()
    if prev is not None and isinstance(prev.tag, str):
        t = _norm_text(_text(prev, 200))
        if len(t) <= 30 and _JA_DATE.search(t):
            return "preceding-sibling::*[1]"
    return ""


def heuristic_rules(doc, base_url: str, limit: int = 6, idx: _Index | None = None) -> list[dict]:
    """同じ構造の位置に並ぶ同じサイト内のリンクの集まりから、ルールの候補を良さそうな順に作る。"""
    if doc is None:
        return []
    site = site_of(base_url)
    page_key = article_key(base_url)
    idx = idx or _Index(doc)
    groups: dict[tuple, list] = {}
    # 祖先のタグ+class の並び(構造パス)に番号を付けて覚えておく(リンクごとに根までたどり直さない)
    path_ids: dict = {}
    ids: dict = {}

    def path_id(el) -> int:
        stack = []
        cur = el
        while cur is not None and cur not in path_ids:
            stack.append(cur)
            cur = cur.getparent()
        pid = path_ids[cur] if cur is not None else 0
        for e in reversed(stack):
            pid = ids.setdefault((pid, _sig(e)), len(ids) + 1)
            path_ids[e] = pid
        return pid

    anchors = 0
    for a in doc.iter("a"):
        link = _abs_link(a.get("href") or "", base_url)
        if not link or site_of(link) != site or article_key(link) == page_key:
            continue
        anchors += 1
        if anchors > MAX_ANCHORS:
            break
        title, title_rel = _anchor_title(a)
        if not title:
            continue
        groups.setdefault((path_id(a), title_rel), []).append((a, link, title))
    scored = []
    for (_pid, title_rel), members in groups.items():
        uniq, seen = [], set()
        for m in members:
            k = article_key(m[1])
            if k not in seen:
                seen.add(k)
                uniq.append(m)
        if len(uniq) < MIN_ITEMS:
            continue
        weight = _weight(uniq[0][0])
        if weight is None:
            continue
        avg_len = sum(min(len(t), 80) for _, _, t in uniq) / len(uniq)
        score = len(uniq) * avg_len * weight
        scored.append((score, title_rel, uniq))
    scored.sort(key=lambda s: -s[0])
    rules = []
    for _, title_rel, uniq in scored[:limit]:
        anchors_ = [m[0] for m in uniq]
        level = 0
        for k in range(1, 12):
            ancs = [_ancestor(a, k) for a in anchors_]
            if any(x is None or x.tag in ("body", "html") for x in ancs) or len(set(ancs)) != len(ancs):
                break
            level = k
        containers = [_ancestor(a, level) for a in anchors_]
        item = _item_xpath(doc, containers)
        if not item:
            continue
        a_rel = _rel_path(containers[0], anchors_[0])
        if not a_rel:
            continue
        link = "@href" if a_rel == "." else a_rel + "/@href"
        if title_rel == ".":
            title = a_rel
        else:
            title = title_rel if a_rel == "." else a_rel + title_rel[1:]
        rule = {"item": item, "link": link, "title": title}
        date = _date_xpath(containers[0])
        if date:
            try:
                dpath = parse_path(date, relative=True)
                ok = 0
                for c in containers:
                    v = _first(dpath, c, idx)
                    s = v if isinstance(v, str) else (v.get("datetime") or v.get("content") or _text(v, 200)) \
                        if _is_el(v) else ""
                    if parse_date(s) is not None:
                        ok += 1
                if ok * 2 >= len(containers):
                    rule["date"] = date
            except (RuleError, lxml.etree.XPathError):
                pass
        if rule not in rules:
            rules.append(rule)
    return rules


# --- AI に渡すページの骨格 ---------------------------------------------------------------

_UNSAFE_NAME = re.compile(r"[^\w-]")


def _clean_name(s: str, n: int) -> str:
    """id / class を [\\w-] だけにする(骨格の行の形を壊したり、指示を紛れ込ませたりできないように)。"""
    return _UNSAFE_NAME.sub("", s or "")[:n]


def _label(el) -> str:
    s = _tag(el)
    el_id = _clean_name(el.get("id") or "", 40)
    if el_id:
        s += "#" + el_id
    for c in (el.get("class") or "").split()[:4]:
        c = _clean_name(c, 40)
        if c:
            s += "." + c
    return s


def _safe(s: str, n: int) -> str:
    s = _norm_text(s)
    if len(s) > n:
        s = s[:n] + "…"
    return s.replace("<", "＜").replace(">", "＞").replace('"', "＂")


def dom_outline(doc, max_chars: int = OUTLINE_MAX_CHARS) -> str:
    """AI に渡すページの骨格(タグ・id・class と短い文字列)。同じ形の兄弟が続く部分は省く。"""
    if doc is None:
        return ""
    body = doc.find("body")
    root = body if body is not None else doc
    lines: list[str] = []
    total = 0

    def add(line: str) -> bool:
        nonlocal total
        if total + len(line) + 1 > max_chars:
            return False
        lines.append(line)
        total += len(line) + 1
        return True

    def walk(el, depth: int) -> bool:
        kids = [c for c in el if isinstance(c.tag, str)]
        line = "  " * min(depth, 30) + _label(el)
        if el.tag == "a" and el.get("href"):
            line += f' href="{_safe(el.get("href")[:500], 120)}"'
        if el.get("datetime"):
            line += f' datetime="{_safe(el.get("datetime")[:100], 40)}"'
        text = _norm_text(_text(el, 400)) if not kids else _norm_text((el.text or "")[:400])
        if text:
            line += ": " + _safe(text, 80 if not kids else 40)
        if not add(line):
            return False
        run_sig, run = None, 0
        for i, c in enumerate(kids):
            sig = _sig(c)
            run = run + 1 if sig == run_sig else 1
            run_sig = sig
            if run == 4:
                rest = 0
                for d in kids[i:]:
                    if _sig(d) != sig:
                        break
                    rest += 1
                if not add("  " * min(depth + 1, 30) + f"…(同じ形の要素があと {rest} 個)"):
                    return False
            if run >= 4:
                continue
            if not walk(c, depth + 1):
                return False
        return True

    walk(root, 0)
    return "\n".join(lines)


# --- まとめて解析(別プロセスで実行する) -------------------------------------------------

@dataclass
class Analysis:
    error: str = ""
    title: str = ""
    base: str = ""
    results: list = field(default_factory=list)      # 渡したルールごとの (整えたルール | None, Extraction)
    candidates: list = field(default_factory=list)   # 検証に通ったヒューリスティックの (ルール, Extraction)
    outline: str = ""
    relevant: list = field(default_factory=list)     # known のうち、今のページにリンクがあるもの


def analyze(body: bytes, content_type: str, url: str, rules=(), heuristics: bool = False, outline: bool = False,
            known=(), limit: int = 6) -> Analysis:
    """ページを解析し、渡したルールの結果・ヒューリスティックの候補・骨格をまとめて返す。"""
    an = Analysis()
    try:
        doc, base = parse_page(body, content_type, url)
    except PageError as e:
        an.error = str(e)
        return an
    if doc is None:
        an.error = "ページを解析できません"
        return an
    idx = _Index(doc)
    an.title, an.base = page_title(doc), base
    known = set(known)
    if known:
        an.relevant = sorted(known & page_keys(doc, base))
    for r in rules:
        try:
            canon = check_rule(r)
        except RuleError as e:
            an.results.append((None, Extraction(error=str(e))))
            continue
        an.results.append((canon, extract(doc, canon, base, idx)))
    if heuristics:
        for cand in heuristic_rules(doc, base, limit, idx):
            rule, ex = validate(doc, cand, base, idx)
            if rule is not None and all(rule != r for r, _ in an.candidates):
                an.candidates.append((rule, ex))
    if outline:
        an.outline = dom_outline(doc)
    return an


# --- 別プロセスでの評価 -------------------------------------------------------------------
#
# 子プロセス(serve)は標準入力から要求を読み、標準出力に結果を書く。要求・結果とも 4 バイトの長さ + pickle。
# 親(run)は時間の上限(EVAL_TIMEOUT)までに結果が来なければ子を SIGKILL で止め、次の要求のときに起動し直す。
# 子には API キーなどを含まない最小限の環境変数だけを渡し、使えるメモリにも上限を設ける。

EVAL_TIMEOUT = 20.0       # 1 回の評価の上限(秒)
QUEUE_TIMEOUT = 60.0      # 空いている子プロセスを待つ上限(秒)
STARTUP_GRACE = 15.0      # 起動した直後の 1 回目に足す時間(Python・lxml の読み込み)
WORKERS = 2
WORKER_MEMORY = 1024 * 1024 * 1024
_MAX_FRAME = 64 * 1024 * 1024
_BOOT = "import sys; sys.path.insert(0, sys.argv[1]); from newsreader.pagerule import serve; serve()"


class EvalTimeout(Exception):
    pass


class PoolBusy(EvalTimeout):
    """空いている子プロセスを QUEUE_TIMEOUT 待っても得られなかった(ページのせいではない)。"""


class WorkerError(Exception):
    pass


_DISPATCH = {"analyze": analyze}


def _read_n(stream, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return b""
        buf += chunk
    return buf


def _encode_value(obj):
    if isinstance(obj, bytes):
        return {"__t": "bytes", "v": base64.b64encode(obj).decode("ascii")}
    if isinstance(obj, datetime):
        return {"__t": "dt", "v": obj.isoformat()}
    if isinstance(obj, Item):
        return {"__t": "Item", "link": obj.link, "title": obj.title,
                "date": _encode_value(obj.date), "text": obj.text}
    if isinstance(obj, Extraction):
        return {"__t": "Extraction", "items": [_encode_value(i) for i in obj.items],
                "nodes": obj.nodes, "empty_titles": obj.empty_titles, "error": obj.error}
    if isinstance(obj, Analysis):
        return {"__t": "Analysis", "error": obj.error, "title": obj.title, "base": obj.base,
                "results": [[r, _encode_value(ex)] for r, ex in obj.results],
                "candidates": [[r, _encode_value(ex)] for r, ex in obj.candidates],
                "outline": obj.outline, "relevant": list(obj.relevant)}
    if isinstance(obj, (set, frozenset, tuple)):
        return [_encode_value(x) for x in obj]
    if isinstance(obj, list):
        return [_encode_value(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _encode_value(v) for k, v in obj.items()}
    return obj


def _decode_value(obj):
    if isinstance(obj, list):
        return [_decode_value(x) for x in obj]
    if isinstance(obj, dict):
        t = obj.get("__t")
        if t == "bytes":
            return base64.b64decode(obj["v"].encode("ascii"))
        if t == "dt":
            return datetime.fromisoformat(obj["v"])
        if t == "Item":
            return Item(obj["link"], obj["title"], _decode_value(obj["date"]), obj["text"])
        if t == "Extraction":
            return Extraction([_decode_value(i) for i in obj["items"]],
                              obj["nodes"], obj["empty_titles"], obj["error"])
        if t == "Analysis":
            return Analysis(
                error=obj["error"], title=obj["title"], base=obj["base"],
                results=[(r, _decode_value(ex)) for r, ex in obj["results"]],
                candidates=[(r, _decode_value(ex)) for r, ex in obj["candidates"]],
                outline=obj["outline"], relevant=list(obj["relevant"]),
            )
        return {k: _decode_value(v) for k, v in obj.items()}
    return obj


def serve() -> None:  # pragma: no cover - 子プロセスで動く(試験は run() 経由)
    """子プロセスの本体。標準入力が閉じたら終わる。"""
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (WORKER_MEMORY, WORKER_MEMORY))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, ValueError, OSError):
        pass
    try:
        os.nice(5)
    except OSError:
        pass
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr  # 誤って print したものが結果に混ざらないように
    while True:
        hdr = _read_n(stdin, 4)
        if not hdr:
            return
        size = struct.unpack(">I", hdr)[0]
        if size > _MAX_FRAME:
            return
        data = _read_n(stdin, size)
        if not data:
            return
        try:
            req = _decode_value(json.loads(data.decode("utf-8")))
            name, args, kwargs = req["name"], req["args"], req["kwargs"]
            if name not in _DISPATCH:
                raise WorkerError(f"unknown: {name}")
            res = {"ok": True, "value": _encode_value(_DISPATCH[name](*args, **kwargs))}
        except MemoryError:
            res = {"ok": False, "value": "MemoryError"}
        except Exception as e:
            res = {"ok": False, "value": f"{type(e).__name__}: {e}"[:300]}
        out = json.dumps(res, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        stdout.write(struct.pack(">I", len(out)) + out)
        stdout.flush()


def _write_all(fd: int, data: bytes, deadline: float) -> None:
    view = memoryview(data)
    while view:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise EvalTimeout("timeout")
        _, w, _ = select.select([], [fd], [], rem)
        if not w:
            continue
        try:
            n = os.write(fd, view)
        except BlockingIOError:
            continue
        view = view[n:]


def _read_exact(fd: int, n: int, deadline: float) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise EvalTimeout("timeout")
        r, _, _ = select.select([fd], [], [], rem)
        if not r:
            continue
        try:
            chunk = os.read(fd, min(n - len(buf), 1 << 20))
        except BlockingIOError:
            continue
        if not chunk:
            raise WorkerError("評価用のプロセスが終了しました")
        buf += chunk
    return bytes(buf)


class _Worker:
    def __init__(self):
        self.proc: subprocess.Popen | None = None

    def _ensure(self) -> bool:
        if self.proc is not None and self.proc.poll() is None:
            return False
        self.close()
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
        try:
            self.proc = subprocess.Popen([sys.executable, "-I", "-B", "-c", _BOOT, root], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, env=env, close_fds=True)
        except OSError as e:
            raise WorkerError(f"評価用のプロセスを起動できません: {type(e).__name__}") from None
        os.set_blocking(self.proc.stdin.fileno(), False)
        os.set_blocking(self.proc.stdout.fileno(), False)
        return True

    def call(self, payload: bytes, timeout: float) -> bytes:
        started = self._ensure()
        deadline = time.monotonic() + timeout + (STARTUP_GRACE if started else 0.0)
        try:
            _write_all(self.proc.stdin.fileno(), struct.pack(">I", len(payload)) + payload, deadline)
            n = struct.unpack(">I", _read_exact(self.proc.stdout.fileno(), 4, deadline))[0]
            if n > _MAX_FRAME:
                raise WorkerError("評価の結果が大きすぎます")
            return _read_exact(self.proc.stdout.fileno(), n, deadline)
        except OSError as e:
            # 子が終了していた(BrokenPipeError)・パイプの異常: 呼び出し元には WorkerError として返す
            self.close()
            raise WorkerError(f"評価用のプロセスと通信できません: {type(e).__name__}") from None
        except BaseException:
            # 時間切れ・異常終了: 途中の状態を残さないよう、プロセスごと止める
            self.close()
            raise

    def reap(self) -> bool:
        """待機中に終了していた子を回収する(ゾンビを残さない)。回収したら True。使用中の Worker には呼ばない。"""
        proc = self.proc
        if proc is None or proc.poll() is None:
            return False
        self.close()
        return True

    def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        for f in (proc.stdin, proc.stdout):
            try:
                if f is not None:
                    f.close()
            except OSError:
                pass


_pool: queue.LifoQueue | None = None
_pool_workers: list[_Worker] = []
_pool_lock = threading.Lock()


def _get_pool() -> queue.LifoQueue:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = queue.LifoQueue()
            for _ in range(max(1, WORKERS)):
                w = _Worker()
                _pool_workers.append(w)
                _pool.put(w)
        return _pool


def reap_idle() -> int:
    """待機中(プールにある)の子プロセスのうち、終了していたものを回収する。回収した数を返す。

    使用中の Worker には触らない(プールから取り出せたものだけを調べ、すぐに戻す)。"""
    pool = _pool
    if pool is None:
        return 0
    idle: list[_Worker] = []
    try:
        while True:
            idle.append(pool.get_nowait())
    except queue.Empty:
        pass
    n = 0
    try:
        for w in idle:
            n += w.reap()
    finally:
        for w in idle:
            pool.put(w)
    return n


def run(name: str, *args, timeout: float | None = None, **kwargs):
    """別プロセスで name(analyze)を実行して結果を返す。時間切れは EvalTimeout(空きが無いときは PoolBusy)、
    失敗は WorkerError。

    呼び出し側のスレッドは最長で QUEUE_TIMEOUT + timeout(+ 起動直後は STARTUP_GRACE)しか待たない。
    """
    if name not in _DISPATCH:
        raise WorkerError(f"unknown: {name}")
    timeout = EVAL_TIMEOUT if timeout is None else timeout
    pool = _get_pool()
    try:
        w = pool.get(timeout=QUEUE_TIMEOUT)
    except queue.Empty:
        raise PoolBusy("busy") from None
    try:
        payload = json.dumps(
            {"name": name, "args": _encode_value(list(args)), "kwargs": _encode_value(kwargs)},
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        data = w.call(payload, timeout)
    finally:
        pool.put(w)
    try:
        res = json.loads(data.decode("utf-8"))
        ok = bool(res["ok"])
        value = _decode_value(res["value"])
    except Exception as e:
        raise WorkerError(f"評価の結果を読めません: {type(e).__name__}") from None
    if not ok:
        raise WorkerError(str(value))
    return value


@atexit.register
def shutdown() -> None:
    for w in list(_pool_workers):
        w.close()
