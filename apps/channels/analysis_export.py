"""Paket analisis: every analysis page of one period in one Excel workbook or one PDF, for the owner or a client.

Nothing is computed here: each sheet / section reads the same service as its page (`insights`, `size_analysis`),
so the file always agrees with the screens it summarises."""
from decimal import Decimal

from openpyxl import Workbook

from apps.accounting.exports import Sheet

from . import insights, size_analysis, size_runs

PCT = "0.0"
COUNT = "#,##0"


def collect(store, params, today):
    """The data of every page for one period and channel (restock uses its own base, as on its page)."""
    params = {k: params.get(k) for k in ("range", "date_from", "date_to", "channel")}
    if not (params.get("range") or params.get("date_from")):
        params["range"] = "30d"
    return {
        "overview": insights.overview(store, params, today),
        "channels": insights.channel_profit(store, params, today),
        "products": insights.products(store, params, today),
        "customers": insights.customers(store, params, today),
        "sizes": size_analysis.analyze(store, {**params, "dim": "ukuran"}, today),
        "runs": size_runs.build(store, params, today),
        "restock": insights.restock(store, {"channel": params.get("channel")}, today),
        "timing": insights.timing(store, params, today),
        "baskets": insights.baskets(store, params, today),
    }


def _pct(value):
    return None if value is None else round(float(value), 1)


def summary_rows(o):
    """(label, value, kind) for the Ringkasan sheet and the PDF's first page; kind money / count / pct / text."""
    rows = [("Penjualan bersih", o["net"], "money"), ("Laba kotor", o["profit"], "money"),
        ("Margin kotor (%)", _pct(o["margin"]), "pct"), ("Jumlah invoice", o["invoices"], "count"),
        ("Rata-rata per invoice", o["basket"], "money"), ("Unit terjual", o["units"], "count"),
        ("Perubahan unit vs periode sebelumnya (%)", _pct(o["change"]), "pct"),
        ("Barang kelas A (80% penjualan)", o["a_items"], "count"),
        ("Stok tidak laku (harga pokok)", o["dead_value"], "money"), ("Barang tidak laku", o["dead_count"], "count"),
        ("Pembeli aktif", o["active"], "count"), ("Pembeli baru", o["new"], "count"),
        ("Kembali membeli (%)", _pct(o["repeat_pct"]), "pct"), ("Pelanggan juara", o["champions"], "count"),
        ("Berisiko + tertidur", o["risk"], "count"), ("Barang habis", o["out"], "count"),
        ("Segera habis", o["soon"], "count"), ("Barang perlu dipesan", o["to_order"], "count"),
        ("Nilai saran pesan (harga pokok)", o["order_value"], "money"),
        ("Perkiraan penjualan 4 minggu ke depan", o["next4"], "money")]
    if o.get("best_channel"):
        rows.append(("Channel terbaik (laba setelah iklan)", o["best_channel"]["label"], "text"))
    if o.get("province"):
        rows.append(("Provinsi pembeli terbanyak", o["province"]["name"], "text"))
    if o["top_product"]:
        rows.append(("Barang terlaris", o["top_product"]["label"], "text"))
    if o["top_size"]:
        rows.append(("Ukuran terlaris", str(o["top_size"]["key"]), "text"))
    if o["best_day"]:
        rows.append(("Hari paling ramai", o["best_day"]["day"], "text"))
    if o["best_hour"]:
        rows.append(("Jam paling ramai", f'{o["best_hour"]["hour"]:02d}.00', "text"))
    if o["pair"]:
        rows.append(("Paling sering dibeli bersamaan", f'{o["pair"]["a"]} + {o["pair"]["b"]}', "text"))
    return rows


