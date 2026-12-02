"""Buat banyak invoice: every unknown SKU of a file in one list, matched once to a catalog item and remembered
(SkuAlias), and the stock the whole file needs checked in Periksa, before anything is made."""
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.catalog.models import InventoryLevel, ProductVariant, SkuAlias
from apps.tax import invoice_batch as batch

D = Decimal


class UnknownSkuTests(Base):
    def test_unknown_codes_are_listed_once_with_a_suggestion(self):
        plans = batch.parse_paste(self.store, "S-1;Budi;;;KBL-Hitam;1;100000\nS-1;Budi;;;KBL-Hitam;1;100000\n"
            "S-2;Sari;;;lmp 01;1;50000\nS-3;Rudi;;;ZZ-999;1;10000")
        rows = batch.unknown_rows(self.store, plans)
        self.assertEqual([(r["code"], r["rows"], r["suggested"]) for r in rows],
            [("KBL-Hitam", 2, "KBL"), ("ZZ-999", 1, "")])                 # "lmp 01" reads as a service name

    def test_a_saved_match_is_remembered_and_sells_that_item(self):
        self.assertEqual(batch.save_aliases(self.store, [("KBL-Hitam", "KBL"), ("ZZ-999", "")]), 1)
        plans = batch.parse_paste(self.store, "S-1;Budi;;;KBL-HITAM;2;100000")
        self.assertEqual((plans[0].errors, plans[0].lines[0]["product"]), ([], self.kabel))
        self.assertEqual(SkuAlias.objects.get().alias, "kbl-hitam")
        with self.assertRaises(batch.BatchError):
            batch.save_aliases(self.store, [("X-1", "NOPE")])

    def test_a_size_is_matched_by_its_own_sku_never_the_parent(self):
        size = ProductVariant.objects.create(product=self.lampu, name="Putih", sku="LMP-PTH", price=50000, stock=5)
        with self.assertRaises(batch.BatchError):
            batch.save_aliases(self.store, [("LAMPU-W", "LMP")])
        batch.save_aliases(self.store, [("LAMPU-W", "LMP-PTH")])
        plans = batch.parse_paste(self.store, "S-1;Budi;;;lampu-w;1;50000")
        self.assertEqual(plans[0].lines[0]["variant"], size)

    def test_the_page_saves_matches_and_checks_again(self):
        self.client.force_login(self.owner)
        rows = "S-1;Budi;03/08/2026;;KBL-Hitam;1;100000"
        page = self.client.post(reverse("merchant-invoice-batch"), {"action": "preview", "cara": "tempel", "rows": rows})
        self.assertContains(page, "SKU belum dikenal")
        page = self.client.post(reverse("merchant-invoice-batch"), {"action": "aliases", "cara": "tempel",
            "rows": rows, "alias_from_0": "KBL-Hitam", "alias_to_0": "KBL"})
        self.assertNotContains(page, "SKU belum dikenal")
        self.assertContains(page, "Buat 1 invoice")


class FileStockTests(Base):
    def test_the_whole_file_is_counted_against_the_shelf(self):
        InventoryLevel.objects.filter(product=self.kabel).update(on_hand=3)
        plans = batch.parse_paste(self.store, "S-1;Budi;;;KBL;2;100000\nS-2;Sari;;;KBL;2;100000\nS-3;Rudi;;;LMP;1;50000")
        result = batch.stock_check(self.store, plans, actor=self.owner)
        self.assertEqual((result["short"], result["allowed"]), ([("Kabel", "KBL", 4, 3)], False))
        self.assertEqual([bool(p.errors) for p in plans], [True, True, False])
        self.assertIn("stok tidak cukup", plans[0].errors[0])

    def test_with_stok_minus_it_is_only_a_warning(self):
        self.store.allow_negative_stock = True
        self.store.save(update_fields=["allow_negative_stock"])
        InventoryLevel.objects.filter(product=self.kabel).update(on_hand=1)
        plans = batch.parse_paste(self.store, "S-1;Budi;;;KBL;2;100000")
        result = batch.stock_check(self.store, plans, actor=self.owner)
        self.assertEqual((result["allowed"], plans[0].errors), (True, []))
