"""Impor & rekonsiliasi: one month of a marketplace shop as five steps a seller can follow without knowing the accounts.

1. Pesanan     the month's order file is imported (orders exist for the month)
2. Invoice     every order that should be a sale has its invoice (the books worker issues missing ones)
3. Penghasilan the income/settlement report is imported, so fees, PPh 22 and the money released are booked
4. Cek selisih SKUs mapped to products, products with a cost price, no order flagged for review
5. Tutup bulan the books are locked through the month's last day

Figures come from ``marketplace_tax.build`` (the same invoices, credit notes and income rows as the books), so
this page, Pajak marketplace and the ledger always agree. Reads only."""
from decimal import Decimal

from django.urls import reverse

from apps.accounting.ledger import locked_through
from apps.shops.dates import tgl
from apps.tax.services import NOT_INVOICED

from . import marketplace_tax, recon
from .models import ChannelOrder, ImportBatch, SalesChannel, UnmappedSku

ZERO = Decimal(0)
NOT_SALES = [*NOT_INVOICED, "pending", "expired"]


def _rp(value):
    return f"Rp{value:,.0f}".replace(",", ".")      # only the amount: the sentence keeps its own commas


def _step(key, title, state, text, url="", action=""):
    return {"key": key, "title": title, "state": state, "text": text, "url": url, "action": action}


def shop_month(store, channel, start, end, row, locked):
    """The five steps for one shop. ``row`` is the shop's row from ``marketplace_tax.build`` (or None)."""
    orders = ChannelOrder.objects.filter(channel=channel, order__created_at__date__range=(start, end))
    order_count = orders.count()
    cancelled = orders.filter(order__status="cancelled").count()
    missing = orders.filter(order__invoice__isnull=True).exclude(order__status__in=NOT_SALES).count()
    flagged = orders.exclude(attention="").count()
    unmapped = UnmappedSku.objects.filter(channel=channel, resolved=False).count()
    last = ImportBatch.objects.filter(channel=channel).order_by("-imported_at").first()
    row = row or marketplace_tax._blank(channel)
    later, unreported = row["later_count"], row["unreported_count"]
    import_url = reverse("merchant-import") + f"?platform={channel.platform}&toko={channel.pk}"
    steps = [
        _step("orders", "Impor pesanan",
            "ok" if order_count else "todo",
            (f"{order_count} pesanan bulan ini" + (f" ({cancelled} dibatalkan)" if cancelled else "") +
             (f". Impor terakhir {tgl(last.imported_at)}." if last else ".")) if order_count else
            "Belum ada pesanan bulan ini. Unduh laporan pesanan dari Seller Center, lalu impor.",
            import_url, "Impor pesanan"),
        _step("invoices", "Invoice penjualan",
            "todo" if not order_count else ("warn" if missing else "ok"),
            (f"{missing} pesanan belum punya invoice. Invoice terbit otomatis oleh pekerja buku; periksa pesanan "
             "yang ditandai bila tetap kosong.") if missing else
            (f"{row['invoices']} invoice, penjualan bersih {_rp(row['net_sales'])}." if order_count else "Menunggu pesanan."),
            reverse("merchant-sales-invoices") + "?inv=none" if missing else
            reverse("merchant-sales-invoices") + f"?channel={channel.platform}", "Lihat invoice"),
        _step("income", "Impor penghasilan",
            "todo" if not row["invoices"] else ("warn" if unreported else "ok"),
            f"{row['released_count']} pesanan sudah cair: {_rp(row['net'])} masuk rekening, biaya "
            f"{_rp(row['fees_total'])}, PPh 22 {_rp(row['pph22'])}." +
            (f" {later} invoice ({_rp(row['later_value'])}) cair setelah bulan ini." if later else "") +
            (f" {unreported} invoice ({_rp(row['unreported_value'])}) belum ada laporan penghasilannya: "
             "masih piutang marketplace." if unreported else "")
            if row["invoices"] else "Setelah ada invoice, impor laporan penghasilan / settlement dari marketplace.",
            reverse("merchant-income-import") + f"?toko={channel.pk}", "Impor penghasilan"),
        _step("check", "Cek selisih",
            "todo" if not order_count else ("warn" if unmapped or flagged else "ok"),
            " ".join(part for part in (
                f"{unmapped} SKU belum dipetakan ke produk (stok dan HPP tidak tercatat)." if unmapped else "",
                f"{flagged} pesanan ditandai untuk dicek." if flagged else "",
            ) if part) or ("Semua SKU cocok dan tidak ada pesanan yang ditandai." if order_count else "Menunggu pesanan."),
            reverse("merchant-sku-map") if unmapped else reverse("merchant-orders") + "?sumber=semua",
            "Petakan SKU" if unmapped else "Lihat pesanan"),
        _step("close", "Tutup bulan",
            "ok" if locked else ("todo" if not order_count else "info"),
            "Pembukuan bulan ini sudah dikunci." if locked else
            "Setelah semua langkah di atas beres, tutup buku agar angka bulan ini tidak berubah lagi.",
            reverse("merchant-year-close"), "Tutup buku"),
    ]
    done = sum(step["state"] == "ok" for step in steps)
    return {"channel": channel, "steps": steps, "done": done, "row": row,
        "next": next((step for step in steps if step["state"] != "ok"), None), "complete": done == len(steps),
        "counts": {"orders": order_count, "no_invoice": missing, "unmapped": unmapped, "flagged": flagged}}


