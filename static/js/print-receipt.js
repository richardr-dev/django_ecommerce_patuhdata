/* Prints the receipt on a page (its own page, or one fetched into a hidden frame by the selling screen). */
window.pdReceipt = {
  /* Straight to the thermal printer: only the inner column is drawn, at the full printable width of the head. */
  direct: function (doc, drawer) {
    var paper = doc.getElementById("paper"), d = paper.dataset;
    return pdPrinter.receipt(paper.querySelector(".r-in"), {dots: +d.dots, copies: +d.copies, cut: !!d.cut, drawer: !!(drawer && d.drawer)});
  },
  print: function (doc, drawer) {
    if (pdPrinter.direct("receipt")) return this.direct(doc, drawer);
    var paper = doc.getElementById("paper"), extra = [];
    for (var i = 1; i < +paper.dataset.copies; i++) { var twin = paper.cloneNode(true); twin.removeAttribute("id"); paper.after(twin); extra.push(twin); }
    var win = doc.defaultView; win.focus(); win.print();
    setTimeout(function () { extra.forEach(function (el) { el.remove(); }); }, 1000);
    return Promise.resolve();
  },
  /* The selling screen stays where it is: the receipt is loaded behind it and printed from there. */
  load: function (url) {
    return fetch(url, {credentials: "same-origin"}).then(function (r) { if (!r.ok) throw new Error("Struk belum bisa dibuka. Coba Cetak struk lagi."); return r.text(); }).then(function (html) {
      return new Promise(function (resolve) {
        var old = document.getElementById("receipt-frame"); if (old) old.remove();
        var frame = document.createElement("iframe"); frame.id = "receipt-frame"; frame.title = "Struk"; frame.setAttribute("aria-hidden", "true"); frame.tabIndex = -1;
        frame.style.cssText = "position:fixed;left:-9999px;top:0;width:420px;height:900px;border:0"; frame.onload = function () { resolve(frame.contentDocument); };
        frame.srcdoc = html; document.body.appendChild(frame);
      });
    });
  }
};
