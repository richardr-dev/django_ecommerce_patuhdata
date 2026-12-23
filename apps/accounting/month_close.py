"""Tutup bulan: closing one month as seven steps a person without an accounting background can follow.

1. Penjualan     every marketplace shop's orders, invoices and income report; no draft invoice left
2. Pembelian     no draft bill; the month's costs and payroll recorded
3. Uang          each bank account's statement imported and matched
4. Stok          the inventory close picture (stock vs books, stok minus, counts and transfers finished)
5. Pemeriksaan   no failing check, depreciation booked, cash register shifts closed
6. Pajak         the month's duties from the tax calendar
7. Kunci         the books locked through the last day

Each step holds rows ``{"state", "text", "url", "action"}``: ``todo`` waits for a person, ``info`` is worth knowing and
never holds the step back, ``ok`` needs nothing. Reads only, from the services behind the pages it links to, and
nothing here blocks the lock: the page says what is open and a person decides."""
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Max, Min, Sum
from django.urls import reverse

from apps.shops.dates import tgl

from .ledger import locked_through

ZERO = Decimal(0)
INCOME_WAIT = 14     # days after the month a marketplace may still be releasing its last orders


def month_end(year, month):
    return date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)


def parse_month(value, today):
    """``YYYY-MM`` from the address, else the month before today."""
    try:
        year, month = (int(part) for part in str(value or "").split("-"))
        if 2000 <= year <= 2100:
            date(year, month, 1)
            return year, month
    except ValueError:
        pass
    before = today.replace(day=1) - timedelta(days=1)
    return before.year, before.month


def _rp(value):
    return ("-" if value < 0 else "") + f"Rp{abs(value):,.0f}".replace(",", ".")


def _row(state, text, url="", action=""):
    return {"state": state, "text": text, "url": url, "action": action}


def _sales(store, first, last, today):
    from apps.channels import marketplace_month
    from apps.channels.models import ChannelOrder
    from apps.tax.models import Invoice
    rows = []
    for shop in marketplace_month.build(store, first, last)["shops"]:
        channel, steps = shop["channel"], {s["key"]: s for s in shop["steps"]}
        if steps["orders"]["state"] != "ok":
            used = ChannelOrder.objects.filter(channel=channel).exists()
            rows.append(_row("todo" if used else "info", f"{channel.name}: belum ada pesanan bulan ini."
                + ("" if used else " Abaikan bila toko ini belum dipakai."), steps["orders"]["url"], "Impor pesanan"))
            continue
        for key in ("invoices", "income", "check"):
            step = steps[key]
            state = "ok" if step["state"] == "ok" else "todo"
            # Orders of the last days are released weeks later: normal until INCOME_WAIT days after the month.
            if key == "income" and state == "todo" and today <= last + timedelta(days=INCOME_WAIT):
                state = "info"
            rows.append(_row(state, f"{channel.name}: {step['text']}", step["url"], step["action"]))
    drafts = Invoice.objects.filter(store=store, status=Invoice.STATUS_DRAFT, issued_on__lte=last).count()
    if drafts:
        rows.append(_row("todo", f"{drafts} invoice masih draft.", reverse("merchant-sales-invoices"), "Lihat draft"))
    sold = Invoice.objects.filter(store=store, issued_on__range=(first, last)).exclude(
        status__in=(Invoice.STATUS_DRAFT, Invoice.STATUS_VOID)).exclude(order__order_type="opening")
    count, total = sold.count(), sold.aggregate(t=Sum("total", default=0))["t"]
    rows.append(_row("ok" if count else "todo", f"{count} invoice bulan ini, total {_rp(total)}. Cocokkan dengan catatan "
        "penjualan Anda." if count else "Belum ada penjualan yang dicatat bulan ini.",
        reverse("merchant-sales-recon") + f"?bulan={first:%Y-%m}", "Rekonsiliasi penjualan"))
    return rows


