"""Penjual & komisi, and Laporan penjualan rinci (per pelanggan / barang / penjual / bulan, with laba kotor)."""
import csv

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone

from apps.accounting import reports as period_tools
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import permissions
from apps.shops.dates import parse_date

from . import commissions, sales_detail, salespeople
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
    if request.method == "POST" and request.POST.get("action", "").startswith("commission_"):
        _require_roles(request, store, permissions.roles("sales.commission"))
        return _commission_action(request, store)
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
        target_month=month, target_rows=target_rows, **_commission_context(request, store),
        people=Salesperson.objects.filter(store=store).select_related("employee").order_by("-is_active", "name"),
        employees=Employee.objects.filter(store=store, is_active=True), report=report, start=start, end=end,
        label=label, preset=preset, presets=PRESETS, basis=report["basis"], bases=salespeople.BASES,
        basis_label=salespeople.BASES[report["basis"]],
        may_edit=may_edit))


def _commission_context(request, store):
    """The "Komisi dibukukan" panel: the last booked commissions, the month to book next, accounts to pay from."""
    from apps.accounting import bank as bank_service
    from apps.accounting.idempotency import new_key

    from .models import SalesCommission
    today = timezone.localdate()
    last_month = (today.replace(day=1) - timezone.timedelta(days=1)).replace(day=1)
    used = commissions.basis_in_use(store)
    rows = list(SalesCommission.objects.filter(store=store).select_related("salesperson", "paid_from",
        "salesperson__employee").order_by("-month", "salesperson__name")[:60])
    return {"commission_rows": rows, "commission_month": last_month, "commission_basis": used,
        "commission_months": _months_back(last_month, 12),
        "commission_open": commissions.open_amount(store),
        "may_commission": permissions.can(request.user, store, "sales.commission"),
        "pph_choices": commissions.PPH_CHOICES, "money_accounts": bank_service.bank_accounts(store),
        "commission_idem": new_key(), "today": today}


def _months_back(month, count):
    """``month`` and the ``count - 1`` months before it, newest first (first days)."""
    found = []
    for _ in range(count):
        found.append(month)
        month = (month - timezone.timedelta(days=1)).replace(day=1)
    return found


def _commission_action(request, store):
    """Book a month, pay, or void a commission or its payment (``action=commission_*``)."""
    from django.urls import reverse

    from apps.accounting import idempotency
    from apps.accounting.models import BankAccount

    from .models import SalesCommission
    back = redirect(reverse("merchant-salespeople") + "#komisi")
    action = request.POST.get("action")
    commission = None
    if action != "commission_book":
        commission = SalesCommission.objects.filter(store=store, pk=request.POST.get("commission") or 0).first()
        if commission is None:
            messages.error(request, "Komisi tidak ditemukan.")
            return back
    try:
        if action == "commission_book":
            month = commissions.parse_month(request.POST.get("bulan"))
            if month is None:
                raise commissions.CommissionError("Pilih bulan komisinya.")
            with idempotency.once(store, "commission_book", request.POST.get("idem")) as run:
                if run.repeat:
                    return back
                made = commissions.book_month(store, month, basis=request.POST.get("dasar", ""), actor=request.user)
                run.finish(made[0].pk)
            messages.success(request, f"Komisi {commissions.month_label(month)} dibukukan untuk {len(made)} penjual.")
        elif action == "commission_pay":
            account = BankAccount.objects.filter(store=store, pk=request.POST.get("bank_account") or 0).first()
            with idempotency.once(store, "commission_pay", request.POST.get("idem")) as run:
                if run.repeat:
                    return back
                paid, waiting = commissions.pay(commission, paid_on=parse_date(request.POST.get("paid_on") or ""),
                    bank_account=account, pph_kind=request.POST.get("pph_kind", ""),
                    pph_rate=request.POST.get("pph_rate") or None, actor=request.user)
                run.finish(paid.pk)
            messages.success(request, "Pembayaran komisi menunggu persetujuan." if waiting else
                f"Komisi {paid.salesperson.name} dibayar.")
        elif action == "commission_void":
            commissions.void(commission, reason=request.POST.get("reason", ""), actor=request.user)
            messages.success(request, "Komisi dibatalkan; bulannya bisa dibukukan lagi.")
        elif action == "commission_unpay":
            commissions.void_payment(commission, reason=request.POST.get("reason", ""), actor=request.user)
            messages.success(request, "Pembayaran komisi dibatalkan; komisinya kembali terutang.")
        else:
            messages.error(request, "Aksi tidak dikenal.")
    except (commissions.CommissionError, ValueError) as error:
        messages.error(request, str(error))
    return back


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
    if person not in ("", "-") and not person.isdigit():
        person = ""  # a hand-edited ?penjual=abc: show everyone, as with no choice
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


@login_required(login_url=LOGIN)
def merchant_invoice_audit(request):
    """Jejak audit invoice: every change after issue, cancellation (with its reason) and rule someone was allowed
    past, for the accountant or auditor (tax/invoice_rules.audit_rows)."""
    from .invoice_rules import AUDIT_ACTIONS, audit_rows
    store = _staff_store(request)
    _require_roles(request, store, permissions.roles("reports.view") | permissions.roles("sales.edit"))
    start, end, label, preset = _period(request)
    action = request.GET.get("jenis", "")
    rows = audit_rows(store, start, end, action=action)
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="jejak-audit-invoice-{start}-{end}.csv"'
        writer = csv.writer(response)
        writer.writerow(["Waktu", "Oleh", "Dokumen", "Nomor", "Kejadian", "Rincian"])
        for row in rows:
            writer.writerow([timezone.localtime(row["when"]).strftime("%d/%m/%Y %H:%M"), row["who"],
                {"CreditNote": "Nota kredit", "Customer": "Pelanggan", "Store": "Aturan"}.get(row["kind"], "Invoice"),
                row["number"], row["what"], row["detail"]])
        return response
    counts = {}
    for row in rows:
        counts[row["what"]] = counts.get(row["what"], 0) + 1
    return render(request, "merchant/invoice_audit.html", _merchant_context(request, store, rows=rows,
        counts=sorted(counts.items()), start=start, end=end, label=label, preset=preset, presets=PRESETS,
        actions=sorted(AUDIT_ACTIONS.items(), key=lambda item: item[1]), action=action))
