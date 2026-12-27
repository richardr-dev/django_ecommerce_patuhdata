/* Printing without the print window: a thermal printer on USB, a serial / Bluetooth COM port, or Bluetooth LE.
   The page itself is drawn to black and white dots, so the paper shows exactly what the screen shows (fonts, logo,
   barcode, QR), and sent as ESC/POS (receipt printers), TSPL (most label printers) or ZPL (Zebra).
   The choice of printer belongs to this browser on this device; the design belongs to the company (Label & struk).
   Without a direct printer everything goes through the ordinary print window, which works with any printer. */
(function () {
  "use strict";
  if (window.pdPrinter) return;      // soft navigation runs a page's scripts again
  var KEY = "pd-printer:", CHUNK = 16384;
  var ROLES = {receipt: "Printer struk", label: "Printer label"};
  var LANGS = {escpos: "ESC/POS (printer struk)", tspl: "TSPL (Xprinter, TSC, dan sejenisnya)", zpl: "ZPL (Zebra)"};
  var BLE = [0x18f0, 0xff00, 0xfff0, 0xffe0, "49535343-fe7d-4ae5-8fa9-9fafd205e455", "e7810a71-73ae-499d-8c15-faa9aef0c3f1"];
  // TSPL DENSITY runs 0-15, ZPL ~SD 00-30. Without a choice the printer keeps its own setting.
  var DARK = {tspl: {1: 5, 2: 8, 3: 11, 4: 14}, zpl: {1: "08", 2: "15", 3: "22", 4: "28"}};
  var CALIBRATE = {tspl: "GAPDETECT\r\n", zpl: "~JC"};      // the printer feeds a few labels and measures the gap itself
  var DPMM = {203: 8, 300: 300 / 25.4};
  var live = {}, waiting = Promise.resolve();

  function config(role) {
    try { var c = JSON.parse(localStorage.getItem(KEY + role)); return c && c.type ? c : null; } catch (e) { return null; }
  }
  function keep(role, value) {
    try { if (value) localStorage.setItem(KEY + role, JSON.stringify(value)); else localStorage.removeItem(KEY + role); } catch (e) { /* private window: works until the page closes */ }
    live[role] = value ? live[role] : null;
    document.dispatchEvent(new CustomEvent("pd-printer", {detail: role}));
  }
  function fail(text) { return Promise.reject(new Error(text)); }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

  /* ---- drawing the page to dots ---- */
  function shade(color) {      // null: nothing to draw; else 0 dark .. 1 white
    var p = (color || "").match(/[\d.]+/g); if (!p || (p.length > 3 && +p[3] < .1)) return null;
    return (p[0] * .299 + p[1] * .587 + p[2] * .114) / 255;
  }
  function draw(root, widthDots, dx, dy) {
    var box = root.getBoundingClientRect(), k = widthDots / box.width, w = Math.round(widthDots), h = Math.max(1, Math.round(box.height * k));
    var canvas = document.createElement("canvas"); canvas.width = w; canvas.height = h;
    var c = canvas.getContext("2d", {willReadFrequently: true}), pictures = [];
    c.fillStyle = "#fff"; c.fillRect(0, 0, w, h);
    function X(v) { return (v - box.left) * k; } function Y(v) { return (v - box.top) * k; }
    function clipOf(el) {
      var out = {l: box.left, t: box.top, r: box.right, b: box.bottom};
      for (var p = el; p && root.contains(p); p = p.parentElement) {
        if (getComputedStyle(p).overflow.indexOf("hidden") < 0) continue;
        var q = p.getBoundingClientRect(); out = {l: Math.max(out.l, q.left), t: Math.max(out.t, q.top), r: Math.min(out.r, q.right), b: Math.min(out.b, q.bottom)};
      }
      return out;
    }
    function bars(svg) {       // whole dots per bar, so a scanner reads crisp edges
      var r = svg.getBoundingClientRect(), v = svg.viewBox.baseVal, qr = svg.classList.contains("qr");
      var side = Math.min(r.width, r.height), rw = (qr ? side : r.width) * k, rh = (qr ? side : r.height) * k;
      var m = rw / v.width; if (m >= 2 || qr && m >= 1) m = Math.floor(m);
      var n = qr ? m : rh / v.height, left = X(r.left) + (r.width * k - v.width * m) / 2, top = Y(r.top) + (qr ? (r.height * k - v.height * n) / 2 : 0);
      left = Math.round(left); top = Math.round(top); c.fillStyle = "#000";
      svg.querySelectorAll("g rect").forEach(function (b) {
        var x = +b.getAttribute("x") || 0, y = +b.getAttribute("y") || 0, bw = +b.getAttribute("width"), bh = +b.getAttribute("height");
        var x0 = Math.round(left + x * m), y0 = Math.round(top + y * n);
        c.fillRect(x0, y0, Math.max(1, Math.round(left + (x + bw) * m) - x0), Math.max(1, Math.round(top + (y + bh) * n) - y0));
      });
    }
    function edge(style, x0, y0, x1, y1, thick) {
      c.fillStyle = "#000"; var flat = Math.abs(x1 - x0) >= Math.abs(y1 - y0), len = flat ? x1 - x0 : y1 - y0;
      if (style === "solid" || style === "double") { c.fillRect(Math.round(x0), Math.round(y0), flat ? Math.round(len) : thick, flat ? thick : Math.round(len)); return; }
      for (var i = 0, step = style === "dotted" ? thick * 3 : thick * 5; i < len; i += step) c.fillRect(Math.round(x0 + (flat ? i : 0)), Math.round(y0 + (flat ? 0 : i)), flat ? step * .55 : thick, flat ? thick : step * .55);
    }
    function words(node, el, st) {
      var text = node.nodeValue, find = /\S+/g, hit, range = document.createRange(), size = parseFloat(st.fontSize) * k, tone = shade(st.color), clip = clipOf(el);
      c.font = st.fontStyle + " " + st.fontWeight + " " + size + "px " + st.fontFamily; c.textBaseline = "alphabetic"; c.fillStyle = tone !== null && tone > .8 ? "#fff" : "#000";
      if ("letterSpacing" in c) c.letterSpacing = st.letterSpacing === "normal" ? "0px" : parseFloat(st.letterSpacing) * k + "px";
      function put(a, b) {
        range.setStart(node, a); range.setEnd(node, b); var rects = range.getClientRects(); if (!rects.length) return;
        if (rects.length > 1 && b - a > 1) { for (var i = a; i < b; i++) put(i, i + 1); return; }      // a long code broken over two lines
        var r = rects[0], word = text.slice(a, b), m; if (!r.width || r.top + r.height * .6 > clip.b || r.bottom - r.height * .6 < clip.t || r.left >= clip.r) return;
        if (st.textTransform === "uppercase") word = word.toUpperCase();
        m = c.measureText(word); var up = m.fontBoundingBoxAscent, down = m.fontBoundingBoxDescent;
        c.save(); c.beginPath(); c.rect(X(clip.l), Y(clip.t), (clip.r - clip.l) * k, (clip.b - clip.t) * k); c.clip();
        // The page's own width decides: a canvas spaces digits a little differently, which cut the last one off.
        c.translate(X(r.left), Y(r.top) + (r.height * k - up - down) / 2 + up); if (m.width) c.scale(r.width * k / m.width, 1); c.fillText(word, 0, 0); c.restore();
      }
      while ((hit = find.exec(text))) put(hit.index, hit.index + hit[0].length);
    }
    (function walk(el) {
      var st = getComputedStyle(el), r = el.getBoundingClientRect();
      if (st.display === "none" || st.visibility === "hidden" || el.hasAttribute("data-screen")) return;
      if (el.tagName.toLowerCase() === "svg") { bars(el); return; }
      if (el.tagName === "IMG") {
        if (!el.complete || !el.naturalWidth || !r.width) return;
        var fit = st.objectFit === "contain" ? Math.min(r.width / el.naturalWidth, r.height / el.naturalHeight) : 0, iw = fit ? el.naturalWidth * fit : r.width, ih = fit ? el.naturalHeight * fit : r.height;
        var p = [Math.round(X(r.left) + (r.width - iw) * k / 2), Math.round(Y(r.top) + (r.height - ih) * k / 2), Math.round(iw * k), Math.round(ih * k)];
        c.drawImage(el, p[0], p[1], p[2], p[3]); pictures.push(p); return;
      }
      var tone = shade(st.backgroundColor);
      if (tone !== null && tone < .5) { c.fillStyle = "#000"; c.fillRect(Math.round(X(r.left)), Math.round(Y(r.top)), Math.round(r.width * k), Math.round(r.height * k)); }
      if (el !== root || root.hasAttribute("data-border")) ["Top", "Right", "Bottom", "Left"].forEach(function (s) {
        var wide = parseFloat(st["border" + s + "Width"]), kind = st["border" + s + "Style"], dark = shade(st["border" + s + "Color"]);
        if (!wide || kind === "none" || dark === null || dark > .85) return;
        var t = Math.max(1, Math.round(wide * k)), l = X(r.left), rt = X(r.right), tp = Y(r.top), b = Y(r.bottom);
        if (s === "Top") edge(kind, l, tp, rt, tp, t); else if (s === "Bottom") edge(kind, l, b - t, rt, b - t, t);
        else if (s === "Left") edge(kind, l, tp, l, b, t); else edge(kind, rt - t, tp, rt - t, b, t);
      });
      el.childNodes.forEach(function (n) { if (n.nodeType === 3) words(n, el, st); else if (n.nodeType === 1) walk(n); });
    })(root);
    return bits(c, w, h, pictures, dx || 0, dy || 0);
  }
  function bits(c, w, h, pictures, dx, dy) {      // 1 = black, eight dots to a byte; dx, dy move the print on the paper
    var data = c.getImageData(0, 0, w, h).data, row = Math.ceil(w / 8), out = new Uint8Array(row * h), tone = new Float32Array(w * h), i;
    for (i = 0; i < w * h; i++) tone[i] = data[i * 4] * .299 + data[i * 4 + 1] * .587 + data[i * 4 + 2] * .114;
    pictures.forEach(function (p) {       // a logo's greys become dots (Floyd-Steinberg) instead of a black block
      for (var y = Math.max(0, p[1]); y < Math.min(h, p[1] + p[3]); y++) for (var x = Math.max(0, p[0]); x < Math.min(w, p[0] + p[2]); x++) {
        var at = y * w + x, old = tone[at], next = old < 128 ? 0 : 255, err = old - next; tone[at] = next;
        if (x + 1 < w) tone[at + 1] += err * 7 / 16; if (y + 1 < h) { if (x) tone[at + w - 1] += err * 3 / 16; tone[at + w] += err * 5 / 16; if (x + 1 < w) tone[at + w + 1] += err / 16; }
      }
    });
    for (i = 0; i < w * h; i++) if (tone[i] < 150) {
      var tx = i % w + dx, ty = (i / w | 0) + dy;
      if (tx >= 0 && tx < w && ty >= 0 && ty < h) out[ty * row + (tx >> 3)] |= 128 >> (tx & 7);
    }
    return {width: w, height: h, row: row, data: out};
  }

  /* ---- printer languages ---- */
  function join(parts) {
    var list = parts.map(function (p) { return typeof p === "string" ? Uint8Array.from(p, function (ch) { return ch.charCodeAt(0); }) : p instanceof Uint8Array ? p : Uint8Array.from(p); });
    var out = new Uint8Array(list.reduce(function (n, p) { return n + p.length; }, 0)), at = 0;
    list.forEach(function (p) { out.set(p, at); at += p.length; }); return out;
  }
  function mm(v) { return String(Math.round(v * 100) / 100); }
  var encode = {
    escpos: function (img, o) {
      var parts = [[27, 64]], strip = 128;
      for (var y = 0; y < img.height; y += strip) {
        var n = Math.min(strip, img.height - y);
        parts.push([29, 118, 48, 0, img.row & 255, img.row >> 8, n & 255, n >> 8], img.data.subarray(y * img.row, (y + n) * img.row));
      }
      var one = join(parts.slice(1)), out = [parts[0]];
      if (o.drawer) out.push([27, 112, 0, 25, 250]);
      for (var i = 0; i < (o.copies || 1); i++) { out.push(one, [27, 100, o.cut ? 2 : 4]); if (o.cut) out.push([29, 86, 66, 0]); }
      return join(out);
    },
    tspl: function (img, o) {
      var flipped = img.data.map(function (b) { return b ^ 255; });      // TSPL: a set bit stays white
      return join(["SIZE " + mm(o.w) + " mm," + mm(o.h) + " mm\r\nGAP " + mm(o.gap) + " mm,0 mm\r\n" + (o.dark ? "DENSITY " + DARK.tspl[o.dark] + "\r\n" : "") + "DIRECTION " + (o.turn ? 0 : 1) + "\r\nCLS\r\nBITMAP 0,0," + img.row + "," + img.height + ",0,", flipped, "\r\nPRINT 1," + (o.copies || 1) + "\r\n"]);
    },
    zpl: function (img, o) {
      var hex = ""; img.data.forEach(function (b) { hex += (b < 16 ? "0" : "") + b.toString(16).toUpperCase(); });
      return join([(o.dark ? "~SD" + DARK.zpl[o.dark] : "") + "^XA" + (o.turn ? "^POI" : "") + "^PW" + img.width + "^LL" + img.height + "^LH0,0^FO0,0^GFA," + img.data.length + "," + img.data.length + "," + img.row + "," + hex + "^FS^PQ" + (o.copies || 1) + "^XZ"]);
    }
  };

  /* ---- the wire ---- */
  function out(device) {
    var found = null; device.configuration.interfaces.forEach(function (i) { i.alternates.forEach(function (a) {
      var e = a.endpoints.filter(function (x) { return x.direction === "out" && x.type === "bulk"; })[0];
      if (e && (!found || a.interfaceClass === 7 && found.cls !== 7)) found = {iface: i.interfaceNumber, alt: a.alternateSetting, end: e.endpointNumber, cls: a.interfaceClass};
    }); }); return found;
  }
  var wires = {
    usb: {
      ask: function () { return navigator.usb.requestDevice({filters: [{classCode: 7}]}).then(function (d) { return {device: d, name: d.productName || "Printer USB", id: d.vendorId + ":" + d.productId + ":" + (d.serialNumber || "")}; }); },
      find: function (c) { return navigator.usb.getDevices().then(function (all) { return all.filter(function (d) { return d.vendorId + ":" + d.productId + ":" + (d.serialNumber || "") === c.id; })[0]; }); },
      send: async function (d, bytes) {
        try {
          await d.open(); if (!d.configuration) await d.selectConfiguration(1);
          var to = out(d); if (!to) throw new Error("Perangkat ini tidak menerima data cetak.");
          await d.claimInterface(to.iface); if (to.alt) await d.selectAlternateInterface(to.iface, to.alt);
          for (var i = 0; i < bytes.length; i += CHUNK) { var r = await d.transferOut(to.end, bytes.slice(i, i + CHUNK)); if (r.status !== "ok") throw new Error("Printer berhenti menerima data. Periksa kertas dan tutup printer."); }
          await d.releaseInterface(to.iface);
        } catch (e) {
          if (/claim|access|denied/i.test(e.message)) throw new Error("Printer sedang dikuasai Windows atau program lain. Pakai pilihan Jendela cetak untuk printer ini.");
          throw e;
        } finally { if (d.opened) await d.close().catch(function () {}); }
      }
    },
    serial: {
      ask: function () { return navigator.serial.requestPort().then(function (p) { var i = p.getInfo(); return {device: p, name: i.bluetoothServiceClassId ? "Printer Bluetooth" : "Printer serial", id: [i.usbVendorId, i.usbProductId, i.bluetoothServiceClassId].join(":")}; }); },
      find: function (c) { return navigator.serial.getPorts().then(function (all) { return all.filter(function (p) { var i = p.getInfo(); return [i.usbVendorId, i.usbProductId, i.bluetoothServiceClassId].join(":") === c.id; })[0]; }); },
      send: async function (p, bytes, c) {
        await p.open({baudRate: +c.baud || 9600, bufferSize: CHUNK}); var w = p.writable.getWriter();
        try { for (var i = 0; i < bytes.length; i += 4096) await w.write(bytes.slice(i, i + 4096)); await w.close(); } finally { w.releaseLock(); await p.close().catch(function () {}); }
      }
    },
    ble: {
      ask: function () { return navigator.bluetooth.requestDevice({acceptAllDevices: true, optionalServices: BLE}).then(function (d) { return {device: d, name: d.name || "Printer Bluetooth", id: d.id}; }); },
      find: function (c) { return navigator.bluetooth.getDevices ? navigator.bluetooth.getDevices().then(function (all) { return all.filter(function (d) { return d.id === c.id; })[0]; }) : Promise.resolve(null); },
      send: async function (d, bytes) {
        var server = d.gatt.connected ? d.gatt : await d.gatt.connect(), to = null;
        for (var s of await server.getPrimaryServices()) for (var ch of await s.getCharacteristics()) if (!to && (ch.properties.write || ch.properties.writeWithoutResponse)) to = ch;
        if (!to) throw new Error("Perangkat Bluetooth ini bukan printer yang dikenal.");
        for (var i = 0; i < bytes.length; i += 100) {
          if (to.properties.write) await to.writeValueWithResponse(bytes.slice(i, i + 100)); else { await to.writeValueWithoutResponse(bytes.slice(i, i + 100)); await sleep(8); }
        }
      }
    }
  };
  var TYPES = {
    usb: {label: "USB langsung", about: "Android, Mac, dan Linux. Di Windows biasanya pakai Jendela cetak.", ok: "usb" in navigator},
    serial: {label: "Port serial / Bluetooth komputer", about: "Printer Bluetooth yang sudah dipasangkan, atau kabel serial (Chrome dan Edge di komputer).", ok: "serial" in navigator},
    ble: {label: "Bluetooth HP / tablet", about: "Printer Bluetooth LE di Chrome Android. Perlu disambungkan lagi setelah halaman dimuat ulang.", ok: "bluetooth" in navigator}
  };

  function send(role, bytes) {      // one job at a time: two at once would mix on the paper
    var job = waiting.then(function () {
      var c = config(role); if (!c) return fail("Belum ada printer langsung di perangkat ini.");
      return Promise.resolve(live[role] || wires[c.type].find(c)).then(function (d) {
        if (!d) return fail(c.name + " tidak ditemukan. Nyalakan printer, lalu sambungkan lagi lewat tombol Printer.");
        live[role] = d; return wires[c.type].send(d, bytes, c).catch(function (e) { live[role] = null; throw e; });
      });
    });
    waiting = job.catch(function () {}); return job;
  }
  function ready() { return document.fonts && document.fonts.ready ? document.fonts.ready : Promise.resolve(); }

  var api = window.pdPrinter = {
    draw: draw, encode: encode, config: config,
    direct: function (role) { return !!config(role); },
    /* A receipt: el is the paper as shown, width its printable dots (80 mm: 576, 58 mm: 384). */
    receipt: function (el, o) {
      return ready().then(function () { var c = config("receipt") || {}; return send("receipt", encode.escpos(draw(el, o.dots), {copies: o.copies, cut: o.cut, drawer: o.drawer, lang: c.lang})); });
    },
    /* Labels: one element per piece of the roll; equal neighbours become one job with copies. */
    labels: function (pages, o, progress) {
      return ready().then(async function () {
        var c = config("label") || {}, lang = encode[c.lang] ? c.lang : "tspl", gap = c.gap === undefined ? 2 : +c.gap;
        var dots = DPMM[c.dpi] || 8, dx = Math.round((+c.x || 0) * dots), dy = Math.round((+c.y || 0) * dots);
        for (var i = 0; i < pages.length;) {
          var n = 1; while (i + n < pages.length && pages[i + n].innerHTML === pages[i].innerHTML) n++;
          var img = draw(pages[i], Math.round(o.w * dots), dx, dy), max = lang === "escpos" ? 50 : 999;
          for (var left = n; left > 0; left -= max) {
            try { await send("label", encode[lang](img, {w: o.w, h: o.h, gap: gap, copies: Math.min(left, max), cut: false, dark: c.dark, turn: c.turn})); }
            catch (e) { e.sent = i + n - left; throw e; }      // how many pieces of the roll were already sent
          }
          i += n; if (progress) progress(i, pages.length);
        }
      });
    },
    /* The print button of a label page. After a printer that stopped (paper out), the next press goes on where it
       stopped instead of printing the whole roll again. per: labels side by side on one piece of the roll. */
    job: function (o) {
      var button = o.button, text = button.textContent, from = 0, per = o.per || 1;
      function say(words, bad) { o.note.textContent = words; o.note.className = "pp-note" + (bad ? " bad" : ""); o.note.hidden = false; }
      api.paper = o.paper;
      if (o.paper && o.pages.length) api.test_label = function () { return api.labels(o.pages.slice(0, 1), o.paper); };
      function run() {
        if (!o.paper || !api.direct("label")) { window.print(); return; }
        button.disabled = true; say("Mengirim ke printer…"); var start = from;
        api.labels(o.pages.slice(start), o.paper, function (n) { say("Mengirim ke printer… " + Math.round((start + n) / o.pages.length * 100) + "%"); }).then(function () {
          from = 0; button.textContent = text; say("Semua label terkirim ke printer.");
        }, function (e) {
          from = start + (e.sent || 0); button.textContent = from ? "Lanjutkan dari label ke-" + (from * per + 1) : text;
          say(e.message + (from ? " " + from * per + " label sudah terkirim. Cocokkan dengan yang keluar dari printer, lalu lanjutkan." : ""), true);
        }).then(function () { button.disabled = false; });
      }
      button.addEventListener("click", run); return run;
    },
    dialog: dialog
  };

  /* ---- choosing the printer of this device ---- */
  var CSS = ".pdp{border:0;border-radius:14px;padding:0;width:min(500px,calc(100vw - 24px));color:#012441;font:14px/1.5 'Plus Jakarta Sans',system-ui,sans-serif;box-shadow:0 24px 60px -12px rgba(1,36,65,.35)}.pdp::backdrop{background:rgba(1,36,65,.35)}.pdp *{box-sizing:border-box}.pdp header,.pdp footer{display:flex;align-items:center;gap:8px;padding:14px 18px;border-bottom:1px solid #d6e6f0}.pdp footer{border:0;border-top:1px solid #d6e6f0;flex-wrap:wrap}.pdp h2{margin:0;font-size:16px;flex:1}.pdp .in{padding:16px 18px;display:grid;gap:10px;max-height:62vh;overflow:auto}.pdp button{height:40px;border-radius:8px;border:1px solid #0b6fb8;background:#fff;color:#0b6fb8;font:inherit;font-weight:600;padding:0 14px;cursor:pointer}.pdp button.p{background:#0b6fb8;color:#fff}.pdp button.x{border:0;font-size:22px;width:40px;padding:0;color:#5b7186}.pdp button:disabled{opacity:.45;cursor:not-allowed}.pdp .o{display:grid;grid-template-columns:1fr auto;gap:2px 12px;align-items:center;border:1px solid #d6e6f0;border-radius:10px;padding:10px 12px}.pdp .o.on{border-color:#0b6fb8;background:#eaf7fe}.pdp .o small,.pdp .t{color:#5b7186;font-size:12.5px}.pdp .o small{grid-column:1}.pdp .o button{grid-column:2;grid-row:1/3}.pdp label{display:grid;gap:4px;font-size:12.5px;font-weight:600}.pdp select{height:40px;border:1px solid #9fbfd6;border-radius:8px;padding:0 10px;font:inherit;background:#fff;color:inherit}.pdp input{height:40px;width:100%;border:1px solid #9fbfd6;border-radius:8px;padding:0 10px;font:inherit;background:#fff;color:inherit}.pdp details{border:1px solid #d6e6f0;border-radius:10px;padding:10px 12px}.pdp summary{cursor:pointer;font-weight:600;color:#0b6fb8}.pdp .t{margin:6px 0 0}.pdp .g{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:10px 0;align-items:end}.pdp .g select{width:100%}.pdp .a{display:flex;flex-wrap:wrap;gap:8px}.pdp .m{padding:10px 12px;border-radius:10px;background:#eaf7fe;font-size:13px}.pdp .m.bad{background:#ffebeb;color:#c92a2a}.pdp .m.good{background:#e6f7ee;color:#0d7a3e}";
  function make(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text) e.textContent = text; return e; }
  function dialog(role, test) {
    if (!document.getElementById("pdp-css")) { var s = make("style"); s.id = "pdp-css"; s.textContent = CSS; document.head.appendChild(s); }
    var box = make("dialog", "pdp"), head = make("header"), inside = make("div", "in"), foot = make("footer"), note = make("div", "m"), shut = make("button", "x", "×"), tuning = false;
    box.setAttribute("aria-label", ROLES[role]); note.setAttribute("role", "status");
    shut.type = "button"; shut.setAttribute("aria-label", "Tutup"); shut.onclick = function () { box.close(); };
    head.append(make("h2", "", ROLES[role] + " di perangkat ini"), shut); box.append(head, inside, foot); document.body.appendChild(box);
    box.addEventListener("close", function () { box.remove(); });
    function say(text, kind) { note.textContent = text; note.className = "m " + (kind || ""); note.hidden = !text; }
    function pickBox(label, options, value, change) {
      var l = make("label", "", label), sel = make("select"); Object.keys(options).forEach(function (v) { var o = make("option", "", options[v]); o.value = v; o.selected = v === String(value); sel.append(o); });
      sel.onchange = function () { change(sel.value); }; l.append(sel); return l;
    }
    function shiftBox(label, key, value) {
      var l = make("label", "", label), i = make("input"); i.type = "number"; i.step = ".5"; i.min = -20; i.max = 20; i.value = value || 0;
      i.onchange = function () { var v = Math.max(-20, Math.min(20, +i.value || 0)); i.value = v; set(key, v); }; l.append(i); return l;
    }
    function fineTuning(c) {
      var more = make("details"), grid = make("div", "g"), acts = make("div", "a"), frame = make("button", "", "Tes posisi"), measure = make("button", "", "Kalibrasi kertas");
      more.open = tuning; more.ontoggle = function () { tuning = more.open; };
      grid.append(shiftBox("Geser ke kanan (mm)", "x", c.x), shiftBox("Geser ke bawah (mm)", "y", c.y),
        pickBox("Ketebalan cetak", {"": "Ikut printer", 1: "Tipis", 2: "Normal", 3: "Tebal", 4: "Paling tebal"}, c.dark || "", function (v) { set("dark", v); }),
        pickBox("Ketajaman printer", {203: "203 dpi (umum)", 300: "300 dpi"}, c.dpi || 203, function (v) { set("dpi", v); }),
        pickBox("Arah cetak", {"": "Normal", 1: "Terbalik (180°)"}, c.turn || "", function (v) { set("turn", v); }));
      frame.type = measure.type = "button"; measure.hidden = c.lang === "escpos";
      frame.onclick = function () { sending(position(), "Bingkai harus berjarak 1 mm dari setiap tepi. Kalau tidak, isi Geser lalu coba lagi. Angka minus menggeser ke kiri atau ke atas."); };
      measure.onclick = function () { sending(send("label", join([CALIBRATE[config(role).lang] || CALIBRATE.tspl])), "Printer mengukur jarak label dan mengeluarkan beberapa label kosong."); };
      acts.append(frame, measure); more.append(make("summary", "", "Hasil cetak belum pas?"), make("p", "t", "Bergeser, terlalu tipis, terbalik, atau melompati label: atur di sini. Hanya berlaku untuk cetak langsung dari perangkat ini."), grid, acts);
      return more;
    }
    function sending(job, good) { say("Mengirim ke printer…"); job.then(function () { say(good, "good"); }).catch(function (e) { say(e.message, "bad"); }); }
    function set(key, value) { var c = config(role); if (!c) return; c[key] = value; keep(role, c); if (key === "lang") show(); }
    function row(on, title, about, button, ok, press) {
      var o = make("div", "o" + (on ? " on" : "")), b = make("button", "", button); b.type = "button"; b.disabled = !ok; b.onclick = press; o.append(make("b", "", title), make("small", "", about), b); return o;
    }
    function show() {
      var c = config(role); inside.textContent = ""; foot.textContent = "";
      inside.append(note, row(!c, "Jendela cetak", "Semua printer yang sudah terpasang di perangkat ini, termasuk AirPrint.", c ? "Pakai" : "Dipakai", !!c, function () { keep(role, null); say("Mencetak lewat jendela cetak.", "good"); show(); }));
      Object.keys(TYPES).forEach(function (type) {
        var t = TYPES[type], on = !!c && c.type === type;
        inside.append(row(on, on ? t.label + " · " + c.name : t.label, t.ok ? t.about : "Tidak didukung browser ini. Pakai Chrome atau Edge.", on ? "Ganti" : "Sambungkan", t.ok, function () {
          say("Pilih printer di jendela browser…");
          wires[type].ask().then(function (d) {
            keep(role, {type: type, name: d.name, id: d.id, lang: c && c.lang || (role === "label" ? "tspl" : "escpos"), baud: 9600, gap: c && c.gap || 2});
            live[role] = d.device; say(d.name + " tersambung. Tekan Tes cetak untuk memastikan.", "good"); show();
          }).catch(function (e) { say(/No device|cancel|chosen|selected/i.test(e.message) ? "Tidak ada printer yang dipilih." : "Tidak bisa tersambung: " + e.message, "bad"); });
        }));
      });
      if (c && role === "label") inside.append(pickBox("Bahasa printer", LANGS, c.lang, function (v) { set("lang", v); }), pickBox("Jarak antar label di rol", {0: "Tanpa jarak (kertas menerus)", 2: "2 mm (umum)", 3: "3 mm", 4: "4 mm"}, c.gap, function (v) { set("gap", v); }),
        fineTuning(c));
      if (c && c.type === "serial") inside.append(pickBox("Kecepatan port (hanya kabel serial)", {9600: "9600", 19200: "19200", 38400: "38400", 115200: "115200"}, c.baud, function (v) { set("baud", v); }));
      if (!c) inside.append(make("p", "t", "Ingin tanpa jendela cetak dengan printer Windows? Jadikan printer itu printer utama, lalu buka Chrome dari pintasan yang diberi tambahan --kiosk-printing."));
      var go = make("button", "p", "Tes cetak"), done = make("button", "", "Selesai"); go.type = done.type = "button"; go.disabled = !c; done.onclick = function () { box.close(); };
      go.onclick = function () { sending((test || self)(role), "Terkirim ke printer. Periksa kertasnya."); };
      foot.append(go, done);
    }
    say(""); show(); box.showModal(); return box;
  }
  function self(role) {      // a small page of its own, for screens that have nothing to print yet
    var wide = role === "label" ? 50 : 48, el = make("div"); el.style.cssText = "position:fixed;left:-9999px;top:0;width:" + wide + "mm;" + (role === "label" ? "height:30mm;" : "") + "padding:2mm;background:#fff;color:#000;font:600 10pt/1.4 sans-serif;text-align:center";
    el.append(make("div", "", "TES CETAK"), make("div", "", new Date().toLocaleString("id-ID")), make("div", "", "Printer siap dipakai")); document.body.appendChild(el);
    var done = function () { el.remove(); };
    var job = role === "label" ? api.labels([el], {w: 50, h: 30}) : api.receipt(el, {dots: 384, copies: 1, cut: true});
    job.then(done, done); return job;
  }
  function position() {      // a frame 1 mm inside the paper of this page: shows how far the print is off
    var p = api.paper || {w: 50, h: 30}, el = make("div"), box = make("div", "", p.w + " × " + p.h + " mm");
    el.style.cssText = "position:fixed;left:-9999px;top:0;background:#fff;color:#000;width:" + p.w + "mm;height:" + p.h + "mm";
    box.style.cssText = "position:absolute;inset:1mm;border:.4mm solid #000;box-sizing:border-box;display:flex;align-items:center;justify-content:center;font:600 7pt/1 sans-serif";
    el.append(box); document.body.appendChild(el); var done = function () { el.remove(); }, job = api.labels([el], p); job.then(done, done); return job;
  }
  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-printer]"); if (b) { e.preventDefault(); dialog(b.dataset.printer, api["test_" + b.dataset.printer]); }
  });
})();
