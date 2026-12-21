"""利用者ごとの表示の設定(文字の大きさ・行間・幅・配色)のテスト。"""
import re
from urllib.parse import unquote

from fastapi.testclient import TestClient

from newsreader import display
from newsreader.app import create_app

from .conftest import make_user
from .test_flow import _csrf, _login


def _html_attrs(page):
    tag = re.search(r"<html [^>]*>", page).group(0)
    return dict(re.findall(r'data-([a-z]+)="([^"]*)"', tag))


def _prefs(db, uid):
    row = db.one("SELECT pref_font, pref_line_height, pref_width, pref_theme FROM users WHERE id = ?", (uid,))
    return tuple(row)


GOOD = {"font": "xl", "line_height": "relaxed", "width": "wide", "theme": "dark"}


def test_display_prefs_saved_and_applied(db, settings):
    uid = make_user(db)
    other = make_user(db, "suzuki", admin=False)
    app = create_app(settings, db)
    with TestClient(app) as c, TestClient(app) as c2:
        # 未ログイン(ログイン画面)は既定値
        assert _html_attrs(c.get("/login").text) == {"theme": "auto", "font": "m", "lh": "normal", "width": "standard"}
        _login(c)
        _login(c2, "suzuki")
        page = c.get("/settings").text
        assert 'id="display"' in page and "文字の大きさ" in page and "配色" in page
        assert '<meta name="color-scheme" content="light dark">' in page
        token = _csrf(c, "/settings")

        r = c.post("/settings/display", data={**GOOD, "csrf": token}, follow_redirects=False)
        assert r.status_code == 303 and "保存しました" in unquote(r.headers["location"])
        assert _prefs(db, uid) == ("xl", "relaxed", "wide", "dark")
        for path in ("/", "/settings", "/?view=history"):
            page = c.get(path).text
            assert _html_attrs(page) == {"theme": "dark", "font": "xl", "lh": "relaxed", "width": "wide"}
            assert '<meta name="color-scheme" content="dark">' in page
        # ライトを選べば、端末がダークでもライトの配色になる
        c.post("/settings/display", data={**GOOD, "theme": "light", "csrf": token})
        page = c.get("/").text
        assert _html_attrs(page)["theme"] == "light" and '<meta name="color-scheme" content="light">' in page
        assert '<option value="light" selected>ライト</option>' in c.get("/settings").text

        # 別の利用者には影響しない
        assert _html_attrs(c2.get("/").text) == {"theme": "auto", "font": "m", "lh": "normal", "width": "standard"}
        assert _prefs(db, other) == ("m", "normal", "standard", "auto")


def test_display_prefs_validation(db, settings):
    uid = make_user(db)
    app = create_app(settings, db)
    with TestClient(app) as c:
        _login(c)
        token = _csrf(c, "/settings")
        before = _prefs(db, uid)
        bad_values = [
            {**GOOD, "font": "huge"},
            {**GOOD, "theme": "solarized"},
            {**GOOD, "width": ""},
            {**GOOD, "line_height": '"><script>alert(1)</script>'},
            {k: v for k, v in GOOD.items() if k != "theme"},  # 欠けている
        ]
        for data in bad_values:
            r = c.post("/settings/display", data={**data, "csrf": token}, follow_redirects=False)
            assert r.status_code == 303 and "正しくありません" in unquote(r.headers["location"])
            assert _prefs(db, uid) == before
        # CSRF なしは拒否
        assert c.post("/settings/display", data=GOOD).status_code == 403
        assert c.post("/settings/display", data={**GOOD, "csrf": "wrong"}).status_code == 403
        assert _prefs(db, uid) == before
        # 列に不正な値が入っていても、画面には既定値を出す
        db.execute("UPDATE users SET pref_theme = ?, pref_font = ? WHERE id = ?", ('x" onload="evil', "zz", uid))
        attrs = _html_attrs(c.get("/").text)
        assert attrs["theme"] == "auto" and attrs["font"] == "m"


def test_display_module():
    assert display.validate(GOOD) == {"pref_font": "xl", "pref_line_height": "relaxed", "pref_width": "wide",
                                      "pref_theme": "dark"}
    assert display.validate({}) is None
    assert display.prefs(None)["theme"] == "auto"
    assert display.prefs(None)["color_scheme"] == "light dark"
