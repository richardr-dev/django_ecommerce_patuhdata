"""Kartu stok, stok lambat bergerak, and Penutupan persediaan."""
import datetime

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.utils import timezone

from apps.catalog.models import Product, ProductVariant, Warehouse
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import permissions

from . import exports, inventory_reports

LOGIN = "/login/"
VIEW_ROLES = permissions.roles("books.view") | permissions.roles("stock.fulfil")


def _date(value):
    try:
        return datetime.date.fromisoformat(value) if value else None
    except ValueError:
        return None


@login_required(login_url=LOGIN)
def merchant_stock_card(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    query = request.GET.get("sku", "").strip()
    product = variant = None
    if query:
        # A variant's own SKU (M2601-BLK-41) opens that SKU's card; a product SKU or name, the product's.
        variant = ProductVariant.objects.filter(product__store=store, sku__iexact=query).select_related(
            "product").first()
        product = variant.product if variant else (Product.objects.filter(store=store, sku__iexact=query).first()
            or Product.objects.filter(store=store, name__icontains=query).order_by("name").first())
    warehouses = Warehouse.objects.filter(store=store, is_active=True).order_by("priority", "id")
    place = warehouses.filter(pk=request.GET.get("gudang")).first() if request.GET.get("gudang", "").isdigit() else None
    start, end = _date(request.GET.get("start")), _date(request.GET.get("end"))
    card = inventory_reports.stock_card(store, product, start=start, end=end, variant=variant,
        warehouse=place) if product else None
    if card and request.GET.get("format") == "xlsx":
        from openpyxl import Workbook
        wb = Workbook()
        title = f"{variant.sku} · {product.name} · {variant.name}" if variant else f"{product.sku} · {product.name}"
        if place:
            title += f" · {place.name}"
        sheet = exports.Sheet(wb, "Kartu stok", store, title, first=True)
        sheet.header("Tanggal", "Dokumen", "SKU", "Gudang", "Jenis", "Masuk (qty)", "Masuk (nilai)", "Keluar (qty)",
            "Keluar (nilai)", "Harga pokok/unit", "Saldo (qty)", "Saldo (nilai)", "Rata-rata", "Keterangan")
        sheet.add("", "Saldo awal", "", "", "", "", "", "", "", "", card["opening"], card["opening_value"], "", "",
            fmt="#,##0", bold=True)
        for r in card["rows"]:
            sheet.add(r["date"], r["document"], r["sku"], r["warehouse"], r["move"].get_kind_display(), r["in"] or "",
                r["value_in"] or "", r["out"] or "", r["value_out"] or "", r["cost"], r["balance"], r["value"],
                r["avg"] or "", r["move"].reason_shown, fmt="#,##0")
        sheet.add("", "Jumlah", "", "", "", card["total_in"], card["value_in"], card["total_out"], card["value_out"], "",
            card["closing"], card["closing_value"], "", "", fmt="#,##0", total=True)
        sheet.finish("B5")
        return exports.response(wb, f"kartu-stok-{product.sku or product.pk}.xlsx")
    candidates = Product.objects.filter(store=store, name__icontains=query).order_by("name")[:8] if query and not product else []
    recent = [] if query else _recently_moved(store)
    sizes = list(product.variants.order_by("name")) if product and not variant else []
    return render(request, "merchant/stock_card.html", _merchant_context(request, store, product=product, card=card, query=query,
        start=start, end=end, candidates=candidates, recent=recent, variant=variant, sizes=sizes, warehouses=warehouses, place=place))


def _recently_moved(store, limit=12):
    """Items whose stock moved last, newest first, so the empty card page opens on what was just received or sold
    instead of a bare search box. Reservations are left out: they never change the shelf."""
    from apps.orders.models import InventoryMovement
    seen, items = set(), []
    moves = InventoryMovement.objects.filter(store=store).exclude(kind__in=("reserve", "release")).select_related(
        "inventory_level__product", "variant__product").order_by("-created_at", "-id")[:400]
    for move in moves:
        variant = move.variant
        product = variant.product if variant else (move.inventory_level.product if move.inventory_level_id else None)
        key = ("v", variant.pk) if variant else ("p", product.pk if product else None)
        if not product or key in seen:
            continue
        seen.add(key)
        items.append({"sku": variant.sku if variant else product.sku, "name": product.name,
            "size": variant.name if variant else "", "kind": move.get_kind_display(), "quantity": move.quantity,
            "at": move.created_at})
        if len(items) == limit:
            break
    return items


LOG_PAGE = 50


@login_required(login_url=LOGIN)
def merchant_stock_log(request):
    """Riwayat stok: every masuk / keluar of the company, newest first, with SKU, location, figure after, who, why
    and the document; filters, pages of 50 and Excel."""
    from apps.catalog.views import paginate
    from apps.orders.models import InventoryMovement
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    get = request.GET
    warehouses = Warehouse.objects.filter(store=store).order_by("priority", "id")
    place = warehouses.filter(pk=get.get("gudang")).first() if get.get("gudang", "").isdigit() else None
    direction = get.get("arah") if get.get("arah") in ("in", "out") else ""
    kinds = [(k, InventoryMovement.SHOWN_KINDS.get(k, label)) for k, label in InventoryMovement.KIND if k not in inventory_reports.RESERVATION_KINDS]
    kind = get.get("jenis") if get.get("jenis") in dict(kinds) else ""
    start, end = _date(get.get("start")), _date(get.get("end"))
    source = (get["sumber"], get["dok"]) if get.get("sumber") and get.get("dok") else None
    query = get.get("q", "").strip()[:80]
    moves = inventory_reports.movement_log(store, query=query, warehouse=place, direction=direction, kind=kind,
        start=start, end=end, source=source)
    if get.get("format") == "xlsx":
        from openpyxl import Workbook
        wb = Workbook()
        sheet = exports.Sheet(wb, "Riwayat stok", store, "Riwayat stok (masuk / keluar)", first=True)
        sheet.header("Waktu", "Dokumen", "SKU", "Barang", "Gudang", "Jenis", "Masuk", "Keluar", "Stok setelah",
            "Harga pokok/unit", "Nilai", "Keterangan", "Oleh")
        chunk = list(moves[:20000])
        docs = inventory_reports.documents(chunk)
        for move in chunk:
            row = inventory_reports.log_row(move, docs)
            sheet.add(timezone.localtime(move.created_at).strftime("%d/%m/%Y %H:%M"), row["document"], row["sku"],
                row["name"], row["warehouse"], move.get_kind_display(), row["in"] or "", row["out"] or "", row["after"],
                row["cost"] if row["cost"] is not None else "", row["value"] if row["value"] is not None else "",
                move.reason, move.actor.username if move.actor_id else "", fmt="#,##0")
        sheet.finish("B5")
        return exports.response(wb, "riwayat-stok.xlsx")
    page, page_range, page_query = paginate(request, moves, LOG_PAGE)
    page_moves = list(page.object_list)
    docs = inventory_reports.documents(page_moves)
    rows = [inventory_reports.log_row(move, docs) for move in page_moves]
    totals = inventory_reports.log_totals(moves)
    return render(request, "merchant/stock_log.html", _merchant_context(request, store, rows=rows, page_obj=page,
        page_range=page_range, page_query=page_query, warehouses=warehouses, place=place, direction=direction,
        kinds=kinds, kind=kind, start=start, end=end, query=query, source=source, totals=totals,
        export_query=request.GET.urlencode()))


@login_required(login_url=LOGIN)
def merchant_stock_position(request):
    """Posisi stok per tanggal: units per SKU and warehouse at the end of a chosen day, from the movement ledger."""
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    get = request.GET
    today = timezone.localdate()
    on = min(_date(get.get("tanggal")) or today, today)
    warehouses = Warehouse.objects.filter(store=store).order_by("priority", "id")
    place = warehouses.filter(pk=get.get("gudang")).first() if get.get("gudang", "").isdigit() else None
    query = get.get("q", "").strip()[:80]
    from apps.orders import stock_overview
    kind = get.get("gudang", "") if get.get("gudang") in stock_overview.KINDS else ""
    sides = [(key, "Gudang" if key == stock_overview.GUDANG else "Toko", [w for w in warehouses
        if stock_overview.kind_of(w) == key]) for key in stock_overview.KINDS]
    split = all(places for _key, _label, places in sides)
    outlet = kind == stock_overview.TOKO if kind else None
    report = inventory_reports.stock_position(store, on, warehouse=place, outlet=outlet, query=query, show_zero=get.get("nol") == "1")
    if get.get("format") == "xlsx":
        from openpyxl import Workbook
        wb = Workbook()
        where = f" · {place.name}" if place else f" · {stock_overview.KINDS[kind].lower() if kind else 'semua lokasi'}"
        sheet = exports.Sheet(wb, "Posisi stok", store, f"Posisi stok per {on:%d/%m/%Y}{where}", first=True)
        sheet.header("SKU", "Barang", "Lokasi", "Gudang / toko", "Jumlah", "Harga pokok/unit", "Nilai")
        for r in report["rows"]:
            sheet.add(r["sku"], r["name"], r["warehouse"], r["side"], r["units"], r["cost"] if r["cost"] is not None else "",
                r["value"] if r["value"] is not None else "", fmt="#,##0;[Red]-#,##0")
        sheet.add("", "Jumlah", "", "", report["units"], "", report["value"], fmt="#,##0;[Red]-#,##0", total=True)
        sheet.finish("A5")
        return exports.response(wb, f"posisi-stok-{on:%Y%m%d}.xlsx")
    return render(request, "merchant/stock_position.html", _merchant_context(request, store, report=report, on=on,
        today=today, sides=[side for side in sides if side[2]], split=split, kind=kind, place=place, query=query, show_zero=get.get("nol") == "1",
        export_query=request.GET.urlencode()))


@login_required(login_url=LOGIN)
def merchant_slow_moving(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    try:
        days = max(7, min(int(request.GET.get("days", "90")), 720))
    except ValueError:
        days = 90
    report = inventory_reports.slow_moving(store, days=days, today=timezone.localdate())
    return render(request, "merchant/slow_moving.html", _merchant_context(request, store, report=report, days=days))


@login_required(login_url=LOGIN)
def merchant_inventory_close(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    picture = inventory_reports.close_picture(store, timezone.localdate())
    return render(request, "merchant/inventory_close.html", _merchant_context(request, store, picture=picture))



@login_required(login_url=LOGIN)
def merchant_inventory_mutation(request):
    """Mutasi persediaan for a period: units per item and Persediaan in rupiah per kind of document."""
    from apps.catalog.models import Warehouse
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    today = timezone.localdate()
    start = _date(request.GET.get("start")) or today.replace(day=1)
    end = _date(request.GET.get("end")) or today
    if start > end:
        start, end = end, start
    warehouses = list(Warehouse.objects.filter(store=store).order_by("priority", "id"))
    warehouse = next((w for w in warehouses if str(w.pk) == request.GET.get("gudang")), None)
    if request.GET.get("format") == "xlsx":
        from openpyxl import Workbook
        wb = Workbook()
        exports.inventory_mutation(wb, store, start, end, warehouse=warehouse, first=True)
        return exports.response(wb, f"mutasi-persediaan-{store.slug}-{start}-{end}.xlsx")
    report = inventory_reports.mutation(store, start, end, warehouse=warehouse)
    return render(request, "merchant/inventory_mutation.html", _merchant_context(request, store, report=report,
        start=start, end=end, warehouses=warehouses if len(warehouses) > 1 else [], warehouse=warehouse,
        rows=report["rows"][:500], query=request.GET.urlencode()))
