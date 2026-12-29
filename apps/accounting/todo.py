"""What the books are waiting for: the finance rows of Beranda's "Perlu tindakan" list. Each row
is ``{"label", "count", "url", "action", "icon", "tone"}``; nothing is shown when the count is 0."""
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils.formats import date_format

from .models import BankStatementLine, FixedAsset

CLOSE_FROM = 5      # day of the month from which an open last month is mentioned


def depreciation_due(store, today):
    """Depreciation up to the end of last month that is not booked yet."""
    from . import assets
    last_month_end = today.replace(day=1) - timedelta(days=1)
    due = Decimal(0)
    for asset in FixedAsset.objects.filter(store=store, status=FixedAsset.ACTIVE,
            acquired_on__lte=last_month_end):
        due += assets.due(asset, last_month_end)
    return due


def todo_items(store, today, user=None):
    from apps.channels.models import UnmappedSku
    from apps.tax.models import Invoice, RecurringInvoice

    from .payables import due_soon
    items = []

    def add(count, label, url, action, icon, tone=""):
        if count:
            items.append({"count": count, "label": label, "url": url, "action": action,
                "icon": icon, "tone": tone})

    from django.utils import timezone

    from apps.pos.models import PosShift
    stale = sum(1 for shift in PosShift.objects.filter(register__store=store, status=PosShift.OPEN)
        if timezone.localdate(shift.opened_at) < today)
    add(stale, "shift kasir belum ditutup sejak kemarin", reverse("merchant-pos"), "Hitung & tutup", "cash", "warn")
    add(PosShift.objects.filter(register__store=store, status=PosShift.CLOSED, variance_pending_approval=True).count(),
        "selisih kas shift kasir menunggu persetujuan", reverse("merchant-approvals"), "Periksa", "cash", "warn")
    from apps.tax.models import InvoicePayment
    stale_clearing = InvoicePayment.objects.filter(invoice__store=store, method__in=InvoicePayment.CLEARING_METHODS,
        paid_on__lt=today - timedelta(days=3)).count()
    add(stale_clearing, "pembayaran EDC/QRIS belum dicocokkan ke rekening", reverse("merchant-bank-accounts"),
        "Cocokkan", "cash", "warn")

    from apps.tax import tax_calendar
    duties = {}       # this month's, used again by the cash forecast below
    due = tax_calendar.attention(store, today, duties)
    late = [r for r in due if r["status"] == "overdue"]
    add(len(late), "kewajiban pajak lewat jatuh tempo", reverse("merchant-tax-calendar"), "Periksa", "alert", "danger")
    add(len(due) - len(late), "kewajiban pajak jatuh tempo dalam 7 hari", reverse("merchant-tax-calendar"), "Lihat", "clock", "warn")
    from apps.tax import compliance
    own = compliance.attention(store, today)       # the company's own calendar: licences, RUPS, leases
    missed = sum(1 for r in own if r["status"] == "overdue")
    add(missed, "kewajiban perusahaan lewat jatuh tempo", reverse("merchant-tax-calendar"), "Periksa", "alert", "danger")
    add(len(own) - missed, "kewajiban perusahaan jatuh tempo dalam 7 hari", reverse("merchant-tax-calendar"), "Lihat",
        "clock", "warn")
    from . import budgets
    from .approvals import pending_count
    add(pending_count(store, user) if user else 0, "permintaan menunggu persetujuan Anda",
        reverse("merchant-approvals"), "Periksa", "check-circle", "warn")
    budget_alerts = budgets.alerts(store, today)
    add(len(budget_alerts["over"]), "pos biaya melebihi anggaran bulan ini", reverse("merchant-budget"),
        "Periksa", "alert", "danger")
    add(len(budget_alerts["warn"]), "pos biaya hampir habis (≥ 80% anggaran)", reverse("merchant-budget"),
        "Lihat", "trend-down", "warn")
    overdue = Invoice.objects.filter(store=store, due_date__lt=today,
        status__in=[Invoice.STATUS_ISSUED, Invoice.STATUS_PARTIAL, Invoice.STATUS_OVERDUE]).count()
    add(overdue, "invoice lewat jatuh tempo", reverse("merchant-receivables"), "Tagih", "clock", "danger")
    claimed = Invoice.objects.filter(store=store, transfer_claimed_at__isnull=False).exclude(
        status__in=[Invoice.STATUS_PAID, Invoice.STATUS_VOID]).count()
    add(claimed, "konfirmasi transfer dari pembeli menunggu dicek", reverse("merchant-sales-invoices") + "?crm=&tab=unpaid",
        "Cek mutasi", "cash", "warn")
    from apps.tax.models import SalesOrder
    add(SalesOrder.objects.filter(store=store, status=SalesOrder.STATUS_NEW).count(),
        "pesanan dari pelanggan menunggu diterima", reverse("merchant-sales-orders") + "?tab=new", "Periksa",
        "clipboard", "warn")
    from apps.orders import lots
    due = lots.expiring(store, today=today)
    add(len(due["expired"]), "lot barang sudah kedaluwarsa dan masih di stok", reverse("merchant-lots") + "?status=expired",
        "Periksa", "alert", "danger")
    add(len(due["soon"]), "lot barang kedaluwarsa dalam 30 hari", reverse("merchant-lots") + "?status=soon",
        "Lihat", "clock", "warn")
    from .reordering import to_order_count
    add(to_order_count(store), "barang di bawah stok minimum perlu dipesan", reverse("merchant-reorder"),
        "Buat pesanan", "truck", "warn")
    from apps.shops.dates import tgl

    from . import cash_forecast
    short = cash_forecast.build(store, today, duties=duties)["short"]
    if short:
        items.append({"count": 1, "label": f"kas diperkirakan minus mulai minggu {tgl(short.start)}",
            "url": reverse("merchant-cash-forecast"), "action": "Lihat proyeksi", "icon": "trend-down",
            "tone": "danger"})
    from apps.tax import giro
    from apps.tax.models import Giro
    ready = giro.waiting(store).filter(due_date__lte=today)
    add(ready.filter(direction=Giro.IN).count(), "giro pelanggan sudah jatuh tempo, belum dicairkan",
        reverse("merchant-giros") + "?arah=in&status=open", "Cairkan", "cash", "warn")
    add(ready.filter(direction=Giro.OUT).count(), "giro ke supplier sudah jatuh tempo: pastikan saldo rekening cukup",
        reverse("merchant-giros") + "?arah=out&status=open", "Periksa", "bank", "warn")
    bills = due_soon(store, today)
    add(len(bills), "tagihan supplier jatuh tempo dalam 7 hari", reverse("merchant-payables"),
        "Bayar", "truck")
    add(BankStatementLine.objects.filter(store=store, status="unmatched").count(),
        "mutasi bank belum dicocokkan", reverse("merchant-recon-center"), "Cocokkan", "bank")
    from .models import BankAccount
    from .recon_center import running_breaks
    broken = sum(1 for account in BankAccount.objects.filter(store=store, statement_lines__isnull=False).distinct()
        if running_breaks(account))
    add(broken, "rekening dengan saldo mutasi bank yang putus (ada mutasi belum diimpor)",
        reverse("merchant-recon-center"), "Periksa", "bank", "warn")
    add(RecurringInvoice.objects.filter(store=store, is_active=True, next_run__lte=today).count(),
        "invoice berulang siap diterbitkan", reverse("merchant-recurring"), "Terbitkan", "file")
    add(UnmappedSku.objects.filter(store=store, resolved=False).count(),
        "SKU marketplace belum dipetakan", reverse("merchant-sku-map"), "Petakan", "link")
    from .models import PayrollRun
    add(PayrollRun.objects.filter(store=store, status=PayrollRun.POSTED).count(),
        "penggajian sudah diposting tetapi gajinya belum dibayar", reverse("merchant-payroll"), "Bayar", "users")
    last_month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    if (today.day >= 5 and PayrollRun.objects.filter(store=store, period__lt=last_month).exists()
            and not PayrollRun.objects.filter(store=store, period=last_month).exclude(status="void").exists()):
        add(1, f"penggajian {last_month:%m/%Y} belum disusun", reverse("merchant-payroll"), "Susun", "users", "warn")
    # From the 5th: last month has entries and is still open. ``last_month`` is its first day.
    from .ledger import locked_through
    from .models import JournalEntry
    lock, month_end = locked_through(store), today.replace(day=1) - timedelta(days=1)
    if (today.day >= CLOSE_FROM and not (lock and lock >= month_end)
            and JournalEntry.objects.filter(store=store, date__range=(last_month, month_end)).exists()):
        add(1, f"bulan belum ditutup ({date_format(last_month, 'F Y')})", reverse("merchant-month-close"),
            "Tutup bulan", "lock")
    due = depreciation_due(store, today)
    if due:
        add(1, f"penyusutan aset belum dicatat (Rp{due:,.0f})".replace(",", "."),
            reverse("merchant-assets"), "Catat", "layers")
    return items
