"""Pembelian › Uang muka pembelian: pay a supplier ahead, see what is left, take refunds, void a mistake."""
import datetime
import uuid
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import listing, permissions
from apps.shops.audit import log as audit_log
from apps.shops.audit import trail as audit_trail

from . import approvals, idempotency, supplier_advances
from .bank import bank_accounts, parse_amount
from .ledger import entries_for
from .models import BankAccount, PurchaseOrder, Supplier, SupplierAdvance

LOGIN = "/login/"
EDIT_ROLES = permissions.roles("books.edit")
VIEW_ROLES = permissions.roles("books.view")
FILTERS = [("", "Semua"), ("terbuka", "Masih ada sisa"), ("habis", "Sudah terpakai"), ("batal", "Dibatalkan")]


def _uuid(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def _date(value):
    return datetime.date.fromisoformat(value) if value else timezone.localdate()


def _bank(store, value):
    return BankAccount.objects.filter(store=store, pk=value).select_related("account").first() if value else None


def pay_from_payload(store, p, actor):
    """Run a down payment from its fields (the form, or an approved request)."""
    supplier = Supplier.objects.get(store=store, pk=p["supplier_id"])
    order = PurchaseOrder.objects.filter(store=store, pk=p.get("po_id")).first() if p.get("po_id") else None
    advance = supplier_advances.pay(store, supplier=supplier, amount=Decimal(p["amount"]),
        paid_on=datetime.date.fromisoformat(p["paid_on"]), bank_account=_bank(store, p.get("bank_account_id")),
        purchase_order=order, method=p.get("method") or "transfer", reference=p.get("reference", ""),
        note=p.get("note", ""), actor=actor)
    audit_log(store, actor, "supplier_advance.paid", advance, amount=advance.amount, supplier=supplier.name,
        approved=bool(p.get("approved")))
    return advance


@login_required(login_url=LOGIN)
def merchant_supplier_advances(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    can_edit = permissions.can(request.user, store, "books.edit")
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        return _create(request, store)
    status = request.GET.get("status", "")
    supplier_id = request.GET.get("supplier", "")
    found = SupplierAdvance.objects.filter(store=store).select_related("supplier", "purchase_order",
        "bank_account").prefetch_related("applications", "refunds")
    if supplier_id.isdigit():
        found = found.filter(supplier_id=supplier_id)
    found, lf = listing.narrow(request, found, day="paid_on", keep=("supplier",), search=("number", "supplier__name",
        "purchase_order__number", "reference", "note"), picks=[("status", "Status", [f for f in FILTERS if f[0]])])
    rows = list(found)          # what is left of an advance is worked out per row
    if status == "terbuka":
        rows = [r for r in rows if r.remaining > 0]
    elif status == "habis":
        rows = [r for r in rows if not r.is_void and r.remaining <= 0]
    elif status == "batal":
        rows = [r for r in rows if r.is_void]
    open_rows = [a for a in supplier_advances.live(store) if a.remaining > 0]
    suppliers = Supplier.objects.filter(store=store, is_active=True)
    orders = (PurchaseOrder.objects.filter(store=store, status__in=[PurchaseOrder.OPEN, PurchaseOrder.PARTIAL])
        .select_related("supplier").order_by("-order_date")[:200])
    return render(request, "merchant/supplier_advances.html", _merchant_context(request, store,
        page=listing.page(request, rows), lf=lf, suppliers=suppliers, orders=orders,
        banks=bank_accounts(store), open_total=sum((a.remaining for a in open_rows), Decimal(0)),
        open_count=len(open_rows), open_suppliers=len({a.supplier_id for a in open_rows}),
        today=timezone.localdate().isoformat(), idem_key=idempotency.new_key(), can_edit=can_edit,
        pick_supplier=request.GET.get("supplier", ""), pick_po=request.GET.get("po", "")))


def _create(request, store):
    with idempotency.once(store, "supplier_advance", request.POST.get("idem")) as run:
        if run.repeat:
            messages.info(request, "Uang muka ini sudah dicatat.")
            return redirect("merchant-supplier-advances")
        try:
            supplier = Supplier.objects.filter(store=store, pk=request.POST.get("supplier") or 0).first()
            if supplier is None:
                raise supplier_advances.AdvanceError("Pilih supplier.")
            amount = parse_amount(request.POST.get("amount") or "0")
            payload = {"supplier_id": supplier.pk, "amount": str(amount),
                "paid_on": _date(request.POST.get("paid_on")).isoformat(),
                "bank_account_id": request.POST.get("bank_account") or None,
                "po_id": str(_uuid(request.POST.get("po"))) if _uuid(request.POST.get("po")) else None,
                "method": request.POST.get("method") or "transfer",
                "reference": request.POST.get("reference", "")[:120], "note": request.POST.get("note", "")[:200]}
            if approvals.required(store, "bill_payment", amount, request.user):
                approvals.submit(store, "bill_payment", amount, f"Uang muka ke {supplier.name}",
                    {**payload, "advance": True}, request.user, subject=supplier)
                run.finish("approval")
                messages.info(request, "Uang muka ini perlu persetujuan orang lain karena nilainya besar. "
                    "Sudah diajukan di menu Persetujuan.")
                return redirect("merchant-supplier-advances")
            advance = pay_from_payload(store, payload, request.user)
        except (supplier_advances.AdvanceError, ValueError, ArithmeticError) as error:
            messages.error(request, f"Gagal: {error}")
            return redirect("merchant-supplier-advances")
        run.finish(advance.pk)
        messages.success(request, f"Uang muka {advance.number} ke {advance.supplier.name} dicatat.")
        return redirect("merchant-supplier-advance", advance_id=advance.pk)


@login_required(login_url=LOGIN)
def merchant_supplier_advance(request, advance_id):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    advance = get_object_or_404(SupplierAdvance.objects.select_related("supplier", "purchase_order", "bank_account", "debit_note"),
        pk=advance_id, store=store)
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        action = request.POST.get("action")
        try:
            if action == "refund":
                with idempotency.once(store, "supplier_advance_refund", request.POST.get("idem")) as run:
                    if run.repeat:
                        messages.info(request, "Pengembalian ini sudah dicatat.")
                    else:
                        row = supplier_advances.refund(advance, parse_amount(request.POST.get("amount") or "0"),
                            received_on=_date(request.POST.get("received_on")),
                            bank_account=_bank(store, request.POST.get("bank_account")),
                            note=request.POST.get("note", ""), actor=request.user)
                        run.finish(row.pk)
                        audit_log(store, request.user, "supplier_advance.refunded", advance, amount=row.amount)
                        messages.success(request, "Pengembalian uang muka dicatat.")
            elif action == "void":
                supplier_advances.void(advance, reason=request.POST.get("reason", ""), actor=request.user)
                audit_log(store, request.user, "supplier_advance.voided", advance,
                    reason=request.POST.get("reason", "")[:200])
                messages.success(request, f"Uang muka {advance.number} dibatalkan; uangnya kembali ke rekening.")
            else:
                raise Http404
        except (supplier_advances.AdvanceError, ValueError, ArithmeticError) as error:
            messages.error(request, f"Gagal: {error}")
        return redirect("merchant-supplier-advance", advance_id=advance.pk)
    advance = SupplierAdvance.objects.select_related("supplier", "purchase_order", "bank_account", "debit_note").get(
        pk=advance.pk)
    uses = list(advance.applications.select_related("bill"))
    refunds = list(advance.refunds.select_related("bank_account"))
    journal = entries_for(store, [("supplier_advance", advance.pk)]
        + [("bill_payment", p.pk) for p in uses] + [("supplier_advance_refund", r.pk) for r in refunds])
    return render(request, "merchant/supplier_advance_detail.html", _merchant_context(request, store,
        advance=advance, uses=uses, refunds=refunds, journal=journal, audit=audit_trail(store, advance),
        banks=bank_accounts(store), today=timezone.localdate().isoformat(), idem_key=idempotency.new_key(),
        can_edit=permissions.can(request.user, store, "books.edit")))
