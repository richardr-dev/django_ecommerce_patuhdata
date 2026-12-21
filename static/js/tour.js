/* Tur panduan (start_guide.TOURS): dims the screen, rings the field or button to use and explains it, page by
   page. State lives in sessionStorage, so a tour survives a page load (soft or full). Loaded once, outside <main>. */
(function () {
  "use strict";
  var data;
  try { data = JSON.parse(document.getElementById("pd-tour-data").textContent); } catch (e) { return; }
  var KEY = "pd-tour", layer = null, ring, card, shades = [], target = null, frame = 0, token = 0, bound = null;

  function load() { try { return JSON.parse(window.sessionStorage.getItem(KEY)); } catch (e) { return null; } }
  function save(st) { try { if (st) window.sessionStorage.setItem(KEY, JSON.stringify(st)); else window.sessionStorage.removeItem(KEY); } catch (e) {} }
  function seen(key, set) {
    try { if (set) window.localStorage.setItem("pd-tour-seen-" + key, "1"); return !!window.localStorage.getItem("pd-tour-seen-" + key); } catch (e) { return true; }
  }
  function pathOf(url) { try { return new URL(url, location.origin).pathname; } catch (e) { return url; } }
  function shown(el) {
    if (!el || !el.isConnected) return false;
    var r = el.getBoundingClientRect();
    return (r.width > 0 || r.height > 0) && window.getComputedStyle(el).visibility !== "hidden";
  }
  function withStore(url) {
    var store = document.body.getAttribute("data-store");
    return store && url.indexOf("store=") === -1 ? url + (url.indexOf("?") > -1 ? "&" : "?") + "store=" + store : url;
  }

  function find(step) {   // the first selector of the list that is on screen; a form field is ringed with its label
    if (!step.target) return null;
    var parts = step.target.split(",");
    for (var i = 0; i < parts.length; i++) {
      var list = document.querySelectorAll(parts[i].trim());
      for (var j = 0; j < list.length; j++) {
        var el = list[j];
        if (step.wrap) el = el.closest(step.wrap) || el;
        else if (el.matches("input, select, textarea")) el = el.closest("label.field, .field, label") || el;
        if (shown(el)) return el;
      }
    }
    return null;
  }
  function navLink(url) {
    var want = pathOf(url), links = document.querySelectorAll(".pd-nav a[href]");
    for (var i = 0; i < links.length; i++) if (pathOf(links[i].getAttribute("href")) === want && shown(links[i])) return links[i];
    return null;
  }

  function build() {
    layer = document.createElement("div");
    layer.className = "pd-tour";
    for (var i = 0; i < 4; i++) {
      var s = document.createElement("div");
      s.className = "pd-tour-shade";
      s.addEventListener("click", function () { if (ring) { ring.classList.remove("is-nudge"); void ring.offsetWidth; ring.classList.add("is-nudge"); } });
      shades.push(s); layer.appendChild(s);
    }
    ring = document.createElement("div"); ring.className = "pd-tour-ring"; layer.appendChild(ring);
    card = document.createElement("div"); card.className = "pd-tour-card"; card.setAttribute("role", "dialog");
    card.setAttribute("aria-live", "polite"); layer.appendChild(card);
    document.addEventListener("keydown", function (e) { if (layer && layer.isConnected && e.key === "Escape") stop(); });
  }

  function place() {   // follows the target every frame (scrolling, opening menus, typing that moves the layout)
    var vw = window.innerWidth, vh = window.innerHeight, pad = 6, r = null;
    if (target && shown(target)) r = target.getBoundingClientRect();
    if (r) {
      var x = Math.max(r.left - pad, 0), y = Math.max(r.top - pad, 0), w = Math.min(r.width + pad * 2, vw - x), h = r.height + pad * 2;
      ring.style.cssText = "display:block;left:" + x + "px;top:" + y + "px;width:" + w + "px;height:" + h + "px";
      shades[0].style.cssText = "left:0;top:0;width:100vw;height:" + y + "px";
      shades[1].style.cssText = "left:0;top:" + (y + h) + "px;width:100vw;height:" + Math.max(vh - y - h, 0) + "px";
      shades[2].style.cssText = "left:0;top:" + y + "px;width:" + x + "px;height:" + h + "px";
      shades[3].style.cssText = "left:" + (x + w) + "px;top:" + y + "px;width:" + Math.max(vw - x - w, 0) + "px;height:" + h + "px";
      var cw = card.offsetWidth, ch = card.offsetHeight, top = y + h + 12;
      if (top + ch > vh - 8) top = y - ch - 12;
      if (top < 8) top = Math.min(Math.max(vh - ch - 8, 8), y + h + 12);
      card.style.left = Math.min(Math.max(x, 8), Math.max(vw - cw - 8, 8)) + "px";
      card.style.top = top + "px";
      card.classList.remove("is-center");
    } else {
      ring.style.display = "none";
      shades[0].style.cssText = "left:0;top:0;width:100vw;height:100vh;background:rgba(0,0,0,.62)";
      for (var i = 1; i < 4; i++) shades[i].style.cssText = "width:0;height:0";
      card.style.left = ""; card.style.top = "";
      card.classList.add("is-center");
    }
    frame = window.requestAnimationFrame(place);
  }

  function unbind() { if (bound) { bound.el.removeEventListener("click", bound.fn, true); bound = null; } }
  function hide() {
    unbind(); window.cancelAnimationFrame(frame); target = null;
    if (layer && layer.parentNode) layer.parentNode.removeChild(layer);
  }
  function stop() { var st = load(); if (st) seen(st.key, true); save(null); hide(); }

  function button(label, cls, fn) {
    var b = document.createElement("button");
    b.type = "button"; b.className = cls; b.textContent = label;
    b.addEventListener("click", fn);
    return b;
  }
  function move(by) { var st = load(); if (!st) return; st.i = Math.max(st.i + by, 0); save(st); show(); }

  function draw(el, info, st, total) {
    if (!layer) build();
    unbind();
    target = el;
    var home = (el && el.closest("dialog[open]")) || document.body;   // a modal dialog leaves the rest of the page inert
    if (layer.parentNode !== home) home.appendChild(layer);
    card.innerHTML = "";
    var count = document.createElement("small");
    count.textContent = info.done ? (total > 1 ? "Tur selesai" : "Panduan") : total > 1 ? "Langkah " + (st.i + 1) + " dari " + total : "Panduan";
    var h = document.createElement("h3"); h.textContent = info.title;
    var p = document.createElement("p"); p.textContent = info.text;
    card.appendChild(count); card.appendChild(h); card.appendChild(p);
    if (info.click && el) { var hint = document.createElement("p"); hint.className = "pd-tour-hint"; hint.textContent = "Tekan yang dilingkari, atau Lanjut."; card.appendChild(hint); }
    var bar = document.createElement("div"); bar.className = "pd-tour-bar";
    if (info.done) {
      if (data._guide && pathOf(data._guide) !== location.pathname && st.key !== "intro") {
        bar.appendChild(button("Kembali ke Mulai di sini", "btn", function () { stop(); location.href = withStore(data._guide); }));
      }
      bar.appendChild(button("Tutup", "btn-primary", stop));
    } else {
      bar.appendChild(button("Lewati tur", "pd-tour-skip", stop));
      var right = document.createElement("span");
      if (st.i > 0) right.appendChild(button("Kembali", "btn", function () { move(-1); }));
      if (info.go) right.appendChild(button("Buka halaman", "btn-primary", function () { location.href = withStore(info.go); }));
      else if (info.nav) right.appendChild(button("Buka halaman", "btn", function () { location.href = withStore(info.url); }));
      else if (!info.nav) right.appendChild(button(st.i + 1 >= total ? "Selesai" : "Lanjut", "btn-primary", function () { move(1); }));
      bar.appendChild(right);
    }
    card.appendChild(bar);
    if (el && (info.click || info.nav)) {
      bound = {el: el, fn: function () {
        if (info.nav) { hide(); return; }   // the new page shows this step (pd:page or a full load)
        var now = load(); if (!now) return;
        now.i += 1; save(now); hide();
        window.setTimeout(show, 350);       // a dialog opens or the form submits; a full load shows it anyway
      }};
      el.addEventListener("click", bound.fn, true);
    }
    window.cancelAnimationFrame(frame);
    if (el) el.scrollIntoView({block: "center", behavior: "smooth"});
    place();
    var focus = card.querySelector(".btn-primary"); if (focus) focus.focus({preventScroll: true});
  }

  function show() {
    var st = load(), mine = ++token;
    if (!st || !data[st.key]) { hide(); return; }
    var steps = data[st.key];
    if (st.i >= steps.length) {
      draw(null, {done: true, title: "Selesai",
        text: st.key === "intro" ? "Lanjutkan di Mulai di sini: tekan Tunjukkan caranya di setiap langkah."
          : "Bila muncul pesan merah, perbaiki isinya lalu simpan lagi. Langkah di Mulai di sini tercentang sendiri."}, st, steps.length);
      seen(st.key, true);
      return;
    }
    var step = steps[st.i];
    if (!step.target) { pointTo(step, st); return; }
    if (pathOf(step.url) !== location.pathname) {
      var link = navLink(step.url);
      if (link) draw(link, {nav: true, url: step.url, title: "Buka " + link.textContent.trim(), text: "Tekan menu ini untuk membuka halaman " + step.title.toLowerCase() + "."}, st, steps.length);
      else draw(null, {go: step.url, title: step.title, text: "Langkah berikutnya ada di halaman lain. " + step.text}, st, steps.length);
      return;
    }
    var tries = 0;
    (function wait() {   // the page may still be drawing (htmx, a dialog opening)
      if (mine !== token) return;
      var el = find(step);
      if (el || tries > 12) {
        if (!el && step.optional) { st.i += 1; save(st); show(); return; }
        draw(el, step, st, steps.length);
        return;
      }
      tries += 1; window.setTimeout(wait, 120);
    })();
  }

  // A guide that only points to a page: ring its menu item; once the page is open the guide ends by itself.
  function pointTo(step, st) {
    if (pathOf(step.url) === location.pathname) {
      if (st.moved) { save(null); hide(); return; }
      draw(document.querySelector(".pg-head h1, h1"), {done: true, title: "Ini halaman " + step.title, text: step.text}, st, 1);
      save(null);
      return;
    }
    var link = navLink(step.url);
    st.moved = true; save(st);
    if (link) draw(link, {nav: true, url: step.url, title: step.title, text: "Tekan menu ini. " + step.text}, st, 1);
    else draw(null, {go: step.url, title: step.title, text: step.text}, st, 1);
  }

  function boot() {
    if (load()) { show(); return; }
    hide();
    var auto = document.querySelector("[data-tour-auto]");
    if (auto && !seen(auto.getAttribute("data-tour-auto"))) start(auto.getAttribute("data-tour-auto"));
  }
  function start(key) { if (!data[key]) return; save({key: key, i: 0}); show(); }

  window.pdTour = {start: start, stop: stop};
  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-tour-start]");
    if (b) { e.preventDefault(); start(b.getAttribute("data-tour-start")); }
  });
  document.addEventListener("pd:page", boot);
  boot();
})();
