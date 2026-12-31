/* オフラインで読む(PWA): Service Worker の登録と「この端末に保存」。
 * app.js より先に読み込み、app.js からは window.kijiOffline を使う(オフライン中の操作を止める)。
 */
(() => {
  "use strict";
  const ROOT = document.querySelector('meta[name="kiji-root"]')?.content || "";
  const UID = document.querySelector('meta[name="kiji-user"]')?.content || "";
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
  // キャッシュの名前は static/sw.js と同じ規則にする
  const PREFIX = "kiji" + ROOT + ":";
  const STATIC_CACHE = PREFIX + "static";
  const PAGES_PREFIX = PREFIX + "pages-u";
  const PAGES_CACHE = PAGES_PREFIX + UID;
  const LATER_KEY = ROOT + "/?view=later";
  // 保存したページを出す期限(static/sw.js の SAVED_TTL_DAYS と同じ)
  const SAVED_TTL_MS = 30 * 86400 * 1000;
  const ARTICLE_RE = /\/a\/(\d+)$/;
  const OFFLINE_MSG = "オフラインのため操作できません。";
  // Service Worker は HTTPS か localhost でしか使えない(HTTP 直結では navigator.serviceWorker が無い)
  const supported = "serviceWorker" in navigator && "caches" in window;

  // 保存したページ(Service Worker が帯を入れたもの)を表示しているか、端末がオフラインか
  const offlineView = () => !!document.querySelector(".offline-bar:not([data-client])");
  const isOffline = () => offlineView() || navigator.onLine === false;

  // ブラウザの戻る操作などで、オフラインなのに以前の内容が出たときも帯を出す
  const showOfflineBar = () => {
    if (navigator.onLine !== false || document.querySelector(".offline-bar")) return;
    const bar = document.createElement("div");
    bar.className = "offline-bar";
    bar.dataset.client = "1";
    bar.setAttribute("role", "status");
    bar.textContent = "オフラインです(操作はできません)";
    document.body.prepend(bar);
  };
  showOfflineBar();
  window.addEventListener("offline", showOfflineBar);
  window.addEventListener("pageshow", showOfflineBar);
  window.addEventListener("online", () => document.querySelectorAll(".offline-bar[data-client]").forEach((el) => el.remove()));

  let toastTimer = null;
  function toast(text) {
    let el = document.querySelector(".offline-toast");
    if (!el) {
      el = document.createElement("div");
      el.className = "offline-toast";
      el.setAttribute("role", "status");
      document.body.appendChild(el);
    }
    el.textContent = text;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (el.hidden = true), 4000);
  }

  window.kijiOffline = {
    isOffline,
    // オフラインなら知らせて true を返す(app.js の POST の前に呼ぶ)
    block() {
      if (!isOffline()) return false;
      toast(offlineView() ? "オフライン表示のため操作できません。オンラインで開き直してください。" : OFFLINE_MSG);
      return true;
    },
  };

  async function clearAll() {
    if (!supported) return;
    try {
      navigator.serviceWorker.controller?.postMessage({ type: "clear" });
      const names = await caches.keys();
      await Promise.all(names.filter((n) => n.startsWith(PREFIX)).map((n) => caches.delete(n)));
    } catch (err) {
      console.error(err);
    }
  }

  // フォームの送信(POST): ログアウトでは保存したものを消す。オフラインなら送らない
  document.addEventListener(
    "submit",
    async (e) => {
      const f = e.target;
      if (!(f instanceof HTMLFormElement) || (f.getAttribute("method") || "").toLowerCase() !== "post") return;
      let path = "";
      try {
        path = new URL(f.action, location.href).pathname;
      } catch (err) {}
      if (path === ROOT + "/logout") {
        e.preventDefault();
        e.stopPropagation();
        // 消し終わるのを待ちすぎない(Service Worker でも消す)
        await Promise.race([clearAll(), new Promise((r) => setTimeout(r, 2000))]);
        if (navigator.onLine === false) {
          toast("この端末に保存した記事を削除しました。オフラインのためログアウトはできません。");
          return;
        }
        HTMLFormElement.prototype.submit.call(f);
        return;
      }
      if (isOffline()) {
        e.preventDefault();
        e.stopPropagation(); // 確認ダイアログ(js-confirm)も出さない
        window.kijiOffline.block();
      }
    },
    true
  );

  // ログインしていない画面(ログイン画面): ログアウトせずにセッションが切れたときも、共用の端末に
  // 前の利用者が保存したページを残さない(静的ファイルは残す)
  if (supported && !UID) {
    caches
      .keys()
      .then((names) => Promise.all(names.filter((n) => n.startsWith(PAGES_PREFIX)).map((n) => caches.delete(n))))
      .catch((err) => console.error(err));
  }

  if (!supported || !UID) return;

  navigator.serviceWorker.register(ROOT + "/sw.js", { scope: ROOT + "/" }).catch((err) => console.error(err));

  // 同じ端末で利用者が替わったら、前の利用者が保存したものを消す
  caches
    .keys()
    .then((names) =>
      Promise.all(names.filter((n) => n.startsWith(PAGES_PREFIX) && n !== PAGES_CACHE).map((n) => caches.delete(n)))
    )
    .catch((err) => console.error(err));

  function stripCsrf(html) {
    return html
      .replace(/<meta\s+name="csrf-token"[^>]*>/gi, "")
      .replace(/(<input\b[^>]*\bname="csrf"[^>]*\bvalue=")[^"]*(")/gi, "$1$2");
  }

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

  // 自分のページか(取得の途中で別の利用者に替わっていないか)を確かめてから保存する
  async function putPage(cache, key, res) {
    if (!res.ok || res.redirected || res.headers.get("X-Kiji-User") !== UID) throw new Error(`HTTP ${res.status}`);
    await cache.put(key, await stamp(res));
  }

  // 保存してから期限を過ぎていないか(過ぎたものは Service Worker も出さない)
  const isFresh = (res) => {
    const t = Date.parse(res.headers.get("X-Kiji-Saved-At") || "");
    return !isNaN(t) && Date.now() - t < SAVED_TTL_MS;
  };

  // 保存した記事の id(期限切れのものは消して数えない)
  async function savedIds() {
    if (!(await caches.has(PAGES_CACHE))) return null;
    const cache = await caches.open(PAGES_CACHE);
    const ids = new Set();
    for (const k of await cache.keys()) {
      const m = new URL(k.url).pathname.match(ARTICLE_RE);
      if (!m) continue;
      const res = await cache.match(k);
      if (res && isFresh(res)) ids.add(Number(m[1]));
      else await cache.delete(k);
    }
    return ids;
  }

  // このページが使っている CSS・JS・アイコンを保存する(オフラインで保存したページを開いたときに使う)
  async function saveStatic() {
    const cache = await caches.open(STATIC_CACHE);
    const urls = new Set();
    document
      .querySelectorAll('link[rel~="stylesheet"], link[rel~="icon"], link[rel="apple-touch-icon"], link[rel="manifest"], script[src]')
      .forEach((el) => {
        const u = new URL(el.href || el.src, location.href);
        if (u.origin === location.origin) urls.add(u.href);
      });
    const keys = await cache.keys();
    for (const href of urls) {
      const u = new URL(href);
      if (await cache.match(href)) continue;
      try {
        // ブラウザの HTTP キャッシュに古いものがあっても使わない(サーバに確かめてから取得する)
        const res = await fetch(href, { credentials: "same-origin", cache: "no-cache" });
        if (!res.ok) continue;
        for (const k of keys) {
          const ku = new URL(k.url);
          if (ku.pathname === u.pathname && ku.search !== u.search) await cache.delete(k);
        }
        await cache.put(href, res);
      } catch (err) {
        console.error(err);
      }
    }
  }

  async function laterList() {
    const res = await fetch(ROOT + "/api/offline/later", { credentials: "same-origin" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }

  // 読み終えた・外した記事(と上限を超えた記事)を消す
  async function sync(cache, list) {
    const keep = new Set(list.items.map((i) => i.id));
    for (const k of await cache.keys()) {
      const m = new URL(k.url).pathname.match(ARTICLE_RE);
      if (m && !keep.has(Number(m[1]))) await cache.delete(k);
    }
  }

  // 保存した「あとで読む」一覧をオフラインで表示しているとき: 保存していない記事を薄くする
  const laterPage = new URLSearchParams(location.search).get("view") === "later";
  if (laterPage && isOffline()) {
    savedIds().then((ids) => {
      document.querySelectorAll(".row[data-id]").forEach((row) => {
        if (!ids || !ids.has(Number(row.dataset.id))) {
          row.classList.add("is-unsaved");
          row.querySelector("h3")?.insertAdjacentHTML("beforeend", ' <span class="unsaved-tag">未保存</span>');
        }
      });
    });
  }

  // 「あとで読む」一覧の「この端末に保存」
  const tools = document.querySelector(".offline-tools");
  if (!tools) return;
  const btn = tools.querySelector(".js-offline-save");
  const clearBtn = tools.querySelector(".js-offline-clear");
  const status = tools.querySelector(".js-offline-status");
  const setStatus = (t) => (status.textContent = t);

  const showCounts = async (list) => {
    const ids = await savedIds();
    const saved = ids ? list.items.filter((i) => ids.has(i.id)).length : 0;
    const rest = list.items.length - saved;
    let t = `この端末に保存済み ${saved} 件`;
    if (rest) t += `・未保存 ${rest} 件`;
    if (list.total > list.limit) t += `(新しく入れた ${list.limit} 件まで)`;
    setStatus(t);
    btn.hidden = rest === 0;
    btn.textContent = rest ? `この端末に保存(${rest} 件)` : "この端末に保存";
    if (clearBtn) clearBtn.hidden = saved === 0;
    tools.hidden = list.items.length === 0 && saved === 0;
  };

  if (clearBtn) {
    clearBtn.addEventListener("click", async () => {
      clearBtn.disabled = true;
      try {
        await caches.delete(PAGES_CACHE);
        setStatus("この端末に保存した記事を削除しました。");
        clearBtn.hidden = true;
        if (!isOffline()) {
          const list = await laterList();
          await showCounts(list);
        }
      } catch (err) {
        console.error(err);
        setStatus("保存した記事を削除できませんでした。");
      } finally {
        clearBtn.disabled = false;
      }
    });
  }

  if (isOffline()) {
    tools.hidden = false;
    btn.hidden = true;
    savedIds().then((ids) => {
      const n = ids ? ids.size : 0;
      if (clearBtn) clearBtn.hidden = n === 0;
      setStatus(`オフライン表示中です。この端末に保存した ${n} 件の記事を読めます。`);
    });
    return;
  }

  (async () => {
    try {
      const list = await laterList();
      if (await caches.has(PAGES_CACHE)) await sync(await caches.open(PAGES_CACHE), list);
      await showCounts(list);
    } catch (err) {
      console.error(err);
    }
  })();

  btn.addEventListener("click", async () => {
    if (window.kijiOffline.block()) return;
    btn.disabled = true;
    setStatus("保存する記事を確かめています…");
    try {
      const list = await laterList();
      const cache = await caches.open(PAGES_CACHE);
      await sync(cache, list);
      await saveStatic();
      const todo = [];
      for (const it of list.items) {
        const hit = await cache.match(ROOT + "/a/" + it.id);
        if (!hit || !isFresh(hit)) todo.push(it); // 期限切れのものも保存し直す
      }
      let done = 0;
      let failed = 0;
      setStatus(`保存しています… 0 / ${todo.length} 件`);
      const one = async (it) => {
        try {
          // 要約しかない記事は、先に元記事から本文を取得しておく(記事画面で自動で取りにいくのと同じ)
          if (it.needs_full) {
            await fetch(`${ROOT}/api/articles/${it.id}/full`, {
              method: "POST",
              headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
              body: "{}",
              credentials: "same-origin",
            }).catch(() => {});
          }
          // X-Kiji-Offline: まとめて取得するだけなので、サーバ側で既読にしない
          const res = await fetch(`${ROOT}/a/${it.id}`, { credentials: "same-origin", headers: { "X-Kiji-Offline": "1" } });
          await putPage(cache, ROOT + "/a/" + it.id, res);
        } catch (err) {
          console.error(err);
          failed++;
        }
        done++;
        setStatus(`保存しています… ${done} / ${todo.length} 件`);
      };
      // 3 件ずつ並べて取得する
      const queue = [...todo];
      await Promise.all(
        [0, 1, 2].map(async () => {
          while (queue.length) await one(queue.shift());
        })
      );
      // 一覧も保存する(保存した記事だけが入るよう、記事のあとに取得する)
      await putPage(cache, LATER_KEY, await fetch(LATER_KEY, { credentials: "same-origin" }));
      await showCounts(list);
      if (failed) setStatus(status.textContent + `。${failed} 件は保存できませんでした`);
    } catch (err) {
      console.error(err);
      setStatus("保存できませんでした。通信状態を確かめて、もう一度お試しください。");
    } finally {
      btn.disabled = false;
    }
  });
})();
