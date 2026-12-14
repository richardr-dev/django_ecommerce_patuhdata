"""One marketplace sale is booked once, whichever file comes first: the guard between a sales sheet (Impor penjualan
dari Excel) and the marketplace's own order file (Impor pesanan).

Worked example: the company's sheet holds Shopee order SHP-1 (2 Kabel), a mitra sale and a direct sale.
- The order file came first: SHP-1 is skipped in the sheet ("dari file pesanan"), even while the order is still in
  progress and has no invoice; the other two are made.
- The sheet came first: importing the order file refuses SHP-1 and names the sheet invoice; with "Ganti invoice
  dari impor Excel" the sheet invoice is voided by reversal (its 2 Kabel back on the shelf, its sale reversed) and
  the file's order takes its place, so the shelf is down 2, not 4, and there is one live invoice for SHP-1.
- A Shopee order the file says was cancelled voids the sheet's sale and books none.
- On the sheet page, Shopee rows start unticked once the company imports Shopee order files.
"""
from datetime import date, datetime
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone
from test_sales_docs import Base
from test_sheet_imports import xlsx

from apps.channels.adapters import MarketplaceOrder, OrderLine
from apps.channels.models import ChannelOrder
from apps.channels.services import get_or_create_channel, import_orders
from apps.settlements.models import ConsignmentPartner
from apps.shops.models import AuditLog
from apps.tax import invoice_batch as batch
from apps.tax import sheet_import
from apps.tax.models import Invoice

D = Decimal
HEAD = ["Tanggal", "No. Pesanan", "SKU", "Jumlah", "Nama Pelanggan", "Saluran Penjualan", "Status", "Penjualan"]


