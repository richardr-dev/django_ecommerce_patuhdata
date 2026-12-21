"""The page a buyer opens from the link they were sent. No login; the token is the key."""
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from apps.accounting.models import BankAccount
from apps.tax.models import CreditNote, Invoice, InvoicePayment

from . import online_pay, sharing


def _invoice(token):
    if len(token) < 20:
        raise Http404
    invoice = Invoice.objects.filter(public_token=token).exclude(status=Invoice.STATUS_DRAFT) \
        .select_related("store", "order").first()
    if invoice is None:
        raise Http404
    return invoice


def public_invoice(request, token):
    invoice = _invoice(token)
    online = {"offered": online_pay.offered(invoice.store), "state": "", "error": request.GET.get("gagal") == "1"}
    if request.GET.get("bayar") == "1":   # back from the gateway: settle now if the notification is late
        latest = invoice.pay_links.first()
        online["state"] = online_pay.refresh(latest) if latest else ""
        invoice.refresh_from_db()
    # The seller opening their own link while logged in does not count as the buyer viewing it.
    if not request.user.is_authenticated:
        sharing.record_view(invoice)
    paid = sum(p.amount for p in InvoicePayment.objects.filter(invoice=invoice))
    credited = sum(n.applied for n in CreditNote.objects.filter(invoice=invoice).exclude(
        status=CreditNote.STATUS_VOID))
    due = max(invoice.total - paid - credited, 0) if invoice.status != Invoice.STATUS_VOID else 0
    banks = BankAccount.objects.filter(store=invoice.store, is_active=True).exclude(
        account_number="").order_by("created_at")
    response = render(request, "tax/public_invoice.html", {"invoice": invoice, "items": invoice.items.all(),
        "paid": paid, "credited": credited, "due": due, "banks": banks,
        "settled": due <= 0 and invoice.status != Invoice.STATUS_VOID, "online": online,
        "online_amount": online_pay.payable(invoice) if online["offered"] else 0})
    response["Cache-Control"] = "private, no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@require_POST
def public_invoice_pay(request, token):
    """"Bayar online": open (or reuse) the gateway's checkout for what is due and send the buyer there."""
    invoice = _invoice(token)
    back = request.build_absolute_uri(f"/i/{token}/?bayar=1")
    try:
        link = online_pay.start(invoice, return_url=back)
    except online_pay.PayError:
        return redirect(f"/i/{token}/?gagal=1")
    return redirect(link.checkout_url)
