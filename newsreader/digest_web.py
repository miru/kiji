"""未読ダイジェストの画面と操作(digest.py)。app.create_app から register() で登録する。"""
from __future__ import annotations

from urllib.parse import urlencode

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import aikeys, auth, digest, history
from .db import now_iso

MESSAGES = {
    "running": "作成中のダイジェストがあります。終わるまでお待ちください。",
    "limit": "AI でまとめるダイジェストは 24 時間に {limit} 回までです。AI なしで作るか、しばらくしてからお試しください。",
    "unavailable": "AI でまとめる機能は使えません(AI の API キーが未登録か、AI が無効です)。AI なしで作れます。",
    "empty": "この期間・フォルダに未読の記事はありません。期間を長くするか、フォルダを変えてお試しください。",
}


def register(app: FastAPI, *, db, settings, current_user, check_csrf, render, folders_for, vuln_unread,
             with_same_url=lambda uid, ids: ids):

    def user_folders(uid: int) -> list[str]:
        return [r["folder"] for r in db.query("SELECT DISTINCT folder FROM subscriptions WHERE user_id = ? ORDER BY folder",
                                              (uid,))]

    def parse_scope(uid: int, scope: str | None) -> tuple[bool, str | None]:
        """(正しい値か, フォルダ(None はすべて))。フォルダは利用者が購読しているものだけを受け付ける。"""
        if not scope or scope == "all":
            return True, None
        if scope.startswith("f:"):
            name = scope[2:]
            if name in user_folders(uid):
                return True, name
        return False, None

    @app.get("/digest", response_class=HTMLResponse)
    def digest_page(request: Request, id: int | None = None, scope: str | None = None, hours: int | None = None):
        user = current_user(request)
        uid = user["id"]
        data = digest.view(db, user, id)
        if id is not None and data is None:
            raise HTTPException(404, "ダイジェストが見つかりません。")
        d = data["d"] if data else None
        # 作成フォームの初期値: 指定があればそれ、無ければ表示中のダイジェストと同じ条件
        ok, folder = parse_scope(uid, scope)
        if scope is None and d is not None:
            folder = d["folder"] if d["folder"] in user_folders(uid) else None
        form_hours = digest.normalize_hours(hours if hours is not None else (d["hours"] if d else digest.DEFAULT_HOURS))
        newer = 0
        if d is not None and d["status"] == "ok" and d["upto"] is not None:
            newer = digest.count_unread(db, user, d["folder"], d["hours"], after=d["upto"])
        used = digest.used_24h(db, uid)
        return render(
            request, "digest.html", user, data=data, d=d, newer=newer,  # お知らせ(msg)は render が署名を確かめて出す
            form_folder=folder, form_hours=form_hours, periods=digest.PERIODS, folder_names=user_folders(uid),
            ai_available=digest.ai_available(aikeys.for_user(db, settings, uid)), ai_used=used, ai_limit=settings.digest_daily_limit,
            ai_remaining=max(0, settings.digest_daily_limit - used), max_articles=settings.digest_max_articles,
            history_list=digest.history_list(db, uid), running=bool(d and d["status"] == "running"),
            vuln_count=vuln_unread(uid) if user["vuln_digest"] else 0,
            folders=folders_for(uid), folder=None, feed=None, view="digest",
        )

    @app.post("/digest/create")
    def digest_create(request: Request, scope: str = Form("all"), hours: int = Form(digest.DEFAULT_HOURS),
                      ai: str = Form(""), csrf: str = Form(None)):
        user = current_user(request)
        check_csrf(request, user, csrf)
        ok, folder = parse_scope(user["id"], scope)
        if not ok:
            return RedirectResponse(auth.flash_url(user["csrf"], "/digest", msg="フォルダが見つかりません。"),
                                    status_code=303)
        state, digest_id = digest.start(db, aikeys.for_user(db, settings, user["id"]), user, folder, hours,
                                        ai == "1")
        if state in ("started", "running") and digest_id:
            params = {"id": str(digest_id)}
            if state == "running":
                params.update(auth.flash_params(user["csrf"], msg=MESSAGES["running"]))
            return RedirectResponse("/digest?" + urlencode(params), status_code=303)
        msg = MESSAGES.get(state, "作成できませんでした。").format(limit=settings.digest_daily_limit)
        back = {**auth.flash_params(user["csrf"], msg=msg), "hours": str(digest.normalize_hours(hours)),
                "scope": scope or "all"}
        return RedirectResponse("/digest?" + urlencode(back), status_code=303)

    @app.get("/api/digest/{digest_id}/status")
    def digest_status(request: Request, digest_id: int):
        user = current_user(request)
        digest.is_running(db, user["id"])  # 古い「作成中」を失敗にしておく
        row = db.one("SELECT status, progress_done, progress_total FROM digests WHERE id = ? AND user_id = ?",
                     (digest_id, user["id"]))
        if row is None:
            raise HTTPException(404)
        return {"running": row["status"] == "running", "done": row["progress_done"], "total": row["progress_total"]}

    @app.post("/digest/{digest_id}/mark-read")
    def digest_mark_read(request: Request, digest_id: int, csrf: str = Form(None)):
        """ダイジェストにまとめた記事のうち、未読のものをすべて既読にする(「元に戻す」で取り消せる)。"""
        user = current_user(request)
        check_csrf(request, user, csrf)
        uid = user["id"]
        ids = digest.digest_article_ids(db, uid, digest_id)
        if ids is None:
            raise HTTPException(404, "ダイジェストが見つかりません。")
        ts = now_iso()
        marked: list[int] = []
        done: set[int] = set()
        with db.connect() as conn:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                marks = ",".join("?" * len(chunk))
                # 今も購読しているフィードの記事だけ(購読をやめたフィードの記事の行は作らない)
                visible = [r[0] for r in conn.execute(
                    f"""SELECT DISTINCT af.article_id FROM article_feeds af
                        JOIN subscriptions s ON s.feed_id = af.feed_id AND s.user_id = ?
                        WHERE af.article_id IN ({marks})""", (uid, *chunk))]
                # 同じ記事をほかのフィードも配信していれば、そちらの行も既読にする
                for aid in with_same_url(uid, visible):
                    if aid in done:
                        continue
                    done.add(aid)
                    cur = conn.execute(
                        """INSERT INTO user_articles(user_id, article_id, read_at) VALUES (?,?,?)
                           ON CONFLICT(user_id, article_id) DO UPDATE SET read_at = excluded.read_at
                           WHERE user_articles.read_at IS NULL""",
                        (uid, aid, ts),
                    )
                    if cur.rowcount:
                        marked.append(aid)
        batch_id = history.record_batch(db, uid, marked)
        params = {"id": str(digest_id), **auth.flash_params(user["csrf"], msg=f"{len(marked)} 件を既読にしました。")}
        if batch_id:
            params["undo"] = str(batch_id)
        return RedirectResponse("/digest?" + urlencode(params), status_code=303)
