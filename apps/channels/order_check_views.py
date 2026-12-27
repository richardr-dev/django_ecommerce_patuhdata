"""Hasil pemeriksaan marketplace: the month on one page, the list to follow up, PDF and Excel (``order_checks.py``)."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from apps.accounting import exports
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import audit
from apps.shops.permissions import can

from . import import_file_views, order_checks, order_recon, recon
from .hub_views import _month
from .recon_views import EDIT_ROLES, VIEW_ROLES, _amount, _channel

PER_PAGE = 50


@login_required(login_url="/login/")
def merchant_order_checks(request):
    from apps.tax.services import month_bounds
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    year, month = _month(request)
    start, end = month_bounds(year, month)
    shops = recon.shops(store)
    chosen = next((c for c in shops if str(c.pk) == request.GET.get("toko")), None)
    today = timezone.localdate()
    data = order_checks.build([chosen] if chosen else shops, start, end, basis=request.GET.get("dasar", "jual"))
    kind = request.GET.get("format")
    if kind in ("pdf", "xlsx"):
        audit.log(store, request.user, "order_check.exported", store, format=kind, month=f"{year}-{month:02d}",
            shop=chosen.name if chosen else "semua toko")
        name = f"hasil-pemeriksaan-marketplace-{store.slug}-{year}{month:02d}"
        if kind == "xlsx":
            return exports.response(order_checks.workbook(store, data), f"{name}.xlsx")
        out = HttpResponse(order_checks.pdf(store, data, today=today), content_type="application/pdf")
        out["Content-Disposition"] = f'attachment; filename="{name}.pdf"'
        return out
    status, reason, q = (request.GET.get(key, "") for key in ("status", "alasan", "q"))
    status = status if status in order_checks.STATUSES else ""
    reason = reason if reason in order_checks.KINDS else ""
    query = request.GET.copy()
    query.pop("hal", None)
    base = f"month={year}-{month:02d}&dasar={data['basis']}" + (f"&toko={chosen.pk}" if chosen else "")
    return render(request, "merchant/order_checks.html", _merchant_context(request, store, month=f"{year}-{month:02d}",
        all_shops=shops, chosen=chosen,
        latest=None if data["count"]["orders"] else order_recon.latest_month([chosen] if chosen else shops, start, data["basis"]), limits=recon.limits(store), bases=order_recon.BASES, money_rows=order_checks.money_rows(data), base=base,
        kinds=order_checks.KINDS, statuses=order_checks.STATUSES, status=status, reason=reason, q=q,
        page=Paginator(order_checks.search(data["findings"], status=status, kind=reason, q=q), PER_PAGE).get_page(
            request.GET.get("hal")), query=query.urlencode(), can_edit=can(request.user, store, "channels.income"),
        file_kinds=import_file_views.visible_kinds(request.user, store), **data))


def _back(request):
    back = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        back = reverse("merchant-order-checks")
    return redirect(back)


@login_required(login_url="/login/")
@require_POST
def merchant_check_limits(request):
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    try:
        saved, changes = order_checks.save_limits(store, **{name: _amount(request.POST.get(name))
            for name in ("late_days", "min_gap", "gap_pct", "transfer_days")})
    except order_checks.CheckError as error:
        messages.error(request, str(error))
    else:
        audit.log(store, request.user, "order_check.limits_set", saved, changes=changes)
        messages.success(request, "Batas pemeriksaan disimpan dan langsung dipakai di semua halaman rekonsiliasi.")
    return _back(request)


@login_required(login_url="/login/")
@require_POST
def merchant_order_check_save(request, channel_id):
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    channel = _channel(store, channel_id)
    order, kind, status = (request.POST.get(key, "") for key in ("order", "kind", "status"))
    if not (order.isascii() and order.isdigit() and len(order) < 19):
        raise Http404
    try:
        check = order_checks.save(channel, int(order), kind, status, recovered=_amount(request.POST.get("recovered")),
            note=request.POST.get("note", ""), actor=request.user)
    except order_checks.CheckError as error:
        messages.error(request, str(error))
    else:
        audit.log(store, request.user, "order_check.updated", check, order=check.channel_order.external_order_id,
            reason=order_checks.KINDS[kind], status=check.get_status_display(), found=str(check.found),
            recovered=str(check.recovered), note=check.note)
        messages.success(request, f"Pesanan {check.channel_order.external_order_id}: {check.get_status_display().lower()}.")
    return _back(request)
