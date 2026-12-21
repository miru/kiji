"""同じ URL の記事(フィードによって内容が違い、行が分かれたもの)を、おすすめの AI 判定で 2 度採点しないこと。"""
import dataclasses
from types import SimpleNamespace

from newsreader import recommend

from .conftest import make_user
from .test_cycle1_isolation import _feed, _item, _store, _sub, _two_copies
from .test_flow import _FakeMessages


def _ai(settings, **kw):
    return dataclasses.replace(settings, ai_enabled=True, anthropic_model="claude-opus-5-5", **kw)


def _fake():
    return SimpleNamespace(messages=_FakeMessages(), beta=SimpleNamespace(messages=_FakeMessages()))


def _sent_ids(fake):
    import json
    ids = []
    for call in fake.beta.messages.calls + fake.messages.calls:
        for line in call["messages"][0]["content"].splitlines():
            if line.startswith("{"):
                ids.append(json.loads(line)["id"])
    return ids


def _ua(db, uid):
    return {r["article_id"]: r for r in db.query("SELECT * FROM user_articles WHERE user_id = ?", (uid,))}


def test_copies_are_scored_once_and_share_the_result(db, settings):
    uid = make_user(db)
    f1, f2, a1, a2 = _two_copies(db, uid)   # a1・a2 は同じ URL、ほかに別の記事が 1 件
    fake = _fake()
    res = recommend.rescore_user(db, uid, _ai(settings), client=fake)
    sent = _sent_ids(fake)
    assert len(sent) == 2 and len({a1, a2} & set(sent)) == 1   # 同じ URL の 2 件のうち、送るのは 1 件
    assert res["ai_scored"] == 2
    ua = _ua(db, uid)
    assert ua[a1]["ai_score"] == ua[a2]["ai_score"] is not None
    assert ua[a1]["ai_reason"] == ua[a2]["ai_reason"] == "テスト理由"
    assert ua[a1]["ai_scored_at"] and ua[a2]["ai_scored_at"]
    # 2 回目は呼ばない
    recommend.rescore_user(db, uid, _ai(settings), client=fake)
    assert len(_sent_ids(fake)) == 2


def test_copy_that_arrives_later_reuses_the_score(db, settings):
    uid = make_user(db)
    f1, f2 = _feed(db, "origin"), _feed(db, "aggregator")
    _sub(db, uid, f1), _sub(db, uid, f2)
    url = "https://news.example.org/2026/12/20/later.html"
    _store(db, f1, _item("架空電機が新製品を発表", url, "<p>配信元の要約</p>"))
    fake = _fake()
    recommend.rescore_user(db, uid, _ai(settings), client=fake)
    assert len(_sent_ids(fake)) == 1
    _store(db, f2, _item("架空電機が新製品を発表 - まとめサイト", url, "<p>まとめサイトの要約</p>"))
    a1, a2 = [r["id"] for r in db.query("SELECT id FROM articles WHERE url = ? ORDER BY id", (url,))]
    res = recommend.rescore_user(db, uid, _ai(settings), client=fake)
    assert len(_sent_ids(fake)) == 1 and res["ai_scored"] == 0   # AI は呼ばない
    ua = _ua(db, uid)
    assert ua[a2]["ai_score"] == ua[a1]["ai_score"] is not None and ua[a2]["ai_scored_at"] == ua[a1]["ai_scored_at"]
    assert ua[a2]["score"] is not None


def test_daily_budget_counts_copies_once(db, settings):
    uid = make_user(db)
    _two_copies(db, uid)   # 記事の行は 3 件、URL は 2 つ
    fake = _fake()
    s = _ai(settings, ai_daily_limit=3)
    recommend.rescore_user(db, uid, s, client=fake)
    assert len(_sent_ids(fake)) == 2
    # 24 時間の件数は URL ごとに 1 件(2 件)と数えるので、あと 1 件は採点できる
    f3 = _feed(db, "third")
    _sub(db, uid, f3)
    _store(db, f3, _item("新しい記事その 1", "https://third.example.org/1", "<p>1</p>"),
           _item("新しい記事その 2", "https://third.example.org/2", "<p>2</p>"))
    recommend.rescore_user(db, uid, s, client=fake)
    assert len(_sent_ids(fake)) == 3


def test_other_users_scores_are_not_copied(db, settings):
    uid, other = make_user(db), make_user(db, "suzuki", admin=False)
    f1, f2, a1, a2 = _two_copies(db, uid)
    _sub(db, other, f2)
    fake = _fake()
    recommend.rescore_user(db, uid, _ai(settings), client=fake)
    assert _ua(db, other).get(a2) is None or _ua(db, other)[a2]["ai_score"] is None
    fake2 = _fake()
    recommend.rescore_user(db, other, _ai(settings), client=fake2)
    assert _sent_ids(fake2) == [a2]   # other には a2 だけが見える。自分の分は自分で採点する
