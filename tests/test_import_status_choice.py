"""Each status in an imported file becomes what the person chooses: a sale, cancelled, returned, or left out.
Marketplace files (Impor pesanan) and the sales sheet (Buat banyak invoice) both list the statuses found with the
system's guess, take the person's choice, and remember it for the next file."""
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse
from test_sales_docs import Base

from apps.catalog.models import InventoryLevel, Product, Warehouse
from apps.channels import import_prefs, status_choice
from apps.channels.adapters import MarketplaceOrder, OrderLine
from apps.channels.models import ChannelOrder, ImportPreference, SalesChannel
from apps.channels.services import import_orders
from apps.shops.models import Store
from apps.tax import invoice_batch as batch


def _order(external_id, status):
    return MarketplaceOrder(external_id=external_id, buyer_name="Budi", phone="0812", address="Bandung",
        status_text=status, lines=[OrderLine(sku="KOPI", quantity=1, unit_price=Decimal(15000))])


class GuessTests(TestCase):
    def test_guesses(self):
        self.assertEqual(status_choice.marketplace_guess("Dibatalkan"), "cancelled")
        self.assertEqual(status_choice.marketplace_guess("Pengembalian Dana"), "returned")
        self.assertEqual(status_choice.marketplace_guess("Selesai"), "completed")
        self.assertEqual(status_choice.sheet_guess("Sales"), "sale")
        self.assertEqual(status_choice.sheet_guess(""), "sale")
        self.assertEqual(status_choice.sheet_guess("RETUR"), "return")
        self.assertEqual(status_choice.sheet_guess("Batal"), "skip")

    def test_table_counts_and_marks_a_changed_choice(self):
        rows = status_choice.table("shopee", ["Selesai", "selesai ", "Dibatalkan"], {"dibatalkan": "skip"})
        self.assertEqual([(r["key"], r["count"], r["chosen"], r["changed"]) for r in rows],
            [("selesai", 2, "completed", False), ("dibatalkan", 1, "skip", True)])


class MarketplaceStatusTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("st-owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-st")
        kopi = Product.objects.create(store=self.store, name="Kopi", slug="kopi", sku="KOPI", price=15000,
            cost_price=Decimal(9000))
        InventoryLevel.objects.create(warehouse=Warehouse.objects.create(store=self.store, name="G", code="G1"),
            product=kopi, on_hand=50)
        self.channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="Toko Shopee")

    def test_dibatalkan_and_retur_are_separate_choices(self):
        summary = import_orders(self.channel, [_order("A", "Dibatalkan"), _order("B", "Pengembalian Dana")],
            finished_only=True, states={"completed", "returned"})
        self.assertEqual((summary["cancelled_skipped"], summary["cancelled"]), (1, 1))
        self.assertEqual(set(ChannelOrder.objects.values_list("external_order_id", flat=True)), {"B"})

    def test_the_chosen_category_wins_over_the_guess(self):
        summary = import_orders(self.channel,
            [_order("A", "Dibatalkan"), _order("B", "Selesai (Komplain)"), _order("C", "Selesai")],
            finished_only=True, states={"completed", "cancelled", "returned"},
            status_map={"dibatalkan": "skip", "selesai (komplain)": "returned"})
        self.assertEqual(summary["status_skipped"], 1)
        self.assertEqual(summary["created"], 1)          # C only: B is recorded as a return, not a sale
        orders = dict(ChannelOrder.objects.values_list("external_order_id", "order__status"))
        self.assertEqual(set(orders), {"B", "C"})
        self.assertEqual(orders["B"], "returned")

    def test_skip_leaves_an_imported_order_untouched(self):
        import_orders(self.channel, [_order("A", "Selesai")], finished_only=True, states={"completed"})
        import_orders(self.channel, [_order("A", "Dibatalkan")], finished_only=True,
            states={"completed", "cancelled"}, status_map={"dibatalkan": "skip"})
        self.assertEqual(ChannelOrder.objects.get(external_order_id="A").order.status, "completed")

    def test_an_old_saved_default_keeps_retur_with_dibatalkan(self):
        pref = ImportPreference.objects.create(user=self.owner, store=self.store, states=["completed", "cancelled"])
        self.assertEqual(import_prefs.states_of(pref), {"completed", "cancelled", "returned"})

    def test_the_page_lists_statuses_and_remembers_the_choice(self):
        client = Client()
        client.force_login(self.owner)
        page = client.get(reverse("merchant-import") + "?platform=shopee")
        self.assertContains(page, "Periksa dulu")
        self.assertContains(page, 'value="returned"')
        status_choice.remember(self.owner, self.store, "shopee", {"dibatalkan": "skip"})
        self.assertEqual(status_choice.saved(self.owner, self.store, "shopee"), {"dibatalkan": "skip"})
        empty = client.post(reverse("merchant-import-statuses"), {"platform": "shopee"})
        self.assertEqual(empty.status_code, 200)


class SheetStatusTests(Base):
    PASTE = ("R1;Ani;;;KBL;1;;;;;;;;Sales\n"
             "R2;Budi;;;KBL;1;;;;;;;;Retur\n"
             "R3;Cici;;;KBL;1;;;;;;;;Batal\n")

    def test_default_guess(self):
        plans = batch.parse_paste(self.store, self.PASTE)
        self.assertEqual([(p.reference, bool(p.returned)) for p in plans], [("R1", False), ("R2", True)])

    def test_choices_override(self):
        plans = batch.parse_paste(self.store, self.PASTE, status_map={"batal": "sale", "retur": "skip"})
        self.assertEqual([(p.reference, bool(p.returned)) for p in plans], [("R1", False), ("R3", False)])

    def test_page_shows_the_table_and_remembers(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-invoice-batch")
        page = self.client.post(url, {"action": "preview", "cara": "tempel", "rows": self.PASTE})
        self.assertContains(page, "Status di file")
        self.assertContains(page, "Dibatalkan / lewati")
        self.client.post(url, {"action": "preview", "cara": "tempel", "rows": self.PASTE,
            "status_key": ["batal"], "status_cat": ["sale"]})
        self.assertEqual(status_choice.saved(self.owner, self.store, "sheet"), {"batal": "sale"})
        page = self.client.post(url, {"action": "preview", "cara": "tempel", "rows": self.PASTE})
        self.assertEqual(page.context["summary"]["count"], 3)


def test_a_sale_word_typed_wrong_is_still_a_sale():
    from apps.channels.status_choice import RETURN, SALE, SAMPLE, SKIP, sheet_guess
    assert [sheet_guess(w) for w in ("Slaes", "Penjulan", "Sample", "Batal", "Retur", "Sale", "Terjual")] == [
        SALE, SALE, SAMPLE, SKIP, RETURN, SALE, SALE]
