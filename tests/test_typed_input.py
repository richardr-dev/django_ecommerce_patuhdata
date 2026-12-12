"""What a person can mistype gets a message, never an error page (found by submitting every form with junk,
2026-12-12)."""
from datetime import date

from django.urls import reverse
from test_sales_docs import Base

from apps.accounting.models import ApprovalPolicy, JournalEntry
from apps.settlements.models import ConsignmentPartner


class TypedInputTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def test_an_impossible_invoice_date_is_refused_with_a_message(self):
        response = self.client.post(reverse("merchant-invoice-new"), {"buyer_name": "Budi", "issued_on": "2026-13-45",
            "product[]": [str(self.kabel.pk)], "qty[]": ["1"], "price[]": ["100000"], "idem": "d1"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "tidak terbaca")

    def test_a_huge_saldo_awal_is_a_message_not_an_error_page(self):
        response = self.client.post(reverse("merchant-opening-balances"), {"date": date.today().isoformat(),
            f"bank_{self.main.pk}": "99999999999999999999"}, follow=True)
        self.assertContains(response, "terlalu besar")
        self.assertFalse(JournalEntry.objects.filter(store=self.store, source_type="opening").exists())

    def test_huge_thresholds_and_budgets_and_a_typed_term_are_read_safely(self):
        response = self.client.post(reverse("merchant-approvals"), {"on_bill_payment": "1",
            "min_bill_payment": "99999999999999999999"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ApprovalPolicy.objects.get(store=self.store, kind="bill_payment").threshold, 0)
        response = self.client.post(reverse("merchant-budget-edit") + "?year=2026", {"year": "2026",
            "b_6300_1": "99999999999999999999"})
        self.assertEqual(response.status_code, 302)
        self.client.post(reverse("settlement-partners"), {"action": "add_partner", "name": "Toko Mitra",
            "payment_term_days": "45 hari"})
        self.assertEqual(ConsignmentPartner.objects.get(store=self.store).payment_term_days, 45)

    def test_an_unreadable_trial_balance_date_is_a_message(self):
        response = self.client.post(reverse("merchant-opening-trial-balance"), {"action": "upload", "date": "abc"},
            follow=True)
        self.assertContains(response, "Tanggal tidak terbaca")

    def test_an_impossible_date_on_a_credit_refund_is_not_an_error_page(self):
        response = self.client.post(reverse("merchant-customer-credit"), {"action": "refund", "date": "2026-13-45",
            "amount": "1000", "idem": "c1"})
        self.assertLess(response.status_code, 500)


class AddressJunkTests(Base):
    """A hand-edited or bookmarked address with junk in its filters opens the page with the default, never an
    error page (found by sending junk in every query parameter the pages link or filter with, 2026-12-12)."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def test_impossible_dates_huge_years_and_bad_ids_in_the_address(self):
        customer = self.customer
        urls = [
            ("/books/sales/laporan/", "?start=2026-13-45&end=2026-02-30"),
            ("merchant-channel-recap", "?start=2026-13-45&end=2026-13-45"),
            ("merchant-sales-export", "?start=2026-13-45"),
            ("merchant-order-profit", "?start=2026-13-45&end=2026-13-45"),
            ("merchant-salespeople", "?start=2026-13-45&end=2026-13-45"),
            ("merchant-sales-detail", "?start=2026-13-45&penjual=abc"),
            ("merchant-invoice-audit", "?end=2026-13-45"),
            ("merchant-receivables", "?as_of=2026-13-45"),
            ("merchant-finance", "?start=2026-13-45"),
            ("merchant-channel-stock", "?date_from=abc&date_to=2026-13-45"),
            ("merchant-budget", "?year=99999999999999999999&from=1"),
            ("/books/tax/spt-tahunan/", "?year=99999999999999999999"),
            ("/books/tax/pph/1721-a1/", "?year=99999999999999999999"),
            ("merchant-sales-report", "?year=99999999999999999999"),
            ("merchant-customers", "?active_days=99999999999999999999&inactive_days=99999999999999999999"),
            ("merchant-credit-note-new", "?invoice=abc"),
        ]
        for name, query in urls:
            with self.subTest(name):
                response = self.client.get((name if name.startswith("/") else reverse(name)) + query)
                self.assertLess(response.status_code, 500)
        response = self.client.get(reverse("merchant-customer-statement", args=[customer.pk])
            + "?dari=2026-13-45&sampai=2026-13-45")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get(reverse("merchant-credit-note-new") + "?invoice=abc").status_code, 404)