class MarketplaceOnceTests(Base):
    def setUp(self):
        super().setUp()
        ConsignmentPartner.objects.create(store=self.store, name="ABShop")
        self.shopee = get_or_create_channel(self.store, "shopee", name="Toko Shopee")

    def rows(self):
        return [["05/12/2026", "SHP-1", "KBL", 2, "Budi", "Shopee", "Sales", 222000],
                ["05/12/2026", "MT-1", "KBL", 1, "Sari", "ABShop", "Sales", 111000],
                ["05/12/2026", "", "KBL", 1, "Tono", "WhatsApp", "Sales", 111000]]

    def plan(self, skip=()):
        text, _notes = sheet_import.invoice_rows(self.store, xlsx([HEAD, *self.rows()]))
        return batch.parse_paste(self.store, text, inclusive=True, skip_channels=skip)

    def order(self, status="Selesai"):
        return MarketplaceOrder(external_id="SHP-1", buyer_name="Budi", phone="0812", address="Bandung",
            status_text=status, lines=[OrderLine(sku="KBL", quantity=2, unit_price=D(100_000))])

    def live(self, number="SHP-1"):
        return Invoice.objects.filter(store=self.store, order__external_order_id=number).exclude(
            status=Invoice.STATUS_VOID)

    def test_the_order_file_first_then_the_sheet_skips_that_order(self):
        import_orders(self.shopee, [self.order(status="Sedang dikirim")])
        self.assertTrue(ChannelOrder.objects.filter(external_order_id="SHP-1").exists())
        plans = self.plan()
        by_ref = {p.reference or p.buyer_name: p for p in plans}
        self.assertEqual(by_ref["SHP-1"].keep_reason, batch.FROM_ORDER_FILE)
        self.assertEqual(batch.summary(plans)["from_files"], 1)
        made = batch.create_all(self.store, plans)
        self.assertEqual(len(made), 2)                       # the mitra and the direct sale
        self.assertEqual(self.live().count(), 1)              # SHP-1 once, from the order file

    def test_the_sheet_first_then_the_order_file_is_refused_or_replaces_it(self):
        made = batch.create_all(self.store, self.plan())
        sheet = next(i for i in made if i.order.external_order_id == "SHP-1")
        on_hand = self._on_hand()
        refused = import_orders(self.shopee, [self.order()])
        self.assertTrue(any(sheet.number in e for e in refused["errors"]))
        self.assertEqual(refused["created"], 0)

        done = import_orders(self.shopee, [self.order()], replace_sheet=True, imported_by=self.owner)
        self.assertEqual(done["errors"], [])
        self.assertEqual(done["replaced_sheet"], 1)
        sheet.refresh_from_db()
        self.assertEqual(sheet.status, Invoice.STATUS_VOID)
        new = self.live().get()
        self.assertTrue(hasattr(new.order, "channel_order"))
        self.assertEqual(sheet.replaced_by_id, new.pk)
        self.assertEqual(self._on_hand(), on_hand)             # 2 back from the sheet, 2 out again: not 4 out
        self.assertTrue(AuditLog.objects.filter(action="invoice.replaced_by_order_file").exists())

    def test_a_cancelled_order_in_the_file_voids_the_sheet_sale(self):
        made = batch.create_all(self.store, self.plan())
        sheet = next(i for i in made if i.order.external_order_id == "SHP-1")
        on_hand = self._on_hand()
        import_orders(self.shopee, [self.order(status="Batal")], replace_sheet=True)
        sheet.refresh_from_db()
        self.assertEqual(sheet.status, Invoice.STATUS_VOID)
        self.assertFalse(self.live().exists())
        self.assertEqual(self._on_hand(), on_hand + 2)

    def test_a_sheet_invoice_returned_since_is_not_replaced(self):
        from apps.tax import credit_notes
        made = batch.create_all(self.store, self.plan())
        sheet = next(i for i in made if i.order.external_order_id == "SHP-1")
        credit_notes.create_credit_note(sheet, lines=self.lines(sheet), issued_on=sheet.issued_on)
        result = import_orders(self.shopee, [self.order()], replace_sheet=True)
        self.assertTrue(any("tidak bisa diganti" in e for e in result["errors"]), result["errors"])
        sheet.refresh_from_db()
        self.assertNotEqual(sheet.status, Invoice.STATUS_VOID)
        self.assertFalse(ChannelOrder.objects.filter(external_order_id="SHP-1").exists())

    def test_the_sheet_page_unticks_shopee_once_order_files_are_used(self):
        import_orders(self.shopee, [MarketplaceOrder(external_id="SHP-OLD", buyer_name="A", phone="0", address="-",
            status_text="Selesai", lines=[OrderLine(sku="KBL", quantity=1, unit_price=D(100_000))])])
        channels = {row["key"]: row for row in batch.channels_in(self.store, self.plan())}
        self.assertTrue(channels["shopee"]["order_file"])
        self.assertFalse(channels["manual"]["order_file"])
        self.client.force_login(self.owner)
        text, _notes = sheet_import.invoice_rows(self.store, xlsx([HEAD, *self.rows()]))
        page = self.client.post(reverse("merchant-invoice-batch"), {"cara": "tempel", "rows": text,
            "action": "preview", "prices_include_tax": "1"})
        self.assertContains(page, 'name="channel_on" value="shopee">')       # unticked
        self.assertContains(page, "sudah diimpor dari file pesanan")
        plans = page.context["plans"]
        self.assertEqual(sum(1 for p in plans if p.keep_reason == batch.SKIPPED_CHANNEL), 1)
        # ticking it again: the rows are planned (and then made once, as the sheet's own)
        page = self.client.post(reverse("merchant-invoice-batch"), {"cara": "tempel", "rows": text,
            "action": "preview", "prices_include_tax": "1", "channels_seen": "1",
            "channel_key": ["shopee", f"mitra:{ConsignmentPartner.objects.get().pk}", "manual"],
            "channel_on": ["shopee", "manual"]})
        plans = page.context["plans"]
        skipped = [p for p in plans if p.keep_reason == batch.SKIPPED_CHANNEL]
        self.assertEqual([p.reference for p in skipped], ["MT-1"])

    def test_a_stock_out_book_without_prices_leaves_marketplaces_out_from_the_first_check(self):
        # Devan's "Stock Keluar" has order number, SKU, qty and channel but no Penjualan: booked at catalog price,
        # its marketplace sales could never meet the payout, so they start unticked even before any order file.
        rows = [["05/12/2026", "SHP-9", "KBL", 2, "Budi", "Shopee", "Sales", ""],
                ["05/12/2026", "MT-9", "KBL", 1, "Sari", "ABShop", "Sales", ""],
                ["05/12/2026", "", "KBL", 1, "Tono", "WhatsApp", "Sales", ""]]
        text, _notes = sheet_import.invoice_rows(self.store, xlsx([HEAD, *rows]))
        channels = {row["key"]: row for row in batch.channels_in(self.store, batch.parse_paste(self.store, text))}
        self.assertFalse(channels["shopee"]["order_file"])
        self.assertTrue(channels["shopee"]["no_prices"] and channels["shopee"]["leave_out"])
        mitra = f"mitra:{ConsignmentPartner.objects.get().pk}"
        self.assertFalse(channels[mitra]["leave_out"] or channels["manual"]["leave_out"])  # priced from the catalog
        self.assertTrue(channels_with_prices := {row["key"]: row["leave_out"] for row in batch.channels_in(
            self.store, self.plan())})
        self.assertFalse(channels_with_prices["shopee"])     # a sheet with Penjualan keeps its marketplace ticked
        self.client.force_login(self.owner)
        page = self.client.post(reverse("merchant-invoice-batch"), {"cara": "tempel", "rows": text,
            "action": "create"})
        self.assertContains(page, "tanpa harga di file")
        self.assertContains(page, 'name="channel_on" value="shopee">')       # unticked
        self.assertFalse(Invoice.objects.filter(store=self.store).exists())  # the first press only shows the check

    def test_the_import_page_offers_to_replace_sheet_sales(self):
        batch.create_all(self.store, self.plan())
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-import") + "?platform=shopee")
        self.assertContains(page, "sudah dicatat dari impor penjualan Excel")
        self.assertContains(page, 'name="replace_sheet" value="1" checked')

    def _on_hand(self):
        from apps.catalog.models import InventoryLevel
        return sum(level.on_hand for level in InventoryLevel.objects.filter(product=self.kabel))


