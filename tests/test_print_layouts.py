"""Label & struk: the company's print designs (shops/print_layouts.py), their editors and the pages that print them."""
import json

from django.contrib.auth.models import User
from django.test import Client, SimpleTestCase
from django.urls import reverse
from test_pos import PosBase

from apps.orders import barcodes
from apps.pos import services as pos
from apps.shops import print_layouts
from apps.shops.models import PrintLayout, Store, StoreStaff
from apps.shops.print_layouts import LayoutError


class RulesTests(SimpleTestCase):
    def test_every_ready_made_size_keeps_its_parts_on_the_label(self):
        for key in print_layouts.PRESETS:
            options = print_layouts.preset(key)
            self.assertEqual(print_layouts.clean("label", options)["elements"], options["elements"], key)
            bars = next(e for e in options["elements"] if e["type"] == "barcode")
            self.assertGreaterEqual(bars["h"], 5, key)
            for one in options["elements"]:
                if one is not bars:                                            # nothing covers the barcode
                    self.assertTrue(one["y"] + one["h"] <= bars["y"] + .01 or one["y"] >= bars["y"] + bars["h"] - .01, key)

    def test_impossible_values_are_refused_or_brought_back(self):
        part = {"type": "name", "x": 90, "y": -5, "w": 20, "h": 5, "size": 8}
        kept = print_layouts.clean("label", {"w": 50, "h": 30, "elements": [part]})["elements"][0]
        self.assertEqual((kept["x"], kept["y"]), (30, 0))
        for bad in ({"w": "abc"}, {"w": "nan"}, {"w": 5}, {"w": 80, "cols": 3}, {"elements": []}, {"elements": [{"type": "script"}]},
                {"elements": [part] * 21}, {"elements": [{**part, "size": 900}]}):
            with self.assertRaises(LayoutError, msg=str(bad)):
                print_layouts.clean("label", bad)
        self.assertEqual(print_layouts.clean("receipt", {"width": "99"})["width"], "80")
        self.assertEqual(print_layouts.clean("shipping", "junk")["paper"], "100x150")

    def test_a_digit_barcode_is_narrower_and_a_dense_one_is_named(self):
        self.assertEqual(barcodes.code128_values("123456"), [105, 12, 34, 56, (105 + 12 + 68 + 168) % 103, 106])
        self.assertEqual(barcodes.code128_values("12345")[:4], [104, 17, 99, 23])   # one digit in B, the rest in pairs
        self.assertLess(barcodes.module_count("2000000000053"), barcodes.module_count("KAOS-HITAM-XL"))
        self.assertFalse(print_layouts.barcode_too_dense("2000000000053", 47))
        self.assertTrue(print_layouts.barcode_too_dense("SEPATU-LARI-HITAM-42", 47))

    def test_a_phone_number_is_masked_in_the_middle(self):
        self.assertEqual(print_layouts.masked_phone("081234567890"), "0812****7890")
        self.assertEqual(print_layouts.masked_phone("12345"), "12345")


