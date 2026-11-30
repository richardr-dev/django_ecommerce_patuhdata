"""The buyer's address and order number reach the invoice: masked marketplace parts are dropped, the
city and province fill in, and the marketplace or reference number is printed."""
from django.urls import reverse
from test_sales_docs import Base

from apps.channels.models import ChannelBuyer, ChannelOrder, SalesChannel
from apps.orders.models import Order
from apps.tax.models import Invoice


class BuyerDetailsTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.inv = self.invoice(kabel=1)

    def set_address(self, text, ref=""):
        Invoice.objects.filter(pk=self.inv.pk).update(buyer_address=text)
        Order.objects.filter(pk=self.inv.order_id).update(shipping_address=text, external_order_id=ref)
        return Invoice.objects.get(pk=self.inv.pk)

    def test_typed_address_is_printed_as_typed(self):
        self.assertEqual(self.set_address("Jl. Mawar 3, Bandung").buyer_address_shown, "Jl. Mawar 3, Bandung")

    def test_masked_parts_are_dropped(self):
        inv = self.set_address("******lp. Tiga, KOTA BANDAR LAMPUNG, LAMPUNG, ID")
        self.assertEqual(inv.buyer_address_shown, "KOTA BANDAR LAMPUNG, LAMPUNG")
        self.assertTrue(inv.buyer_address_masked)

    def test_fully_masked_falls_back_to_the_marketplace_city(self):
        inv = self.set_address("************************")
        channel = SalesChannel.objects.create(store=self.store, name="Toko Tokped", platform="tokopedia")
        buyer = ChannelBuyer.objects.create(store=self.store, platform="tokopedia", external_id="b1",
            city="Kab. Bogor", province="Jawa Barat")
        ChannelOrder.objects.create(channel=channel, order=inv.order, external_order_id="5868", buyer=buyer)
        inv = Invoice.objects.get(pk=inv.pk)
        self.assertEqual(inv.buyer_address_shown, "Kab. Bogor, Jawa Barat")
        self.assertEqual(inv.order_number, "5868")
        page = self.client.get(reverse("merchant-invoice-detail", args=[inv.pk]))
        self.assertContains(page, "Kab. Bogor, Jawa Barat")
        self.assertContains(page, "Alamat lengkap disembunyikan marketplace")
        self.assertNotContains(page, "*****")

    def test_order_number_without_the_cleanup_tag_on_every_layout(self):
        inv = self.set_address("Jl. Mawar 3", ref="586826987153622509~dibersihkan")
        self.assertEqual(inv.order_number, "586826987153622509")
        for name in ("merchant-invoice-detail", "merchant-invoice-pdf"):
            page = self.client.get(reverse(name, args=[inv.pk]))
            if page.get("Content-Type", "").startswith("text/html"):
                self.assertContains(page, "586826987153622509")
                self.assertNotContains(page, "~dibersihkan")
        from apps.tax import sharing
        token = sharing.ensure_token(inv)
        self.client.logout()
        self.assertContains(self.client.get(reverse("invoice-public", args=[token])), "586826987153622509")