def overview(store, shops, start, end):
    """Uang per toko's "Semua toko" table: one row per shop of ``recon.build`` with what is still missing, and the
    total of the rows shown. No figure is worked out again here, so the table and the shop cards cannot disagree."""
    lock = locked_through(store)
    locked = bool(lock and lock >= end)
    late_days = recon.limits(store).late_days
    rows = []
    for item in shops:
        channel = item["channel"]
        counts = shop_month(store, channel, start, end, item["row"], locked)["counts"]
        unmatched = sum(1 for w in item["withdrawals"] if w["late"])
        gaps = []
        if not counts["orders"]:
            gaps.append(("Belum ada pesanan bulan ini", reverse("merchant-import") +
                f"?platform={channel.platform}&toko={channel.pk}"))
        if counts["no_invoice"]:
            gaps.append((f"{counts['no_invoice']} pesanan belum punya invoice", reverse("merchant-sales-invoices") + "?inv=none"))
        if counts["unmapped"]:
            gaps.append((f"{counts['unmapped']} SKU belum dipetakan", reverse("merchant-sku-map")))
        if counts["flagged"]:
            gaps.append((f"{counts['flagged']} pesanan ditandai untuk dicek", reverse("merchant-orders") + "?sumber=semua"))
        if item["late"]:
            gaps.append((f"{len(item['late'])} pesanan belum cair lewat {late_days} hari",
                reverse("merchant-income-import") + f"?toko={channel.pk}"))
        if unmatched:
            gaps.append((f"{unmatched} penarikan belum ada di mutasi bank", f"#toko-{channel.pk}"))
        rows.append({"channel": channel, "sold": item["row"]["net_sales"], "released": item["row"]["net"],
            "fees": item["row"]["fees_total"], "pph22": item["row"]["pph22"], "unreleased": item["unreleased_total"],
            "waiting": len(item["unreleased"]), "withdrawn": item["withdrawn"], "has_wallet": item["wallet"] is not None,
            "gaps": [{"text": text, "url": url} for text, url in gaps]})
    totals = {key: sum((row[key] for row in rows), Decimal(0)) for key in
        ("sold", "released", "fees", "pph22", "unreleased", "withdrawn")}
    return {"rows": rows, "totals": totals, "ready": sum(not row["gaps"] for row in rows)}


def build(store, start, end):
    """``{"shops": [...], "pack": marketplace_tax.build(...)}`` for every active marketplace shop."""
    pack = marketplace_tax.build(store, start, end)
    rows = {row["channel"].pk: row for row in pack["shops"]}
    lock = locked_through(store)
    locked = bool(lock and lock >= end)
    shops = [shop_month(store, channel, start, end, rows.get(channel.pk), locked) for channel in
        SalesChannel.objects.filter(store=store, is_active=True).order_by("platform", "name")]
    return {"shops": shops, "pack": pack, "locked": locked}
