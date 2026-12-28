"""Penerimaan barang: goods that arrived before the supplier's bill (GRNI)."""
import datetime
import uuid as _uuid
from decimal import Decimal, InvalidOperation
from itertools import zip_longest

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import listing, sites
from apps.shops.audit import log as audit_log
from apps.shops.audit import trail as audit_trail
from apps.shops.permissions import roles

from . import idempotency, receipts
from .ledger import entries_for
from .models import GoodsReceipt, Supplier

# Whoever receives goods does not have to be whoever books the bill: the warehouse records what
# arrived, finance turns it into the supplier's bill.
RECEIVE_ROLES = roles("stock.receive")
BILL_ROLES = roles("books.edit")
VIEW_ROLES = RECEIVE_ROLES | {"viewer"}
LOGIN = "/login/"


def _number(raw):
    return Decimal((raw or "0").replace(".", "").replace(",", ".") or "0")


@login_required(login_url=LOGIN)
def merchant_goods_receipts(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    show = request.GET.get("show", "waiting")
    rows = sites.scope(GoodsReceipt.objects.filter(store=store), request.user, store).select_related("supplier").prefetch_related("lines")
    if show == "waiting":
        rows = rows.filter(bill__isnull=True)
    rows, lf = listing.narrow(request, rows, day="received_on", search=("number", "supplier__name", "notes"), keep=("show",))
    waiting = receipts.unbilled(store).prefetch_related("lines")
    return render(request, "merchant/goods_receipts.html", _merchant_context(request, store, page=listing.page(request, rows), lf=lf, show=show,
        waiting_count=len(waiting), waiting_value=sum((r.value for r in waiting), Decimal(0)),
        can_receive=True))


@login_required(login_url=LOGIN)
def merchant_goods_receipt_new(request):
    store = _staff_store(request)
    _require_roles(request, store, RECEIVE_ROLES)
    suppliers = Supplier.objects.filter(store=store, is_active=True)
    if request.method == "POST":
        key = request.POST.get("idem", "")
        earlier = idempotency.claim(store, "goods_receipt", key)
        if earlier is not None:
            messages.info(request, "Penerimaan ini sudah disimpan.")
            return redirect("merchant-goods-receipt", receipt_id=earlier) if earlier else redirect("merchant-goods-receipts")
        try:
            supplier = suppliers.filter(pk=request.POST.get("supplier_id") or 0).first()
            typed = " ".join(request.POST.get("supplier_name", "").split())[:160]
            if not supplier and typed:   # an existing name (any case) is reused; a new one is added on the go
                supplier = (Supplier.objects.filter(store=store, name__iexact=typed).first()
                    or Supplier.objects.create(store=store, name=typed))
            if not supplier:
                raise receipts.ReceiptError("Pilih atau isi nama supplier.")
            lines = []
            count = len(request.POST.getlist("sku[]"))
            codes = request.POST.getlist("lot[]") + [""] * count
            dates = request.POST.getlist("expiry[]") + [""] * count
            for index, (sku, qty, cost) in enumerate(zip(request.POST.getlist("sku[]"), request.POST.getlist("qty[]"),
                    request.POST.getlist("unit_cost[]"), strict=False)):
                if sku.strip():   # lot and expiry count only for a product that tracks lots (orders/lots.py)
                    lines.append({"sku": sku, "qty": _number(qty), "unit_cost": _number(cost), "lot": codes[index],
                        "expiry": datetime.date.fromisoformat(dates[index]) if dates[index] else None})
            warehouse = sites.resolve_site(request.user, store,
                sites.warehouses(request.user, store).filter(pk=request.POST.get("warehouse") or 0).first())
            receipt = receipts.create_receipt(store, supplier=supplier, lines=lines,
                received_on=datetime.date.fromisoformat(request.POST.get("received_on") or timezone.localdate().isoformat()),
                number=request.POST.get("number", "")[:40], warehouse=warehouse,
                notes=request.POST.get("notes", "")[:300], actor=request.user)
        except (receipts.ReceiptError, InvalidOperation, ValueError) as error:
            idempotency.release(store, "goods_receipt", key)
            messages.error(request, f"Gagal: {error}")
        else:
            idempotency.finish(store, "goods_receipt", key, receipt.pk)
            audit_log(store, request.user, "receipt.created", receipt, value=receipt.value, supplier=supplier.name)
            messages.success(request, "Barang diterima dan masuk stok. Utangnya dicatat di GRNI sampai tagihan datang.")
            return redirect("merchant-goods-receipt", receipt_id=receipt.pk)
    return render(request, "merchant/goods_receipt_new.html", _merchant_context(request, store, suppliers=suppliers,
        warehouses=sites.warehouses(request.user, store), today=timezone.localdate().isoformat(),
        idem_key=idempotency.new_key(), receipt_catalog=_receipt_catalog(store), rows=_typed_rows(request.POST),
        supplier_list=[{"id": str(s.pk), "name": s.name, "phone": getattr(s, "phone", "") or "",
            "code": getattr(s, "code", "") or ""} for s in suppliers.order_by("name")[:3000]]))


def _typed_rows(data):
    """The lines as typed, so a refused receipt does not have to be typed again; at least three rows to start with."""
    names = ("sku", "qty", "unit_cost", "lot", "expiry")
    columns = [data.getlist(f"{name}[]") for name in names]
    rows = [dict(zip(names, values, strict=True)) for values in zip_longest(*columns, fillvalue="") if values[0].strip()]
    return rows + [{}] * (3 - len(rows))


def _receipt_catalog(store):
    """What the SKU boxes offer: every product without sizes and every size, with its photo, the stock shown (minus
    when sold short), the cost price to start the line's price from and ``codes`` (barcode and SKU aliases, lower case)
    so a scanned code finds the item (2026-12-17)."""
    from apps.catalog.models import (
        Product,
        ProductVariant,
        SkuAlias,
        annotate_stock_shown,
        with_owed,
    )
    aliases = {}
    for alias, product_id, variant_id in SkuAlias.objects.filter(store=store).values_list(
            "alias", "product_id", "variant_id"):
        aliases.setdefault(("v", variant_id) if variant_id else ("p", product_id), []).append(alias.lower())
    found = []
    for product in annotate_stock_shown(Product.objects.filter(store=store, is_active=True, is_digital=False)
            .exclude(sku="").exclude(variants__is_active=True)).prefetch_related("images").order_by("name")[:3000]:
        photos = list(product.images.all())
        found.append({"sku": product.sku, "name": product.name, "var": "", "stock": product.stock_shown,
            "cost": f"{product.cost_price:.0f}" if product.cost_price is not None else "",
            "img": photos[0].image_url if photos else "",
            "codes": [code for code in [product.barcode.lower(), *aliases.get(("p", product.id), [])] if code]})
    for variant in with_owed(store, ProductVariant.objects.filter(product__store=store, product__is_active=True,
            is_active=True).exclude(sku="").select_related("product", "group").order_by(
            "product__name", "group__position", "id")[:5000]):
        cost = variant.cost_price if variant.cost_price is not None else variant.product.cost_price
        found.append({"sku": variant.sku, "name": variant.product.name,
            "var": " · ".join(x for x in ((variant.group.name if variant.group_id else variant.name),
                variant.size if variant.group_id else "") if x),
            "stock": variant.stock_shown, "cost": f"{cost:.0f}" if cost is not None else "",
            "img": variant.group.image.url if variant.group_id and variant.group.image else "",
            "codes": [code for code in [variant.barcode.lower(), *aliases.get(("v", variant.id), [])] if code]})
    return found


@login_required(login_url=LOGIN)
def merchant_goods_receipt(request, receipt_id):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    try:
        receipt = get_object_or_404(GoodsReceipt.objects.select_related("supplier", "bill"), pk=_uuid.UUID(str(receipt_id)),
            store=store)
    except ValueError:
        raise Http404 from None
    if request.method == "POST":
        _require_roles(request, store, BILL_ROLES)
        key = request.POST.get("idem", "")
        earlier = idempotency.claim(store, "receipt_bill", key)
        if earlier is not None:
            messages.info(request, "Tagihan untuk penerimaan ini sudah dibuat.")
            return redirect("merchant-goods-receipt", receipt_id=receipt.pk)
        try:
            prices = {}
            for line in receipt.lines.all():
                raw = request.POST.get(f"price_{line.pk}", "")
                if raw.strip():
                    prices[line.pk] = _number(raw)
            due = request.POST.get("due_date")
            bill = receipts.bill_receipt(receipt, number=request.POST.get("number", "")[:40],
                bill_date=datetime.date.fromisoformat(request.POST.get("bill_date") or timezone.localdate().isoformat()),
                due_date=datetime.date.fromisoformat(due) if due else None, tax=_number(request.POST.get("tax")),
                prices=prices, actor=request.user)
        except (receipts.ReceiptError, InvalidOperation, ValueError) as error:
            idempotency.release(store, "receipt_bill", key)
            messages.error(request, f"Gagal: {error}")
        else:
            idempotency.finish(store, "receipt_bill", key, bill.pk)
            audit_log(store, request.user, "receipt.billed", receipt, bill=bill.pk)
            messages.success(request, "Tagihan dibuat dari penerimaan. GRNI dipindah ke Utang usaha.")
            return redirect("merchant-bill-detail", bill_id=bill.pk)
        return redirect("merchant-goods-receipt", receipt_id=receipt.pk)
    journal = entries_for(store, [("goods_receipt", receipt.pk)] + ([("bill", receipt.bill_id)] if receipt.bill_id else []))
    return render(request, "merchant/goods_receipt_detail.html", _merchant_context(request, store, receipt=receipt,
        lines=list(receipt.lines.select_related("product", "variant")), journal=journal,
        audit=audit_trail(store, receipt), today=timezone.localdate().isoformat(),
        can_bill=_can(request, store, BILL_ROLES), idem_key=idempotency.new_key()))


def _can(request, store, roles):
    return store.owner_id == request.user.id or store.staff_members.filter(user=request.user, role__in=roles).exists()
