/* PRML Event Control Center - Admin JS helpers */

(function () {
  function showToast(message) {
    var existing = document.querySelector(".prml-toast");
    if (existing) existing.remove();
    var toast = document.createElement("div");
    toast.className = "prml-toast";
    toast.textContent = message;
    document.body.appendChild(toast);
    setTimeout(function () {
      toast.remove();
    }, 2200);
  }

  window.prmlCopyText = function (text, label) {
    if (!navigator.clipboard) {
      var ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      showToast((label || "Copied") + ": " + text);
      return;
    }
    navigator.clipboard.writeText(text).then(function () {
      showToast((label || "Copied") + ": " + text);
    });
  };
})();
