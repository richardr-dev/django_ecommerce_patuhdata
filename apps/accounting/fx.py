"""Foreign-currency purchases: a supplier bill in USD, CNY, SGD… for companies that import.

The books stay in one currency (the book currency, Rupiah today). A foreign bill keeps both:

* **On the bill date** each line and the PPN are converted at the bill's ``rate`` and stored in the book currency
  (``Bill.subtotal`` / ``tax`` / ``total``, ``BillItem.unit_price``), so aging, stock cost, reports and every check
  read them unchanged. ``Bill.foreign_total`` and ``BillItem.foreign_unit_price`` keep what the supplier asked.
* **Paying** (``payables.pay_bill(foreign_amount=, rate=)``): ``foreign_amount × rate`` leaves the bank; the part of
  the bill it settles is the same share of the bill at its own rate (the last payment clears exactly what is left).
  The difference is realised selisih kurs: a loss debits **8300 Rugi selisih kurs**, a gain credits **7300 Laba
  selisih kurs**, in the payment's own entry.
* **Month end** (``revalue``): open foreign bills are restated at the closing rate (unrealised selisih kurs,
  ``("fx_revalue", id)``) and the entry is reversed the next day (``("fx_revalue_reversal", id)``), so the balance
  sheet on that date shows the debt at the closing rate while the bill itself never changes.

Worked example (``tests/test_fx.py``): a USD 1.000 bill at 15.500 = Rp15.500.000. Paid USD 400 at 16.000: the bank
pays Rp6.400.000, the bill falls by Rp6.200.000, rugi kurs Rp200.000. At month end USD 600 open at 15.800:
Rp9.480.000 vs Rp9.300.000 carried → rugi kurs belum terealisasi Rp180.000, reversed the next day. The rest paid
USD 600 at 15.000: bank Rp9.000.000, the bill's last Rp9.300.000 cleared, laba kurs Rp300.000.

PPh 26 may be held back when paying (``pay_bill(withholding=("pph26", rate))``): on the part before PPN at the
day's rate; the bank pays the rest. Foreign sales invoices are ``tax/foreign_sales.py`` and are revalued here with the bills. Not built: foreign-currency
bank accounts, debit
notes on a foreign bill, gross-up (the company bearing the PPh 26), and fetching the rate (type the bank's rate or the Kurs Pajak KMK).
"""
import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.db import transaction

from apps.shops.audit import log as audit_log
from apps.shops.currency import angka

from .ledger import FX_GAIN, FX_LOSS, PAYABLE, RECEIVABLE, WITHHELD, LedgerError, money, post_entry
from .models import Bill, FxRevaluation

ZERO = Decimal(0)
CURRENCIES = {"USD": "Dolar Amerika (USD)", "CNY": "Yuan Tiongkok (CNY)", "SGD": "Dolar Singapura (SGD)",
    "EUR": "Euro (EUR)", "JPY": "Yen Jepang (JPY)", "MYR": "Ringgit Malaysia (MYR)", "HKD": "Dolar Hong Kong (HKD)",
    "AUD": "Dolar Australia (AUD)", "THB": "Baht Thailand (THB)", "KRW": "Won Korea (KRW)",
    "TWD": "Dolar Taiwan (TWD)", "GBP": "Pound Inggris (GBP)"}
OPEN = (Bill.STATUS_OPEN, Bill.STATUS_PARTIAL, Bill.STATUS_OVERDUE)


class FxError(ValueError):
    pass


def foreign(store, currency):
    """True when ``currency`` is a foreign one for this company's books."""
    from apps.shops.currency import for_store
    return bool(currency) and currency != for_store(store).code


def check_currency(currency):
    if currency not in CURRENCIES:
        raise FxError(f"Mata uang {currency} belum didukung.")


def parse_rate(text):
    """A typed rate: "15.500", "15500", "15.500,25", "15500.25" → Decimal. Refuses zero or below."""
    raw = str(text or "").strip().replace(" ", "")
    if not raw:
        raise FxError("Isi kurs.")
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    elif raw.count(".") > 1 or (raw.count(".") == 1 and len(raw.split(".")[1]) == 3):
        raw = raw.replace(".", "")
    try:
        rate = Decimal(raw)
    except InvalidOperation as error:
        raise FxError(f"Kurs “{text}” tidak terbaca.") from error
    if rate <= 0:
        raise FxError("Kurs harus lebih dari nol.")
    return rate


def to_book(amount, rate):
    return money(Decimal(amount) * Decimal(rate))