def workbook(store, data):
    o = data["overview"]
    wb = Workbook()
    period = f'{o["start"]:%d/%m/%Y} s.d. {o["end"]:%d/%m/%Y}'

    s = Sheet(wb, "Ringkasan", store, f"Paket analisis · {period}", first=True)
    s.header("Angka", "Nilai")
    for label, value, kind in summary_rows(o):
        s.add(label, value, fmt={"pct": PCT, "count": COUNT}.get(kind))
    s.blank()
    s.section("Penjualan per minggu (perkiraan: rata-rata minggu terakhir)", 3)
    s.header("Minggu mulai", "Penjualan", "Keterangan")
    for w in o["weeks"]["weeks"]:
        s.add(w["start"], w["value"], "perkiraan" if w["forecast"] else ("berjalan" if w["partial"] else ""))
    s.finish()

    c = data["channels"]
    s = Sheet(wb, "Laba per channel", store, period)
    s.header("Channel", "Pesanan", "Penjualan setelah retur", "Ongkir ditagih", "HPP", "Potongan marketplace",
        "Ongkir dibayar", "Laba sebelum iklan", "Iklan", "Laba setelah iklan", "Margin (%)", "ROAS",
        "Perubahan (%)")
    for r in c["rows"]:
        s.add(r["label"] + (" *" if r["estimated"] else ""), r["orders"], r["kept"], r["shipping"], r["cogs"],
            r["fees"], r["courier"], r["profit"], r["ads"], r["after_ads"], _pct(r["margin"]), _pct(r["roas"]),
            _pct(r["change"]))
        _formats(s, {2: COUNT, 11: PCT, 12: PCT, 13: PCT})
    t = c["total"]
    s.add("Jumlah", t["orders"], t["kept"], "", "", "", "", t["profit"], t["ads"], t["after_ads"], _pct(t["margin"]),
        total=True)
    _formats(s, {2: COUNT, 11: PCT})
    s.add("Iklan umum (tanpa channel)", "", "", "", "", "", "", "", c["general_ads"], c["after_all_ads"])
    if t["estimated"]:
        s.blank()
        s.line("* potongan marketplace sebagian diperkirakan dari tarif (laporan penghasilan belum diimpor).",
            color="526685")
    s.finish("A5")

    p = data["products"]
    s = Sheet(wb, "Produk ABC", store, period)
    s.header("Kelas", "Barang", "SKU", "Unit", "Penjualan bersih", "HPP", "Laba kotor", "Margin (%)", "Porsi (%)",
        "Kumulatif (%)", "Perubahan (%)", "Stok", "Stok cukup (hari)")
    for r in p["rows"]:
        s.add(r["grade"], r["label"], r["sku"], r["units"], r["net"], r["cogs"], r["profit"], _pct(r["margin"]),
            _pct(r["share"]), _pct(r["cumulative"]), _pct(r["change"]), r["stock"], r["cover_days"])
        _formats(s, {4: COUNT, 8: PCT, 9: PCT, 10: PCT, 11: PCT, 12: COUNT, 13: COUNT})
    if p["dead_all"]:
        s.blank()
        s.section("Tidak terjual di periode ini", 4)
        s.header("Barang", "SKU", "Stok", "Nilai (harga pokok)")
        for d in p["dead_all"]:
            s.add(d["label"], d["sku"], d["units"], d["value"])
            _formats(s, {3: COUNT})
    s.finish("A5")

    z = data["sizes"]
    s = Sheet(wb, "Ukuran", store, period)
    s.header("Ukuran", "Unit", "Omzet", "Invoice", "Retur", "Porsi (%)", "Harga rata-rata", "Perubahan (%)", "Stok",
        "Stok cukup (hari)")
    for r in z["rows"]:
        s.add(str(r["key"]), r["units"], r["revenue"], r["invoices"], r["returned"], _pct(r["share"]), r["avg_price"],
            _pct(r["change"]), r["stock"], r["cover_days"])
        _formats(s, {2: COUNT, 4: COUNT, 5: COUNT, 6: PCT, 8: PCT, 9: COUNT, 10: COUNT})
    s.finish("A5")

    if data.get("runs") and data["runs"]["articles"]:
        size_run_sheet(Sheet(wb, "Kurva ukuran", store, period), data["runs"])

    cu = data["customers"]
    s = Sheet(wb, "Pelanggan", store, period)
    s.header("Segmen", "Pembeli", "Porsi pembeli (%)", "Nilai belanja", "Porsi nilai (%)", "Saran")
    for g in cu["segments"]:
        s.add(g["label"], g["count"], _pct(g["share"]), g["value"], _pct(g["value_share"]), g["advice"])
        _formats(s, {2: COUNT, 3: PCT, 5: PCT})
    s.blank()
    s.section("Daftar pembeli", 7)
    s.header("Pelanggan", "No. HP", "Segmen", "Terakhir beli", "Jumlah invoice", "Total belanja", "Rata-rata")
    labels = {g["code"]: g["label"] for g in cu["segments"]}
    for g in cu["segments"]:
        for b in g["buyers"]:
            s.add(b["name"], b["phone"], labels[b["segment"]], b["last"], b["count"], b["value"], b["avg"])
            _formats(s, {5: COUNT})
    s.finish("A5")

    r = data["restock"]
    states = dict(insights.RESTOCK_STATES)
    s = Sheet(wb, "Restock", store, f'dasar {r["base"]} hari terakhir')
    s.header("Barang", "SKU", "Status", f'Terjual {r["base"]} hari', "Per hari", "Stok", "Dalam pesanan",
        "Cukup (hari)", "Habis sekitar", "Saran pesan", "Nilai saran (harga pokok)")
    for row in r["rows"]:
        s.add(row["label"], row["sku"], states.get(row["state"], row["state"]), row["units"], row["speed"],
            row["stock"], row["incoming"], row["days"], row["runs_out"], row["order"], row["order_value"])
        _formats(s, {4: COUNT, 5: "0.00", 6: COUNT, 7: COUNT, 8: COUNT, 10: COUNT})
    s.finish("A5")

    tm = data["timing"]
    s = Sheet(wb, "Jam & hari", store, period)
    s.header("Hari", *[f"{h:02d}" for h in range(24)], "Jumlah")
    for row in tm["rows"]:
        s.add(row["day"], *[c["value"] for c in row["cells"]], row["total"])
        _formats(s, {i: COUNT for i in range(2, 27)} if tm["measure"] != "omzet" else {})
    s.finish("B5")

    b = data["baskets"]
    s = Sheet(wb, "Dibeli bersamaan", store, period)
    s.header("Produk A", "Produk B", "Bersamaan", "Invoice A", "Invoice B", "A lalu B (%)", "B lalu A (%)", "Lift")
    for row in b["rows"]:
        s.add(row["a"], row["b"], row["together"], row["a_count"], row["b_count"], _pct(row["a_then_b"]),
            _pct(row["b_then_a"]), float(row["lift"]))
        _formats(s, {3: COUNT, 4: COUNT, 5: COUNT, 6: PCT, 7: PCT, 8: "0.00"})
    s.finish("A5")
    return wb


