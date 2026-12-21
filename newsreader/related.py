"""関連記事(記事画面の下に、同じ利用者が読める記事から似た記事を最大 LIMIT 件出す)。AI は使わない。

- 対象: 利用者が購読しているフィードの記事(一覧・記事画面と同じ見え方。広告・非表示・ミュート語を含む記事は除く)。
  保持期間内に残っている記事だけ(古い記事は purge で消えている)。開いている記事と、その記事と同じニュースの
  まとまり(articles.cluster_id)の記事は出さない(同じ話題の別サイトの記事は「ほか N 件」で見られる)。
  別のまとまりの記事どうしは、まとまりごとに 1 件だけ出す。
- 候補の集め方(速さのため件数を抑える):
  1. 全文検索の索引(search.py の article_fts)があれば、見出しの語(3 文字以上)のどれかを見出しに含む記事を
     索引の関連度順に FTS_POOL 件まで。
  2. 利用者が読める新しい記事 RECENT_POOL 件(索引が無いとき・見出しの語が短いときの補い)。
- 似ている度合い: 見出し(原題・訳)と本文冒頭から作った特徴量(recommend.features)の TF-IDF の
  コサイン類似度(IDF は候補の集合から)。MIN_SCORE 未満は出さない。
"""
from __future__ import annotations

import logging
import math
from collections import Counter

from . import cluster, mute, recommend, search, terms
from .urls import article_key

log = logging.getLogger(__name__)

LIMIT = 5
FTS_POOL = 300
RECENT_POOL = 400
FTS_TERMS = 8          # 全文検索に使う見出しの語の数の上限
SNIPPET = 200          # 特徴量に使う本文冒頭の長さ
MIN_SCORE = 0.12


def _doc(row) -> str:
    title = f"{row['title'] or ''} {row['title_ja'] or ''}"
    return f"{title} {title} {(row['text_snippet'] or '')[:SNIPPET]}"


def _fts_ids(db, row) -> list[int]:
    """見出しの語(3 文字以上)のどれかを見出しに含む記事の ID(索引の関連度順)。"""
    words = []
    for shown, _key, _feats in terms.terms(f"{row['title'] or ''}\n{row['title_ja'] or ''}"):
        w = search.normalize(shown)
        if len(w) >= 3 and w not in words:
            words.append(w)
        if len(words) >= FTS_TERMS:
            break
    if not words:
        return []
    # 各語をダブルクォートでくくった文字列にする(記号や FTS の構文は効かない)。見出しの列だけを探す
    q = " OR ".join('title : "' + w.replace('"', '""') + '"' for w in words)
    try:
        return [r[0] for r in db.query(
            "SELECT rowid FROM article_fts WHERE article_fts MATCH ? ORDER BY rank LIMIT ?", (q, FTS_POOL))]
    except Exception as e:  # 索引が使えない・作り直し中など。新しい記事だけで探す
        log.warning("related: FTS lookup failed: %s", e)
        return []


_COLS = """a.id, a.url, a.title, a.title_ja, a.lang, a.text_snippet, a.published_at, a.cluster_id,
           MIN(af.rowid) AS first_link, COALESCE(NULLIF(s.title, ''), f.title) AS feed_title, f.id AS feed_id"""
_FROM = """FROM articles a
           JOIN article_feeds af ON af.article_id = a.id
           JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
           JOIN feeds f ON f.id = af.feed_id
           LEFT JOIN user_articles ua ON ua.article_id = a.id AND ua.user_id = ?"""


def _query(db, user_id: int, where: list[str], params: list, tail: str = "", tail_params: tuple = ()):
    """利用者が読める記事(購読フィードの記事。一覧・記事画面の article_query と同じ結合)から探す。"""
    sql = f"SELECT {_COLS} {_FROM} WHERE {' AND '.join(where)} GROUP BY a.id {tail}"
    return db.query(sql, (user_id, user_id, *params, *tail_params))


def for_article(db, user_id: int, article, limit: int = LIMIT, since: str | None = None) -> list[dict]:
    """記事(id・title・title_ja・text_snippet・cluster_id を持つ行)の関連記事。利用者が読める記事だけ。

    since(ISO 形式の時刻)を渡すと、それより前に公開された記事(保持期間を過ぎて「あとで読む」で残っている記事)は出さない。
    """
    aid = article["id"]
    where = ["a.is_ad = 0", "COALESCE(ua.hidden, 0) = 0", "a.id != ?"]
    params: list = [aid]
    if since:
        where.append("a.published_at >= ?")
        params.append(since)
    if mute.active(db, user_id):  # ミュート語を含む記事は出さない(ミュートが優先)
        cond, mparams = mute.condition(user_id)
        where.append(cond)
        params += mparams
    rows = {}
    fts_ids = _fts_ids(db, article) if search.available(db) else []
    if fts_ids:
        for r in _query(db, user_id, [*where, "a.id IN (%s)" % ",".join("?" * len(fts_ids))], [*params, *fts_ids]):
            rows[r["id"]] = r
    for r in _query(db, user_id, where, params, "ORDER BY a.published_at DESC LIMIT ?", (RECENT_POOL,)):
        rows.setdefault(r["id"], r)
    # 同じ話題かどうかは、この利用者に見える記事どうしで確かめる(cluster_id は全員共通の値なので、そのままは使わない)
    stories: dict = {}
    if "cluster_id" in article.keys():
        pool = [article, *rows.values()]
        shared = cluster.shared_cluster_ids(pool)
        stories = cluster.story_keys(pool, cluster.visible_members(db, user_id, shared) if shared else ())
    mine = stories.get(aid)
    cands = [r for r in rows.values() if mine is None or mine[0] != "s" or stories[r["id"]] != mine]
    # 同じ URL の記事(別のフィードが違う内容で配信した同じ記事)は関連記事にしない
    url = article_key(article["url"]) if "url" in article.keys() and article["url"] else None
    if url is not None:
        cands = [r for r in cands if article_key(r["url"]) != url]
    if not cands:
        return []
    target = recommend.features(_doc(article))
    docs = {r["id"]: recommend.features(_doc(r)) for r in cands}
    df: Counter = Counter()
    for f in docs.values():
        df.update(f.keys())
    df.update(target.keys())
    n = len(docs) + 1

    def tfidf(c: Counter) -> dict:
        return recommend._norm({k: (1 + math.log(v)) * math.log((n + 1) / (df.get(k, 0) + 1) + 1) for k, v in c.items()})

    tv = tfidf(target)
    scored = []
    for r in cands:
        s = recommend._cos(tfidf(docs[r["id"]]), tv)
        if s >= MIN_SCORE:
            scored.append((s, r["published_at"] or "", r))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)  # 似ている順、同じなら新しい順
    out, seen_clusters = [], set()
    for s, _, r in scored:
        story = stories.get(r["id"])
        if story is not None and story[0] == "s":
            if story in seen_clusters:
                continue
            seen_clusters.add(story)
        out.append({**dict(r), "similarity": round(s, 3)})
        if len(out) >= limit:
            break
    return out
