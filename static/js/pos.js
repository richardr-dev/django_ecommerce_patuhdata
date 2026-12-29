/* Kasir (POS) selling screen: cart, totals, payment sheet. The server is the authority on prices,
   stock and totals (pos/services.py:sell); this file only mirrors its arithmetic for the display. */
(function () {
  "use strict";
  var setup = JSON.parse(document.getElementById("pos-setup").textContent);
  var fromServer = setup.products, products = fromServer, cart = [], category = "", idem = newKey(), busy = false;
  var $ = function (id) { return document.getElementById(id); };
  var grid = $("grid"), linesBox = $("lines"), q = $("q"), disc = $("disc"), payDialog = $("pay-dialog"), doneDialog = $("done-dialog");

  function newKey() { return (window.crypto && crypto.randomUUID) ? crypto.randomUUID().replace(/-/g, "") : String(Date.now()) + Math.random().toString(16).slice(2); }
  function rp(n) { n = Math.round(n); return (n < 0 ? "−" : "") + "Rp" + Math.abs(n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, "."); }
  function digits(text) { return parseInt(String(text || "").replace(/[^\d]/g, ""), 10) || 0; }
  function esc(text) { var d = document.createElement("div"); d.textContent = text; return d.innerHTML; }
  function toast(text) { var t = $("toast"); t.textContent = text; t.hidden = false; clearTimeout(toast.timer); toast.timer = setTimeout(function () { t.hidden = true; }, 3200); }
  function money(el) { el.addEventListener("input", function () { var n = digits(el.value); el.value = n ? n.toString().replace(/\B(?=(\d{3})+(?!\d))/g, ".") : ""; }); }

  /* A picked customer's own prices (outlet setting "Pakai daftar harga pelanggan"), else the shelf price. */
  var BUYERS = "/books/pos/" + setup.register + "/pelanggan/", ownPrices = {};
  function priceOf(x) { var own = ownPrices[x.id]; return own === undefined ? (x.shelf === undefined ? x.price : x.shelf) : own; }

  /* ---- catalog ---- */
  function categories() {
    var seen = {}, list = [];
    products.forEach(function (p) { if (p.category && !seen[p.category]) { seen[p.category] = 1; list.push(p.category); } });
    var box = $("cats"); box.innerHTML = "";
    if (!list.length) { box.hidden = true; return; }
    [""].concat(list.sort()).forEach(function (name) {
      var b = document.createElement("button"); b.type = "button"; b.textContent = name || "Semua"; b.setAttribute("role", "tab");
      b.setAttribute("aria-selected", name === category ? "true" : "false");
      b.addEventListener("click", function () { category = name; categories(); draw(); });
      box.appendChild(b);
    });
  }
  function matches() {
    var words = q.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    return products.filter(function (p) {
      if (category && p.category !== category) return false;
      var hay = (p.name + " " + (p.variant || "") + " " + p.sku + " " + (p.codes || []).concat((p.units || []).map(function (u) { return u[2]; })).join(" ")).toLowerCase();
      return words.every(function (w) { return hay.indexOf(w) >= 0; });
    });
  }
  function draw() {
    var found = matches(); grid.innerHTML = ""; $("none").hidden = found.length > 0;
    found.slice(0, 240).forEach(function (p) {
      var b = document.createElement("button"); b.type = "button"; b.className = "pos-item" + (p.stock === 0 ? " out" : "");
      var stock = p.stock === null ? "" : '<span class="' + (p.stock <= 3 ? "low" : "") + '">stok ' + p.stock + "</span>";
      b.innerHTML = "<b>" + esc(p.name) + "</b>" + (p.variant ? '<em class="pos-size">' + esc(p.variant) + "</em>" : "") + '<small><span>' + esc(p.sku) + "</span>" + stock + '</small><span class="price">' + rp(priceOf(p)) + "</span>";
      b.addEventListener("click", function () { add(p); });
      grid.appendChild(b);
    });
  }
  function add(p, count) {   // count: the pcs in a scanned dus
    var line = cart.filter(function (l) { return l.id === p.id; })[0];
    var want = (line ? line.qty : 0) + (count || 1);
    var label = p.variant ? p.name + " / " + p.variant : p.name;
    if (p.stock !== null && want > p.stock) { toast("Stok " + label + " di outlet ini tinggal " + p.stock + "."); return; }
    if (line) line.qty = want; else cart.push(lineOf(p, want));
    render();
  }
  function lineOf(p, qty) {
    return {id: p.id, name: p.variant ? p.name + " / " + p.variant : p.name, sku: p.sku, shelf: p.price, price: priceOf(p), qty: qty, discount: 0, stock: p.stock, pid: p.pid, tiers: p.tiers || [], base: p.base || "pcs", units: p.units || []};
  }
  function inUnits(l) {   // 27 pcs of a dus of 12: "2 dus + 3 pcs"
    var u = l.units.filter(function (x) { return x[1] <= l.qty; }).pop(); if (!u) return "";
    var rest = l.qty % u[1];
    return " · " + Math.floor(l.qty / u[1]) + " " + u[0] + (rest ? " + " + rest + " " + l.base : "");
  }

  /* ---- cart ---- */
  function figures() {
    var shelf = cart.reduce(function (s, l) { return s + l.qty * l.price - l.discount; }, 0), d = Math.min(digits(disc.value), shelf);
    var net = shelf - d, tax = 0, total = net;
    if (setup.taxRate) {
      // PPN in whole rupiah rounded down, as the server books it (services.vat_amount)
      if (setup.inclusive) tax = Math.floor(net / (1 + setup.taxRate / 100) * setup.taxRate / 100 + 1e-6);
      else { tax = Math.floor(net * setup.taxRate / 100 + 1e-6); total = net + tax; }
    }
    var payable = setup.rounding > 1 ? Math.floor(total / setup.rounding) * setup.rounding : Math.round(total);
    return {shelf: shelf, discount: d, tax: tax, total: total, payable: payable, rounding: payable - total};
  }
  /* Harga grosir: the units of one product on the receipt (all sizes) decide, the lower price wins (orders/wholesale.py). */
  function quantityPrices() {
    cart.forEach(function (l) {
      var n = cart.reduce(function (s, x) { return s + (x.pid === l.pid ? x.qty : 0); }, 0), price = priceOf(l);
      l.tiers.forEach(function (t) { if (n >= t[0] && t[1] < price) { price = t[1]; } });
      l.grosir = price < priceOf(l); l.price = price; l.discount = Math.min(l.discount, l.qty * price);
    });
  }
  function render() {
    quantityPrices();
    linesBox.innerHTML = ""; linesBox.closest(".pos-cart").classList.toggle("is-empty", !cart.length);   // a phone hides an empty cart
    if (!cart.length) linesBox.innerHTML = '<p class="pos-empty">Pilih produk di kiri atau scan SKU.</p>';
    cart.forEach(function (l, i) {
      var row = document.createElement("div"); row.className = "pos-line";
      row.innerHTML = '<div><div class="name">' + esc(l.name) + '</div><div class="meta">' + esc(l.sku) + " · " + rp(l.price) + (l.grosir ? " · harga grosir" : "") + esc(inUnits(l)) + '</div></div>' +
        '<div class="amt">' + rp(l.qty * l.price - l.discount) + '</div>' +
        '<div class="pos-qty"><button type="button" data-a="dec" aria-label="Kurangi">−</button><input data-a="qty" inputmode="numeric" aria-label="Jumlah ' + esc(l.name) + '" value="' + l.qty + '">' +
        '<button type="button" data-a="inc" aria-label="Tambah">+</button><input class="ld" data-a="disc" inputmode="numeric" aria-label="Diskon ' + esc(l.name) + '" placeholder="diskon Rp" value="' + (l.discount || "") + '">' +
        '<button type="button" class="rm" data-a="rm" aria-label="Hapus ' + esc(l.name) + '">×</button></div>' +
        (l.units.length ? '<div class="pos-units">' + l.units.map(function (u) { return '<button type="button" data-a="unit" data-n="' + u[1] + '">+1 ' + esc(u[0]) + " (" + u[1] + ")</button>"; }).join("") + "</div>" : "");
      row.addEventListener("click", function (e) {
        var a = e.target.dataset.a; if (!a || e.target.tagName !== "BUTTON") return;
        if (a === "inc" || a === "unit") {
          var more = a === "unit" ? Number(e.target.dataset.n) : 1;
          if (l.stock !== null && l.qty + more > l.stock) { toast("Stok tinggal " + l.stock + "."); return; }
          l.qty += more;
        }
        if (a === "dec") { l.qty -= 1; if (l.qty < 1) cart.splice(i, 1); }
        if (a === "rm") cart.splice(i, 1);
        render();
      });
      row.addEventListener("change", function (e) {
        var a = e.target.dataset.a, n = digits(e.target.value);
        if (a === "qty") { if (l.stock !== null && n > l.stock) { toast("Stok tinggal " + l.stock + "."); n = l.stock; } l.qty = n; if (l.qty < 1) cart.splice(i, 1); }
        if (a === "disc") l.discount = Math.min(n, l.qty * l.price);
        render();
      });
      linesBox.appendChild(row);
    });
    var f = figures();
    $("sub").textContent = rp(f.shelf - f.discount);
    $("tax-row").hidden = !setup.taxRate; $("tax").textContent = rp(f.tax);
    $("tax-label").textContent = setup.inclusive ? "Termasuk PPN " + setup.taxRate + "%" : "PPN " + setup.taxRate + "%";
    $("round-row").hidden = Math.abs(f.rounding) < 1; $("round").textContent = rp(f.rounding);
    $("total").textContent = rp(f.payable); $("hold").disabled = !cart.length; $("pay").disabled = !cart.length || f.payable <= 0;
  }

  /* ---- selling without a connection ----
     A receipt the server could not be reached for stays in this browser with its key and is sent again until the
     server answers. The key makes a second arrival return the first receipt, so sending twice is safe. */
  var QUEUE = "pd-pos-queue:" + setup.register, sending = false, online = true, WAIT = 12000;
  function queued() { try { return JSON.parse(localStorage.getItem(QUEUE)) || []; } catch (e) { return []; } }
  function keep(list) { try { localStorage.setItem(QUEUE, JSON.stringify(list)); return true; } catch (e) { return false; } }
  function change(key, how) { keep(queued().map(function (s) { return s.body.idem === key ? how(s) : s; }).filter(Boolean)); }
  function held(list) {   // the server's stock less what the waiting receipts already handed over
    var out = {};
    queued().forEach(function (s) { s.body.lines.forEach(function (l) { out[l.id] = (out[l.id] || 0) + l.qty; }); });
    return list.map(function (p) { return p.stock === null || !out[p.id] ? p : Object.assign({}, p, {stock: Math.max(p.stock - out[p.id], 0)}); });
  }
  function post(body) {   // {status: "ok" | "refused" | "unreachable" | "login", data}
    var stop = window.AbortController ? new AbortController() : null, timer = setTimeout(function () { if (stop) stop.abort(); }, WAIT);
    return fetch(window.location.pathname + window.location.search, {method: "POST", credentials: "same-origin", signal: stop ? stop.signal : undefined,
      headers: {"Content-Type": "application/json", "X-CSRFToken": csrf()}, body: JSON.stringify(body)})
      .then(function (r) {
        if ((r.headers.get("Content-Type") || "").indexOf("json") < 0) return {status: r.status >= 500 ? "unreachable" : "login"};
        return r.json().then(function (data) { return {status: r.ok ? "ok" : "refused", data: data}; });
      })
      .catch(function () { return {status: "unreachable"}; })
      .then(function (res) { clearTimeout(timer); online = res.status !== "unreachable"; return res; });
  }
  function showQueue() {
    var list = queued(), refused = list.filter(function (s) { return s.error; }).length;
    $("offline-bar").hidden = online && !list.length;
    $("offline-bar").classList.toggle("bad", refused > 0);
    $("offline-text").textContent = (online ? "" : "Tidak ada koneksi. Anda tetap bisa berjualan. ") +
      (list.length ? list.length + " struk menunggu dikirim" + (refused ? ", " + refused + " perlu diperiksa." : ".") : "");
    $("queue-open").hidden = !list.length;
    var box = $("queue-list"); box.innerHTML = "";
    list.forEach(function (s) {
      var li = document.createElement("li");
      li.innerHTML = "<div><b>" + esc(s.temp) + "</b><span>" + rp(s.total) + "</span></div><small>" + esc(new Date(s.body.offline.at).toLocaleString("id-ID")) + " · " + esc(s.body.offline.by) + " · " + esc(s.items) + "</small>" +
        (s.error ? '<p class="pos-error">' + esc(s.error) + "</p>" : "");
      if (s.error && setup.canDrop) {
        var b = document.createElement("button"); b.type = "button"; b.className = "pos-text"; b.textContent = "Hapus struk ini…";
        b.addEventListener("click", function () { drop(s, li); }); li.appendChild(b);
      }
      box.appendChild(li);
    });
    if (!list.length && $("queue-dialog").open) $("queue-dialog").close();
  }
  function drop(sale, li) {
    if (li.querySelector("form")) return;
    var form = document.createElement("form");
    form.innerHTML = '<label>Alasan (barang dan uang sudah dikembalikan)<input maxlength="300" required minlength="5"></label><button class="pos-btn">Hapus</button>';
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      post({drop: sale.body.idem, reason: form.querySelector("input").value, total: sale.total, items: sale.items, offline: sale.body.offline}).then(function (res) {
        if (res.status !== "ok") { toast((res.data && res.data.error) || "Belum terhubung. Coba lagi nanti."); return; }
        change(sale.body.idem, function () { return null; }); refresh();
        toast(res.data.dropped ? "Struk dihapus dan dicatat." : "Struk ini ternyata sudah masuk pembukuan.");
      });
    });
    li.appendChild(form); form.querySelector("input").focus();
  }
  function refresh() { products = held(fromServer); draw(); showQueue(); showShift(); }
  function sendQueue() {
    if (sending || busy) return Promise.resolve();
    var list = queued(); if (!list.length) return Promise.resolve();
    sending = true; var sent = 0;
    function next(i) {
      if (i >= list.length) return Promise.resolve();
      return post(list[i].body).then(function (res) {
        if (res.status === "unreachable") return;                     // still down: the rest waits too
        if (res.status === "login") { toast("Sesi habis. Muat ulang halaman dan masuk lagi untuk mengirim struk."); return; }
        if (res.status === "ok") { sent += 1; book(res.data); change(list[i].body.idem, function () { return null; }); }
        else change(list[i].body.idem, function (s) { s.error = (res.data && res.data.error) || "Ditolak."; return s; });
        return next(i + 1);
      });
    }
    return next(0).then(function () { sending = false; if (sent) toast(sent + " struk offline sudah terkirim."); refresh(); });
  }
  function sellOffline(body, f, tenderSum) {
    var now = new Date(), temp = "SMT-" + body.idem.slice(0, 6).toUpperCase();
    var items = cart.map(function (l) { return l.qty + " × " + l.name; }).join(", ");
    body.offline = {at: now.toISOString(), by: setup.cashier};
    // The price the buyer paid: a price changed meanwhile is refused for a cashier and settled by a manager.
    body.lines.forEach(function (l, i) { l.price = cart[i].price; });
    if (!keep(queued().concat([{body: body, temp: temp, total: f.payable, items: items}]))) return false;
    var rows = cart.map(function (l) { return l.name + "\n  " + l.qty + " x " + rp(l.price) + (l.discount ? " - " + rp(l.discount) : "") + " = " + rp(l.qty * l.price - l.discount); });
    $("temp-receipt").textContent = [document.querySelector(".pos-where b").textContent, "STRUK SEMENTARA " + temp, now.toLocaleString("id-ID"), "Kasir: " + setup.cashier, ""]
      .concat(rows, ["", f.discount ? "Diskon " + rp(f.discount) : null, setup.taxRate ? $("tax-label").textContent + " " + rp(f.tax) : null, "TOTAL " + rp(f.payable), "Dibayar " + rp(tenderSum), "Kembali " + rp(tenderSum - f.payable), "", "Struk resmi dibuat setelah kasir terhubung lagi."])
      .filter(function (x) { return x !== null; }).join("\n");
    done("Struk sementara " + temp + " · " + rp(f.payable) + ". Dikirim otomatis saat koneksi kembali.", tenderSum - f.payable, "");
    return true;
  }

  /* ---- a sale on hold ----
     The buyer went back for one more thing: the cart waits in this browser and the next buyer is served. Nothing is
     booked and no stock is reserved; prices and stock are read again when the sale continues. */
  var HOLD = "pd-pos-hold:" + setup.register;
  function waiting() { try { return JSON.parse(localStorage.getItem(HOLD)) || []; } catch (e) { return []; } }
  function keepWaiting(list) { try { localStorage.setItem(HOLD, JSON.stringify(list)); } catch (e) { return false; } showWaiting(); return true; }
  function hold() {
    if (!cart.length) return false;
    var sale = {id: newKey(), at: new Date().toISOString(), by: setup.cashier, total: figures().payable, discount: disc.value, picked: picked, buyer: $("buyer").value, phone: $("phone").value,
      items: cart.map(function (l) { return l.qty + " × " + l.name; }).join(", "), lines: cart.map(function (l) { return {id: l.id, qty: l.qty, discount: l.discount}; })};
    if (!keepWaiting(waiting().concat([sale]))) { toast("Perangkat ini tidak bisa menyimpan keranjang."); return false; }
    reset(); return true;
  }
  function resume(id) {
    var sale = waiting().filter(function (s) { return s.id === id; })[0]; if (!sale) return;
    if (cart.length && !hold()) return;                  // the buyer at the counter changes places with the one waiting
    keepWaiting(waiting().filter(function (s) { return s.id !== id; }));
    var gone = 0, short = [];
    sale.lines.forEach(function (l) {
      var p = products.filter(function (x) { return x.id === l.id; })[0]; if (!p) { gone += 1; return; }
      var line = lineOf(p, l.qty); line.discount = l.discount; cart.push(line);
      if (p.stock !== null && l.qty > p.stock) short.push(line.name + " tinggal " + p.stock);
    });
    disc.value = sale.discount || ""; $("hold-dialog").close(); render();
    if (sale.picked) choose(sale.picked); else { $("buyer").value = sale.buyer || ""; $("phone").value = sale.phone || ""; }
    if (gone) toast(gone + " barang sudah tidak dijual dan tidak ikut dimuat."); else if (short.length) toast("Stok berubah: " + short.join(", ") + ".");
  }
  function showWaiting() {
    var list = waiting(), box = $("hold-list"); box.innerHTML = "";
    $("hold-open").hidden = !list.length; $("hold-open").textContent = "Ditahan (" + list.length + ")";
    list.forEach(function (s) {
      var li = document.createElement("li"), name = (s.picked && s.picked.name) || s.buyer || "Tanpa nama";
      li.innerHTML = "<div><b>" + esc(name) + "</b><span>" + rp(s.total) + "</span></div><small>" + esc(new Date(s.at).toLocaleString("id-ID", {dateStyle: "short", timeStyle: "short"})) + " · " + esc(s.by) + " · " + esc(s.items) + "</small>" +
        '<p class="pos-hold-act"><button type="button" class="pos-text">Hapus</button><button type="button" class="pos-btn">Lanjutkan</button></p>';
      var act = li.querySelectorAll("button");
      act[0].addEventListener("click", function () {      // a second press, so one slip does not lose a cart
        if (act[0].dataset.sure) { keepWaiting(waiting().filter(function (x) { return x.id !== s.id; })); return; }
        act[0].dataset.sure = "1"; act[0].textContent = "Tekan lagi untuk menghapus";
      });
      act[1].addEventListener("click", function () { resume(s.id); });
      box.appendChild(li);
    });
    if (!list.length && $("hold-dialog").open) $("hold-dialog").close();
  }

  /* ---- payment ---- */
  var tenderInputs = Array.prototype.slice.call(document.querySelectorAll("[data-tender]"));
  function tendered() { var t = {}; tenderInputs.forEach(function (el) { t[el.dataset.tender] = digits(el.value); }); return t; }
  function payState() {
    var f = figures(), t = tendered(), sum = t.cash + t.qris + t.edc + t.transfer, nonCash = sum - t.cash, box = $("change").parentNode;
    var diff = sum - f.payable, ok = diff >= 0 && nonCash <= f.payable;
    $("change-label").textContent = nonCash > f.payable ? "Non-tunai melebihi total" : diff >= 0 ? "Kembali" : "Kurang";
    $("change").textContent = rp(Math.abs(diff)); box.className = "pos-change " + (ok ? "ok" : "short");
    $("acct-wrap").hidden = !t.transfer; $("finish").disabled = !ok || busy;
  }
  function openPay() {
    if (!cart.length) return;
    payDialog.showModal(); startSheet();
  }
  function startSheet() {
    var f = figures(); $("due").textContent = rp(f.payable); $("pay-error").hidden = true;
    tenderInputs.forEach(function (el) { el.value = ""; }); $("ref").value = "";
    var quick = $("quick"); quick.innerHTML = "";
    var notes = [f.payable].concat([10000, 20000, 50000, 100000].map(function (n) { return Math.ceil(f.payable / n) * n; }));
    notes.filter(function (n, i) { return notes.indexOf(n) === i; }).slice(0, 5).forEach(function (n, i) {
      var b = document.createElement("button"); b.type = "button"; b.textContent = i === 0 ? "Uang pas" : rp(n);
      b.addEventListener("click", function () { var cash = tenderInputs[0]; cash.value = n; cash.dispatchEvent(new Event("input")); payState(); });
      quick.appendChild(b);
    });
    payState(); tenderInputs[0].focus();
  }
  /* The buyer: type a name or a number, pick the customer found, or leave a new number and the server adds them. */
  var picked = null, lookup;
  function choose(c) {
    if (!c.list) { pick(c); return; }
    // The customer has their own prices: they are on the screen before the money is counted, or the pick is refused.
    fetch(BUYERS + "?harga=" + encodeURIComponent(c.id), {credentials: "same-origin"}).then(function (r) { if (!r.ok) throw 0; return r.json(); })
      .then(function (data) { ownPrices = data.prices; pick(c); }).catch(function () { toast("Harga khusus " + c.name + " tidak bisa dimuat. Coba lagi."); });
  }
  function reprice() {
    var before = figures().payable;
    render(); draw(); if (payDialog.open && figures().payable !== before) startSheet();
  }
  function pick(c) {
    picked = c; if (!c || !c.list) ownPrices = {};
    $("cart-buyer").hidden = !c; $("cart-buyer").textContent = c ? c.name + (c.list ? " · harga " + c.list : "") : ""; reprice(); $("buyer-list").hidden = true; $("buyer-picked").hidden = !c; $("phone-wrap").hidden = !!c;
    if (c) { $("buyer").value = c.name; $("phone").value = ""; $("buyer-picked").firstChild.textContent = "Pelanggan terdaftar" + (c.phone ? " · " + c.phone : "") + (c.list ? " · harga " + c.list : ""); }
  }
  function findBuyer(text) {
    clearTimeout(lookup); $("buyer-list").hidden = true;
    if (text.trim().length < 3 || !online) return;
    lookup = setTimeout(function () {
      fetch(BUYERS + "?q=" + encodeURIComponent(text), {credentials: "same-origin"}).then(function (r) { return r.json(); }).then(function (data) {
        if (picked || (text !== $("buyer").value && text !== $("phone").value)) return;      // typed on meanwhile
        var box = $("buyer-list"); box.innerHTML = ""; box.hidden = !data.customers.length;
        data.customers.forEach(function (c) {
          var b = document.createElement("button"); b.type = "button";
          b.innerHTML = "<b>" + esc(c.name) + "</b><span>" + esc([c.company, c.phone, c.list].filter(Boolean).join(" · ")) + "</span>";
          b.addEventListener("click", function () { choose(c); }); box.appendChild(b);
        });
      }).catch(function () { /* no connection: the name and number typed still go with the receipt */ });
    }, 250);
  }
  function csrf() { return document.querySelector("[name=csrfmiddlewaretoken]").value; }
  function finish() {
    if (busy) return;
    var f = figures(), t = tendered(), tenders = [];
    Object.keys(t).forEach(function (method) {
      if (t[method]) tenders.push({method: method, amount: t[method], reference: method === "cash" ? "" : $("ref").value, account: method === "transfer" ? $("acct").value : null});
    });
    var phone = picked ? "" : $("phone").value.trim();
    if (phone && phone.replace(/\D/g, "").length < 9) { $("pay-error").textContent = "Nomor HP pembeli tidak lengkap."; $("pay-error").hidden = false; $("phone").focus(); return; }
    busy = true; payState(); $("pay-error").hidden = true;
    var body = {idem: idem, discount: f.discount, buyer: $("buyer").value, customer: picked ? picked.id : null, phone: phone, tenders: tenders,
      lines: cart.map(function (l) { return {id: l.id, qty: l.qty, discount: l.discount}; })};
    post(body).then(function (res) {
      busy = false;
      var refused = res.status === "refused" ? (res.data.error || "Transaksi gagal disimpan.") : "";
      if (res.status === "ok") { book(res.data); products = held(fromServer); showQueue(); done("Struk " + res.data.number + " · " + rp(res.data.total), res.data.change, res.data.receipt + "?print=1", res.data.whatsapp); sendQueue(); return; }
      if (!refused && !sellOffline(body, f, t.cash + t.qris + t.edc + t.transfer)) refused = "Koneksi terputus dan perangkat ini tidak bisa menyimpan struk. Tekan Selesaikan lagi: transaksi tidak akan tercatat dua kali.";
      if (refused) { $("pay-error").textContent = refused; $("pay-error").hidden = false; payState(); return; }
      if (res.status === "login") toast("Sesi habis. Struk disimpan; muat ulang halaman dan masuk lagi untuk mengirimnya.");
      products = held(fromServer); showQueue();
    });
  }
  function done(text, back, receipt, whatsapp) {
    $("done-wa").hidden = !whatsapp; $("done-wa").href = whatsapp || "#";
    payDialog.close(); $("done-number").textContent = text; $("done-change").textContent = rp(back);
    var print = $("done-print"); print.href = receipt || "#"; print.dataset.temp = receipt ? "" : "1";
    if (receipt) print.target = "_blank"; else print.removeAttribute("target");
    showShift(); doneDialog.showModal(); $("done-next").focus();
    if (setup.print && setup.print.auto) printReceipt(true);
  }
  /* Straight to this device's thermal printer when one is connected, else the print window; the sale is already
     booked, so a printer that fails only says so and never holds up the queue. */
  function direct() { return !!(window.pdPrinter && window.pdReceipt && pdPrinter.direct("receipt")); }
  function printReceipt(drawer) {
    var link = $("done-print"), temp = !!link.dataset.temp, p = setup.print || {};
    if (!window.pdPrinter || !window.pdReceipt) { if (temp) window.print(); return; }
    var job;
    if (!temp) job = pdReceipt.load(link.href.replace("?print=1", "")).then(function (doc) { return pdReceipt.print(doc, drawer); });
    else if (direct()) {
      var slip = document.createElement("pre"); slip.textContent = $("temp-receipt").textContent;
      slip.style.cssText = "position:fixed;left:-9999px;top:0;margin:0;background:#fff;color:#000;font:12px/1.5 monospace;white-space:pre-wrap;width:" + (p.width === "58" ? "48mm" : "72mm");
      document.body.appendChild(slip);
      job = pdPrinter.receipt(slip, {dots: p.width === "58" ? 384 : 576, copies: p.copies || 1, cut: p.cut, drawer: drawer && p.drawer});
      job.then(function () { slip.remove(); }, function () { slip.remove(); });
    } else { window.print(); return; }
    job.catch(function (e) { toast(e.message); });
  }
  /* The shift's figures: what the server booked plus the receipts still waiting here. The newest stock and figures
     are remembered, because a page reopened without a connection is the copy from when it was last loaded. */
  var LAST = "pd-pos-last:" + setup.register, booked = {shift: setup.shift, count: setup.count, total: setup.total};
  try {
    var last = JSON.parse(localStorage.getItem(LAST));
    if (last && last.shift === setup.shift && last.at > setup.at) { booked = {shift: last.shift, count: last.count, total: last.total}; fromServer = last.products; }
  } catch (e) { /* nothing remembered */ }
  function book(data) {
    fromServer = data.products || fromServer; booked.count += 1; booked.total += data.total;
    try { localStorage.setItem(LAST, JSON.stringify({at: data.at, shift: booked.shift, count: booked.count, total: booked.total, products: fromServer})); } catch (e) { /* full: the page's own stock is used */ }
  }
  function showShift() {
    var list = queued(); $("shift-total").textContent = rp(list.reduce(function (n, s) { return n + s.total; }, booked.total));
    $("shift-count").textContent = (booked.count + list.length) + " struk";
  }
  function reset() { cart = []; disc.value = ""; $("buyer").value = ""; $("phone").value = ""; pick(null); idem = newKey(); q.value = ""; doneDialog.close(); render(); draw(); q.focus(); }

  /* ---- wiring ---- */
  var acct = $("acct"); setup.accounts.forEach(function (a) { var o = document.createElement("option"); o.value = a.id; o.textContent = a.name; acct.appendChild(o); });
  tenderInputs.forEach(function (el) { money(el); el.addEventListener("input", payState); }); money(disc);
  disc.addEventListener("input", render);
  $("buyer").addEventListener("input", function () { if (picked) pick(null); findBuyer(this.value); });
  $("phone").addEventListener("input", function () { findBuyer(this.value); });
  $("buyer-picked").querySelector("button").addEventListener("click", function () { pick(null); $("buyer").value = ""; $("buyer").focus(); });
  q.addEventListener("input", draw);
  q.addEventListener("keydown", function (e) {
    if (e.key !== "Enter") return; e.preventDefault();
    var text = q.value.trim().toLowerCase(); if (!text) return;
    // A scanner types the whole code: SKU, barcode or an old code (SKU alias) picks that exact item or size.
    var boxed = null;
    products.forEach(function (p) { (p.units || []).forEach(function (u) { if (u[2] && u[2].toLowerCase() === text) boxed = [p, u[1]]; }); });
    var exact = products.filter(function (p) { return p.sku.toLowerCase() === text || (p.codes || []).some(function (c) { return c.toLowerCase() === text; }); });
    if (boxed && !exact.length) { add(boxed[0], boxed[1]); q.value = ""; draw(); return; }      // the barcode on the carton
    var found = exact.length ? exact : matches();
    if (found.length === 1) { add(found[0]); q.value = ""; draw(); } else if (!found.length) toast("Produk tidak ditemukan: " + q.value);
  });
  $("clear").addEventListener("click", function () { cart = []; $("buyer").value = ""; $("phone").value = ""; pick(null); });
  $("hold").addEventListener("click", function () { if (hold()) toast("Keranjang ditahan. Buka lagi lewat Ditahan."); });
  $("hold-open").addEventListener("click", function () { $("hold-dialog").showModal(); });
  $("pay").addEventListener("click", openPay);
  $("pay-form").addEventListener("submit", function (e) { e.preventDefault(); if (!$("finish").disabled) finish(); });
  $("done-next").addEventListener("click", reset);
  doneDialog.addEventListener("cancel", function (e) { e.preventDefault(); reset(); });
  document.querySelectorAll("[data-close]").forEach(function (b) { b.addEventListener("click", function () { b.closest("dialog").close(); }); });
  document.addEventListener("keydown", function (e) {
    if (e.key === "F2") { e.preventDefault(); if (!payDialog.open && !doneDialog.open) openPay(); }
    if (e.key === "F4") { e.preventDefault(); disc.focus(); }
    if (e.key === "/" && document.activeElement.tagName !== "INPUT") { e.preventDefault(); q.focus(); }
  });
  $("done-print").addEventListener("click", function (e) { if (e.currentTarget.dataset.temp || direct()) { e.preventDefault(); printReceipt(false); } });
  $("queue-open").addEventListener("click", function () { $("queue-dialog").showModal(); });
  $("queue-send").addEventListener("click", function () { sendQueue().then(function () { if (!online) toast("Belum ada koneksi."); }); });
  $("close-shift").addEventListener("click", function (e) {
    if (!queued().length && waiting().length) {
      e.preventDefault(); $("hold-dialog").showModal(); toast("Lanjutkan atau hapus keranjang yang ditahan dulu."); return;
    }
    if (!queued().length) return;
    e.preventDefault(); $("queue-dialog").showModal(); toast("Kirim semua struk dulu, baru tutup shift.");
  });
  // Another tab of this register kept, sent or dropped a receipt: this tab shows it too.
  window.addEventListener("storage", function (e) { if (e.key === QUEUE) refresh(); if (e.key === HOLD) showWaiting(); });
  window.addEventListener("online", function () { online = true; showQueue(); sendQueue(); });
  window.addEventListener("offline", function () { online = false; showQueue(); });
  setInterval(function () { if (queued().some(function (s) { return !s.error; })) sendQueue(); }, 20000);
  if (navigator.onLine === false) online = false;
  if (navigator.storage && navigator.storage.persist) navigator.storage.persist();   // ask the browser not to clear it
  if (navigator.serviceWorker && window.caches) navigator.serviceWorker.register("/kasir/sw.js", {scope: "/books/pos/"}).then(function () { return navigator.serviceWorker.ready; }).then(function () {
    return Promise.all([caches.open("pd-pos-1"), caches.match(location.pathname)]);
  }).then(function (found) {
    // The first visit loaded before the worker was there: keep a copy now. Later visits are kept by the worker.
    var c = found[0]; if (found[1]) return;
    var files = [].map.call(document.querySelectorAll("link[rel=stylesheet],script[src]"), function (el) { return el.href || el.src; });
      files.forEach(function (url) { fetch(url, {mode: url.indexOf(location.origin) === 0 ? "same-origin" : "no-cors"}).then(function (r) { c.put(url, r); }).catch(function () {}); });
      return fetch(location.href, {credentials: "same-origin"}).then(function (r) { if (r.ok && !r.redirected) return c.put(location.pathname, r); });
  }).catch(function () {});
  products = held(fromServer); showShift();
  categories(); draw(); render(); showQueue(); showWaiting(); sendQueue();
})();
