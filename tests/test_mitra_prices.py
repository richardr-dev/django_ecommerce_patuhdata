"""A mitra's special price: set once, used on the invoice, kept with the sale, and traceable both ways."""
from datetime import timedelta
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.urls import reverse
from test_sales_docs import Base

from apps.channels import sales_recon
from apps.orders.models import OrderItem
from apps.settlements.models import ConsignmentPartner, PartnerProductPrice
from apps.settlements.pricing import set_price
from apps.shops.models import StoreStaff
from apps.tax.models import Invoice
from apps.tax.sales import create_sales_invoice


class MitraPriceTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.partner = ConsignmentPartner.objects.create(store=self.store, name="Mitra Jaya", kind="reseller")
        self.url = reverse("partner-prices", args=[self.partner.pk])

    def save(self, price, product=None, **extra):
        return self.client.post(self.url, {f"price_{(product or self.kabel).pk}": price, **extra}, follow=True)

    def sell(self, price=70_000, product=None):
        return create_sales_invoice(self.store, lines=[{"product": product or self.kabel, "qty": 2,
            "unit_price": D(price)}], buyer_name="Mitra Jaya", issued_on=self.today, partner=self.partner, on_credit=True)

    def how(self, **params):
        page = self.client.get(self.url, params)
        return [(line.sku, line.how) for line in page.context["lines"]]

    def test_the_price_set_here_is_what_the_invoice_form_charges(self):
        self.save("70.000")
        self.client.post(reverse("merchant-invoice-new"), {"buyer_name": "Mitra Jaya", "partner_id": self.partner.pk,
            "issued_on": self.today.isoformat(), "product[]": [str(self.kabel.pk)], "qty[]": ["1"], "unit_price[]": [""],
            "on_credit": "1", "idem": "m1"})
        item = OrderItem.objects.get(order__consignment_partner=self.partner)
        self.assertEqual((item.unit_price, item.list_price, item.agreed_price, item.agreed_from),
            (D(70_000), D(100_000), D(70_000), "khusus"))

    def test_a_later_price_change_never_rewrites_an_old_invoice(self):
        self.save("70000")
        invoice = self.sell()
        self.save("60000")
        type(self.kabel).objects.filter(pk=self.kabel.pk).update(price=D(150_000))
        page = self.client.get(reverse("merchant-invoice-detail", args=[invoice.pk]))
        line = page.context["items"][0]
        self.assertEqual((line.retail, line.agreed, line.typed, line.kept), (D(100_000), D(70_000), False, True))
        self.assertEqual(page.context["mitra_gap"], D(60_000))
        self.assertContains(page, "harga khusus")
        self.assertContains(page, self.url)
        start = self.today.replace(day=1)
        data = sales_recon.build(self.store, start, start + timedelta(days=31), today=self.today)
        row = next(g for g in data["groups"] if g["key"] == "mitra")["rows"][0]
        self.assertEqual((row["retail"], row["above_price"], row["no_price"]), (D(200_000), [], []))

    def test_every_line_says_which_price_it_used(self):
        self.save("70000")
        type(self.lampu).objects.filter(pk=self.lampu.pk).update(ab_shop_price=D(35_000))
        self.lampu.refresh_from_db()
        self.sell(70_000)
        self.sell(35_000, self.lampu)
        self.sell(90_000)
        self.assertEqual(self.how(), [("KBL", "typed"), ("LMP", "umum"), ("KBL", "khusus")])
        self.assertEqual(self.how(produk=self.kabel.pk), [("KBL", "typed"), ("KBL", "khusus")])
        product = next(p for p in self.client.get(self.url).context["products"] if p.pk == self.kabel.pk)
        self.assertEqual((product.sold["units"], product.sold["times"], product.own.price), (4, 2, D(70_000)))

    def test_an_older_sale_claims_nothing_and_a_void_one_is_left_out(self):
        invoice = self.sell()
        OrderItem.objects.update(list_price=None, agreed_price=None, agreed_from="")
        self.assertEqual(self.how(), [("KBL", "old")])
        self.assertContains(self.client.get(reverse("merchant-invoice-detail", args=[invoice.pk])), "harga hari ini")
        Invoice.objects.update(status="void")
        self.assertEqual(self.how(), [])

    def test_changes_are_kept_and_a_wrong_price_is_refused(self):
        self.save("70000")
        self.save("70000")
        self.save("65.000")
        self.assertContains(self.save("0"), "lebih dari 0")
        self.assertContains(self.save("abc"), "bukan harga")
        self.assertEqual(PartnerProductPrice.objects.get().price, D(65_000))
        self.save("")
        self.assertFalse(PartnerProductPrice.objects.exists())
        rows = self.client.get(self.url).context["changes"]
        self.assertEqual([(r["old"], r["new"]) for r in rows], [(D(65_000), None), (D(70_000), D(65_000)), (None, D(70_000))])

    def test_the_product_page_saves_through_the_same_door(self):
        url = reverse("product-partner-prices", args=[self.kabel.pk])
        self.assertContains(self.client.post(url, {f"price_{self.partner.pk}": "80.000"}), "1 harga mitra diubah")
        self.assertEqual(PartnerProductPrice.objects.get().price, D(80_000))
        self.assertEqual(len(self.client.get(self.url).context["changes"]), 1)

    def test_searching_finds_a_product_without_a_price_and_finance_reads_only(self):
        self.assertEqual(list(self.client.get(self.url).context["products"]), [])
        self.assertEqual([p.pk for p in self.client.get(self.url, {"q": "kbl"}).context["products"]], [self.kabel.pk])
        self.assertEqual(self.client.get(self.url, {"produk": "x", "page": "z", "hal": "9"}).status_code, 200)
        user = get_user_model().objects.create_user("fin-price")
        StoreStaff.objects.create(store=self.store, user=user, role="finance")
        self.client.force_login(user)
        self.assertFalse(self.client.get(self.url).context["can_edit"])
        self.save("70000")
        self.assertFalse(PartnerProductPrice.objects.exists())

    def test_a_price_is_never_set_across_companies(self):
        from apps.settlements.pricing import PriceError
        self.partner.store_id = self.store.pk + 999
        with self.assertRaises(PriceError):
            set_price(self.partner, self.kabel, D(1))
