"""Marketplace › Laba per pesanan: each sale's profit and every channel's margin on one basis (``order_profit``)."""
import csv

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_date

from apps.accounting import reports as period_tools
from apps.orders.models import Order
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.permissions import roles

from . import order_profit

VIEW_ROLES = roles("channels.income") | roles("books.view")


def _period(request):
    preset = request.GET.get("period", "this_month")
    start, end, label = period_tools.period(preset, timezone.localdate(), parse_date(request.GET.get("start", "")),
        parse_date(request.GET.get("end", "")))
    if request.GET.get("start") and request.GET.get("end"):
        preset = "custom"
    if end < start:
        start, end = end, start
    return start, end, label, preset


@login_required(login_url="/login/")
def merchant_order_profit(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    start, end, label, preset = _period(request)
    channel = request.GET.get("channel", "")
    channel = channel if channel in dict(Order.CHANNELS) else ""
    status, q = request.GET.get("status", ""), request.GET.get("q", "")
    every = order_profit.orders(store, start, end)
    summary = order_profit.channels(store, start, end, every)
    rows = [r for r in every if not channel or r.channel == channel]
    counts = {code: sum(1 for r in rows if r.status == code) for code in order_profit.STATUSES}
    rows = order_profit.search(rows, q, status)
    if request.GET.get("sort") != "tanggal":
        rows = sorted(rows, key=lambda r: (r.profit, r.invoice.issued_on))
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="laba-per-pesanan-{start}-{end}.csv"'
        writer = csv.writer(response)
        writer.writerow(["Tanggal", "Invoice", "No. pesanan", "Pembeli", "Saluran", "Penjualan bersih",
            "Ongkir ditagih", "Retur", "HPP", "Biaya marketplace", "Biaya marketplace perkiraan", "Ongkir dibayar",
            "Laba", "Margin %", "Status"])
        for r in rows:
            writer.writerow([r.invoice.issued_on.isoformat(), r.invoice.number, r.invoice.order_number, r.invoice.buyer_name,
                r.label, r.net_sales, r.shipping, r.returns, r.cogs, r.fees, "ya" if r.estimated else "", r.courier,
                r.profit, r.margin_pct, order_profit.STATUSES[r.status]])
        return response
    page = Paginator(rows, 50).get_page(request.GET.get("page"))
    sold = sorted({(r.channel, r.label) for r in every}, key=lambda c: c[1])
    return render(request, "merchant/order_profit.html", _merchant_context(request, store, page=page,
        summary=summary, start=start, end=end, label=label, preset=preset, presets=period_tools.PRESETS,
        channel=channel, status=status, q=q, counts=counts, sold=sold, statuses=order_profit.STATUSES,
        thin=order_profit.THIN_PCT, shown=len(rows)))
