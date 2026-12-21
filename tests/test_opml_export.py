"""購読中フィードの OPML 書き出し。"""
from __future__ import annotations

import re
from datetime import date

from fastapi.testclient import TestClient

from newsreader import opml
from newsreader.app import create_app
from newsreader.db import now_iso

from .conftest import make_user, opml_for


def _login(client, username="sato", password="correct-horse-1"):
    r = client.post("/login", data={"username": username, "password": password, "next": "/"}, follow_redirects=False)
    assert r.status_code == 303, r.text


def test_export_round_trips_folders(db, feed_server):
    uid = make_user(db)
    opml.import_opml(db, uid, opml_for(feed_server))
    original, _ = opml.parse_opml(opml_for(feed_server))
    exported = opml.export_opml(db, uid, "sato")
    feeds, skipped = opml.parse_opml(exported.encode())
    # 取り込みで 1 件にまとめた重複を除けば、URL・フォルダ・題名がそのまま戻る
    first = {}
    for f in original:
        first.setdefault(f.url, (f.folder, f.title))
    assert {f.url: (f.folder, f.title) for f in feeds} == first
    assert len(feeds) == len(first) and skipped == []
    assert "<dateCreated>" in exported


def test_export_fills_missing_title_and_omits_empty_html_url(db):
    uid = make_user(db)
    with db.connect() as conn:
        fid = conn.execute("INSERT INTO feeds(url, title, site_url, created_at) VALUES (?,?,?,?)",
                           ("https://example.com/feed.xml", "", "", now_iso())).lastrowid
        conn.execute("INSERT INTO subscriptions(user_id, feed_id, folder, title, created_at) VALUES (?,?,?,?,?)",
                     (uid, fid, "", "", now_iso()))
    exported = opml.export_opml(db, uid, "sato")
    assert 'text="https://example.com/feed.xml"' in exported
    assert "htmlUrl" not in exported
    feeds, _ = opml.parse_opml(exported.encode())
    assert [(f.url, f.folder) for f in feeds] == [("https://example.com/feed.xml", "")]


def test_export_escapes_special_characters(db):
    uid = make_user(db)
    with db.connect() as conn:
        fid = conn.execute("INSERT INTO feeds(url, title, site_url, created_at) VALUES (?,?,?,?)",
                           ("https://example.com/rss?a=1&b=2", 'A & B "<news>"', "https://example.com/", now_iso())).lastrowid
        conn.execute("INSERT INTO subscriptions(user_id, feed_id, folder, title, created_at) VALUES (?,?,?,?,?)",
                     (uid, fid, "R&D <テスト>", "", now_iso()))
    feeds, _ = opml.parse_opml(opml.export_opml(db, uid, "a&b").encode())
    assert [(f.url, f.title, f.folder, f.site_url) for f in feeds] == [
        ("https://example.com/rss?a=1&b=2", 'A & B "<news>"', "R&D <テスト>", "https://example.com/")]


def test_export_filename_is_ascii():
    assert opml.export_filename(date(2026, 1, 2)) == "kiji-subscriptions-2026-01-02.opml"


def test_export_download_with_non_ascii_username(db, settings, feed_server):
    """ユーザー名が日本語でもダウンロードが壊れない(以前は Content-Disposition で 500 になっていた)。"""
    uid = make_user(db, username="山田")
    opml.import_opml(db, uid, opml_for(feed_server))
    other = make_user(db, username="suzuki")
    with db.connect() as conn:
        fid = conn.execute("INSERT INTO feeds(url, title, site_url, created_at) VALUES (?,?,?,?)",
                           ("https://other.example/feed.xml", "他人のフィード", "", now_iso())).lastrowid
        conn.execute("INSERT INTO subscriptions(user_id, feed_id, folder, title, created_at) VALUES (?,?,?,?,?)",
                     (other, fid, "", "", now_iso()))
    app = create_app(settings, db)
    with TestClient(app) as c:
        assert c.get("/settings/opml/export", follow_redirects=False).status_code == 303  # 未ログイン
        _login(c, "山田")
        r = c.get("/settings/opml/export")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/x-opml")
        assert re.fullmatch(r'attachment; filename="kiji-subscriptions-\d{4}-\d{2}-\d{2}\.opml"',
                            r.headers["content-disposition"])
        assert r.headers["cache-control"] == "no-store"
        feeds, _ = opml.parse_opml(r.content)
        assert feeds and "other.example" not in r.text  # 自分の購読だけ
        page = c.get("/settings").text
        assert page.count('href="/settings/opml/export"') == 2  # 購読フィード欄と取り込み・書き出し欄
        assert "書き出し(エクスポート)" in page


def test_export_button_hidden_without_subscriptions(db, settings):
    make_user(db)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        page = c.get("/settings").text
        assert "/settings/opml/export" not in page
        assert "書き出すものがありません" in page
