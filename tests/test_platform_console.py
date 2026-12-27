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
        ends = timezone.localdate() + dt.timedelta(days=5)          # still running when the transfer arrives
        subs.update_subscription(self.store, plan_code="t-big", period_end=ends.isoformat(), renew_months=1,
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
        self.assertEqual((bill.status, end), ("paid", ends + dt.timedelta(days=30)))
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="billing.paid_by_transfer",
            details__reference="BCA 24/12 a.n. Toko").exists())
        self.assertTrue(PlatformLog.objects.filter(action="subscription.paid_by_transfer").exists())
        again = self.client.post(url, {"section": "paid_transfer", "invoice": bill.pk, "reference": "BCA"}, follow=True)
        self.assertContains(again, "tidak sedang menunggu pembayaran")   # never counted twice


class MasaAktifTests(ConsoleTests):
    """When a company's period ends and it must renew (2026-12-14, user: "how do I know when it will expire"): one
    page, Ringkasan, and a daily email to the partner."""

    def test_the_page_lists_what_ends_with_what_renewing_waits_on(self):
        from django.core import mail

        from apps.shops import renewal_watch
        now = timezone.now()
        # A plan the partner set (no invoice paid yet), ending in 5 days, renewed monthly: a paid period, not a trial.
        subs.update_subscription(self.store, plan_code="t-big",
            period_end=(timezone.localdate() + dt.timedelta(days=5)).isoformat(), renew_months=1, actor=self.partner)
        # A trial ending in 20 days, and a plan without a lock date that ended yesterday (it keeps working).
        trial = install(store_name="Toko Coba", slug="toko-coba", owner_name="B", owner_phone="081200000092")["store"]
        trial.trial_ends_at = now + dt.timedelta(days=20)
        trial.save(update_fields=["trial_ends_at"])
        lapsed = install(store_name="Toko Lewat", slug="toko-lewat", owner_name="C", owner_phone="081200000093")["store"]
        Subscription.objects.create(store=lapsed, plan=self.big, current_period_end=now - dt.timedelta(days=1),
            auto_renew=False)
        Store.objects.filter(pk=lapsed.pk).update(trial_ends_at=None)
        found = {row["store"].slug: row for row in renewal_watch.rows()}
        self.assertEqual((found["toko-konsol"]["kind"], found["toko-konsol"]["state"], found["toko-konsol"]["price"]),
            ("paid", "soon", 500_000))
        self.assertIn("Tagihan dibuat otomatis", found["toko-konsol"]["step"])
        self.assertEqual((found["toko-coba"]["kind"], found["toko-coba"]["state"]), ("trial", "month"))
        self.assertEqual(found["toko-lewat"]["state"], "ended")
        self.assertIn("tidak dikunci", found["toko-lewat"]["step"])
        self.assertEqual(next(iter(found)), "toko-lewat")                       # soonest (and ended) first

        page = self.client.get(reverse("platform-renewals"))
        self.assertContains(page, "Masa aktif")
        self.assertContains(page, "Toko Konsol")
        self.assertContains(page, "lewat")
        self.assertNotContains(self.client.get(reverse("platform-renewals"), {"status": "ended"}), "Toko Coba")
        home = self.client.get(reverse("platform-home"))
        self.assertContains(home, "Masa aktif segera berakhir")
        self.assertContains(home, "Toko Konsol")
        card = home.content.decode().split("Masa aktif segera berakhir")[1].split("</section>")[0]
        self.assertIn("Toko Konsol", card)
        self.assertNotIn("Toko Coba", card)                                  # 20 days: on the page, not on Ringkasan
        from apps.shops import platform_companies
        self.store.refresh_from_db()
        self.assertEqual(platform_companies.status(self.store)[0], "paid")   # a plan the partner set, before any payment

        self.assertEqual(renewal_watch.send_digest(), 1)
        self.assertEqual(renewal_watch.send_digest(), 0)                      # once a day
        self.assertEqual(mail.outbox[-1].to, ["partner@x.id"])
        self.assertIn("Toko Konsol", mail.outbox[-1].body)
        self.assertIn("Toko Lewat", mail.outbox[-1].body)
        self.assertNotIn("Toko Coba", mail.outbox[-1].body)

    def test_others_cannot_open_it(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("platform-renewals")).status_code, 302)


