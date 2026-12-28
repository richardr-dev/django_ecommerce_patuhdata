"""Invoices, payment reminders and quotes by email (what a buyer gets in the inbox).

One layout for all three (``templates/emails/document.html``, with the same words as plain text): who sends it, the
message, the number, the dates, the amount, one button to the buyer link, and the accounts to transfer to. An invoice
carries its PDF, the same sheet as the screen and the print. The mail leaves from the platform's verified address under
the seller's name, and the buyer's reply goes to the seller."""
import logging
import re
from email.utils import formataddr, parseaddr
from urllib.parse import urljoin

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils import timezone

from apps.shops import currency
from apps.shops.dates import tgl

from . import branding, sharing
from .models import Invoice

logger = logging.getLogger(__name__)
ADDRESS = re.compile(r"[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\"]+")
MAX_TO = 5          # a buyer and a few colleagues; this is not a mailing list
MAX_MESSAGE = 1500


def addresses(text):
    """The addresses typed in one box, separated by comma, semicolon or space."""
    found = list(dict.fromkeys(part for part in re.split(r"[,;\s]+", (text or "").strip()) if part))
    if not found or any(not ADDRESS.fullmatch(part) or len(part) > 254 for part in found):
        raise sharing.ShareError("Masukkan alamat email yang valid.")
    if len(found) > MAX_TO:
        raise sharing.ShareError(f"Paling banyak {MAX_TO} alamat email sekali kirim.")
    return found


def reply_address(store, user=None):
    """Where the buyer's reply goes: the company's contact email, else the person who sends it."""
    return (store.support_email or getattr(user, "email", "") or "").strip()


def _one_line(text):
    return " ".join(str(text or "").split())


def _sender(name):
    """The platform's own (verified) address, shown under the seller's name."""
    return formataddr((_one_line(name), parseaddr(settings.DEFAULT_FROM_EMAIL)[1]))


def _deliver(*, seller, subject, context, to, reply_to="", copy_to="", pdf=None):
    body = render_to_string("emails/document.txt", context)
    message = EmailMultiAlternatives(subject=_one_line(subject), body=body, from_email=_sender(seller), to=to,
        bcc=[copy_to] if copy_to and copy_to not in to else [], reply_to=[reply_to] if reply_to else [])
    message.attach_alternative(render_to_string("emails/document.html", context), "text/html")
    if pdf:
        message.attach(*pdf, "application/pdf")
    try:
        sent = message.send(fail_silently=False)
    except Exception as error:
        logger.exception("Document email not sent")
        raise sharing.ShareError("Email belum terkirim karena layanan email sedang bermasalah. Coba lagi sebentar "
            "lagi, atau kirim lewat WhatsApp.") from error
    if not sent:
        raise sharing.ShareError("Email tidak terkirim: alamat ini tidak bisa menerima email.")


def _amount(invoice, value):
    from .foreign_sales import foreign_open
    if invoice.currency and invoice.foreign_total and value > 0:
        return currency.get(invoice.currency).format(foreign_open(invoice))
    return currency.for_store(invoice.store).format(value)


def _days_late(invoice, due):
    today = timezone.localdate()
    return (today - invoice.due_date).days if due > 0 and invoice.due_date and invoice.due_date < today else 0


def default_message(invoice, due):
    """The words above the figures, ready to change before sending. The figures, link and accounts follow by themselves."""
    late = _days_late(invoice, due)
    if due <= 0:
        text = f"Terima kasih, pembayaran invoice {invoice.number} sudah kami terima. Invoice terlampir untuk arsip Anda."
    elif late:
        text = (f"Kami mengingatkan invoice {invoice.number} sudah lewat jatuh tempo {late} hari. "
            "Bila sudah dibayar, mohon kirim bukti transfernya.")
    else:
        text = f"Berikut invoice {invoice.number} dari {invoice.seller_name}. Invoice lengkap terlampir dalam PDF."
    return f"Halo {invoice.buyer_name},\n\n{text}\n\nTerima kasih."


def invoice_file(invoice):
    from .paper import invoice_pdf
    return re.sub(r"[^\w.-]+", "-", f"Invoice-{invoice.number}") + ".pdf", invoice_pdf(invoice)


def _invoice_context(invoice, url, due, message):
    from . import online_pay
    from .templatetags.branding import pay_banks
    look = branding.brand(invoice.store, invoice)
    late = _days_late(invoice, due)
    rows = [("Nomor invoice", invoice.number), ("Tanggal", tgl(invoice.issued_on))]
    if invoice.due_date and due > 0:
        rows.append(("Jatuh tempo", tgl(invoice.due_date) + (f" (lewat {late} hari)" if late else "")))
    online = due > 0 and online_pay.offered(invoice.store)
    return {"seller": invoice.seller_name, "address": look.address, "phone": invoice.store.support_phone,
        "logo": urljoin(url, look.logo_url) if look.logo_url else "", "message": message, "rows": rows, "late": bool(late),
        "amount_label": "Sisa tagihan" if due > 0 else "Lunas", "amount": _amount(invoice, due if due > 0 else invoice.total),
        "button": "Lihat dan bayar invoice" if online else "Lihat invoice", "url": url,
        "banks": pay_banks(invoice, look), "footer": look.footer if due > 0 else "", "attached": True}


def send_invoice(invoice, url, to, *, message="", user=None, copy_to="", subject=""):
    """Email the invoice with its PDF. Returns the addresses it went to."""
    if invoice.status in {Invoice.STATUS_DRAFT, Invoice.STATUS_VOID}:
        raise sharing.ShareError("Invoice draft atau yang dibatalkan tidak bisa dikirim ke pembeli.")
    to, due = addresses(to), invoice.amount_due
    message = (message or "").strip()[:MAX_MESSAGE] or default_message(invoice, due)
    word = "Pengingat invoice" if _days_late(invoice, due) else "Invoice"
    _deliver(seller=invoice.seller_name, to=to, reply_to=reply_address(invoice.store, user), copy_to=copy_to,
        subject=subject or f"{word} {invoice.number} dari {invoice.seller_name}",
        context=_invoice_context(invoice, url, due, message), pdf=invoice_file(invoice))
    sharing.mark_sent(invoice)
    return to


def quote_message(quote):
    return (f"Halo {quote.buyer_name},\n\nBerikut penawaran {quote.number} dari {branding.brand(quote.store).name}. "
        "Lihat rinciannya dan beri jawaban lewat tombol di bawah.\n\nTerima kasih.")


def send_quote(quote, url, to, *, note="", user=None):
    """Email the quote's link. The buyer agrees to it or declines on that page."""
    to = addresses(to)
    look = branding.brand(quote.store)
    rows = [("Nomor penawaran", quote.number), ("Tanggal", tgl(quote.issued_on))]
    if quote.valid_until:
        rows.append(("Berlaku sampai", tgl(quote.valid_until)))
    message = (note or "").strip()[:MAX_MESSAGE] or quote_message(quote)
    _deliver(seller=look.name, to=to, reply_to=reply_address(quote.store, user),
        subject=f"Penawaran {quote.number} dari {look.name}", context={"seller": look.name, "address": look.address,
            "phone": quote.store.support_phone, "logo": urljoin(url, look.logo_url) if look.logo_url else "",
            "message": message, "rows": rows, "amount_label": "Total penawaran",
            "amount": currency.for_store(quote.store).format(quote.total), "button": "Lihat dan jawab penawaran",
            "url": url})
    sharing.mark_quote_sent(quote)
    return to
