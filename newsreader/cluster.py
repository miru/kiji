"""同じニュースのまとめ(別々のサイトが同じ話題を報じた記事を、一覧で 1 件にまとめる)。

- 判定(記事の取得後、新着だけ): 見出しの似ている度合いで「同じ話題」かを決め、articles.cluster_id に
  まとまりの ID(まとまりで最初に判定された記事の id)を保存する。cluster_id は全員共通の値なので、
  ここでは見出しだけで決める。同じ URL の記事(フィードによって内容が違い、行が分かれたもの)は、
  ここではまとめず、表示のときに利用者ごとにまとめる(URL でまとまりをつなぐと、ほかの利用者のフィードが
  URL を名乗るだけで、別々の話題を 1 つのまとまりにしたり、見えない記事の見出しを探ったりできる)。
  - 日本語: 漢字の続きから文字の 2-gram を作り、カタカナ語は 1 語として数える(ひらがなは助詞や送り仮名が
    多いので使わない)。
  - 英語など: 単語(小文字にし、複数形の s を落とす)。the・of などのありふれた語は使わない。
  - 数字と固有名詞らしい語(英数字の語、カタカナ語)を「手がかり語」として別に数え、一致を重視する。
  - 日付の「1月」「2日」は、ほかの数字と区別して月・日として比べる(「1月2日」と「1月1日」は別の日付。
    「3日」と製品名の「3」が偶然一致しても手がかりにしない)。「3日間」のような期間はただの数字。
  - 両方の見出しに、相手に無い数字があるときは別の話題とみなす(「iPhone 17」と「iPhone 18」など)。
  - 外国語の記事は、原題どうし・日本語訳(title_ja)どうしの両方で比べる。
  - 公開時刻が WINDOW_HOURS 以内の記事どうしだけを比べる。同じフィードの記事はまとめない。
  誤ってまとめるより、まとめ損ねるほうがよいので、しきい値は保守的にしている。
- 表示(一覧): 利用者の購読フィードの記事のうち、同じページに同じ cluster_id の記事が 2 件以上あれば
  1 件にまとめる(group_rows / group_page)。脆弱性の記事(vuln = 1)はまとめない(「脆弱性まとめ」がある)。
  同じ URL の記事(複数のフィードが配信した同じ記事)は、cluster_id や脆弱性の記事かどうか、「同じニュースを
  まとめる」の設定に関係なく 1 件にまとめる(by_story=False でもまとめる)。
"""
from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .db import Database
from .urls import article_key

log = logging.getLogger(__name__)

# 判定ルールの版。ルールを変えたら上げると、直近の記事を判定し直す。
VERSION = 2
WINDOW_HOURS = 48          # この時間以内に公開された記事どうしだけを比べる
LOOKBACK_HOURS = 72        # これより前に公開された記事は、新着でも判定しない
MAX_NEW = 500              # 1 回に判定する新着記事の上限(残りは次回)
MAX_POOL = 3000            # 比べる相手(直近の判定済み記事)の上限
MAX_SIZE = 12              # 1 つのまとまりに入れる記事の上限(連鎖で話題がずれるのを防ぐ)
MIN_TOKENS = 3             # 語がこれより少ない見出しは比べない(「速報」など)
LONG_TOKENS = 6            # 手がかり語の一致なしでまとめるのは、語がこれ以上ある見出しどうしだけ
CLUE_WEIGHT = 2            # 手がかり語の重み
MAX_POSTING = 500          # これより多くの記事が含む語は、候補を集めるのに使わない(ありふれた語で総当たりに近くなるのを防ぐ)

# まとめる条件: 語の(手がかり語を重く数えた)Jaccard 係数が SAME_JACCARD 以上、または
# CLUE_JACCARD 以上で手がかり語が CLUE_MIN 個以上一致(うち 1 個以上は数字以外)
SAME_JACCARD = 0.5
CLUE_JACCARD = 0.3
CLUE_MIN = 2

