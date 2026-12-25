"""Marketplace income reports: what each order really earned, and the payout that carries it.

An income report says, per order, how much the marketplace released and what it kept. Each row
is stored on its order (so reports show real net revenue and margin) and the rows released on
one day become one payout in the ledger: the marketplace receivable turns into money in the
bank, less the fees.

What is booked is exactly what was released, or the row is refused with its reason:
* A fee given back is negative. ``other_fee`` is whatever the itemised fees do not explain and may be negative (a
  subsidy, a release above the sale), so owed = net + fees + PPh 22 always holds; a negative one is a warning.
* An order is settled by one payout. Its rows of one day are added up; a settlement on another day, or one that
  arrives after the order was settled, is refused (``_extra``) until it is recorded in Selisih & klaim.
* Money moved for a cancelled or returned order is refused the same way."""
import hashlib
import logging
import time
from decimal import Decimal

from django.db import transaction

from apps.accounting.payouts import PayoutImportError, import_payout
from apps.orders.models import PaymentTransaction
from apps.shops.currency import angka

from . import settlement_lines
from .models import ChannelOrder, ChannelOrderIncome

logger = logging.getLogger(__name__)
NOT_SALES = {"cancelled", "returned", "refunded"}


PAYOUT_ORDERS = 1000   # a day with more orders than this is booked as several payouts


def _payout_reference(channel, released_on, order_ids):
    digest = hashlib.sha1(",".join(sorted(order_ids)).encode()).hexdigest()[:6]
    return f"{channel.platform}-{channel.id}-{released_on:%Y%m%d}-{digest}"


def pph22_account(store):
    """Where PPh 22 collected by a marketplace is booked: prepaid tax under the general rates, the final tax
    itself (an expense) under PPh Final UMKM."""
    from apps.accounting.ledger import MARKETPLACE_PPH22, PPH_FINAL_EXPENSE
    from apps.tax.services import tax_profile
    return PPH_FINAL_EXPENSE if tax_profile(store).pph_regime == "umkm_final" else MARKETPLACE_PPH22


def _fee_breakdown(incomes, tax_code, platform=""):
    """What the marketplace kept from a set of orders, by ledger account: each fee, ads on the marketplace's
    Iklan account, and the PPh 22."""
    from apps.accounting.ledger import FEE_ACCOUNTS

    from .reporting import ADS_ACCOUNTS, GENERAL_ADS
    split = {}
    for income in incomes:
        for name in ChannelOrderIncome.FEE_FIELDS:
            value = getattr(income, name) or Decimal(0)
            if value:
                code = ADS_ACCOUNTS.get(platform, GENERAL_ADS) if name == "ads" else FEE_ACCOUNTS[name]
                split[code] = split.get(code, Decimal(0)) + value
        if income.pph22:
            split[tax_code] = split.get(tax_code, Decimal(0)) + income.pph22
    return split


def _platform_credits(order):
    """What credit notes "dipotong dari pencairan" already took off this order's Piutang marketplace (returns)."""
    from django.db.models import Sum

    from apps.tax.models import CreditNote
    return CreditNote.objects.filter(invoice__order=order, excess_action=CreditNote.EXCESS_PLATFORM).exclude(
        status=CreditNote.STATUS_VOID).aggregate(total=Sum("total", default=0))["total"] or Decimal(0)


def _live_invoice(order):
    from apps.tax.models import Invoice
    return Invoice.objects.filter(order=order).exclude(status=Invoice.STATUS_VOID).first()


def _signed(value):
    return f"{'-' if value < 0 else ''}Rp{angka(abs(value))}"


def _by_order(rows, summary):
    """``{order id: [rows, one per release day]}``. Rows of one order on one day are parts of one settlement and are
    added up; two identical ones may be the same line repeated, so that order is refused."""
    from dataclasses import replace
    orders = {}
    refused = set()
    for row in rows:
        days = orders.setdefault(row.order_id, {})
        found = days.get(row.released_on)
        if found is None:
            days[row.released_on] = [row]
        elif any((r.net, r.fees, r.refund) == (row.net, row.fees, row.refund) for r in found):
            refused.add(row.order_id)
        else:
            found.append(row)
    for order_id in refused:
        summary["errors"].append(f"{order_id}: ada dua baris yang sama persis di file ini. Periksa filenya: baris dobel "
            "dihapus, atau gabungkan bila memang dua pencairan.")
        del orders[order_id]
    result = {}
    for order_id, days in orders.items():
        result[order_id] = []
        for parts in days.values():
            fees = {}
            for part in parts:
                for name, value in part.fees.items():
                    fees[name] = fees.get(name, Decimal(0)) + value
            result[order_id].append(parts[0] if len(parts) == 1 else replace(parts[0],
                net=sum((r.net for r in parts), Decimal(0)), fees=fees,
                refund=sum((r.refund for r in parts), Decimal(0)),
                lines=[line for part in parts for line in part.lines]))
        result[order_id].sort(key=lambda r: (r.released_on is None, r.released_on or 0))
    return result


