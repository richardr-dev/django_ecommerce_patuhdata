"""Permintaan stok antar gudang / outlet: request, approve, send, receive."""
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from apps.accounting import idempotency
from apps.catalog.models import InventoryLevel, VariantStock, Warehouse
from apps.shops import permissions, sites
from apps.shops.audit import log as audit_log
from apps.shops.audit import trail as audit_trail

from . import stock_requests
from .models import StockRequest
from .views import _merchant_context, _require_roles, _staff_store

LOGIN = "/login/"
ALL_ROLES = (permissions.roles("stock.request") | permissions.roles("stock.request_approve")
    | permissions.roles("stock.send") | {"viewer"})


def _int(raw):
    return int(Decimal((raw or "0").strip() or "0"))


@login_required(login_url=LOGIN)
def merchant_stock_requests(request):
    store = _staff_store(request)
    _require_roles(request, store, ALL_ROLES)
    show = request.GET.get("show", "open")
    rows = sites.scope(StockRequest.objects.filter(store=store), request.user, store, "from_warehouse", "to_warehouse").select_related("from_warehouse", "to_warehouse", "requested_by")
    if show == "open":
        rows = rows.filter(status__in=[StockRequest.REQUESTED, StockRequest.APPROVED, StockRequest.SENT])
    return render(request, "merchant/stock_requests.html", _merchant_context(request, store, rows=rows[:200], show=show,
        can_request=permissions.can(request.user, store, "stock.request")))


@login_required(login_url=LOGIN)
def merchant_stock_request_new(request):
    store = _staff_store(request)
    _require_roles(request, store, permissions.roles("stock.request"))
    warehouses = list(Warehouse.objects.filter(store=store, is_active=True).order_by("priority", "id"))
    own = sites.default_site(request.user, store)
    source, target = _suggested_route(warehouses, own)
    if request.method == "POST":
        key = request.POST.get("idem", "")
        earlier = idempotency.claim(store, "stock_request", key)
        if earlier is not None:
            messages.info(request, "Permintaan ini sudah disimpan.")
            return redirect("merchant-stock-request", request_id=earlier) if earlier else redirect("merchant-stock-requests")
        try:
            source = next((w for w in warehouses if str(w.pk) == request.POST.get("from_warehouse")), None)
            target = next((w for w in warehouses if str(w.pk) == request.POST.get("to_warehouse")), None)
            if not source or not target:
                raise stock_requests.RequestError("Pilih gudang asal dan tujuan.")
            if not sites.may(request.user, store, target):   # a location asks for goods for itself
                raise stock_requests.RequestError("Gudang tujuan harus lokasi Anda.")
            lines = [{"sku": sku, "qty": Decimal((qty or "0").replace(".", "").replace(",", ".") or "0")}
                for sku, qty in zip(request.POST.getlist("sku[]"), request.POST.getlist("qty[]"), strict=False) if sku.strip()]
            created = stock_requests.create_request(store, from_warehouse=source, to_warehouse=target, lines=lines,
                notes=request.POST.get("notes", ""), actor=request.user)
        except (stock_requests.RequestError, InvalidOperation, ValueError) as error:
            idempotency.release(store, "stock_request", key)
            messages.error(request, f"Gagal: {error}")
        else:
            idempotency.finish(store, "stock_request", key, created.pk)
            audit_log(store, request.user, "stock_request.created", created, to=target.name)
            messages.success(request, f"Permintaan {created.number} diajukan. Admin atau manajer menyetujui, lalu gudang mengirim.")
            return redirect("merchant-stock-request", request_id=created.pk)
    typed = [{"sku": sku.strip(), "qty": "".join(c for c in qty if c.isdigit())} for sku, qty in zip(
        request.POST.getlist("sku[]"), request.POST.getlist("qty[]"), strict=False) if sku.strip()]   # a refusal keeps what was typed
    return render(request, "merchant/stock_request_new.html", _merchant_context(request, store, warehouses=warehouses,
        source_id=source.pk if source else None, target_id=target.pk if target else None, items=_items(store), typed=typed[::-1],
        notes=request.POST.get("notes", ""), idem_key=idempotency.new_key()))


