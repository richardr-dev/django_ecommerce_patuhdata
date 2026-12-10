"""Komisi penjual in the books: booked per month and salesperson, then paid.

Penjual & komisi computes a commission (``salespeople.commission``: rate x net sales, or x the DPP of money received);
this module puts a finished month of it on the books so the expense lands in the month it was earned:

* **Book** (``book_month``): for every salesperson with a commission above zero in that month, one ``SalesCommission``
  booked on the month's last day as ``("sales_commission", id)``: Dr 6220 Komisi penjualan, Cr 2175 Utang komisi
  penjualan. Only a month that has ended; one live commission per salesperson and month; every month of a company on
  the same basis (switching faktur ↔ lunas would count a sale twice or never). The date was chosen by a person, so
  the posting is strict (refused in a closed period).
* **Pay** (``pay``): from a money account on a chosen date, ``("sales_commission_pay", id)``: Dr 2175 the whole
  commission, Cr the account what is paid out, Cr 2150 Utang PPh the PPh 21 held back (optional: PPh 21 bukan pegawai
  by the PMK 168/2023 rule, or a typed rate), recorded as a ``Withholding`` so it is deposited through Setor PPh and
  appears on e-Bupot. Above the company's ``commission_pay`` approval threshold it waits for a second person.
* **Void**: a payment is voided first (refused when matched in bank reconciliation or its PPh was deposited), then the
  booking (reversed; the month can be booked again).

A salesperson who is an employee earns taxable wages: their PPh 21 belongs in Penggajian (TER), so paying them here
holds nothing back unless chosen, and the page says so. ``controls.commission_tie`` checks 2175 against the open
commissions."""
import calendar
import datetime
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from apps.accounting import approvals
from apps.accounting.ledger import (
    COMMISSION_EXPENSE,
    COMMISSION_PAYABLE,
    WITHHELD,
    LedgerError,
    post_entry,
    register_backlog,
    reverse_source,
    unposted,
)
from apps.shops.audit import log as audit_log

from . import salespeople
from .models import SalesCommission, Salesperson

ZERO = Decimal(0)
MONTHS = ["Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli", "Agustus", "September", "Oktober",
    "November", "Desember"]
PPH_CHOICES = {"": "Tanpa potongan PPh", "pph21_bukan_pegawai": "PPh 21 bukan pegawai (50% bruto, tarif Pasal 17)"}


class CommissionError(ValueError):
    pass


def month_label(month):
    return f"{MONTHS[month.month - 1]} {month.year}"


def month_end(month):
    return month.replace(day=calendar.monthrange(month.year, month.month)[1])


def live(store):
    return SalesCommission.objects.filter(store=store, voided_at__isnull=True)


def basis_in_use(store):
    """The basis the company's booked commissions use, or None before the first one."""
    return live(store).values_list("basis", flat=True).first()


def preview(store, month, basis):
    """``[(salesperson, row)]`` the month would book: salespeople with a commission above zero and none booked yet."""
    month = month.replace(day=1)
    report = salespeople.commission(store, month, month_end(month), basis=basis)
    booked = set(live(store).filter(month=month).values_list("salesperson_id", flat=True))
    return [(row["person"], row) for row in report["rows"]
        if row["person"] is not None and row["commission"] > 0 and row["person"].pk not in booked]


def post_commission(commission, *, strict=False, actor=None):
    return post_entry(commission.store, date=commission.booked_on, strict=strict, actor=actor,
        source=("sales_commission", commission.pk),
        memo=f"Komisi {commission.salesperson.name} · {month_label(commission.month)}",
        amounts={COMMISSION_EXPENSE: commission.amount, COMMISSION_PAYABLE: -commission.amount})


