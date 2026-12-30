"""Penjualan › Tukar faktur: the list, the form, one paper and its print (``tax/handovers.py``)."""
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from apps.accounting import idempotency
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import listing
from apps.shops.audit import log as audit_log
from apps.shops.audit import trail as audit_trail
from apps.shops.dates import tgl
from apps.shops.permissions import can, roles

from . import handovers as service
from .receivables import aging
from .sales_views import _customer, _date

LOGIN = "/login/"
VIEW = roles("sales.view") | roles("books.view")
BY_NAME = "nama:"       # a buyer who is not in Pelanggan is chosen by name


@login_required(login_url=LOGIN)
def merchant_handovers(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW)
    today = timezone.localdate()
    found, lf = listing.narrow(request, service.rows(store), day="handed_on",
        search=("number", "party_name", "received_by", "note"), picks=[("status", "Status", service.STATES)])
    if request.GET.get("status") in dict(service.STATES):
        found = service.in_state(found, request.GET["status"], today)
    page = listing.page(request, found)
    for row in page.object_list:
        service.describe(row, today)
    waiting = [service.describe(row, today) for row in service.in_state(service.rows(store), "", today)]
    until = today + timedelta(days=service.SOON)
    groups = {"open": waiting, "late": [row for row in waiting if row.state == "late"],
        "soon": [row for row in waiting if row.state == "wait" and row.promised_on <= until]}
    figures = {key: {"amount": sum(row.rest for row in group), "count": len(group)} for key, group in groups.items()}
    return render(request, "merchant/handovers.html", _merchant_context(request, store, page=page, lf=lf, figures=figures,
        may_edit=can(request.user, store, "sales.edit")))


def _party(store, value):
    """``(customer, name)`` from the picker: a customer id, or ``nama:<name>``."""
    value = (value or "").strip()
    if value.startswith(BY_NAME):
        return None, value[len(BY_NAME):].strip()
    customer = _customer(store, value)
    return customer, customer.name if customer else ""


@login_required(login_url=LOGIN)
def merchant_handover_new(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("sales.edit"))
    data = request.POST if request.method == "POST" else request.GET
    customer, name = _party(store, data.get("untuk"))
    if request.method == "POST" and name:
        with idempotency.once(store, "handover", request.POST.get("idem")) as run:
            if run.repeat:
                messages.info(request, "Tukar faktur ini sudah disimpan.")
                return redirect("merchant-handover", run.earlier) if run.earlier else redirect("merchant-handovers")
            try:
                promised = _date(request.POST.get("promised_on"))
                if request.POST.get("promised_on") and not promised:
                    raise service.HandoverError("Tanggal janji bayar tidak terbaca.")
                handover = service.create(store, customer=customer, name=name, invoice_ids=request.POST.getlist("invoice"),
                    handed_on=_date(request.POST.get("handed_on")), promised_on=promised,
                    received_by=request.POST.get("received_by"), note=request.POST.get("note"), actor=request.user)
            except service.HandoverError as error:
                messages.error(request, f"Gagal: {error}")
            else:
                audit_log(store, request.user, "handover.created", handover, invoices=len(request.POST.getlist("invoice")))
                run.finish(handover.pk)
                messages.success(request, f"{handover.number} disimpan. Cetak tanda terimanya untuk pelanggan.")
                return redirect("merchant-handover", handover.pk)
    parties, _totals = aging(store, timezone.localdate())
    for row in parties:
        row["value"] = str(row["customer_id"]) if row["customer_id"] else BY_NAME + row["name"]
    parties.sort(key=lambda row: row["name"].lower())
    chosen = set(request.POST.getlist("invoice"))
    documents = service.open_documents(store, customer, name) if name else []
    for row in documents:
        row.ticked = str(row.pk) in chosen
    return render(request, "merchant/handover_new.html", _merchant_context(request, store, parties=parties, name=name,
        untuk=(str(customer.pk) if customer else BY_NAME + name) if name else "", documents=documents,
        free=sum(1 for row in documents if not row.handover), post=request.POST, today=timezone.localdate(),
        latest=timezone.localdate() + timedelta(days=service.AHEAD), idem_key=request.POST.get("idem") or idempotency.new_key()))


def _one(store, handover_id):
    return get_object_or_404(service.rows(store).select_related("customer", "created_by"), pk=handover_id)


@login_required(login_url=LOGIN)
def merchant_handover(request, handover_id):
    store = _staff_store(request)
    _require_roles(request, store, VIEW)
    handover = _one(store, handover_id)
    if request.method == "POST":
        _require_roles(request, store, roles("sales.edit"))
        try:
            if request.POST.get("action") == "promise":
                changed, before = service.promise(handover, promised_on=_date(request.POST.get("promised_on")),
                    received_by=request.POST.get("received_by"))
                days = f"{tgl(before)} menjadi {tgl(changed.promised_on)}" if before else tgl(changed.promised_on)
                audit_log(store, request.user, "handover.promised", changed, changes=f"Janji bayar {days}")
                messages.success(request, f"Janji bayar dicatat: {tgl(changed.promised_on)}.")
            elif request.POST.get("action") == "void":
                service.void(handover, reason=request.POST.get("reason"))
                audit_log(store, request.user, "handover.voided", handover, reason=request.POST.get("reason", "")[:200])
                messages.success(request, f"{handover.number} dibatalkan. Invoicenya tidak berubah.")
        except service.HandoverError as error:
            messages.error(request, f"Gagal: {error}")
        return redirect("merchant-handover", handover.pk)
    return render(request, "merchant/handover_detail.html", _merchant_context(request, store, h=service.describe(handover),
        audit=audit_trail(store, handover), may_edit=can(request.user, store, "sales.edit")))


@login_required(login_url=LOGIN)
def merchant_handover_print(request, handover_id):
    """Tanda terima: one A4 sheet with room for both signatures."""
    from apps.accounting.models import BankAccount
    store = _staff_store(request)
    _require_roles(request, store, VIEW)
    handover = _one(store, handover_id)
    banks = BankAccount.objects.filter(store=store, is_active=True).exclude(account_number="").order_by("created_at")
    return render(request, "tax/handover_print.html", {"store": store, "h": service.describe(handover), "banks": banks,
        "may_see_contacts": can(request.user, store, "customers.contacts")})
