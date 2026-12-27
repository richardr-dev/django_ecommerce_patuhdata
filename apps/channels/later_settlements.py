"""Settlements of an order beyond its normal release: a refund taken back after the payout, a fee corrected later, a
shipping charge on a cancelled order.

Piutang marketplace (1300) of one order = its sale (zero once the sale was taken back) − returns credited "dipotong dari
pencairan" − what its settlements already cleared (``open_amounts``). A later settlement is booked by itself only when it
is explained to the rupiah: what it clears − the money moved = the fees the report names. What it clears is all of the
open amount, the refund the report states, or nothing (a fee only). Anything else waits for a person, who records the
return or enters it in Selisih & klaim.

Worked example (``tests/test_later_settlements.py``): sold 100.000, released 90.000 (commission 10.000). The buyer then
returns 30.000 and the marketplace takes 27.000 back, giving 3.000 commission back:
    credit note  Retur 30.000 / Piutang marketplace 30.000
    settlement   Piutang marketplace 30.000 / Saldo 27.000, Komisi 3.000
"""
import hashlib
from collections import defaultdict
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Sum

from . import settlement_lines
from .models import ChannelOrder, ChannelOrderIncome, LaterSettlement

ZERO = Decimal(0)
NOT_SALES = {"cancelled", "returned", "refunded"}


def first_net(income):
    """What the order's normal release was, without the later settlements added since."""
    return income.net_released - sum((s.net_released for s in income.settlements.all()), ZERO)


def is_booked(income, row):
    """Is this row of a report one of the order's settlements already?"""
    return row.net == first_net(income) or any(s.net_released == row.net and s.released_on == row.released_on
        for s in income.settlements.all())


def open_amounts(store, order_ids):
    """``{order id: open amount on 1300}`` of marketplace orders, a fixed number of queries."""
    from apps.accounting.models import JournalEntry, PayoutLine
    from apps.orders.models import PaymentTransaction
    from apps.tax.models import CreditNote
    order_ids = list(order_ids)
    orders = list(ChannelOrder.objects.filter(channel__store=store, order_id__in=order_ids).values_list(
        "order_id", "channel__platform", "order__status"))
    platform = {order_id: code for order_id, code, _status in orders}
    status = {order_id: value for order_id, _code, value in orders}
    payments = {}
    for pk, order_id, provider, amount in PaymentTransaction.objects.filter(order_id__in=list(platform), kind="payment",
            status="succeeded").order_by("-pk").values_list("pk", "order_id", "provider", "amount"):
        if provider == platform[order_id]:
            payments[order_id] = (pk, amount)
    entries = defaultdict(set)
    for source_id, superseded in JournalEntry.objects.filter(store=store, source_type="payment",
            source_id__in=[str(pk) for pk, _amount in payments.values()]).values_list("source_id", "superseded"):
        entries[source_id].add(superseded)
    result = {}
    for order_id, (pk, amount) in payments.items():
        posted = entries.get(str(pk))
        # Reversed with the sale: nothing is owed for it. Not posted yet: it will be, unless the order is no sale.
        standing = False in posted if posted else status[order_id] not in NOT_SALES
        result[order_id] = amount if standing else ZERO
    for order_id in platform:
        result.setdefault(order_id, ZERO)
    for order_id, total in CreditNote.objects.filter(invoice__order_id__in=list(platform),
            excess_action=CreditNote.EXCESS_PLATFORM).exclude(status=CreditNote.STATUS_VOID).values_list(
            "invoice__order_id").annotate(total=Sum("total")):
        result[order_id] -= total
    for order_id, total in PayoutLine.objects.filter(payment_id__in=[pk for pk, _amount in payments.values()]
            ).values_list("payment__order_id").annotate(total=Sum("amount")):
        result[order_id] -= total
    for order_id, total in LaterSettlement.objects.filter(income__channel_order__order_id__in=list(platform)
            ).values_list("income__channel_order__order_id").annotate(total=Sum("amount")):
        result[order_id] -= total
    return result


def after_payout(store, channel=None):
    """``{order id: amount}`` still open on orders whose release is booked: mostly returns credited after the payout that
    the marketplace has not taken back yet (negative)."""
    found = ChannelOrder.objects.filter(channel__store=store, income__isnull=False).exclude(income__payout_reference="")
    if channel is not None:
        found = found.filter(channel=channel)
    return {order_id: amount for order_id, amount in open_amounts(store, _touched(found)).items() if amount}


def _touched(orders):
    """Of these orders, the only ones whose open amount can differ from the plain "paid, then released" case."""
    from django.db.models import Q

    from apps.tax.models import CreditNote
    credited = CreditNote.objects.filter(excess_action=CreditNote.EXCESS_PLATFORM).exclude(
        status=CreditNote.STATUS_VOID).values("invoice__order_id")
    return orders.filter(Q(order__status__in=NOT_SALES) | Q(income__settlements__isnull=False) |
        Q(order_id__in=credited)).values_list("order_id", flat=True).distinct()


def correction(store):
    """What ``payouts.outstanding_by_provider`` (every payment without a payout, at its full amount) leaves out: returns
    credited before the payout, sales taken back, and what is open after one. Added to it, the 1300 control ties."""
    from apps.orders.models import PaymentTransaction
    ids = list(_touched(ChannelOrder.objects.filter(channel__store=store)))
    if not ids:
        return ZERO
    platform = dict(ChannelOrder.objects.filter(order_id__in=ids).values_list("order_id", "channel__platform"))
    counted = sum((amount for order_id, provider, amount in PaymentTransaction.objects.filter(order_id__in=ids,
        kind="payment", status="succeeded", payout_line__isnull=True).values_list("order_id", "provider", "amount")
        if provider == platform[order_id]), ZERO)
    return sum(open_amounts(store, ids).values(), ZERO) - counted


