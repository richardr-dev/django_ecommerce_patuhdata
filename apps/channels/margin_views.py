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
        values, action = request.POST, request.POST.get("action")
        if action == "categories":
            typed = {int(key[4:]): value for key, value in request.POST.items()
                if key.startswith("cat_") and key[4:].isdigit()}
            try:
                margin_guard.save_category_fees(store, platform, typed)
            except margin_guard.MarginError as error:
                messages.error(request, str(error))
            else:
                audit_log(store, request.user, "marketplace.category_fees_saved", store, platform=platform)
                messages.success(request, f"Biaya admin per kategori {margin_guard.LABELS[platform]} disimpan.")
            return redirect(back + "#kategori")
        if action == "use_partner":
            partner = margin_guard.partner_rates(platform)
            if not partner:
                messages.error(request, "Belum ada tarif acuan untuk marketplace ini.")
                return redirect(back)
            current = margin_guard.rates_for(store, platform)
            values = {**{name: getattr(partner, name) for name, _ in margin_guard.PARTS},
                "fixed_fee": partner.fixed_fee, "pph_pct": current.pph_pct, "target_pct": current.target_pct}
        if action == "use_real":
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
                source={"use_real": "tarif nyata", "use_partner": "tarif acuan"}.get(action, "diketik"))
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
            "Laba per unit", "Margin %", "Status", "Harga impas", f"Harga untuk margin {_plain(rates.target_pct)}%"])
        for row in rows:
            q = row.get("quote") or {}
            writer.writerow([row["sku"], row["name"], row["cost"] or "", row["price"], row["sold_avg"] or "",
                q.get("received", ""), q.get("profit", ""), q.get("margin", ""), row["label"],
                row.get("break_even") or "", row.get("suggested") or ""])
        return response
    fees = margin_guard.category_fees(store, platform)
    from apps.catalog.models import Category
    categories = sorted([(category, fees.get(category.pk)) for category in Category.objects.filter(store=store)
        .select_related("parent__parent")], key=lambda pair: pair[0].path.lower())
    shops = {code for code in SalesChannel.objects.filter(store=store, is_active=True).values_list("platform", flat=True)}
    return render(request, "merchant/margin_calculator.html", _merchant_context(request, store,
        platform=platform, platform_label=margin_guard.LABELS[platform],
        platforms=[(code, margin_guard.LABELS[code], code in shops) for code in margin_guard.PLATFORMS],
        rates=rates, parts=[(name, label, getattr(rates, name), real[name] if real else None)
            for name, label in margin_guard.PARTS],
        real=real, check=check, partner=margin_guard.partner_newer(store, platform, rates), categories=categories,
        category_fee_count=len(fees), rows=rows[:500], total_rows=len(rows), status=status, statuses=STATUSES,
        can_edit=can(request.user, store, "channels.income"), vat_pct=check["vat"] * 100))


def _plain(value):
    """8.00 → "8", 2.50 → "2.5" (never "1E+1")."""
    text = f"{value:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


@login_required(login_url="/login/")
def platform_marketplace_fees(request):
    """Konsol partner › Tarif marketplace: the partner's reference fee table per marketplace, which every company
    without its own table uses, and which tells companies with their own table when it changed after theirs."""
    from apps.shops import platform_log

    from .models import MarketplaceFeeDefault, MarketplaceFeeProfile
    if not request.user.is_superuser:
        messages.error(request, "Tarif marketplace hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    error, posted = "", None
    if request.method == "POST":
        platform = request.POST.get("platform", "")
        if request.POST.get("clear"):
            MarketplaceFeeDefault.objects.filter(platform=platform).delete()
            platform_log.log(request.user, "settings.marketplace_fees", "MarketplaceFeeDefault",
                f"Tarif acuan {margin_guard.LABELS.get(platform, platform)}", {"tarif": ["", "dihapus"]})
            messages.success(request, "Tarif acuan dihapus; perusahaan kembali ke perkiraan awal.")
            return redirect(reverse("platform-marketplace-fees") + f"#{platform}")
        before = margin_guard.partner_rates(platform)
        try:
            row = margin_guard.save_partner_rates(platform, request.POST, actor=request.user)
        except margin_guard.MarginError as exc:
            error, posted = f"{margin_guard.LABELS.get(platform, platform)}: {exc}", platform
        else:
            after = margin_guard.partner_rates(platform)
            platform_log.log(request.user, "settings.marketplace_fees", "MarketplaceFeeDefault",
                f"Tarif acuan {margin_guard.LABELS[platform]}", {"potongan": [
                    f"{_plain(before.cut_pct)}%" if before else "perkiraan", f"{_plain(after.cut_pct)}%"], "catatan": ["", row.note]})
            messages.success(request, f"Tarif acuan {margin_guard.LABELS[platform]} disimpan untuk semua perusahaan.")
            return redirect(reverse("platform-marketplace-fees") + f"#{platform}")
    cards = []
    for code in margin_guard.PLATFORMS:
        partner = margin_guard.partner_rates(code)
        shown = partner or margin_guard.default_rates(code)
        own = MarketplaceFeeProfile.objects.filter(platform=code)
        cards.append({"code": code, "label": margin_guard.LABELS[code], "rates": shown, "partner": partner,
            "values": request.POST if posted == code else None,
            "parts": [(name, label, request.POST.get(name, "") if posted == code else _plain(getattr(shown, name)))
                for name, label in margin_guard.PARTS],
            "own": own.count(), "behind": own.filter(updated_at__lt=partner.updated_at).count() if partner else 0})
    return render(request, "platform/marketplace_fees.html", {"cards": cards, "error": error})