def foreign_open(bill):
    """What is still owed in the bill's currency."""
    if not bill.foreign_total or not bill.total:
        return ZERO
    return (bill.foreign_total * bill.amount_due / bill.total).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def settle(bill, foreign_amount, rate):
    """``(book amount the payment settles, money out of the bank, difference)`` for paying ``foreign_amount`` at
    ``rate`` on ``bill``. A difference above zero is a loss."""
    foreign_amount = Decimal(foreign_amount)
    if foreign_amount <= 0:
        raise FxError("Jumlah pembayaran harus lebih dari nol.")
    left = foreign_open(bill)
    if foreign_amount > left + Decimal("0.005"):
        raise FxError(f"Pembayaran melebihi sisa tagihan ({bill.currency} {angka(left, 2)}).")
    if foreign_amount >= left:
        carrying = bill.amount_due                         # the last payment clears exactly what is left
    else:
        carrying = money(foreign_amount * bill.total / bill.foreign_total)
    cash = to_book(foreign_amount, rate)
    return carrying, cash, cash - carrying


def payment_amounts(payment, bank_code):
    """The payment entry of a foreign bill: bank out at the day's rate, the bill cleared at its own, the rest kurs."""
    difference = payment.fx_difference
    # PPh 26 held back stays with us as Utang PPh; the bank pays the supplier the rest.
    amounts = {PAYABLE: payment.amount, bank_code: -(payment.amount + difference - payment.withheld),
        WITHHELD: -payment.withheld}
    if difference:
        amounts[FX_LOSS if difference > 0 else FX_GAIN] = difference
    return amounts


def open_bills(store, on=None):
    rows = Bill.objects.filter(store=store, status__in=OPEN).exclude(currency="").select_related("supplier")
    if on:
        rows = rows.filter(bill_date__lte=on)
    return [bill for bill in rows.prefetch_related("payments", "debit_notes") if bill.amount_due > 0]


def exposure(store):
    """Open foreign debt per currency: ``{currency: {"foreign": x, "book": y, "bills": n}}``."""
    out = {}
    for bill in open_bills(store):
        row = out.setdefault(bill.currency, {"foreign": ZERO, "book": ZERO, "bills": 0})
        row["foreign"] += foreign_open(bill)
        row["book"] += bill.amount_due
        row["bills"] += 1
    return out


@transaction.atomic
def revalue(store, date, rates, *, actor=None):
    """Restate open foreign bills and sales invoices at ``rates`` ``{currency: rate}`` on ``date`` and reverse it the
    next day. Returns the revaluations made (a document already revalued on that date is skipped)."""
    from apps.tax import foreign_sales
    made = []
    for invoice in foreign_sales.open_invoices(store, on=date):
        rate = rates.get(invoice.currency)
        if not rate or FxRevaluation.objects.filter(invoice=invoice, date=date).exists():
            continue
        left = foreign_sales.foreign_open(invoice)
        amount = to_book(left, rate) - invoice.amount_due     # receivable up = gain
        if not amount:
            continue
        row = FxRevaluation.objects.create(store=store, invoice=invoice, date=date, currency=invoice.currency,
            rate=rate, foreign_open=left, amount=amount, created_by=actor)
        kurs = FX_GAIN if amount > 0 else FX_LOSS
        memo = (f"Selisih kurs belum terealisasi piutang {invoice.buyer_name} {invoice.number} "
            f"({invoice.currency} {angka(rate, 2)})")
        try:
            post_entry(store, date=date, strict=True, actor=actor, source=("fx_revalue", row.pk), memo=memo,
                amounts={RECEIVABLE: amount, kurs: -amount})
            post_entry(store, date=date + datetime.timedelta(days=1), actor=actor,
                source=("fx_revalue_reversal", row.pk), memo=f"Balik: {memo}",
                amounts={RECEIVABLE: -amount, kurs: amount})
        except LedgerError as error:
            raise FxError(str(error)) from error
        made.append(row)
    for bill in open_bills(store, on=date):
        rate = rates.get(bill.currency)
        if not rate or FxRevaluation.objects.filter(bill=bill, date=date).exists():
            continue
        left = foreign_open(bill)
        amount = to_book(left, rate) - bill.amount_due
        if not amount:
            continue
        row = FxRevaluation.objects.create(store=store, bill=bill, date=date, currency=bill.currency, rate=rate,
            foreign_open=left, amount=amount, created_by=actor)
        kurs = FX_LOSS if amount > 0 else FX_GAIN
        memo = f"Selisih kurs belum terealisasi {bill.supplier.name} {bill.number} ({bill.currency} {angka(rate, 2)})"
        try:
            post_entry(store, date=date, strict=True, actor=actor, source=("fx_revalue", row.pk), memo=memo,
                amounts={kurs: amount, PAYABLE: -amount})
            post_entry(store, date=date + datetime.timedelta(days=1), actor=actor,
                source=("fx_revalue_reversal", row.pk), memo=f"Balik: {memo}", amounts={kurs: -amount, PAYABLE: amount})
        except LedgerError as error:
            raise FxError(str(error)) from error
        made.append(row)
    if made:
        audit_log(store, actor, "fx.revalued", made[0], date=date.isoformat(), count=len(made),
            rates={k: str(v) for k, v in rates.items()})
    return made
