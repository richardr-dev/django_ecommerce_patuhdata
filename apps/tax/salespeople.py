"""Penjual (salesperson): the list, who an invoice counts for, and the commission report.

A salesperson is attribution, not money: setting one on an invoice books nothing and may change after the amounts
lock (logged). The invoice form starts on the customer's own salesperson (``Customer.salesperson``).

Commission (``commission``) is ``commission_rate`` % of either
* **faktur**: net sales of the period (``sales_detail.build`` per penjual: penjualan − retur, before PPN), or
* **lunas**: the DPP part of the money received in the period on their invoices (``sales_detail.collected``),
which is what Accurate calls commission on payment. Nothing is booked: the commission is paid through Penggajian
(lembur/bonus) or Kas & bank like any other cost.
"""
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.db import IntegrityError, transaction

from apps.shops.audit import log as audit_log

from . import sales_detail
from .models import Invoice, Salesperson

ZERO = Decimal(0)
BASES = {"faktur": "Dari penjualan (faktur)", "lunas": "Dari pembayaran diterima (lunas)"}


class SalespersonError(ValueError):
    pass


def active(store):
    return Salesperson.objects.filter(store=store, is_active=True).order_by("name")


def find(store, value):
    """The store's salesperson for a posted id, else ``None``."""
    value = str(value or "").strip()
    return Salesperson.objects.filter(store=store, pk=value).first() if value.isdigit() else None


def _rate(raw):
    raw = str(raw or "").strip().replace(",", ".")
    try:
        rate = Decimal(raw) if raw else ZERO
    except InvalidOperation:
        raise SalespersonError("Komisi harus berupa angka persen, mis. 2,5.") from None
    if not ZERO <= rate <= 100:
        raise SalespersonError("Komisi harus antara 0 dan 100%.")
    return rate


def save(store, *, name, code="", phone="", commission_rate="", is_active=True, employee=None, person=None,
        actor=None):
    """Add a salesperson, or change ``person``. A name is unique per company."""
    name = " ".join((name or "").split())[:120]
    if not name:
        raise SalespersonError("Isi nama penjual.")
    if employee is not None and employee.store_id != store.id:
        raise SalespersonError("Karyawan tidak ditemukan.")
    person = person or Salesperson(store=store)
    if Salesperson.objects.filter(store=store, name__iexact=name).exclude(pk=person.pk).exists():
        raise SalespersonError(f"Penjual bernama {name} sudah ada.")
    person.name, person.code, person.phone = name, (code or "").strip()[:20], (phone or "").strip()[:30]
    person.commission_rate, person.is_active, person.employee = _rate(commission_rate), bool(is_active), employee
    try:
        with transaction.atomic():
            person.save()
    except IntegrityError:
        raise SalespersonError(f"Penjual bernama {name} sudah ada.") from None
    audit_log(store, actor, "salesperson.saved", person, name=name, commission_rate=str(person.commission_rate))
    return person


def assign(invoice, person, *, actor=None):
    """Who ``invoice`` counts for. Allowed on any invoice that stands, paid or not: no amount changes."""
    if invoice.status == Invoice.STATUS_VOID:
        raise SalespersonError("Invoice yang dibatalkan tidak bisa diubah.")
    if person is not None and person.store_id != invoice.store_id:
        raise SalespersonError("Penjual tidak ditemukan.")
    if invoice.salesperson_id == (person.pk if person else None):
        return invoice
    before = invoice.salesperson.name if invoice.salesperson_id else ""
    Invoice.objects.filter(pk=invoice.pk).update(salesperson=person)
    invoice.salesperson = person
    audit_log(invoice.store, actor, "invoice.salesperson_set", invoice, number=invoice.number, before=before,
        after=person.name if person else "")
    return invoice


def commission(store, start, end, *, basis="lunas"):
    """One row per salesperson with sales in the period or money collected in it, plus a total."""
    basis = basis if basis in BASES else "lunas"
    report = sales_detail.build(store, start, end, group="penjual")
    by_person = {row.key: row for row in report["rows"]}
    money = sales_detail.collected(store, start, end)
    people = {p.pk: p for p in Salesperson.objects.filter(store=store)}
    rows = []
    for key in sorted(set(by_person) | set(money), key=lambda k: (k is None, people[k].name if k in people else "")):
        sold = by_person.get(key)
        received, dpp = money.get(key, (ZERO, ZERO))
        person = people.get(key)
        rate = person.commission_rate if person else ZERO
        basis_amount = dpp if basis == "lunas" else (sold.net if sold else ZERO)
        rows.append({"person": person, "name": person.name if person else sales_detail.NO_SALESPERSON,
            "invoices": sold.invoice_count if sold else 0, "net": sold.net if sold else ZERO,
            "profit": sold.profit if sold else ZERO, "received": received, "dpp": dpp, "rate": rate,
            "basis": basis_amount,
            "commission": (basis_amount * rate / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)})
    totals = {k: sum((r[k] for r in rows), ZERO) for k in ("net", "profit", "received", "dpp", "basis", "commission")}
    return {"rows": rows, "totals": totals, "basis": basis, "bases": BASES, "start": start, "end": end}