class SoldBeforeTheBooksTests(Base):
    """Worked example: the books start on 1 Dec 2026 (Saldo awal). Shopee order OLD-1 was placed on 25 Nov for
    222.000 (2 Kabel) and is released on 5 Dec at 199.800 (fees 22.200). Importing the order file books only
    1300 Piutang marketplace 222.000 / 3100 Modal pemilik on 1 Dec: no sale, PPN or stock (the stock counted for
    the Saldo awal already left them out). The income file then settles it like any order: 1300 back to 0, the
    payout account up 199.800, fees 22.200. An order placed on 2 Dec is an ordinary sale."""

    def setUp(self):
        super().setUp()
        from apps.accounting import bank, opening
        self.start = date(2026, 12, 1)
        opening.post_opening(self.store, date=self.start, banks={bank.bank_accounts(self.store)[0]: D(1_000_000)})
        self.shopee = get_or_create_channel(self.store, "shopee", name="Toko Shopee")

    def order(self, number, day):
        return MarketplaceOrder(external_id=number, buyer_name="Budi", phone="0812", address="Bandung",
            status_text="Selesai", placed_at=timezone.make_aware(datetime(2026, 11 if day > 9 else 12, day, 10)),
            lines=[OrderLine(sku="KBL", quantity=2, unit_price=D(111_000))])

    def test_an_order_placed_before_the_start_is_opening_piutang_marketplace(self):
        from test_books import balance

        from apps.accounting.models import JournalLine
        from apps.channels.income import import_income
        from apps.channels.parsers.income import IncomeRow
        from apps.orders.models import InventoryMovement
        on_hand = self._on_hand()
        summary = import_orders(self.shopee, [self.order("OLD-1", 25)], imported_by=self.owner)
        self.assertEqual((summary["errors"], summary["before_books"]), ([], 1))
        order = ChannelOrder.objects.get(external_order_id="OLD-1").order
        self.assertEqual(order.order_type, "opening")
        self.assertEqual(self._on_hand(), on_hand)
        self.assertFalse(InventoryMovement.objects.filter(order_item__order=order).exists())
        from apps.accounting.ledger import post_everything
        post_everything()
        self.assertEqual(balance(self.store, "1300"), D(222_000))
        self.assertEqual(balance(self.store, "4100"), 0)
        lines = JournalLine.objects.filter(entry__store=self.store, account__code="1300")
        self.assertEqual({line.entry.date for line in lines}, {self.start})

        result = import_income(self.shopee, [IncomeRow(order_id="OLD-1", net=D(199_800),
            released_on=date(2026, 12, 5), fees={"commission": D(22_200)}, line=2)])
        self.assertEqual(result["errors"], [])
        self.assertEqual(balance(self.store, "1300"), 0)

        # after the start: an ordinary sale with stock
        import_orders(self.shopee, [self.order("NEW-1", 2)])
        post_everything()
        new = ChannelOrder.objects.get(external_order_id="NEW-1").order
        self.assertEqual(new.order_type, "direct")
        self.assertEqual(self._on_hand(), on_hand - 2)
        self.assertGreater(balance(self.store, "4100"), 0)

    def _on_hand(self):
        from apps.catalog.models import InventoryLevel
        return sum(level.on_hand for level in InventoryLevel.objects.filter(product=self.kabel))
