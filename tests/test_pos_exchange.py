"""Tukar barang di kasir (2026-12-18, "continue what else is missing": the POS exchange of phase 3).

Worked example (PKP 11%, shelf prices include PPN): Sepatu Lari 41 and 42 at Rp500.000 (cost Rp200.000), Sepatu
Pro 41 at Rp650.000, Sandal at Rp200.000, all on the outlet's shelf. A buyer paid Rp500.000 cash for a 41.
- Same price: 41 back for a 42. The 41 returns to the outlet's row, a 42 leaves it, no money moves (the drawer is
  unchanged), the new receipt is paid entirely by the goods brought back.
- Dearer: 41 for the Sepatu Pro: Rp150.000 to pay; handing Rp200.000 gives Rp50.000 change, the drawer gains 150.000.
- Cheaper: 41 for a Sandal: Rp300.000 goes back to the buyer from the drawer.
- Damaged: the 41 stays off the shelf, the replacement still leaves it.
The original receipt is never changed; a credit note and a new receipt carry the swap (InvoiceExchange)."""
from decimal import Decimal

from django.urls import reverse
from test_pos import PosBase, balance

from apps.catalog.models import Product, ProductVariant
from apps.orders.stock import receive_goods, transfer_stock
from apps.orders.variant_stock import at
from apps.pos import services as pos
from apps.pos.models import PosSale, PosTender
from apps.tax.models import Invoice, InvoiceExchange

D = Decimal


