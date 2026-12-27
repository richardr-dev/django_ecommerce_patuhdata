"""One filter look on every list: a slim row, and a named button that opens the rest (merchant-ui.js, data-fold)."""
import re

from django.urls import reverse
from test_sales_docs import Base

LISTS = {"merchant-orders": ("q", "range", "channel", "date_from", "date_to", "order_type", "sort"),
    "merchant-bills": ("q", "range", "date_from", "date_to"), "merchant-quotes": ("q", "range", "date_from", "date_to"),
    "merchant-stock": ("q", "status"), "merchant-stock-log": ("q", "start", "end", "gudang", "jenis", "arah"),
    "merchant-journal-list": ("q", "type", "start", "end"),
    "merchant-customers": ("q", "location", "tag", "min_orders", "pending"),
    "merchant-analysis-dashboard": ("q", "kota", "range", "kategori", "produk", "ukuran", "provinsi", "ukur")}


class FoldedFilterTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def test_every_list_folds_and_no_field_left_the_form(self):
        for name, fields in LISTS.items():
            page = self.client.get(reverse(name)).content.decode()
            form = re.search(r"<form[^>]*data-fold=.*?</form>", page, re.DOTALL)
            self.assertIsNotNone(form, name)
            for mark in ("data-fold-toggle", "data-fold-panel hidden", "data-fold-count"):
                self.assertEqual(form.group(0).count(mark), 1, (name, mark))
            for field in fields:
                self.assertIn(f'name="{field}"', form.group(0), (name, field))
            self.assertEqual(form.group(0).count("<div"), form.group(0).count("</div>"), name)

    def test_beranda_and_analisis_say_what_each_is_for(self):
        for name, here in (("merchant-dashboard", "Beranda"), ("merchant-analysis-dashboard", "Analisis")):
            page = self.client.get(reverse(name)).content.decode()
            pair = re.search(r'<nav class="vp".*?</nav>', page, re.DOTALL).group(0)
            self.assertIn("yang perlu dikerjakan", pair)
            self.assertIn("Mencari sebabnya", pair)
            self.assertRegex(pair, rf'aria-current="page">.*?<b>{here}</b>')
            self.assertEqual(pair.count("aria-current"), 1)
        home = self.client.get(reverse("merchant-dashboard")).content.decode()
        self.assertLess(home.index("Perlu tindakan"), home.index("Sekilas penjualan"))