def _purchases(store, first, last):
    from . import receipts
    from .models import Bill, Employee, Expense, PayrollRun
    rows = []
    bills = Bill.objects.filter(store=store)
    drafts = bills.filter(status=Bill.STATUS_DRAFT, bill_date__lte=last).count()
    if drafts:
        rows.append(_row("todo", f"{drafts} tagihan supplier masih draft.", reverse("merchant-bills"), "Lihat tagihan"))
    waiting = receipts.unbilled(store).filter(received_on__lte=last).count()
    if waiting:
        rows.append(_row("info", f"{waiting} penerimaan barang belum ada tagihannya. Minta tagihan ke supplier.",
            reverse("merchant-goods-receipts"), "Lihat penerimaan"))
    month_bills = bills.filter(bill_date__range=(first, last)).exclude(status__in=(Bill.STATUS_DRAFT, Bill.STATUS_VOID))
    rows.append(_row("ok", f"{month_bills.count()} tagihan supplier bulan ini, total "
        f"{_rp(sum((b.total for b in month_bills), ZERO))}.", reverse("merchant-bills"), "Lihat tagihan"))
    costs = Expense.objects.filter(store=store, date__range=(first, last), approval_pending=False)
    count = costs.count()
    rows.append(_row("ok", f"{count} biaya bulan ini, total {_rp(costs.aggregate(t=Sum('amount', default=0))['t'])}.",
        reverse("merchant-expenses"), "Lihat biaya") if count else _row("info", "Belum ada biaya operasional bulan ini. "
        "Sudahkah sewa, listrik, internet dan ongkos lain dicatat?", reverse("merchant-expenses"), "Catat biaya"))
    if Employee.objects.filter(store=store, is_active=True).exists():
        run = PayrollRun.objects.filter(store=store, period=first).exclude(status=PayrollRun.VOID).first()
        done = run is not None and run.status != PayrollRun.DRAFT
        rows.append(_row("ok" if done else "todo", "Penggajian bulan ini sudah diposting." if done
            else "Penggajian bulan ini belum diposting.", reverse("merchant-payroll"), "Buka penggajian"))
    return rows


def _money(store, first, last):
    from .bank import bank_accounts
    from .models import BankStatementLine
    from .recon_center import running_breaks
    rows = []
    for bank in bank_accounts(store):
        url = reverse("merchant-bank-account", args=[bank.pk])
        lines = BankStatementLine.objects.filter(bank_account=bank)
        span = lines.aggregate(first=Min("date"), last=Max("date"))
        if span["first"] is None:
            if bank.kind == "bank":
                rows.append(_row("info", f"{bank.name}: belum ada mutasi bank. Impor rekening koran agar saldonya bisa "
                    "dicek terhadap bank.", url, "Impor mutasi"))
            continue
        if span["last"] < first:
            rows.append(_row("todo", f"{bank.name}: mutasi bulan ini belum diimpor (terakhir {tgl(span['last'])}).", url,
                "Impor mutasi"))
            continue
        waiting = lines.filter(status=BankStatementLine.UNMATCHED, date__lte=last).count()
        if waiting:
            rows.append(_row("todo", f"{bank.name}: {waiting} mutasi belum dicocokkan.", url, "Cocokkan"))
        broken = [b for b in running_breaks(bank) if b["date"] <= last]
        if broken:
            rows.append(_row("todo", f"{bank.name}: saldo mutasi bank putus sejak {tgl(broken[0]['date'])}, ada mutasi yang "
                "belum diimpor atau terimpor dua kali.", url, "Periksa"))
        if not waiting and not broken:
            rows.append(_row("ok", f"{bank.name}: semua mutasi sudah dicocokkan (sampai {tgl(span['last'])}).", url, "Buka"))
    return rows or [_row("ok", "Tidak ada rekening bank yang perlu dicocokkan.")]


def _stock(store, first, last, today):
    from .inventory_reports import close_picture
    from .models import StockCount
    rows = [_row("todo", f"{i['title']}: {_rp(i['figure']) if i['kind'] == 'money' else i['figure']}. {i['detail']}",
        reverse(i["url_name"]), "Selesaikan") for i in close_picture(store, today)["items"] if not i["ok"]]
    if not rows:
        rows.append(_row("ok", "Stok sama dengan pembukuan dan tidak ada stok minus.", reverse("merchant-inventory-close"),
            "Lihat rincian"))
    counted = StockCount.objects.filter(store=store, status=StockCount.APPROVED, count_date__range=(first, last)).exists()
    rows.append(_row("ok", "Stok opname bulan ini sudah disetujui.", reverse("merchant-stock-counts"), "Lihat") if counted
        else _row("info", "Belum ada stok opname bulan ini. Hitung setidaknya barang yang paling laku.",
            reverse("merchant-stock-counts"), "Mulai stok opname"))
    return rows


