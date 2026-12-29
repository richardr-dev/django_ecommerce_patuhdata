"""Daftar ambil barang: the printed sheet of ``picking.py``, opened from Pesanan and from Pesanan penjualan."""
import uuid

from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.utils import timezone

from apps.shops import permissions
from apps.shops.permissions import roles

from . import picking
from .views import _require_roles, _staff_store


def _uuids(values):
    try:
        return [uuid.UUID(value) for value in values]
    except ValueError as error:
        raise Http404 from error


@login_required(login_url="/login/")
def merchant_order_picking(request):
    """``?id=…`` the ticked orders, ``?so=<id>`` one sales order, ``?so=semua`` every open one, else the whole
    tab "Perlu dikemas" (``?marketplace=1`` with the marketplaces' orders). Reads only."""
    store = _staff_store(request)
    _require_roles(request, store, roles("stock.fulfil"))
    ids, so = request.GET.getlist("id"), request.GET.get("so", "")
    marketplace = request.GET.get("marketplace") == "1"
    context = {"store": store, "now": timezone.localtime(), "source": "tab", "marketplace": marketplace}
    from apps.tax.models import SalesOrder
    context["sales_orders_open"] = SalesOrder.objects.filter(store=store,
        status__in=[SalesOrder.STATUS_OPEN, SalesOrder.STATUS_PARTIAL]).exists()
    context["can_open_sales"] = permissions.can(request.user, store, "sales.view")
    if so:
        order = None if so == "semua" else get_object_or_404(SalesOrder, pk=_uuids([so])[0], store=store)
        pick = picking.for_sales_orders(store, order=order)
        context.update(source="so", sales_order=order)
    elif ids:
        pick = picking.for_orders(store, ids=_uuids(ids))
        context.update(source="ids")
    else:
        pick = picking.for_orders(store, marketplace=marketplace)
        context.update(own_count=picking.waiting_orders(store).count(),
            all_count=picking.waiting_orders(store, marketplace=True).count())
    return render(request, "merchant/order_picking.html", {**context, "pick": pick, "limit": picking.LIMIT})