_KANJI = r"\u3400-\u4dbf\u4e00-\u9fff々〆ヶ"
_KATA = r"\u30a1-\u30fa\u30fc"
# 日付の月・日(「3日間」「3日ぶり」「3日連続」などの期間は除く)。「12/28」は「12月28日」と同じに扱う
_DATE_RE = re.compile(r"(?<![\d.,])(\d{1,2})(月|日(?![間ぶ連目]))")
_SLASH_DATE_RE = re.compile(r"(?<![\d/.])(1[0-2]|0?[1-9])/(3[01]|[12]\d|0?[1-9])(?![\d/.])")
_TOKEN_RE = re.compile(rf"[{_KANJI}]+|[{_KATA}]+|[A-Za-z0-9]+(?:[.,][0-9]+)*")
_JA_RE = re.compile(rf"[{_KANJI}{_KATA}\u3041-\u3096]")
# 見出しの先頭・途中の【速報】[PR] などの飾り
_TAG_RE = re.compile(r"【[^】]{0,20}】|^\s*\[[^\]]{0,20}\]")
# 末尾のサイト名(「見出し - サイト名」「見出し | サイト名」)
_SUFFIX_RE = re.compile(r"\s+[|\-–—]\s+|\s*\|\s*")

_EN_STOP = frozenset("""
a an the of to in on for and or with by at from as is are was were be been it its this that these those new how why
what when who which says said say will would after over about into up out more than you your we our he she they his
her their has have had not no but can could may might just now get gets here there all also amid vs via per
""".split())
# 日本語の見出しでありふれた語(漢字の 2-gram・カタカナ語)
_JA_STOP = frozenset("発表 公開 開始 提供 速報 動画 写真 解説 独自 記事 ニュース".split())


@dataclass
class Feature:
    tokens: frozenset
    clues: frozenset        # 手がかり語(数字・固有名詞らしい語)
    numbers: frozenset


@dataclass
class _Item:
    id: int
    published: datetime
    feats: list
    feeds: set = field(default_factory=set)
    key: int | None = None   # まとまりの ID(cluster_id)


def clean_title(title: str | None) -> str:
    t = unicodedata.normalize("NFKC", title or "").strip()
    t = _TAG_RE.sub(" ", t)
    # 末尾の短い区切り(サイト名など)を外す。残りが短くなりすぎるときは外さない
    parts = _SUFFIX_RE.split(t)
    if len(parts) > 1 and len(parts[-1]) <= 30:
        rest = t[: t.rfind(parts[-1])].rstrip(" |-–—")
        if len(rest) >= 12:
            t = rest
    return t.strip()


def _stem(word: str) -> str:
    w = word.lower()
    if w.endswith("'s"):
        w = w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        w = w[:-1]
    return w


def features(title: str | None) -> Feature:
    """見出しから、比べるための語の集合を作る。"""
    t = clean_title(title)
    japanese = bool(_JA_RE.search(t))
    # 全部大文字の見出しでは、大文字かどうかを固有名詞の手がかりにしない
    shouting = t.upper() == t
    tokens: set[str] = set()
    clues: set[str] = set()
    numbers: set[str] = set()

    def date(m: re.Match) -> str:
        n = f"#{int(m.group(1))}{m.group(2)}"
        tokens.add(n)
        clues.add(n)
        numbers.add(n)
        return " "
    t = _DATE_RE.sub(date, _SLASH_DATE_RE.sub(r"\1月\2日", t))
    for m in _TOKEN_RE.finditer(t):
        w = m.group(0)
        c = w[0]
        if c.isdigit():
            n = "#" + w.replace(",", "").lstrip("0") if w.strip("0") else "#0"
            tokens.add(n)
            clues.add(n)
            numbers.add(n)
        elif c.isascii():
            s = _stem(w)
            if len(s) < 2 or s in _EN_STOP:
                continue
            tokens.add(s)
            mixed = any(ch.isupper() for ch in w[1:]) or any(ch.isdigit() for ch in w)
            # 日本語の見出しの中の英字の語は、ほとんどが製品名・社名などの固有名詞
            if japanese or (mixed and not shouting):
                clues.add(s)
        elif "\u30a1" <= c <= "\u30fc":
            # カタカナ語は 1 語として数える。3 文字以上なら固有名詞・製品名の手がかりにする
            if len(w) < 2 or w in _JA_STOP:
                continue
            tokens.add("k:" + w)
            if len(w.strip("ー")) >= 3:
                clues.add("k:" + w)
        else:
            # 漢字の続きは文字の 2-gram(1 文字だけのときはその字)
            if len(w) == 1:
                tokens.add(w)
                continue
            for i in range(len(w) - 1):
                g = w[i:i + 2]
                if g not in _JA_STOP:
                    tokens.add(g)
    return Feature(frozenset(tokens), frozenset(clues), frozenset(numbers))


