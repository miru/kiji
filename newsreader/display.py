"""表示の設定(利用者ごと): 本文の文字の大きさ・行間・幅と、配色(自動・ライト・ダーク)。

値は users の pref_* 列に入れ、base.html が <html> の data-* 属性として出す(サーバー側で付けるので、
読み込み時にちらつかない)。見た目は static/style.css の「display-prefs」の部分が CSS 変数で切り替える。
"""
from __future__ import annotations

# (値, 表示名)。先頭以外の並びは画面の選択肢の順。既定値は DEFAULTS
FONT = (("s", "小"), ("m", "標準"), ("l", "大"), ("xl", "特大"))
LINE_HEIGHT = (("compact", "狭め"), ("normal", "標準"), ("relaxed", "広め"))
WIDTH = (("narrow", "狭い"), ("standard", "標準"), ("wide", "広い"))
THEME = (("auto", "自動(端末の設定に合わせる)"), ("light", "ライト"), ("dark", "ダーク"))

# 設定項目: (フォームの名前, users の列, 選択肢, 既定値)
FIELDS = (
    ("font", "pref_font", FONT, "m"),
    ("line_height", "pref_line_height", LINE_HEIGHT, "normal"),
    ("width", "pref_width", WIDTH, "standard"),
    ("theme", "pref_theme", THEME, "auto"),
)
DEFAULTS = {name: default for name, _col, _choices, default in FIELDS}
# <meta name="color-scheme"> の値(ブラウザの部品・スクロールバーの配色)
COLOR_SCHEME = {"auto": "light dark", "light": "light", "dark": "dark"}


def prefs(user) -> dict:
    """利用者の表示設定(不正な値・未ログインは既定値)。テンプレートから呼ぶ。"""
    out = dict(DEFAULTS, color_scheme=COLOR_SCHEME[DEFAULTS["theme"]])
    if not user:  # 未ログイン(None・未定義)
        return out
    for name, col, choices, default in FIELDS:
        try:
            value = user[col]
        except (KeyError, IndexError):
            value = None
        out[name] = value if value in {v for v, _ in choices} else default
    out["color_scheme"] = COLOR_SCHEME[out["theme"]]
    return out


def validate(form: dict) -> dict | None:
    """フォームの値を確かめる。どれかが選択肢にない(空欄を含む)ときは None。"""
    out = {}
    for name, col, choices, _default in FIELDS:
        value = form.get(name)
        if value not in {v for v, _ in choices}:
            return None
        out[col] = value
    return out