class ExchangeAtTheRegisterTests(PosBase):
    def setUp(self):
        super().setUp()
        self.shoe = Product.objects.create(store=self.store, sku="LARI", name="Sepatu Lari", slug="lari",
            price=D(500_000), cost_price=D(200_000))
        self.s41 = ProductVariant.objects.create(product=self.shoe, name="Hitam / 41", sku="LARI-41",
            price=D(500_000), cost_price=D(200_000))
        self.s42 = ProductVariant.objects.create(product=self.shoe, name="Hitam / 42", sku="LARI-42",
            barcode="2000000004200", price=D(500_000), cost_price=D(200_000))
        self.pro = Product.objects.create(store=self.store, sku="PRO-41", name="Sepatu Pro", slug="pro",
            price=D(650_000), cost_price=D(300_000))
        self.sandal = Product.objects.create(store=self.store, sku="SDL", name="Sandal", slug="sandal",
            price=D(200_000), cost_price=D(80_000))
        for size in (self.s41, self.s42):
            receive_goods(store=self.store, product=self.shoe, variant=size, quantity=5, unit_cost=D(200_000),
                warehouse=self.gudang)
            transfer_stock(store=self.store, product=self.shoe, variant=size, quantity=3, source=self.gudang,
                target=self.outlet)
        for product, cost in ((self.pro, 300_000), (self.sandal, 80_000)):
            receive_goods(store=self.store, product=product, quantity=4, unit_cost=D(cost), warehouse=self.gudang)
            transfer_stock(store=self.store, product=product, quantity=2, source=self.gudang, target=self.outlet)
        self.shift = self.open()
        self.sale = self.sell(lines=[{"variant": self.s41, "qty": 1}], tenders=[{"method": "cash", "amount": 500_000}])
        self.item = self.sale.invoice.items.get()

    def swap(self, code, **kwargs):
        return pos.exchange_sale(self.sale, actor=kwargs.pop("actor", self.owner), item=self.item.pk,
            quantity=kwargs.pop("quantity", 1), replacement_code=code, **kwargs)

    def test_another_size_at_the_same_price_moves_no_money(self):
        drawer = balance(self.store, self.drawer)
        new = self.swap("2000000004200")                                   # the 42 scanned by its barcode
        self.assertEqual((at(self.s41, self.outlet), at(self.s42, self.outlet)), (3, 2))
        self.assertEqual(balance(self.store, self.drawer), drawer)
        self.assertEqual(new.change, 0)
        self.assertEqual([t.method for t in new.tenders.all()], [PosTender.EXCHANGE])
        self.assertEqual(new.exchanged_from, self.sale)
        self.assertEqual(new.invoice.status, Invoice.STATUS_PAID)
        self.assertEqual(new.invoice.number[:4], "POS/")
        self.assertEqual(new.invoice.items.get().variant_id, self.s42.pk)
        swap = InvoiceExchange.objects.get(original_invoice=self.sale.invoice)
        self.assertEqual((swap.replacement_invoice, swap.replacement_sku, swap.credit_note.status != "void"),
            (new.invoice, "LARI-42", True))
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.status, PosSale.PAID)                    # the original receipt stands as issued
        self.assertLess(abs(new.total - D(500_000)), 1)

    def test_a_dearer_item_takes_the_difference_with_change(self):
        drawer = balance(self.store, self.drawer)
        new = self.swap("PRO-41", tenders=[{"method": "cash", "amount": 200_000}])
        self.assertEqual(new.change, D(50_000))
        self.assertEqual(balance(self.store, self.drawer) - drawer, D(150_000))
        self.assertEqual(new.invoice.status, Invoice.STATUS_PAID)
        self.assertEqual(self.shelf(self.outlet, self.pro), 1)
        with self.assertRaises(pos.PosError) as caught:
            self.swap("SDL", quantity=1, tenders=[])                         # nothing left to swap on that line
        self.assertIn("1 sampai 0", str(caught.exception))

    def test_a_dearer_item_without_enough_money_is_refused_and_leaves_nothing(self):
        with self.assertRaises(pos.PosError) as caught:
            self.swap("PRO-41", tenders=[{"method": "cash", "amount": 100_000}])
        self.assertIn("kurang", str(caught.exception))
        self.assertFalse(InvoiceExchange.objects.exists())
        self.assertEqual(at(self.s41, self.outlet), 2)

    def test_a_cheaper_item_hands_the_rest_back_from_the_drawer(self):
        drawer = balance(self.store, self.drawer)
        new = self.swap("SDL")
        self.assertEqual(new.change, D(300_000))
        self.assertEqual(drawer - balance(self.store, self.drawer), D(300_000))
        self.assertEqual(new.invoice.status, Invoice.STATUS_PAID)
        self.assertEqual(self.shelf(self.outlet, self.sandal), 1)
        from apps.tax.receipts import credit_balance
        self.assertEqual(credit_balance(self.store, None, pos.WALK_IN), 0)    # nothing left floating on walk-ins
        from django.utils import timezone

        from apps.accounting import controls
        results = {c.key: c for c in controls.run_checks(self.store, timezone.localdate())}
        for key in ("customer_credit", "pos_receipts", "invoice_open_balance"):   # stock setup here skips the books
            if key in results:
                self.assertNotIn(results[key].status, ("warn", "fail", "error"), (key, results[key].summary))

    def test_damaged_goods_stay_off_the_shelf(self):
        self.swap("LARI-42", condition="damaged")
        self.assertEqual((at(self.s41, self.outlet), at(self.s42, self.outlet)), (2, 2))

    def test_refusals(self):
        with self.assertRaises(pos.PosError) as caught:
            self.swap("LARI-42", actor=self.kasir)
        self.assertIn("Minta manajer", str(caught.exception))
        with self.assertRaises(pos.PosError) as caught:
            self.swap("LARI-41")
        self.assertIn("sama", str(caught.exception))
        with self.assertRaises(pos.PosError) as caught:
            self.swap("LARI")
        self.assertIn("varian", str(caught.exception))
        new = self.swap("LARI-42")
        for receipt in (self.sale, new):                                     # both halves of a swap stay
            with self.assertRaises(pos.PosError) as caught:
                pos.void_sale(receipt, actor=self.owner)
            self.assertIn("tukar barang", str(caught.exception))
        pos.close_shift(self.shift, counted_cash=pos.drawer_balance(self.register), actor=self.owner)
        other = PosSale.objects.exclude(pk__in=[self.sale.pk, new.pk])
        self.assertFalse(other.exists())
        with self.assertRaises(pos.PosError) as caught:
            pos.exchange_sale(new, actor=self.owner, item=new.invoice.items.get().pk, quantity=1,
                replacement_code="LARI-41")
        self.assertIn("Buka shift", str(caught.exception))

    def test_the_same_key_returns_the_first_swap(self):
        first = self.swap("LARI-42", idem_key="abc")
        again = self.swap("LARI-42", idem_key="abc")
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(InvoiceExchange.objects.count(), 1)

    def test_the_page_offers_the_other_sizes_and_prints_the_new_receipt(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-pos-exchange", args=[self.sale.pk])
        page = self.client.get(url)
        self.assertContains(page, 'data-sku="LARI-42"')
        self.assertContains(page, "stok 3")
        response = self.client.post(url, {"item": self.item.pk, "quantity": "1", "condition": "good",
            "replacement": "LARI-42", "method": "cash", "amount": "", "idem": "k1"})
        new = PosSale.objects.get(exchanged_from=self.sale)
        self.assertRedirects(response, reverse("merchant-pos-receipt", args=[new.pk]) + "?print=1",
            fetch_redirect_response=False)
        receipt = self.client.get(reverse("merchant-pos-receipt", args=[new.pk]))
        self.assertContains(receipt, f"Tukar barang dari struk {self.sale.number}")
        self.assertContains(receipt, f"Barang ditukar: struk {new.number}.")           # the message shows here
        self.assertContains(receipt, "Barang ditukar")
        shift = self.client.get(reverse("merchant-pos-shift", args=[self.shift.pk]))
        self.assertContains(shift, "tukar")
