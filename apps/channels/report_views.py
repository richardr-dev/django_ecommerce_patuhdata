import csv
from datetime import date, timedelta
from urllib.parse import quote

from django.contrib.auth.decorators import login_required
from django.db.models import Sum
from django.http import HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from apps.orders.models import Order
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.dates import parse_date, tgl
from apps.shops.permissions import can, roles
from apps.tax.models import Invoice

from . import analytics, sales_export
from .invoice_recap import invoice_recap
from .reporting import sales_report

# Penjualan: Semua · Ke mitra · Bukan mitra (the invoice list's `jenis` filter), on every sales report.
MITRA_TABS = [("", "Semua"), ("mitra", "Ke mitra"), ("non", "Bukan mitra")]


def _jenis(request):
    value = request.GET.get("jenis", "")
    return value if value in ("mitra", "non") else ""


def _has_mitra(store):
    return Invoice.objects.filter(store=store, order__consignment_partner__isnull=False).exists()

REPORT_ROLES = roles("reports.view")


def _period(request):
    today = timezone.localdate()
    start = parse_date(request.GET.get("start", "")) or today.replace(day=1)
    end = parse_date(request.GET.get("end", "")) or today
    if end < start:
        start, end = end, start
    if (end - start).days > 366:
        start = end - timedelta(days=366)
    return start, end


@login_required(login_url="/login/")
def merchant_sales_overview(request):
    """Laporan penjualan semua channel: penjualan, batal/retur, HPP, biaya marketplace, margin."""
    store = _staff_store(request)
    _require_roles(request, store, REPORT_ROLES)
    start, end = _period(request)
    channel = request.GET.get("channel") or None
    if channel not in {code for code, _ in Order.CHANNELS}:
        channel = None
    jenis = _jenis(request)
    report = sales_report(store, start, end, channel=channel, jenis=jenis)
    if request.GET.get("format") == "csv" and request.GET.get("view") == "kategori":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="penjualan-per-kategori-{start}-{end}.csv"'
        writer = csv.writer(response)
        writer.writerow(["Kategori", "Sub-kategori", "Produk", "Unit", "Penjualan", "Porsi %", "HPP",
            "Margin sebelum biaya", "Margin %", "Produk tanpa harga pokok"])
        for group in report["categories"]["rows"]:
            for row, sub in [(group, "")] + [(child, child["name"]) for child in group["children"]]:
                writer.writerow([group["name"], sub, row["products"], row["units"], row["revenue"], row["share"],
                    row["cogs"], row["margin"], row["margin_pct"], row["missing_cost"]])
        return response
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="penjualan-{start}-{end}.csv"'
        writer = csv.writer(response)
        writer.writerow(["Channel", "Pesanan", "Penjualan kotor", "Diskon", "Penjualan bersih",
            "Ongkir", "Retur", "Batal", "HPP", "Biaya marketplace", "Margin", "Margin %", "Iklan",
            "Margin setelah iklan"])
        for row in report["channels"]:
            writer.writerow([row["label"], row["orders"], row["gross"], row["discount"],
                row["net_sales"], row["shipping"], row["returns"], row["cancelled_count"],
                row["cogs"], row["fees"], row["margin"], row["margin_pct"], row["ads"], row["after_ads"]])
        return response
    return render(request, "merchant/sales_overview.html", _merchant_context(request, store,
        report=report, start=start, end=end, channel=channel, channels=Order.CHANNELS,
        jenis=jenis, kinds=MITRA_TABS, has_mitra=bool(jenis) or _has_mitra(store), today=date.today()))


