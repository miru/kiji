/* --- passkey --- パスキー(WebAuthn)でのログインと、設定画面での登録。
 * サーバーが作った options(JSON)を WebAuthn の形に直して navigator.credentials に渡し、結果を JSON にして送る。
 */
(function () {
  "use strict";
  var ROOT = (document.querySelector('meta[name="kiji-root"]') || {}).content || "";

  function toBuf(s) {
    var b64 = s.replace(/-/g, "+").replace(/_/g, "/");
    while (b64.length % 4) b64 += "=";
    var bin = atob(b64), out = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out.buffer;
  }
  function toB64(buf) {
    var bytes = new Uint8Array(buf), bin = "";
    for (var i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  function supported() {
    return !!(window.PublicKeyCredential && navigator.credentials && window.isSecureContext);
  }
  function unsupportedReason() {
    if (!window.isSecureContext) return "パスキーは HTTPS で開いたときだけ使えます。";
    return "このブラウザはパスキーに対応していません。";
  }
  function explain(err) {
    var name = err && err.name;
    if (name === "NotAllowedError" || name === "AbortError")
      return "キャンセルされたか、時間切れになりました。もう一度お試しください。";
    if (name === "SecurityError")
      return "このアドレスではパスキーを使えません。サーバーに設定したアドレス(NEWS_PASSKEY_ORIGIN)で開いてください。";
    if (name === "InvalidStateError")
      return "この端末(認証器)のパスキーはすでに登録されています。";
    if (name === "NotSupportedError")
      return "この端末(認証器)は、ここで使える種類のパスキーに対応していません。";
    return (err && err.message) || "パスキーを使えませんでした。";
  }

  function postJSON(path, body, csrf) {
    var headers = { "Content-Type": "application/json", "Accept": "application/json" };
    if (csrf) headers["X-CSRF-Token"] = csrf;
    return fetch(ROOT + path, {
      method: "POST", headers: headers, body: JSON.stringify(body), credentials: "same-origin", cache: "no-store",
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (!r.ok) {
          var msg = data.error || (typeof data.detail === "string" ? data.detail : "") ||
            (r.status === 401 ? "ログインが必要です。ページを再読み込みしてください。" : "エラーが発生しました(" + r.status + ")。");
          var e = new Error(msg); e.server = true; throw e;
        }
        return data;
      });
    });
  }
  function go(path) {
    // サーバーが返すのはアプリの中のパスだけ。念のため、組み立てた URL が同じサイトのときだけ遷移する
    // (ブラウザは URL のタブ・改行を取り除くので、文字列の先頭だけを見ても別サイトを防げない)
    var url = null;
    if (typeof path === "string" && path.charAt(0) === "/") {
      try { url = new URL(ROOT + path, location.href); } catch (e) { url = null; }
    }
    if (!url || url.origin !== location.origin) url = new URL(ROOT + "/", location.href);
    location.assign(url.href);
  }

  // --- ログイン ------------------------------------------------------------------
  var box = document.getElementById("passkey-login");
  if (box) {
    var btn = box.querySelector(".js-passkey-login");
    var status = box.querySelector(".passkey-status");
    box.hidden = false;
    if (!supported()) {
      btn.disabled = true;
      status.textContent = unsupportedReason();
    } else {
      btn.addEventListener("click", function () {
        btn.disabled = true;
        status.classList.remove("error");
        status.textContent = "パスキーを確認しています…";
        postJSON("/login/passkey/options", { next: box.getAttribute("data-next") || "/" })
          .then(function (o) {
            var pk = {
              challenge: toBuf(o.challenge), rpId: o.rpId, timeout: o.timeout,
              userVerification: o.userVerification || "required", allowCredentials: [],
            };
            return navigator.credentials.get({ publicKey: pk });
          })
          .then(function (cred) {
            if (!cred) throw new Error("パスキーが選ばれませんでした。");
            var r = cred.response;
            return postJSON("/login/passkey", { credential: {
              id: cred.id, rawId: toB64(cred.rawId), type: cred.type,
              authenticatorAttachment: cred.authenticatorAttachment || undefined,
              clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
              response: {
                clientDataJSON: toB64(r.clientDataJSON), authenticatorData: toB64(r.authenticatorData),
                signature: toB64(r.signature), userHandle: r.userHandle ? toB64(r.userHandle) : null,
              },
            } });
          })
          .then(function (data) {
            status.textContent = "ログインしました。";
            go(data.redirect);
          })
          .catch(function (err) {
            status.classList.add("error");
            status.textContent = err && err.server ? err.message : explain(err);
            btn.disabled = false;
          });
      });
    }
  }

  // --- 設定画面での登録 ----------------------------------------------------------------
  var form = document.querySelector("form.js-passkey-register");
  if (form) {
    var msg = form.querySelector(".passkey-status");
    var submit = form.querySelector("button[type=submit]");
    var csrf = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
    if (!supported()) {
      submit.disabled = true;
      msg.textContent = unsupportedReason();
    }
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      if (!supported()) return;
      submit.disabled = true;
      msg.classList.remove("error");
      msg.textContent = "端末の画面の案内に従って、パスキーを作成してください…";
      var codeEl = form.elements.namedItem("code");
      var pwEl = form.elements.namedItem("password");
      postJSON("/settings/passkeys/options", {
        name: form.elements.namedItem("name").value,
        password: pwEl.value,
        code: codeEl ? codeEl.value : null,
      }, csrf)
        .then(function (o) {
          pwEl.value = "";
          if (codeEl) codeEl.value = "";
          var pk = {
            challenge: toBuf(o.challenge), rp: o.rp, timeout: o.timeout,
            user: { id: toBuf(o.user.id), name: o.user.name, displayName: o.user.displayName },
            pubKeyCredParams: o.pubKeyCredParams, attestation: o.attestation || "none",
            authenticatorSelection: o.authenticatorSelection,
            excludeCredentials: (o.excludeCredentials || []).map(function (c) {
              var d = { type: c.type, id: toBuf(c.id) };
              if (c.transports) d.transports = c.transports;
              return d;
            }),
            extensions: { credProps: true },
          };
          return navigator.credentials.create({ publicKey: pk });
        })
        .then(function (cred) {
          if (!cred) throw new Error("パスキーが作成されませんでした。");
          var r = cred.response;
          return postJSON("/settings/passkeys/register", { credential: {
            id: cred.id, rawId: toB64(cred.rawId), type: cred.type,
            authenticatorAttachment: cred.authenticatorAttachment || undefined,
            clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
            response: {
              clientDataJSON: toB64(r.clientDataJSON), attestationObject: toB64(r.attestationObject),
              transports: r.getTransports ? r.getTransports() : [],
            },
          } }, csrf);
        })
        .then(function (data) { go(data.redirect); })
        .catch(function (err) {
          msg.classList.add("error");
          msg.textContent = err && err.server ? err.message : explain(err);
          submit.disabled = false;
        });
    });
  }
})();