def _checks(store, last, today):
    from . import controls
    from .todo import depreciation_due
    results = controls.run_checks(store, today)
    url = reverse("merchant-books-checks")
    rows = [_row("todo", f"{r.title}. {r.summary}", r.url or url, r.action or "Periksa") for r in results
        if r.status in (controls.FAIL, controls.ERROR)]
    # Open sessions and unposted documents hold a month back even when the check only warns.
    rows += [_row("todo", f"{r.title}. {r.summary}", r.url or url, r.action or "Periksa") for r in results
        if r.status == controls.WARN and r.key in ("unposted", "pos_shifts")]
    owed = depreciation_due(store, last + timedelta(days=1))
    if owed:
        rows.append(_row("todo", f"Penyusutan aset {_rp(owed)} belum dicatat.", reverse("merchant-assets"), "Catat"))
    if not rows:
        rows.append(_row("ok", f"{len(results)} pemeriksaan dijalankan, tidak ada yang gagal.", url, "Lihat semua"))
    others = sum(1 for r in results if r.status == controls.WARN and r.key not in ("unposted", "pos_shifts"))
    if others:
        rows.append(_row("info", f"{others} peringatan. Baca satu per satu; tidak semuanya harus diperbaiki.", url,
            "Baca peringatan"))
    return rows


def _tax(store, first, last, today):
    from apps.tax.services import tax_profile
    from apps.tax.tax_calendar import obligations
    if not tax_profile(store).taxpayer_type:
        return [_row("todo", "Profil pajak belum diisi (badan atau orang pribadi, PKP atau bukan).", reverse("merchant-tax"),
            "Isi profil pajak")]
    after = last + timedelta(days=1)
    rows = []
    for duty in obligations(store, after.year, after.month, today):
        if not duty["code"].endswith(f"{first:%Y-%m}"):
            continue          # the annual return and PPh 25 are not this month's
        amount = f" {_rp(duty['amount'])}" if duty["amount"] else ""
        if duty["status"] == "done":
            rows.append(_row("ok", f"{duty['title']}: selesai.", duty["url"], "Lihat"))
        else:
            late = duty["status"] == "overdue"
            rows.append(_row("todo" if late else "info", f"{duty['title']}{amount}: "
                + ("lewat jatuh tempo " if late else "jatuh tempo ") + f"{tgl(duty['due'])}.", duty["url"], "Buka"))
    if any(r["state"] != "ok" for r in rows):
        rows.append(_row("info", "Setelah disetor dan dilapor, tandai di Kalender pajak.", reverse("merchant-tax-calendar"),
            "Kalender pajak"))
    return rows or [_row("ok", "Tidak ada kewajiban pajak bulanan untuk bulan ini.", reverse("merchant-tax-calendar"),
        "Kalender pajak")]


def build(store, year, month, today):
    """``{"steps", "done", "total", "pct", "upcoming", "locked", "over", ...}`` for one month."""
    first, last = date(year, month, 1), month_end(year, month)
    lock = locked_through(store)
    locked, over = bool(lock and lock >= last), last < today
    parts = [
        ("sales", "Penjualan", "Pastikan semua penjualan bulan ini sudah masuk.", _sales(store, first, last, today)),
        ("purchases", "Pembelian & biaya", "Tagihan supplier, biaya dan gaji bulan ini.", _purchases(store, first, last)),
        ("money", "Uang di bank", "Cocokkan rekening koran dengan pembukuan.", _money(store, first, last)),
        ("stock", "Stok", "Jumlah dan nilai barang harus sama dengan pembukuan.", _stock(store, first, last, today)),
        ("checks", "Pemeriksaan pembukuan", "Sistem mencocokkan semua angka untuk Anda.", _checks(store, last, today)),
        ("tax", "Pajak", "Setoran dan laporan untuk bulan ini.", _tax(store, first, last, today)),
    ]
    steps = [{"key": key, "title": title, "why": why, "rows": rows, "open": sum(r["state"] == "todo" for r in rows)}
        for key, title, why, rows in parts]
    for step in steps:
        step["done"] = not step["open"]
        # Nothing required but nothing compared either (no bank statement yet): never shown as a green tick.
        step["unchecked"] = step["done"] and not any(r["state"] == "ok" for r in step["rows"])
    steps.append({"key": "lock", "title": "Kunci bulan", "why": "Setelah dikunci, angka bulan ini tidak berubah lagi.",
        "rows": [], "open": 0, "done": locked})
    done = sum(step["done"] for step in steps)
    before, after = first - timedelta(days=1), last + timedelta(days=1)
    return {"steps": steps, "done": done, "total": len(steps), "pct": round(done * 100 / len(steps)), "first": first,
        "last": last, "locked": locked, "locked_through": lock, "over": over,
        "upcoming": next((s for s in steps if not s["done"]), None), "open": sum(s["open"] for s in steps),
        "before": before, "after": after if after <= today else None, "december": month == 12}
