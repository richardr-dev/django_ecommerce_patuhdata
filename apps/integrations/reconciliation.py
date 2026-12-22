from decimal import Decimal

from django.db import transaction

from apps.orders.models import PaymentTransaction
from apps.orders.services import transition_order

from .models import OutboxEvent


def own_external_id(order, provider, external_id, kind="payment"):
    """The transaction key is unique per provider, not per company. A marketplace order number can turn up in two
    companies (the same shop's file uploaded into a second brand, a company installed again): the second company's
    payment gets the key ``<id>~<store id>`` instead of taking over the first company's row, which used to move that
    payment (with its journal entry and payout) into the other company's books."""
    from apps.shops import rls
    store_id = order.store_id
    with rls.system():      # the one question about other companies: is this key taken?
        taken = PaymentTransaction.objects.filter(provider=provider, external_id=external_id, kind=kind).exclude(
            order__store_id=store_id).exists()
    return f"{external_id}~{store_id}"[:160] if taken else external_id


@transaction.atomic
def confirm_payment(order, *, provider, external_id, amount, currency, payload,
        provider_payment_id="", note):
    """Record a gateway-confirmed payment on a locked order.

    Returns "" when the order was (or already is) paid, otherwise the mismatch reason. A wrong
    amount/currency is recorded as a failed transaction; a correct payment that arrives after the
    order left ``pending`` (for example after expiry) is kept as an unreconciled success so finance
    can refund it.
    """
    amount = Decimal(str(amount))
    mismatch = "" if amount == order.total and currency == "IDR" else "Amount or currency mismatch"
    state_mismatch = order.status not in {"pending", "paid"}
    if state_mismatch and not mismatch:
        mismatch = f"Order status {order.status} cannot accept payment"
    external_id = own_external_id(order, provider, external_id)
    PaymentTransaction.objects.update_or_create(provider=provider, external_id=external_id,
        kind="payment", defaults={"order": order,
            "status": "failed" if mismatch and not state_mismatch else "succeeded",
            "provider_payment_id": provider_payment_id, "amount": amount, "currency": currency or "IDR",
            "reconciled": not mismatch, "mismatch_reason": mismatch, "payload": payload})
    if mismatch:
        return mismatch
    if order.status == "pending":
        transition_order(order, "paid", note=note)
        OutboxEvent.objects.create(store=order.store, topic="payment.received",
            aggregate_id=str(order.id), payload={"order_id": str(order.id),
                "phone": order.phone, "total": str(order.total)})
    return ""
