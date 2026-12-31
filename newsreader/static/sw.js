/* kiji の Service Worker: 「あとで読む」の記事をこの端末に保存し、電波がない場所でも読めるようにする。
 *
 * キャッシュ(名前の頭に "kiji" + 接頭辞 + ":" を付け、同じオリジンの別のアプリと区別する)
 * - static     : style.css・app.js・アイコンなど(URL ごとに保存し、版(?v=)が変わったら古いものを消す)。
 *                ?v= 付きはキャッシュ優先、?v= の無いもの(アイコン・manifest など)はキャッシュを出しつつ
 *                裏で取り直す(古いものが残り続けないように)。
 * - pages-u<ID>: 利用者 ID ごとの、保存した記事ページ(/a/{id})と「あとで読む」一覧(/?view=later)。
 *                作るのはページ側(static/offline.js の「この端末に保存」)。ここではオンラインで開いたときに
 *                中身を新しくし、オフラインのときに表示する。保存から SAVED_TTL_DAYS 日を過ぎたものは出さない。
 * ページの取得はネットワーク優先。POST・/api/・ログイン・設定・管理画面はキャッシュしない。
 * 保存したページを出すのは、ネットワークから取れないとき(通信の失敗・時間切れ・5xx)だけ。サーバーがログイン画面へ
 * 転送したとき・401 を返したとき(セッションが無い)は、保存したページを出さずに消す(sessionGone)。
 */
"use strict";

const SCOPE_PATH = new URL(self.registration.scope).pathname; // 例 "/" や "/kiji/"
const ROOT = SCOPE_PATH.replace(/\/$/, ""); // 例 "" や "/kiji"
const PREFIX = "kiji" + ROOT + ":";
const STATIC_CACHE = PREFIX + "static";
const PAGES_PREFIX = PREFIX + "pages-u";
const LATER_KEY = ROOT + "/?view=later";
// 保存したページでも、ネットワークの応答をこれ以上は待たずに保存したものを出す(電波が弱い場所向け)
const NETWORK_TIMEOUT_MS = 10000;
// 保存したページを出す期限(オンラインで開くか保存し直すと延びる)。共用の端末で、ログアウトせずに
// セッションが切れたまま残った前の利用者のページを、いつまでも出さないようにする
const SAVED_TTL_DAYS = 30;
// ?v= の無い静的ファイルを裏で取り直す間隔(同じファイルを何度も取り直さない)
const REVALIDATE_MS = 5 * 60 * 1000;
const revalidatedAt = new Map();

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("message", (event) => {
  // ページから「全部消して」(ログアウトなど)
  if (event.data && event.data.type === "clear") event.waitUntil(clearAll());
});

async function clearAll() {
  const names = await caches.keys();
  await Promise.all(names.filter((n) => n.startsWith(PREFIX)).map((n) => caches.delete(n)));
}

// 別の利用者の保存ページを消す(同じ端末で利用者が替わったとき)
async function dropOtherUsers(uid) {
  const names = await caches.keys();
  await Promise.all(
    names.filter((n) => n.startsWith(PAGES_PREFIX) && n !== PAGES_PREFIX + uid).map((n) => caches.delete(n))
  );
}

// 利用者ごとの保存ページをすべて消す(静的ファイルは残す)
async function dropAllPages() {
  const names = await caches.keys();
  await Promise.all(names.filter((n) => n.startsWith(PAGES_PREFIX)).map((n) => caches.delete(n)));
}

// セッションが無い(ログアウトした・切れた・無効にされた)ときの応答か。
// 保存の対象のページ(/a/{id}・/?view=later)は、ログインしていればそのまま表示するページなので、転送が返るのは
// ログイン画面(またはパスワードの変更)へ送られるときだけ。画面遷移の要求は転送を追わない(redirect: "manual")ため、
// 転送は行き先の見えない "opaqueredirect" として届く。401 はログインが必要なときの応答
const REDIRECT_STATUS = [301, 302, 303, 307, 308];
function sessionGone(res) {
  return res.type === "opaqueredirect" || res.redirected || REDIRECT_STATUS.includes(res.status) || res.status === 401;
}