def named(row):
    """The fees a report names, both ways they add up: by line (names nobody knows left out) and by category."""
    by_line = sum((line[2] for line in row.lines if line[1] != settlement_lines.UNKNOWN), ZERO)
    return {by_line, sum(row.fees.values(), ZERO)}


def explained(row, candidates):
    """The first amount cleared that, with the named fees, explains the money moved to the rupiah; else None."""
    for amount in candidates:
        if any(abs(amount - row.net - kept) <= 1 for kept in named(row)):
            return amount
    return None


def clears(row, open_amount):
    """What a later settlement clears on 1300, or None when a person has to say."""
    candidates = [open_amount]
    if row.refund and open_amount <= 1 - row.refund:
        candidates.append(-row.refund)
    return explained(row, [*candidates, ZERO])


def figures(row, amount):
    """The fee fields, PPh 22 and lines of a settlement that clears ``amount``; net + fees + PPh 22 = amount, always."""
    pph22 = row.fees.get("pph22", ZERO)
    fees = {name: value for name, value in row.fees.items() if name in ChannelOrderIncome.FEE_FIELDS}
    rest = amount - row.net - pph22 - sum(fees.values(), ZERO)
    fees["other_fee"] = fees.get("other_fee", ZERO) + rest
    lines = [line for line in row.lines if line[1] != settlement_lines.UNKNOWN]
    return {name: value for name, value in fees.items() if value}, pph22, lines


def in_wallet_history(channel, row):
    """Was this money already booked from the shop's balance history? ``True``, ``False``, or ``None``: an entry of that
    day and amount exists but does not name the order."""
    from apps.accounting.models import CashTransaction as Txn
    if channel.payout_bank_account_id is None:
        return False
    texts = list(Txn.objects.filter(store=channel.store, bank_account_id=channel.payout_bank_account_id, voided=False,
        reference__startswith="mw-", date=row.released_on, total=abs(row.net),
        kind=Txn.RECEIVE if row.net > 0 else Txn.SPEND).values_list("description", flat=True))
    if any(row.order_id in text for text in texts):
        return True
    return None if texts else False


def _reference(channel, day, items):
    text = ",".join(sorted(f"{row.order_id}|{row.net}" for _co, row, _amount in items))
    return f"{channel.platform}-{channel.id}-{day:%Y%m%d}-L{hashlib.sha1(text.encode()).hexdigest()[:6]}"


@transaction.atomic
def book(channel, day, items, *, breakdown, actor=None, bank_account=None):
    """One payout for the later settlements of one day, ``items`` = ``[(channel order, row, amount cleared)]``. Adds each
    to its order's income and returns ``(payout, [LaterSettlement])``."""
    from apps.accounting.ledger import post_payout
    from apps.accounting.models import Payout
    from apps.accounting.payouts import PayoutImportError
    made = [(channel_order, row, amount, *figures(row, amount)) for channel_order, row, amount in items]
    gross = sum((amount for _co, _row, amount in items), ZERO)
    net = sum((row.net for _co, row, _amount in items), ZERO)
    try:
        with transaction.atomic():
            payout = Payout.objects.create(store=channel.store, provider=channel.platform, paid_on=day, gross=gross,
                reference=_reference(channel, day, items), fees=gross - net, net=net, bank_account=bank_account,
                created_by=actor, fee_breakdown={})
            settlements = []
            for channel_order, row, amount, fees, pph22, lines in made:
                income, _new = ChannelOrderIncome.objects.get_or_create(channel_order=channel_order, defaults={
                    "net_released": ZERO, "released_on": day, "payout_reference": payout.reference, "lines": []})
                income = ChannelOrderIncome.objects.select_for_update().get(pk=income.pk)
                if income.lines is None:      # settled before lines were kept: name its fees by kind, then add
                    income.lines = settlement_lines.pack(settlement_lines.of(income)[0])
                for name, value in fees.items():
                    setattr(income, name, getattr(income, name) + value)
                income.pph22 += pph22
                income.net_released += row.net
                income.lines = settlement_lines.pack([*settlement_lines.of(income)[0],
                    *(settlement_lines.Line(*line) for line in lines)])
                income.save()
                settlements.append(LaterSettlement.objects.create(income=income, payout=payout, released_on=day,
                    amount=amount, net_released=row.net, pph22=pph22,
                    fees={name: str(value) for name, value in fees.items()},
                    lines=settlement_lines.pack([settlement_lines.Line(*line) for line in lines])))
            payout.fee_breakdown = {code: str(value) for code, value in breakdown(settlements).items()}
            payout.save(update_fields=["fee_breakdown"])
            post_payout(payout)
    except IntegrityError as error:         # the same settlement booked by another upload at the same moment
        raise PayoutImportError("penyelesaian ini bentrok dengan impor lain; coba lagi.") from error
    return payout, settlements


def moved(start, end, **shops):
    """``[(sign, settlement)]`` to add to figures read from ``ChannelOrderIncome`` by release day: an order's income holds
    its later settlements too, but each belongs to its own day. ``shops`` filters on ``channel_order__channel``."""
    where = {f"income__channel_order__channel{key}": value for key, value in shops.items()}
    found = LaterSettlement.objects.filter(**where).select_related("income__channel_order__channel")
    return [(1, s) for s in found.filter(released_on__range=(start, end))] + [
        (-1, s) for s in found.filter(income__released_on__range=(start, end))]
