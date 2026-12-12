"""Nota debit (retur ke supplier) and paying several bills at once."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.urls import reverse
from test_sales_docs import Base

from apps.accounting import controls, supplier_notes
from apps.accounting.ledger import INPUT_VAT, INVENTORY, PAYABLE, account_balances
from apps.accounting.models import Bill, Supplier
from apps.accounting.payables import create_bill, receive_bill
from apps.orders.models import InventoryMovement
from apps.shops.models import StoreStaff
from apps.tax.models import TaxProfile


def balances(store):
    return {a.code: a.balance for a in account_balances(store)}


class DebitNoteTests(Base):
    def setUp(self):
        super().setUp()
        self.supplier = Supplier.objects.create(store=self.store, name="PT Kabel")
        self.bill = create_bill(self.store, supplier=self.supplier, bill_date=self.today, actor=self.owner,
            due_date=self.today + timedelta(days=14), tax=Decimal(110_000),
            lines=[{"description": "Kabel", "qty": Decimal(10), "unit_price": Decimal(100_000), "sku": "KBL"}])
        receive_bill(self.bill, actor=self.owner)
        self.item = self.bill.items.get()
        self.before = balances(self.store)

    def delta(self, code):
        return balances(self.store).get(code, 0) - self.before.get(code, 0)

    def test_returning_goods_lowers_the_debt_stock_and_inventory(self):
        note = supplier_notes.create_debit_note(self.bill, quantities={self.item.pk: 4}, reason="rusak",
            note_date=self.today, actor=self.owner)
        self.assertEqual((note.subtotal, note.tax, note.total), (Decimal(400_000), Decimal(44_000), Decimal(444_000)))
        self.assertEqual(self.on_hand(self.kabel), 106)                              # 100 + 10 received - 4 returned
        self.assertEqual(self.delta(PAYABLE), Decimal(-444_000))                      # the debt goes down
        self.assertEqual(self.delta(INVENTORY), Decimal(-400_000))
        self.assertEqual(self.delta(INPUT_VAT), Decimal(-44_000))                     # PKP: PPN masukan reversed
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.amount_due, Decimal(1_110_000 - 444_000))
        self.assertEqual(InventoryMovement.objects.filter(kind="purchase_return").get().quantity, 4)

    def test_voiding_a_note_puts_everything_back(self):
        note = supplier_notes.create_debit_note(self.bill, quantities={self.item.pk: 4}, reason="rusak",
            note_date=self.today, actor=self.owner)
        supplier_notes.void_debit_note(note, reason="salah ketik jumlah", actor=self.owner)
        note.refresh_from_db()
        self.assertEqual((note.status, note.void_reason, note.voided_by), ("void", "salah ketik jumlah", self.owner))
        self.assertEqual(self.on_hand(self.kabel), 110)                               # the 4 units are back
        for code in (PAYABLE, INVENTORY, INPUT_VAT):
            self.assertEqual(self.delta(code), 0, code)                               # entry reversed
        self.bill.refresh_from_db()
        self.assertEqual((self.bill.amount_due, self.bill.status), (Decimal(1_110_000), Bill.STATUS_OPEN))
        self.assertEqual(supplier_notes.returnable(self.item), 10)                    # may be returned again
        with self.assertRaises(supplier_notes.NoteError):
            supplier_notes.void_debit_note(note, reason="lagi", actor=self.owner)    # never twice

    def test_voiding_needs_a_reason_and_works_from_the_page(self):
        note = supplier_notes.create_debit_note(self.bill, quantities={self.item.pk: 2}, reason="rusak",
            note_date=self.today, actor=self.owner)
        with self.assertRaises(supplier_notes.NoteError):
            supplier_notes.void_debit_note(note, reason=" ", actor=self.owner)
        self.client.force_login(self.owner)
        url = reverse("merchant-debit-note", args=[note.pk])
        self.assertContains(self.client.get(url), "Batalkan nota debit")
        self.client.post(url, {"action": "void", "reason": "dobel"})
        note.refresh_from_db()
        self.assertEqual(note.status, "void")
        page = self.client.get(url)
        self.assertContains(page, "Nota debit ini dibatalkan")
        self.assertNotContains(page, 'data-open="dn-void"')

    def test_cannot_return_more_than_received_or_already_returned(self):
        supplier_notes.create_debit_note(self.bill, quantities={self.item.pk: 8}, reason="x", note_date=self.today)
        with self.assertRaises(supplier_notes.NoteError):
            supplier_notes.create_debit_note(self.bill, quantities={self.item.pk: 3}, reason="x", note_date=self.today)
        with self.assertRaises(supplier_notes.NoteError):
            supplier_notes.create_debit_note(self.bill, quantities={}, reason="x", note_date=self.today)
        with self.assertRaises(supplier_notes.NoteError):
            supplier_notes.create_debit_note(self.bill, quantities={self.item.pk: 1}, reason="", note_date=self.today)

    def test_goods_not_yet_received_cannot_go_back(self):
        later = create_bill(self.store, supplier=self.supplier, bill_date=self.today,
            lines=[{"description": "Kabel", "qty": Decimal(5), "unit_price": Decimal(100_000), "sku": "KBL"}])
        with self.assertRaises(supplier_notes.NoteError):
            supplier_notes.create_debit_note(later, quantities={later.items.get().pk: 1}, reason="x", note_date=self.today)

    def test_a_note_above_what_is_unpaid_leaves_a_supplier_credit(self):
        from apps.accounting.payables import pay_bill
        pay_bill(self.bill, amount=Decimal(1_000_000), paid_on=self.today, actor=self.owner)
        note = supplier_notes.create_debit_note(self.bill, quantities={self.item.pk: 10}, reason="x",
            note_date=self.today)
        self.assertEqual((note.total, note.credit_amount), (Decimal(1_110_000), Decimal(1_000_000)))
        self.assertEqual(note.supplier_credit.remaining, Decimal(1_000_000))         # used on a next bill or refunded
        self.bill.refresh_from_db()
        self.assertEqual((self.bill.amount_due, self.bill.status), (0, Bill.STATUS_PAID))
        self.assertEqual(self.on_hand(self.kabel), 100)                               # all 10 went back

    def test_a_returned_in_full_bill_is_settled_and_a_non_pkp_loses_no_vat_entry(self):
        TaxProfile.objects.filter(store=self.store).update(is_pkp=False)
        plain = create_bill(self.store, supplier=self.supplier, bill_date=self.today, tax=Decimal(110_000),
            lines=[{"description": "Kabel", "qty": Decimal(2), "unit_price": Decimal(100_000), "sku": "KBL"}])
        receive_bill(plain, actor=self.owner)
        vat_before = balances(self.store).get(INPUT_VAT, 0)
        supplier_notes.create_debit_note(plain, quantities={plain.items.get().pk: 2}, reason="salah kirim", note_date=self.today)
        plain.refresh_from_db()
        self.assertEqual(plain.amount_due, 0)                                          # 200.000 + 110.000 PPN, all returned
        self.assertEqual(plain.status, Bill.STATUS_PAID)
        self.assertEqual(balances(self.store).get(INPUT_VAT, 0), vat_before)

    def test_ledger_and_aging_still_agree_after_notes(self):
        supplier_notes.create_debit_note(self.bill, quantities={self.item.pk: 4}, reason="rusak", note_date=self.today)
        self.assertEqual(controls.payable(self.store, self.today, balances(self.store)).status, controls.OK)

    def test_pay_several_bills_at_once(self):
        second = create_bill(self.store, supplier=self.supplier, bill_date=self.today,
            lines=[{"description": "Jasa", "qty": 1, "unit_price": Decimal(300_000)}], category="6200")
        payments = supplier_notes.pay_bills([(self.bill, Decimal(500_000)), (second, Decimal(300_000))],
            paid_on=self.today, actor=self.owner, reference="TRF-1")
        self.assertEqual(len(payments), 2)
        second.refresh_from_db()
        self.assertEqual(second.status, Bill.STATUS_PAID)
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.status, Bill.STATUS_PARTIAL)
        other = Supplier.objects.create(store=self.store, name="Lain")
        foreign = create_bill(self.store, supplier=other, bill_date=self.today,
            lines=[{"description": "X", "qty": 1, "unit_price": Decimal(1000)}], category="6200")
        with self.assertRaises(supplier_notes.NoteError):                              # one supplier per payment
            supplier_notes.pay_bills([(self.bill, Decimal(1)), (foreign, Decimal(1))], paid_on=self.today)
        with self.assertRaises(supplier_notes.NoteError):                              # all or nothing
            supplier_notes.pay_bills([(self.bill, Decimal(1000)), (second, Decimal(1))], paid_on=self.today)


class SupplierPageTests(Base):
    def setUp(self):
        super().setUp()
        self.supplier = Supplier.objects.create(store=self.store, name="PT Kabel")
        self.maker = User.objects.create_user("maker", password="x")
        StoreStaff.objects.create(store=self.store, user=self.maker, role="finance")
        self.bill = create_bill(self.store, supplier=self.supplier, bill_date=self.today, actor=self.maker,
            lines=[{"description": "Kabel", "qty": Decimal(5), "unit_price": Decimal(100_000), "sku": "KBL"}])
        receive_bill(self.bill, actor=self.owner)

    def test_debit_note_pages_and_double_submit(self):
        self.client.force_login(self.owner)
        item = self.bill.items.get()
        page = self.client.get(reverse("merchant-debit-note-new") + f"?bill={self.bill.pk}")
        self.assertContains(page, "Retur ke supplier")
        form = {"bill": self.bill.pk, f"qty_{item.pk}": "2", "reason": "rusak", "note_date": self.today.isoformat(), "idem": "dn1"}
        self.client.post(reverse("merchant-debit-note-new"), form)
        self.client.post(reverse("merchant-debit-note-new"), form)
        from apps.accounting.models import DebitNote
        self.assertEqual(DebitNote.objects.count(), 1)
        note = DebitNote.objects.get()
        self.assertContains(self.client.get(reverse("merchant-debit-note", args=[note.pk])), note.number)
        self.assertContains(self.client.get(reverse("merchant-debit-notes")), note.number)
        self.assertContains(self.client.get(reverse("merchant-bill-detail", args=[self.bill.pk])), "Nota debit")

    def test_the_multi_payment_page_pays_and_respects_the_maker_rule(self):
        self.client.force_login(self.maker)                                            # made the bill: may not pay it
        self.assertContains(self.client.get(reverse("merchant-supplier-pay", args=[self.supplier.pk])), "Bayar beberapa")
        self.client.post(reverse("merchant-supplier-pay", args=[self.supplier.pk]),
            {f"amount_{self.bill.pk}": "500000", "paid_on": self.today.isoformat(), "method": "transfer", "idem": "p1"})
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.status, "open")
        self.client.force_login(self.owner)
        self.client.post(reverse("merchant-supplier-pay", args=[self.supplier.pk]),
            {f"amount_{self.bill.pk}": "500000", "paid_on": self.today.isoformat(), "method": "transfer", "idem": "p2"})
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.status, "paid")


class VariantDebitNoteTests(Base):
    """A size bought on a bill goes back to the supplier on its own: worked example.

    Bill: 10 x KAOS-M at 40.000 (PPN 44.000), received into Gudang. Nota debit 3 x KAOS-M:
    subtotal 120.000, PPN 13.200, total 133.200; KAOS-M stock 10 -> 7 (its warehouse rows too), Persediaan
    -120.000, PPN masukan -13.200, Utang usaha -133.200. Void: back to 10 and every account back to zero."""

    def setUp(self):
        super().setUp()
        from apps.catalog.models import Product, ProductVariant
        self.kaos = Product.objects.create(store=self.store, sku="KAOS", name="Kaos", slug="kaos", price=80_000)
        self.m = ProductVariant.objects.create(product=self.kaos, name="M", sku="KAOS-M", cost_price=Decimal(40_000))
        self.supplier = Supplier.objects.create(store=self.store, name="PT Konveksi")
        self.bill = create_bill(self.store, supplier=self.supplier, bill_date=self.today, actor=self.owner,
            due_date=self.today + timedelta(days=14), tax=Decimal(44_000),
            lines=[{"description": "Kaos M", "qty": Decimal(10), "unit_price": Decimal(40_000), "sku": "KAOS-M"}])
        receive_bill(self.bill, actor=self.owner)
        self.item = self.bill.items.get()
        self.before = balances(self.store)

    def delta(self, code):
        return balances(self.store).get(code, 0) - self.before.get(code, 0)

    def stock(self):
        from apps.orders import variant_stock
        self.m.refresh_from_db()
        return self.m.stock, sum(qty for _, qty in variant_stock.locations(self.m))

    def test_a_size_goes_back_and_comes_back_on_void(self):
        self.assertEqual(self.item.variant_id, self.m.pk)
        self.assertEqual(self.stock(), (10, 10))
        note = supplier_notes.create_debit_note(self.bill, quantities={self.item.pk: 3}, reason="jahitan lepas",
            note_date=self.today, actor=self.owner)
        self.assertEqual((note.subtotal, note.tax, note.total), (Decimal(120_000), Decimal(13_200), Decimal(133_200)))
        self.assertEqual(self.stock(), (7, 7))                                        # the size and its rows
        move = InventoryMovement.objects.get(kind="purchase_return")
        self.assertEqual((move.variant_id, move.quantity), (self.m.pk, 3))
        self.assertEqual(self.delta(PAYABLE), Decimal(-133_200))
        self.assertEqual(self.delta(INVENTORY), Decimal(-120_000))
        self.assertEqual(self.delta(INPUT_VAT), Decimal(-13_200))
        self.assertEqual(supplier_notes.returnable(self.item), 7)
        supplier_notes.void_debit_note(note, reason="salah barang", actor=self.owner)
        self.assertEqual(self.stock(), (10, 10))
        for code in (PAYABLE, INVENTORY, INPUT_VAT):
            self.assertEqual(self.delta(code), 0, code)
        from apps.orders import variant_stock
        self.assertFalse(variant_stock.drift(self.store))

    def test_a_size_already_sold_cannot_go_back(self):
        from apps.orders.stock import stock_out
        stock_out(store=self.store, product=self.kaos, variant=self.m, quantity=9, kind="adjust", reason="terjual")
        with self.assertRaises(supplier_notes.NoteError):
            supplier_notes.create_debit_note(self.bill, quantities={self.item.pk: 3}, reason="rusak",
                note_date=self.today, actor=self.owner)
        self.assertEqual(self.stock(), (1, 1))                                        # nothing moved

    def test_the_form_names_the_size(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-debit-note-new") + f"?bill={self.bill.pk}")
        self.assertContains(page, "SKU KAOS-M")


class DebitNoteEntryTests(Base):
    def test_the_menu_link_without_a_bill_goes_to_the_bill_list(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("merchant-debit-note-new"))   # Ringkasan pembelian links it bare
        self.assertRedirects(response, reverse("merchant-bills"), fetch_redirect_response=False)