class DesignTests(PosBase):
    def setUp(self):
        super().setUp()
        self.web = Client()
        self.web.force_login(self.owner)

    def design(self, kind="label", name="Rak", default=False, **options):
        return print_layouts.save(self.store, kind, name=name, options=options, default=default, actor=self.owner)

    def test_one_default_per_kind_and_the_next_takes_over(self):
        first, second = self.design(), self.design(name="Rak besar", w=100, h=50)
        self.assertEqual((first.is_default, second.is_default), (True, False))
        self.web.post(reverse("merchant-print-layout-action", args=[second.pk]), {"action": "default"})
        self.assertEqual(print_layouts.for_print(self.store, "label").pk, second.pk)
        self.assertEqual(PrintLayout.objects.filter(store=self.store, is_default=True).count(), 1)
        with self.assertRaises(LayoutError):
            self.design(name="rak")                                            # the same name, other capitals
        self.web.post(reverse("merchant-print-layout-action", args=[second.pk]), {"action": "delete"})
        self.assertEqual(print_layouts.for_print(self.store, "label").pk, first.pk)

    def test_the_label_editor_saves_and_the_label_page_prints_it(self):
        self.assertContains(self.web.get(reverse("merchant-print-layout-new", args=["label"])), "Susun label")
        elements = [{"type": "text", "x": 1, "y": 1, "w": 30, "h": 5, "size": 8, "text": "Obral </script>"},
            {"type": "qr", "x": 30, "y": 10, "w": 15.5, "h": 15.5, "size": 8}]
        response = self.web.post(reverse("merchant-print-layout-new", args=["label"]), {"name": "Obral",
            "options": json.dumps({"w": 50, "h": 30, "cols": 2, "gap": 2.5, "elements": elements})}, follow=True)
        self.assertContains(response, "Desain Obral disimpan.")
        page = self.web.get(reverse("merchant-product-labels"), {"ids": [self.kabel.pk, self.lampu.pk]})
        self.assertContains(page, "Obral &lt;/script&gt;", count=2)
        self.assertContains(page, '<svg class="qr"', count=2)
        self.assertContains(page, "size:102.5mm 30mm")
        self.assertContains(page, "width:15.5mm")                              # never a decimal comma in the CSS
        self.assertEqual(len(page.context["rows"]), 1)                         # two side by side on the roll
        self.assertContains(self.web.get(reverse("merchant-product-labels"), {"ids": self.kabel.pk, "ukuran": "a4"}), "size:A4")

    def test_one_sku_gets_its_own_number_and_printing_starts_where_asked(self):
        url, ids = reverse("merchant-product-labels"), {"ids": [self.kabel.pk, self.lampu.pk]}
        page = self.web.get(url, ids | {f"n_p{self.kabel.pk}": 3})
        self.assertEqual(page.context["total"], 4)
        self.assertEqual({item.sku: item.copies for item in page.context["items"]}, {self.kabel.sku: 3, self.lampu.sku: 1})
        self.assertContains(page, "(1 diubah)")
        none = self.web.get(url, ids | {f"n_p{self.kabel.pk}": 0, f"n_p{self.lampu.pk}": 0})
        self.assertEqual((none.context["total"], none.context["skipped"], len(none.context["items"])), (0, 2, 2))
        self.assertContains(none, f'name="n_p{self.kabel.pk}"')                   # still there to raise again
        # A roll goes on at label 3; a used A4 sheet leaves its first two stickers empty.
        self.assertEqual(self.web.get(url, ids | {"jumlah": 2, "mulai": 3}).context["total"], 2)
        sheet = self.web.get(url, ids | {"ukuran": "a4", "mulai": 3})
        self.assertEqual([bool(cell) for cell in sheet.context["rows"][0]], [False, False, True])
        self.assertEqual(sheet.context["total"], 2)
        for junk in ("0", "-4", "abc", "99999999", "²"):
            self.assertEqual(self.web.get(url, ids | {"mulai": junk, f"n_p{self.kabel.pk}": junk}).status_code, 200, junk)
        many = self.web.get(url, ids | {f"n_p{self.kabel.pk}": 99999})
        self.assertEqual(many.context["total"], 501)

    def test_a_refused_design_keeps_what_was_drawn(self):
        self.design()
        response = self.web.post(reverse("merchant-print-layout-new", args=["label"]), {"name": "Rak",
            "options": json.dumps({"w": 77, "h": 30})})
        self.assertContains(response, "sudah dipakai desain lain")
        self.assertEqual(response.context["options"]["w"], 77)

    def test_another_company_and_other_roles_cannot_reach_a_design(self):
        mine = self.design()
        stranger = User.objects.create_user("orang-lain", password="x")
        theirs = Store.objects.create(owner=stranger, name="Lain", slug="lain-cetak")
        other = Client()
        other.force_login(stranger)
        self.assertEqual(other.get(reverse("merchant-print-layout", args=[mine.pk])).status_code, 404)
        self.assertIsNone(print_layouts.for_print(theirs, "label", mine.pk).pk)
        for role, code in (("cashier", 404), ("accountant", 404), ("ops", 200)):
            person = User.objects.create_user(f"p-{role}", password="x")
            StoreStaff.objects.create(store=self.store, user=person, role=role)
            client = Client()
            client.force_login(person)
            self.assertEqual(client.get(reverse("merchant-print-layouts")).status_code, code, role)

    def test_the_preview_is_the_real_page_with_invented_data(self):
        for kind, text in (("receipt", "K1-CONTOH-001"), ("shipping", "0812****7890")):
            page = self.web.post(reverse("merchant-print-preview", args=[kind]), {"mask_phone": "1", "show": ["items"],
                "footer": "Terima kasih <b>", "width": "58"})
            self.assertContains(page, text)
            self.assertContains(page, "Terima kasih &lt;b&gt;")
            self.assertNotContains(page, "printer.js")
        self.assertEqual(self.web.post(reverse("merchant-print-preview", args=["receipt"]), {"copies": "9"}).status_code, 400)

    def receipt(self, sale):
        return self.web.get(reverse("merchant-pos-receipt", args=[sale.pk])).content.decode()

    def test_an_outlet_prints_its_own_receipt_design(self):
        self.design("receipt", "Utama", width="80", header="Selamat datang")
        small = self.design("receipt", "Kecil", width="58", footer="Tukar dalam 7 hari", copies=2, drawer=True,
            show={"qr": True, "cashier": False})
        self.open()
        cash = self.sell()
        page = self.receipt(cash)
        self.assertIn('data-dots="576"', page)
        self.assertIn("Selamat datang", page)
        self.web.post(reverse("merchant-pos-settings", args=[self.outlet.pk]), {"rounding_step": "0", "max_discount_pct": "10",
            "prices_include_tax": "1", "receipt_layout": small.pk})
        page = self.receipt(cash)
        for text in ('data-dots="384"', 'data-copies="2"', 'data-drawer="1"', "Tukar dalam 7 hari", '<svg class="qr"'):
            self.assertIn(text, page)
        self.assertNotIn("Kasir: ", page)
        qris = self.sell(tenders=[{"method": "qris", "amount": 100_000}])
        self.assertIn('data-drawer=""', self.receipt(qris))                    # nothing for the drawer to take
        self.assertNotIn("printer.js", Client().get(f"/struk/{cash.token}/").content.decode())
        print_layouts.remove(small, actor=self.owner)                          # the outlet falls back to the default
        self.assertIsNone(pos.settings_for(self.outlet).receipt_layout_id)
        self.assertIn('data-dots="576"', self.receipt(cash))
