"""Bayar online (tax/online_pay.py): a buyer pays a sales invoice from its link through the company's own DOKU
account; DOKU's signed notification (or the buyer coming back) records it once into "Saldo DOKU".

Worked example: invoice Kabel 1 x Rp100.000 + PPN 11% = Rp111.000. The buyer pays Rp111.000 on DOKU's page →
one receipt (method online) into Saldo DOKU, invoice Lunas, Piutang usaha 0, Saldo DOKU Rp111.000. The same
notification again changes nothing. DOKU never called: the provider's two calls are stubbed."""
import json
import uuid
from decimal import Decimal
from unittest import mock

from django.test import Client, override_settings
from test_sales_docs import Base, balance

from apps.accounting.ledger import RECEIVABLE
from apps.integrations.models import StorePaymentSettings
from apps.integrations.payments import DokuPaymentProvider, PaymentStatus, doku_signature
from apps.tax import online_pay, sharing
from apps.tax.models import Invoice, InvoicePayLink, InvoicePayment


class OnlinePayTests(Base):
    def setUp(self):
        super().setUp()
        self.account = StorePaymentSettings.objects.create(store=self.store, gateway="doku",
            doku_client_id="BRN-0001", invoice_online_pay=True)
        self.account.secret_key = "SK-test"
        self.account.save()
        self.invoice_ = self.invoice(kabel=1)
        self.token = sharing.ensure_token(self.invoice_)
        self.web = Client()
        patcher = mock.patch.object(DokuPaymentProvider, "create_checkout",
            lambda self_, **kw: f"https://checkout.example.invalid/{kw['invoice_number']}")
        patcher.start()
        self.addCleanup(patcher.stop)

    def notify(self, reference, amount, request_id=None):
        path = f"/integrations/webhooks/doku/{self.account.webhook_key}/"
        body = json.dumps({"order": {"invoice_number": reference, "amount": amount, "currency": "IDR"},
            "transaction": {"status": "SUCCESS"}}).encode()
        request_id = request_id or uuid.uuid4().hex
        stamp = "2026-12-21T10:00:00Z"
        return self.web.post(path, body, content_type="application/json", HTTP_CLIENT_ID="BRN-0001",
            HTTP_REQUEST_ID=request_id, HTTP_REQUEST_TIMESTAMP=stamp,
            HTTP_SIGNATURE=doku_signature("BRN-0001", request_id, stamp, path, body, "SK-test"))

    def test_the_buyer_pays_from_the_link_and_the_invoice_is_paid_once(self):
        page = self.web.get(f"/i/{self.token}/")
        self.assertContains(page, "Bayar online")
        reply = self.web.post(f"/i/{self.token}/bayar/")
        link = InvoicePayLink.objects.get(invoice=self.invoice_)
        self.assertEqual((link.amount, link.status), (Decimal(111_000), "pending"))
        self.assertEqual(reply["Location"], f"https://checkout.example.invalid/{link.reference}")
        self.web.post(f"/i/{self.token}/bayar/")                        # pressed twice: the same page
        self.assertEqual(InvoicePayLink.objects.filter(invoice=self.invoice_).count(), 1)

        request_id = uuid.uuid4().hex
        self.assertEqual(self.notify(link.reference, 111000, request_id).status_code, 200)
        self.invoice_.refresh_from_db()
        self.assertEqual(self.invoice_.status, Invoice.STATUS_PAID)
        payment = InvoicePayment.objects.get(invoice=self.invoice_)
        self.assertEqual((payment.method, payment.amount, payment.bank_account.name),
            ("online", Decimal(111_000), "Saldo DOKU"))
        self.assertEqual(balance(self.store, RECEIVABLE), 0)
        self.assertEqual(balance(self.store, payment.bank_account.account.code), Decimal(111_000))
        self.assertEqual(self.notify(link.reference, 111000, request_id).json(), {"received": True,
            "duplicate": True})
        self.notify(link.reference, 111000)                             # a second notification, another id
        self.assertEqual(InvoicePayment.objects.filter(invoice=self.invoice_).count(), 1)
        self.assertTrue(self.store.audit_logs.filter(action="invoice.paid_online").exists())
        paid = self.web.get(f"/i/{self.token}/")
        self.assertNotContains(paid, "Bayar online")
        self.assertContains(paid, "LUNAS")

    def test_a_wrong_amount_or_a_forged_notification_books_nothing(self):
        link = online_pay.start(self.invoice_)
        self.assertEqual(self.notify(link.reference, 1000).status_code, 400)
        path = f"/integrations/webhooks/doku/{self.account.webhook_key}/"
        forged = self.web.post(path, json.dumps({"order": {"invoice_number": link.reference, "amount": 111000},
            "transaction": {"status": "SUCCESS"}}), content_type="application/json", HTTP_CLIENT_ID="BRN-0001",
            HTTP_REQUEST_ID="x", HTTP_REQUEST_TIMESTAMP="t", HTTP_SIGNATURE="HMACSHA256=bad")
        self.assertEqual(forged.status_code, 401)
        self.assertFalse(InvoicePayment.objects.filter(invoice=self.invoice_).exists())

    def test_coming_back_before_the_notification_asks_doku(self):
        link = online_pay.start(self.invoice_)
        paid = PaymentStatus(state="paid", amount=Decimal(111000), payload={"transaction": {"status": "SUCCESS"}})
        with mock.patch.object(DokuPaymentProvider, "fetch_status", return_value=paid):
            page = self.web.get(f"/i/{self.token}/?bayar=1")
        self.assertContains(page, "pembayaran online Anda sudah diterima")
        link.refresh_from_db()
        self.assertEqual(link.status, "paid")
        self.invoice_.refresh_from_db()
        self.assertEqual(self.invoice_.status, Invoice.STATUS_PAID)

    def test_paid_elsewhere_meanwhile_leaves_the_rest_as_customer_credit(self):
        from apps.tax import receipts
        link = online_pay.start(self.invoice_)
        receipts.receive_payment(self.store, customer=self.customer, buyer_name="Budi", date=self.today,
            amount=Decimal(11_000), method="transfer", allocations=[(self.invoice_, Decimal(11_000))],
            bank_account=self.main)
        self.notify(link.reference, 111000)
        self.invoice_.refresh_from_db()
        self.assertEqual(self.invoice_.status, Invoice.STATUS_PAID)
        self.assertEqual(receipts.credit_balance(self.store, self.customer, "Budi"), Decimal(11_000))

    def test_only_with_the_companys_own_doku_switched_on(self):
        self.assertIn("bayar online", sharing.message_text(self.invoice_, "https://x.invalid/i/t/", Decimal(1)))
        self.account.invoice_online_pay = False
        self.account.save()
        self.assertNotContains(self.web.get(f"/i/{self.token}/"), "Bayar online")
        self.assertIn("cara pembayaran", sharing.message_text(self.invoice_, "https://x.invalid/i/t/", Decimal(1)))
        self.assertEqual(self.web.post(f"/i/{self.token}/bayar/")["Location"], f"/i/{self.token}/?gagal=1")
        self.account.invoice_online_pay, self.account.gateway = True, "xendit"
        self.account.save()
        self.assertFalse(online_pay.offered(self.store))

    @override_settings(DOKU_PAYMENT_DUE_MINUTES=60)
    def test_a_changed_amount_opens_a_new_page(self):
        first = online_pay.start(self.invoice_)
        from apps.tax import receipts
        receipts.receive_payment(self.store, customer=self.customer, buyer_name="Budi", date=self.today,
            amount=Decimal(11_000), method="transfer", allocations=[(self.invoice_, Decimal(11_000))],
            bank_account=self.main)
        self.invoice_.refresh_from_db()
        second = online_pay.start(self.invoice_)
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(second.amount, Decimal(100_000))
