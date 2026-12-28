"""Buyers' contacts: hidden by role, cleared after the company's own period, erased on request; the books never move."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.db.models import Sum
from django.urls import reverse
from django.utils import timezone
from test_sales_docs import Base

from apps.accounting.models import JournalEntry, JournalLine
from apps.channels.adapters import MarketplaceOrder, OrderLine
from apps.channels.models import ChannelBuyer, ChannelOrder, ImportedFile, ImportedRow, SalesChannel
from apps.channels.services import import_orders
from apps.orders.models import Order
from apps.shops import buyer_privacy
from apps.shops.models import AuditLog, Customer, StoreStaff
from apps.tax.models import Invoice, InvoiceDraft, Quote

PHONE, STREET = "081234567890", "Jl. Melati 5"


class PrivacyBase(Base):
    def setUp(self):
        super().setUp()
        self.channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="Toko Shopee")
        self.client.force_login(self.owner)

    def sold(self, number="SP-1", *, days_ago=400, phone=PHONE, buyer="Siti Rahma"):
        data = MarketplaceOrder(external_id=number, buyer_name=buyer, phone=phone, address=STREET, status_text="Selesai",
            lines=[OrderLine(sku="KBL", name="Kabel", quantity=1, unit_price=Decimal(100_000))],
            raw={"buyer_username": f"u-{phone}", "city": "Bandung", "province": "Jawa Barat"})
        import_orders(self.channel, [data], file_name="a.csv", imported_by=self.owner)
        order = Order.objects.get(external_order_id=number)
        Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(days=days_ago), status="completed")
        order.refresh_from_db()
        return data, order

    def books(self):
        return (JournalEntry.objects.count(), JournalLine.objects.aggregate(d=Sum("debit"), c=Sum("credit")),
            list(Invoice.objects.order_by("pk").values_list("number", "buyer_name", "buyer_address", "total", "status")),
            list(Order.objects.order_by("pk").values_list("total", "status", "invoice_number", "city")))

    def staff(self, role):
        user = User.objects.create_user(f"s-{role}", password="x")
        StoreStaff.objects.create(store=self.store, user=user, role=role)
        self.client.force_login(user)


class PeriodTests(PrivacyBase):
    def test_nothing_is_cleared_until_a_period_is_chosen(self):
        _data, order = self.sold()
        self.assertIsNone(self.store.buyer_retention_months)
        self.assertEqual(buyer_privacy.run_all(), 0)
        order.refresh_from_db()
        self.assertEqual(order.phone, PHONE)

    def test_old_orders_lose_the_person_and_the_books_stay(self):
        data, order = self.sold()
        _d, recent = self.sold("SP-2", days_ago=20, phone="081299998888", buyer="Rina")
        before = self.books()
        buyer_privacy.set_retention(self.store, 12, actor=self.owner)
        self.assertEqual(buyer_privacy.run_all(), 1)
        order.refresh_from_db()
        recent.refresh_from_db()
        self.assertEqual((order.phone, order.shipping_address), ("-", "-"))
        self.assertTrue(order.customer_name.startswith("Pembeli "))
        self.assertIsNotNone(order.contacts_cleared_at)
        self.assertEqual(recent.phone, "081299998888")
        self.assertEqual(self.books(), before)
        profile = ChannelBuyer.objects.get(pk=order.channel_order.buyer_id)
        self.assertEqual((profile.name, profile.phone, profile.last_address), ("", "", ""))
        self.assertNotIn(PHONE, profile.external_id)
        self.assertEqual(profile.city, "Bandung")
        self.assertFalse(Customer.objects.filter(store=self.store, name="Siti Rahma").exists())
        self.assertFalse(Customer.objects.filter(store=self.store, phone=PHONE).exists())
        # again: nothing left to do; and the same file does not bring the person back
        self.assertEqual(buyer_privacy.run_all(), 0)
        import_orders(self.channel, [data], file_name="a.csv", imported_by=self.owner)
        self.assertEqual(ChannelOrder.objects.filter(external_order_id="SP-1").count(), 1)
        order.refresh_from_db()
        self.assertEqual(order.phone, "-")
        self.assertFalse(ChannelBuyer.objects.filter(store=self.store, phone=PHONE).exists())

    def test_one_buyer_keeps_one_code_over_several_orders(self):
        _d, first = self.sold("SP-1")
        _d, second = self.sold("SP-2")
        _d, other = self.sold("SP-3", phone="081211112222", buyer="Tono")
        buyer_privacy.set_retention(self.store, 6)
        buyer_privacy.run_all()
        names = [Order.objects.get(pk=o.pk).customer_name for o in (first, second, other)]
        self.assertEqual(names[0], names[1])
        self.assertNotEqual(names[0], names[2])

    def test_linking_orders_to_customers_makes_no_card_from_a_cleared_order(self):
        from apps.shops.crm import backfill_customers
        _d, order = self.sold()
        buyer_privacy.set_retention(self.store, 12)
        buyer_privacy.run_all()
        Order.objects.filter(pk=order.pk).update(customer=None)
        cards = Customer.objects.filter(store=self.store).count()
        self.assertEqual(backfill_customers(self.store), 0)
        self.assertEqual(Customer.objects.filter(store=self.store).count(), cards)

    def test_a_saved_customer_an_unpaid_invoice_and_a_parcel_on_its_way_are_left(self):
        _d, saved = self.sold("SP-1", phone="081200000001")
        Customer.objects.filter(channel_buyer=saved.channel_order.buyer).update(status=Customer.STATUS_ACTIVE)
        _d, unpaid = self.sold("SP-2", phone="081200000002")
        Invoice.objects.filter(order=unpaid).update(status="overdue")
        _d, moving = self.sold("SP-3", phone="081200000003")
        Order.objects.filter(pk=moving.pk).update(status="shipped")
        mine = self.invoice(days_ago=400)
        Invoice.objects.filter(pk=mine.pk).update(status="paid")
        buyer_privacy.set_retention(self.store, 3)
        self.assertEqual(buyer_privacy.run_all(), 0)
        self.assertEqual(Order.objects.get(pk=mine.order_id).customer_name, "Budi")

    def test_an_old_order_file_loses_its_contents_and_an_income_file_does_not(self):
        old = self.today - timedelta(days=400)
        kept = [ImportedFile.objects.create(store=self.store, channel=self.channel, kind=kind, name="x.csv", sha256=kind,
            last_date=day, file=ContentFile(b"x", name="x.csv")) for kind, day in
            (("orders", old), ("income", old))]
        fresh = ImportedFile.objects.create(store=self.store, channel=self.channel, kind="orders", name="y.csv",
            sha256="y", last_date=self.today, file=ContentFile(b"y", name="y.csv"))
        buyer_privacy.set_retention(self.store, 12)
        self.store.refresh_from_db()
        self.assertEqual(buyer_privacy.clear_due(self.store)["files"], 1)
        for row in (*kept, fresh):
            row.refresh_from_db()
        self.assertEqual([bool(f.file) for f in (*kept, fresh)], [False, True, True])

    def test_another_company_is_not_touched(self):
        from apps.shops.models import Store
        other = Store.objects.create(owner=self.owner, name="Lain", slug="lain", buyer_retention_months=3)
        _d, order = self.sold()
        self.assertEqual(buyer_privacy.run_all(), 0)
        self.assertEqual(buyer_privacy.clear_due(other)["orders"], 0)
        order.refresh_from_db()
        self.assertEqual(order.phone, PHONE)


class EraseTests(PrivacyBase):
    def setUp(self):
        super().setUp()
        Customer.objects.filter(pk=self.customer.pk).update(phone=PHONE, email="budi@example.com", address=STREET,
            npwp="0123456789012345", tags="vip", order_token="tok")
        self.customer.refresh_from_db()

    def paid(self):
        invoice = self.invoice(credit=False, days_ago=90)
        Order.objects.filter(pk=invoice.order_id).update(phone=PHONE, shipping_address=STREET, email="budi@example.com")
        self.assertEqual(Invoice.objects.get(pk=invoice.pk).status, "paid")
        return invoice

    def erase(self):
        return self.client.post(reverse("merchant-customer-erase", args=[self.customer.pk]), follow=True)

    def test_the_person_goes_and_the_invoice_stays(self):
        invoice = self.paid()
        quote = Quote.objects.create(store=self.store, customer=self.customer, number="Q1", status="invoiced",
            issued_on=self.today, buyer_name="Budi", phone=PHONE, address=STREET)
        draft = InvoiceDraft.objects.create(store=self.store, buyer_name="Budi",
            data={"customer_id": [str(self.customer.pk)], "buyer_name": ["Budi"]})
        before = self.books()
        page = self.erase()
        self.assertContains(page, "Invoice yang sudah terbit tidak berubah")
        self.assertNotContains(page, PHONE)
        self.assertNotContains(page, 'id="hapus-data"')
        self.customer.refresh_from_db()
        quote.refresh_from_db()
        order = Order.objects.get(pk=invoice.order_id)
        self.assertEqual((self.customer.phone, self.customer.email, self.customer.address, self.customer.npwp,
            self.customer.order_token), ("",) * 5)
        self.assertEqual((order.phone, order.email, order.shipping_address), ("-", "", "-"))
        self.assertEqual((quote.phone, quote.address), ("", ""))
        self.assertNotEqual(quote.buyer_name, "Budi")
        self.assertFalse(InvoiceDraft.objects.filter(pk=draft.pk).exists())
        self.assertEqual(self.books(), before)
        log = AuditLog.objects.get(store=self.store, action="customer.erased")
        self.assertNotIn("Budi", str(log.details))
        self.assertNotIn(PHONE, str(log.details))
        self.assertContains(self.client.get(reverse("merchant-invoice-detail", args=[invoice.pk])), "Budi")
        self.assertContains(self.client.get(reverse("merchant-order-detail", args=[order.pk])), "Data pribadi pembeli dihapus")

    def test_an_unpaid_invoice_stops_it(self):
        self.invoice(days_ago=90)
        self.assertContains(self.erase(), "invoice belum lunas")
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.phone, PHONE)

    def test_twice_says_it_is_done(self):
        self.paid()
        self.erase()
        self.assertContains(self.erase(), "sudah dihapus")

    def test_a_kept_file_that_names_the_buyer_is_reported(self):
        _d, order = self.sold("SP-9", days_ago=90)
        card = Customer.objects.get(channel_buyer=order.channel_order.buyer)
        kept = ImportedFile.objects.create(store=self.store, channel=self.channel, kind="orders", name="x.csv", sha256="z",
            file=ContentFile(b"x", name="x.csv"))
        ImportedRow.objects.create(file=kept, number=2, reference="SP-9")
        result = buyer_privacy.erase_customer(self.store, card.pk, actor=self.owner)
        self.assertEqual(result, {"orders": 1, "files": 1})

    def test_only_the_owner_and_admin(self):
        self.paid()
        self.staff("manager")
        self.assertEqual(self.erase().status_code, 404)
        self.assertEqual(self.client.get(reverse("merchant-privacy")).status_code, 404)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.name, "Budi")


class HidingTests(PrivacyBase):
    def setUp(self):
        super().setUp()
        Customer.objects.filter(pk=self.customer.pk).update(phone=PHONE, email="budi@example.com", address=STREET)
        self.inv = self.invoice(credit=False)
        Order.objects.filter(pk=self.inv.order_id).update(phone=PHONE, shipping_address=STREET, email="budi@example.com")
        self.pages = [reverse("merchant-customers"), reverse("merchant-customer-detail", args=[self.customer.pk]),
            reverse("merchant-invoice-detail", args=[self.inv.pk]), reverse("merchant-customer-search") + "?q=bud",
            reverse("merchant-search") + "?q=Budi", reverse("merchant-orders-csv"), reverse("merchant-orders"),
            reverse("merchant-invoices-csv"), reverse("merchant-customers-export") + "?format=csv",
            reverse("merchant-delivery-note", args=[self.inv.pk]), reverse("merchant-analysis-customers"),
            reverse("merchant-analysis-customers") + "?format=csv",
            reverse("merchant-customer-statement", args=[self.customer.pk])]

    def seen(self):
        out = {}
        for url in self.pages:
            response = self.client.get(url)
            if response.status_code == 200:
                text = b"".join(response.streaming_content) if response.streaming else response.content
                out[url] = [secret for secret in (PHONE, PHONE[1:], "budi@example.com", STREET) if secret.encode() in text]
        return out

    def test_a_viewer_and_an_auditor_see_short_contacts_everywhere(self):
        for role in ("viewer", "accountant"):
            self.staff(role)
            seen = self.seen()
            self.assertGreaterEqual(len(seen), 5)
            self.assertEqual({k: v for k, v in seen.items() if v}, {}, role)

    def test_the_owner_sees_the_same_pages_whole(self):
        """Else the test above would pass on pages that show no contact at all."""
        seen = self.seen()
        self.assertEqual(len(seen), len(self.pages))
        self.assertGreaterEqual(sum(1 for v in seen.values() if v), 10, {k for k, v in seen.items() if not v})

    def test_customer_service_sees_them_whole(self):
        self.staff("customer_service")
        self.assertIn(PHONE, self.seen()[self.pages[1]])

    def test_the_export_hides_phone_and_address_for_a_viewer(self):
        url = reverse("merchant-sales-export") + "?period=all&format=csv&dataset=orders"
        full = b"".join(self.client.get(url).streaming_content).decode()
        self.assertIn(PHONE, full)
        self.staff("viewer")
        short = b"".join(self.client.get(url).streaming_content).decode()
        self.assertNotIn(PHONE, short)
        self.assertNotIn(STREET, short)
        self.assertEqual(len(full.splitlines()), len(short.splitlines()))

    def test_masks(self):
        self.assertEqual(buyer_privacy.mask_phone(PHONE), "0812••••90")
        self.assertEqual(buyer_privacy.mask_email("budi@example.com"), "b•••@example.com")
        self.assertEqual(buyer_privacy.mask_address("-"), "-")


class PageTests(PrivacyBase):
    def test_choose_and_switch_off_again(self):
        self.sold()
        url = reverse("merchant-privacy")
        self.assertContains(self.client.get(url), "Setelah 1 tahun (1 pesanan saat ini)")
        self.client.post(url, {"months": "12"})
        self.store.refresh_from_db()
        self.assertEqual(self.store.buyer_retention_months, 12)
        self.client.post(url, {"months": "7"})
        self.store.refresh_from_db()
        self.assertEqual(self.store.buyer_retention_months, 12)
        self.client.post(url, {"months": ""})
        self.store.refresh_from_db()
        self.assertIsNone(self.store.buyer_retention_months)
        self.assertEqual(AuditLog.objects.filter(action="privacy.period_changed").count(), 2)
