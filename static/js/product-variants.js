// Variants on the product page: build them from options (Ukuran: S, M, L × Warna: Hitam, Putih),
// add or remove rows, and hide the product's single stock field once the product has variants.
(function () {
  const card = document.getElementById("variants");
  if (!card) return;
  const form = card.closest("form");
  const rows = card.querySelector("[data-variant-rows]");
  const table = card.querySelector("[data-variant-table]");
  const empty = card.querySelector("[data-variant-empty]");
  const template = card.querySelector("[data-variant-template]");
  const total = form.querySelector('input[name="variants-TOTAL_FORMS"]');
  const optionRows = card.querySelector("[data-option-rows]");
  const MAX_OPTIONS = 3;
  const MAX_VARIANTS = 100;

  const field = (row, name) => row.querySelector(`[name$="-${name}"]`);
  const liveRows = () => [...rows.querySelectorAll("[data-variant-row]")].filter((row) => !row.hidden);
  const productSku = () => (form.querySelector('input[name="sku"]')?.value || card.dataset.productSku || "").trim();
  const skuPart = (text) => text.normalize("NFKD").replace(/[^\w]+/g, "-").replace(/^-+|-+$/g, "").toUpperCase();

  function refresh() {
    const hasRows = liveRows().length > 0;
    table.hidden = !hasRows;
    empty.hidden = hasRows;
    // A product with variants keeps its stock per variant, so the single stock fields go away.
    for (const name of ["stock", "initial_stock", "warehouse"]) {
      const input = form.querySelector(`.field-grid [name="${name}"]`);
      const label = input && input.closest("label");
      if (label) label.hidden = hasRows;
      if (input) input.disabled = hasRows;
    }
  }

  // Attribute columns the person adds (Bahan, Motif...): kept per row in its hidden "attributes" JSON.
  const RESERVED = ["Varian", "Ukuran"];
  const keyBox = card.querySelector("[data-attr-keys]");
  const newKey = card.querySelector("[data-new-key]");
  const readAttrs = (row) => {
    try { return JSON.parse(field(row, "attributes").value || "{}") || {}; } catch (error) { return {}; }
  };
  const writeAttrs = (row, data) => { field(row, "attributes").value = JSON.stringify(data); };
  let keys = [];
  function collectKeys() {
    const found = [];
    for (const row of rows.querySelectorAll("[data-variant-row]")) {
      for (const key of Object.keys(readAttrs(row))) {
        if (!RESERVED.includes(key) && !found.includes(key)) found.push(key);
      }
    }
    keys = found;
  }
  function renderCells(row) {
    const box = row.querySelector("[data-attr-cells]");
    if (!box) return;
    const data = readAttrs(row);
    box.innerHTML = "";
    for (const key of keys) {
      const label = document.createElement("label");
      const caption = document.createElement("span");
      caption.textContent = key;
      const input = document.createElement("input");
      input.value = data[key] || "";
      input.dataset.key = key;
      input.maxLength = 80;
      input.setAttribute("aria-label", key);
      label.append(caption, input);
      box.appendChild(label);
    }
    box.hidden = !keys.length;
  }
  function renderKeys() {
    keyBox.innerHTML = "";
    for (const key of keys) {
      const chip = document.createElement("span");
      chip.className = "vr-key";
      chip.textContent = key;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "×";
      remove.setAttribute("aria-label", `Hapus kolom ${key}`);
      remove.addEventListener("click", () => {
        keys = keys.filter((k) => k !== key);
        for (const row of rows.querySelectorAll("[data-variant-row]")) {
          const data = readAttrs(row);
          delete data[key];
          writeAttrs(row, data);
          renderCells(row);
        }
        renderKeys();
      });
      chip.appendChild(remove);
      keyBox.appendChild(chip);
    }
  }
  card.querySelector("[data-add-key]").addEventListener("click", () => {
    const key = newKey.value.trim().slice(0, 40);
    if (!key || RESERVED.includes(key) || keys.includes(key)) { newKey.focus(); return; }
    keys.push(key);
    newKey.value = "";
    rows.querySelectorAll("[data-variant-row]").forEach(renderCells);
    renderKeys();
  });
  newKey.addEventListener("keydown", (event) => {
    if (event.key === "Enter") { event.preventDefault(); card.querySelector("[data-add-key]").click(); }
  });
  rows.addEventListener("input", (event) => {
    const row = event.target.closest("[data-variant-row]");
    if (!row) return;
    if (event.target.dataset.key) {
      const data = readAttrs(row);
      data[event.target.dataset.key] = event.target.value;
      writeAttrs(row, data);
    } else if (event.target.matches('[name$="-variant_name"], [name$="-size"]')) {
      autoSku(row);
    } else if (event.target.matches('[name$="-sku"]')) {
      event.target.dataset.typed = event.target.value.trim() ? "1" : "";
    }
  });
  // SKU follows the product SKU, the varian and the size (M3601-BLACK-41) until the person types one.
  function autoSku(row) {
    const sku = field(row, "sku");
    if (sku.dataset.typed === "1" || (sku.value && !sku.dataset.auto)) return;
    const parts = [productSku(), skuPart(field(row, "variant_name").value), skuPart(field(row, "size").value)];
    sku.value = parts.filter(Boolean).join("-");
    sku.dataset.auto = "1";
  }

  function addRow(values = {}) {
    const index = Number(total.value);
    const holder = document.createElement("div");
    holder.innerHTML = template.innerHTML.replace(/__prefix__/g, String(index));
    const row = holder.firstElementChild;
    for (const [name, value] of Object.entries(values)) {
      const input = field(row, name);
      if (input) input.value = value;
    }
    rows.appendChild(row);
    total.value = String(index + 1);
    if (!values.sku) field(row, "sku").dataset.auto = "1";
    collectKeys();
    rows.querySelectorAll("[data-variant-row]").forEach(renderCells);
    renderKeys();
    refresh();
    return row;
  }

  function combinations(options) {
    return options.reduce((combos, option) => combos.flatMap((combo) =>
      option.values.map((value) => [...combo, [option.name, value]])), [[]]);
  }

  card.querySelector("[data-add-option]").addEventListener("click", () => {
    if (optionRows.children.length >= MAX_OPTIONS) return;
    const row = optionRows.firstElementChild.cloneNode(true);
    row.querySelectorAll("input").forEach((input) => { input.value = ""; });
    row.querySelector("[data-option-name]").placeholder = optionRows.children.length === 1 ? "mis. Warna" : "mis. Bahan";
    row.querySelector("[data-option-values]").placeholder = optionRows.children.length === 1 ? "mis. Hitam, Putih (pisahkan dengan koma)" : "mis. Katun, Linen (pisahkan dengan koma)";
    optionRows.appendChild(row);
  });

  card.querySelector("[data-generate]").addEventListener("click", () => {
    const options = [...optionRows.children].map((row) => ({
      name: row.querySelector("[data-option-name]").value.trim(),
      values: [...new Set(row.querySelector("[data-option-values]").value.split(",")
        .map((value) => value.trim()).filter(Boolean))],
    })).filter((option) => option.values.length);
    if (!options.length) {
      optionRows.querySelector("[data-option-values]").focus();
      return;
    }
    const existing = new Set(liveRows().map((row) => [field(row, "variant_name").value, field(row, "size").value]
      .map((v) => v.trim()).filter(Boolean).join(" / ").toLowerCase()));
    const base = productSku();
    for (const combo of combinations(options)) {
      if (liveRows().length >= MAX_VARIANTS) break;
      const name = combo.map(([, value]) => value).join(" / ");
      if (existing.has(name.toLowerCase())) continue;
      existing.add(name.toLowerCase());
      // An option called Warna/Varian/Model fills the Varian column, Ukuran/Size the Ukuran column, the rest
      // become attribute columns.
      const values = { stock: "0" }, attributes = {};
      combo.forEach(([key, value], i) => {
        const k = (key || `Opsi ${i + 1}`);
        if (/^(warna|varian|color|colour|model|motif)$/i.test(k) && !values.variant_name) values.variant_name = value;
        else if (/^(ukuran|size|nomor)$/i.test(k) && !values.size) values.size = value;
        else attributes[k] = value;
      });
      const suffix = combo.map(([, value]) => skuPart(value)).join("-");
      addRow({ ...values, attributes: JSON.stringify(attributes), sku: base ? `${base}-${suffix}` : suffix });
    }
  });

  card.querySelector("[data-add-variant]").addEventListener("click", () => {
    const last = liveRows().slice(-1)[0];   // a new row starts on the varian above, so sizes go quickly
    const values = { stock: "0" };
    if (last && field(last, "variant_name").value) values.variant_name = field(last, "variant_name").value;
    const row = addRow(values);
    (values.variant_name ? field(row, "size") : field(row, "variant_name")).focus();
  });

  rows.addEventListener("click", (event) => {
    const row = event.target.closest("[data-variant-row]");
    if (!row) return;
    if (event.target.matches("[data-remove-variant]")) {
      // Mark it deleted rather than removing it, so the formset's numbering stays intact.
      field(row, "DELETE").checked = true;
      row.hidden = true;
      refresh();
    } else if (event.target.matches("[data-toggle-more]")) {
      const more = row.querySelector(".variant-more");
      more.hidden = !more.hidden;
      event.target.setAttribute("aria-expanded", String(!more.hidden));
    }
  });

  rows.addEventListener("change", (event) => {
    if (event.target.matches('[name$="-DELETE"]')) {
      event.target.closest("[data-variant-row]").classList.toggle("is-deleted", event.target.checked);
    }
  });

  rows.querySelectorAll(".variant-item.has-errors .variant-more").forEach((more) => {
    if (more.querySelector(".errorlist")) more.hidden = false;
  });
  collectKeys();
  rows.querySelectorAll("[data-variant-row]").forEach(renderCells);
  renderKeys();
  refresh();
})();
