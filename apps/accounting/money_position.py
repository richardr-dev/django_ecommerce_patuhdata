"""Posisi uang: where the company's money is today, read from the books.

Every figure is a ledger balance or a sub-ledger that ties to one (the checks in ``controls`` keep them equal):

- ``ready``: bank and cash accounts the company can spend from now;
- ``drawers``: POS cash drawers (``PosRegister.cash_account``);
- ``wallets``: marketplace seller wallets (a money account set as a shop's ``payout_bank_account``);
- ``held``: money a marketplace or payment gateway still owes (1300 + 1200), with what makes it up;
- ``clearing``: card and QRIS takings not yet settled by the acquirer (1210);
- ``receivable``: customers' open invoices (1250), and the part past due;
- ``payable``: open supplier bills (2300), and the part due within seven days.

Reads only. ``soon`` (cash in hand + wallets + held + clearing) is what the company holds or will receive without
chasing a customer; ``net`` adds receivables and takes off payables.
"""
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from .ledger import EDC_CLEARING, GATEWAY, MARKETPLACE, account_balances

ZERO = Decimal(0)
DUE_SOON_DAYS = 7


@dataclass
class Row:
    name: str
    amount: Decimal
    note: str = ""
    url: str = ""
    days: int | None = None   # oldest item, in days, where that matters


@dataclass
class Section:
    key: str
    title: str
    help: str
    rows: list = field(default_factory=list)
    total: Decimal = ZERO
    url: str = ""


def _platform_label(code):
    from apps.channels.adapters import PLATFORMS
    platform = PLATFORMS.get(code)
    return platform.label if platform else code.replace("_", " ").title()


def build(store, today=None):
    from django.urls import reverse

    from apps.channels.later_settlements import correction
    from apps.channels.models import SalesChannel
    from apps.pos.models import PosRegister
    from apps.tax import receivables
    from apps.tax.marketplace_costs import owed_by_marketplace

    from . import bank, payables
    from .marketplace_adjustments import open_total
    from .payouts import outstanding_by_provider

    today = today or timezone.localdate()
    accounts = bank.bank_accounts(store)
    balance = bank.balances(store, accounts)
    ledger = {a.code: a.balance for a in account_balances(store)}

    shops = {}
    for channel in SalesChannel.objects.filter(store=store, payout_bank_account__isnull=False):
        shops.setdefault(channel.payout_bank_account_id, []).append(channel)
    drawers = {r.cash_account_id: r for r in PosRegister.objects.filter(store=store).select_related("outlet")}

    ready = Section("ready", "Kas & bank", "Uang di rekening bank dan kas yang bisa dipakai sekarang.",
        url=reverse("merchant-bank-accounts"))
    wallets = Section("wallets", "Saldo penjual marketplace",
        "Dana yang sudah dilepas marketplace ke saldo toko, belum ditarik ke bank.",
        url=reverse("merchant-marketplace-recon"))
    tills = Section("drawers", "Laci kasir", "Uang tunai di laci kasir outlet.", url=reverse("merchant-pos"))
    for account in accounts:
        amount = balance.get(account.id, ZERO)
        url = reverse("merchant-bank-account", args=[account.id])
        if account.id in drawers:
            register = drawers[account.id]
            tills.rows.append(Row(account.name, amount, register.outlet.name, url))
        elif account.id in shops:
            names = ", ".join(f"{_platform_label(c.platform)} · {c.name}" for c in shops[account.id])
            wallets.rows.append(Row(account.name, amount, names, url))
        else:
            ready.rows.append(Row(account.name, amount, account.get_kind_display(), url))

    held = Section("held", "Tertahan di marketplace & gateway",
        "Penjualan yang sudah dibayar pembeli, tetapi dananya belum dilepas oleh marketplace atau gateway.",
        url=reverse("merchant-payouts"))
    for row in outstanding_by_provider(store):
        oldest = row["oldest"]
        days = (today - timezone.localtime(oldest).date()).days if oldest else None
        held.rows.append(Row(_platform_label(row["provider"]), row["total"] or ZERO,
            f"{row['count']} pesanan belum cair", reverse("merchant-payouts"), days))
    for row in owed_by_marketplace(store):
        if row["owed"]:
            held.rows.append(Row(row["label"], row["owed"], f"{row['invoices']} invoice dari impor penjualan",
                reverse("merchant-sheet-payouts")))
    adjustments = open_total(store)
    if adjustments:
        held.rows.append(Row("Selisih & klaim terbuka", adjustments, "potongan atau klaim belum diselesaikan",
            reverse("merchant-marketplace-adjustments")))
    returned = correction(store)
    if returned:
        held.rows.append(Row("Retur & pesanan batal", returned, "dipotong marketplace dari dana cair berikutnya",
            reverse("merchant-marketplace-recon")))
    held.total = ledger.get(MARKETPLACE, ZERO) + ledger.get(GATEWAY, ZERO)
    listed = sum((r.amount for r in held.rows), ZERO)
    if abs(held.total - listed) >= Decimal(1):
        held.rows.append(Row("Belum terinci", held.total - listed,
            "selisih buku dengan rincian: periksa Tutup buku & kontrol", reverse("merchant-year-close")))

    clearing = Section("clearing", "Dalam perjalanan dari EDC / QRIS",
        "Pembayaran kartu dan QRIS di kasir yang belum masuk ke rekening.",
        url=reverse("merchant-account-ledger", args=[EDC_CLEARING]))
    clearing.total = ledger.get(EDC_CLEARING, ZERO)

    for section in (ready, wallets, tills):
        section.total = sum((r.amount for r in section.rows), ZERO)

    aging_rows, aging = receivables.aging(store, today)
    receivable = Section("receivable", "Piutang pelanggan", "Invoice yang belum dibayar pelanggan.",
        url=reverse("merchant-receivables"))
    receivable.total = aging["total"]
    overdue = aging["total"] - aging.get("current", ZERO)
    receivable.rows = [Row(r["name"], r["total"]) for r in aging_rows[:5]]

    bills = payables.open_bills(store)
    payable = Section("payable", "Utang ke supplier", "Tagihan supplier yang belum dibayar.",
        url=reverse("merchant-payables"))
    payable.total = sum((b.amount_due for b in bills), ZERO)
    horizon = today + timedelta(days=DUE_SOON_DAYS)
    due_soon = sum((b.amount_due for b in bills if (b.due_date or b.bill_date) <= horizon), ZERO)

    in_hand = ready.total + tills.total
    soon = in_hand + wallets.total + held.total + clearing.total
    return {
        "today": today, "ready": ready, "drawers": tills, "wallets": wallets, "held": held, "clearing": clearing,
        "receivable": receivable, "overdue": overdue, "payable": payable, "due_soon": due_soon,
        "in_hand": in_hand, "soon": soon, "net": soon + receivable.total - payable.total,
    }
