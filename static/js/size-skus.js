/* SKU per ukuran: the sizes typed in a box ("39-41" or "S, M, L") become one row per size with its own SKU box.
   Nothing is generated: the person types each SKU (as on the marketplace). A SKU typed twice on the page, the same as
   the product's own SKU, or already used elsewhere in the company (asked from merchant-sku-check) is marked at once and
   the form cannot be sent; the server checks the same again (catalog/variant_groups.check_size_skus). */
(function () {
  var main = document.querySelector("main") || document.body;
  if (main.dataset.sizeSkus) return;
  main.dataset.sizeSkus = "1";
  var known = {}, timers = new WeakMap(), MAX = 60;

  function clean(text) { return (text || "").replace(/\s+/g, "").toUpperCase(); }
  function parseSizes(text) {
    var found = [];
    (text || "").split(/[,;\n]+/).forEach(function (part) {
      var size = part.trim().replace(/\s+/g, " ").toUpperCase().slice(0, 20), span = size.match(/^(\d{1,3})\s*-\s*(\d{1,3})$/);
      if (span && +span[1] < +span[2]) {
        for (var n = +span[1]; n <= +span[2] && found.length < MAX; n++) if (found.indexOf(String(n)) < 0) found.push(String(n));
      } else if (size && found.indexOf(size) < 0) found.push(size);
    });
    return found.slice(0, MAX);
  }
  function scopeOf(el) { return el.closest("[data-vn-row]") || el.closest("form"); }
  function listFor(input) { var scope = scopeOf(input); return scope && scope.querySelector("[data-size-skus]"); }
  function messageFor(field) {
    var row = field.closest(".vg-ss-row, .vg-st-row"), msg = row && row.querySelector(".vg-sku-msg");
    if (!msg && row) { msg = document.createElement("small"); msg.className = "vg-sku-msg"; msg.setAttribute("aria-live", "polite"); row.appendChild(msg); }
    return msg;
  }

  function render(input) {
    var list = listFor(input);
    if (!list) return;
    var keep = {};
    list.querySelectorAll("[data-size-sku]").forEach(function (f) { keep[f.dataset.size] = f.value; });
    var sizes = parseSizes(input.value), sizeName = input.dataset.sizeName, skuName = input.dataset.skuName;
    list.innerHTML = "";
    list.hidden = !sizes.length;
    if (!sizes.length) return;
    var head = document.createElement("p");
    head.className = "vg-ss-head";
    head.textContent = "SKU tiap ukuran: ketik persis seperti di marketplace. Setiap ukuran perlu SKU yang berbeda.";
    list.appendChild(head);
    sizes.forEach(function (size) {
      var row = document.createElement("div"), label = document.createElement("b"), hidden = document.createElement("input"),
          field = document.createElement("input");
      row.className = "vg-ss-row";
      label.textContent = size;
      hidden.type = "hidden"; hidden.name = sizeName; hidden.value = size;
      field.name = skuName; field.maxLength = 60; field.required = true; field.autocomplete = "off";
      field.dataset.sizeSku = "1"; field.dataset.size = size; field.value = keep[size] || "";
      field.placeholder = "Ketik SKU ukuran " + size;
      field.setAttribute("aria-label", "SKU ukuran " + size);
      row.appendChild(label); row.appendChild(hidden); row.appendChild(field);
      list.appendChild(row);
    });
    validate(scopeOf(input).closest("form") || scopeOf(input));
  }

  function fields(form) { return [].slice.call(form.querySelectorAll("[data-size-sku], [data-sku-field]")); }
  function labelOf(field) { return field.dataset.size || field.dataset.sizeLabel || ""; }

  function validate(form, showEmpty) {
    if (!form) return;
    var all = fields(form), parent = form.id === "product-form" ? clean((form.querySelector('[name="sku"]') || {}).value) : "";
    var seen = {};
    all.forEach(function (field) {
      var sku = clean(field.value), msg = "", visible = true;
      if (!sku) { msg = "Isi SKU ukuran " + labelOf(field) + "."; visible = !!showEmpty; }
      else if (seen[sku] !== undefined) msg = "Sama dengan SKU ukuran " + seen[sku] + ". Setiap ukuran perlu SKU berbeda.";
      else if (parent && sku === parent) msg = "Sama dengan SKU produk induk. Ukuran perlu SKU sendiri.";
      else {
        var answer = known[sku];
        if (answer && !answer.free && !ownerIsChanging(form, answer.variant, sku, field)) msg = answer.message;
      }
      if (sku && seen[sku] === undefined) seen[sku] = labelOf(field);
      field.setCustomValidity(msg);
      field.classList.toggle("is-bad", !!msg && visible);
      var note = messageFor(field);
      if (note) note.textContent = visible ? msg : "";
    });
  }
  // A size of this varian moving off the SKU (a swap) frees it: the server allows that too.
  function ownerIsChanging(form, variantId, sku, field) {
    if (!variantId) return false;
    if (String(variantId) === field.dataset.variant) return true;
    var other = form.querySelector('[data-sku-field][data-variant="' + variantId + '"]');
    return !!other && clean(other.value) !== sku;
  }

  function ask(field) {
    var sku = clean(field.value), list = field.closest("[data-sku-check-url]") || field.closest("form").querySelector("[data-sku-check-url]");
    if (!sku || !list || known[sku]) { validate(field.closest("form")); return; }
    clearTimeout(timers.get(field));
    timers.set(field, setTimeout(function () {
      fetch(list.dataset.skuCheckUrl + "?sku=" + encodeURIComponent(sku), {headers: {"X-Requested-With": "fetch"}})
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (answer) { if (answer) { known[sku] = answer; validate(field.closest("form")); } })
        .catch(function () {});
    }, 350));
    validate(field.closest("form"));
  }

  main.addEventListener("input", function (e) {
    var t = e.target;
    if (t.matches("[data-size-input]")) render(t);
    else if (t.matches("[data-size-sku], [data-sku-field]")) ask(t);
    else if (t.matches('#product-form [name="sku"]')) validate(t.form);
  });
  main.addEventListener("submit", function (e) {
    var form = e.target;
    if (!fields(form).length) return;
    validate(form, true);
    if (!form.checkValidity()) { e.preventDefault(); e.stopImmediatePropagation(); form.reportValidity(); }
  }, true);
  main.querySelectorAll("[data-size-input]").forEach(function (input) { if (input.value) render(input); });
})();
