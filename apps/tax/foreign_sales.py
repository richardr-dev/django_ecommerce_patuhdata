"""Foreign-currency sales invoices: an invoice in USD, SGD, EUR… for companies that export or bill abroad.

The twin of ``accounting/fx.py`` (foreign bills). The books stay in the book currency (Rupiah today):

* **On the invoice date** each price, the discount and ongkir typed in the foreign currency are converted at the
  invoice's ``fx_rate`` and stored in the book currency (``InvoiceItem.unit_price``, ``Invoice.subtotal`` / ``tax`` /
  ``total``), so aging, PPN, HPP, reports and every check read them unchanged. ``InvoiceItem.foreign_unit_price`` and
  ``Invoice.foreign_total`` keep what the buyer is asked. PPN is computed in the book currency on the converted DPP
  (the Kurs Pajak / KMK rate is the one to type for a taxed domestic sale). An export (``is_export``) is PPN 0%.
* **Receiving** (``services.record_payment(foreign_amount=, fx_rate=)``): ``foreign_amount × fx_rate`` reaches the
  bank; the part of the invoice it settles is the same share of the invoice at its own rate (the last payment clears
  exactly what is left). The difference is realised selisih kurs in the payment's own entry: a gain credits **7300
  Laba selisih kurs**, a loss debits **8300 Rugi selisih kurs**.
* **Month end** (``fx.revalue``): open foreign invoices are restated at the closing rate with the bills
  (``("fx_revalue", id)``, reversed the next day), so Piutang usaha on that date is at the closing rate.

Worked example (``tests/test_foreign_sales.py``): an export invoice of USD 1.000 at 15.500 = Rp15.500.000 (PPN 0%).
USD 400 received at 16.000: the bank gets Rp6.400.000, Piutang falls Rp6.200.000, laba kurs Rp200.000. Month end, USD
600 open at 15.800: Rp9.480.000 vs Rp9.300.000 carried → laba kurs belum terealisasi Rp180.000, reversed the next day.
The rest, USD 600 at 15.000: bank Rp9.000.000, the last Rp9.300.000 cleared, rugi kurs Rp300.000.

Refused on a foreign invoice: PPh withheld on a payment, the multi-invoice receipt (receive on the invoice page),
"harga sudah termasuk PPN", and changing the amounts on edit (void and issue again). Not built: foreign-currency bank
accounts (money arrives in a book-currency account at the day's rate) and fetching rates.
"""
from decimal import ROUND_HALF_UP, Decimal

from apps.accounting.fx import CURRENCIES, FxError, check_currency, foreign, parse_rate, to_book  # noqa: F401
from apps.shops.currency import angka

ZERO = Decimal(0)
CENT = Decimal("0.01")


def is_foreign(invoice):
    return bool(invoice.currency) and bool(invoice.fx_rate)


def convert(lines, discount, shipping, rate):
    """Lines, discount and ongkir typed in the foreign currency → ``(lines, discount, shipping)`` in the book
    currency, each line keeping ``foreign_unit_price``."""
    rate = Decimal(rate)
    out = []
    for line in lines:
        typed = Decimal(line["unit_price"])
        out.append({**line, "foreign_unit_price": typed, "unit_price": to_book(typed, rate),
            "discount": to_book(line.get("discount") or 0, rate)})
    return out, to_book(discount or 0, rate), to_book(shipping or 0, rate)


def foreign_total(total, rate):
    """What the buyer is asked in the foreign currency: the book total at the invoice's rate, to the cent."""
    return (Decimal(total) / Decimal(rate)).quantize(CENT, rounding=ROUND_HALF_UP)


def foreign_amount(invoice, amount):
    """A book-currency amount of this invoice in its currency (for display)."""
    if not is_foreign(invoice) or not invoice.total:
        return None
    return (Decimal(amount) * invoice.foreign_total / invoice.total).quantize(CENT, rounding=ROUND_HALF_UP)


def foreign_open(invoice):
    """What is still owed in the invoice's currency."""
    if not invoice.foreign_total or not invoice.total:
        return ZERO
    return (invoice.foreign_total * invoice.amount_due / invoice.total).quantize(CENT, rounding=ROUND_HALF_UP)


def settle(invoice, amount_in, rate):
    """``(book amount the payment settles, money into the bank, difference)`` for ``amount_in`` of the invoice's
    currency received at ``rate``. A difference above zero is a gain."""
    amount_in = Decimal(amount_in)
    if amount_in <= 0:
        raise FxError("Jumlah yang diterima harus lebih dari nol.")
    left = foreign_open(invoice)
    if amount_in > left + Decimal("0.005"):
        raise FxError(f"Pembayaran melebihi sisa tagihan ({invoice.currency} {angka(left, 2)}).")
    if amount_in >= left:
        carrying = invoice.amount_due                   # the last payment clears exactly what is left
    else:
        carrying = to_book(amount_in * invoice.total / invoice.foreign_total, 1)
    cash = to_book(amount_in, rate)
    return carrying, cash, cash - carrying


def open_invoices(store, on=None):
    from .models import Invoice
    rows = (Invoice.objects.filter(store=store, status__in=("issued", "partial", "overdue"))
        .exclude(currency="").exclude(fx_rate=None).select_related("order"))
    if on:
        rows = rows.filter(issued_on__lte=on)
    return [inv for inv in rows.prefetch_related("payments", "credit_notes") if inv.amount_due > 0]


def exposure(store):
    """Open foreign receivables per currency: ``{currency: {"foreign": x, "book": y, "invoices": n}}``."""
    out = {}
    for invoice in open_invoices(store):
        row = out.setdefault(invoice.currency, {"foreign": ZERO, "book": ZERO, "invoices": 0})
        row["foreign"] += foreign_open(invoice)
        row["book"] += invoice.amount_due
        row["invoices"] += 1
    return out
