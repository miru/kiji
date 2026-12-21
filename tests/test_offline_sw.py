"""Service Worker(static/sw.js)の振る舞いを Node.js の上で確かめる(ブラウザの API は最小限の作り物)。

Node.js が無い環境では飛ばす。
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SW = Path(__file__).resolve().parent.parent / "newsreader" / "static" / "sw.js"
BASE_HTML = Path(__file__).resolve().parent.parent / "newsreader" / "templates" / "base.html"
NODE = shutil.which("node")

# sw.js を vm で読み込み、caches・fetch を作り物にして fetch イベントを送る
HARNESS = r"""
const vm = require("vm");
const fs = require("fs");
const [swPath, scope, casesJson] = process.argv.slice(2);
const src = fs.readFileSync(swPath, "utf8");
const ORIGIN = new URL(scope).origin;
const DAY = 86400 * 1000;
// Node の Response は type が "default" なので、ブラウザの同じオリジンの応答と同じ "basic" に見せる
Object.defineProperty(Response.prototype, "type", { get: () => "basic" });

function load(opts) {
  const listeners = {};
  const store = new Map();
  const keyOf = (r) => new URL(typeof r === "string" ? r : r.url, ORIGIN).href;
  const caches = {
    keys: async () => [...store.keys()],
    has: async (n) => store.has(n),
    delete: async (n) => store.delete(n),
    open: async (n) => {
      if (!store.has(n)) store.set(n, new Map());
      const m = store.get(n);
      return {
        match: async (r) => (m.has(keyOf(r)) ? m.get(keyOf(r)).clone() : undefined),
        put: async (r, res) => void m.set(keyOf(r), res),
        delete: async (r) => m.delete(keyOf(r)),
        keys: async () => [...m.keys()].map((u) => ({ url: u })),
      };
    },
  };
  const calls = [];
  const ctx = {
    self: {
      registration: { scope },
      location: new URL(scope),
      addEventListener: (t, f) => (listeners[t] = f),
      skipWaiting() {},
      clients: { claim() {} },
    },
    caches, URL, Response, Headers, clearTimeout, Date, console, Promise, Map,
    // fastTimers: 応答を待つ時間(10 秒)を短くして、時間切れの動きを確かめる
    setTimeout: opts && opts.fastTimers ? (f, ms, ...a) => setTimeout(f, Math.min(ms, 20), ...a) : setTimeout,
    net: null,
    fetch: async (req, init) => {
      calls.push({ url: req.url, cache: (init && init.cache) || "default" });
      return ctx.net(req, init);
    },
  };
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  return { ctx, listeners, store, calls, caches };
}

async function dispatch(env, url, mode) {
  const waits = [];
  let p;
  env.listeners.fetch({
    request: { url, method: "GET", mode: mode || "navigate" },
    respondWith: (x) => (p = x),
    waitUntil: (x) => waits.push(x),
  });
  if (!p) return null;
  const res = await p;
  for (let i = 0; i < waits.length; i++) await waits[i];
  return { status: res.status, body: await res.text() };
}

async function put(env, name, key, body, savedDaysAgo) {
  const headers = { "Content-Type": "text/html" };
  if (savedDaysAgo !== undefined) headers["X-Kiji-Saved-At"] = new Date(Date.now() - savedDaysAgo * DAY).toISOString();
  await (await env.caches.open(name)).put(key, new Response(body, { status: 200, headers }));
}

async function get(env, name, key) {
  const r = await (await env.caches.open(name)).match(key);
  return r ? r.text() : null;
}

const page = (body, status, user) => {
  const headers = { "Content-Type": "text/html" };
  if (user) headers["X-Kiji-User"] = user;
  const r = new Response(`<html><head><title>t</title></head><body>${body}</body></html>`, { status: status || 200, headers });
  return r;
};