@transaction.atomic
def book_month(store, month, *, basis, actor=None, today=None):
    """Book the month's commission for every salesperson who earned one. Returns the commissions made (all or none)."""
    today = today or timezone.localdate()
    month = month.replace(day=1)
    if basis not in salespeople.BASES:
        raise CommissionError("Pilih dasar komisi: dari penjualan (faktur) atau dari pembayaran diterima (lunas).")
    if month_end(month) >= today:
        raise CommissionError(f"{month_label(month)} belum selesai. Komisi dibukukan setelah bulannya berakhir.")
    used = basis_in_use(store)
    if used and used != basis:
        raise CommissionError(f"Komisi yang sudah dibukukan memakai dasar “{salespeople.BASES[used]}”. Pakai dasar "
            "yang sama, agar tidak ada penjualan yang dihitung dua kali atau terlewat.")
    Salesperson.objects.select_for_update().filter(store=store).exists()   # one booking run at a time per company
    rows = preview(store, month, basis)
    if not rows:
        raise CommissionError(f"Tidak ada komisi {month_label(month)} yang perlu dibukukan.")
    made = []
    for person, row in rows:
        commission = SalesCommission.objects.create(store=store, salesperson=person, month=month, basis=basis,
            base_amount=row["basis"], rate=row["rate"], amount=row["commission"], booked_on=month_end(month),
            created_by=actor)
        try:
            post_commission(commission, strict=True, actor=actor)
        except LedgerError as error:
            raise CommissionError(str(error)) from error
        audit_log(store, actor, "commission.booked", commission, salesperson=person.name,
            month=f"{month:%Y-%m}", amount=commission.amount, basis=basis)
        made.append(commission)
    return made


def _locked(commission_id):
    return SalesCommission.objects.select_for_update(of=("self",)).select_related(
        "store", "salesperson", "paid_from__account").get(pk=commission_id)


@transaction.atomic
def void(commission, *, reason, actor=None):
    """Take a booked commission off the books (it can then be booked again). Refused once paid."""
    commission = _locked(commission.pk)
    if commission.voided_at:
        return commission
    if not (reason or "").strip():
        raise CommissionError("Tulis alasan pembatalan komisi.")
    if commission.paid_on or commission.payment_pending:
        raise CommissionError("Komisi ini sudah dibayar atau menunggu persetujuan pembayaran. Batalkan "
            "pembayarannya dulu.")
    try:
        reverse_source(commission.store, "sales_commission", commission.pk, strict=True, actor=actor,
            memo=f"Pembatalan komisi {commission.salesperson.name} · {month_label(commission.month)}")
    except LedgerError as error:
        raise CommissionError(str(error)) from error
    commission.voided_at, commission.voided_by, commission.void_reason = timezone.now(), actor, reason.strip()[:200]
    commission.save(update_fields=["voided_at", "voided_by", "void_reason"])
    audit_log(commission.store, actor, "commission.voided", commission, reason=commission.void_reason)
    return commission


def _withholding(commission, pph_kind, pph_rate):
    """``(kind, rate, amount)`` of the PPh 21 held back from this commission, or ``("", None, 0)``."""
    from apps.accounting import withholding
    if not pph_kind:
        return "", None, ZERO
    if pph_kind not in PPH_CHOICES:
        raise CommissionError("Jenis potongan PPh tidak dikenal.")
    base = commission.amount.quantize(Decimal(1), rounding=ROUND_HALF_UP)
    try:
        rate, amount = withholding.compute(pph_kind, base, pph_rate or None)
    except withholding.WithholdingError as error:
        raise CommissionError(str(error)) from error
    if amount >= commission.amount:
        raise CommissionError("Potongan PPh tidak boleh sebesar atau melebihi komisinya.")
    return pph_kind, rate, amount


def post_payment(commission, *, strict=False, actor=None):
    paid = commission.amount - commission.withheld
    amounts = {COMMISSION_PAYABLE: commission.amount}
    account = commission.paid_from.account.code
    amounts[account] = amounts.get(account, ZERO) - paid
    if commission.withheld:
        amounts[WITHHELD] = -commission.withheld
    return post_entry(commission.store, date=commission.paid_on, strict=strict, actor=actor,
        source=("sales_commission_pay", commission.pk),
        memo=f"Bayar komisi {commission.salesperson.name} · {month_label(commission.month)}", amounts=amounts)


