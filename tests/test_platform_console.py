"""Konsol partner: the overview, the company list filters, one-click upgrade / downgrade with what changes, switching a
company off (its people see the inactive page) and deleting one installed by mistake."""
import datetime as dt

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.billing import platform_subscriptions as subs
from apps.billing.models import Plan, Subscription
from apps.catalog.models import Product
from apps.shops.models import PlatformLog, Store
from apps.shops.provisioning import install

User = get_user_model()


class ConsoleTests(TestCase):
    def setUp(self):
        self.partner = User.objects.create_superuser("partner@x.id", "partner@x.id", "pw-partner-1")
        self.client = Client()
        self.client.force_login(self.partner)
        done = install(store_name="Toko Konsol", slug="toko-konsol", owner_name="Pemilik", owner_phone="081200000091")
        self.store, self.owner = done["store"], done["owner"]
        self.small = Plan.objects.create(code="t-small", name="Kecil", price_monthly=100_000, price_yearly=1_000_000,
            max_products=1, full_books=False, sort_order=90)
        self.big = Plan.objects.create(code="t-big", name="Besar", price_monthly=500_000, price_yearly=5_000_000,
            full_books=True, allow_payout_reconciliation=True, sort_order=91)

    def test_overview_and_list(self):
        page = self.client.get(reverse("platform-home"))
        self.assertContains(page, "Ringkasan platform")
        self.assertContains(page, "Toko Konsol")
        self.assertContains(page, 'action="/books/logout/"')
        page = self.client.get(reverse("platform-companies"), {"q": "konsol"})
        self.assertContains(page, "Toko Konsol")
        self.assertContains(page, "Atur tanggal")
        self.assertNotContains(self.client.get(reverse("platform-companies"), {"status": "inactive"}),
            "toko-konsol</small>")
        self.assertContains(self.client.get(reverse("platform-companies"), {"plan": "-"}), "Toko Konsol")

    def test_upgrade_then_downgrade_with_warnings(self):
        Product.objects.create(store=self.store, name="A", slug="a", sku="A1", price=1000, is_active=True)
        Product.objects.create(store=self.store, name="B", slug="b", sku="B1", price=1000, is_active=True)
        url = reverse("platform-company", args=[self.store.pk])
        self.client.post(url, {"section": "change_plan", "plan": "t-small"})
        sub = Subscription.objects.get(store=self.store)
        self.assertEqual(sub.plan, self.small)
        self.assertIsNotNone(sub.current_period_end)                 # a paid plan starts a period from today
        self.assertGreater(sub.current_period_end, timezone.now() + dt.timedelta(days=25))
        self.store.refresh_from_db()
        self.assertEqual(subs.direction(self.small, self.big), "upgrade")
        gains = subs.impacts(self.store, self.big)
        self.assertTrue(any(kind == "gain" and "Akuntansi lengkap" in text for kind, text in gains))
        end = sub.current_period_end
        self.client.post(url, {"section": "change_plan", "plan": "t-big"})
        sub.refresh_from_db()
        self.assertEqual((sub.plan, sub.current_period_end), (self.big, end))   # the paid period carries over
        self.assertTrue(PlatformLog.objects.filter(action="subscription.upgraded").exists())
        self.store.refresh_from_db()
        losses = subs.impacts(self.store, self.small)
        self.assertTrue(any(kind == "loss" and "terkunci" in text for kind, text in losses))
        self.assertTrue(any(kind == "over" and "2 produk aktif" in text for kind, text in losses))
        page = self.client.get(url)
        self.assertContains(page, "Turunkan")
        self.assertContains(page, "2 produk aktif")
        self.client.post(url, {"section": "change_plan", "plan": "t-small"})
        self.assertTrue(PlatformLog.objects.filter(action="subscription.downgraded").exists())
        self.client.post(url, {"section": "change_plan", "plan": ""})
        self.assertFalse(Subscription.objects.filter(store=self.store).exists())

    def test_deactivate_locks_the_back_office_and_activate_restores_it(self):
        url = reverse("platform-company", args=[self.store.pk])
        self.client.post(url, {"section": "deactivate", "reason": "belum bayar"})
        self.store.refresh_from_db()
        self.assertFalse(self.store.is_active)
        owner = Client()
        owner.force_login(self.owner)
        page = owner.get("/books/")
        self.assertEqual(page.status_code, 403)
        self.assertContains(page, "Perusahaan dinonaktifkan", status_code=403)
        self.assertContains(self.client.get(reverse("platform-companies"), {"status": "inactive"}), "Toko Konsol")
        self.client.post(url, {"section": "activate"})
        self.assertEqual(owner.get("/books/").status_code, 200)

    def test_delete_needs_the_code_and_no_records(self):
        url = reverse("platform-company", args=[self.store.pk])
        self.client.post(url, {"section": "delete", "confirm": "salah"})
        self.assertTrue(Store.objects.filter(pk=self.store.pk).exists())
        self.client.post(url, {"section": "delete", "confirm": "toko-konsol"})
        self.assertFalse(Store.objects.filter(pk=self.store.pk).exists())
        self.assertTrue(PlatformLog.objects.filter(action="company.deleted").exists())

    def test_a_company_with_journal_entries_is_not_deleted(self):
        from apps.accounting.ledger import post_entry
        post_entry(self.store, date=dt.date(2026, 1, 2), memo="x", source=("t", "1"), amounts={"1100": 10, "3100": -10})
        self.client.post(reverse("platform-company", args=[self.store.pk]), {"section": "delete", "confirm": "toko-konsol"})
        self.assertTrue(Store.objects.filter(pk=self.store.pk).exists())

    def test_store_people_cannot_open_the_console(self):
        owner = Client()
        owner.force_login(self.owner)
        self.assertEqual(owner.get(reverse("platform-home")).status_code, 302)


