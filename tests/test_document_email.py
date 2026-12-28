"""Invoices, reminders and quotes by email: the layout, the PDF, who it is from, and what happens when it fails."""
import datetime
from unittest import mock

from django.core import mail
from django.test import override_settings
from django.urls import reverse
from test_sales_docs import Base

from apps.accounting import bank
from apps.shops.models import AuditLog
from apps.tax import mailing, sharing
from apps.tax.models import Invoice


@override_settings(DEFAULT_FROM_EMAIL="Platform <kirim@platform.test>")
class DocumentEmailTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.inv = self.invoice(kabel=2, credit=True, due_days=14)
        self.url = reverse("merchant-invoice-email", args=[self.inv.pk])

    def send(self, **data):
        return self.client.post(self.url, {"to": "budi@toko.id", **data}, follow=True)

    def test_the_buyer_gets_the_invoice_with_its_pdf_from_the_seller(self):
        account = bank.bank_accounts(self.store)[0]
        account.bank_name, account.account_number = "BCA", "123-456-7890"
        account.save()
        self.store.support_email = "sales@penjual.id"
        self.store.save(update_fields=["support_email"])
        self.send(note="Halo Budi,\n\nSilakan dicek.")
        message = mail.outbox[0]
        self.assertEqual(message.from_email, f"{self.inv.seller_name} <kirim@platform.test>")
        self.assertEqual(message.reply_to, ["sales@penjual.id"])
        self.assertEqual(message.subject, f"Invoice {self.inv.number} dari {self.inv.seller_name}")
        name, content, kind = message.attachments[0]
        self.assertEqual((name.endswith(".pdf"), content[:4], kind), (True, b"%PDF", "application/pdf"))
        html = message.alternatives[0][0]
        for text in (message.body, html):
            for part in ("Silakan dicek.", self.inv.number, "Rp222.000", "/i/", "123-456-7890", "Sisa tagihan"):
                self.assertIn(part, text)

    def test_several_addresses_and_a_copy_to_the_sender(self):
        self.owner.email = "owner@penjual.id"
        self.owner.save(update_fields=["email"])
        self.send(to="a@toko.id; b@toko.id, a@toko.id", copy="1")
        self.assertEqual((mail.outbox[0].to, mail.outbox[0].bcc), (["a@toko.id", "b@toko.id"], ["owner@penjual.id"]))
        self.send(to=",".join(f"x{n}@toko.id" for n in range(6)))
        self.assertEqual(len(mail.outbox), 1)                       # more than five is refused

    def test_a_double_click_sends_one_email(self):
        self.send(idem="k1")
        self.assertContains(self.send(idem="k1"), "Email ini sudah dikirim")
        self.assertEqual(len(mail.outbox), 1)

    def test_history_names_the_sending_without_the_full_address(self):
        page = self.send()
        row = AuditLog.objects.get(action="invoice.sent")
        self.assertEqual((row.details["channel"], row.details["to"]), ("email", "b•••@toko.id"))
        self.assertContains(page, "Lewat email ke b•••@toko.id")

    def test_a_mail_service_that_fails_is_told_in_words_and_nothing_is_marked_sent(self):
        with mock.patch("django.core.mail.EmailMultiAlternatives.send", side_effect=RuntimeError("HTTP 401 secret")), \
                self.assertLogs("apps.tax.mailing", "ERROR"):
            page = self.send(idem="k2")
        self.assertContains(page, "Email belum terkirim")
        self.assertNotContains(page, "secret")
        self.inv.refresh_from_db()
        self.assertIsNone(self.inv.sent_at)
        self.send(idem="k2")                                        # the same window can be sent again
        self.assertEqual(len(mail.outbox), 1)

    def test_an_address_that_receives_nothing_is_not_marked_sent(self):
        with mock.patch("django.core.mail.EmailMultiAlternatives.send", return_value=0):
            self.assertContains(self.send(), "tidak bisa menerima email")
        self.inv.refresh_from_db()
        self.assertIsNone(self.inv.sent_at)

    def test_draft_and_void_invoices_are_not_sent(self):
        for status in (Invoice.STATUS_DRAFT, Invoice.STATUS_VOID):
            Invoice.objects.filter(pk=self.inv.pk).update(status=status)
            self.send()
        self.assertEqual(mail.outbox, [])

    def test_a_late_invoice_goes_out_as_a_reminder_and_a_paid_one_as_thanks(self):
        Invoice.objects.filter(pk=self.inv.pk).update(due_date=self.today - datetime.timedelta(days=5))
        self.send()
        self.assertTrue(mail.outbox[0].subject.startswith("Pengingat invoice"))
        self.assertIn("lewat 5 hari", mail.outbox[0].body)
        paid = self.invoice(kabel=1, credit=False)
        self.client.post(reverse("merchant-invoice-email", args=[paid.pk]), {"to": "budi@toko.id"})
        self.assertIn("sudah kami terima", mail.outbox[1].body)
        self.assertIn("Lunas: Rp111.000", mail.outbox[1].body)
        self.assertNotIn("Transfer ke rekening", mail.outbox[1].body)

    def test_a_buyers_name_cannot_add_markup_or_headers(self):
        Invoice.objects.filter(pk=self.inv.pk).update(buyer_name="<b>Budi</b>", seller_name="Toko\nBcc: x@y.id")
        self.inv.refresh_from_db()
        mailing.send_invoice(self.inv, "https://x.id/i/t/", "budi@toko.id")
        self.assertNotIn("<b>Budi</b>", mail.outbox[0].alternatives[0][0])
        self.assertNotIn("\n", mail.outbox[0].subject + mail.outbox[0].from_email)

    def test_save_and_send_opens_the_window_filled_in(self):
        page = self.client.get(reverse("merchant-invoice-detail", args=[self.inv.pk]) + "?kirim=1")
        self.assertContains(page, 'id="mail-dialog"')
        self.assertContains(page, "data-autoopen")
        self.assertContains(page, f"Berikut invoice {self.inv.number}")
        self.assertContains(self.client.get(reverse("merchant-invoice-new")), 'name="next" value="send"')
        response = self.client.post(reverse("merchant-invoice-new"), {"buyer_name": "Ani", "next": "send",
            "issued_on": self.today.isoformat(), "payment_status": "credit", "channel": "manual",
            "product[]": [str(self.kabel.pk)], "description[]": [""], "qty[]": ["1"], "unit_price[]": ["100000"],
            "line_discount[]": [""], "unit[]": [""], "note[]": [""], "code[]": [""]})
        self.assertEqual(response.url, reverse("merchant-invoice-detail",
            args=[Invoice.objects.latest("created_at").pk]) + "?kirim=1")

    def test_the_pdf_shows_the_buyers_address_in_full(self):
        Invoice.objects.filter(pk=self.inv.pk).update(buyer_address="Jl. Merdeka 5")
        self.inv.refresh_from_db()
        with mock.patch("weasyprint.HTML") as html:
            html.return_value.render.return_value.pages = [1]
            html.return_value.render.return_value.write_pdf.return_value = b"%PDF"
            mailing.invoice_file(self.inv)
        self.assertIn("Jl. Merdeka 5", html.call_args.kwargs["string"])
        self.assertTrue(sharing.ensure_token(self.inv))
