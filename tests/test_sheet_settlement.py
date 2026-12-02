"""A sales sheet's invoices settle by where they were sold: a marketplace sale is paid through the marketplace
(Piutang marketplace 1300) and what the marketplace kept, its cut and the ongkir, is a cost against 1300 (6110 /
6700), so the sale and its PPN stay at the full price and 1300 holds the payout to come; a mitra's or own sale
takes the cut as a discount and is left on credit or paid into a chosen account.

Worked example (PKP, prices with PPN): Shopee, 2 x Kabel, Penjualan 222.000, Penjualan Bersih 199.800, ongkir
9.000. Invoice 222.000 (DPP 200.000, PPN 22.000), paid through Shopee: 1300 222.000 - 22.200 - 9.000 = 190.800,
6110 22.200, 6700 9.000, Piutang usaha 0, no bank expense."""
from decimal import Decimal

from test_books import balance
from test_sales_docs import Base
from test_sheet_imports import xlsx

from apps.accounting.models import Expense
from apps.settlements.models import ConsignmentPartner
from apps.tax import invoice_batch as batch
from apps.tax import sheet_import
from apps.tax.models import CreditNote, Invoice, InvoicePayment, MarketplaceSaleCost
from apps.tax.posting import void_invoice

D = Decimal
HEAD = ["Tanggal", "No. Pesanan", "SKU", "Jumlah", "Nama Pelanggan", "Saluran Penjualan", "Status", "Penjualan",
        "Penjualan Bersih", "Ongkir"]


