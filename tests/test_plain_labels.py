"""What a person reads is Indonesian: the source of a journal, the kind and reason of a stock movement, and the lines of
Log aktivitas. New code that adds one without a label fails here instead of showing ``mp_fee_accrual`` on a page."""
import pathlib
import re

from django.test import SimpleTestCase

from apps.accounting.reports import SOURCE_LABELS
from apps.orders.models import InventoryMovement
from apps.shops.activity import GROUPS, VERBS, describe
from apps.shops.audit import LABELS
from apps.shops.models import AuditLog

APPS = pathlib.Path(__file__).resolve().parent.parent / "apps"
SOURCES = "\n".join(p.read_text() for p in APPS.rglob("*.py") if "migrations" not in p.parts)


class PlainLabelTests(SimpleTestCase):
    def test_every_journal_source_has_a_name(self):
        used = set(re.findall(r'source=\(\s*"([a-z_]+)"', SOURCES))
        self.assertGreater(len(used), 30)
        self.assertEqual(sorted(used - set(SOURCE_LABELS)), [])

    def test_a_stock_movement_reads_in_indonesian(self):
        sold = InventoryMovement(kind="commit", reason="order_packed")
        self.assertEqual(sold.get_kind_display(), "Terjual")
        self.assertEqual(sold.reason_shown, "")  # it would only repeat the kind
        self.assertEqual(InventoryMovement(kind="receipt", reason="Barang masuk dari CV A").reason_shown,
            "Barang masuk dari CV A")
        self.assertEqual(InventoryMovement(kind="adjust", reason="correction").reason_shown, "Koreksi jumlah")
        self.assertEqual(InventoryMovement(kind="opname").get_kind_display(), "Stok opname")

    def test_every_recorded_activity_has_words(self):
        """``action="store.demo_built"`` reads "Perusahaan · membuat perusahaan demo", never "demo built"."""
        used = set(re.findall(r'action="([a-z_]+\.[a-z_]+)"', SOURCES)) | set(
            re.findall(r'\blog\([\w.]+, [\w.]+, "([a-z_]+\.[a-z_]+)"', SOURCES))
        self.assertGreater(len(used), 100)
        missing = sorted(a for a in used if a.split(".")[0] not in GROUPS
            or (a not in LABELS and a.split(".")[1] not in VERBS))
        self.assertEqual(missing, [])
        self.assertEqual(describe(AuditLog(action="store.demo_built", details={}))["verb"], "membuat perusahaan demo")


class PriceBoxTests(SimpleTestCase):
    def test_line_scripts_look_for_the_price_box_not_a_product_option(self):
        """A product's ``<option>`` carries ``data-price`` too and comes first in the row, so a bare ``[data-price]``
        found the option: a picked product never filled its price and the total showed the product's id."""
        folder = APPS.parent / "templates" / "merchant"
        for name in ("_doc_pricing_js.html", "quote_form.html", "sales_order_form.html"):
            text = (folder / name).read_text()
            self.assertNotIn('querySelector("[data-price]")', text, name)
            self.assertIn('querySelector("input[data-price]")', text, name)