def _extra(channel, row, why, summary, *, taken):
    """Money of a settlement that cannot be booked on its order: an error naming it, unless a person already recorded
    that amount for the order in Selisih & klaim (``taken``: adjustments used by earlier rows)."""
    from apps.accounting.models import MarketplaceAdjustment as Adjustment
    kind = Adjustment.CLAIM if row.net > 0 else Adjustment.CHARGE
    recorded = Adjustment.objects.filter(store=channel.store, provider=channel.platform, reference=row.order_id,
        kind=kind, amount=abs(row.net), voided=False).exclude(pk__in=taken).first()
    if recorded:
        taken.add(recorded.pk)
        summary["already"] += 1
        return
    when = f" tanggal {row.released_on:%d/%m/%Y}" if row.released_on else ""
    summary["errors"].append(f"{row.order_id}: {why} {_signed(row.net)}{when} belum dibukukan. Catat di Selisih & klaim "
        "dengan nomor pesanan ini sebagai referensi.")


def _orders(channel, order_ids):
    """``{marketplace order number: ChannelOrder}`` with its order and income, a few queries for the whole file."""
    order_ids, found = list(order_ids), {}
    for at in range(0, len(order_ids), 500):
        for row in ChannelOrder.objects.select_related("order", "income").filter(channel=channel,
                external_order_id__in=order_ids[at:at + 500]):
            found[row.external_order_id] = row
    return found


