"""A marketplace sale typed in from a sales sheet: what the marketplace kept (its cut and the ongkir it took off
the payout) is a cost against Piutang marketplace, never a discount on the sale. See ``MarketplaceSaleCost``."""
import logging
from decimal import Decimal

from django.db import transaction

from apps.accounting.ledger import (
    FEE_ACCOUNTS,
    MARKETPLACE,
    LedgerError,
    post_entry,
    register_backlog,
    reverse_source,
    unposted,
)

from .models import Invoice, MarketplaceSaleCost

logger = logging.getLogger(__name__)
SOURCE = "mp_sale_cost"
FEE_ACCOUNT = FEE_ACCOUNTS["commission"]   # 6110 Komisi marketplace
SHIPPING_ACCOUNT = "6700"                  # Transportasi & ongkos kirim


def record(invoice, *, fee, shipping, actor=None):
    """Keep and book what the marketplace kept from ``invoice``. Nothing when both are zero."""
    fee, shipping = max(Decimal(fee), Decimal(0)), max(Decimal(shipping), Decimal(0))
    if not fee and not shipping:
        return None
    cost = MarketplaceSaleCost.objects.create(invoice=invoice, fee=fee, shipping=shipping, date=invoice.issued_on)
    post(cost, strict=True, actor=actor)
    return cost


def post(cost, *, strict=False, actor=None):
    invoice = cost.invoice
    amounts = {MARKETPLACE: -cost.total}
    if cost.fee:
        amounts[FEE_ACCOUNT] = cost.fee
    if cost.shipping:
        amounts[SHIPPING_ACCOUNT] = amounts.get(SHIPPING_ACCOUNT, Decimal(0)) + cost.shipping
    return post_entry(invoice.store, date=cost.date, memo=f"Potongan marketplace {invoice.number}",
        amounts=amounts, source=(SOURCE, cost.pk), strict=strict, actor=actor)


def reverse_for(invoice, *, actor=None, memo=""):
    cost = MarketplaceSaleCost.objects.filter(invoice=invoice).first()
    if cost:
        reverse_source(invoice.store, SOURCE, cost.pk, actor=actor, memo=memo)


@register_backlog
def post_unposted_marketplace_costs(limit=200):
    costs = MarketplaceSaleCost.objects.exclude(invoice__status=Invoice.STATUS_VOID).select_related("invoice")
    posted = 0
    for cost in list(unposted(costs, SOURCE))[:limit]:
        try:
            with transaction.atomic():
                if post(cost):
                    posted += 1
        except LedgerError:
            logger.exception("ledger posting failed for marketplace sale cost %s", cost.pk)
    return posted


def owed_on_invoices(store):
    """What marketplaces still owe for invoices paid "through the marketplace" outside an imported order file (a
    sales sheet, or an invoice typed in as paid on Shopee): those payments, less what the marketplace kept, less
    returns taken off the payout, less money received against Piutang marketplace in Kas & bank (a receipt
    credits 1300, a payment back debits it). Added to the payouts still to come in the 1300 control."""
    from django.db.models import Sum

    from apps.accounting.models import CashTransaction, CashTransactionLine

    from .models import CreditNote, InvoicePayment

    live = Invoice.objects.filter(store=store).exclude(status=Invoice.STATUS_VOID)
    paid = InvoicePayment.objects.filter(invoice__in=live, method=InvoicePayment.METHOD_MARKETPLACE).aggregate(
        total=Sum("amount", default=0))["total"]
    if not paid:
        return Decimal(0)
    kept = sum((cost.total for cost in MarketplaceSaleCost.objects.filter(invoice__in=live)), Decimal(0))
    returned = CreditNote.objects.filter(invoice__in=live.filter(payments__method=InvoicePayment.METHOD_MARKETPLACE
        ).distinct(), excess_action=CreditNote.EXCESS_PLATFORM).exclude(status=CreditNote.STATUS_VOID).aggregate(
        total=Sum("total", default=0))["total"]
    lines = CashTransactionLine.objects.filter(transaction__store=store, transaction__voided=False,
        account__code=MARKETPLACE)
    received = lines.filter(transaction__kind=CashTransaction.RECEIVE).aggregate(total=Sum("amount", default=0))["total"]
    paid_back = lines.filter(transaction__kind=CashTransaction.SPEND).aggregate(total=Sum("amount", default=0))["total"]
    return paid - kept - returned - received + paid_back


