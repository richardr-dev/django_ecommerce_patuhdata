"""Penjual & komisi, and Laporan penjualan rinci (per pelanggan / barang / penjual / bulan, with laba kotor)."""
import csv

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date

from apps.accounting import reports as period_tools
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import permissions

from . import sales_detail, salespeople
from .sales_detail import MONTHS

LOGIN = "/login/"
PRESETS = period_tools.PRESETS


def _period(request):
    today = timezone.localdate()
    preset = request.GET.get("period", "this_month")
    start, end, label = period_tools.period(preset, today, parse_date(request.GET.get("start", "")),
        parse_date(request.GET.get("end", "")))
    if request.GET.get("start") and request.GET.get("end"):
        preset = "custom"
    if end < start:
        start, end = end, start
    return start, end, label, preset


@login_required(login_url=LOGIN)
def merchant_salespeople(request):
    """The list of penjual (add, change, switch off) and the commission for the period."""
    store = _staff_store(request)
    _require_roles(request, store, permissions.roles("reports.view") | permissions.roles("sales.edit"))
    may_edit = permissions.can(request.user, store, "sales.edit")
    if request.method == "POST":
        _require_roles(request, store, permissions.roles("sales.edit"))
        if request.POST.get("action") == "targets":
            return _save_targets(request, store)
        from apps.accounting.models import Employee

        from .models import Salesperson
        person = Salesperson.objects.filter(store=store, pk=request.POST.get("id") or 0).first()
        employee = Employee.objects.filter(store=store, pk=request.POST.get("employee") or 0).first()
        try:
            saved = salespeople.save(store, name=request.POST.get("name", ""), code=request.POST.get("code", ""),
                phone=request.POST.get("phone", ""), commission_rate=request.POST.get("commission_rate", ""),
                is_active=request.POST.get("is_active", "1") == "1", employee=employee, person=person,
                actor=request.user)
        except salespeople.SalespersonError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, f"Penjual {saved.name} disimpan.")
        return redirect("merchant-salespeople")
    start, end, label, preset = _period(request)
    basis = request.GET.get("dasar", "lunas")
    report = salespeople.commission(store, start, end, basis=basis)
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="komisi-penjual-{start}-{end}.csv"'
        writer = csv.writer(response)
        writer.writerow(["Penjual", "Invoice", "Penjualan bersih", "Target", "Tercapai %", "Kurang", "Laba kotor",
            "Diterima", "DPP diterima", "Dasar komisi", "Komisi %", "Komisi"])

        def blank(value):
            return "" if value is None else value
        for row in report["rows"]:
            writer.writerow([row["name"], row["invoices"], row["net"], blank(row["target"]), blank(row["achieved"]),
                blank(row["short"]), row["profit"], row["received"], row["dpp"], row["basis"], row["rate"],
                row["commission"]])
        totals = report["totals"]
        writer.writerow(["Jumlah", "", totals["net"], blank(totals["target"]), blank(totals["achieved"]),
            blank(totals["short"]), totals["profit"], totals["received"], totals["dpp"], totals["basis"], "",
            totals["commission"]])
        return response
    from apps.accounting.models import Employee

    from .models import Salesperson
    month = _month(request.GET.get("bulan")) or start.replace(day=1)
    goals = salespeople.month_targets(store, month)
    target_rows = [{"person": p, "amount": goals.get(p.pk)} for p in Salesperson.objects.filter(store=store).filter(
        Q(is_active=True) | Q(pk__in=list(goals))).order_by("name")]
    return render(request, "merchant/salespeople.html", _merchant_context(request, store,
        target_month=month, target_rows=target_rows,
        people=Salesperson.objects.filter(store=store).select_related("employee").order_by("-is_active", "name"),
        employees=Employee.objects.filter(store=store, is_active=True), report=report, start=start, end=end,
        label=label, preset=preset, presets=PRESETS, basis=report["basis"], bases=salespeople.BASES,
        basis_label=salespeople.BASES[report["basis"]],
        may_edit=may_edit))


def _month(text):
    """"2026-12" → 1 Dec 2026; anything else → None."""
    import datetime
    try:
        year, month = (int(part) for part in (text or "").split("-")[:2])
        return datetime.date(year, month, 1)
    except (TypeError, ValueError):
        return None


def _save_targets(request, store):
    from django.urls import reverse
    month = _month(request.POST.get("bulan"))
    back = reverse("merchant-salespeople") + (f"?bulan={month:%Y-%m}" if month else "") + "#target"
    if month is None:
        messages.error(request, "Pilih bulan targetnya.")
        return redirect(back)
    values = {key[len("target_"):]: value for key, value in request.POST.items() if key.startswith("target_")}
    try:
        changed = salespeople.set_targets(store, month, values, actor=request.user)
    except salespeople.SalespersonError as error:
        messages.error(request, f"Target tidak disimpan. {error}")
    else:
        messages.success(request, f"Target {MONTHS[month.month - 1]} {month.year} disimpan." if changed else
            "Tidak ada target yang berubah.")
    return redirect(back)


@login_required(login_url=LOGIN)
def merchant_sales_detail(request):
    """Laporan penjualan rinci: per pelanggan, barang, penjual or bulan, with returns, HPP and laba kotor."""
    store = _staff_store(request)
    _require_roles(request, store, permissions.roles("reports.view"))
    start, end, label, preset = _period(request)
    group = request.GET.get("per", "pelanggan")
    person = request.GET.get("penjual", "")
    report = sales_detail.build(store, start, end, group=group, salesperson=person or None)
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = (f'attachment; filename="penjualan-{report["group"]}-{start}-{end}.csv"')
        writer = csv.writer(response)
        head = ["Nama", "Keterangan", "Invoice"] + (["Kuantitas"] if report["group"] == "barang" else []) + [
            "Penjualan", "Retur & potongan", "Penjualan bersih", "HPP", "Laba kotor", "Margin %"]
        writer.writerow(head)
        for row in report["rows"] + [report["totals"]]:
            writer.writerow([row.label, row.sub, row.invoice_count] + ([row.quantity] if report["group"] == "barang"
                else []) + [row.sales, row.returns, row.net, row.cogs, row.profit,
                row.margin if row.margin is not None else ""])
        return response
    return render(request, "merchant/sales_detail.html", _merchant_context(request, store, report=report,
        start=start, end=end, label=label, preset=preset, presets=PRESETS, group=report["group"],
        group_label=sales_detail.GROUPS[report["group"]],
        person=person, salespeople=list(salespeople.active(store))))
