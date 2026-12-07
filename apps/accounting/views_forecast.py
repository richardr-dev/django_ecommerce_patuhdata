"""Proyeksi kas: thirteen weeks of money in and out from the books (``cash_forecast.build``)."""
from django.contrib.auth.decorators import login_required
from django.shortcuts import render

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.permissions import roles

from . import cash_forecast


@login_required(login_url="/login/")
def merchant_cash_forecast(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("books.view"))
    data = cash_forecast.build(store)
    weeks = data["weeks"]
    peak = max([abs(w.closing) for w in weeks] + [abs(data["opening"]), 1])
    bars = [{"week": w, "pct": f"{abs(w.closing) / peak * 100:.1f}", "minus": w.closing < 0} for w in weeks]
    in_rows = [(label, [w.money_in[kind] for w in weeks]) for kind, label in cash_forecast.IN_KINDS.items()
        if any(w.money_in[kind] for w in weeks)]
    out_rows = [(label, [w.money_out[kind] for w in weeks]) for kind, label in cash_forecast.OUT_KINDS.items()
        if any(w.money_out[kind] for w in weeks)]
    return render(request, "merchant/cash_forecast.html", _merchant_context(request, store, f=data, bars=bars,
        in_rows=in_rows, out_rows=out_rows))
