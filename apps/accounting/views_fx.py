"""Valas: open foreign-currency bills and sales invoices per currency and the month-end revaluation (``fx.py``,
``tax/foreign_sales.py``)."""
import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.utils import timezone

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.permissions import can, roles

from . import fx
from .models import FxRevaluation


@login_required(login_url="/login/")
def merchant_fx(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("books.view"))
    from apps.tax import foreign_sales
    exposure = fx.exposure(store)
    receivable = foreign_sales.exposure(store)
    currencies = sorted(set(exposure) | set(receivable))
    if request.method == "POST":
        _require_roles(request, store, roles("books.edit"))
        try:
            date = datetime.date.fromisoformat(request.POST.get("date", ""))
            rates = {code: fx.parse_rate(request.POST.get(f"rate_{code}")) for code in currencies
                if (request.POST.get(f"rate_{code}") or "").strip()}
            if not rates:
                raise fx.FxError("Isi kurs penutupan minimal satu mata uang.")
            made = fx.revalue(store, date, rates, actor=request.user)
        except (fx.FxError, ValueError) as error:
            messages.error(request, str(error) or "Isi tanggal.")
        else:
            messages.success(request, f"{len(made)} dokumen dinilai ulang; jurnalnya dibalik besok harinya."
                if made else "Tidak ada yang perlu dinilai ulang (sudah dinilai pada tanggal itu atau kursnya sama).")
        return redirect("merchant-fx")
    today = timezone.localdate()
    month_end = today.replace(day=1) - datetime.timedelta(days=1)
    return render(request, "merchant/fx.html", _merchant_context(request, store, exposure=exposure,
        receivable=receivable, currencies=currencies, invoices=foreign_sales.open_invoices(store),
        bills=fx.open_bills(store), month_end=month_end.isoformat(), can_edit=can(request.user, store, "books.edit"),
        history=FxRevaluation.objects.filter(store=store).select_related("bill", "bill__supplier", "invoice")[:30]))
