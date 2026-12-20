"""Perusahaan demo: one click on the Konsol makes a sample company whose books tie like a real one."""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase

from apps.accounting import controls, recon_center, recon_engine, reports
from apps.accounting.inventory import reconciliation
from apps.accounting.models import BankStatementLine
from apps.shops import demo_company
from apps.shops.models import AuditLog, Store, StoreStaff
from apps.tax.models import Invoice

TODAY = datetime.date(2026, 12, 20)


class DemoCompanyTests(TestCase):
    def test_the_demo_company_trades_ties_and_waits_for_reconciliation(self):
        store = demo_company.build(today=TODAY)
        self.assertTrue(store.is_demo)
        invoices = Invoice.objects.filter(store=store).exclude(status=Invoice.STATUS_VOID)
        self.assertGreater(invoices.count(), 60)
        channels = set(invoices.values_list("order__channel", flat=True))
        self.assertTrue({"shopee", "tiktok_shop"} <= channels, channels)
        self.assertTrue(invoices.filter(order__consignment_partner__isnull=False).exists())
        self.assertTrue(invoices.filter(status=Invoice.STATUS_OVERDUE).exists())      # B2B on 30 days
        sheet = reports.balance_sheet(store, TODAY)
        self.assertTrue(sheet["balanced"], sheet["difference"])
        self.assertEqual(reconciliation(store)["difference"], Decimal(0))
        bad = {c.key: c.summary for c in controls.run_checks(store, TODAY) if c.status in (controls.FAIL,
            controls.ERROR)}
        self.assertEqual(bad, {})
        lines = BankStatementLine.objects.filter(store=store)
        self.assertGreater(lines.count(), 20)
        self.assertFalse(lines.exclude(status=BankStatementLine.UNMATCHED).exists())   # left for the demo
        center = recon_center.build(store)
        bca = next(row for row in center["accounts"] if row.account.name == "Bank BCA")
        self.assertEqual((bca.breaks, bca.unexplained), ([], Decimal(0)))   # whole statement, nothing unexplained
        # what the partner shows: one press matches every line but the bank's own fees
        done = recon_engine.auto_reconcile(bca.account, actor=store.owner)
        self.assertEqual(done["invoices"], 1)          # the B2B transfer quoting its invoice
        left = lines.filter(status=BankStatementLine.UNMATCHED)
        self.assertIn("BIAYA ADMINISTRASI BULANAN", set(left.values_list("description", flat=True)))
        # two payments of one amount on one day stay for a person to choose (the page suggests both)
        self.assertLessEqual(left.count(), 8, list(left.values_list("description", flat=True)))

    def test_a_partner_makes_one_from_the_console_and_lands_in_it(self):
        partner = User.objects.create_superuser("mitra-platform", "p@example.com", "x")
        client = Client()
        client.force_login(partner)
        response = client.post("/platform/demo/", {"name": "Demo Sepatu"})
        demo = StoreStaff.objects.get(user=partner).store
        self.assertTrue(demo.is_demo)
        self.assertEqual(demo.name, "Demo Sepatu")
        self.assertRedirects(response, f"/books/?store={demo.pk}", fetch_redirect_response=False)
        self.assertTrue(AuditLog.objects.filter(store=demo, action="partner.access_opened").exists())
        page = client.get(f"/books/?store={demo.pk}")
        self.assertContains(page, "Perusahaan demo")
        for path in ("/books/accounting/rekonsiliasi/", "/books/analisis/dasbor/", "/books/sales/rekonsiliasi/",
                "/books/marketplace/invoices/", "/books/marketplace/laba/", "/books/setup/products/"):
            self.assertEqual(client.get(f"{path}?store={demo.pk}").status_code, 200, path)

    def test_only_the_console_may_make_one(self):
        nobody = User.objects.create_user("biasa", "b@example.com", "x")
        client = Client()
        client.force_login(nobody)
        client.post("/platform/demo/", {"name": "X"})
        self.assertFalse(Store.objects.filter(is_demo=True).exists())