# ── Pencairan for sales typed in from a sheet (no order file, so no imported payout) ──

LABELS = {"shopee": "Shopee", "tokopedia": "Tokopedia", "tiktok_shop": "TikTok Shop", "lazada": "Lazada"}


def owed_by_marketplace(store):
    """Per marketplace, for invoices paid "through the marketplace" outside an order file: what was sold, what it
    kept (fee + ongkir), what was returned off the payout, what has been received (Kas & bank receipts on 1300
    whose contact is the marketplace's name, as ``receive`` records them) and what is still owed."""
    from django.db.models import Sum

    from apps.accounting.models import CashTransaction, CashTransactionLine

    from .models import CreditNote, InvoicePayment

    live = Invoice.objects.filter(store=store).exclude(status=Invoice.STATUS_VOID)
    out = []
    for code, label in LABELS.items():
        mine = live.filter(order__channel=code, payments__method=InvoicePayment.METHOD_MARKETPLACE).distinct()
        sold = InvoicePayment.objects.filter(invoice__in=mine, method=InvoicePayment.METHOD_MARKETPLACE).aggregate(
            total=Sum("amount", default=0))["total"]
        if not sold:
            continue
        kept = sum((cost.total for cost in MarketplaceSaleCost.objects.filter(invoice__in=mine)), Decimal(0))
        returned = CreditNote.objects.filter(invoice__in=mine, excess_action=CreditNote.EXCESS_PLATFORM).exclude(
            status=CreditNote.STATUS_VOID).aggregate(total=Sum("total", default=0))["total"]
        lines = CashTransactionLine.objects.filter(transaction__store=store, transaction__voided=False,
            transaction__contact__iexact=label, account__code=MARKETPLACE)
        received = (lines.filter(transaction__kind=CashTransaction.RECEIVE).aggregate(t=Sum("amount", default=0))["t"]
            - lines.filter(transaction__kind=CashTransaction.SPEND).aggregate(t=Sum("amount", default=0))["t"])
        out.append({"code": code, "label": label, "invoices": mine.count(), "sold": sold, "kept": kept,
            "returned": returned, "received": received, "owed": sold - kept - returned - received})
    return out


def receive(store, *, marketplace, amount, date, bank_account, reference="", actor=None):
    """Money a marketplace paid out for sheet sales: Bank / Piutang marketplace 1300, a Kas & bank receipt with
    the marketplace as contact (so ``owed_by_marketplace`` counts it). Refuses more than is owed."""
    from apps.accounting.bank import record_cash_transaction
    from apps.accounting.models import CashTransaction

    from .services import InvoiceError
    label = LABELS.get(marketplace)
    if label is None:
        raise InvoiceError("Pilih marketplace.")
    amount = Decimal(amount or 0)
    if amount <= 0:
        raise InvoiceError("Isi jumlah dana cair.")
    if bank_account is None or bank_account.store_id != store.pk:
        raise InvoiceError("Pilih rekening penerima.")
    row = next((r for r in owed_by_marketplace(store) if r["code"] == marketplace), None)
    if row is None or amount > row["owed"]:
        owed = row["owed"] if row else Decimal(0)
        raise InvoiceError(f"Dana cair melebihi yang masih harus dibayar {label} ({owed:,.0f}).".replace(",", "."))
    return record_cash_transaction(store, kind=CashTransaction.RECEIVE, bank_account=bank_account, date=date,
        lines=[(MARKETPLACE, f"Pencairan {label}", amount)], contact=label, reference=reference[:120],
        description=f"Pencairan {label} (penjualan dari Excel)", actor=actor)
