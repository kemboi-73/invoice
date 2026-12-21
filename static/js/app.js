// Small progressive enhancements. Every page works without this script.
(function () {
  "use strict";

  // Copy the payment link.
  document.addEventListener("click", function (event) {
    var btn = event.target.closest("[data-copy]");
    if (!btn) return;
    var input = document.querySelector(btn.getAttribute("data-copy"));
    if (!input) return;
    var text = input.value;
    var done = function () {
      var old = btn.textContent;
      btn.textContent = "Copied";
      setTimeout(function () { btn.textContent = old; }, 1500);
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done, function () { input.select(); document.execCommand("copy"); done(); });
    } else {
      input.select();
      document.execCommand("copy");
      done();
    }
  });

  // Reload button on the public page.
  document.addEventListener("click", function (event) {
    if (event.target.closest("[data-reload]")) window.location.reload();
  });

  // Add a line item on the invoice form.
  var addBtn = document.getElementById("add-line");
  if (addBtn) {
    addBtn.addEventListener("click", function () {
      var tpl = document.getElementById("empty-line");
      var container = document.getElementById("line-items");
      var total = document.querySelector('input[name$="-TOTAL_FORMS"]');
      if (!tpl || !container || !total) return;
      var index = parseInt(total.value, 10);
      var html = tpl.innerHTML.replace(/__prefix__/g, String(index));
      var wrapper = document.createElement("div");
      wrapper.innerHTML = html.trim();
      container.appendChild(wrapper.firstElementChild);
      total.value = String(index + 1);
    });
  }

  // Poll a pending payment and reload when the server confirms it.
  var pending = document.getElementById("pending-payment");
  if (pending) {
    var url = pending.getAttribute("data-status-url");
    var tries = 0;
    var timer = setInterval(function () {
      tries += 1;
      if (tries > 120) { clearInterval(timer); return; } // stop after ~10 minutes
      fetch(url, { credentials: "same-origin", headers: { "Accept": "application/json" } })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (data) {
          if (!data) return;
          if (data.invoice_paid || data.status === "failed" || data.status === "cancelled") {
            clearInterval(timer);
            window.location.reload();
          }
        })
        .catch(function () { /* network blip: try again next tick */ });
    }, 5000);
  }
})();
