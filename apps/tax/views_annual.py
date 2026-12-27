"""SPT Tahunan worksheet and the tax calendar."""
import datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import permissions
from apps.shops.audit import log as audit_log
from apps.shops.dates import parse_date

from . import compliance, fiscal, income_tax, tax_calendar
from .models import ComplianceDuty, FiscalAdjustment, TaxFiling

LOGIN = "/login/"
VIEW_ROLES, EDIT_ROLES = permissions.roles("tax.view"), permissions.roles("tax.edit")


def _number(raw):
    return Decimal((raw or "0").replace(".", "").replace(",", ".") or "0")


@login_required(login_url=LOGIN)
def merchant_spt_tahunan(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    today = timezone.localdate()
    try:
        year = int(request.GET.get("year") or request.POST.get("year") or today.year - 1)
        if not 2000 <= year <= 2100:  # a typed 99999999 is no year (datetime refuses it)
            raise ValueError
    except ValueError:
        year = today.year - 1
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        action = request.POST.get("action")
        if action in ("book", "unbook"):
            try:
                if action == "book":
                    entry = income_tax.book(store, year, actor=request.user)
                    audit_log(store, request.user, "tax.income_tax_booked", entry, year=year)
                    messages.success(request, f"PPh badan {year} dibukukan per 31 Desember {year}.")
                else:
                    income_tax.unbook(store, year, actor=request.user)
                    audit_log(store, request.user, "tax.income_tax_unbooked", store, year=year)
                    messages.success(request, f"Jurnal PPh badan {year} dibatalkan.")
            except income_tax.IncomeTaxError as error:
                messages.error(request, str(error))
            return redirect(f"{request.path}?year={year}#bukukan")
        try:
            if request.POST.get("action") == "delete":
                item = get_object_or_404(FiscalAdjustment, pk=request.POST.get("id"), store=store, year=year)
                item.delete()
                audit_log(store, request.user, "fiscal_adjustment.deleted", store, year=year, description=item.description)
                messages.success(request, "Baris dihapus.")
            else:
                amount = _number(request.POST.get("amount"))
                description = request.POST.get("description", "").strip()[:200]
                kind = request.POST.get("kind")
                if kind not in dict(FiscalAdjustment.KINDS) or not description or amount <= 0:
                    raise ValueError("Isi jenis, keterangan, dan jumlah lebih dari nol.")
                item = FiscalAdjustment.objects.create(store=store, year=year, kind=kind, description=description, amount=amount,
                    created_by=request.user)
                audit_log(store, request.user, "fiscal_adjustment.created", store, year=year, kind=kind, amount=amount)
                messages.success(request, "Baris ditambahkan ke lembar kerja.")
        except (ValueError, InvalidOperation) as error:
            messages.error(request, f"Gagal: {error}")
        return redirect(f"{request.path}?year={year}")
    entry, sheet, current = income_tax.status(store, year)
    return render(request, "merchant/spt_tahunan.html", _merchant_context(request, store, w=sheet, year=year,
        booked=entry, booked_current=current, book_lines=income_tax.amounts(sheet),
        years=range(today.year - 4, today.year + 1), kinds=FiscalAdjustment.KINDS, can_edit=permissions.can(request.user, store, "tax.edit"),
        facility_note=fiscal.DISCOUNT_BASE))


@login_required(login_url=LOGIN)
def merchant_tax_calendar(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    today = timezone.localdate()
    try:
        year, month = (int(x) for x in (request.GET.get("month") or "").split("-"))
        datetime.date(year, month, 1)
    except ValueError:
        year, month = today.year, today.month
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        code, action = request.POST.get("code", "")[:40], request.POST.get("action")
        try:
            if action == "duty":
                due_on = parse_date(request.POST.get("due_on") or "")
                compliance.add_duty(store, title=request.POST.get("title"), category=request.POST.get("category"),
                    due_on=due_on, repeat=request.POST.get("repeat"), notes=request.POST.get("notes"), actor=request.user)
                year, month = due_on.year, due_on.month
                messages.success(request, "Kewajiban ditambahkan ke kalender.")
            elif action == "end_duty":
                duty = get_object_or_404(ComplianceDuty, store=store, pk=code if code.isdigit() else 0)
                compliance.end_duty(duty, today=today, actor=request.user)
                messages.success(request, f"{duty.title} dihentikan. Yang sudah lewat tetap tercatat.")
            elif action == "reminder":
                compliance.save_settings(store, enabled=bool(request.POST.get("enabled")), actor=request.user,
                    recipients=request.POST.get("recipients"), days_before=request.POST.get("days_before"))
                messages.success(request, "Pengingat email disimpan.")
            elif action == "undo":
                TaxFiling.objects.filter(store=store, code=code).delete()
                messages.success(request, "Tanda selesai dihapus.")
            else:
                done_on = datetime.date.fromisoformat(request.POST.get("done_on") or today.isoformat())
                TaxFiling.objects.update_or_create(store=store, code=code, defaults={"done_on": done_on, "done_by": request.user,
                    "reference": request.POST.get("reference", "")[:80]})
                audit_log(store, request.user, "tax_filing.done", store, code=code)
                messages.success(request, "Ditandai sudah dilakukan.")
        except ValueError as error:
            messages.error(request, f"Gagal: {error}")
        return redirect(f"{request.path}?month={year}-{month:02d}")
    rows = sorted(tax_calendar.obligations(store, year, month, today)
        + compliance.month_rows(store, year, month, today), key=lambda r: r["due"])
    prev = (year - 1, 12) if month == 1 else (year, month - 1)
    nxt = (year + 1, 1) if month == 12 else (year, month + 1)
    from .services import tax_profile
    return render(request, "merchant/tax_calendar.html", _merchant_context(request, store, rows=rows, year=year, month=month,
        profile=tax_profile(store), reminder=compliance.settings_for(store), categories=ComplianceDuty.CATEGORIES,
        repeats=ComplianceDuty.REPEATS, duties=ComplianceDuty.objects.filter(store=store, ended_on__isnull=True),
        month_date=datetime.date(year, month, 1), prev=f"{prev[0]}-{prev[1]:02d}", next=f"{nxt[0]}-{nxt[1]:02d}",
        today=today.isoformat(), can_edit=permissions.can(request.user, store, "tax.edit"),
        counts={s: sum(1 for r in rows if r["status"] == s) for s in ("overdue", "soon", "upcoming", "done")}))