def size_run_sheet(s, runs):
    """Kurva ukuran per artikel: one row per size, the artikel's totals first, ukuran putus marked."""
    s.header("Artikel", "Ukuran", "Terjual", "Porsi (%)", "Stok", "Sell-through (%)", f'Seri {runs["seri"]}',
        "Keterangan")
    for a in runs["articles"]:
        s.add(a["label"], "Semua ukuran", a["units"], 100, a["stock"], _pct(a["sell_through"]), "",
            ("Ukuran putus: " + a["broken_text"]) if a["broken"] else ("data masih sedikit" if a["few"] else ""),
            total=True)
        _formats(s, {3: COUNT, 4: PCT, 5: COUNT, 6: PCT})
        for z in a["sizes"]:
            s.add("", z["size"], z["units"], _pct(z["share"]), z["stock"], _pct(z["sell_through"]), z["seri"],
                "habis" if z["out"] else "")
            _formats(s, {3: COUNT, 4: PCT, 5: COUNT, 6: PCT, 7: COUNT})
    s.finish("A5")


def _formats(sheet, formats):
    """Number formats for the row just added (``Sheet.add`` writes every number as money)."""
    row = sheet.row - 1
    for col, fmt in formats.items():
        cell = sheet.ws.cell(row, col)
        if isinstance(cell.value, (int, float, Decimal)) and not isinstance(cell.value, bool):
            cell.number_format = fmt


def pdf(store, data, *, today, channel_label="", base_url="/"):
    """The owner's PDF: key figures, weekly trend with forecast, profit per channel, top products, sizes,
    segments, what to order, busy times and product pairs. Full lists stay in the workbook."""
    from django.template.loader import render_to_string
    from weasyprint import HTML

    profile = getattr(store, "tax_profile", None)
    restock = data["restock"]
    html = render_to_string("merchant/analysis_pack_pdf.html", {
        "company": profile.legal_name if profile and profile.legal_name else store.name,
        "today": today, "channel_label": channel_label,
        "o": data["overview"], "c": data["channels"], "p": data["products"], "cu": data["customers"],
        "r": restock, "tm": data["timing"],
        "top_products": data["products"]["rows"][:20], "top_sizes": data["sizes"]["rows"][:12],
        "to_order": sorted((x for x in restock["rows"] if x["order"] > 0), key=lambda x: -x["order_value"])[:15],
        "top_pairs": data["baskets"]["rows"][:8]})
    return HTML(string=html, base_url=base_url).write_pdf()