async function userPagesCache() {
  const names = (await caches.keys()).filter((n) => n.startsWith(PAGES_PREFIX));
  // 利用者が替わったときはページ側と応答の目印(X-Kiji-User)で消すので、通常は 1 つだけ
  return names.length === 1 ? caches.open(names[0]) : null;
}

// アプリの中のパス(接頭辞を除く)
function appPath(url) {
  return url.pathname.startsWith(SCOPE_PATH) ? "/" + url.pathname.slice(SCOPE_PATH.length) : null;
}

// 保存の対象になるページなら、キャッシュのキー(クエリを除いた URL)を返す。
// 一覧は、ちょうど「?view=later」(1 ページ目、ほかの条件なし)のときだけ。2 ページ目・フォルダ・お知らせ(msg=)
// 付きなどで保存した一覧を上書きしない
function pageKey(url) {
  const p = appPath(url);
  if (p === null) return null;
  if (/^\/a\/\d+$/.test(p)) return ROOT + p;
  if (p === "/" && url.search === "?view=later") return LATER_KEY;
  return null;
}

// キャッシュしないページ(ログイン・設定・管理画面など)
function isPrivatePage(url) {
  const p = appPath(url);
  return p === null || /^\/(login|logout|password|settings|admin|api)(\/|$)/.test(p);
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return; // 外部の画像などは扱わない(保存もしない)
  const p = appPath(url);
  if (p === null) return;

  if (req.method !== "GET") {
    // ログアウト: 応答を待たずに、この端末に保存したものを消す
    if (req.method === "POST" && p === "/logout") event.waitUntil(clearAll());
    return; // POST はキャッシュしない
  }
  if (p.startsWith("/static/") || p === "/favicon.ico") {
    // 静的ファイルを直接開いたとき(navigate)はそのまま(navigate の要求は fetch の init を付けて作り直せない)
    if (p === "/static/sw.js" || req.mode === "navigate") return;
    event.respondWith(url.searchParams.has("v") ? staticFirst(event, req, url) : staticRevalidate(event, req, url));
    return;
  }
  if (req.mode !== "navigate") return; // fetch() による取得(/api/ など)はそのまま
  if (isPrivatePage(url)) {
    event.respondWith(plainPage(event, req, p));
    return;
  }
  const key = pageKey(url);
  event.respondWith(key ? savedPage(event, req, key) : plainPage(event, req, p));
});

// 保存の対象でないページ: ネットワークからそのまま返す(取れなければオフラインの案内)。
// セッションが無いと分かる応答なら、利用者ごとの保存ページを消す(共用の端末に前の利用者のページを残さない)。
// - 401(ログインが必要)
// - ログイン画面そのもの(200)。ログインしていればサーバーは一覧へ転送するので、画面が返るのはログインして
//   いないとき。ページ側(static/offline.js)でも消すが、JS が動く前に閉じられても残らないよう、ここでも消す
async function plainPage(event, req, p) {
  let res;
  try {
    res = await fetch(req);
  } catch (err) {
    return offlinePage();
  }
  const loggedOut = res.status === 401 || (p === "/login" && res.status === 200 && !res.redirected);
  if (loggedOut) event.waitUntil(dropAllPages().catch(() => {}));
  return res;
}

// 静的ファイルを取得して保存し、同じファイルの別の版(?v= 違い)を消す。
// ブラウザの HTTP キャッシュに古いものがあっても使わないよう、サーバに確かめてから取得する(no-cache)
async function fetchStatic(event, req, url) {
  const res = await fetch(req, { cache: "no-cache" });
  if (res.ok && res.type === "basic") {
    const copy = res.clone();
    event.waitUntil(
      (async () => {
        const cache = await caches.open(STATIC_CACHE);
        for (const k of await cache.keys()) {
          const ku = new URL(k.url);
          if (ku.pathname === url.pathname && ku.search !== url.search) await cache.delete(k);
        }
        await cache.put(req, copy);
      })().catch(() => {})
    );
  }
  return res;
}