def score(a: Feature, b: Feature) -> float:
    """2 つの見出しが同じ話題なら似ている度合い(0〜1)を、そうでなければ 0 を返す。"""
    if len(a.tokens) < MIN_TOKENS or len(b.tokens) < MIN_TOKENS:
        return 0.0
    # 両方に相手に無い数字がある(「17」と「18」、「120 兆円」と「115 兆円」など)なら別の話題
    if (a.numbers - b.numbers) and (b.numbers - a.numbers):
        return 0.0
    common = a.tokens & b.tokens
    if not common:
        return 0.0
    # 手がかり語は 2 倍に数える Jaccard 係数(固有名詞や数字が食い違うと下がる)
    clues = a.clues | b.clues
    w = lambda toks: sum(CLUE_WEIGHT if t in clues else 1 for t in toks)
    j = w(common) / w(a.tokens | b.tokens)
    # 語の一致だけでまとめるのは、ある程度長い見出しどうしのときだけ(短い見出しは地名などの違いが効きにくい)
    if j >= SAME_JACCARD and min(len(a.tokens), len(b.tokens)) >= LONG_TOKENS:
        return j
    shared = a.clues & b.clues
    if j >= CLUE_JACCARD and len(shared) >= CLUE_MIN and (shared - a.numbers):
        return j
    return 0.0


def article_features(title: str | None, title_ja: str | None = None, lang: str | None = None) -> list[Feature]:
    feats = [features(title)]
    if title_ja and lang == "foreign":
        feats.append(features(title_ja))
    return feats


def same_story(a: list[Feature], b: list[Feature]) -> float:
    """原題・日本語訳の組み合わせのうち、最も似ているものの度合い(同じ話題でなければ 0)。"""
    return max((score(x, y) for x in a for y in b), default=0.0)


def similar_titles(t1: str, t2: str) -> bool:
    """見出し 2 つが同じ話題かどうか(試験・調整用)。"""
    return score(features(t1), features(t2)) > 0