@transaction.atomic
def pay(commission, *, paid_on, bank_account, pph_kind="", pph_rate=None, actor=None, approved=False):
    """Pay a booked commission from ``bank_account``. Returns ``(commission, approval request or None)``."""
    commission = _locked(commission.pk)
    store = commission.store
    if commission.voided_at:
        raise CommissionError("Komisi ini sudah dibatalkan.")
    if commission.paid_on or (commission.payment_pending and not approved):
        raise CommissionError("Komisi ini sudah dibayar atau menunggu persetujuan pembayaran.")
    if bank_account is None or bank_account.store_id != store.pk:
        raise CommissionError("Pilih rekening atau kas pembayarnya.")
    if paid_on is None:
        raise CommissionError("Isi tanggal pembayaran.")
    if paid_on < commission.booked_on:
        raise CommissionError(f"Tanggal bayar tidak boleh sebelum komisi dibukukan ({commission.booked_on:%d/%m/%Y}).")
    if paid_on > timezone.localdate():
        raise CommissionError("Tanggal bayar tidak boleh di masa depan.")
    kind, rate, withheld = _withholding(commission, pph_kind, pph_rate)
    if not approved and approvals.required(store, "commission_pay", commission.amount, actor):
        commission.payment_pending = True
        commission.save(update_fields=["payment_pending"])
        request = approvals.submit(store, "commission_pay", commission.amount,
            f"Bayar komisi {commission.salesperson.name} · {month_label(commission.month)}",
            {"commission_id": commission.pk, "paid_on": paid_on.isoformat(), "bank_account_id": bank_account.pk,
                "pph_kind": kind, "pph_rate": str(rate) if pph_rate else ""}, actor, subject=commission)
        return commission, request
    commission.paid_on, commission.paid_from, commission.withheld = paid_on, bank_account, withheld
    commission.paid_by, commission.payment_pending = actor, False
    commission.save(update_fields=["paid_on", "paid_from", "withheld", "paid_by", "payment_pending"])
    try:
        post_payment(commission, strict=True, actor=actor)
    except LedgerError as error:
        raise CommissionError(str(error)) from error
    if withheld:
        from apps.accounting import withholding
        person = commission.salesperson
        withholding.record(store, kind=kind, date=paid_on, base=commission.amount, rate=rate,
            payee_name=person.name, source_type="sales_commission", source_id=commission.pk, actor=actor,
            amount=withheld)
    audit_log(store, actor, "commission.paid", commission, amount=commission.amount, withheld=withheld,
        account=bank_account.name, approved=approved)
    return commission, None


@transaction.atomic
def void_payment(commission, *, reason, actor=None):
    """Undo a payment recorded by mistake: its entry is reversed and the commission is owed again."""
    from apps.accounting.models import BankStatementLine, Withholding
    commission = _locked(commission.pk)
    if not commission.paid_on:
        raise CommissionError("Komisi ini belum dibayar.")
    if not (reason or "").strip():
        raise CommissionError("Tulis alasan pembatalan pembayaran.")
    if BankStatementLine.objects.filter(matched_line__entry__source_type="sales_commission_pay",
            matched_line__entry__source_id=str(commission.pk), matched_line__entry__superseded=False).exists():
        raise CommissionError("Pembayaran ini sudah dicocokkan dengan mutasi bank. Batalkan pencocokannya dulu di "
            "Rekonsiliasi bank.")
    held = Withholding.objects.filter(store=commission.store, source_type="sales_commission",
        source_id=str(commission.pk))
    if held.filter(deposit__isnull=False).exists():
        raise CommissionError("PPh 21 atas komisi ini sudah disetor; pembayarannya tidak bisa dibatalkan.")
    try:
        reverse_source(commission.store, "sales_commission_pay", commission.pk, strict=True, actor=actor,
            memo=f"Pembatalan bayar komisi {commission.salesperson.name} · {month_label(commission.month)}")
    except LedgerError as error:
        raise CommissionError(str(error)) from error
    held.delete()   # an undeposited bukti potong of a payment that no longer stands
    audit_log(commission.store, actor, "commission.payment_voided", commission, reason=reason.strip()[:200],
        amount=commission.amount)
    commission.paid_on, commission.paid_from, commission.withheld, commission.paid_by = None, None, ZERO, None
    commission.save(update_fields=["paid_on", "paid_from", "withheld", "paid_by"])
    return commission


def open_amount(store, on=None):
    """What the books should hold in 2175 on ``on``: commissions booked by then and not paid by then."""
    rows = live(store)
    if on is not None:
        rows = rows.filter(booked_on__lte=on)
    total = ZERO
    for commission in rows.only("amount", "paid_on"):
        if commission.paid_on is None or (on is not None and commission.paid_on > on):
            total += commission.amount
    return total


def parse_month(text):
    """"2026-11" → 1 Nov 2026, else None."""
    try:
        year, month = (int(part) for part in (text or "").split("-")[:2])
        return datetime.date(year, month, 1)
    except (TypeError, ValueError):
        return None


@register_backlog
def post_unposted_commissions():
    posted = 0
    for commission in unposted(SalesCommission.objects.filter(voided_at__isnull=True), "sales_commission"):
        posted += bool(post_commission(commission))
    for commission in unposted(SalesCommission.objects.filter(voided_at__isnull=True, paid_on__isnull=False),
            "sales_commission_pay"):
        posted += bool(post_payment(commission))
    return posted
