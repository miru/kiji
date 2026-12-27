(() => {
  "use strict";
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
  // サブパス(例 /kiji)配下に置いたときの接頭辞。ルート配下なら空文字
  const ROOT = document.querySelector('meta[name="kiji-root"]')?.content || "";

  async function post(url, body) {
    // オフライン(保存したページの表示中を含む)なら送らずに知らせる(static/offline.js)
    if (window.kijiOffline && window.kijiOffline.block()) throw new Error("offline");
    const res = await fetch(ROOT + url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf || "" },
      body: JSON.stringify(body || {}),
      credentials: "same-origin",
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }

  function applyState(container, state) {
    container.querySelectorAll(".js-feedback").forEach((b) => {
      const v = Number(b.dataset.value);
      const on = state.feedback === v;
      b.classList.toggle("on", on);
      b.classList.toggle("neg", on && v === -1);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
    const star = container.querySelector(".js-star");
    if (star) {
      star.classList.toggle("on", state.starred);
      star.classList.toggle("saved", state.starred);
      star.setAttribute("aria-pressed", state.starred ? "true" : "false");
      star.title = state.starred ? "あとで読むから外す" : "あとで読む";
    }
  }

  // サイドバーの件数(0 件なら消す)
  const setCount = (a, n) => {
    let c = a.querySelector(".count");
    if (n > 0) {
      if (!c) {
        c = document.createElement("span");
        c.className = "count";
        a.appendChild(c);
      }
      c.textContent = String(n);
    } else if (c) {
      c.remove();
    }
  };

  // 「あとで読む」の一覧(これから読む・読み終えた)を表示しているか
  const laterView = new URLSearchParams(location.search).get("view");
  const inLaterList = laterView === "later" || laterView === "later_done";

  // 興味あり / 興味なし / あとで読む / 読み終えた
  document.addEventListener("click", async (e) => {
    const fb = e.target.closest(".js-feedback");
    const star = e.target.closest(".js-star");
    const done = e.target.closest(".js-later-done");
    if (!fb && !star && !done) return;
    e.preventDefault();
    const box = (fb || star || done).closest(".actions");
    const id = box.dataset.id;
    let payload;
    if (fb) {
      const v = Number(fb.dataset.value);
      payload = { feedback: fb.classList.contains("on") ? 0 : v };
    } else if (star) {
      payload = { starred: !star.classList.contains("on") };
    } else {
      payload = { later_done: !done.classList.contains("on") };
    }
    try {
      const state = await post(`/api/articles/${id}/state`, payload);
      document.querySelectorAll(`.actions[data-id="${id}"]`).forEach((c) => applyState(c, state));
      const card = box.closest(".pick, .row");
      if (payload.feedback === -1 && card) card.classList.add("is-dropped");
      if (typeof state.later_count === "number") {
        document.querySelectorAll("a[data-later]").forEach((a) => setCount(a, state.later_count));
      }
      // あとで読むの一覧では、外した記事・読み終えた記事を薄くする(押し直せば戻る)
      if (inLaterList && card && (star || done)) {
        const gone = !state.starred || (laterView === "later" ? state.later_done : !state.later_done);
        card.classList.toggle("is-dropped", gone);
        if (done) {
          done.classList.toggle("on", state.later_done);
          done.setAttribute("aria-pressed", state.later_done ? "true" : "false");
        }
      }
      // 記事画面: あとで読むから外したら、まとめ読みの案内を隠す
      if (star) {
        document.querySelectorAll(".later-bar, .later-tag").forEach((el) => (el.hidden = !state.starred));
      }
    } catch (err) {
      console.error(err);
    }
  });

  // 一覧に戻る
  // document.referrer には頼らない(直接開いた記事や、再読み込みした記事でも同じ動きにするため)。
  // 一覧で記事を開くときに一覧の URL を覚えておき、記事画面ではブラウザの「戻る」と同じ動き
  // (一覧のスクロール位置が戻る)をする。直接開いた記事では、最後に見た一覧(なければホーム)へ移動する。
  const LIST_KEY = "kiji:list";
  if (document.querySelector(".main .rows, .main .picks, .main .vuln-list")) {
    try {
      sessionStorage.setItem(LIST_KEY, location.pathname + location.search);
    } catch (err) {}
    document.addEventListener("click", (e) => {
      // 新しいタブで開く操作(修飾キー付き)は対象外
      if (!e.target.closest(`a[href^="${ROOT}/a/"]`) || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      try {
        sessionStorage.setItem(LIST_KEY + ":opened", location.pathname + location.search);
      } catch (err) {}
    });
  }
  const backLinks = document.querySelectorAll(".js-back");
  if (backLinks.length) {
    let fromList = history.state && history.state.kijiFromList;
    try {
      const opened = sessionStorage.getItem(LIST_KEY + ":opened");
      sessionStorage.removeItem(LIST_KEY + ":opened");
      if (opened && !fromList) {
        fromList = opened;
        history.replaceState({ ...(history.state || {}), kijiFromList: opened }, "");
      }
      const last = sessionStorage.getItem(LIST_KEY);
      backLinks.forEach((a) => a.setAttribute("href", fromList || last || ROOT + "/"));
    } catch (err) {}
    backLinks.forEach((a) =>
      a.addEventListener("click", (e) => {
        if (fromList && history.length > 1) {
          e.preventDefault();
          history.back();
        }
      })
    );
  }

  // 要素が表す記事の id。同じニュースをまとめた行・脆弱性まとめは data-ids(未読の記事すべて)、ほかは data-id
  const idsOf = (el) =>
    el.dataset.ids !== undefined
      ? el.dataset.ids.split(",").filter(Boolean).map(Number)
      : el.dataset.id
        ? [Number(el.dataset.id)]
        : [];

  // スクロールで既読にする記事の見張りに加える(続きを読み込んで足した行に使う。スクロール既読がオフなら何もしない)
  let watchForRead = () => {};
  // 見張りを始める(「戻る」で開き直したときは、読んでいた位置に戻し終えてから。下の restore)
  let startReadWatch = () => {};

  // まとめて既読にして、一覧を開き直す。/api/mark-read は 1 回 500 件までなので分けて送る
  const markAndReload = async (button, ids) => {
    if (!ids.length) return;
    button.disabled = true;
    try {
      for (let i = 0; i < ids.length; i += 500) await post("/api/mark-read", { ids: ids.slice(i, i + 500) });
      location.reload();
    } catch (err) {
      console.error(err);
      button.disabled = false;
    }
  };

  // 表示中の記事を既読にする(続きを読み込んで足した記事と、まとめた「ほか N 件」の記事も含める)
  document.querySelector(".js-mark-page")?.addEventListener("click", (e) => {
    markAndReload(e.currentTarget, [...new Set([...document.querySelectorAll(".row[data-id], .pick[data-id]")].flatMap(idsOf))]);
  });

  // 一覧の「ほか N 件」のまとめて既読 / 脆弱性まとめ: この日を既読にする / 未読ダイジェスト: このトピック・
  // このフォルダを既読にする(続きの読み込みで後から足した行のボタンでも動くよう、document で受ける)
  document.addEventListener("click", (e) => {
    const b = e.target.closest(".js-mark-ids");
    if (b) markAndReload(b, idsOf(b));
  });

  // スクロールで既読: 画面に表示された記事が、スクロールで画面上端(固定ヘッダーの下端)より上に出たら既読にする。
  // 一度も十分に表示されなかった記事(読み込み時にすでに上にあった記事など)は対象にしない。
  const scrollMain = document.querySelector('.main[data-scroll-read="1"]');
  if (scrollMain && "IntersectionObserver" in window) {
    const topbar = document.querySelector(".topbar");
    const topOffset = topbar ? Math.round(topbar.getBoundingClientRect().height) : 0;
    const seen = new WeakSet();
    const pending = new Set();
    let timer = null;

    const updateCounts = (unread, vulnUnread) => {
      const v = document.querySelector(".sidebar a[data-vuln]");
      if (v && typeof vulnUnread === "number") setCount(v, vulnUnread);
      if (!unread) return;
      document.querySelectorAll(".side-folders a[data-folder]").forEach((a) => {
        const n = unread[a.dataset.folder];
        if (n === undefined) return;
        setCount(a, n);
      });
    };

    const flush = (leaving) => {
      clearTimeout(timer);
      timer = null;
      if (!pending.size) return;
      const ids = [...pending];
      pending.clear();
      const body = JSON.stringify({ ids, counts: !leaving });
      const req = fetch(ROOT + "/api/mark-read", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf || "" },
        body,
        credentials: "same-origin",
        keepalive: !!leaving,
      });
      if (leaving) return;
      req
        .then((res) => (res.ok ? res.json() : Promise.reject(new Error(`HTTP ${res.status}`))))
        .then((r) => updateCounts(r.unread, r.vuln_unread))
        .catch((err) => {
          console.error(err);
          ids.forEach((id) => pending.add(id)); // 次の機会に送り直す
        });
    };

    const observer = new IntersectionObserver(
      (entries) => {
        for (const e of entries) {
          const el = e.target;
          const visibleEnough =
            e.intersectionRatio >= 0.6 || e.intersectionRect.height >= Math.min(160, e.rootBounds?.height || 160);
          if (e.isIntersecting && visibleEnough) {
            seen.add(el);
          } else if (!e.isIntersecting && seen.has(el) && e.rootBounds && e.boundingClientRect.bottom <= e.rootBounds.top + 1) {
            observer.unobserve(el);
            el.classList.add("is-read");
            idsOf(el).forEach((id) => pending.add(id));
            if (!timer) timer = setTimeout(() => flush(false), 1200);
          }
        }
      },
      { rootMargin: `-${topOffset}px 0px 0px 0px`, threshold: [0, 0.6, 1] }
    );
    // まとめた行は、代表が既読でもほかに未読の記事があれば(data-ids あり)対象にする
    const READ_TARGETS =
      ".pick[data-id]:not(.is-read), .row[data-id]:not(.is-read), .pick[data-ids], .row[data-ids], .vuln-item[data-ids]:not(.is-read)";
    startReadWatch = () => {
      scrollMain.querySelectorAll(READ_TARGETS).forEach((el) => observer.observe(el));
      watchForRead = (el) => {
        if (el.matches(READ_TARGETS)) observer.observe(el);
      };
    };
    // 記事を開いたりタブを閉じたりする前に、まだ送っていない分を送る
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden") flush(true);
    });
    window.addEventListener("pagehide", () => flush(true));
  }

  // 確認ダイアログ付きフォーム
  document.querySelectorAll("form.js-confirm").forEach((f) =>
    f.addEventListener("submit", (e) => {
      if (!window.confirm(f.dataset.confirm || "実行しますか?")) e.preventDefault();
    })
  );

  // 送信に時間がかかるフォーム(フィードを探す など): 送信中はボタンを「探しています…」にする
  document.querySelectorAll("form.js-busy").forEach((f) =>
    f.addEventListener("submit", () => {
      const btn = f.querySelector("button[type=submit], button:not([type])");
      if (!btn) return;
      btn.dataset.label = btn.textContent;
      btn.textContent = f.dataset.busy || "処理しています…";
      btn.disabled = true;
    })
  );
  // 戻るボタンで戻ったとき(ページがキャッシュから表示されたとき)はボタンを元に戻す
  window.addEventListener("pageshow", () =>
    document.querySelectorAll("form.js-busy button[data-label]").forEach((btn) => {
      btn.textContent = btn.dataset.label;
      btn.disabled = false;
      delete btn.dataset.label;
    })
  );

  // 本文の取得と日本語訳
  const reader = document.querySelector(".reader");
  if (reader) {
    const btn = reader.querySelector(".js-load-full");
    const status = reader.querySelector(".js-full-status");
    const content = reader.querySelector(".js-content");
    const tbtn = reader.querySelector(".js-translate");
    const h1 = reader.querySelector(".js-title");
    const origTitle = reader.querySelector(".js-orig-title");
    let showingTranslation = false;
    let originalHtml = null;
    let translatedHtml = null;

    const resetTranslation = () => {
      // 本文が入れ替わったので、以前の翻訳は使わない
      showingTranslation = false;
      translatedHtml = null;
      if (tbtn) {
        tbtn.dataset.cached = "0";
        tbtn.textContent = "日本語に翻訳";
      }
    };

    const load = async (auto) => {
      btn.disabled = true;
      status.textContent = "元記事から本文を取得しています…";
      try {
        const r = await post(`/api/articles/${reader.dataset.id}/full`);
        if (r.ok) {
          content.innerHTML = r.html; // サーバ側で無害化済み
          resetTranslation();
          btn.hidden = true;
          status.textContent = "元記事から本文を取得して表示しています";
          reader.dispatchEvent(new CustomEvent("kiji:full", { detail: { ok: true } }));
        } else {
          status.textContent = r.message;
          btn.disabled = false;
          if (auto) btn.hidden = true;
          reader.dispatchEvent(new CustomEvent("kiji:full", { detail: { ok: false } }));
        }
      } catch (err) {
        status.textContent = "取得に失敗しました。";
        btn.disabled = false;
        reader.dispatchEvent(new CustomEvent("kiji:full", { detail: { ok: false } }));
      }
    };
    btn?.addEventListener("click", () => load(false));

    const toggleTranslation = async () => {
      if (showingTranslation) {
        content.innerHTML = originalHtml;
        showingTranslation = false;
        tbtn.textContent = "翻訳を表示";
        status.textContent = "";
        return;
      }
      if (!translatedHtml) {
        tbtn.disabled = true;
        status.textContent = "日本語に翻訳しています…(長い記事は 1 分ほどかかります)";
        let r;
        try {
          r = await post(`/api/articles/${reader.dataset.id}/translate`);
        } catch (err) {
          status.textContent = "翻訳に失敗しました。";
          tbtn.disabled = false;
          return;
        }
        tbtn.disabled = false;
        if (!r.ok) {
          status.textContent = r.message;
          return;
        }
        translatedHtml = r.html; // サーバ側で無害化済み
        if (r.title_ja && h1) h1.dataset.ja = r.title_ja;
        reader.dataset.truncated = r.truncated ? "1" : "0";
        reader.dataset.provider = r.provider_label || "";
      }
      originalHtml = content.innerHTML;
      content.innerHTML = translatedHtml;
      showingTranslation = true;
      tbtn.textContent = "原文を表示";
      if (h1 && h1.dataset.ja) {
        h1.textContent = h1.dataset.ja;
        if (origTitle) origTitle.hidden = false;
      }
      const by = reader.dataset.provider ? `${reader.dataset.provider} による` : "";
      status.textContent =
        reader.dataset.truncated === "1"
          ? `${by}日本語訳です(長い記事のため前半のみ)`
          : `${by}日本語訳を表示しています`;
    };
    tbtn?.addEventListener("click", toggleTranslation);

    (async () => {
      if (window.kijiOffline && window.kijiOffline.isOffline()) return; // オフラインでは取りにいかない
      // フィードの要約が短いときは自動で本文を取りにいく
      if (btn && reader.dataset.hasFull === "0" && reader.dataset.fullFailed === "0" && Number(reader.dataset.summaryLen) < 600) {
        await load(true);
      }
      // 設定で「本文も自動で翻訳」がオンなら、本文がそろってから翻訳する
      if (tbtn && !tbtn.disabled && reader.dataset.autoTranslate === "1") {
        await toggleTranslation();
      }
    })();
  }

  // 記事の要点(AI): 本文の上に日本語 3 行の要点を出す。要点は必ずテキストとして入れる(HTML として扱わない)
  const sumReader = document.querySelector(".reader");
  const sumBtn = sumReader?.querySelector(".js-summary");
  const sumBox = sumReader?.querySelector(".js-summary-box");
  if (sumReader && sumBtn && sumBox) {
    const list = sumBox.querySelector(".js-summary-list");
    const st = sumBox.querySelector(".js-summary-status");
    let loaded = false;
    let busy = false;
    let waitFull = false;
    const setOpen = (open) => {
      sumBox.hidden = !open;
      sumBtn.setAttribute("aria-expanded", open ? "true" : "false");
      sumBtn.textContent = open && loaded ? "要点を隠す" : "要点(AI)";
    };
    const request = async () => {
      if (busy) return;
      busy = true;
      waitFull = false;
      sumBtn.disabled = true;
      list.hidden = true;
      sumBox.classList.add("is-loading");
      st.textContent = "AI が要点をまとめています…";
      setOpen(true);
      try {
        const r = await post(`/api/articles/${sumReader.dataset.id}/summary`);
        if (r.ok && Array.isArray(r.points)) {
          list.replaceChildren(
            ...r.points.map((p) => {
              const li = document.createElement("li");
              li.textContent = String(p);
              return li;
            })
          );
          list.hidden = false;
          loaded = true;
          st.textContent = r.truncated ? "長い記事のため、前半の本文からまとめました。" : "";
        } else {
          st.textContent = r.message || "要点をまとめられませんでした。";
        }
      } catch (err) {
        st.textContent = "要点をまとめられませんでした(通信エラー)。しばらくしてから試してください。";
      } finally {
        busy = false;
        sumBtn.disabled = false;
        sumBox.classList.remove("is-loading");
        setOpen(true);
      }
    };
    sumBtn.addEventListener("click", () => {
      if (loaded) setOpen(sumBox.hidden);
      else request();
    });
    // 本文を取得し直したら、表示中(または取得待ち)なら新しい本文でまとめ直す
    sumReader.addEventListener("kiji:full", (e) => {
      if (e.detail?.ok) loaded = false;
      if (waitFull || (!sumBox.hidden && e.detail?.ok)) request();
    });
    // 設定で「要点を自動で表示」がオンなら開いたときにまとめる。本文を自動で取りにいく記事は、取得を待ってから
    if (sumReader.dataset.autoSummary === "1") {
      const autoFull = !!sumReader.querySelector(".js-load-full:not([hidden])") &&
        sumReader.dataset.hasFull === "0" && sumReader.dataset.fullFailed === "0" &&
        Number(sumReader.dataset.summaryLen) < 600;
      if (autoFull) {
        waitFull = true;
        setTimeout(() => waitFull && request(), 30000);
      } else {
        request();
      }
    }
  }

  // Web で見つけたおすすめ: 開いた記事を薄くし、× で表示しないようにする
  document.addEventListener("click", (e) => {
    const open = e.target.closest(".js-wopen");
    const dismiss = e.target.closest(".js-wdismiss");
    const card = (open || dismiss)?.closest(".wpick[data-wid]");
    if (!card) return;
    const id = card.dataset.wid;
    if (open) {
      card.classList.add("is-read");
      post(`/api/web-picks/${id}/open`).catch((err) => console.error(err));
      return; // リンクは新しいタブでそのまま開く
    }
    e.preventDefault();
    card.classList.add("is-dropped");
    post(`/api/web-picks/${id}/dismiss`)
      .then(() => card.remove())
      .catch((err) => {
        console.error(err);
        card.classList.remove("is-dropped");
      });
  });

  // --- digest --- 未読ダイジェストの作成中: 終わるまで状態を確かめ、終わったらページを読み直す
  const digestBox = document.querySelector("[data-digest-running]");
  if (digestBox && /^\d+$/.test(digestBox.dataset.digestRunning)) {
    const id = digestBox.dataset.digestRunning;
    const progress = digestBox.querySelector(".js-digest-progress");
    const started = Date.now();
    let wait = 3000;
    const poll = async () => {
      try {
        const res = await fetch(`${ROOT}/api/digest/${id}/status`, { credentials: "same-origin" });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const st = await res.json();
        if (!st.running) {
          location.replace(`${ROOT}/digest?id=${id}`);
          return;
        }
        if (progress && st.total) progress.textContent = `(${st.done}/${st.total} フォルダ)`;
      } catch (err) {
        console.error(err);
      }
      wait = Math.min(wait * 1.2, 10000);
      // 1 時間たっても終わらなければ、サーバーが中断とみなしているので、読み直して結果を出す
      if (Date.now() - started < 60 * 60 * 1000) setTimeout(poll, wait);
      else location.reload();
    };
    setTimeout(poll, wait);
  }

  // Web 検索中: 終わるまで状態を確かめ、終わったら欄だけを差し替える(ページの再読み込みはしない)
  const webSection = document.querySelector('#web-picks[data-running="1"]');
  if (webSection) {
    const started = Date.now();
    let wait = 4000;
    const poll = async () => {
      try {
        const res = await fetch(ROOT + "/api/web-picks/status", { credentials: "same-origin" });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const st = await res.json();
        if (!st.running) {
          const html = await fetch(ROOT + "/web-picks/section", { credentials: "same-origin" });
          if (html.ok) {
            const box = document.getElementById("web-picks");
            if (box) box.outerHTML = await html.text();
          }
          return;
        }
      } catch (err) {
        console.error(err);
      }
      // 長くかかるときは間隔を広げ、15 分で諦める(次にページを開いたときに状態が分かる)
      wait = Math.min(wait * 1.3, 15000);
      if (Date.now() - started < 15 * 60 * 1000) setTimeout(poll, wait);
    };
    setTimeout(poll, wait);
  }

  // キーボード操作: j/k で移動、o/Enter で開く、s であとで読む
  // (行は続きの読み込みで増えるので、キーを押すたびに数え直す。足すのは一覧の下なので、今の位置はずれない)
  // まだ選んでいないときと、選んだ記事がスクロールで画面の外に出たときは、いま画面に見えている記事から始める
  let rows = [];
  let idx = -1;
  let movedAt = 0;
  const barBottom = () => document.querySelector(".topbar")?.getBoundingClientRect().bottom || 0;
  const onScreen = (el) => {
    const r = el.getBoundingClientRect();
    return r.bottom > barBottom() && r.top < window.innerHeight;
  };
  const moveRow = (step) => {
    // 続けて押したときは、滑らかなスクロールの途中で画面の外にあっても、選んだ記事の次へ進む
    if (idx >= 0 && (performance.now() - movedAt < 1000 || onScreen(rows[idx]))) return focusRow(idx + step);
    const first = rows.findIndex((el) => el.getBoundingClientRect().top >= barBottom() - 1);
    if (step > 0) focusRow(first < 0 ? rows.length - 1 : first);
    else focusRow((first < 0 ? rows.length : first) - 1);
  };
  const focusRow = (i) => {
    movedAt = performance.now();
    rows.forEach((r) => r.classList.remove("is-focused"));
    idx = Math.max(0, Math.min(rows.length - 1, i));
    const el = rows[idx];
    el.classList.add("is-focused");
    el.scrollIntoView({ block: "nearest", behavior: "smooth" });
  };
  document.addEventListener("keydown", (e) => {
    if (e.target.closest("input, textarea, select") || e.metaKey || e.ctrlKey || e.altKey) return;
    rows = [...document.querySelectorAll(".pick[data-id], .row[data-id]")];
    if (!rows.length) return;
    // ボタンやリンクにフォーカスがあるときの Enter は、そのボタン・リンクの操作(ここで記事まで開かない)
    const onControl = e.key === "Enter" && e.target.closest("a, button, summary, [role=button]");
    if (e.key === "j") moveRow(1);
    else if (e.key === "k") moveRow(-1);
    else if ((e.key === "o" || e.key === "Enter") && idx >= 0 && !onControl) rows[idx].querySelector("h3 a")?.click();
    else if (e.key === "s" && idx >= 0) rows[idx].querySelector(".js-star")?.click();
  });

  // 記事一覧の無限スクロール: 一覧の下(.pager[data-more])が近づいたら、続きの記事を読み込んで一覧の下に足す。
  // 続きはサーバーが「最後に表示した記事の位置」から返すので、読み込みの合間に記事を読んで一覧から減っても、
  // 新着が届いても、ずれたり重なったりしない。念のため、もう表示している記事(おすすめを含む)は足さない。
  // 読み込めないとき(通信の失敗・ログインが切れた)は、隠していた「次へ」(今の続きの位置に直したもの)を出す。
  // JavaScript が無効なときは、ページに書いてある「次へ」でこれまでどおりページを送る。
  let restoring = null;
  const morePager = document.querySelector(".main .pager[data-more]");
  const moreRows = document.querySelector(".main .list-section .rows");
  if (morePager && moreRows && !(window.kijiOffline && window.kijiOffline.isOffline())) {
    const AHEAD = 1200; // 一覧の下がこの距離(px)まで近づいたら読み込み始める
    const STATE_KEY = "kiji:more:" + location.pathname + location.search;
    const okUrl = (u) => typeof u === "string" && u.startsWith(ROOT + "/?");
    const nextLinks = [...document.querySelectorAll(".main .js-next")];
    const spacer = document.querySelector(".main .scroll-read-spacer");
    const status = document.createElement("p");
    status.className = "more-status";
    status.setAttribute("aria-live", "polite");
    morePager.appendChild(status);
    nextLinks.forEach((el) => (el.hidden = true));
    let next = okUrl(morePager.dataset.more) ? morePager.dataset.more : null;
    let chunks = 0;
    let failed = false;
    let inflight = null;

    // 「次へ」(読み込めないときに出す)の行き先を、今の続きの位置にする
    const pointLinks = () => {
      if (!next) return;
      const u = new URL(next, location.href);
      u.searchParams.delete("fragment");
      nextLinks.forEach((el) => el.querySelector("a")?.setAttribute("href", u.pathname + u.search));
    };
    const finish = () => {
      next = null;
      status.textContent = "";
      nextLinks.forEach((el) => el.remove());
      if (spacer) {
        const end = document.createElement("span");
        end.textContent = "一覧の終わりです";
        spacer.appendChild(end);
      } else {
        status.textContent = "一覧の終わりです";
      }
    };
    const fail = () => {
      failed = true;
      pointLinks();
      nextLinks.forEach((el) => (el.hidden = false));
      status.textContent = "続きを読み込めませんでした。";
      const retry = document.createElement("button");
      retry.type = "button";
      retry.className = "btn ghost small";
      retry.textContent = "もう一度読み込む";
      retry.addEventListener("click", () => {
        failed = false;
        status.textContent = "";
        nextLinks.forEach((el) => (el.hidden = true));
        fill();
      });
      status.append(" ", retry);
    };

    const loadOnce = async () => {
      if (!next || failed) return false;
      status.textContent = "続きを読み込んでいます…";
      try {
        if (window.kijiOffline && window.kijiOffline.isOffline()) throw new Error("offline");
        // no-store: ブラウザの「戻る」で開き直したページでは、HTTP キャッシュの古い続き(既読にした記事を含む)が
        // そのまま使われることがあるため、毎回サーバーから取る
        const res = await fetch(next, { credentials: "same-origin", cache: "no-store", headers: { Accept: "text/html" } });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const tpl = document.createElement("template");
        tpl.innerHTML = await res.text(); // サーバーが書き出した一覧の行(題名などはエスケープ済み)
        const chunk = tpl.content.querySelector(".more-chunk");
        if (!chunk) throw new Error("not a list chunk"); // ログイン画面などが返った
        const shown = new Set([...document.querySelectorAll(".main .pick[data-id], .main .row[data-id]")].map((el) => el.dataset.id));
        const added = [...chunk.querySelectorAll(".rows > [data-id]")].filter((el) => {
          if (shown.has(el.dataset.id)) return false;
          shown.add(el.dataset.id);
          return true;
        });
        moreRows.append(...added);
        added.forEach((el) => watchForRead(el));
        chunks += 1;
        // 足した行は、ブラウザの「戻る」で戻ったときに自動では戻らないので、位置はこちらで戻す(restore)
        if ("scrollRestoration" in history) history.scrollRestoration = "manual";
        const more = chunk.querySelector(".pager")?.dataset.more;
        next = okUrl(more) ? more : null;
        status.textContent = "";
        if (next) pointLinks();
        else finish();
        return true;
      } catch (err) {
        console.error(err);
        fail();
        return false;
      }
    };
    // 同時に読み込まない(見張りと位置の復元が同時に呼んでも、同じ読み込みを待つ)
    const load = () => inflight || (inflight = loadOnce().finally(() => (inflight = null)));
    const near = () => morePager.getBoundingClientRect().top < window.innerHeight + AHEAD;
    // 画面が埋まるまで続けて読み込む(1 回で 5 回まで。続きはまた近づいたときに)
    const fill = async () => {
      for (let n = 0; n < 5 && next && !failed && near(); n++) {
        if (!(await load())) break;
      }
    };
    // 一覧の下が近づいたか(通り過ぎた場合も含む)は、スクロールのたびに確かめる。素早いスクロールや End キーでは
    // 一覧の下が一度も画面に入らずに通り過ぎることがあり、IntersectionObserver だけでは気づけないため
    let checking = false;
    const check = () => {
      if (checking || !next || failed) return;
      checking = true;
      requestAnimationFrame(() => {
        checking = false;
        if (near()) fill();
      });
    };
    window.addEventListener("scroll", check, { passive: true });
    window.addEventListener("resize", check, { passive: true });
    check();

    // ブラウザの「戻る」で一覧に戻ったときに、読み込んでいた続きと読んでいた位置を戻す
    // (ページがそのまま残っている場合 — bfcache — はブラウザが戻すので何もしない)。
    // 位置は、画面に出ていた記事(既読になって一覧から消えていることがあるので数件)を目印に戻す
    const save = () => {
      if (!chunks) return;
      const anchors = [];
      for (const el of moreRows.children) {
        if (anchors.length >= 8) break;
        const r = el.getBoundingClientRect();
        if (r.top >= window.innerHeight) break;
        if (r.bottom > 0 && r.top < window.innerHeight && /^\d+$/.test(el.dataset.id || "")) {
          anchors.push([el.dataset.id, Math.round(r.top)]);
        }
      }
      try {
        sessionStorage.setItem(STATE_KEY, JSON.stringify({ chunks, y: Math.round(window.scrollY), anchors }));
      } catch (err) {}
    };
    let saveTimer = null;
    window.addEventListener("scroll", () => {
      if (!saveTimer) saveTimer = setTimeout(() => ((saveTimer = null), save()), 400);
    }, { passive: true });
    window.addEventListener("pagehide", save);

    const restore = async (st) => {
      if ("scrollRestoration" in history) history.scrollRestoration = "manual";
      const anchors = Array.isArray(st.anchors) ? st.anchors.filter((a) => Array.isArray(a) && /^\d+$/.test(String(a[0]))) : [];
      const find = () => {
        for (const [id, top] of anchors) {
          const el = moreRows.querySelector(`:scope > [data-id="${id}"]`);
          if (el) return [el, Number(top) || 0];
        }
        return null;
      };
      let hit = find();
      for (let i = 0; !hit && next && i < Math.min(Number(st.chunks) || 0, 50); i++) {
        if (!(await load())) break;
        hit = find();
      }
      if (hit) window.scrollTo(0, hit[0].getBoundingClientRect().top + window.scrollY - hit[1]);
      else if (Number.isFinite(st.y)) window.scrollTo(0, st.y);
      fill();
    };
    let saved = null;
    try {
      const nav = performance.getEntriesByType ? performance.getEntriesByType("navigation")[0] : null;
      if (nav && nav.type === "back_forward") saved = JSON.parse(sessionStorage.getItem(STATE_KEY) || "null");
      else sessionStorage.removeItem(STATE_KEY);
    } catch (err) {}
    if (saved && saved.chunks > 0) restoring = restore(saved);
  }
  // 位置を戻している間は、一覧の先頭に新しく届いた記事が一瞬だけ画面に入り、読んだものとして数えてしまうので、
  // 戻し終えてから、スクロールでの既読の見張りを始める
  if (restoring) restoring.catch(() => {}).finally(() => requestAnimationFrame(() => startReadWatch()));
  else startReadWatch();

  // 一覧の「元記事を開く」: 開いたことだけを記録する(既読にはしない。設定の「整理の候補」に使う)。
  // ページを離れても送れるよう keepalive で送り、失敗しても元記事を開く動作は妨げない
  const opened = (e) => {
    if (e.type === "auxclick" && e.button !== 1) return;
    const link = e.target.closest("a.js-open-original");
    const id = link?.closest(".actions")?.dataset.id;
    if (!id || !/^\d+$/.test(id) || !navigator.onLine) return;
    fetch(`${ROOT}/api/articles/${id}/opened`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf || "" },
      body: "{}",
      credentials: "same-origin",
      keepalive: true,
    }).catch(() => {});
  };
  document.addEventListener("click", opened);
  document.addEventListener("auxclick", opened);

  // 記事の検索: 「/」キーで検索窓に移る(検索結果の画面では本文の検索欄、それ以外は上の検索窓)。Esc で抜ける
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && e.target.matches?.('input[type="search"]')) {
      e.target.blur();
      return;
    }
    if (e.key !== "/" || e.target.closest("input, textarea, select") || e.metaKey || e.ctrlKey || e.altKey) return;
    const box =
      document.querySelector('.search-form input[name="q"]') || document.querySelector('.topsearch input[name="q"]');
    if (!box) return;
    e.preventDefault();
    box.focus();
    box.select();
  });

  /* --- read-history --- */
  // 「最近読んだ」の「未読に戻す」: 押すたびに未読・既読を切り替える(既存の状態 API を使う)
  document.addEventListener("click", async (e) => {
    const b = e.target.closest(".js-unread-toggle");
    if (!b) return;
    e.preventDefault();
    const id = b.closest(".actions")?.dataset.id;
    if (!id || b.disabled) return;
    const toUnread = b.getAttribute("aria-pressed") !== "true";
    b.disabled = true;
    try {
      const state = await post(`/api/articles/${id}/state`, { read: !toUnread });
      const unread = !state.read;
      b.setAttribute("aria-pressed", unread ? "true" : "false");
      b.textContent = unread ? "既読にする" : "未読に戻す";
      // 「すべての既読」の一覧では、未読に戻した記事を薄くする(押し直せば戻る)
      const card = b.closest(".row, .pick");
      if (card && new URLSearchParams(location.search).get("view") === "history") card.classList.toggle("is-dropped", unread);
    } catch (err) {
      console.error(err);
    } finally {
      b.disabled = false;
    }
  });
  /* --- /read-history --- */
  /* --- share --- */
  // 記事の共有メニュー: リンクのコピー、端末の共有(navigator.share)、Discord・Slack への送信
  document.querySelectorAll(".js-share").forEach((menu) => {
    const status = menu.querySelector(".js-share-status");
    const say = (msg, bad) => {
      if (!status) return;
      status.textContent = msg;
      status.classList.toggle("err", !!bad);
    };
    menu.addEventListener("toggle", () => {
      if (menu.open) say("");
    });
    menu.querySelector(".js-share-close")?.addEventListener("click", () => {
      menu.open = false;
      menu.querySelector("summary")?.focus();
    });
    // 外側を押す・Esc で閉じる
    document.addEventListener("click", (e) => {
      if (menu.open && !menu.contains(e.target)) menu.open = false;
    });
    menu.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && menu.open) {
        menu.open = false;
        menu.querySelector("summary")?.focus();
      }
    });
    // SNS の投稿画面を開いたら閉じる
    menu.querySelectorAll("a.share-item").forEach((a) => a.addEventListener("click", () => (menu.open = false)));

    const copy = menu.querySelector(".js-share-copy");
    copy?.addEventListener("click", async () => {
      const url = copy.dataset.url;
      try {
        await navigator.clipboard.writeText(url);
        say("リンクをコピーしました。");
      } catch (err) {
        // クリップボードが使えない(http で開いているなど)ときは、選んでコピーできるようにする
        const box = document.createElement("input");
        box.value = url;
        box.readOnly = true;
        box.className = "share-copybox";
        box.setAttribute("aria-label", "記事のリンク");
        copy.replaceWith(box);
        box.focus();
        box.select();
        say("自動でコピーできませんでした。選択されたリンクをコピーしてください。", true);
      }
    });

    const native = menu.querySelector(".js-share-native");
    if (native && typeof navigator.share === "function") {
      native.hidden = false;
      native.addEventListener("click", async () => {
        try {
          await navigator.share({ title: native.dataset.title, url: native.dataset.url });
          menu.open = false;
        } catch (err) {
          if (err && err.name !== "AbortError") say("共有できませんでした。", true);
        }
      });
    }

    const form = menu.querySelector(".js-share-hook");
    form?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = form.querySelector('button[type="submit"]');
      if (btn.disabled) return;
      if (window.kijiOffline && window.kijiOffline.block()) return;
      btn.disabled = true;
      say("送信しています…");
      try {
        const res = await fetch(`${ROOT}/api/articles/${menu.dataset.id}/share`, {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf || "" },
          body: JSON.stringify({ destination: Number(form.destination.value), comment: form.comment.value }),
          credentials: "same-origin",
        });
        let data = {};
        try {
          data = await res.json();
        } catch (err) {}
        const msg = data.message || data.detail || `送信できませんでした(HTTP ${res.status})。`;
        if (res.ok && data.ok) {
          form.comment.value = "";
          say(msg);
        } else {
          say(msg, true);
        }
      } catch (err) {
        console.error(err);
        say("送信できませんでした。通信状態を確かめてください。", true);
      } finally {
        btn.disabled = false;
      }
    });
  });
  /* --- /share --- */
})();