def import_income(channel, rows, *, default_release=None, actor=None, bank_account=None, seconds=None):
    """Store each row's fees on its order and book the payouts. Returns a summary with counts
    and the messages for rows that could not be used. ``seconds`` (the page: a request may not run for ever) stops
    after about that long; what is booked stays, ``summary["left"]`` orders wait for the same file again."""
    started = time.monotonic()

    def out_of(share):
        return seconds is not None and time.monotonic() - started > seconds * share
    summary = {"orders": 0, "payouts": 0, "net": Decimal(0), "fees": Decimal(0), "pph22": Decimal(0),
        "already": 0, "errors": [], "warnings": [], "refunds": [], "left": 0}
    from .adapters import PLATFORMS
    label = PLATFORMS[channel.platform].label if channel.platform in PLATFORMS else channel.platform
    ready = {}  # release date -> [(channel order, figures, owed after returns, returned, row, fee)]
    taken = set()
    per_order = _by_order(rows, summary)
    known = _orders(channel, per_order)
    for settlements in per_order.values():
        row, later = settlements[0], settlements[1:]
        channel_order = known.get(row.order_id)
        settled = channel_order is not None and hasattr(channel_order, "income") and channel_order.income.payout_reference
        if not settled and out_of(0.5):      # the rest of the time is for booking what is ready
            summary["left"] += 1
            continue
        if not channel_order:
            summary["errors"].append(f"{row.order_id}: pesanan belum diimpor. Impor pesanannya dulu.")
            continue
        order = channel_order.order
        if settled:
            booked = channel_order.income.net_released
            same = next((r for r in settlements if r.net == booked), None)
            summary["already"] += same is not None
            for other in settlements:
                if other is not same:
                    _extra(channel, other, f"sudah tercatat cair {_signed(booked)}; penyelesaian lain", summary, taken=taken)
            continue
        if order.status in NOT_SALES:
            status = order.get_status_display().lower()
            moved = [r for r in settlements if r.net]
            for other in moved:
                _extra(channel, other, f"pesanan {status}, tetapi {label} mencatat dana", summary, taken=taken)
            if not moved:
                summary["warnings"].append(f"{row.order_id}: pesanan {status}, dilewati.")
            continue
        payment = PaymentTransaction.objects.filter(order=order, provider=channel.platform,
            kind="payment", status="succeeded").first()
        if not payment:
            summary["errors"].append(f"{row.order_id}: pembayaran pesanan tidak ditemukan.")
            continue
        # A refund in the release is a return: its credit note "dipotong dari pencairan" already took that part off
        # Piutang marketplace, so only the rest is settled here and the refund is never booked as a fee too.
        returned = _platform_credits(order)
        refund = getattr(row, "refund", Decimal(0)) or Decimal(0)
        if refund > returned + 1:
            summary["errors"].append(f"{row.order_id}: {label} mengembalikan Rp{angka(refund)} ke pembeli, tetapi returnya "
                "belum dicatat. Catat retur (dipotong dari pencairan) atau impor ulang file pesanan, lalu unggah lagi.")
            # Listed apart so the page can offer "Catat retur" per order (the error line stays for other callers).
            summary["refunds"].append({"order": row.order_id, "refund": refund, "recorded": returned,
                "missing": refund - returned, "invoice": _live_invoice(order)})
            continue
        released_on = row.released_on or default_release
        if not released_on:
            summary["errors"].append(f"{row.order_id}: tanggal pencairan tidak ada di file. "
                "Isi tanggal pencairan saat mengunggah.")
            continue
        owed = payment.amount - returned
        fee = owed - row.net       # everything kept, PPh 22 included; negative when more was released than sold
        pph22 = row.fees.get("pph22", Decimal(0))      # tax, not a fee
        itemised = {name: value for name, value in row.fees.items() if name in
            ChannelOrderIncome.FEE_FIELDS}
        unexplained = fee - pph22 - sum(itemised.values(), Decimal(0))
        itemised["other_fee"] = itemised.get("other_fee", Decimal(0)) + unexplained
        if fee < 0:
            summary["warnings"].append(f"{row.order_id}: dana cair {_signed(row.net)} lebih besar dari nilai pesanan "
                f"{_signed(owed)}. Dana dicatat sesuai laporan; kelebihannya mengurangi biaya marketplace.")
        elif unexplained <= -1:
            summary["warnings"].append(f"{row.order_id}: rincian potongan di file lebih besar {_signed(-unexplained)} dari "
                "yang benar-benar dipotong. Dana dicatat sesuai laporan; selisihnya mengurangi biaya lain.")
        figures = {**{name: Decimal(0) for name in ChannelOrderIncome.FEE_FIELDS}, **itemised,
            "pph22": pph22, "net_released": row.net, "released_on": released_on,
            "lines": settlement_lines.pack(row.lines)}
        ready.setdefault(released_on, []).append((channel_order, figures, owed, returned, row, fee))
        for other in later:
            _extra(channel, other, f"pencairan pertama {_signed(row.net)} dipakai; penyelesaian berikutnya", summary,
                taken=taken)
    tax_code = pph22_account(channel.store)
    booked = []
    batches = [(released_on, items[at:at + PAYOUT_ORDERS]) for released_on, items in sorted(ready.items())
        for at in range(0, len(items), PAYOUT_ORDERS)]
    for released_on, items in batches:
        if out_of(1):
            summary["left"] += len(items)
            continue
        reference = _payout_reference(channel, released_on, [row.order_id for *_, row, _ in items])
        data = {"paid_on": released_on, "lines": [{"number": row.line, "order": row.order_id,
            "amount": owed, "fee": fee, "returned": returned, "exact": True}
            for _, _, owed, returned, row, fee in items]}
        try:
            with transaction.atomic():     # an order's figures are kept only with the payout that carries them
                incomes = [ChannelOrderIncome.objects.update_or_create(channel_order=channel_order,
                    defaults={**figures, "payout_reference": reference})[0] for channel_order, figures, *_ in items]
                payout, created = import_payout(channel.store, channel.platform, reference, data,
                    actor=actor, bank_account=bank_account,
                    fee_breakdown=_fee_breakdown(incomes, tax_code, channel.platform))
        except PayoutImportError as error:
            summary["errors"].append(f"Pencairan {released_on:%d/%m/%Y}: {error}")
            continue
        summary["orders"] += len(items)
        booked += incomes
        if created:
            tax = sum((income.pph22 for income in incomes), Decimal(0))
            summary["payouts"] += 1
            summary["net"] += payout.net
            summary["fees"] += payout.fees - tax
            summary["pph22"] += tax
    for unknown in settlement_lines.summary(booked)["unknown"]:
        summary["warnings"].append(f"Kolom “{unknown['name']}” belum dikenal: {_signed(unknown['total'])} di {unknown['orders']} "
            "pesanan. Dicatat di biaya lain dan ditampilkan dengan nama aslinya di Rekonsiliasi per pesanan.")
    if summary["left"]:
        summary["errors"].insert(0, f"{summary['left']} pesanan belum dicatat karena file ini besar. Unggah file yang sama "
            "sekali lagi untuk melanjutkan; yang sudah dicatat tidak dihitung dua kali.")
    return summary
