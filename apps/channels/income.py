"""Marketplace income reports: what each order really earned, and the payout that carries it.

An income report says, per order, how much the marketplace released and what it kept. Each row
is stored on its order (so reports show real net revenue and margin) and the rows released on
one day become one payout in the ledger: the marketplace receivable turns into money in the
bank, less the fees."""
import hashlib
import logging
from decimal import Decimal

from django.db import transaction

from apps.accounting.payouts import PayoutImportError, import_payout
from apps.orders.models import PaymentTransaction
from apps.shops.currency import angka

from .models import ChannelOrder, ChannelOrderIncome

logger = logging.getLogger(__name__)
NOT_SALES = {"cancelled", "returned", "refunded"}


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


def import_income(channel, rows, *, default_release=None, actor=None, bank_account=None):
    """Store each row's fees on its order and book the payouts. Returns a summary with counts
    and the messages for rows that could not be used."""
    summary = {"orders": 0, "payouts": 0, "net": Decimal(0), "fees": Decimal(0), "pph22": Decimal(0),
        "already": 0, "errors": [], "warnings": [], "refunds": []}
    from .adapters import PLATFORMS
    label = PLATFORMS[channel.platform].label if channel.platform in PLATFORMS else channel.platform
    ready = {}  # release date -> [(income, owed after returns, returned, row, fee)]
    for row in rows:
        channel_order = ChannelOrder.objects.select_related("order").filter(channel=channel,
            external_order_id=row.order_id).first()
        if not channel_order:
            summary["errors"].append(f"{row.order_id}: pesanan belum diimpor. Impor pesanannya dulu.")
            continue
        order = channel_order.order
        if order.status in NOT_SALES:
            summary["warnings"].append(f"{row.order_id}: pesanan {order.get_status_display().lower()}, "
                "dilewati.")
            continue
        if hasattr(channel_order, "income") and channel_order.income.payout_reference:
            summary["already"] += 1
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
        fee = owed - row.net
        if fee < 0:
            summary["warnings"].append(f"{row.order_id}: dana cair Rp{angka(row.net)} lebih besar "
                f"dari pembayaran Rp{angka(payment.amount)}; selisih tidak dicatat sebagai biaya.")
            fee = Decimal(0)
        # The PPh 22 the marketplace collected comes out of what it deducted first: tax, not a fee.
        pph22 = min(row.fees.get("pph22", Decimal(0)), fee)
        itemised = {name: value for name, value in row.fees.items() if name in
            ChannelOrderIncome.FEE_FIELDS}
        itemised["other_fee"] = itemised.get("other_fee", Decimal(0)) + max(
            Decimal(0), fee - pph22 - sum(itemised.values(), Decimal(0)))
        income, _ = ChannelOrderIncome.objects.update_or_create(channel_order=channel_order,
            defaults={**{name: Decimal(0) for name in ChannelOrderIncome.FEE_FIELDS}, **itemised,
                "pph22": pph22, "net_released": row.net, "released_on": released_on})
        ready.setdefault(released_on, []).append((income, owed, returned, row, fee))
    tax_code = pph22_account(channel.store)
    for released_on, items in sorted(ready.items()):
        reference = _payout_reference(channel, released_on, [row.order_id for _, _, _, row, _ in items])
        data = {"paid_on": released_on, "lines": [{"number": row.line, "order": row.order_id,
            "amount": owed, "fee": fee, "returned": returned} for _, owed, returned, row, fee in items]}
        try:
            with transaction.atomic():
                payout, created = import_payout(channel.store, channel.platform, reference, data,
                    actor=actor, bank_account=bank_account,
                    fee_breakdown=_fee_breakdown([income for income, *_ in items], tax_code,
                        channel.platform))
                ChannelOrderIncome.objects.filter(pk__in=[income.pk for income, *_ in items]
                    ).update(payout_reference=reference)
        except PayoutImportError as error:
            summary["errors"].append(f"Pencairan {released_on:%d/%m/%Y}: {error}")
            continue
        summary["orders"] += len(items)
        if created:
            tax = sum((income.pph22 for income, *_ in items), Decimal(0))
            summary["payouts"] += 1
            summary["net"] += payout.net
            summary["fees"] += payout.fees - tax
            summary["pph22"] += tax
    return summary
