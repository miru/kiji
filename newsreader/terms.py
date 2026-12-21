"""見出しや本文冒頭から、人が読んで意味の分かる語を取り出す(おすすめの理由・関連記事に使う)。

recommend.features() の特徴量(英数字の語と、日本語の文字 2-gram)は、2-gram が語の切れ端になって
そのままでは人に見せられない。ここでは次のまとまりを「語」として取り出し、それぞれの語に含まれる特徴量を返す。

- 英数字の語(recommend._WORD_RE と同じ切り方。表示は元の大文字小文字のまま)。数字だけの語、ありふれた英単語は除く。
- カタカナの続き(2 文字以上。「ー」だけのものは除く)
- 漢字の続き(2〜MAX_KANJI 文字)
ひらがなは助詞や送り仮名が多いので語にしない。
"""
from __future__ import annotations

import re
import unicodedata

from .cluster import _EN_STOP

MAX_KANJI = 10
MAX_TERM = 30   # 表示する語の長さの上限(英数字の語)

_KANJI = r"\u3400-\u4dbf\u4e00-\u9fff々〆ヶ"
_KATA = r"\u30a1-\u30fa\u30fc"
_TERM_RE = re.compile(rf"[{_KANJI}]{{2,}}|[{_KATA}]{{2,}}|[A-Za-z0-9][A-Za-z0-9+#._-]{{1,}}")
_EXTRA_EN = frozenset("http https www com html amp nbsp jp co org net inc ltd".split())
# 日本語のニュースでありふれた語(理由に出しても手がかりにならないもの)
_JA_STOP = frozenset("""
発表 公開 開始 提供 速報 動画 写真 解説 独自 記事 ニュース 今回 今年 今後 以上 以下 可能 対応 必要 場合 利用 予定
実施 紹介 掲載 更新 情報 関連 詳細 内容 一部 全国 本日 昨日 明日 午前 午後 時間 年間 毎日 最新 前年 同社 当社 弊社
""".split())


def _cjk_feats(word: str) -> tuple[str, ...]:
    return tuple(word[i:i + 2] for i in range(len(word) - 1))


def terms(text: str | None) -> list[tuple[str, str, tuple[str, ...]]]:
    """text の中の語を、出てきた順に (表示, 比べるための鍵, 含まれる特徴量) で返す(同じ鍵は 1 回)。"""
    t = unicodedata.normalize("NFKC", text or "")
    out = []
    seen: set[str] = set()
    for m in _TERM_RE.finditer(t):
        w = m.group(0)
        c = w[0]
        if c.isascii():
            w = w.strip("._-")
            key = w.lower()
            if (len(key) < 2 or len(key) > MAX_TERM or key in _EN_STOP or key in _EXTRA_EN
                    or not any(ch.isalpha() for ch in key)):
                continue
            feats: tuple[str, ...] = ("w:" + key,)
        else:
            if c >= "\u30a1" and c <= "\u30fc":  # カタカナ
                if not w.strip("ー") or len(w.strip("ー")) < 2:
                    continue
            elif len(w) > MAX_KANJI:
                continue
            if w in _JA_STOP:
                continue
            key = w
            feats = _cjk_feats(w)
        if key in seen:
            continue
        seen.add(key)
        out.append((w, key, feats))
    return out
