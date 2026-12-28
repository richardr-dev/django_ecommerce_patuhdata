"""Beranda: how much was sold, how much money there is, and what to do first. Reads only; the view renders it.

Sales are the Omzet of Analisis (`channels/size_analysis._lines`: issued invoice lines by the day of the sale, before
PPN), never orders by the day they were typed in: an order file of last week imported today is not today's sale."""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Sum
from django.urls import reverse
from django.utils import timezone

ZERO = Decimal(0)
SHOWN = 6                                          # rows of Perlu tindakan before "lainnya"
URGENCY = {"danger": 0, "bad": 0, "warn": 1}


def sales(store, today):
    """Today beside yesterday, and this month beside the same days of last month."""
    from apps.channels.size_analysis import _lines
    first = today.replace(day=1)
    before_end = first - timedelta(days=1)
    before = before_end.replace(day=1)
    same_day = min(before + timedelta(days=today.day - 1), before_end)
    days = {day: (amount or ZERO, count) for day, amount, count in _lines(store, before, today, {}).order_by()
        .values_list("invoice__issued_on").annotate(Sum("line_total"), Count("invoice", distinct=True))}

    def span(start, end):
        inside = [v for day, v in days.items() if start <= day <= end]
        return {"amount": sum((v[0] for v in inside), ZERO), "count": sum(v[1] for v in inside)}
    month, earlier = span(first, today), span(before, same_day)
    change = (month["amount"] - earlier["amount"]) * 100 / earlier["amount"] if earlier["amount"] else None
    return {"today": span(today, today), "yesterday": span(today - timedelta(days=1), today - timedelta(days=1)),
        "month": month, "earlier": earlier, "change": change, "earlier_from": before, "earlier_to": same_day}


def money(store, today):
    """Where the company's money stands, read from the ledger, with the part that needs attention."""
    from apps.accounting import bank, reports
    from apps.accounting.payables import aging as payables_aging
    from apps.accounting.payables import due_soon
    from apps.tax.receivables import aging as receivables_aging
    totals = reports.profit_and_loss(store, today.replace(day=1), today)["totals"]
    owed = receivables_aging(store, today)[1]
    return {"cash": sum(bank.balances(store).values(), ZERO), "ar": owed["total"],
        "ar_late": owed["total"] - owed["current"], "ap": payables_aging(store, today)[1]["total"],
        "ap_soon": sum((bill.amount_due for bill in due_soon(store, today)), ZERO),
        "net": totals["net"]["amount"], "revenue": totals["revenue"]["amount"]}


def shop_actions(store, queue, *, low_stock=0):
    """The rows of Perlu tindakan that come from orders and connections; the books add theirs (`accounting.todo`)."""
    from apps.integrations.models import OutboxEvent
    from apps.tax.services import NOT_INVOICED

    from .engagement import engagement_summary
    from .models import Order, PaymentTransaction
    now = timezone.now()
    orders, connections = reverse("merchant-orders"), reverse("merchant-integrations")
    payments = PaymentTransaction.objects.filter(order__store=store)
    events = OutboxEvent.objects.filter(store=store)
    waiting = events.filter(status__in={"pending", "processing"})
    cart = engagement_summary(store)
    cart_text = "keranjang tertinggal"
    if cart["abandoned_value"]:
        from apps.shops.currency import angka
        cart_text += f" senilai {angka(cart['abandoned_value'])}"
    rows = [
        (queue.filter(status="pending", payment_provider="bank_transfer").count(), "transfer bank menunggu dicek",
            orders + "?status=pending", "Konfirmasi →", "cash", "warn"),
        (queue.filter(status__in=("paid", "confirmed", "allocated", "picking", "packed", "shipped")).count(),
            "pesanan perlu diproses & dikirim", orders, "Proses →", "box", "warn"),
        (Order.objects.filter(store=store, invoice__isnull=True).exclude(order_type="opening").exclude(
            status__in=(*NOT_INVOICED, "pending")).count(), "pesanan belum dibuatkan invoice, jadi belum masuk penjualan",
            reverse("merchant-sales-invoices") + "?inv=none", "Terbitkan →", "file", "warn"),
        (low_stock, "produk stoknya tinggal sedikit", reverse("merchant-stock"), "Tambah stok →", "trend-down", ""),
        (cart["abandoned_count"], cart_text, reverse("merchant-engagement"), "Lihat →", "cart", ""),
        (payments.filter(status="failed", updated_at__gte=now - timedelta(days=7)).count(),
            "pembayaran online gagal dalam 7 hari terakhir", connections, "Periksa →", "alert", "bad"),
        (payments.filter(reconciled=False).exclude(status__in=("pending", "failed")).count(),
            "pembayaran online belum cocok dengan catatan penyedianya", connections, "Periksa →", "alert", "bad"),
        (store.orders.filter(status="packed", tracking_number="", created_at__lt=now - timedelta(hours=24)).count(),
            "pesanan sudah dikemas lebih dari 24 jam tanpa nomor resi", orders + "?status=packed", "Isi resi →", "box", "bad"),
        (events.filter(status="failed").count(), "pemberitahuan atau pengiriman data gagal", connections, "Periksa →",
            "alert", "bad"),
        (waiting.filter(created_at__lt=now - timedelta(minutes=5)).count(), "proses otomatis menunggu lebih dari 5 menit",
            connections, "Periksa →", "clock", ""),
    ]
    return [{"count": count, "label": label, "url": url, "action": action, "icon": icon, "tone": tone}
        for count, label, url, action, icon, tone in rows if count]


def by_urgency(rows):
    """Late or wrong first, then what is about to be, then the rest; ``(first rows, the others)``."""
    rows = sorted(rows, key=lambda row: URGENCY.get(row["tone"], 2))
    return (rows, []) if len(rows) <= SHOWN + 1 else (rows[:SHOWN], rows[SHOWN:])


def latest_sales(store, limit=6):
    from apps.tax.models import Invoice
    return Invoice.objects.filter(store=store).exclude(status__in=[Invoice.STATUS_VOID, Invoice.STATUS_DRAFT]).exclude(
        order__order_type="opening").select_related("order").order_by("-issued_on", "-created_at")[:limit]


def to_order(store, today):
    """What is sold out or will be before new goods arrive: the figures of Prakiraan & restock."""
    from apps.channels import insights
    report = insights.restock(store, {}, today)
    urgent = [row for row in report["rows"] if row["state"] in ("habis", "segera")]
    return {"rows": urgent[:SHOWN], "count": len(urgent), "gone": sum(row["state"] == "habis" for row in urgent),
        "tracked": report["all"], "lead": report["lead"], "base": report["base"]}
