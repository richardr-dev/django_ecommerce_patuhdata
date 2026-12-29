"""Stok gudang & toko (Kelola stok): one row per sellable SKU (a product without variants, or each variant), grouped under
its product, with Fisik / Reservasi / Pengaman / Tersedia, value at cost and a status, for every warehouse the person
may see, one chosen warehouse, or one kind of place (gudang, or toko = ``Warehouse.is_outlet``). Reads only; every
change goes through the page's own POST (Penyesuaian stok)."""
import json
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

from django.core.paginator import Paginator
from django.db.models import Q

ZERO = Decimal(0)
CENT = Decimal("0.01")
PAGE = 25
GUDANG, TOKO = "gudang", "toko"
KINDS = {GUDANG: "Semua gudang", TOKO: "Semua toko"}
STATUSES = [("", "Semua"), ("ok", "Tersedia"), ("low", "Menipis"), ("out", "Habis"), ("minus", "Minus")]
REFILL = "isi"       # empty in a toko that carries it, still in a gudang; beside the statuses, not one of them
STATUS_PILL = {"ok": ("ok", "Tersedia"), "low": ("warn", "Menipis"), "out": ("draft", "Habis"),
    "minus": ("overdue", "Minus")}


def kind_of(warehouse):
    return TOKO if warehouse.is_outlet else GUDANG


def add_sides(product_rows, store, warehouses):
    """For Semua produk: the physical units of each product and size in the gudang and in the toko, as ``at`` =
    ``{"gudang": n, "toko": n}`` on the rows of ``views._product_rows``. Two queries for the whole page; nothing is
    added when the company (or this person) has only one kind of place."""
    from apps.catalog.models import InventoryLevel, VariantStock

    from .variant_stock import _first_warehouse
    kinds = {w.pk: kind_of(w) for w in warehouses}
    if len(set(kinds.values())) < 2:
        return False
    first = _first_warehouse(store)
    ids = [row["product"].pk for row in product_rows]
    levels, held = defaultdict(lambda: {GUDANG: 0, TOKO: 0}), defaultdict(dict)
    for product_id, warehouse_id, units in InventoryLevel.objects.filter(product_id__in=ids,
            warehouse_id__in=list(kinds)).values_list("product_id", "warehouse_id", "on_hand"):
        levels[product_id][kinds[warehouse_id]] += units
    for variant_id, warehouse_id, units in VariantStock.objects.filter(variant__product_id__in=ids).values_list(
            "variant_id", "warehouse_id", "on_hand"):
        held[variant_id][warehouse_id] = units
    for row in product_rows:
        total = {GUDANG: 0, TOKO: 0}
        for size in (size for group in row["groups"] for size in group["sizes"]):
            variant, size["at"] = size["variant"], {GUDANG: 0, TOKO: 0}
            where = dict(held[variant.pk])
            loose = variant.stock - sum(where.values())       # never placed: the first warehouse's (variant_stock)
            if loose > 0 and first is not None:
                where[first.pk] = where.get(first.pk, 0) + loose
            for warehouse_id, units in where.items():
                if warehouse_id in kinds:
                    size["at"][kinds[warehouse_id]] += units
                    if variant.is_active:
                        total[kinds[warehouse_id]] += units
        row["at"] = total if row["sizes"] else levels[row["product"].pk]
    return True


def _status(units, available, safety, minimum):
    if available < 0:
        return "minus"
    if units <= 0:
        return "out"
    if (safety and units <= safety) or (minimum is not None and units <= minimum) or available <= 0:
        return "low"
    return "ok"


