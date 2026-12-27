/* The product label editor: drag, resize, keyboard, undo. Millimetres everywhere; the label on screen is built the way
   the print page builds it (css/print-label.css), only enlarged. The server checks every value again when saving. */
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); }, stage = $("le-stage"); if (!stage) return;
  var setup = JSON.parse($("le-setup").textContent), o = setup.options, chosen = -1, sample = 0, zoom = 1, past = [], names = setup.names;
  var label = $("le-label"), fit = $("le-fit"), props = $("le-props"), PX = 96 / 25.4, GRID = .5;
  function round(v) { return Math.round(v / GRID) * GRID; }
  function hold(v, low, high) { return Math.max(low, Math.min(high, v)); }
  function number(text) { return parseFloat(String(text).replace(",", ".")); }
  function snapshot() { return JSON.stringify(o); }
  function remember(before) { if (before === snapshot()) return; past.push(before); if (past.length > 60) past.shift(); $("le-undo").disabled = false; $("le-form").dispatchEvent(new Event("input", {bubbles: true})); }
  function change(fn) { var before = snapshot(); fn(); inside(); draw(); remember(before); }
  function inside() { o.elements.forEach(function (e) { e.w = hold(e.w, 1, o.w); e.h = hold(e.h, 1, o.h); e.x = hold(e.x, 0, o.w - e.w); e.y = hold(e.y, 0, o.h - e.h); }); }

  function place(el, e) { el.style.left = e.x + "mm"; el.style.top = e.y + "mm"; el.style.width = e.w + "mm"; el.style.height = e.h + "mm"; }
  function draw() {
    var s = setup.samples[sample]; label.textContent = ""; label.style.width = o.w + "mm"; label.style.height = o.h + "mm";
    o.elements.forEach(function (e, i) {
      var el = document.createElement("div"); el.className = "lbl-p" + (/^(price|code|sku)$/.test(e.type) ? " one" : "") + (i === chosen ? " on" : "");
      el.dataset.i = i; place(el, e); el.style.fontSize = e.size + "pt"; el.style.fontWeight = e.bold ? 700 : 400; el.style.textAlign = e.align;
      if (e.type === "barcode" || e.type === "qr") el.innerHTML = s[e.type];      // drawn by the server (orders/barcodes.py)
      else { el.dataset.size = e.size; el.textContent = e.type === "text" ? e.text || "Teks Anda" : s[e.type]; }
      label.append(el);
    });
    pdFitLabels(label); grip(); scale(); list(); fields(); warn();
  }
  function grip() {
    var old = $("le-grip"); if (old) old.remove(); var e = o.elements[chosen]; if (!e) return;
    var g = document.createElement("div"); g.id = "le-grip"; g.style.left = e.x + e.w + "mm"; g.style.top = e.y + e.h + "mm"; label.append(g);
  }
  function scale() {
    var room = stage.clientWidth - 44, w = o.w * PX, h = o.h * PX; zoom = hold(Math.min(room / w, 420 / h), .3, 5);
    label.style.transform = "scale(" + zoom + ")"; fit.style.width = w * zoom + "px"; fit.style.height = h * zoom + "px";
  }
  function list() {
    var box = $("le-list"); box.textContent = "";
    o.elements.forEach(function (e, i) { var b = document.createElement("button"); b.type = "button"; b.textContent = e.type === "text" && e.text ? "“" + e.text.slice(0, 14) + "”" : names[e.type]; if (i === chosen) b.className = "on"; b.onclick = function () { pick(i); }; box.append(b); });
  }
  function fields() {
    var e = o.elements[chosen]; props.hidden = !e;
    document.querySelectorAll("[data-size]").forEach(function (f) { if (f.closest("#le-label") || f === document.activeElement) return; f.value = f.dataset.size === "sheet" ? o.sheet : String(o[f.dataset.size]).replace(".", ","); });
    if (!e) return; $("le-title").textContent = names[e.type]; $("le-text-wrap").hidden = e.type !== "text"; $("le-font").hidden = e.type === "barcode" || e.type === "qr";
    if ($("le-text") !== document.activeElement) $("le-text").value = e.text;
    props.querySelectorAll("[data-prop]").forEach(function (f) { if (f === document.activeElement && f.type !== "checkbox") return; if (f.type === "checkbox") f.checked = e[f.dataset.prop]; else f.value = e[f.dataset.prop]; });
  }
  function warn() {      // the same limits the print page checks: two dots of a 203 dpi head per bar
    var s = setup.samples[sample], say = [];
    o.elements.forEach(function (e) {
      if (e.type === "barcode" && s.modules && e.w * 8 / s.modules < 2) say.push("Kode " + s.code + " terlalu panjang untuk barcode selebar ini. Lebarkan sampai " + Math.ceil(s.modules / 4) + " mm, atau pakai Kode QR.");
      if (e.type === "barcode" && e.h < 5) say.push("Barcode setinggi ini sulit dipindai. Pakai paling sedikit 5 mm.");
      if (e.type === "qr" && Math.min(e.w, e.h) < 10) say.push("Kode QR sebaiknya paling kecil 10 × 10 mm.");
    });
    o.elements.forEach(function (a) {      // a scanner needs the whole code with white around it
      if (a.type !== "barcode" && a.type !== "qr") return;
      var over = o.elements.filter(function (b) { return b !== a && Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x) > .6 && Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y) > .6; })[0];
      if (over) say.push(names[over.type] + " menutupi " + names[a.type] + ", jadi tidak bisa dipindai. Pisahkan keduanya.");
    });
    label.querySelectorAll(".lbl-p[data-size]").forEach(function (el) { if (el.scrollHeight > el.clientHeight + 1 || el.scrollWidth > el.clientWidth + 1) say.push(names[o.elements[el.dataset.i].type] + " tidak muat di kotaknya. Perbesar kotak atau kecilkan huruf."); });
    if (o.cols * o.w + (o.cols - 1) * o.gap > 210) say.push("Label berjajar lebih lebar dari 210 mm.");
    $("le-warn").textContent = say.join(" "); $("le-warn").hidden = !say.length;
  }
  function pick(i) { chosen = i; if (i < 0) $("le-title").textContent = "Bagian label"; draw(); }

  /* ---- pointer: the same code for mouse, pen and finger ---- */
  label.addEventListener("pointerdown", function (ev) {
    var onGrip = ev.target.id === "le-grip", el = ev.target.closest(".lbl-p"); if (!onGrip && !el) return;
    ev.preventDefault(); if (document.activeElement) document.activeElement.blur();
    if (!onGrip && +el.dataset.i !== chosen) pick(+el.dataset.i);
    var e = o.elements[chosen], from = {x: ev.clientX, y: ev.clientY, ex: e.x, ey: e.y, w: e.w, h: e.h}, before = snapshot(), mm = PX * zoom;
    function move(m) {
      var dx = (m.clientX - from.x) / mm, dy = (m.clientY - from.y) / mm;
      if (onGrip) { e.w = hold(round(from.w + dx), 1, o.w - e.x); e.h = hold(round(from.h + dy), 1, o.h - e.y); }
      else {
        e.x = hold(round(from.ex + dx), 0, o.w - e.w); e.y = hold(round(from.ey + dy), 0, o.h - e.h);
        if (Math.abs(e.x + e.w / 2 - o.w / 2) < .6) e.x = (o.w - e.w) / 2;      // sticks to the middle
      }
      draw();
    }
    function end() { window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", end); window.removeEventListener("pointercancel", end); remember(before); }
    window.addEventListener("pointermove", move); window.addEventListener("pointerup", end); window.addEventListener("pointercancel", end);
  });
  stage.addEventListener("pointerdown", function (ev) { if (!ev.target.closest(".lbl-p") && ev.target.id !== "le-grip") pick(-1); });
  stage.tabIndex = 0; stage.setAttribute("aria-label", "Label, pakai tombol panah untuk menggeser bagian yang dipilih");
  stage.addEventListener("keydown", function (ev) {
    var e = o.elements[chosen], step = {ArrowLeft: [-GRID, 0], ArrowRight: [GRID, 0], ArrowUp: [0, -GRID], ArrowDown: [0, GRID]}[ev.key];
    if ((ev.ctrlKey || ev.metaKey) && ev.key === "z") { ev.preventDefault(); undo(); return; }
    if (!e) return;
    if (step) { ev.preventDefault(); change(function () { e.x += step[0]; e.y += step[1]; }); }
    if (ev.key === "Delete" || ev.key === "Backspace") { ev.preventDefault(); drop(); }
  });
  label.addEventListener("click", function () { stage.focus({preventScroll: true}); });

  /* ---- forms ---- */
  function drop() { change(function () { o.elements.splice(chosen, 1); chosen = -1; $("le-title").textContent = "Bagian label"; }); }
  function undo() { if (!past.length) return; o = JSON.parse(past.pop()); chosen = Math.min(chosen, o.elements.length - 1); $("le-undo").disabled = !past.length; draw(); }
  document.querySelectorAll("input[data-size], select[data-size]").forEach(function (f) {
    f.addEventListener("change", function () {
      var key = f.dataset.size, v = key === "sheet" ? f.value : number(f.value), limit = {w: [15, 210], h: [8, 297], cols: [1, 8], gap: [0, 20]}[key];
      if (key !== "sheet" && isNaN(v)) { f.blur(); fields(); return; }
      change(function () { o[key] = key === "sheet" ? v : hold(key === "cols" ? Math.round(v) : round(v), limit[0], limit[1]); }); f.blur(); fields();
    });
  });
  props.querySelectorAll("[data-prop]").forEach(function (f) {
    f.addEventListener("input", function () {
      var e = o.elements[chosen], key = f.dataset.prop, v = f.type === "checkbox" ? f.checked : key === "align" ? f.value : number(f.value); if (!e || (typeof v === "number" && isNaN(v))) return;
      if (key === "size") v = hold(v, 4, 60); change(function () { e[key] = v; });
    });
  });
  $("le-text").addEventListener("input", function () { var v = this.value; change(function () { o.elements[chosen].text = v; }); });
  $("le-remove").addEventListener("click", drop); $("le-undo").addEventListener("click", undo);
  $("le-preset").addEventListener("change", function () { var p = setup.presets[this.value]; this.value = ""; if (p) change(function () { o = JSON.parse(JSON.stringify(p)); delete o.title; chosen = -1; }); });
  /* Tidy: the ready-made arrangement, scaled to this size, for the parts that are on the label now. */
  $("le-tidy").addEventListener("click", function () {
    change(function () {
      var best = Object.keys(setup.presets).map(function (k) { return setup.presets[k]; }).sort(function (a, b) { return Math.abs(Math.log(a.w / a.h * o.h / o.w)) + Math.abs(a.h - o.h) / 40 - Math.abs(Math.log(b.w / b.h * o.h / o.w)) - Math.abs(b.h - o.h) / 40; })[0];
      var kx = o.w / best.w, ky = o.h / best.h, k = Math.min(kx, ky);
      o.elements.forEach(function (e) { var m = best.elements.filter(function (b) { return b.type === e.type; })[0]; if (!m) return; e.x = round(m.x * kx); e.y = round(m.y * ky); e.w = m.w * kx; e.h = m.h * ky; e.size = hold(Math.round(m.size * k * 2) / 2, 4, 60); e.align = m.align; e.bold = m.bold; });
    });
  });
  $("le-add").addEventListener("change", function () {
    var type = this.value; this.value = ""; if (!type || o.elements.length >= 20) return;
    change(function () {
      var square = type === "qr", h = square ? Math.min(14, o.h * .5) : type === "barcode" ? Math.min(10, o.h * .35) : Math.min(5, o.h * .2), w = square ? h : o.w * .6;
      o.elements.push({type: type, x: round((o.w - w) / 2), y: round((o.h - h) / 2), w: w, h: h, size: 8, bold: false, align: "center", text: type === "text" ? "Teks Anda" : ""}); chosen = o.elements.length - 1;
    });
  });
  var pickSample = $("le-sample"); setup.samples.forEach(function (s, i) { var x = document.createElement("option"); x.value = i; x.textContent = "Contoh: " + s.title; pickSample.append(x); });
  pickSample.addEventListener("change", function () { sample = +this.value; draw(); });
  $("le-form").addEventListener("submit", function (ev) { if (!o.elements.length) { ev.preventDefault(); $("le-warn").textContent = "Label masih kosong. Tambahkan paling sedikit satu bagian."; $("le-warn").hidden = false; return; } $("le-options").value = snapshot(); });
  if (window.ResizeObserver) new ResizeObserver(scale).observe(stage);
  draw(); if (document.fonts) document.fonts.ready.then(draw);
})();
