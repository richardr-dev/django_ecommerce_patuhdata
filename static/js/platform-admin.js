// Konsol partner: mobile menu, dialogs (data-open / data-close), styled confirm (data-confirm), clickable rows,
// closing toasts, and one open row menu at a time.
(function () {
  "use strict";
  var body = document.body;
  document.querySelectorAll("[data-pa-menu]").forEach(function (b) {
    b.addEventListener("click", function () { body.classList.toggle("pa-open"); });
  });
  document.querySelectorAll("[data-pa-close]").forEach(function (b) {
    b.addEventListener("click", function () { body.classList.remove("pa-open"); });
  });

  document.addEventListener("click", function (e) {
    var opener = e.target.closest("[data-open]");
    if (opener) {
      var d = document.getElementById(opener.getAttribute("data-open"));
      if (d && d.showModal) { e.preventDefault(); d.showModal(); var f = d.querySelector("input:not([type=hidden]),select,textarea"); if (f) f.focus(); }
      return;
    }
    var closer = e.target.closest("[data-close]");
    if (closer) { var dlg = closer.closest("dialog"); if (dlg) { e.preventDefault(); dlg.close(); } return; }
    var toast = e.target.closest("[data-toast-close]");
    if (toast) { toast.parentElement.remove(); return; }
    document.querySelectorAll("details.pa-menu[open]").forEach(function (m) { if (!m.contains(e.target)) m.removeAttribute("open"); });
    var row = e.target.closest("tr[data-href]");
    if (row && !e.target.closest("a,button,input,select,textarea,label,details,form")) {
      if (e.metaKey || e.ctrlKey) window.open(row.getAttribute("data-href"), "_blank");
      else window.location = row.getAttribute("data-href");
    }
  });

  // Success toasts go away by themselves; errors stay.
  setTimeout(function () { document.querySelectorAll(".pa-toast.ok").forEach(function (t) { t.remove(); }); }, 6000);

  // data-confirm on a form (or its submit button) asks in the styled dialog before posting.
  var dialog = document.getElementById("pa-confirm");
  document.addEventListener("submit", function (e) {
    var form = e.target;
    var submitter = e.submitter;
    var text = (submitter && submitter.getAttribute("data-confirm")) || form.getAttribute("data-confirm");
    if (!text || form.dataset.confirmed === "1" || !dialog) return;
    e.preventDefault();
    dialog.querySelector("[data-confirm-text]").textContent = text;
    dialog.querySelector("[data-confirm-title]").textContent = form.getAttribute("data-confirm-title") || "Yakin?";
    var ok = dialog.querySelector("[data-confirm-ok]");
    ok.textContent = (submitter && submitter.getAttribute("data-confirm-ok")) || form.getAttribute("data-confirm-ok") || "Ya, lanjutkan";
    dialog.returnValue = "";
    dialog.showModal();
    dialog.addEventListener("close", function once() {
      dialog.removeEventListener("close", once);
      if (dialog.returnValue !== "ok") return;
      form.dataset.confirmed = "1";
      if (submitter && submitter.name) {
        var keep = document.createElement("input");
        keep.type = "hidden"; keep.name = submitter.name; keep.value = submitter.value;
        form.appendChild(keep);
      }
      form.submit();
    });
  });

  // Delete confirmation: the button wakes up only when the typed code matches.
  document.querySelectorAll("[data-match]").forEach(function (input) {
    var target = document.getElementById(input.getAttribute("data-match-button"));
    var check = function () { if (target) target.disabled = input.value.trim() !== input.getAttribute("data-match"); };
    input.addEventListener("input", check); check();
  });
})();