def _parse(ts: str) -> datetime:
    try:
        d = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def assign(db: Database, now: datetime | None = None) -> int:
    """まだ判定していない新着記事を、直近の記事と比べて cluster_id を付ける。判定した件数を返す。"""
    from . import vuln

    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=LOOKBACK_HOURS)).replace(microsecond=0).isoformat()
    # 脆弱性の判定が済んでいないと除外できないので、先に済ませる(済んでいれば何もしない)
    vuln.ensure_classified(db, since)
    targets = db.query(
        """SELECT id, title, title_ja, lang, published_at, is_ad, vuln, owner_id FROM articles
           WHERE (cluster_ver IS NULL OR cluster_ver < ?) AND published_at >= ?
           ORDER BY id LIMIT ?""",
        (VERSION, since, MAX_NEW),
    )
    if not targets:
        return 0
    oldest = min(_parse(t["published_at"]) for t in targets) - timedelta(hours=WINDOW_HOURS)
    oldest_iso = oldest.replace(microsecond=0).isoformat()
    pool_rows = db.query(
        """SELECT id, title, title_ja, lang, published_at, cluster_id FROM articles
           WHERE cluster_ver = ? AND is_ad = 0 AND COALESCE(vuln, 0) = 0 AND owner_id IS NULL AND published_at >= ?
           ORDER BY published_at DESC LIMIT ?""",
        (VERSION, oldest_iso, MAX_POOL),
    )
    feeds_of: dict[int, set[int]] = {}
    for r in db.query("""SELECT af.article_id, af.feed_id FROM article_feeds af
                         JOIN articles a ON a.id = af.article_id WHERE a.published_at >= ?""", (oldest_iso,)):
        feeds_of.setdefault(r[0], set()).add(r[1])

    items: dict[int, _Item] = {}
    index: dict[str, set[int]] = {}       # 語 → その語を含む記事
    members: dict[int, list[int]] = {}    # まとまりの ID → 記事

    def add(it: _Item) -> None:
        items[it.id] = it
        for f in it.feats:
            for tok in f.tokens:
                index.setdefault(tok, set()).add(it.id)
        if it.key is not None:
            members.setdefault(it.key, []).append(it.id)

    for r in pool_rows:
        add(_Item(r["id"], _parse(r["published_at"]), article_features(r["title"], r["title_ja"], r["lang"]),
                  feeds_of.get(r["id"], set()), r["cluster_id"]))

    window = timedelta(hours=WINDOW_HOURS)
    updates: list[tuple[int | None, int, int]] = []   # (cluster_id, VERSION, id)
    roots: set[int] = set()                           # 新しくまとまりの代表になった記事
    for t in targets:
        # URL を指定して入れた記事(owner_id あり、later_add.py)は、その利用者だけの記事なのでまとめない
        # (全員共通の cluster_id を、利用者が見出しを選べる記事で作ったりつないだりできないように)
        if t["is_ad"] or t["vuln"] == 1 or t["owner_id"] is not None:
            updates.append((None, VERSION, t["id"]))
            continue
        it = _Item(t["id"], _parse(t["published_at"]), article_features(t["title"], t["title_ja"], t["lang"]),
                   feeds_of.get(t["id"], set()))
        # 語を 2 つ以上共有する記事だけを候補にする(総当たりしない)。多くの記事が含む語は数えない
        counts: dict[int, int] = {}
        for tok in set().union(*(f.tokens for f in it.feats)):
            posting = index.get(tok, ())
            if len(posting) > MAX_POSTING:
                continue
            for cid in posting:
                counts[cid] = counts.get(cid, 0) + 1
        best, best_score = None, 0.0
        for cid, n in counts.items():
            if n < 2:
                continue
            c = items[cid]
            if abs(c.published - it.published) > window:
                continue
            group = members.get(c.key, [c.id]) if c.key is not None else [c.id]
            # 同じフィードの記事どうし(続報・連載など)はまとめない
            if len(group) >= MAX_SIZE or any(it.feeds & items[g].feeds for g in group if g in items):
                continue
            s = same_story(it.feats, c.feats)
            if s > best_score or (s == best_score and s > 0 and best is not None and c.id < best.id):
                best, best_score = c, s
        if best is not None:
            if best.key is None:
                best.key = best.id
                members[best.id] = [best.id]
                roots.add(best.id)
            it.key = best.key
        updates.append((it.key, VERSION, it.id))
        add(it)
    with db.connect() as conn:
        conn.executemany("UPDATE articles SET cluster_id = ?, cluster_ver = ? WHERE id = ?", updates)
        conn.executemany("UPDATE articles SET cluster_id = ? WHERE id = ? AND cluster_id IS NULL",
                         [(rid, rid) for rid in roots])
    return len(targets)


# --- 一覧での表示 --------------------------------------------------------------

def _col(row, name: str):
    return row[name] if name in row.keys() else None