class SubscriptionBillTests(ConsoleTests):
    """A company on a special monthly price (PT Sinar: Pro at Rp300.000, 2026-12-14): the partner makes the next bill
    and, when the company transfers to the partner's bank, marks it paid; the period runs on a month from its end."""

    def test_a_monthly_bill_paid_by_transfer_extends_the_period_by_a_month(self):
        from apps.billing.models import SubscriptionInvoice
        from apps.shops.models import AuditLog
        subs.update_subscription(self.store, plan_code="t-big", period_end="2026-12-25", renew_months=1,
            actor=self.partner)
        url = reverse("platform-company", args=[self.store.pk])
        self.client.post(url, {"section": "bill_next"})
        self.client.post(url, {"section": "bill_next"})            # a second press makes no second bill
        bill = SubscriptionInvoice.objects.get(store=self.store)
        self.assertEqual((bill.kind, bill.amount, bill.status, bill.months), ("renewal", 500_000, "pending", 1))
        page = self.client.get(url)
        self.assertContains(page, "Tandai lunas (transfer)")
        refused = self.client.post(url, {"section": "paid_transfer", "invoice": bill.pk, "reference": ""}, follow=True)
        self.assertContains(refused, "Tulis referensi transfer")
        self.client.post(url, {"section": "paid_transfer", "invoice": "bukan-id", "reference": "BCA"})   # no error page
        done = self.client.post(url, {"section": "paid_transfer", "invoice": bill.pk,
            "reference": "BCA 24/12 a.n. Toko"}, follow=True)
        self.assertContains(done, "Pembayaran transfer dicatat")
        bill.refresh_from_db()
        self.store.refresh_from_db()
        end = timezone.localtime(self.store.subscription.current_period_end).date()
        self.assertEqual((bill.status, end), ("paid", dt.date(2026, 12, 25) + dt.timedelta(days=30)))
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="billing.paid_by_transfer",
            details__reference="BCA 24/12 a.n. Toko").exists())
        self.assertTrue(PlatformLog.objects.filter(action="subscription.paid_by_transfer").exists())
        again = self.client.post(url, {"section": "paid_transfer", "invoice": bill.pk, "reference": "BCA"}, follow=True)
        self.assertContains(again, "tidak sedang menunggu pembayaran")   # never counted twice