// ?v= 付きの静的ファイル: キャッシュ優先(版が変われば URL が変わる)。無ければ取得して保存する
async function staticFirst(event, req, url) {
  const hit = await (await caches.open(STATIC_CACHE)).match(req);
  return hit || fetchStatic(event, req, url);
}

// ?v= の無い静的ファイル: 保存したものがあればそれを出し、裏で取り直す(次から新しいものになる)。
// 無ければネットワークから取得する
async function staticRevalidate(event, req, url) {
  const hit = await (await caches.open(STATIC_CACHE)).match(req);
  if (!hit) return fetchStatic(event, req, url);
  const last = revalidatedAt.get(url.href) || 0;
  if (Date.now() - last >= REVALIDATE_MS) {
    revalidatedAt.set(url.href, Date.now());
    event.waitUntil(fetchStatic(event, req, url).catch(() => {}));
  }
  return hit;
}

// 保存してから期限(SAVED_TTL_DAYS 日)を過ぎていないか
function isFresh(res) {
  const t = Date.parse(res.headers.get("X-Kiji-Saved-At") || "");
  return !isNaN(t) && Date.now() - t < SAVED_TTL_DAYS * 86400 * 1000;
}

// 保存したページ(期限切れのものは消して null)
async function savedCopy(key) {
  const cache = await userPagesCache();
  const cached = cache && (await cache.match(key));
  if (!cached) return null;
  if (isFresh(cached)) return cached;
  await cache.delete(key);
  return null;
}

// 保存対象のページ: ネットワーク優先。取れたら(保存済みなら)保存し直す。
// 取れない(通信の失敗・時間切れ・プロキシなどの 5xx)ときは保存したものを出す。
// ログイン画面への転送・401(セッションが無い)のときは、保存したものを出さずに消し、応答をそのまま返す
async function savedPage(event, req, key) {
  let timer;
  const network = fetch(req);
  const timeout = new Promise((resolve) => {
    timer = setTimeout(resolve, NETWORK_TIMEOUT_MS, null);
  });
  try {
    const res = await Promise.race([network, timeout]);
    if (res) {
      clearTimeout(timer);
      if (sessionGone(res)) {
        await dropAllPages().catch(() => {});
        return res;
      }
      if (res.status >= 500) {
        const cached = await savedCopy(key).catch(() => null);
        if (cached) return withOfflineBar(cached);
        return res;
      }
      event.waitUntil(refresh(key, res.clone()).catch(() => {}));
      return res;
    }
  } catch (err) {
    clearTimeout(timer);
  }
  // 時間切れのあとで失敗しても、ここでは扱わない。あとから届いた応答でセッションが無いと分かったら、
  // 保存したページを消す(次からは出さない)
  event.waitUntil(network.then((res) => (sessionGone(res) ? dropAllPages() : undefined)).catch(() => {}));
  const cached = await savedCopy(key);
  if (cached) return withOfflineBar(cached);
  // 時間切れでも保存したものが無ければ、ネットワークを待ち続ける
  return network.catch(() => offlinePage());
}

async function refresh(key, res) {
  const uid = res.headers.get("X-Kiji-User");
  if (!res.ok || res.type !== "basic" || res.redirected || !uid) return;
  await dropOtherUsers(uid);
  const name = PAGES_PREFIX + uid;
  if (!(await caches.has(name))) return; // この端末に保存していない利用者
  const cache = await caches.open(name);
  // 一覧はいつでも、記事は保存済みのものだけを新しくする
  if (key !== LATER_KEY && !(await cache.match(key))) return;
  await cache.put(key, await stamp(res));
}

