"""Marketplace › Kalkulator harga: the marketplace's cut per platform, a quick one-product calculator, and every product
checked against it (Rugi / Tipis / Aman / Tanpa HPP) with the price that keeps the target margin. Logic in
``margin_guard.py``."""
import csv

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.audit import log as audit_log
from apps.shops.permissions import can, roles

from . import margin_guard
from .models import SalesChannel

VIEW_ROLES = roles("channels.income") | roles("books.view")
EDIT_ROLES = roles("channels.income")
STATUSES = (("", "Semua"), ("loss", "Rugi"), ("thin", "Tipis"), ("nocost", "Tanpa HPP"), ("ok", "Aman"))


def _platform(request, store):
    chosen = request.GET.get("mp") or request.POST.get("mp") or ""
    if chosen in margin_guard.PLATFORMS:
        return chosen
    active = set(SalesChannel.objects.filter(store=store, is_active=True).values_list("platform", flat=True))
    return next((code for code in margin_guard.PLATFORMS if code in active), "shopee")


@login_required(login_url="/login/")
def merchant_margin_calculator(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    platform = _platform(request, store)
    today = timezone.localdate()
    back = reverse("merchant-margin-calculator") + f"?mp={platform}"
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        values = request.POST
        if request.POST.get("action") == "use_real":
            real = margin_guard.real_rates(store, platform, today)
            if not real:
                messages.error(request, "Belum ada pesanan yang dananya cair dalam 90 hari terakhir untuk dihitung.")
                return redirect(back)
            current = margin_guard.rates_for(store, platform)
            values = {**{name: real[name] for name, _ in margin_guard.PARTS}, "pph_pct": real["pph_pct"],
                "fixed_fee": current.fixed_fee, "target_pct": current.target_pct}
        try:
            margin_guard.save_rates(store, platform, values, actor=request.user)
        except margin_guard.MarginError as error:
            messages.error(request, str(error))
        else:
            audit_log(store, request.user, "marketplace.fees_saved", store, platform=platform,
                source="tarif nyata" if request.POST.get("action") == "use_real" else "diketik")
            messages.success(request, f"Tarif {margin_guard.LABELS[platform]} disimpan. Semua produk dihitung ulang.")
        return redirect(back)

    rates = margin_guard.rates_for(store, platform)
    real = margin_guard.real_rates(store, platform, today)
    check = margin_guard.check_catalog(store, platform, rates, today)
    status = request.GET.get("status", "")
    rows = [row for row in check["rows"] if not status or row["status"] == status]
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="harga-{platform}-{today:%Y%m%d}.csv"'
        response.write("﻿")
        writer = csv.writer(response)
        writer.writerow(["SKU", "Produk", "Harga pokok", "Harga jual", "Rata-rata terjual", "Diterima per unit",
            "Laba per unit", "Margin %", "Status", "Harga impas", f"Harga untuk margin {rates.target_pct:g}%"])
        for row in rows:
            q = row.get("quote") or {}
            writer.writerow([row["sku"], row["name"], row["cost"] or "", row["price"], row["sold_avg"] or "",
                q.get("received", ""), q.get("profit", ""), q.get("margin", ""), row["label"],
                row.get("break_even") or "", row.get("suggested") or ""])
        return response
    shops = {code for code in SalesChannel.objects.filter(store=store, is_active=True).values_list("platform", flat=True)}
    return render(request, "merchant/margin_calculator.html", _merchant_context(request, store,
        platform=platform, platform_label=margin_guard.LABELS[platform],
        platforms=[(code, margin_guard.LABELS[code], code in shops) for code in margin_guard.PLATFORMS],
        rates=rates, parts=[(name, label, getattr(rates, name), real[name] if real else None)
            for name, label in margin_guard.PARTS],
        real=real, check=check, rows=rows[:500], total_rows=len(rows), status=status, statuses=STATUSES,
        can_edit=can(request.user, store, "channels.income"), vat_pct=check["vat"] * 100))