@login_required(login_url="/login/")
def merchant_sales_recon(request):
    """Rekonsiliasi penjualan: one month of marketplace, mitra and direct sales followed to where the money is
    (``sales_recon.build``)."""
    from apps.billing.modules import full_books

    from . import sales_recon
    store = _staff_store(request)
    _require_roles(request, store, REPORT_ROLES)
    today = timezone.localdate()
    month = today.replace(day=1)
    picked = request.GET.get("bulan", "")
    if len(picked) == 7 and picked[4] == "-" and picked.replace("-", "").isdigit():
        year, number = int(picked[:4]), int(picked[5:])
        if 2000 <= year <= 2100 and 1 <= number <= 12:
            month = date(year, number, 1)
    end = (month + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    books = full_books(store)
    data = sales_recon.build(store, month, end, today=today, full_books=books)
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="rekonsiliasi-penjualan-{month:%Y-%m}.csv"'
        writer = csv.writer(response)
        writer.writerow(["Kelompok", "Sumber", "Invoice", "Penjualan", "Retur", "Bersih", "Potongan marketplace",
            "Dana cair", "Masih di marketplace", "Nilai harga jual (mitra)", "Potongan harga mitra", "Diterima",
            "Belum dibayar", "Lewat jatuh tempo", "Sisa rekening mitra"])
        for group in data["groups"]:
            for r in group["rows"]:
                mitra = r["group"] == "mitra"
                writer.writerow([group["label"], r["label"], r["count"], r["sold"], r["returned"], r["net"],
                    r["kept"], r["released"], r.get("at_marketplace", ""), r["retail"] if mitra else "",
                    r["given"] if mitra else "", r["received"], r["outstanding"], r["overdue"],
                    r["account_open"] if r["account_open"] is not None else ""])
        return response
    months, cursor = [], today.replace(day=1)
    for _ in range(12):
        months.append(cursor)
        cursor = (cursor - timedelta(days=1)).replace(day=1)
    return render(request, "merchant/sales_recon.html", _merchant_context(request, store, data=data, month=month,
        months=months, full_books=books))


@login_required(login_url="/login/")
def merchant_channel_recap(request):
    """Rekap invoice per channel: Shopee, Tokopedia, TikTok Shop, Lazada, mitra, toko online…"""
    from apps.accounting import reports as period_tools
    store = _staff_store(request)
    _require_roles(request, store, REPORT_ROLES)
    today = timezone.localdate()
    preset = request.GET.get("period", "this_month")
    start, end, label = period_tools.period(preset, today, parse_date(request.GET.get("start", "")),
        parse_date(request.GET.get("end", "")))
    if request.GET.get("start") and request.GET.get("end"):
        preset = "custom"
    end = min(end, today) if preset != "custom" else end
    jenis = _jenis(request)
    recap = invoice_recap(store, start, end, today=today, jenis=jenis)
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="rekap-channel-{start}-{end}.csv"'
        writer = csv.writer(response)
        writer.writerow(["Channel", "Invoice", "Ditagihkan", "PPN", "Nota kredit", "Bersih",
            "Dibayar", "Belum dibayar", "Lewat jatuh tempo", "Dibatalkan"])
        for row in recap["channels"]:
            writer.writerow([row["label"], row["count"], row["invoiced"], row["tax"],
                row["credited"], row["net"], row["paid"], row["outstanding"], row["overdue"],
                row["void_count"]])
        totals = recap["totals"]
        writer.writerow(["Total", totals["count"], totals["invoiced"], totals["tax"],
            totals["credited"], totals["net"], totals["paid"], totals["outstanding"],
            totals["overdue"], totals["void_count"]])
        return response
    return render(request, "merchant/channel_recap.html", _merchant_context(request, store,
        recap=recap, start=start, end=end, label=label, preset=preset, jenis=jenis, kinds=MITRA_TABS,
        has_mitra=bool(jenis) or _has_mitra(store),
        presets=period_tools.PRESETS))


class _Echo:
    def write(self, value):
        return value


def _stream_csv(dataset, orders, filename, *, contacts):
    from django.http import StreamingHttpResponse
    writer = csv.writer(_Echo())

    def generate():
        yield "\ufeff"  # byte order mark, so Excel reads the accents
        yield writer.writerow(sales_export.DATASETS[dataset][1])
        for row in sales_export.rows(dataset, orders, contacts=contacts):
            yield writer.writerow(row)
    response = StreamingHttpResponse(generate(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}.csv"'
    return response


def _workbook(orders, filename, *, contacts):
    import io

    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font
    book = Workbook(write_only=True)
    for dataset, (title, columns) in sales_export.DATASETS.items():
        sheet = book.create_sheet(title)
        sheet.freeze_panes = "A2"
        head = []
        for name in columns:
            cell = WriteOnlyCell(sheet, value=name)
            cell.font = Font(bold=True)
            head.append(cell)
        sheet.append(head)
        for row in sales_export.rows(dataset, orders, contacts=contacts):
            sheet.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    response = HttpResponse(buffer.getvalue(), content_type="application/vnd.openxmlformats-"
        "officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="{filename}.xlsx"'
    return response


@login_required(login_url="/login/")
def merchant_sales_export(request):
    """Ekspor data penjualan lengkap: baris barang, per pesanan, dan pembayaran, semua channel."""
    from apps.accounting import reports as period_tools
    store = _staff_store(request)
    _require_roles(request, store, REPORT_ROLES)
    today = timezone.localdate()
    preset = request.GET.get("period", "this_month")
    first = Order.objects.filter(store=store).order_by("created_at").values_list(
        "created_at", flat=True).first()
    if preset == "all":
        start, end, label = (timezone.localtime(first).date() if first else today), today, "Semua waktu"
    else:
        start, end, label = period_tools.period(preset, today, parse_date(request.GET.get("start", "")),
            parse_date(request.GET.get("end", "")))
        if request.GET.get("start") and request.GET.get("end"):
            preset = "custom"
    channel = request.GET.get("channel") or None
    if channel not in {code for code, _ in Order.CHANNELS}:
        channel = None
    only_sold = request.GET.get("sold") == "1"
    orders = sales_export.orders_in(store, start, end, channel=channel, only_sold=only_sold)
    name = f"penjualan-{store.slug}-{start}-{end}"
    dataset, fmt = request.GET.get("dataset"), request.GET.get("format")
    contacts = can(request.user, store, "customers.contacts")
    if fmt == "xlsx":
        return _workbook(orders, name, contacts=contacts)
    if fmt == "csv" and dataset in sales_export.DATASETS:
        return _stream_csv(dataset, orders, f"{name}-{dataset}", contacts=contacts)
    totals = orders.aggregate(total=Sum("total"), tax=Sum("tax"), shipping=Sum("shipping_cost"))
    return render(request, "merchant/sales_export.html", _merchant_context(request, store,
        counts=sales_export.counts(orders), totals=totals, start=start, end=end, label=label,
        preset=preset, presets=period_tools.PRESETS + [("all", "Semua waktu")], channel=channel,
        channels=Order.CHANNELS, only_sold=only_sold, datasets=sales_export.DATASETS))


@login_required(login_url="/login/")
def merchant_sales_analytics(request):
    """Analitik penjualan: omzet, channel, pelanggan baru dan lama, lokasi, produk, dan tren."""
    from urllib.parse import urlencode

    from apps.accounting.views import render_partial
    from apps.billing import modules

    from . import size_analysis
    from .invoice_filters import values

    store = _staff_store(request)
    _require_roles(request, store, REPORT_ROLES)
    today = timezone.localdate()
    params, label = _analytics_params(request, today)
    data = analytics.analyze(store, params, today)
    data["label"] = label
    shown = {"range", "date_from", "date_to", "month", "channel", "jenis"}     # already chips in the filter card
    data["active"] = [f for f in data["active"] if not shown.intersection(f["keys"])]
    used = set(Order.objects.filter(store=store).values_list("channel", flat=True))
    selected = values(request.GET, "channel")
    return render_partial(request, "merchant/sales_analytics.html", "merchant/_sales_analytics_body.html",
        _merchant_context(request, store, a=data, presets=size_analysis.PRESETS,
        range_preset=request.GET.get("range") or ("" if request.GET.get("date_from") else "30d"),
        date_from=request.GET.get("date_from", ""), date_to=request.GET.get("date_to", ""),
        channel_choices=[(c, n) for c, n in Order.CHANNELS if c in used], channel=request.GET.get("channel", ""),
        channel_qs=urlencode([("channel", c) for c in selected]), jenis=_jenis(request), kinds=MITRA_TABS,
        has_mitra=bool(_jenis(request)) or _has_mitra(store), analysis_url=request.path,
        full_books=modules.full_books(store)))


def _analytics_params(request, today):
    """Analitik penjualan sits in the Analisis page, so it takes the Analisis periods (7/30/90 hari, 12 bulan…):
    turned into dates here for ``analytics.analyze`` (which reads the invoice list's presets)."""
    from . import size_analysis
    start, end, label = size_analysis.period(request.GET, today)
    params = request.GET.copy()
    for key in ("range", "month", "date_from", "date_to"):
        params.pop(key, None)
    params["date_from"], params["date_to"] = start.isoformat(), end.isoformat()
    return params, label


@login_required(login_url="/login/")
def merchant_sales_analytics_xlsx(request):
    """The analytics dashboard as an Excel workbook: one sheet for each table, same filters."""
    import io

    import openpyxl
    from openpyxl.styles import Font, PatternFill

    store = _staff_store(request)
    _require_roles(request, store, REPORT_ROLES)
    today = timezone.localdate()
    a = analytics.analyze(store, _analytics_params(request, today)[0], today)
    book = openpyxl.Workbook()

    def sheet(title, header, rows, money=()):
        ws = book.create_sheet(title)
        ws.append(header)
        for cell in ws[1]:
            cell.font, cell.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1A66D9")
        for row in rows:
            ws.append([float(v) if hasattr(v, "quantize") else v for v in row])
        for index in money:
            for cell in ws.iter_rows(min_row=2, min_col=index + 1, max_col=index + 1):
                cell[0].number_format = '"Rp"#,##0'
        for column in ws.columns:
            ws.column_dimensions[column[0].column_letter].width = max(12, min(40, max(
                len(str(c.value or "")) for c in column) + 2))
        ws.freeze_panes = "A2"

    book.remove(book.active)
    sheet("Ringkasan", ["Ukuran", "Nilai"], [
        ["Periode", f"{tgl(a['start'])} - {tgl(a['end'])}"], ["Omzet", a["revenue"]],
        ["Omzet periode sebelumnya", a["previous_revenue"]], ["Pesanan", a["orders"]],
        ["Pembeli", a["buyers"]], ["Pembeli baru", a["new"]], ["Pembeli kembali", a["returning"]],
        ["Rata-rata per pesanan", a["avg"]], ["Batal (%)", a["cancel_pct"]], ["Retur (%)", a["return_pct"]],
        ["Margin", a["margin"]["total"]["margin"]], ["Margin (%)", a["margin"]["total"]["margin_pct"]]])
    sheet("Tren", ["Mulai" if a["weekly"] else "Tanggal", "Pesanan", "Omzet"],
        [[s["label"].isoformat(), s["orders"], s["revenue"]] for s in a["series"]], money=(2,))
    sheet("Channel", ["Channel", "Pesanan", "Pembeli", "Omzet", "Porsi (%)", "Rata-rata"],
        [[c["label"], c["orders"], c["buyers"], c["revenue"], c["share"], c["avg"]] for c in a["channels"]],
        money=(3, 5))
    sheet("Margin", ["Channel", "Penjualan bersih", "Harga pokok", "Biaya marketplace", "Margin", "Margin (%)"],
        [[r["label"], r["net_sales"], r["cogs"], r["fees"], r["margin"], r["margin_pct"]]
            for r in a["margin"]["rows"]], money=(1, 2, 3, 4))
    sheet("Provinsi", ["Provinsi", "Pesanan", "Pembeli", "Omzet"],
        [[p["name"], p["orders"], p["buyers"], p["revenue"]] for p in a["provinces"]]
        + ([["Tidak diketahui", a["unknown_province"]["orders"], a["unknown_province"]["buyers"],
            a["unknown_province"]["revenue"]]] if a["unknown_province"] else []), money=(3,))
    sheet("Kota", ["Kota", "Provinsi", "Pesanan", "Pembeli", "Omzet"],
        [[c["name"], c["province"], c["orders"], c["buyers"], c["revenue"]] for c in a["cities"]], money=(4,))
    sheet("Produk", ["Produk", "SKU", "Unit", "Pesanan", "Omzet"],
        [[p["name"], p["sku"], p["units"], p["orders"], p["revenue"]] for p in a["products"]], money=(4,))
    sheet("Pelanggan", ["Pelanggan", "Pesanan", "Omzet", "Channel"],
        [[c["name"], c["orders"], c["revenue"], ", ".join(c["channels"])] for c in a["customers"]], money=(2,))
    out = io.BytesIO()
    book.save(out)
    response = HttpResponse(out.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = (f'attachment; filename="analitik-penjualan-{store.slug}-'
        f'{a["start"]:%Y%m%d}-{a["end"]:%Y%m%d}.xlsx"')
    return response


@login_required(login_url="/login/")
def merchant_size_analysis(request):
    """Analisis ukuran & varian: which size, colour, product or channel sells most, with a daily / weekly /
    monthly trend and a heatmap per size (`size_analysis.analyze`); ``?format=csv`` downloads the ranking."""
    from apps.accounting.views import render_partial
    from apps.catalog.models import Category, Product

    from . import size_analysis

    store = _staff_store(request)
    _require_roles(request, store, REPORT_ROLES)
    data = size_analysis.analyze(store, request.GET, timezone.localdate())
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = (f'attachment; filename="analisis-{data["dim"]}-'
            f'{data["start"]:%Y%m%d}-{data["end"]:%Y%m%d}.csv"')
        response.write("\ufeff")
        writer = csv.writer(response, delimiter=";")
        writer.writerow([data["dim_label"], "Unit terjual", "Omzet (sebelum PPN)", "Invoice", "Harga rata-rata",
            "Unit diretur", "Unit bersih", "Porsi (%)", "Periode sebelumnya", "Perubahan (%)", "Stok sekarang",
            "Stok cukup (hari)"])
        for r in data["rows"]:
            writer.writerow([r["key"], r["units"], r["revenue"], r["invoices"], r["avg_price"], r["returned"], r["net"],
                f'{r["share"]:.1f}', r["previous"], "" if r["change"] is None else f'{r["change"]:.1f}',
                "" if r["stock"] is None else r["stock"], "" if r["cover_days"] is None else r["cover_days"]])
        writer.writerow([])
        writer.writerow(["Tren " + data["grain_label"].lower(), "Unit terjual", "Omzet"])
        for s in data["series"]:
            writer.writerow([s["start"].isoformat(), s["units"], s["revenue"]])
        return response
    used = set(Invoice.objects.filter(store=store).values_list("order__channel", flat=True))
    names = dict(Order.CHANNELS)
    product = None
    if request.GET.get("produk"):
        product = Product.objects.filter(store=store, pk=data.get("product_id") or 0).first()
    return render_partial(request, "merchant/size_analysis.html", "merchant/_size_analysis_body.html",
        _merchant_context(request, store, a=data, presets=size_analysis.PRESETS, dims=size_analysis.DIMENSIONS,
            grains=size_analysis.GRAINS, measures=size_analysis.MEASURES, sorts=size_analysis.SORTS,
            range_preset=request.GET.get("range") or ("" if request.GET.get("date_from") else "30d"),
            date_from=request.GET.get("date_from", ""), date_to=request.GET.get("date_to", ""),
            channel=request.GET.get("channel", ""), q=request.GET.get("q", ""),
            kategori=request.GET.get("kategori", ""), product=product,
            channel_choices=[(c, names.get(c, c)) for c, _ in Order.CHANNELS if c in used],
            categories=Category.objects.filter(store=store).select_related("parent", "parent__parent")))


# The Analisis section: one tab strip over every analysis page (templates/merchant/_analysis_tabs.html).
ANALYSIS_TABS = [   # the one Analisis page: five subjects, each with its analyses (2026-12-11, user: "simplified")
    ("Dasbor", [("merchant-analysis-dashboard", "Dasbor")]),
    ("Ringkasan", [("merchant-analysis-overview", "Ringkasan & email")]),
    ("Penjualan", [("merchant-sales-analytics", "Tren & channel"), ("merchant-analysis-channels", "Laba per channel"),
        ("merchant-analysis-timing", "Jam & hari ramai")]),
    ("Produk", [("merchant-analysis-products", "ABC & margin"), ("merchant-size-analysis", "Ukuran & varian"),
        ("merchant-analysis-baskets", "Dibeli bersamaan")]),
    ("Pelanggan", [("merchant-analysis-customers", "Segmen & retensi")]),
    ("Stok", [("merchant-analysis-restock", "Prakiraan & restock")]),
]

ANALYSIS_PAGES = {
    # page: (service, template, body partial, CSV header, CSV rows)
    "products": ("products", "merchant/analysis_products.html", "merchant/_analysis_products_body.html"),
    "customers": ("customers", "merchant/analysis_customers.html", "merchant/_analysis_customers_body.html"),
    "timing": ("timing", "merchant/analysis_timing.html", "merchant/_analysis_timing_body.html"),
    "baskets": ("baskets", "merchant/analysis_baskets.html", "merchant/_analysis_baskets_body.html"),
    "restock": ("restock", "merchant/analysis_restock.html", "merchant/_analysis_restock_body.html"),
    "channels": ("channel_profit", "merchant/analysis_channels.html", "merchant/_analysis_channels_body.html"),
    "overview": ("overview", "merchant/analysis_overview.html", "merchant/_analysis_overview_body.html"),
    "dashboard": ("variant_dashboard", "merchant/analysis_dashboard.html", "merchant/_analysis_dashboard_body.html"),
}


DETAIL_LISTS = {   # "Lihat semua" on a Dasbor card: breakdown, the filter a row opens, title
    "product": ("produk", "Semua produk"), "size": ("ukuran", "Semua ukuran"), "colour": ("warna", "Semua warna"),
    "buyer": ("pelanggan", "Semua pelanggan"), "channel": ("channel", "Semua channel"),
    "category": ("kategori", "Semua kategori"), "province": ("provinsi", "Semua provinsi"),
    "city": ("kota", "Semua kota"),
    "variant": ("", "Semua varian"),
}
DETAIL_FIELDS = {"produk", "warna", "ukuran", "pelanggan", "channel", "kategori", "provinsi", "kota", "atribut", "varian"}


def _dashboard_detail(request, store):
    """The Dasbor's side panel: one item (a province, product, variant, buyer, channel…) under the page's filters
    with who bought it, what, where and through which channel; or a card's full list ("Lihat semua")."""
    from django.http import Http404

    from . import dashboard, insights
    fields = [f for f in request.GET.get("detail", "").split(",") if f]
    values = request.GET.get("dv", "").split("|")
    params = request.GET.copy()
    today = timezone.localdate()
    names = dict(Order.CHANNELS)
    if fields == ["list"] and values[0].startswith("a:"):
        data = insights.variant_dashboard(store, params, today)
        card = next((e for e in data["extra_cards"] if e["dim"] == values[0]), None)
        if not card:
            raise Http404
        return render(request, "merchant/_dash_detail.html", {"mode": "list", "a": data, "dim": values[0],
            "set": "atribut", "title": f"Semua {card['name'].lower()}", "rows": card["b"]["all"]})
    if fields == ["list"] and values[0] == "artikel":            # every artikel's size run (Kurva ukuran)
        from . import size_runs
        return render(request, "merchant/_dash_detail.html", {"mode": "runs", "runs": size_runs.build(store, params,
            today), "title": "Kurva ukuran semua artikel"})
    if fields == ["list"] and values[0] in DETAIL_LISTS:
        dim = values[0]
        data = insights.variant_dashboard(store, params, today)
        field, title = DETAIL_LISTS[dim]
        rows = data["all_rows"] if dim == "variant" else data["breakdowns"][dim]["all"]
        return render(request, "merchant/_dash_detail.html", {"mode": "list", "a": data, "dim": dim, "set": field,
            "title": title, "rows": rows})
    if not fields or any(f not in DETAIL_FIELDS for f in fields):
        raise Http404
    for f, v in zip(fields, values + [""] * len(fields)):
        params[f] = v
    data = insights.variant_dashboard(store, params, today)
    parts = []
    for f, v in zip(fields, values):
        if f == "produk":
            parts.append(data["product_name"] or "Produk")
        elif f == "channel":
            parts.append(names.get(v, v))
        elif f == "kategori":
            from apps.catalog.models import Category
            parts.append(str(Category.objects.filter(store=store, pk=v).first() or "Kategori") if v.isdigit()
                else dashboard.NO_CATEGORY)
        elif f == "atribut":
            parts.append(v.partition("=")[2] or v)
        elif f == "varian":
            parts.append(f'{data["variant_label"]} · {data["all_rows"][0]["product"]}' if data["all_rows"] else "Varian")
        else:
            parts.append(v)
    kinds = {"atribut": values[fields.index("atribut")].partition("=")[0] if "atribut" in fields else "Atribut",
        "produk": "Produk", "warna": "Warna", "ukuran": "Ukuran", "pelanggan": "Pelanggan",
        "channel": "Channel", "kategori": "Kategori", "provinsi": "Provinsi", "kota": "Kota", "varian": "Varian"}
    kind = "Varian" if set(fields) == {"warna", "ukuran"} else kinds[fields[0]]
    buyer = data["breakdowns"]["buyer"]["all"][0] if "pelanggan" in fields and data["breakdowns"]["buyer"]["all"] else None
    runs = None
    if "produk" in fields and data.get("has_size"):                  # a product's size run, per colour
        from . import size_runs
        runs = size_runs.build(store, params, today)
    return render(request, "merchant/_dash_detail.html", {"mode": "item", "a": data, "fields": fields,
        "detail_set": ",".join(fields), "detail_value": "|".join(values[:len(fields)]), "kind": kind,
        "title": " / ".join(parts), "buyer": buyer, "runs": runs,
        "has_variants": any(r["is_variant"] for r in data["all_rows"]),
        "invoices_url": reverse("merchant-sales-invoices") + "?q=" + quote(values[0]) if "pelanggan" in fields else ""})


def insights_states():
    from .insights import RESTOCK_STATES
    return RESTOCK_STATES


def _size_runs_csv(runs):
    """Kurva ukuran per artikel as CSV: one row per artikel and size, the same figures as the Dasbor panel."""
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (f'attachment; filename="kurva-ukuran-{runs["start"]:%Y%m%d}-'
        f'{runs["end"]:%Y%m%d}.csv"')
    response.write("\ufeff")
    w = csv.writer(response, delimiter=";")
    w.writerow(["Artikel", "Produk", "Warna", "Ukuran", "Terjual", "Porsi (%)", "Stok", "Sell-through (%)",
        f'Seri {runs["seri"]}', "Habis", "Ukuran putus artikel"])
    for a in runs["articles"]:
        for z in a["sizes"]:
            units = int(z["units"]) if z["units"] == int(z["units"]) else z["units"]
            w.writerow([a["label"], a["product"], a["colour"], z["size"], units, f'{z["share"]:.1f}',
                "" if z["stock"] is None else z["stock"],
                "" if z["sell_through"] is None else f'{z["sell_through"]:.1f}', z["seri"],
                "ya" if z["out"] else "", a["broken_text"]])
    return response


def _hide_phones(customers):
    """Shorten the phone numbers in ``insights.customers`` data before any screen or file reads them."""
    from apps.shops.buyer_privacy import mask_phone
    rows = [*customers["listed"], *(b for s in customers["segments"] for b in s["buyers"])]
    for buyer in {id(b): b for b in rows}.values():
        buyer["phone"] = mask_phone(buyer["phone"])


def _analysis_csv(page, data):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="analisis-{page}-{data["start"]:%Y%m%d}-{data["end"]:%Y%m%d}.csv"'
    response.write("﻿")
    w = csv.writer(response, delimiter=";")
    if page == "products":
        w.writerow(["Kelas", "Barang", "SKU", "Unit", "Penjualan bersih", "HPP", "Laba kotor", "Margin (%)",
            "Porsi (%)", "Kumulatif (%)", "Perubahan (%)", "Stok", "Stok cukup (hari)"])
        for r in data["rows"]:
            w.writerow([r["grade"], r["label"], r["sku"], r["units"], r["net"], r["cogs"], r["profit"],
                "" if r["margin"] is None else r["margin"], f'{r["share"]:.1f}', f'{r["cumulative"]:.1f}',
                "" if r["change"] is None else f'{r["change"]:.1f}', "" if r["stock"] is None else r["stock"],
                "" if r["cover_days"] is None else r["cover_days"]])
        w.writerow([])
        w.writerow(["Tidak terjual di periode ini", "SKU", "Stok", "Nilai (harga pokok)"])
        for d in data["dead_all"]:
            w.writerow([d["label"], d["sku"], d["units"], d["value"]])
    elif page == "customers":
        w.writerow(["Pelanggan", "No. HP", "Segmen", "Terakhir beli", "Hari sejak", "Jumlah invoice",
            "Total belanja", "Rata-rata", "R", "F", "M"])
        labels = {s["code"]: s["label"] for s in data["segments"]}
        for b in data["listed"]:
            w.writerow([b["name"], b["phone"], labels[b["segment"]], b["last"].isoformat(), b["days"], b["count"],
                b["value"], b["avg"], b["r"], b["f"], b["m"]])
    elif page == "restock":
        w.writerow(["Barang", "SKU", "Status", f"Terjual {data['base']} hari", "Per hari", "Stok", "Dalam pesanan",
            "Cukup (hari)", "Habis sekitar", "Saran pesan", "Nilai saran (harga pokok)", "Tren (%)"])
        labels = dict(insights_states())
        for r in data["rows"]:
            w.writerow([r["label"], r["sku"], labels[r["state"]], r["units"], r["speed"], r["stock"], r["incoming"],
                "" if r["days"] is None else r["days"], r["runs_out"].isoformat() if r["runs_out"] else "",
                r["order"], r["order_value"], "" if r["trend"] is None else f'{r["trend"]:.0f}'])
    elif page == "channels":
        w.writerow(["Channel", "Pesanan", "Penjualan bersih setelah retur", "Ongkir ditagih", "HPP",
            "Potongan marketplace", "Ongkir dibayar", "Laba sebelum iklan", "Iklan", "Laba setelah iklan",
            "Margin (%)", "ROAS"])
        for r in data["rows"]:
            w.writerow([r["label"], r["orders"], r["kept"], r["shipping"], r["cogs"], r["fees"], r["courier"],
                r["profit"], r["ads"], r["after_ads"], "" if r["margin"] is None else f'{r["margin"]:.1f}',
                "" if r["roas"] is None else f'{r["roas"]:.1f}'])
        w.writerow(["Iklan umum (tanpa channel)", "", "", "", "", "", "", "", data["general_ads"],
            data["after_all_ads"]])
    elif page == "overview":
        w.writerow(["Ukuran", "Nilai"])
        for label, value in (("Periode", f"{data['start']} - {data['end']}"), ("Penjualan bersih", data["net"]),
                ("Laba kotor", data["profit"]), ("Invoice", data["invoices"]), ("Rata-rata per invoice", data["basket"]),
                ("Pembeli aktif", data["active"]), ("Kembali membeli (%)", f'{data["repeat_pct"]:.0f}'),
                ("Berisiko + tertidur", data["risk"]), ("Barang habis", data["out"]), ("Segera habis", data["soon"]),
                ("Perkiraan 4 minggu ke depan", data["next4"]), ("Stok tidak laku", data["dead_value"])):
            w.writerow([label, value])
    elif page == "dashboard":
        w.writerow(["Peringkat", "Produk", "Warna / varian", "Ukuran", "SKU", "Unit", "Omzet", "HPP", "Laba kotor",
            "Margin (%)", "Unit tanpa harga pokok", "Porsi (%)", "Harga rata-rata", "Invoice", "Retur", "Perubahan (%)",
            "Stok", "Stok cukup (hari)"])
        for r in data["all_rows"]:
            w.writerow([r["rank"], r["product"], r["colour"], r["size"], r["sku"], r["units"], r["revenue"],
                r["cost"], r["profit"], "" if r["margin"] is None else f'{r["margin"]:.1f}', r["no_cost"],
                f'{r["share"]:.1f}', r["avg_price"], r["invoices"], r["returned"],
                "" if r["change"] is None else f'{r["change"]:.1f}', "" if r["stock"] is None else r["stock"],
                "" if r["cover_days"] is None else r["cover_days"]])
    elif page == "timing":
        w.writerow(["Hari"] + [f"{h:02d}" for h in range(24)] + ["Jumlah"])
        for row in data["rows"]:
            w.writerow([row["day"]] + [c["value"] for c in row["cells"]] + [row["total"]])
    else:
        w.writerow(["Produk A", "Produk B", "Bersamaan", "Invoice A", "Invoice B", "A lalu B (%)", "B lalu A (%)",
            "Lift"])
        for r in data["rows"]:
            w.writerow([r["a"], r["b"], r["together"], r["a_count"], r["b_count"], f'{r["a_then_b"]:.1f}',
                f'{r["b_then_a"]:.1f}', r["lift"]])
    return response


def _analysis_pack(request, store, kind):
    """Paket analisis: every analysis page of the chosen period in one Excel workbook or one PDF."""
    from apps.accounting import exports
    from apps.shops import audit

    from . import analysis_export

    today = timezone.localdate()
    data = analysis_export.collect(store, request.GET, today)
    if not can(request.user, store, "customers.contacts"):
        _hide_phones(data["customers"])
    o = data["overview"]
    name = f'paket-analisis-{store.slug}-{o["start"]:%Y%m%d}-{o["end"]:%Y%m%d}'
    audit.log(store, request.user, "analysis.pack_exported", store, format=kind,
        start=o["start"].isoformat(), end=o["end"].isoformat(), channel=request.GET.get("channel", ""))
    if kind == "xlsx":
        return exports.response(analysis_export.workbook(store, data), f"{name}.xlsx")
    channel = request.GET.get("channel", "")
    out = HttpResponse(analysis_export.pdf(store, data, today=today,
        channel_label=dict(Order.CHANNELS).get(channel, channel), base_url=request.build_absolute_uri("/")),
        content_type="application/pdf")
    out["Content-Disposition"] = f'attachment; filename="{name}.pdf"'
    return out


def _analysis_post(request, store, page):
    """Ringkasan analisis: save the weekly email or send it now (``analysis.digest``)."""
    from django.contrib import messages
    from django.core.exceptions import PermissionDenied
    from django.shortcuts import redirect

    from . import digest

    if page != "overview" or not can(request.user, store, "analysis.digest"):
        raise PermissionDenied
    action = request.POST.get("action")
    try:
        if action == "digest_save":
            saved = digest.save_settings(store, enabled=request.POST.get("enabled") == "1",
                recipients=request.POST.get("recipients", ""), weekday=request.POST.get("weekday"),
                frequency=request.POST.get("frequency", "weekly"), attach_xlsx=request.POST.get("attach_xlsx") == "1",
                attach_pdf=request.POST.get("attach_pdf") == "1", whatsapp=request.POST.get("whatsapp", ""),
                actor=request.user)
            messages.success(request, f"Ringkasan {saved.get_frequency_display().lower()} "
                + ("aktif." if saved.enabled else "disimpan (belum aktif)."))
        elif action == "digest_send":
            settings = digest.settings_for(store)
            count = digest.send(store, settings, actor=request.user,
                base_url=request.build_absolute_uri("/").rstrip("/"))
            what = "bulan lalu" if settings.frequency == "monthly" else "7 hari terakhir"
            messages.success(request, f"Ringkasan {what} dikirim ke {count} penerima.")
    except digest.DigestError as error:
        messages.error(request, str(error))
    return redirect(reverse("merchant-analysis-overview") + "#ringkasan-mingguan")


@login_required(login_url="/login/")
def merchant_analysis(request, page):
    """Analisis › Produk / Pelanggan / Jam & hari / Sering dibeli bersamaan (`channels/insights.py`)."""
    from django.http import Http404

    from apps.accounting.views import render_partial
    from apps.billing import modules

    from . import flash_sales, insights, size_analysis, size_runs

    if page not in ANALYSIS_PAGES:
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, REPORT_ROLES)
    if request.method == "POST":
        return _analysis_post(request, store, page)
    service, template, partial = ANALYSIS_PAGES[page]
    if page == "dashboard" and request.GET.get("detail"):
        return _dashboard_detail(request, store)
    if page == "dashboard" and request.GET.get("format") == "csv" and request.GET.get("view") == "ukuran":
        return _size_runs_csv(size_runs.build(store, request.GET, timezone.localdate()))
    data = getattr(insights, service)(store, request.GET, timezone.localdate())
    if page == "customers" and not can(request.user, store, "customers.contacts"):
        _hide_phones(data)
    if request.GET.get("format") == "csv":
        return _analysis_csv(page, data)
    if page == "overview" and request.GET.get("format") in ("xlsx", "pdf"):
        return _analysis_pack(request, store, request.GET.get("format"))
    used = set(Invoice.objects.filter(store=store).values_list("order__channel", flat=True))
    names = dict(Order.CHANNELS)
    default_range = "" if request.GET.get("date_from") else ("90d" if page == "baskets" else "30d")
    extra = {}
    if page == "overview":
        from . import digest
        from .models import AnalysisDigest
        extra = {"digest": digest.settings_for(store), "weekdays": AnalysisDigest.WEEKDAYS,
            "frequencies": AnalysisDigest.FREQUENCIES,
            "can_digest": can(request.user, store, "analysis.digest"),
            "wa_link": digest.whatsapp_link(store, data), "wa_ready": digest.whatsapp_account(store) is not None}
    if page == "dashboard":
        from apps.catalog.models import Category, Warehouse

        from . import dashboard
        from . import size_analysis as sizes
        extra = {"categories": sorted(Category.objects.filter(store=store), key=lambda c: c.path.lower()),
            "grains": sizes.GRAINS, "measure_choices": dashboard.MEASURES,
            "kategori": request.GET.get("kategori", ""), "produk": request.GET.get("produk", ""),
            "warehouses": list(Warehouse.objects.filter(store=store, is_active=True).order_by("name")
                .values_list("pk", "name")),
            "gudang": request.GET.get("gudang", ""), "pelanggan": request.GET.get("pelanggan", ""),
            "jenis": request.GET.get("jenis", ""), "dash_kinds": dashboard.KINDS, "has_mitra": _has_mitra(store),
            "stock_states": dashboard.STOCK_STATES,
            "x": insights.dashboard_panels(store, request.GET, timezone.localdate()) if data["variants"] else None,
            "runs": size_runs.build(store, request.GET, timezone.localdate()) if data.get("has_size") else None,
            "flash": flash_sales.latest(store),
            "details": [(t, [(reverse(n), label) for n, label in pages]) for t, pages in ANALYSIS_TABS[1:]]}
    if page == "restock":
        extra = {"bases": insights.BASES, "leads": [7, 14, 21, 30, 45, 60], "covers": [14, 30, 45, 60, 90]}
    return render_partial(request, template, partial, _merchant_context(request, store, a=data, page=page,
        presets=size_analysis.PRESETS, range_preset=request.GET.get("range") or default_range,
        date_from=request.GET.get("date_from", ""), date_to=request.GET.get("date_to", ""),
        channel=request.GET.get("channel", ""), q=request.GET.get("q", ""), ukur=request.GET.get("ukur", ""),
        channel_choices=[(c, names.get(c, c)) for c, _ in Order.CHANNELS if c in used],
        analysis_url=request.path, full_books=modules.full_books(store), timing_measures=[("invoice", "Jumlah invoice"), ("omzet", "Omzet")], **extra))