def shared_cluster_ids(rows: list) -> list[int]:
    """行のうち 2 件以上が持つ cluster_id(同じ話題かどうかを確かめる必要があるもの。脆弱性の記事は数えない)。"""
    count: dict[int, int] = {}
    for r in rows:
        cid = _col(r, "cluster_id")
        if cid is not None and _col(r, "vuln") != 1:
            count[cid] = count.get(cid, 0) + 1
    return sorted(c for c, n in count.items() if n > 1)


def visible_members(db: Database, user_id: int, cluster_ids: list[int]) -> list:
    """その利用者に見える記事(購読しているフィードの記事)のうち、指定したまとまりに入っているもの。

    story_keys() の extra に渡す(一覧に出ていない記事 — 既読の記事など — を間に挟んだつながりも確かめるため)。
    """
    out: list = []
    for i in range(0, len(cluster_ids), 500):
        chunk = cluster_ids[i:i + 500]
        out += db.query(
            f"""SELECT DISTINCT a.id, a.title, a.title_ja, a.lang, a.cluster_id, a.vuln
                FROM articles a
                JOIN article_feeds af ON af.article_id = a.id
                JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
                WHERE a.cluster_id IN ({",".join("?" * len(chunk))})""", (user_id, *chunk))
    return out


def story_keys(rows: list, extra: list | tuple = ()) -> dict[int, object]:
    """行(id・cluster_id・title を持つ。title_ja・lang・vuln はあれば使う)→ 同じ話題のキー({記事の id: キー})。

    cluster_id は全員の記事から決めた全員共通の値なので、そのままでは使わない。同じ cluster_id で、かつ
    その利用者に見える記事どうしで見出しが似ているときだけ、同じ話題とする(A と B、B と C が似ていれば
    3 件とも同じ)。見えない記事だけを間に挟んでつながっている行は、別の話題のままにする(見えない記事の
    見出しを、自分の記事がまとまるかどうかで探れないようにするため)。
    extra は、rows に無いが利用者に見える記事(visible_members())。つながりを確かめるのに使い、結果には含めない。
    脆弱性の記事(vuln = 1)と cluster_id の無い記事は、1 件ずつ別のキーになる。
    """
    keys: dict[int, object] = {r["id"]: ("a", r["id"]) for r in rows}
    by_cluster: dict[int, list] = {}
    for r in rows:
        cid = _col(r, "cluster_id")
        if cid is not None and _col(r, "vuln") != 1:
            by_cluster.setdefault(cid, []).append(r)
    for r in extra:
        cid = _col(r, "cluster_id")
        if cid in by_cluster and r["id"] not in keys and _col(r, "vuln") != 1:
            by_cluster[cid].append(r)
    for members in by_cluster.values():
        if sum(1 for m in members if m["id"] in keys) < 2:
            continue
        feats = [article_features(_col(m, "title"), _col(m, "title_ja"), _col(m, "lang")) for m in members]
        root = list(range(len(members)))

        def find(i: int) -> int:
            while root[i] != i:
                root[i] = root[root[i]]
                i = root[i]
            return i

        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                if find(i) != find(j) and same_story(feats[i], feats[j]) > 0:
                    root[find(j)] = find(i)
        lowest: dict[int, int] = {}
        for i, m in enumerate(members):
            lowest[find(i)] = min(lowest.get(find(i), m["id"]), m["id"])
        for i, m in enumerate(members):
            if m["id"] in keys:
                keys[m["id"]] = ("s", lowest[find(i)])
    return keys