class PaidPeriodTests(ConsoleTests):
    """A client pays a year by transfer and starts using it in January (2026-12-14, user: "set the start of the usage
    maybe in jan, then it will count 1 year after"): the period runs 1 Jan – 31 Dec, the company keeps working until
    then, and the next bill comes before 31 Dec."""

    def test_a_year_paid_now_and_used_from_january(self):
        from apps.billing.models import SubscriptionInvoice
        self.store.trial_ends_at = timezone.now() + dt.timedelta(days=11)          # trial ends before January
        self.store.save(update_fields=["trial_ends_at"])
        subs.update_subscription(self.store, plan_code="t-big", period_end=(timezone.localdate()
            + dt.timedelta(days=11)).isoformat(), renew_months=1, actor=self.partner)
        subs.bill_next(self.store, actor=self.partner)                              # a monthly bill already waiting
        url = reverse("platform-company", args=[self.store.pk])
        self.assertContains(self.client.get(url), "Catat pembayaran langganan")
        start = timezone.localdate() + dt.timedelta(days=18)
        refused = self.client.post(url, {"section": "paid_period", "plan": "t-big", "months": "12",
            "start": start.isoformat(), "amount": "", "reference": "BCA"}, follow=True)
        self.assertContains(refused, "Isi jumlah yang dibayar")
        done = self.client.post(url, {"section": "paid_period", "plan": "t-big", "months": "12", "start": "2027-01-01",
            "amount": "5.000.000", "reference": "BCA 20/12 a.n. Toko", "auto_renew": "1"}, follow=True)
        self.assertContains(done, "Pembayaran dicatat")
        bill = SubscriptionInvoice.objects.get(store=self.store, kind="manual")
        local = timezone.localtime
        self.assertEqual((bill.amount, bill.status, bill.months), (5_000_000, "paid", 12))
        self.assertEqual((local(bill.period_start).date(), local(bill.period_end).date()),
            (dt.date(2027, 1, 1), dt.date(2027, 12, 31)))
        self.store.refresh_from_db()
        sub = self.store.subscription
        self.assertEqual((local(sub.current_period_end).date(), sub.renew_months), (dt.date(2027, 12, 31), 12))
        self.assertEqual(local(self.store.trial_ends_at).date(), dt.date(2027, 12, 31))   # works until then, no gap
        self.assertFalse(SubscriptionInvoice.objects.filter(store=self.store, status="pending").exists())
        self.assertTrue(PlatformLog.objects.filter(action="subscription.period_recorded").exists())
        self.assertEqual(subs.add_months(dt.date(2027, 1, 31), 1), dt.date(2027, 2, 28))


class ClientSeesTheEndTests(ConsoleTests):
    """The client sees when its masa aktif ends (2026-12-14, user: "show it to the user as well when will it
    ends"): the account menu names the plan and the date, Beranda warns from two weeks before, Langganan shows
    the paid period; a plan the partner set is never called a free trial."""

    def test_the_owner_sees_the_plan_end_and_no_trial_wording(self):
        end = timezone.localdate() + dt.timedelta(days=11)
        self.store.trial_ends_at = timezone.now() + dt.timedelta(days=11)
        self.store.save(update_fields=["trial_ends_at"])
        subs.update_subscription(self.store, plan_code="t-big", period_end=end.isoformat(), renew_months=1,
            actor=self.partner)
        owner = Client()
        owner.force_login(self.owner)
        page = owner.get(reverse("merchant-dashboard")).content.decode()
        self.assertIn("Besar · aktif s.d.", page)
        self.assertIn("Paket Besar aktif sampai", page)
        self.assertNotIn("Masa coba gratis", page)
        self.assertNotIn("Uji coba gratis", page)
        billing = owner.get(reverse("merchant-billing")).content.decode()
        self.assertNotIn("Masa coba gratis", billing)
        subs.record_paid_period(self.store, plan_code="t-big", start=dt.date(2027, 1, 1), months=12,
            amount="5.000.000", reference="BCA", actor=self.partner)
        billing = owner.get(reverse("merchant-billing")).content.decode()
        self.assertIn("Masa aktif <b>01 Januari 2027 – 31 Desember 2027</b>", billing)
        self.assertNotIn("Paket Besar aktif sampai", owner.get(reverse("merchant-dashboard")).content.decode())

    def test_a_trial_still_says_trial(self):
        self.store.trial_ends_at = timezone.now() + dt.timedelta(days=5)
        self.store.save(update_fields=["trial_ends_at"])
        owner = Client()
        owner.force_login(self.owner)
        page = owner.get(reverse("merchant-dashboard")).content.decode()
        self.assertIn("Uji coba gratis", page)
        self.assertIn("aktif s.d.", page)
