import dataclasses
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from newsreader import auth
from newsreader.config import load_settings
from newsreader.db import Database, now_iso

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime


def build_site(root: Path, base: str) -> None:
    """テスト用のフィードと記事ページを生成する(日時は実行時刻基準)。"""
    (root / "feeds").mkdir(parents=True, exist_ok=True)
    (root / "articles").mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)

    def d(h):
        return format_datetime(now - timedelta(hours=h))

    def rss(title, items, prefix):
        out = ['<?xml version="1.0" encoding="UTF-8"?>', '<rss version="2.0"><channel>',
               f"<title>{title}</title><link>http://example.jp/</link>"]
        for t, slug, desc, h in items:
            out.append(
                f"<item><title>{t}</title><link>{base}/articles/{slug}.html?utm_source=rss</link>"
                f"<guid>{prefix}-{slug}</guid><pubDate>{d(h)}</pubDate>"
                f'<description><![CDATA[<p>{desc}</p><img src="http://feeds.feedburner.com/~r/x/~4/abc" width="1" height="1">'
                f'<div class="ad-box"><a href="https://px.a8.net/svt/ejp?a8mat=1"><img src="https://www.a8.net/banner.gif"></a></div>'
                f"<script>alert(1)</script>]]></description></item>"
            )
        out.append("</channel></rss>")
        return "\n".join(out)

    sec = [
        ("ランサムウェア攻撃で国内企業のサーバが暗号化、JPCERTが注意喚起", "sec1", "脆弱性を悪用したランサムウェア攻撃が相次いでいる。VPN機器の脆弱性が侵入経路とみられる。", 2),
        ("【PR】今だけ半額!最強セキュリティソフトのご案内", "pr1", "キャンペーン実施中", 3),
        ("Apache の脆弱性 CVE-2026-0001 に関する注意喚起", "sec2", "深刻な脆弱性が公開された。早急なアップデートが推奨される。", 5),
        ("料理レシピ特集:冬の鍋料理10選", "food1", "白菜と豚肉の鍋、キムチ鍋など冬に食べたい鍋料理を紹介。", 6),
    ]
    (root / "feeds/security.xml").write_text(rss("セキュリティニュース", sec, "sec"), encoding="utf-8")
    car = [
        ("新型EV「サンプルカーX」発表、航続距離600km", "car1", "架空の自動車メーカーが新型の電気自動車を発表した。", 1),
        # 別のフィードが同じ記事を同じ内容(見出し・要約・日時)で配信する。内容がすべて同じなので 1 件の行を共有する
        # (内容が違えば別の行になる。tests/test_cycle1_isolation.py)
        ("Apache の脆弱性 CVE-2026-0001 に関する注意喚起", "sec2", "深刻な脆弱性が公開された。早急なアップデートが推奨される。", 5),
    ]
    (root / "feeds/car.xml").write_text(rss("クルマニュース", car, "car"), encoding="utf-8")
    atom = f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>自作PCブログ</title><link href="http://example.jp/pc"/>
