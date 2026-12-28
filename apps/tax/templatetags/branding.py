from django import template

from apps.tax import branding

register = template.Library()


@register.simple_tag
def brand(store, invoice=None):
    """{% brand merchant_store invoice as b %} gives b.logo_url, b.footer, b.name …"""
    from apps.shops import currency
    currency.activate(getattr(store, "currency", None))  # buyer documents print in the seller's currency
    return branding.brand(store, invoice)


@register.simple_tag
def pay_banks(invoice, brand):
    """The accounts to transfer to, printed on an invoice that still has to be paid. An account number the store already
    typed in its footer is not printed twice."""
    from apps.accounting.models import BankAccount
    if invoice.is_settled or invoice.status == invoice.STATUS_VOID:
        return []
    typed = "".join(c for c in brand.footer or "" if c.isdigit())
    accounts = BankAccount.objects.filter(store=invoice.store, is_active=True).exclude(account_number="").order_by("created_at")
    return [a for a in accounts if "".join(c for c in a.account_number if c.isdigit()) not in typed]
