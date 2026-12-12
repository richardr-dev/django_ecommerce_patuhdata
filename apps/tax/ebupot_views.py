"""e-Bupot pages: the month's BPPU / BPMP worksheet, the Kode objek pajak settings, and 1721-A1 per employee."""
import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import permissions
from apps.shops.audit import log as audit_log

from . import ebupot

LOGIN = "/login/"
VIEW_ROLES, EDIT_ROLES = permissions.roles("tax.view"), permissions.roles("tax.edit")


def _month(request):
    raw = request.GET.get("month") or request.POST.get("month") or ""
    try:
        year, month = (int(part) for part in raw.split("-"))
        datetime.date(year, month, 1)
    except ValueError:
        today = timezone.localdate()
        year, month = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
    return year, month


@login_required(login_url=LOGIN)
def merchant_ebupot(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    year, month = _month(request)
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        values = {kind: request.POST.get(f"code_{kind}", "") for kind in ebupot.KIND_LABELS}
        try:
            ebupot.save_codes(store, values, nitku=request.POST.get("nitku", ""))
        except ValueError as error:
            messages.error(request, str(error))
        else:
            audit_log(store, request.user, "tax.bupot_codes_saved", store, codes=values)
            messages.success(request, "Kode objek pajak disimpan.")
        return redirect(f"{request.path}?month={year}-{month:02d}")
    if request.GET.get("format") == "xlsx":
        book, count = ebupot.workbook(store, year, month)
        response = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        response["Content-Disposition"] = f'attachment; filename="ebupot-{year}-{month:02d}.xlsx"'
        book.save(response)
        audit_log(store, request.user, "tax.ebupot_exported", store, period=f"{year}-{month:02d}", count=count)
        return response
    bppu, bpmp = ebupot.unified(store, year, month), ebupot.monthly_employees(store, year, month)
    bpnr, bp21 = ebupot.non_residents(store, year, month), ebupot.non_employees(store, year, month)
    setting = ebupot.settings_for(store)
    own = ebupot.codes(store)
    kinds = [(kind, label, own.get(kind, ""), (setting.codes or {}).get(kind, ""))
        for kind, label in ebupot.KIND_LABELS.items() if kind != "lainnya"]
    return render(request, "merchant/ebupot.html", _merchant_context(request, store, year=year, month=month,
        month_label=datetime.date(year, month, 1), bppu=bppu, bpmp=bpmp, bpnr=bpnr, bp21=bp21,
        problems=ebupot.problems(bppu + bpmp + bp21 + bpnr),
        nitku=ebupot.nitku(store), own_nitku=setting.nitku, kinds=kinds, limitation=ebupot.LIMITATION,
        a1_year=year if month == 12 else year - 1 if month < 3 else year,
        can_edit=permissions.can(request.user, store, "tax.edit")))


@login_required(login_url=LOGIN)
def merchant_a1_list(request):
    store = _staff_store(request)
    _require_roles(request, store, permissions.roles("payroll.view"))
    today = timezone.localdate()
    try:
        year = int(request.GET.get("year") or (today.year if today.month == 12 else today.year - 1))
        if not 2000 <= year <= 2100:  # a typed 99999999 is no year (datetime refuses it)
            raise ValueError
    except ValueError:
        year = today.year - 1
    rows = [ebupot.a1(store, employee, year) for employee in ebupot.a1_employees(store, year)]
    return render(request, "merchant/a1_list.html", _merchant_context(request, store, year=year, rows=rows,
        years=range(today.year, today.year - 5, -1)))


@login_required(login_url=LOGIN)
def merchant_a1(request, employee_id, year):
    from apps.accounting.models import Employee

    from .services import tax_profile
    store = _staff_store(request)
    _require_roles(request, store, permissions.roles("payroll.view"))
    employee = get_object_or_404(Employee, pk=employee_id, store=store)
    data = ebupot.a1(store, employee, year)
    if data is None:
        raise Http404
    return render(request, "merchant/a1.html", {"store": store, "merchant_store": store, "a": data,
        "profile": tax_profile(store), "nitku": ebupot.nitku(store)})
