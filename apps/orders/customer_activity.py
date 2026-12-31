"""What a customer bought and on which documents, for the Pelanggan page: every product with the invoices it was sold on,
and the quotes, orders, payments and returns beside them. Reads only; the page links each to its own detail page."""
from collections import namedtuple

from django.db.models import Count, Max, Sum
from django.urls import reverse

from .models import OrderItem

SHOWN = 20      # invoices listed per product, and other documents on the card
Document = namedtuple("Document", "date kind number total status url")


def purchased(orders):
    """One row per product and SKU in ``orders``, most units first, with its newest ``SHOWN`` sales in ``sales`` (the
    order lines, their order and invoice loaded) and the number left out in ``more``."""
    keys = ("product_id", "variant_id", "name", "sku")
    items = OrderItem.objects.filter(order__in=orders)
    rows = list(items.values(*keys).annotate(units=Sum("quantity"), orders=Count("order", distinct=True),
        revenue=Sum("line_total"), last=Max("order__created_at")).order_by("-units", "-revenue"))
    found = {tuple(row[key] for key in keys): row for row in rows}
    for row in rows:
        row["sales"], row["more"] = [], 0
    for item in items.select_related("order__invoice").order_by("-order__created_at", "-pk"):
        row = found[tuple(getattr(item, key) for key in keys)]
        if len(row["sales"]) < SHOWN:
            row["sales"].append(item)
        else:
            row["more"] += 1
    return rows


def documents(store, customer, orders):
    """The customer's newest other documents, newest first: quotes, sales orders, payments received and returns."""
    from apps.tax.models import CreditNote, CustomerReceipt, InvoicePayment, Quote, SalesOrder

    found = []

    def add(kind, rows, date, url, total="total"):
        for row in rows:
            status = row.get_status_display() if hasattr(row, "get_status_display") else (
                "Dibatalkan" if getattr(row, "voided", False) else row.get_method_display())
            found.append(Document(getattr(row, date), kind, row.number, getattr(row, total), status,
                reverse(url, args=[row.pk])))

    add("Penawaran", Quote.objects.filter(store=store, customer=customer).order_by("-issued_on", "-pk")[:SHOWN],
        "issued_on", "merchant-quote-detail")
    add("Pesanan penjualan", SalesOrder.objects.filter(store=store, customer=customer).order_by(
        "-issued_on", "-pk")[:SHOWN], "issued_on", "merchant-sales-order-detail")
    add("Penerimaan pembayaran", CustomerReceipt.objects.filter(store=store, customer=customer).order_by(
        "-date", "-pk")[:SHOWN], "date", "merchant-receipt-detail", "amount")
    add("Nota kredit", CreditNote.objects.filter(store=store, invoice__order__in=orders).order_by(
        "-issued_on", "-pk")[:SHOWN], "issued_on", "merchant-credit-note-detail")
    # A payment recorded on the invoice itself has no receipt of its own: it opens its invoice.
    for payment in InvoicePayment.objects.filter(invoice__store=store, invoice__order__in=orders,
            receipt__isnull=True).select_related("invoice").order_by("-paid_on", "-pk")[:SHOWN]:
        found.append(Document(payment.paid_on, "Pembayaran", payment.invoice.number, payment.amount,
            payment.get_method_display(), reverse("merchant-invoice-detail", args=[payment.invoice_id])))
    return sorted(found, key=lambda row: row.date, reverse=True)[:SHOWN]