def _suggested_route(warehouses, own=None):
    """Who sends to whom to start with (``own`` = the id of a limited person's location): a warehouse to the
    person's own location, else to the first outlet; never to itself."""
    outlets = [w for w in warehouses if w.is_outlet]
    target = next((w for w in warehouses if w.pk == own), None)
    if target is None:
        target = next((w for w in outlets if w != warehouses[0]), None) or (warehouses[-1] if warehouses else None)
    source = next((w for w in warehouses if not w.is_outlet and w != target), None) or next(
        (w for w in warehouses if w != target), None)
    return source, target


def _items(store):
    """What can be asked for (one row per sold item) with the units on the shelf of every warehouse, for the search box."""
    from apps.accounting.views_receipts import _receipt_catalog
    shelf = {}
    for sku, warehouse, units in VariantStock.objects.filter(variant__product__store=store).values_list(
            "variant__sku", "warehouse_id", "on_hand"):
        shelf.setdefault(sku, {})[warehouse] = units
    for sku, warehouse, units in InventoryLevel.objects.filter(product__store=store).exclude(
            product__variants__is_active=True).values_list("product__sku", "warehouse_id", "on_hand"):
        shelf.setdefault(sku, {})[warehouse] = units
    return [{"sku": row["sku"], "name": row["name"], "var": row["var"], "codes": row["codes"], "at": shelf.get(row["sku"], {})}
        for row in _receipt_catalog(store)]


@login_required(login_url=LOGIN)
def merchant_stock_request(request, request_id):
    store = _staff_store(request)
    _require_roles(request, store, ALL_ROLES)
    try:
        doc = get_object_or_404(StockRequest.objects.select_related("from_warehouse", "to_warehouse", "requested_by",
            "approved_by", "sent_by", "received_by"), pk=request_id, store=store)
    except ValueError:
        raise Http404 from None
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            lines = list(doc.lines.all())
            if action in ("approve", "reject"):
                stock_requests.approve(doc, actor=request.user, reject=action == "reject")
                messages.success(request, "Permintaan disetujui." if action == "approve" else "Permintaan ditolak.")
            elif action == "cancel":
                _require_roles(request, store, permissions.roles("stock.request"))
                stock_requests.cancel(doc)
                messages.success(request, "Permintaan dibatalkan.")
            elif action == "send":
                _require_roles(request, store, permissions.roles("stock.send"))
                stock_requests.send(doc, actor=request.user, quantities={l.pk: _int(request.POST.get(f"send_{l.pk}")) for l in lines})
                messages.success(request, "Barang dikirim. Stok keluar dari gudang asal dan menunggu diterima.")
            elif action == "receive":
                _require_roles(request, store, permissions.roles("stock.request"))
                stock_requests.receive(doc, actor=request.user, quantities={l.pk: _int(request.POST.get(f"recv_{l.pk}")) for l in lines})
                messages.success(request, "Barang diterima dan masuk stok gudang tujuan.")
            audit_log(store, request.user, f"stock_request.{action}", doc)
        except (stock_requests.RequestError, InvalidOperation, ValueError) as error:
            messages.error(request, f"Gagal: {error}")
        return redirect("merchant-stock-request", request_id=doc.pk)
    return render(request, "merchant/stock_request_detail.html", _merchant_context(request, store, doc=doc,
        lines=list(doc.lines.select_related("product", "variant")), audit=audit_trail(store, doc),
        can_request=permissions.can(request.user, store, "stock.request"),
        can_approve=permissions.can(request.user, store, "stock.request_approve"),
        can_send=permissions.can(request.user, store, "stock.send")))