def _keys(rows: list, by_story: bool = True, extra: list | tuple = ()) -> dict[int, object]:
    """一覧の行 → まとめるときのキー({記事の id: キー})。同じキーの行を 1 件にまとめる。

    - 同じ話題(by_story のときだけ): story_keys() が同じ記事(同じ cluster_id で、この一覧の行どうしで
      見出しが似ているもの)。脆弱性の記事(vuln = 1)は除く。
    - 同じ URL: フィードの記事(feed_id がある行)で、URL(article_key)が同じ記事。記事の行はフィードごとに
      分かれていることがある(内容が違うとき)ので、複数のフィードが配信した同じ記事がこれに当たる。常にまとめる。
    どちらかでつながる行は同じキーにする(A と B が同じ URL、B と C が同じ話題なら 3 件とも同じ)。
    """
    parent: dict[object, object] = {}

    def find(x: object) -> object:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: object, b: object) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    stories = story_keys(rows, extra) if by_story else {}
    for r in rows:
        cols = r.keys()
        node = ("a", r["id"])
        find(node)
        story = stories.get(r["id"])
        if story is not None and story[0] == "s":
            union(story, node)
        url = r["url"] if "url" in cols else None
        if url and "feed_id" in cols and r["feed_id"] is not None:
            union(("u", article_key(url)), node)
    return {r["id"]: find(("a", r["id"])) for r in rows}


def _rep_order(row) -> tuple:
    """代表を選ぶ順(早いものが代表)。

    行に取得した時刻(fetched_at)があれば、公開日時と取得した時刻の遅いほうで比べる。フィードは公開日時を
    自由に名乗れるので、公開日時だけで比べると、古い日時を名乗った記事(後から配信した記事)が代表になれるため。
    取得した時刻の無い行(一覧の行など)は、これまでどおり公開日時で比べる。
    """
    pub = _ts(row["published_at"])
    fetched = _ts(_col(row, "fetched_at"))
    first = max(pub, fetched) if pub is not None and fetched is not None else (pub if pub is not None else fetched)
    return (first if first is not None else float("inf"), pub if pub is not None else float("inf"), row["id"])


def _ts(iso) -> float | None:
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def group_rows(rows: list, by_story: bool = True, keys: dict[int, object] | None = None,
               extra: list | tuple = ()) -> tuple[list, dict[int, list]]:
    """一覧の行を同じ話題(by_story のとき)・同じ URL ごとにまとめ、(代表の行の一覧, {代表の id: ほかの行}) を返す。

    まとまりは、その中で一覧の並び順で最初に来る記事の位置に置く。代表は最も早く公開された記事
    (最初に報じた記事。取得した時刻があれば、公開日時と取得した時刻の遅いほうで比べる。_rep_order)。
    ほかの記事も同じ順。
    """
    if keys is None:
        keys = _keys(rows, by_story, extra)
    groups: dict[object, list] = {}
    for r in rows:
        groups.setdefault(keys[r["id"]], []).append(r)
    out, others = [], {}
    for members in groups.values():
        members = sorted(members, key=_rep_order)
        rep = members[0]
        out.append(rep)
        if len(members) > 1:
            others[rep["id"]] = members[1:]
    return out, others


def group_page(picks: list, items: list, by_story: bool = True,
               extra: list | tuple = ()) -> tuple[list, list, dict[int, list]]:
    """トップページの「おすすめ」と一覧をまとめる。

    おすすめに入った話題と同じ話題の記事が一覧にもあれば、一覧からは外しておすすめの「ほか N 件」に入れる。
    by_story=False なら、同じ URL の記事だけをまとめる(「同じニュースをまとめる」を使わない利用者)。
    """
    keys = _keys([*picks, *items], by_story, extra)
    picks, clusters = group_rows(picks, keys=keys)
    pick_keys = {}
    for p in picks:
        pick_keys[keys[p["id"]]] = p["id"]
    rest = []
    for r in items:
        k = keys[r["id"]]
        if k in pick_keys:
            rep_id = pick_keys[k]
            clusters.setdefault(rep_id, []).append(r)
            clusters[rep_id].sort(key=_rep_order)
        else:
            rest.append(r)
    items, more = group_rows(rest, keys=keys)
    clusters.update(more)
    return picks, items, clusters