(async () => {
  const out = {};
  const root = new URL(scope).pathname.replace(/\/$/, "");
  const PAGES = `kiji${root}:pages-u1`;
  const STATIC = `kiji${root}:static`;
  const abs = (p) => ORIGIN + root + p;
  let env;

  // 1. pageKey: ちょうど ?view=later だけが一覧のキー
  env = load();
  out.pageKey = ["/?view=later", "/?view=later&page=2", "/?view=later&folder=x", "/?msg=a&view=later",
                 "/?view=later&msg=a", "/a/5", "/a/5?x=1", "/?view=all", "/settings"]
    .map((p) => env.ctx.pageKey(new URL(abs(p))));

  // 2. 2 ページ目などを開いても、保存した一覧を上書きしない(1 ページ目なら新しくする)
  env = load();
  await put(env, PAGES, root + "/?view=later", "saved-list", 1);
  env.ctx.net = async () => page("page2", 200, "1");
  await dispatch(env, abs("/?view=later&page=2"));
  await dispatch(env, abs("/?view=later&msg=x"));
  out.laterAfterPage2 = await get(env, PAGES, root + "/?view=later");
  env.ctx.net = async () => page("fresh-list", 200, "1");
  await dispatch(env, abs("/?view=later"));
  out.laterAfterPage1 = await get(env, PAGES, root + "/?view=later");

  // 3. プロキシなどの 5xx: 保存したものがあれば出す。無ければ 5xx をそのまま
  env = load();
  await put(env, PAGES, root + "/a/5", "<html><body>saved-article</body></html>", 1);
  env.ctx.net = async () => page("bad gateway", 502);
  out.saved5xx = await dispatch(env, abs("/a/5"));
  out.unsaved5xx = await dispatch(env, abs("/a/6"));
  env.ctx.net = async () => page("not found", 404, "1");
  out.saved404 = await dispatch(env, abs("/a/5"));

  // 4. 期限(30 日)を過ぎた保存ページは出さず、消す
  env = load();
  await put(env, PAGES, root + "/a/7", "<html><head><title>old · kiji</title></head><body>old-article</body></html>", 31);
  await put(env, PAGES, root + "/a/8", "<html><head><title>new · kiji</title></head><body>new-article</body></html>", 29);
  await put(env, PAGES, root + "/?view=later", "old-list", 31);
  env.ctx.net = async () => { throw new TypeError("offline"); };
  out.expired = await dispatch(env, abs("/a/7"));
  out.expiredLeft = await get(env, PAGES, root + "/a/7");
  out.fresh = await dispatch(env, abs("/a/8"));
  out.offlinePage = await dispatch(env, abs("/settings"));
  out.expiredListLeft = await get(env, PAGES, root + "/?view=later");

  // 5. 静的ファイル: ?v= 付きはキャッシュ優先、?v= 無しはキャッシュを出しつつ取り直す(no-cache)
  env = load();
  await put(env, STATIC, abs("/static/app.js?v=3"), "app-v3");
  await put(env, STATIC, abs("/static/icon.svg"), "icon-old");
  env.ctx.net = async (req) => new Response("net:" + new URL(req.url).pathname + new URL(req.url).search, { status: 200 });
  out.versionedHit = await dispatch(env, abs("/static/app.js?v=3"), "no-cors");
  out.callsAfterVersioned = env.calls.length;
  out.unversioned1 = await dispatch(env, abs("/static/icon.svg"), "no-cors");
  out.iconCached = await get(env, STATIC, abs("/static/icon.svg"));
  out.unversioned2 = await dispatch(env, abs("/static/icon.svg"), "no-cors");  // 間隔内は取り直さない
  out.newVersion = await dispatch(env, abs("/static/app.js?v=4"), "no-cors");
  out.oldVersionLeft = await get(env, STATIC, abs("/static/app.js?v=3"));
  out.newVersionCached = await get(env, STATIC, abs("/static/app.js?v=4"));
  out.manifest = await dispatch(env, abs("/static/manifest.webmanifest"), "no-cors");
  out.manifestCached = await get(env, STATIC, abs("/static/manifest.webmanifest"));
  out.staticNavigate = await dispatch(env, abs("/static/icon.svg"), "navigate");  // 直接開いたときは扱わない
  out.calls = env.calls;

  // 6. セッションが無い(ログイン画面への転送・401): 保存したものを出さずに、利用者ごとの保存ページを消す
  // 画面遷移の要求は転送を追わないので、転送は中身の見えない応答(type "opaqueredirect"、status 0)として届く
  const opaqueRedirect = () => ({
    type: "opaqueredirect", status: 0, ok: false, redirected: false, headers: new Headers(),
    clone() { return this; }, text: async () => "",
  });
  const seed = async (opts) => {
    const e = load(opts);
    await put(e, PAGES, root + "/a/5", "<html><body>saved-article</body></html>", 1);
    await put(e, PAGES, root + "/?view=later", "<html><body>saved-list</body></html>", 1);
    await put(e, STATIC, abs("/static/app.js?v=3"), "app-v3");
    return e;
  };
  const left = (e) => ({ pages: e.store.has(PAGES), static: e.store.has(STATIC) });
  const gone = {};
  env = await seed();
  env.ctx.net = async () => opaqueRedirect();
  gone.redirect = await dispatch(env, abs("/a/5"));
  gone.redirectLeft = left(env);
  env = await seed();
  env.ctx.net = async () => page("login required", 401);
  gone.unauthorized = await dispatch(env, abs("/?view=later"));
  gone.unauthorizedLeft = left(env);
  env = await seed();
  env.ctx.net = async () => new Response("", { status: 303, headers: { Location: root + "/login?next=%2Fa%2F5" } });
  gone.visibleRedirect = await dispatch(env, abs("/a/5"));
  gone.visibleRedirectLeft = left(env);
  // 応答が遅くて保存したものを出したあとで、転送が届いたとき: 次からは出さないように消す
  env = await seed({ fastTimers: true });
  env.ctx.net = () => new Promise((resolve) => setTimeout(() => resolve(opaqueRedirect()), 150));
  gone.slow = await dispatch(env, abs("/a/5"));
  gone.slowLeft = left(env);
  // ログイン画面そのもの(200)が返った = だれもログインしていない。保存の対象でないページの 401 も同じ
  env = await seed();
  env.ctx.net = async () => page("login-form", 200);
  gone.login = await dispatch(env, abs("/login?next=%2F"));
  gone.loginLeft = left(env);
  env = await seed();
  env.ctx.net = async () => page("login required", 401);
  gone.other401 = await dispatch(env, abs("/?view=all"));
  gone.other401Left = left(env);
  // 消さない場合: ログイン中に /login を開いた(一覧への転送)、ほかのページの表示、404、5xx、通信の失敗、
  // 遅れて届いた普通の応答
  env = await seed();
  env.ctx.net = async () => opaqueRedirect();
  await dispatch(env, abs("/login"));
  gone.loginRedirectLeft = left(env);
  env.ctx.net = async () => page("settings", 200, "1");
  await dispatch(env, abs("/settings"));
  await dispatch(env, abs("/?view=all"));
  env.ctx.net = async () => page("not found", 404, "1");
  await dispatch(env, abs("/a/5"));
  env.ctx.net = async () => page("bad gateway", 502);
  gone.fallback5xx = await dispatch(env, abs("/a/5"));
  env.ctx.net = async () => { throw new TypeError("offline"); };
  gone.fallbackOffline = await dispatch(env, abs("/?view=later"));
  gone.keptLeft = left(env);
  env = await seed({ fastTimers: true });
  env.ctx.net = () => new Promise((resolve) => setTimeout(() => resolve(page("late", 200, "1")), 150));
  gone.slowOk = await dispatch(env, abs("/a/5"));
  gone.slowOkLeft = left(env);
  out.gone = gone;
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e); process.exit(1); });
"""


def _run(tmp_path, scope):
    h = tmp_path / "harness.js"
    h.write_text(HARNESS, encoding="utf-8")
    r = subprocess.run([NODE, str(h), str(SW), scope, "{}"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.mark.skipif(NODE is None, reason="Node.js が無い")
@pytest.mark.parametrize("scope", ["http://localhost/", "http://localhost/kiji/"], ids=["root", "sub-path"])
def test_service_worker_behaviour(tmp_path, scope):
    root = scope[len("http://localhost"):].rstrip("/")
    out = _run(tmp_path, scope)

    # 一覧のキーは、ちょうど ?view=later のときだけ
    assert out["pageKey"] == [root + "/?view=later", None, None, None, None, root + "/a/5", root + "/a/5",
                              None, None]
    assert out["laterAfterPage2"] == "saved-list"
    assert "fresh-list" in out["laterAfterPage1"]

    # 5xx は保存したものに切り替える(オフライン表示の帯付き)
    assert out["saved5xx"]["status"] == 200
    assert "saved-article" in out["saved5xx"]["body"] and "offline-bar" in out["saved5xx"]["body"]
    assert out["unsaved5xx"]["status"] == 502
    assert out["saved404"]["status"] == 404 and "not found" in out["saved404"]["body"]

    # 期限切れの保存ページは出さず、消す
    assert out["expired"]["status"] == 503 and "old-article" not in out["expired"]["body"]
    assert out["expiredLeft"] is None
    assert "new-article" in out["fresh"]["body"] and "offline-bar" in out["fresh"]["body"]
    page = out["offlinePage"]["body"]
    assert f'href="{root}/a/8"' in page and "/a/7" not in page
    assert "保存した「あとで読む」一覧を開く" not in page and out["expiredListLeft"] is None

    # 静的ファイル
    assert out["versionedHit"]["body"] == "app-v3" and out["callsAfterVersioned"] == 0
    assert out["unversioned1"]["body"] == "icon-old"            # まず保存したものを出し
    assert out["iconCached"] == "net:" + root + "/static/icon.svg"  # 裏で取り直して入れ替える
    assert out["unversioned2"]["body"] == out["iconCached"]
    assert out["newVersion"]["body"] == "net:" + root + "/static/app.js?v=4"
    assert out["oldVersionLeft"] is None and out["newVersionCached"] == out["newVersion"]["body"]
    assert out["manifest"]["body"] == "net:" + root + "/static/manifest.webmanifest"
    assert out["manifestCached"] == out["manifest"]["body"]
    assert out["staticNavigate"] is None
    static_calls = [c for c in out["calls"] if "/static/" in c["url"]]
    assert [c["url"].split("/static/")[1] for c in static_calls] == ["icon.svg", "app.js?v=4", "manifest.webmanifest"]
    assert all(c["cache"] == "no-cache" for c in static_calls)   # HTTP キャッシュの古いものを使わない


@pytest.mark.skipif(NODE is None, reason="Node.js が無い")
@pytest.mark.parametrize("scope", ["http://localhost/", "http://localhost/kiji/"], ids=["root", "sub-path"])
def test_service_worker_drops_saved_pages_when_session_is_gone(tmp_path, scope):
    """ログイン画面への転送・401(セッションが無い)のときは、保存したページを出さずに消す。

    保存したページを出すのは、ネットワークから取れないとき(通信の失敗・時間切れ・5xx)だけ。
    """
    g = _run(tmp_path, scope)["gone"]
    dropped = {"pages": False, "static": True}   # 利用者ごとの保存ページだけを消す(静的ファイルは残す)
    kept = {"pages": True, "static": True}

    # 保存の対象のページ(/a/{id}・/?view=later): 転送・401 はそのまま返し、保存したものは出さない
    assert g["redirect"] == {"status": 0, "body": ""} and g["redirectLeft"] == dropped
    assert g["unauthorized"]["status"] == 401 and "saved-list" not in g["unauthorized"]["body"]
    assert g["unauthorizedLeft"] == dropped
    assert g["visibleRedirect"]["status"] == 303 and g["visibleRedirectLeft"] == dropped
    # 応答が遅いときは保存したものを出すが、あとから転送が届いたら消す
    assert "saved-article" in g["slow"]["body"] and "offline-bar" in g["slow"]["body"]
    assert g["slowLeft"] == dropped
    # ログイン画面そのものが返ったとき、保存の対象でないページの 401
    assert g["login"]["status"] == 200 and "login-form" in g["login"]["body"] and g["loginLeft"] == dropped
    assert g["other401"]["status"] == 401 and g["other401Left"] == dropped

    # 消さない場合(オフラインで読む機能はそのまま)
    assert g["loginRedirectLeft"] == kept
    assert "saved-article" in g["fallback5xx"]["body"] and "offline-bar" in g["fallback5xx"]["body"]
    assert "saved-list" in g["fallbackOffline"]["body"] and "offline-bar" in g["fallbackOffline"]["body"]
    assert g["keptLeft"] == kept
    assert "saved-article" in g["slowOk"]["body"] and g["slowOkLeft"] == kept


def test_static_versions_in_base_html():
    """offline.js も app.js・style.css と同じ ?v= で読み込む(キャッシュ優先なので版が要る)。"""
    html = BASE_HTML.read_text(encoding="utf-8")
    vers = {name: re.search(rf"/static/{re.escape(name)}\?v=(\d+)", html) for name in ("style.css", "offline.js", "app.js")}
    assert all(vers.values()), vers
    assert len({m.group(1) for m in vers.values()}) == 1
