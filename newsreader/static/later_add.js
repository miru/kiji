/* --- later_add --- URL をあとで読むに追加する画面: ブックマークレットとアドレスを、このサイトの URL で作る */
(function () {
  "use strict";
  function base(el) {
    return location.origin + (el.getAttribute("data-root") || "") + "/later/add";
  }
  document.querySelectorAll(".js-bookmarklet").forEach(function (a) {
    // 読んでいるページの URL と見出しを付けて、新しいタブで確認画面を開く(noopener: 開いた側からこのタブを操作させない)
    var code = "(function(){var u=" + JSON.stringify(base(a)) +
      "+'?url='+encodeURIComponent(location.href)+'&title='+encodeURIComponent(document.title.slice(0,300));" +
      "window.open(u,'_blank','noopener');})();";
    a.setAttribute("href", "javascript:" + encodeURI(code));
    // この画面で押したときは何もしない(ブックマークに登録して使う)
    a.addEventListener("click", function (e) {
      e.preventDefault();
      alert("このリンクをブックマークバーにドラッグして登録してください。");
    });
  });
  document.querySelectorAll(".js-later-addr").forEach(function (el) {
    el.textContent = base(el) + "?url=";
  });
})();
