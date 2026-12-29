"""Kas & bank › Giro & cek: write a giro down, clear it, or mark it refused by the bank (``tax/giro.py``)."""
import datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q, Sum
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from apps.accounting import approvals, idempotency
from apps.accounting.bank import bank_accounts
from apps.accounting.models import BankAccount, Bill, Supplier
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import listing
from apps.shops.audit import log as audit_log
from apps.shops.audit import trail as audit_trail
from apps.shops.models import Customer
from apps.shops.permissions import can, maker_may_not_check, roles

from . import giro as service
from .models import Giro
from .sales_views import _amount, _bank, _customer, _date, _registered_payer

LOGIN = "/login/"
VIEW = {Giro.IN: "sales.view", Giro.OUT: "books.view"}
EDIT = {Giro.IN: "sales.edit", Giro.OUT: "books.edit"}


def _allowed(request, store, table):
    return [direction for direction, permission in table.items() if can(request.user, store, permission)]


@login_required(login_url=LOGIN)
def merchant_giros(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("sales.view") | roles("books.view"))
    seen = _allowed(request, store, VIEW)
    mine = Giro.objects.filter(store=store, direction__in=seen)
    today = timezone.localdate()
    rows, lf = listing.narrow(request, mine.select_related("bank_account"), day="due_date",
        search=("number", "bank_name", "party_name", "note"),
        picks=[("arah", "Arah", [d for d in Giro.DIRECTIONS if d[0] in seen]), ("status", "Status", Giro.STATUSES)])
    if request.GET.get("arah") in seen:
        rows = rows.filter(direction=request.GET["arah"])
    if request.GET.get("status") in dict(Giro.STATUSES):
        rows = rows.filter(status=request.GET["status"])
    waiting = mine.filter(status=Giro.OPEN)
    figures = waiting.aggregate(money_in=Sum("amount", filter=Q(direction=Giro.IN), default=0),
        money_out=Sum("amount", filter=Q(direction=Giro.OUT), default=0),
        count_in=Count("pk", filter=Q(direction=Giro.IN)), count_out=Count("pk", filter=Q(direction=Giro.OUT)),
        ready=Sum("amount", filter=Q(due_date__lte=today), default=0), ready_count=Count("pk", filter=Q(due_date__lte=today)))
    return render(request, "merchant/giros.html", _merchant_context(request, store, page=listing.page(request, rows),
        lf=lf, figures=figures, seen=seen, edits=_allowed(request, store, EDIT), today=today))


def _payload(request, store, direction, customer, name, supplier):
    lines = [(key[5:], _amount(value)) for key, value in request.POST.items() if key.startswith("line_") and value.strip()]
    bank = _bank(store, request.POST.get("bank_account"))
    received, due = _date(request.POST.get("received_on")), _date(request.POST.get("due_date"))
    if not received or not due:
        raise service.GiroError("Isi tanggal terima dan tanggal jatuh tempo.")
    return {"direction": direction, "number": request.POST.get("number", ""), "bank_name": request.POST.get("bank_name", ""),
        "kind": request.POST.get("kind", "giro"), "amount": str(_amount(request.POST.get("amount"))),
        "received_on": received.isoformat(), "due_date": due.isoformat(), "lines": [(pk, str(value)) for pk, value in lines],
        "customer_id": str(customer.pk) if customer else None, "name": name, "supplier_id": supplier.pk if supplier else None,
        "bank_account_id": bank.pk if bank else None, "note": request.POST.get("note", "")[:200]}


def record_from_payload(store, p, actor):
    """Write down a giro from its fields (the form, or an approved request)."""
    day = datetime.date.fromisoformat
    giro = service.record(store, direction=p["direction"], number=p["number"], bank_name=p["bank_name"], kind=p["kind"],
        amount=Decimal(p["amount"]), received_on=day(p["received_on"]), due_date=day(p["due_date"]),
        lines=[(pk, Decimal(value)) for pk, value in p["lines"]], customer=_customer(store, p.get("customer_id")),
        name=p.get("name", ""), supplier=Supplier.objects.filter(store=store, pk=p.get("supplier_id") or 0).first(),
        bank_account=BankAccount.objects.filter(store=store, pk=p.get("bank_account_id") or 0).first(), note=p.get("note", ""),
        actor=actor)
    audit_log(store, actor, "giro.created", giro, amount=giro.amount, approved=bool(p.get("approved")))
    return giro