// キャッシュに CSRF トークンを残さない(共用端末で Cache Storage を読まれても CSRF 値が漏れないように)
function stripCsrf(html) {
  return html
    .replace(/<meta\s+name="csrf-token"[^>]*>/gi, "")
    .replace(/(<input\b[^>]*\bname="csrf"[^>]*\bvalue=")[^"]*(")/gi, "$1$2");
}

// 保存した時刻を付けた応答にする
async function stamp(res) {
  const headers = new Headers(res.headers);
  headers.set("X-Kiji-Saved-At", new Date().toISOString());
  const ctype = (headers.get("Content-Type") || "").toLowerCase();
  if (ctype.includes("text/html")) {
    headers.delete("Content-Length");
    return new Response(stripCsrf(await res.text()), { status: res.status, statusText: res.statusText, headers });
  }
  return new Response(await res.blob(), { status: res.status, statusText: res.statusText, headers });
}

function formatTime(iso) {
  const d = new Date(iso || "");
  if (isNaN(d)) return "";
  const z = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}/${z(d.getMonth() + 1)}/${z(d.getDate())} ${z(d.getHours())}:${z(d.getMinutes())}`;
}

const escapeHtml = (s) =>
  String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

// 保存したページの上部に「オフライン表示」の帯を入れる
async function withOfflineBar(cached) {
  const html = await cached.text();
  const saved = formatTime(cached.headers.get("X-Kiji-Saved-At"));
  const bar =
    `<div class="offline-bar" role="status" data-saved-at="${escapeHtml(cached.headers.get("X-Kiji-Saved-At") || "")}">` +
    `オフライン表示(${escapeHtml(saved)} に保存)</div>`;
  const headers = new Headers(cached.headers);
  headers.delete("Content-Length");
  return new Response(html.replace(/<body[^>]*>/i, (m) => m + bar), { status: 200, headers });
}

// 保存していないページをオフラインで開いたとき
async function offlinePage() {
  const cache = await userPagesCache();
  const items = [];
  let hasLater = false;
  if (cache) {
    for (const k of await cache.keys()) {
      const path = new URL(k.url).pathname;
      const isLater = k.url.endsWith("/?view=later");
      if (!isLater && !/\/a\/\d+$/.test(path)) continue;
      const res = await cache.match(k);
      if (!res) continue;
      if (!isFresh(res)) {
        await cache.delete(k); // 期限切れ
        continue;
      }
      if (isLater) {
        hasLater = true;
        continue;
      }
      const m = (await res.text()).match(/<title>([\s\S]*?)<\/title>/i);
      // テンプレートでエスケープ済みの文字列を、いったん戻してからエスケープし直す
      const title = m
        ? m[1]
            .replace(/\s*·\s*kiji\s*$/, "")
            .replace(/&#39;/g, "'")
            .replace(/&#34;|&quot;/g, '"')
            .replace(/&lt;/g, "<")
            .replace(/&gt;/g, ">")
            .replace(/&amp;/g, "&")
        : path;
      items.push(`<li><a href="${escapeHtml(path)}">${escapeHtml(title)}</a></li>`);
    }
  }
  let css = "";
  const st = await caches.open(STATIC_CACHE);
  for (const k of await st.keys()) {
    if (new URL(k.url).pathname === ROOT + "/static/style.css") css = k.url;
  }
  const body = items.length
    ? `<p>この端末に保存した「あとで読む」の記事(${items.length} 件)は読めます。</p>` +
      (hasLater ? `<p><a class="btn" href="${escapeHtml(LATER_KEY)}">保存した「あとで読む」一覧を開く</a></p>` : "") +
      `<ul class="offline-list">${items.join("")}</ul>`
    : `<p>この端末に保存した記事はありません。オンラインのときに「あとで読む」の一覧で「この端末に保存」を押すと、電波がない場所でも読めます。</p>`;
  const html = `<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow"><meta name="color-scheme" content="light dark">
<title>オフライン · kiji</title>${css ? `<link rel="stylesheet" href="${escapeHtml(css)}">` : ""}</head>
<body><div class="offline-bar" role="status">オフラインです</div>
<main class="offline-page"><h1>オフラインです</h1><p>このページはこの端末に保存されていないため、表示できません。</p>${body}</main>
</body></html>`;
  return new Response(html, {
    status: 503,
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-store",
      "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'none'; base-uri 'none'",
    },
  });
}
