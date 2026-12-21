"""フィードの本文がサーバ上のファイルのパスだけのとき、そのファイルを読み込まないこと。"""
import asyncio

import httpx

from newsreader import fetcher
from newsreader.db import now_iso


def test_feed_body_that_is_a_local_path_is_not_opened(db, settings, tmp_path):
    secret = tmp_path / "local-feed.xml"
    secret.write_text('<rss version="2.0"><channel><title>LOCAL</title>'
                      '<item><title>サーバ上のファイルの中身</title><link>https://example.com/x</link></item>'
                      '</channel></rss>', encoding="utf-8")
    feed_id = db.execute("INSERT INTO feeds(url, title, created_at) VALUES (?,?,?)",
                         ("https://feed.example/rss", "", now_iso()))
    feed = db.one("SELECT * FROM feeds WHERE id = ?", (feed_id,))

    def handler(request):
        return httpx.Response(200, content=str(secret).encode(), headers={"content-type": "application/rss+xml"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetcher.fetch_feed(client, db, feed, settings)

    result = asyncio.run(run())
    assert not result.ok
    assert db.one("SELECT COUNT(*) AS n FROM articles")["n"] == 0
