"""Beranda's sales board: sizes, regions and products filter each other, with the Dasbor analisis's own figures.
Sepatu 41 sells 5 to Bandung and 2 to Bogor (Jawa Barat), 42 sells 3 to Jakarta Selatan, 40 sells 1 with no address."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from test_sales_docs import Base

from apps.catalog.models import Product, ProductVariant
from apps.channels import insights
from apps.orders.stock import receive_goods, record_opening_balances
from apps.shops import places
from apps.shops.models import StoreStaff
from apps.tax.sales import create_sales_invoice

D = Decimal


class PlacesTests(SimpleTestCase):
    def test_an_address_gives_a_place_only_when_the_province_is_written(self):
        for address, found in (("Bandung, Jawa Barat", ("Jawa Barat", "Bandung")),
                ("Jl. Asia Afrika 8, KOTA BANDUNG, JAWA BARAT 40111, Indonesia", ("Jawa Barat", "Bandung")),
                ("Kabupaten Bogor\nJawa Barat", ("Jawa Barat", "Kab. Bogor")),
                ("Jakarta Selatan, DKI Jakarta", ("DKI Jakarta", "Jakarta Selatan")),
                ("Jl. Malioboro 1, D.I. Yogyakarta", ("DI Yogyakarta", "")),
                ("K*** B***, Jawa Timur", ("Jawa Timur", "")),
                ("Jl. Papua 3, Bandung", ("", "")), ("Bandung", ("", "")), ("", ("", "")), (None, ("", ""))):
            self.assertEqual(places.from_address(address), found, address)

    def test_one_spelling(self):
        self.assertEqual(places.province("DAERAH ISTIMEWA YOGYAKARTA"), "DI Yogyakarta")
        self.assertEqual(places.province("dki  jakarta"), "DKI Jakarta")
        self.assertEqual((places.city("KOTA BANDUNG"), places.city("KAB. BANDUNG"), places.city("Kabupaten Bandung")),
            ("Bandung", "Kab. Bandung", "Kab. Bandung"))
        self.assertEqual(places.city("Kotabaru"), "Kotabaru")


class OwnerBoardTests(Base):
    def setUp(self):
        super().setUp()
        record_opening_balances(self.store)
        self.sepatu = Product.objects.create(store=self.store, sku="SPT", name="Sepatu", slug="sepatu", price=300_000)
        self.v = {}
        for size in ("40", "41", "42"):
            self.v[size] = ProductVariant.objects.create(product=self.sepatu, name=size, sku=f"SPT-{size}",
                cost_price=D(150_000), attributes={"Ukuran": size})
            receive_goods(store=self.store, product=self.sepatu, variant=self.v[size], quantity=50,
                unit_cost=D(150_000))
        self.sell("41", 5, "Bandung, Jawa Barat")
        self.sell("41", 2, "Bogor, Jawa Barat")
        self.sell("42", 3, "Jakarta Selatan, DKI Jakarta")
        self.sell("40", 1, "")
        self.client.force_login(self.owner)

    def sell(self, size, qty, address):
        invoice = create_sales_invoice(self.store, lines=[{"variant": self.v[size], "qty": qty,
            "unit_price": D(300_000)}], buyer_name="Budi", on_credit=True)
        type(invoice).objects.filter(pk=invoice.pk).update(buyer_address=address)
        return invoice

    def board(self, **params):
        return self.client.get(reverse("merchant-dashboard"), {"papan": 1, **params})

    def picks(self, a, name):
        return {r["key"]: r["units"] for r in a["picks"][name]["all"]}

    def test_sizes_and_regions_filter_each_other(self):
        a = self.board().context["a"]
        self.assertEqual((a["units"], a["revenue"]), (11, D(3_300_000)))
        self.assertEqual(self.picks(a, "size"), {"41": 7, "42": 3, "40": 1})
        self.assertEqual(self.picks(a, "province"), {"Jawa Barat": 7, "DKI Jakarta": 3})
        self.assertEqual(a["picks"]["province"]["missing"], 1)
        west = self.board(provinsi="Jawa Barat").context["a"]
        self.assertEqual((west["units"], self.picks(west, "size")), (7, {"41": 7}))
        self.assertEqual(self.picks(west, "city"), {"Bandung": 5, "Bogor": 2})
        self.assertEqual(west["rows_axis"], "kota")
        size = self.board(ukuran="42").context["a"]
        self.assertEqual((size["units"], self.picks(size, "province")), (3, {"DKI Jakarta": 3}))
        self.assertEqual(self.picks(size, "size"), {"41": 7, "42": 3, "40": 1})      # the sizes stay to choose from
        city = self.board(provinsi="Jawa Barat", kota="Bogor").context["a"]
        self.assertEqual((city["units"], self.picks(city, "city")), (2, {"Bandung": 5, "Bogor": 2}))

    def test_the_board_equals_the_dasbor(self):
        a = self.board(provinsi="Jawa Barat", ukuran="41").context["a"]
        d = insights.variant_dashboard(self.store, {"range": "30d", "provinsi": "Jawa Barat", "ukuran": "41"},
            self.today)
        self.assertEqual((a["units"], a["revenue"], a["invoices"]), (d["units"], d["revenue"], d["invoices"]))

    def test_the_page_loads_the_board_apart_and_the_dasbor_knows_cities(self):
        page = self.client.get(reverse("merchant-dashboard")).content.decode()
        self.assertIn("Sekilas penjualan", page)
        self.assertNotIn("Ukuran per wilayah", page)
        body = self.board().content.decode()
        for text in ("Ukuran per wilayah", "Jawa Barat", 'data-set="ukuran"', "tanpa alamat pembeli"):
            self.assertIn(text, body)
        dasbor = self.client.get(reverse("merchant-analysis-dashboard"),
            {"range": "30d", "provinsi": "Jawa Barat", "kota": "Bogor"})
        self.assertContains(dasbor, "Kota pembeli")
        self.assertEqual(dasbor.context["a"]["units"], 2)

    def test_only_those_who_may_read_reports_see_it(self):
        clerk = get_user_model().objects.create_user("gudang-papan", "gudang-papan@example.com", "x")
        StoreStaff.objects.create(store=self.store, user=clerk, role="warehouse")
        self.client.force_login(clerk)
        self.assertEqual(self.board().status_code, 404)
        self.assertNotContains(self.client.get(reverse("merchant-dashboard")), "Sekilas penjualan")

    def test_queries_do_not_grow_with_sales(self):
        self.board()
        with CaptureQueriesContext(connection) as before:
            self.board()
        for _ in range(5):
            self.sell("41", 1, "Medan, Sumatera Utara")
        with CaptureQueriesContext(connection) as after:
            self.board()
        self.assertLessEqual(len(after), len(before))