def build(store, warehouses, *, query="", place=None, kind="", status="", page=1):
    """``warehouses``: the active locations the person may see, in priority order. ``place`` narrows the figures to
    one of them, ``kind`` to the gudang or the toko. Returns the page of product blocks, the summary over every row that matches ``query``, and the
    status counts."""
    from apps.accounting.models import ReorderRule
    from apps.catalog.models import InventoryLevel, Product, ProductVariant, VariantStock

    from .models import StockDeficit
    from .variant_stock import _first_warehouse

    allowed = {w.pk: w for w in warehouses}
    scope = [place.pk] if place else [w.pk for w in warehouses if not kind or kind_of(w) == kind]
    kinds = {w.pk: kind_of(w) for w in warehouses}
    first = _first_warehouse(store)
    first_id = first.pk if first else None

    products = Product.objects.filter(store=store, is_active=True, is_digital=False)
    if query:
        products = products.filter(Q(name__icontains=query) | Q(sku__icontains=query)
            | Q(variants__sku__icontains=query) | Q(variants__name__icontains=query)
            | Q(variants__barcode__icontains=query) | Q(barcode__icontains=query)).distinct()
    products = list(products.prefetch_related("images").order_by("name", "id"))
    ids = [p.pk for p in products]

    variants = defaultdict(list)
    for variant in (ProductVariant.objects.filter(product_id__in=ids, is_active=True).select_related("group")
            .order_by("group__position", "group_id", "id")):   # sizes in the order they were made (S, M, L, XL)
        variants[variant.product_id].append(variant)
    levels = defaultdict(dict)
    for level in InventoryLevel.objects.filter(product_id__in=ids, warehouse_id__in=list(allowed)):
        levels[level.product_id][level.warehouse_id] = level
    level_owed = defaultdict(int)
    variant_owed = defaultdict(int)
    for level_id, variant_id, warehouse_id, quantity, covered in StockDeficit.objects.filter(
            store=store, released_at__isnull=True, product_id__in=ids).values_list(
            "inventory_level_id", "variant_id", "warehouse_id", "quantity", "covered"):
        if variant_id:
            variant_owed[(variant_id, warehouse_id or first_id)] += quantity - covered
        elif level_id:
            level_owed[level_id] += quantity - covered
    held = defaultdict(dict)
    variant_ids = [v.pk for group in variants.values() for v in group]
    for variant_id, warehouse_id, units in VariantStock.objects.filter(variant_id__in=variant_ids).values_list(
            "variant_id", "warehouse_id", "on_hand"):
        held[variant_id][warehouse_id] = units
    minimums = {}
    for product_id, variant_id, warehouse_id, minimum in ReorderRule.objects.filter(
            store=store, is_active=True, product_id__in=ids).values_list("product_id", "variant_id", "warehouse_id",
            "minimum"):
        if warehouse_id is None or warehouse_id in scope:
            key = (product_id, variant_id)
            minimums[key] = minimum if key not in minimums else min(minimums[key], minimum)

    gudang_ids = [w.pk for w in warehouses if kind_of(w) == GUDANG]
    toko_ids = [w.pk for w in warehouses if kind_of(w) == TOKO and w.pk in scope]

    def refill(carried):
        """``carried``: ``{warehouse id: units}``, a place that has held the item before included at 0. Which toko to
        fill and the gudang with the most of it, or None."""
        empty = [wid for wid in toko_ids if carried.get(wid, -1) == 0]
        source = max(gudang_ids, key=lambda wid: carried.get(wid, 0), default=None)
        if not empty or source is None or carried.get(source, 0) <= 0:
            return None
        return {"to": empty[0], "to_names": ", ".join(allowed[wid].name for wid in empty), "source": source,
            "source_name": allowed[source].name, "source_units": carried[source]}

    blocks, counts = [], {**dict.fromkeys(STATUS_PILL, 0), REFILL: 0}
    summary = {"skus": 0, "units": 0, "available": 0, "value": ZERO, "no_cost": 0, GUDANG: 0, TOKO: 0}
    for product in products:
        photos = list(product.images.all())
        photo = photos[0].image_url if photos else ""
        rows = []
        if variants.get(product.pk):
            for variant in variants[product.pk]:
                where = dict(held[variant.pk])
                unlocated = variant.stock - sum(where.values())
                if unlocated > 0 and first_id:
                    where[first_id] = where.get(first_id, 0) + unlocated
                places = [{"id": wid, "name": allowed[wid].name, "toko": allowed[wid].is_outlet, "units": where.get(wid, 0), "level": "",
                    "safety": 0} for wid in scope]
                units = sum(p["units"] for p in places)
                owed = sum(variant_owed.get((variant.pk, wid), 0) for wid in scope)
                reserved = min(variant.reserved, units) if place or kind else variant.reserved
                available = max(0, units - reserved) - owed
                cost = variant.cost_price if variant.cost_price is not None else product.cost_price
                rows.append(_row(product, variant, variant.sku, variant.name, places, units, reserved, None,
                    available, owed, cost, minimums.get((product.pk, variant.pk)),
                    variant.image_url if variant.group_id and variant.group.image else ""))
                rows[-1]["refill"] = refill(where)
        else:
            places = []
            for wid in scope:
                level = levels[product.pk].get(wid)
                places.append({"id": wid, "name": allowed[wid].name, "toko": allowed[wid].is_outlet,
                    "units": level.on_hand if level else 0,
                    "level": level.pk if level else "", "safety": level.safety_stock if level else 0,
                    "reserved": level.reserved if level else 0,
                    "owed": level_owed.get(level.pk, 0) if level else 0})
            units = sum(p["units"] for p in places)
            reserved = sum(p["reserved"] for p in places)
            safety = sum(p["safety"] for p in places)
            owed = sum(p["owed"] for p in places)
            available = sum(max(0, p["units"] - p["reserved"] - p["safety"]) for p in places) - owed
            rows.append(_row(product, None, product.sku, "", places, units, reserved, safety, available, owed,
                product.cost_price, minimums.get((product.pk, None)), ""))
            rows[-1]["refill"] = refill({wid: level.on_hand for wid, level in levels[product.pk].items()})
        for row in rows:
            for side in (GUDANG, TOKO):
                row[f"at_{side}"] = [p for p in row["spread"] if kinds[p["id"]] == side]
                row[side] = sum(p["units"] for p in row[f"at_{side}"])
                summary[side] += row[side]
            counts[row["status"]] += 1
            counts[REFILL] += bool(row["refill"])
            summary["skus"] += 1
            summary["units"] += row["units"]
            summary["available"] += row["available"]
            if row["value"] is None:
                summary["no_cost"] += 1
            else:
                summary["value"] += row["value"]
        shown = [r for r in rows if not status or r["status"] == status or (status == REFILL and r["refill"])]
        if shown:
            blocks.append({"product": product, "photo": photo, "rows": shown, "has_variants": bool(variants.get(product.pk)),
                "units": sum(r["units"] for r in rows), "available": sum(r["available"] for r in rows),
                GUDANG: sum(r[GUDANG] for r in rows), TOKO: sum(r[TOKO] for r in rows),
                "value": sum((r["value"] for r in rows if r["value"] is not None), ZERO), "count": len(rows),
                "sizes_json": json.dumps([{"id": r["variant"].pk, "name": r["name"], "sku": r["sku"],
                    "at": {str(p["id"]): p["units"] for p in r["places"]}} for r in rows]) if variants.get(product.pk)
                    else ""})
    paginator = Paginator(blocks, PAGE)
    page_obj = paginator.get_page(page)
    return {"page_obj": page_obj, "blocks": page_obj.object_list,
        "page_range": paginator.get_elided_page_range(page_obj.number, on_each_side=2, on_ends=1),
        "summary": summary, "counts": counts}


def _row(product, variant, sku, name, places, units, reserved, safety, available, owed, cost, minimum, photo):
    status = _status(units, available, safety or 0, minimum)
    pill, label = STATUS_PILL[status]
    value = (cost * units).quantize(CENT, ROUND_HALF_UP) if cost is not None else None
    return {"product": product, "variant": variant, "sku": sku, "name": name, "places": places, "units": units,
        "reserved": reserved, "safety": safety, "available": available, "owed": owed, "cost": cost, "value": value,
        "minimum": minimum, "status": status, "pill": pill, "label": label, "photo": photo,
        "spread": [p for p in places if p["units"]],
        "first_held": next((p["id"] for p in places if p["units"] > 0), places[0]["id"] if places else ""),
        "places_json": json.dumps([{k: p[k] for k in ("id", "name", "units", "level", "safety", "toko")} for p in places])}