<entry><title>RTX 5090 レビュー:4K ゲーミング性能を検証</title><link href="{base}/articles/pc1.html"/><id>pc1</id><updated>{(now - timedelta(hours=1)).isoformat()}</updated><summary>短い要約</summary></entry>
<entry><title>Sponsored by Example: 新製品のご紹介</title><link href="{base}/articles/pc2.html"/><id>pc2</id><updated>{(now - timedelta(hours=2)).isoformat()}</updated><summary>宣伝</summary></entry>
</feed>"""
    (root / "feeds/pc.xml").write_text(atom, encoding="utf-8")
    for slug, title in [("sec1", "ランサムウェア攻撃"), ("pc1", "RTX 5090 レビュー"), ("sec2", "Apache"),
                        ("car1", "新型EV"), ("food1", "鍋"), ("pr1", "PR"), ("pc2", "Sponsored")]:
        body = "".join(f"<p>{title}に関する本文の段落 {i}。詳細な検証結果や背景を説明する文章がここに入ります。"
                       f"ベンチマークの結果、従来モデルと比べて大幅な性能向上が確認された。</p>" for i in range(8))
        (root / f"articles/{slug}.html").write_text(
            f'''<!DOCTYPE html><html><head><meta charset="utf-8"><title>{title}</title></head><body>
<header><nav>メニュー ホーム ニュース</nav></header>
<div class="adsbygoogle">広告枠</div>
<main><article><h1>{title}</h1>{body}<div class="related">関連記事リンク</div></article></main>
<aside class="sidebar-ad">スポンサーリンク</aside><footer>Copyright</footer></body></html>''', encoding="utf-8")


def give_key(db, settings, user_id: int, service: str = "claude", key: str = "sk-ant-test-key") -> None:
    """利用者の API キーを登録する(画面・定期処理から AI を使う試験用。値は架空)。"""
    from newsreader import aikeys
    aikeys.save(db, settings, user_id, service, key)


def opml_for(base: str) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<opml version="1.0"><head><title>test</title></head><body>
  <outline text="IT Security" title="IT Security">
    <outline type="rss" text="セキュリティニュース" title="セキュリティニュース" xmlUrl="{base}/feeds/security.xml" htmlUrl="http://example.jp/"/>
  </outline>
  <outline text="car" title="car">
    <outline type="rss" text="クルマニュース" title="クルマニュース" xmlUrl="{base}/feeds/car.xml" htmlUrl="http://example.jp/"/>
  </outline>
  <outline text="PC parts" title="PC parts">
    <outline type="rss" text="自作PCブログ" title="自作PCブログ" xmlUrl="{base}/feeds/pc.xml" htmlUrl="http://example.jp/pc"/>
    <outline type="rss" text="消えたフィード" title="消えたフィード" xmlUrl="{base}/feeds/gone.xml" htmlUrl="http://example.jp/gone"/>
  </outline>
  <outline text="ちゅうもく！" title="ちゅうもく！">
    <outline type="rss" text="自作PCブログ" title="自作PCブログ" xmlUrl="{base}/feeds/pc.xml" htmlUrl="http://example.jp/pc"/>
  </outline>
  <outline text="メシウマ" title="メシウマ"/>
</body></opml>""".encode()


class _Handler(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def end_headers(self):
        if self.path.endswith(".html"):
            self.send_header("Content-Type", "text/html; charset=utf-8")
        super().end_headers()

    def guess_type(self, path):
        if str(path).endswith(".xml"):
            return "application/xml"
        return super().guess_type(path)


@pytest.fixture(scope="session")
def feed_server(tmp_path_factory):
    root = tmp_path_factory.mktemp("site")
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(_Handler, directory=str(root)))
    base = f"http://127.0.0.1:{server.server_address[1]}"
    build_site(root, base)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield base
    server.shutdown()


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("NEWS_DATA_DIR", str(tmp_path))
    s = load_settings()
    # KEV の一覧(既定は CISA)は取りに行かない(必要な試験はローカルのサーバーの URL を渡す)
    return dataclasses.replace(s, ai_enabled=False, background_jobs=False, allow_private_fetch=True, kev_url="")


@pytest.fixture
def db(settings):
    return Database(settings.db_path)


def make_user(db, username="sato", password="correct-horse-1", admin=True, must_change=False):
    return db.execute(
        "INSERT INTO users(username, display_name, password_hash, is_admin, must_change_password, created_at) VALUES (?,?,?,?,?,?)",
        (username, username, auth.hash_password(password), 1 if admin else 0, 1 if must_change else 0, now_iso()),
    )


# --- word-save-limit --- 注目語・表示しない語の保存の回数制限(mute.save_allowed)はプロセス内の記録なので、
# テストごとに空にする(利用者 ID はテストごとの DB で使い回されるため)
@pytest.fixture(autouse=True)
def _reset_word_save_limit():
    from newsreader import mute
    mute._saves.clear()
    yield
    mute._saves.clear()
