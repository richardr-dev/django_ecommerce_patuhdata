"""Laporan tagihan mitra: a mitra's open invoices and settlements, its statement, and one payment spread over many."""
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone
from test_sales_docs import Base, balance

from apps.accounting.ledger import RECEIVABLE, live_entry, post_everything
from apps.settlements import partner_account
from apps.settlements.models import ConsignmentPartner, Settlement, SettlementPayment
from apps.settlements.services import SettlementError, record_payment, void_payment
from apps.tax.models import CustomerReceipt, Invoice
from apps.tax.receipts import void_receipt
from apps.tax.sales import create_sales_invoice

ZERO = Decimal(0)


class PartnerAccountTests(Base):
    def setUp(self):
        super().setUp()
        self.partner = ConsignmentPartner.objects.create(store=self.store, name="ABShop")

    def sale(self, buyer, qty=1, days_ago=0):
        issued = self.today - timedelta(days=days_ago)
        return create_sales_invoice(self.store, lines=[{"product": self.kabel, "qty": qty,
            "unit_price": Decimal(100_000)}], buyer_name=buyer, issued_on=issued, on_credit=True,
            due_date=issued + timedelta(days=14), partner=self.partner)

    def settlement(self, total=Decimal(50_000)):
        return Settlement.objects.create(store=self.store, partner=self.partner, period_start=self.today,
            period_end=self.today, status=Settlement.STATUS_INVOICED, invoice_number="ST-001", total_due=total,
            subtotal=total, invoiced_at=timezone.now())

    def test_open_items_are_the_mitras_only_oldest_due_first(self):
        late = self.sale("Sari", days_ago=20)          # 111.000, overdue
        recent = self.sale("Dodi", qty=2)              # 222.000
        self.invoice()                                 # Budi's own invoice: not the mitra's
        settlement = self.settlement()

        items = partner_account.open_items(self.store, self.partner)
        self.assertEqual([i.obj for i in items], [late, settlement, recent])
        info = partner_account.summary(self.store, self.partner)
        self.assertEqual((info["open"], info["overdue"]), (Decimal(383_000), Decimal(111_000)))
        self.assertEqual(partner_account.auto_allocate(items, Decimal(150_000)),
            {f"i{late.pk}": Decimal(111_000), f"s{settlement.pk}": Decimal(39_000)})

    def test_one_mitra_on_two_marketplaces_is_one_account_split_per_marketplace(self):
        def sale(channel, qty, days_ago=0):
            issued = self.today - timedelta(days=days_ago)
            return create_sales_invoice(self.store, lines=[{"product": self.kabel, "qty": qty,
                "unit_price": Decimal(100_000)}], buyer_name="Sari", issued_on=issued, on_credit=True,
                due_date=issued, partner=self.partner, channel=channel)
        sale("shopee", 1, days_ago=5)                                 # before the period: opening
        shopee, tokopedia = sale("shopee", 2), sale("tokopedia", 1)
        self.settlement()
        partner_account.receive(self.store, self.partner, date=self.today, amount=Decimal(150_000),
            allocations={f"i{shopee.pk}": Decimal(50_000), f"i{tokopedia.pk}": Decimal(100_000)}, bank_account=self.main)

        s = partner_account.statement(self.store, self.partner, self.today, self.today)
        self.assertEqual([tuple(int(v) if k != "name" else v for k, v in row.items()) for row in s.channels], [
            ("Shopee", 111_000, 222_000, 50_000, 283_000), ("Tokopedia", 0, 111_000, 100_000, 11_000),
            ("Settlement", 0, 50_000, 0, 50_000)])
        for key in ("opening", "invoiced", "received", "closing"):
            self.assertEqual(sum(row[key] for row in s.channels), getattr(s, key), key)
        self.assertEqual(s.closing, partner_account.summary(self.store, self.partner)["open"])
        self.client.force_login(self.owner)
        page = self.client.get(reverse("partner-statement", args=[self.partner.pk]))
        self.assertContains(page, "Per marketplace")
        self.assertContains(page, "<small>Tokopedia</small>")
        for name in ("settlement-partner-detail", "partner-receive"):
            self.assertContains(self.client.get(reverse(name, args=[self.partner.pk])), "Tokopedia")

    def test_the_sheets_channel_words_name_the_mitra_and_its_marketplace(self):
        from apps.tax.invoice_batch import _partners, channel_for, partner_for
        partners = _partners(self.store)
        for text, code in (("Shopee ABShop", "shopee"), ("Tiktokshop ABShop", "tiktok_shop"),
                ("Mitra AB Shop TikTok Shop", "tiktok_shop"), ("Tik Tok ABShop", "tiktok_shop"),
                ("Tokopedia ABShop", "tokopedia"), ("Tokped ABShop", "tokopedia"), ("TV ABShop", "tv")):
            self.assertEqual((channel_for(text), partner_for(partners, text)), (code, self.partner), text)
        self.assertIsNone(partner_for(partners, "Tiktokshop Zenko"))       # the own shop on the same marketplace

    def test_one_payment_settles_invoices_of_different_buyers_and_a_settlement(self):
        a, b = self.sale("Sari"), self.sale("Dodi", qty=2)
        settlement = self.settlement()
        allocations = {f"i{a.pk}": Decimal(111_000), f"i{b.pk}": Decimal(222_000), f"s{settlement.pk}": Decimal(20_000)}

        receipt, payments = partner_account.receive(self.store, self.partner, date=self.today,
            amount=Decimal(353_000), allocations=allocations, bank_account=self.main, reference="TRF-9")

        self.assertEqual(receipt.amount, Decimal(333_000))
        self.assertEqual(receipt.buyer_name, "ABShop")
        for invoice in (a, b):
            self.assertEqual(Invoice.objects.get(pk=invoice.pk).status, Invoice.STATUS_PAID)
        settlement.refresh_from_db()
        self.assertEqual((settlement.amount_paid, settlement.status), (Decimal(20_000), Settlement.STATUS_PARTIAL))
        self.assertEqual(payments[0].reference, "TRF-9")
        self.assertEqual(partner_account.summary(self.store, self.partner)["open"], Decimal(30_000))

        self.assertEqual(payments[0].receipt, receipt)

        void_receipt(receipt)
        self.assertEqual(Invoice.objects.get(pk=a.pk).amount_due, Decimal(111_000))
        # The settlement part of the same transfer goes with it.
        settlement.refresh_from_db()
        self.assertEqual((settlement.amount_paid, settlement.status), (ZERO, Settlement.STATUS_INVOICED))
        self.assertTrue(SettlementPayment.objects.get(pk=payments[0].pk).voided)
        self.assertIsNone(live_entry(self.store, "settlement_payment", payments[0].pk))
        self.assertEqual(partner_account.summary(self.store, self.partner)["open"], Decimal(383_000))

    def test_a_settlement_payment_is_voided_never_deleted_and_never_booked_again(self):
        settlement = self.settlement()
        first = record_payment(settlement, Decimal(30_000), self.today, bank_account=self.main)
        second = record_payment(settlement, Decimal(20_000), self.today, bank_account=self.main)
        settlement.refresh_from_db()
        self.assertEqual(settlement.status, Settlement.STATUS_PAID)
        bank_before = balance(self.store, self.main.account.code)

        void_payment(second, reason="salah catat")
        settlement.refresh_from_db()
        self.assertEqual((settlement.amount_paid, settlement.status), (Decimal(30_000), Settlement.STATUS_PARTIAL))
        self.assertEqual(balance(self.store, self.main.account.code), bank_before - Decimal(20_000))
        void_payment(second)  # twice: nothing more happens
        self.assertEqual(balance(self.store, self.main.account.code), bank_before - Decimal(20_000))

        post_everything()  # the nightly backlog must not book the voided payment again
        self.assertIsNone(live_entry(self.store, "settlement_payment", second.pk))
        self.assertIsNotNone(live_entry(self.store, "settlement_payment", first.pk))
        self.assertEqual(partner_account.summary(self.store, self.partner)["open"], Decimal(20_000))
        s = partner_account.statement(self.store, self.partner, self.today, self.today)
        self.assertEqual(s.closing, Decimal(20_000))

        settlement.status = Settlement.STATUS_CLOSED
        settlement.save(update_fields=["status"])
        with self.assertRaisesRegex(SettlementError, "ditutup"):
            void_payment(first)

    def test_void_on_the_settlement_page(self):
        settlement = self.settlement()
        own = record_payment(settlement, Decimal(10_000), self.today, bank_account=self.main)
        invoice = self.sale("Sari")
        _receipt, (linked,) = partner_account.receive(self.store, self.partner, date=self.today,
            amount=Decimal(131_000), allocations={f"i{invoice.pk}": Decimal(111_000),
            f"s{settlement.pk}": Decimal(20_000)})
        self.client.force_login(self.owner)
        url = reverse("settlement-detail", args=[settlement.pk])
        page = self.client.get(url)
        self.assertContains(page, "batalkan lewat")
        self.assertContains(page, 'value="void_payment"')

        self.client.post(url, {"action": "void_payment", "payment_id": linked.pk})
        self.assertFalse(SettlementPayment.objects.get(pk=linked.pk).voided)  # only through its receipt
        self.client.post(url, {"action": "void_payment", "payment_id": own.pk})
        self.assertTrue(SettlementPayment.objects.get(pk=own.pk).voided)
        self.assertContains(self.client.get(url), "Dibatalkan")
        self.assertContains(self.client.get(reverse("merchant-receipt-detail", args=[_receipt.pk])),
            settlement.invoice_number)

    def test_amount_must_equal_the_allocation_and_never_exceed_a_balance(self):
        invoice = self.sale("Sari")
        key = f"i{invoice.pk}"
        with self.assertRaisesRegex(partner_account.PartnerPaymentError, "harus sama"):
            partner_account.receive(self.store, self.partner, date=self.today, amount=Decimal(200_000),
                allocations={key: Decimal(111_000)})
        with self.assertRaisesRegex(partner_account.PartnerPaymentError, "melebihi"):
            partner_account.receive(self.store, self.partner, date=self.today, amount=Decimal(200_000),
                allocations={key: Decimal(200_000)})
        self.assertFalse(CustomerReceipt.objects.exists())

    def test_statement_closing_balance_equals_what_is_open(self):
        old = self.sale("Sari", days_ago=40)
        partner_account.receive(self.store, self.partner, date=self.today - timedelta(days=35),
            amount=Decimal(11_000), allocations={f"i{old.pk}": Decimal(11_000)})
        self.sale("Dodi")
        self.settlement()

        start = self.today.replace(day=1) if self.today.day > 1 else self.today
        s = partner_account.statement(self.store, self.partner, min(start, self.today - timedelta(days=10)),
            self.today)
        self.assertEqual(s.opening, Decimal(100_000))
        self.assertEqual(s.closing, partner_account.summary(self.store, self.partner)["open"])
        self.assertEqual(s.closing, Decimal(261_000))
        self.assertIn("settlement", [line["kind"] for line in s.lines])
        self.assertEqual(balance(self.store, RECEIVABLE), Decimal(211_000))  # the settlement was made by hand here

    def test_pages(self):
        invoice = self.sale("Sari")
        self.client.force_login(self.owner)
        detail = self.client.get(reverse("settlement-partner-detail", args=[self.partner.pk]))
        self.assertContains(detail, invoice.number)
        self.assertContains(detail, "Terima pembayaran")
        statement = self.client.get(reverse("partner-statement", args=[self.partner.pk]))
        self.assertContains(statement, "LAPORAN TAGIHAN MITRA")
        self.assertContains(statement, invoice.number)

        url = reverse("partner-receive", args=[self.partner.pk])
        self.assertContains(self.client.get(url), f'name="pay_i{invoice.pk}"')
        data = {"idem": "k1", "amount": "111000", "date": self.today.isoformat(), "bank_account": self.main.pk,
            "method": "transfer", f"pay_i{invoice.pk}": "111000"}
        response = self.client.post(url, data)
        receipt = CustomerReceipt.objects.get()
        self.assertRedirects(response, reverse("merchant-receipt-detail", args=[receipt.pk]),
            fetch_redirect_response=False)
        self.client.post(url, data)  # sent twice: recorded once
        self.assertEqual(CustomerReceipt.objects.count(), 1)

        wrong = self.client.post(url, dict(data, idem="k2", amount="5000"))
        self.assertEqual(wrong.status_code, 200)  # nothing open any more: the page says so
