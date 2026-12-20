"""Posisi uang: where the money is today (``money_position.build``)."""
from django.contrib.auth.decorators import login_required
from django.shortcuts import render

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.permissions import roles

from . import money_position


@login_required(login_url="/login/")
def merchant_money_position(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("books.view"))
    data = money_position.build(store)
    places = [s for s in (data["ready"], data["drawers"], data["wallets"], data["held"], data["clearing"])
        if s.rows or s.total]
    return render(request, "merchant/money_position.html", _merchant_context(request, store, m=data,
        places=places))


@login_required(login_url="/login/")
def merchant_recon_center(request):
    """Pusat rekonsiliasi (``recon_center.build``)."""
    from . import recon_center
    store = _staff_store(request)
    _require_roles(request, store, roles("books.view"))
    return render(request, "merchant/recon_center.html", _merchant_context(request, store,
        r=recon_center.build(store)))
