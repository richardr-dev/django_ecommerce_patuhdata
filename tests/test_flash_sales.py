"""Flash sale & kampanye marketplace (2026-12-11, user: "cater the needs if there is a flash sale from the shopee
tiktokshop and others"): campaign prices checked against the marketplace's cut, quota against free stock across
overlapping campaigns, the unsold quota kept off the other shops' pushed stock while it runs, and the results."""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.utils import timezone

from apps.catalog.models import InventoryLevel, Product, ProductVariant, Warehouse
from apps.channels import flash_sales, margin_guard
from apps.channels.models import ChannelListing, ChannelOrder, MarketplaceFlashSale, SalesChannel
from apps.orders.models import Order, OrderItem
from apps.shops.models import Store
from apps.tax.models import TaxProfile

D = Decimal


class Base(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("seller")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma")
        TaxProfile.objects.create(store=self.store, is_pkp=False)
        self.client = Client()
        self.client.force_login(self.owner)
        warehouse = Warehouse.objects.create(store=self.store, name="Gudang", code="G1")
        self.kabel = Product.objects.create(store=self.store, sku="KBL", slug="kbl", name="Kabel", price=D(100_000),
            cost_price=D(60_000))
        self.lampu = Product.objects.create(store=self.store, sku="LMP", slug="lmp", name="Lampu", price=D(40_000),
            cost_price=D(30_000))
        InventoryLevel.objects.create(warehouse=warehouse, product=self.kabel, on_hand=100)
        InventoryLevel.objects.create(warehouse=warehouse, product=self.lampu, on_hand=20)
        self.kaos = Product.objects.create(store=self.store, sku="KAOS", slug="kaos", name="Kaos", price=D(80_000),
            cost_price=D(40_000))
        self.kaos_m = ProductVariant.objects.create(product=self.kaos, name="M", sku="KAOS-M", stock=15,
            price=D(80_000), cost_price=D(40_000))
        self.shopee = SalesChannel.objects.create(store=self.store, platform="shopee", name="Shopee Ruuma")
        self.tiktok = SalesChannel.objects.create(store=self.store, platform="tiktok_shop", name="TikTok Ruuma")
        margin_guard.save_rates(self.store, "shopee", {"admin_pct": "10", "pph_pct": "0,5", "target_pct": "20"})
        margin_guard.save_rates(self.store, "tiktok_shop", {"admin_pct": "10", "pph_pct": "0,5", "target_pct": "20"})
        self.now = timezone.now()

    def campaign(self, channel=None, *, start=None, end=None, fee="5", items="KBL; 80.000; 50\nLMP; 32.000; 30",
            name="Flash Sale 12.12", guard=True):
        start = start or self.now + timedelta(days=1)
        sale = flash_sales.save(self.store, channel_id=(channel or self.shopee).pk, name=name, starts_at=start,
            ends_at=end or start + timedelta(hours=2), extra_fee_pct=fee, guard=guard)
        if items:
            flash_sales.set_items(sale, items)
        return sale

    def sell(self, channel, product, quantity, price, when, *, status="completed", variant=None, cost=None):
        order = Order.objects.create(store=self.store, customer_name="Budi", phone="1", shipping_address="-",
            subtotal=price * quantity, total=price * quantity, channel=channel.platform, status=status,
            idempotency_key=f"o-{Order.objects.count()}")
        Order.objects.filter(pk=order.pk).update(created_at=when)
        OrderItem.objects.create(order=order, product=product, variant=variant, name=product.name, sku=product.sku,
            unit_price=price, quantity=quantity, line_total=price * quantity,
            unit_cost=cost if cost is not None else product.cost_price)
        ChannelOrder.objects.create(channel=channel, order=order, external_order_id=f"X{order.pk}")
        return order


class CheckTests(Base):
    def test_the_worked_example(self):
        found = flash_sales.check(self.campaign())
        rows = {row["item"].sku: row for row in found["rows"]}
        kabel, lampu = rows["KBL"], rows["LMP"]
        self.assertEqual(found["rates"].cut_pct, D(15))                       # 10% table + 5% programme
        self.assertEqual((kabel["quote"]["profit"], kabel["quote"]["margin"], kabel["break_even"], kabel["status"]),
            (D(7_600), D("9.5"), D(71_100), "thin"))
        self.assertEqual(kabel["discount_pct"], D("20.0"))
        self.assertEqual((lampu["quote"]["profit"], lampu["status"]), (D(-2_960), "loss"))
        self.assertEqual((lampu["free"], lampu["short"], kabel["short"]), (20, 10, 0))   # 30 promised, 20 free
        self.assertEqual(found["rows"][0]["item"].sku, "LMP")                  # losses first
        self.assertEqual(found["totals"]["profit"], D(7_600) * 50 + D(-2_960) * 30)
        self.assertEqual((found["totals"]["loss"], found["totals"]["short"], found["totals"]["units"]), (1, 1, 80))

    def test_an_overlapping_campaign_on_another_shop_shares_the_same_stock(self):
        shopee = self.campaign(items="KBL; 80.000; 50")
        self.campaign(self.tiktok, start=shopee.starts_at + timedelta(hours=1), name="TikTok Payday",
            items="KBL; 82.000; 60")
        self.campaign(self.tiktok, start=shopee.ends_at + timedelta(hours=1), name="Sesudahnya", items="KBL; 82.000; 90")
        row = flash_sales.check(shopee)["rows"][0]
        self.assertEqual((row["shared"], row["needed"], row["short"], row["shared_with"]), (60, 110, 10, ["TikTok Payday"]))

    def test_a_size_is_checked_on_its_own_stock_and_cost(self):
        row = flash_sales.check(self.campaign(items="KAOS-M; 59.000; 20"))["rows"][0]
        self.assertEqual((row["item"].variant, row["free"], row["short"], row["cost"]), (self.kaos_m, 15, 5, D(40_000)))


class ItemTests(Base):
    def test_the_paste_is_all_or_nothing(self):
        sale = self.campaign(items="SKU\tHarga\tKuota\nKBL\t80000\t50")
        self.assertEqual(flash_sales.items_text(sale), "KBL; 80000; 50")     # an Excel header row is skipped
        for text, message in (("NOPE; 1.000; 1", "tidak ada di katalog"), ("KAOS; 59.000; 5", "punya varian"),
                ("KBL; 80.000; 5\nKBL; 79.000; 5", "dua kali"), ("KBL; 80.000; 0", "kuota"),
                ("KBL; 0; 5", "lebih dari 0"), ("KBL; abc; 5", "tidak terbaca"), ("KBL; 80.000", "SKU; harga")):
            with self.assertRaisesMessage(flash_sales.FlashSaleError, message):
                flash_sales.set_items(sale, "LMP; 32.000; 10\n" + text)
        self.assertEqual(flash_sales.items_text(sale), "KBL; 80000; 50")     # unchanged

    def test_a_past_campaign_may_be_recorded_but_a_cancelled_one_is_closed(self):
        ended = self.campaign(start=self.now - timedelta(hours=5))
        self.assertEqual((flash_sales.status(ended), flash_sales.set_items(ended, "KBL; 70.000; 5")), ("ended", 1))
        sale = self.campaign()
        flash_sales.cancel(sale)
        self.assertEqual(flash_sales.status(sale), "cancelled")
        for attempt in (lambda: flash_sales.cancel(sale), lambda: flash_sales.set_items(sale, "KBL; 70.000; 5")):
            with self.assertRaises(flash_sales.FlashSaleError):
                attempt()

    def test_the_window_and_fee_are_checked(self):
        with self.assertRaisesMessage(flash_sales.FlashSaleError, "sesudah"):
            self.campaign(start=self.now, end=self.now - timedelta(hours=1))
        with self.assertRaisesMessage(flash_sales.FlashSaleError, "persen"):
            self.campaign(fee="lima")


class ResultTests(Base):
    def test_what_the_campaign_sold_in_its_window_on_its_shop(self):
        start = self.now - timedelta(days=1)
        sale = self.campaign(start=start, end=start + timedelta(hours=2))
        self.sell(self.shopee, self.kabel, 2, D(80_000), start + timedelta(minutes=5))
        self.sell(self.shopee, self.kabel, 1, D(80_000), start + timedelta(minutes=90))
        self.sell(self.shopee, self.kabel, 4, D(80_000), start + timedelta(minutes=30), status="cancelled")
        self.sell(self.tiktok, self.kabel, 5, D(80_000), start + timedelta(minutes=30))       # another shop
        self.sell(self.shopee, self.kabel, 9, D(100_000), start + timedelta(hours=3))          # after the window
        self.sell(self.shopee, self.kabel, 7, D(100_000), start - timedelta(days=5))           # the pace before
        found = flash_sales.results(sale)
        kabel = next(row for row in found["rows"] if row["item"] == sale.items.get(product=self.kabel))
        # 3 × 80.000 = 240.000; cut 15% = 36.000; PPh 0,5% = 1.200; HPP 180.000 → 22.800
        self.assertEqual((kabel["units"], kabel["value"], kabel["cut"], kabel["cost"], kabel["profit"]),
            (3, D(240_000), D(37_200), D(180_000), D(22_800)))
        self.assertEqual((kabel["orders"], kabel["sell_through"], kabel["avg_price"], kabel["off_price"]), (2, 6, D(80_000), False))
        self.assertEqual((kabel["per_day_before"], kabel["per_day"]), (D("0.5"), D("36.0")))
        self.assertEqual((found["totals"]["units"], found["totals"]["quota"], found["totals"]["profit"]), (3, 80, D(22_800)))

    def test_nothing_is_counted_before_the_campaign_starts(self):
        sale = self.campaign()
        self.assertEqual(flash_sales.results(sale)["totals"]["units"], 0)


class GuardTests(Base):
    def test_the_unsold_quota_is_kept_off_the_other_shops_stock_while_it_runs(self):
        sale = self.campaign(start=self.now - timedelta(hours=1), end=self.now + timedelta(hours=1), items="KBL; 80.000; 50")
        self.sell(self.shopee, self.kabel, 3, D(80_000), self.now - timedelta(minutes=30))
        for channel in (self.shopee, self.tiktok):
            channel.connection = "api"
            channel.save()
            ChannelListing.objects.create(channel=channel, product=self.kabel, sku="KBL")
        pushed = {}

        class Adapter:
            def __init__(self, channel):
                self.channel = channel

            def push_stock(self, listing, quantity):
                pushed[self.channel.platform] = quantity
        from apps.channels import services
        with mock.patch.object(services, "adapter_for", Adapter):
            services.push_stock_updates()
        self.assertEqual(pushed, {"shopee": 100, "tiktok_shop": 53})        # 100 free − (50 − 3 sold)
        self.assertEqual(flash_sales.held_for_campaigns(self.tiktok), {(self.kabel.pk, None): 47})
        flash_sales.cancel(sale)
        self.assertEqual(flash_sales.held_for_campaigns(self.tiktok), {})
        pushed.clear()
        with mock.patch.object(services, "adapter_for", Adapter):
            services.push_stock_updates()
        self.assertEqual(pushed, {"tiktok_shop": 100})                      # told again once the hold is gone

    def test_without_jaga_kuota_nothing_is_held(self):
        self.campaign(start=self.now - timedelta(hours=1), end=self.now + timedelta(hours=1), guard=False)
        self.assertEqual(flash_sales.held_for_campaigns(self.tiktok), {})


class PageTests(Base):
    def test_create_paste_check_and_cancel_from_the_pages(self):
        page = self.client.get("/books/marketplace/flash-sale/")
        self.assertContains(page, "Belum ada kampanye")
        start = timezone.localtime(self.now + timedelta(days=2))
        response = self.client.post("/books/marketplace/flash-sale/", {"name": "Flash Sale 12.12",
            "channel": self.shopee.pk, "starts_at": start.strftime("%Y-%m-%dT%H:%M"),
            "ends_at": (start + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M"), "extra_fee_pct": "5", "guard": "1",
            "items": "KBL; 80.000; 50\nLMP; 32.000; 30"})
        sale = MarketplaceFlashSale.objects.get()
        self.assertRedirects(response, f"/books/marketplace/flash-sale/{sale.pk}/", fetch_redirect_response=False)
        self.assertEqual((sale.items.count(), sale.extra_fee_pct, sale.guard_other_channels), (2, D(5), True))
        page = self.client.get(f"/books/marketplace/flash-sale/{sale.pk}/")
        self.assertContains(page, "di bawah harga impas")
        self.assertContains(page, "kurang 10")
        self.assertContains(page, "Kampanye dibuat")
        refused = self.client.post(f"/books/marketplace/flash-sale/{sale.pk}/", {"action": "items",
            "items": "KBL; 80.000; 50\nNOPE; 1; 1"})
        self.assertContains(refused, "tidak ada di katalog")
        self.assertContains(refused, "NOPE; 1; 1")                           # what was typed stays
        self.assertEqual(sale.items.count(), 2)
        self.client.post(f"/books/marketplace/flash-sale/{sale.pk}/", {"action": "items", "items": "KBL; 85.000; 40"})
        self.assertEqual(flash_sales.items_text(sale), "KBL; 85000; 40")
        from apps.channels import recon
        labels = [item["label"] for item in recon.todo_items(self.store)]
        self.assertFalse(any("Flash Sale 12.12" in label for label in labels))   # nothing at a loss or short now
        flash_sales.set_items(sale, "LMP; 32.000; 30")
        labels = [item["label"] for item in recon.todo_items(self.store)]
        self.assertTrue(any("di bawah harga impas" in label for label in labels))
        self.assertTrue(any("melebihi stok" in label for label in labels))
        self.client.post(f"/books/marketplace/flash-sale/{sale.pk}/", {"action": "cancel"})
        sale.refresh_from_db()
        self.assertIsNotNone(sale.cancelled_at)
        self.assertContains(self.client.get("/books/marketplace/flash-sale/?tab=cancelled"), "Flash Sale 12.12")

    def test_a_viewer_reads_but_cannot_change(self):
        from apps.shops.models import StoreStaff
        viewer = User.objects.create_user("viewer")
        StoreStaff.objects.create(store=self.store, user=viewer, role="viewer")
        sale = self.campaign()
        client = Client()
        client.force_login(viewer)
        self.assertEqual(client.get(f"/books/marketplace/flash-sale/{sale.pk}/").status_code, 200)
        self.assertIn(client.post(f"/books/marketplace/flash-sale/{sale.pk}/", {"action": "cancel"}).status_code,
            (302, 403, 404))
        sale.refresh_from_db()
        self.assertIsNone(sale.cancelled_at)

    def test_another_company_cannot_open_it(self):
        other = User.objects.create_user("other")
        Store.objects.create(owner=other, name="Lain", slug="lain")
        sale = self.campaign()
        client = Client()
        client.force_login(other)
        self.assertEqual(client.get(f"/books/marketplace/flash-sale/{sale.pk}/").status_code, 404)


class LatestCampaignTests(Base):
    """The Dasbor analisis shows the campaigns that matter now: those running (with what they sold so far), else
    the one that ended last, and the next one to come (with its price check); a cancelled one never."""

    def test_running_then_next_and_never_cancelled(self):
        self.campaign(name="Payday", start=self.now - timedelta(days=5))
        running = self.campaign(name="12.12", start=self.now - timedelta(hours=1), end=self.now + timedelta(hours=3))
        self.sell(self.shopee, self.kabel, 4, D(80_000), self.now - timedelta(minutes=30))
        upcoming = self.campaign(name="Harbolnas", start=self.now + timedelta(days=2))
        flash_sales.cancel(self.campaign(name="Batal", start=self.now - timedelta(minutes=10)))
        found = flash_sales.latest(self.store, self.now)
        self.assertEqual([(f["sale"].pk, f["status"]) for f in found], [(running.pk, "running"),
            (upcoming.pk, "upcoming")])
        self.assertEqual((found[0]["totals"]["units"], found[0]["totals"]["quota"]), (4, 80))
        self.assertIn("loss", found[1]["check"])
        MarketplaceFlashSale.objects.filter(pk=running.pk).update(ends_at=self.now - timedelta(minutes=1))
        self.assertEqual([f["sale"].pk for f in flash_sales.latest(self.store, self.now)], [running.pk, upcoming.pk])

    def test_it_is_in_the_short_menu(self):
        from apps.orders.templatetags import merchant_nav
        self.assertIn("Flash sale & kampanye", merchant_nav.CORE["Marketplace"])


class CampaignFileTests(Base):
    """The campaign's items read from a Seller Center file or the seller's own sheet (2026-12-12): the file fills
    the paste box for checking, nothing is saved until "Simpan & periksa"."""

    def upload(self, sale, rows, name="kampanye.xlsx"):
        import io

        import openpyxl
        from django.core.files.uploadedfile import SimpleUploadedFile
        book = openpyxl.Workbook()
        for row in rows:
            book.active.append(row)
        data = io.BytesIO()
        book.save(data)
        return self.client.post(f"/books/marketplace/flash-sale/{sale.pk}/", {"action": "upload",
            "file": SimpleUploadedFile(name, data.getvalue())})

    def test_a_seller_center_file_fills_the_box_without_saving(self):
        sale = self.campaign(items="")
        page = self.upload(sale, [
            ["Petunjuk: isi harga dan stok kampanye"],
            ["Nama Produk", "SKU Induk", "SKU Variasi", "Harga Saat Ini", "Harga Flash Sale", "Stok Saat Ini",
             "Stok Flash Sale", "Batas Pembelian"],
            ["Kaos", "KAOS", "KAOS-M", 80000, 65000, 15, 10, 2],
            ["Kabel", "KBL", "", 100000, 85000, 100, 40, 1],
            ["Lampu", "LMP", "", 40000, "", 20, "", 1],              # not in the campaign: no price
        ])
        self.assertContains(page, "2 barang dibaca")
        self.assertContains(page, "1 baris tanpa SKU atau harga dilewati")
        self.assertContains(page, "KAOS-M; 65000; 10\nKBL; 85000; 40")   # quota is the campaign stock, never the limit
        self.assertEqual(sale.items.count(), 0)                         # nothing saved yet
        self.client.post(f"/books/marketplace/flash-sale/{sale.pk}/", {"action": "items",
            "items": "KAOS-M; 65000; 10\nKBL; 85000; 40"})
        self.assertEqual(sale.items.count(), 2)

    def test_an_english_file_and_a_file_without_titles(self):
        import io

        from apps.channels.parsers.campaign import parse_campaign_items
        from apps.channels.parsing import ChannelImportError
        csv = io.BytesIO(b"Seller SKU,Original Price,Deal Price,Purchase limit per buyer,Promotion stock\n"
            b"KBL,100000,85000,1,40\n")
        csv.name = "tiktok.csv"
        self.assertEqual(parse_campaign_items(csv), (["KBL; 85000; 40"], 0))
        nothing = io.BytesIO(b"a,b\n1,2\n")
        nothing.name = "x.csv"
        with self.assertRaisesMessage(ChannelImportError, "Kolom SKU dan harga kampanye"):
            parse_campaign_items(nothing)
        sale = self.campaign()
        page = self.upload(sale, [["a", "b"], [1, 2]])
        self.assertContains(page, "Kolom SKU dan harga kampanye")
        self.assertEqual(sale.items.count(), 2)                         # the saved list is kept


class CampaignToolTests(Base):
    """Salin kampanye, Naikkan ke harga impas and the CSV (2026-12-12)."""

    def test_a_campaign_is_copied_with_its_items_into_a_new_window(self):
        sale = self.campaign()
        start = timezone.localtime(self.now + timedelta(days=30))
        response = self.client.post(f"/books/marketplace/flash-sale/{sale.pk}/", {"action": "copy",
            "name": "Flash Sale 1.1", "channel": self.tiktok.pk, "starts_at": start.strftime("%Y-%m-%dT%H:%M"),
            "ends_at": (start + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")})
        new = MarketplaceFlashSale.objects.exclude(pk=sale.pk).get()
        self.assertRedirects(response, f"/books/marketplace/flash-sale/{new.pk}/", fetch_redirect_response=False)
        self.assertEqual((new.name, new.channel, new.extra_fee_pct), ("Flash Sale 1.1", self.tiktok, D(5)))
        self.assertEqual(flash_sales.items_text(new), flash_sales.items_text(sale))
        self.assertEqual(sale.items.count(), 2)                           # the original is untouched

    def test_items_under_break_even_go_up_to_it(self):
        sale = self.campaign()
        rows = {row["item"].sku: row for row in flash_sales.check(sale)["rows"]}
        floor = rows["LMP"]["break_even"]
        self.assertEqual(rows["LMP"]["status"], "loss")
        self.client.post(f"/books/marketplace/flash-sale/{sale.pk}/", {"action": "break_even"})
        prices = dict(sale.items.values_list("product__sku", "flash_price"))
        self.assertEqual(prices["LMP"], floor)                            # raised to harga impas
        self.assertEqual(prices["KBL"], D(80_000))                        # a profitable one stays
        self.assertEqual(flash_sales.check(sale)["totals"]["loss"], 0)
        self.assertEqual(flash_sales.raise_to_break_even(sale), [])

    def test_the_csv_starts_with_the_seller_center_columns(self):
        sale = self.campaign()
        body = self.client.get(f"/books/marketplace/flash-sale/{sale.pk}/?format=csv").content.decode("utf-8-sig")
        lines = body.splitlines()
        self.assertTrue(lines[0].startswith("SKU;Harga kampanye;Kuota;Barang"))
        self.assertIn("KBL;80000;50;Kabel;100000;60000;", body)
        self.assertNotIn("Terjual", lines[0])                             # upcoming: no results columns