@login_required(login_url=LOGIN)
def merchant_giro_new(request):
    store = _staff_store(request)
    data = request.POST if request.method == "POST" else request.GET
    direction = Giro.OUT if data.get("arah") == Giro.OUT else Giro.IN
    _require_roles(request, store, roles(EDIT[direction]))
    customer = supplier = None
    name = ""
    if direction == Giro.IN:
        customer = _customer(store, data.get("customer"))
        name = customer.name if customer else data.get("buyer", "").strip()
        if name and not customer:
            customer = _registered_payer(store, request, name)
            name = customer.name if customer else name
    elif str(data.get("supplier", "")).isdigit():
        supplier = Supplier.objects.filter(store=store, pk=data["supplier"]).first()
        name = supplier.name if supplier else ""
    if request.method == "POST" and name:
        with idempotency.once(store, "giro", request.POST.get("idem")) as run:
            if run.repeat:
                messages.info(request, "Giro ini sudah dicatat.")
                return redirect("merchant-giros")
            try:
                done = _save(request, store, _payload(request, store, direction, customer, name, supplier), supplier)
            except (service.GiroError, InvalidOperation, ValueError) as error:
                messages.error(request, f"Gagal: {error}" if isinstance(error, service.GiroError) else "Jumlah tidak valid.")
            else:
                run.finish(done.pk if done else "approval")
                return redirect("merchant-giro", done.pk) if done else redirect("merchant-giros")
    documents = service.open_documents(store, direction, customer=customer, name=name, supplier=supplier) if name else []
    for row in documents:
        row.typed = request.POST.get(f"line_{row.pk}", "")
    return render(request, "merchant/giro_new.html", _merchant_context(request, store, direction=direction,
        customer=customer, supplier=supplier, name=name, documents=documents, banks=bank_accounts(store),
        customers=Customer.objects.filter(store=store).order_by("name")[:500] if direction == Giro.IN else [],
        suppliers=Supplier.objects.filter(store=store, is_active=True) if direction == Giro.OUT else [],
        edits=_allowed(request, store, EDIT), kinds=Giro.KINDS, post=request.POST, today=timezone.localdate().isoformat(),
        idem_key=request.POST.get("idem") or idempotency.new_key()))


def _save(request, store, payload, supplier):
    """The giro, or None when it was handed to an approver. An outgoing giro follows the rules of paying a bill."""
    if payload["direction"] == Giro.OUT:
        total = sum((Decimal(value) for _pk, value in payload["lines"]), Decimal(0))
        if approvals.required(store, "bill_payment", total, request.user):
            approvals.submit(store, "bill_payment", total, f"Giro {payload['number']} ke {payload['name']}",
                {**payload, "giro": True}, request.user, subject=supplier)
            messages.info(request, "Giro ini perlu persetujuan orang lain karena nilainya besar. "
                "Sudah diajukan di menu Persetujuan.")
            return None
        for bill in Bill.objects.filter(store=store, pk__in=[pk for pk, value in payload["lines"] if Decimal(value) > 0]):
            if maker_may_not_check(store, request.user, bill.created_by, "books.edit"):
                raise service.GiroError(f"Tagihan {bill.number or 'ini'} Anda buat sendiri; minta admin atau keuangan "
                    "lain yang membayarnya.")
    giro = record_from_payload(store, payload, request.user)
    messages.success(request, f"{giro.label} dicatat.")
    return giro


@login_required(login_url=LOGIN)
def merchant_giro(request, giro_id):
    store = _staff_store(request)
    _require_roles(request, store, roles("sales.view") | roles("books.view"))
    giro = get_object_or_404(Giro.objects.select_related("customer", "supplier", "bank_account", "receipt", "created_by"),
        pk=giro_id, store=store)
    if giro.direction not in _allowed(request, store, VIEW):
        raise Http404
    if request.method == "POST":
        _require_roles(request, store, roles(EDIT[giro.direction]))
        action = request.POST.get("action")
        try:
            if action == "clear":       # a second press finds the giro no longer waiting, so it needs no key
                service.clear(giro, on=_date(request.POST.get("on")), actor=request.user,
                    bank_account=_bank(store, request.POST.get("bank_account")))
                audit_log(store, request.user, "giro.cleared", giro, amount=giro.amount)
                messages.success(request, f"{giro.label} cair dan sudah dibukukan.")
            elif action == "bounce":
                service.bounce(giro, on=_date(request.POST.get("on")), reason=request.POST.get("reason"), actor=request.user)
                audit_log(store, request.user, "giro.bounced", giro, reason=request.POST.get("reason", "")[:200])
                messages.success(request, f"{giro.label} ditandai ditolak bank. Tagihannya masih terbuka.")
            elif action == "undo":
                service.undo_payment(giro, reason=request.POST.get("reason"), actor=request.user)
                audit_log(store, request.user, "giro.payment_voided", giro, reason=request.POST.get("reason", "")[:200])
                messages.success(request, f"Pencairan {giro.label} dibatalkan. Tagihannya terbuka lagi.")
            elif action == "void":
                service.void(giro, reason=request.POST.get("reason"), actor=request.user)
                audit_log(store, request.user, "giro.voided", giro, reason=request.POST.get("reason", "")[:200])
                messages.success(request, f"{giro.label} dibatalkan.")
        except service.GiroError as error:
            messages.error(request, f"Gagal: {error}")
        return redirect("merchant-giro", giro.pk)
    lines = list(giro.lines.select_related("invoice", "bill").order_by("pk"))
    for line in lines:
        line.document = line.invoice or line.bill
        line.url = reverse("merchant-invoice-detail" if line.invoice_id else "merchant-bill-detail", args=[line.document.pk])
    return render(request, "merchant/giro_detail.html", _merchant_context(request, store, giro=giro, lines=lines,
        rest=giro.amount - sum((line.amount for line in lines), Decimal(0)), banks=bank_accounts(store),
        audit=audit_trail(store, giro), today=timezone.localdate(),
        can_edit=giro.direction in _allowed(request, store, EDIT)))