class SheetSettlementTests(Base):
    def make(self, rows, **kwargs):
        text, _notes = sheet_import.invoice_rows(self.store, xlsx([HEAD, *rows]))
        plans = batch.parse_paste(self.store, text, inclusive=True)
        self.assertEqual([p.errors for p in plans], [[] for _ in plans])
        return batch.create_all(self.store, plans, **kwargs), plans

    def test_a_shopee_sale_is_paid_through_shopee_and_its_cut_is_a_fee(self):
        (invoice,), (plan,) = self.make([["05/10/2026", "SHP-1", "KBL", 2, "Budi", "Shopee Zenko", "Sales",
            222000, 199800, 9000]])
        self.assertEqual((plan.marketplace, plan.fee), (True, D(22200)))
        self.assertEqual((invoice.total, invoice.discount, invoice.tax), (D(222000), D(0), D(22000)))
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.STATUS_PAID)
        self.assertEqual(list(invoice.payments.values_list("method", flat=True)), [InvoicePayment.METHOD_MARKETPLACE])
        self.assertEqual((balance(self.store, "1300"), balance(self.store, "6110"), balance(self.store, "6700"),
            balance(self.store, "1250"), balance(self.store, "2100")), (D(190800), D(22200), D(9000), D(0), D(22000)))
        self.assertFalse(Expense.objects.exists())       # the ongkir came off the payout, not out of a bank
        void_invoice(invoice)
        self.assertEqual((balance(self.store, "1300"), balance(self.store, "6110"), balance(self.store, "6700")),
            (D(0), D(0), D(0)))

    def test_a_mitra_sale_on_shopee_keeps_the_cut_as_a_discount_on_credit(self):
        ConsignmentPartner.objects.create(store=self.store, name="ABShop")
        (invoice,), (plan,) = self.make([["05/10/2026", "SHP-2", "KBL", 1, "Budi", "Shopee ABShop", "Sales",
            111000, 66600, ""]])
        self.assertFalse(plan.marketplace)
        self.assertEqual((invoice.total, invoice.status), (D(66600), Invoice.STATUS_ISSUED))
        self.assertEqual(balance(self.store, "1250"), D(66600))
        self.assertFalse(MarketplaceSaleCost.objects.exists())

    def test_an_own_sale_can_be_marked_paid_into_an_account_and_its_return_refunded(self):
        made, _plans = self.make([
            ["05/10/2026", "WA-1", "KBL", 1, "Sari", "WhatsApp", "Sales", 111000, "", ""],
            ["06/10/2026", "WA-2", "LMP", 1, "Rudi", "WhatsApp", "Retur", 55500, "", ""]], paid_account=self.main)
        made[0].refresh_from_db()
        self.assertEqual(made[0].status, Invoice.STATUS_PAID)
        note = CreditNote.objects.get(invoice=made[1])
        self.assertEqual(note.excess_action, CreditNote.EXCESS_REFUND)
        self.assertEqual(balance(self.store, self.main.account.code), D(111000))   # 111.000 in, 55.500 in and out
        self.assertEqual(balance(self.store, "1250"), D(0))

    def test_a_shopee_return_comes_off_the_payout_and_carries_no_fee(self):
        (invoice,), (plan,) = self.make([
            ["05/10/2026", "SHP-3", "KBL", 1, "Budi", "Shopee Zenko", "Sales", 111000, 99900, 9000],
            ["05/10/2026", "SHP-3", "LMP", 1, "Budi", "Shopee Zenko", "Retur", 55500, 49950, ""]])
        self.assertEqual(plan.fee, D(11100))                 # the returned line's cut is not charged
        note = CreditNote.objects.get(invoice=invoice)
        self.assertEqual((note.excess_action, note.total), (CreditNote.EXCESS_PLATFORM, D(55500)))
        self.assertEqual(balance(self.store, "1300"), D(166500) - D(55500) - D(11100) - D(9000))

    def test_the_preview_says_what_settles_where(self):
        self.client.force_login(self.owner)
        text, _ = sheet_import.invoice_rows(self.store, xlsx([HEAD, ["05/10/2026", "SHP-9", "KBL", 1, "Budi",
            "Shopee Zenko", "Sales", 111000, 99900, 9000]]))
        from django.urls import reverse
        page = self.client.post(reverse("merchant-invoice-batch"), {"action": "preview", "cara": "tempel",
            "rows": text, "prices_include_tax": "1"})
        self.assertContains(page, "lunas lewat marketplace")
        self.assertContains(page, "Biaya komisi marketplace")
        self.assertContains(page, "Sudah dibayar ke")

    def test_the_marketplace_control_ties_before_and_after_the_money_arrives(self):
        from django.utils import timezone

        from apps.accounting import bank, controls
        from apps.accounting.models import CashTransaction

        self.make([["05/10/2026", "SHP-4", "KBL", 2, "Budi", "Shopee Zenko", "Sales", 222000, 199800, 9000]])

        def state():
            check = next(c for c in controls.run_checks(self.store, timezone.localdate()) if c.key == "providers")
            return check.status, balance(self.store, "1300")

        self.assertEqual(state(), (controls.OK, D(190800)))
        bank.record_cash_transaction(self.store, kind=CashTransaction.RECEIVE, bank_account=self.main,
            date=timezone.localdate(), lines=[("1300", "Pencairan Shopee", D(190800))], description="Shopee")
        self.assertEqual(state(), (controls.OK, D(0)))

    def test_the_payout_page_shows_what_is_owed_and_records_the_money(self):
        from django.urls import reverse

        self.make([["05/10/2026", "SHP-5", "KBL", 2, "Budi", "Shopee Zenko", "Sales", 222000, 199800, 9000]])
        from apps.tax import marketplace_costs
        (row,) = marketplace_costs.owed_by_marketplace(self.store)
        self.assertEqual((row["label"], row["sold"], row["kept"], row["owed"]), ("Shopee", D(222000), D(31200),
            D(190800)))
        self.client.force_login(self.owner)
        url = reverse("merchant-sheet-payouts")
        self.assertContains(self.client.get(url), "Masih harus dicairkan")
        too_much = self.client.post(url, {"marketplace": "shopee", "amount": "200000", "date": "2026-10-20",
            "bank": str(self.main.pk), "idem": "k1"}, follow=True)
        self.assertContains(too_much, "melebihi")
        self.client.post(url, {"marketplace": "shopee", "amount": "190800", "date": "2026-10-20",
            "bank": str(self.main.pk), "idem": "k2"})
        self.assertEqual(marketplace_costs.owed_by_marketplace(self.store)[0]["owed"], D(0))
        self.assertEqual((balance(self.store, "1300"), balance(self.store, self.main.account.code)), (D(0), D(190800)))
