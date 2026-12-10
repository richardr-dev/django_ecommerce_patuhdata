"""A return whose goods are already here is settled at once from the return dialog ("Barang sudah saya
terima"): the return request, the credit note and the stock movement happen in one transaction, the
return shows on Retur & penukaran, and a size comes back as that size."""
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.accounting.controls import _balances, invoice_open_balance, stock_movements
from apps.catalog.models import Product, ProductVariant
from apps.orders.models import InventoryMovement, ReturnRequest
from apps.orders.stock import receive_goods, record_opening_balances
from apps.tax.models import CreditNote
from apps.tax.sales import create_sales_invoice

D = Decimal


class ReceivedReturnTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        record_opening_balances(self.store)    # the fixture sets stock without movements
        self.inv = self.invoice(kabel=2, credit=True)
        self.line = self.inv.order.items.get()
        self.url = reverse("merchant-invoice-detail", args=[self.inv.pk])

    def post(self, **extra):
        data = {"order_item": self.line.pk, "request_type": "return_refund", "reason": "defective",
            "quantity": "1", "next": self.url, "received": "1", "condition": "good",
            "refund_method": "credit", "issued_on": self.today.isoformat()}
        data.update(extra)
        return self.client.post(reverse("merchant-return-create", args=[self.inv.order.id]), data)

    def checks(self):
        balances = _balances(self.store)
        return (invoice_open_balance(self.store, self.today, balances).status,
            stock_movements(self.store, self.today, balances).status)

    def test_goods_in_hand_settle_at_once_with_stock_and_credit_note(self):
        self.assertEqual(self.on_hand(self.kabel), 98)
        response = self.post()
        ret = ReturnRequest.objects.get(order=self.inv.order)
        self.assertRedirects(response, reverse("merchant-return-detail", args=[ret.pk]))
        self.assertEqual((ret.status, ret.condition, ret.quantity), ("refunded", "good", 1))
        note = ret.credit_note
        self.assertEqual(note.invoice, self.inv)
        self.assertEqual(self.on_hand(self.kabel), 99)    # one unit back on the shelf
        moves = InventoryMovement.objects.filter(source_type="credit_note", source_id=str(note.pk))
        self.assertEqual(sum(m.new_on_hand - m.previous_on_hand for m in moves), 1)
        self.assertEqual(self.checks(), ("ok", "ok"))
        listed = self.client.get(reverse("merchant-returns"))
        self.assertContains(listed, reverse("merchant-return-detail", args=[ret.pk]))

    def test_damaged_goods_get_a_credit_note_but_stay_off_the_shelf(self):
        self.post(condition="damaged", quantity="0")
        ret = ReturnRequest.objects.get(order=self.inv.order)
        self.assertEqual(ret.status, "refunded")
        self.assertEqual(ret.credit_note.items.get().quantity, 2)   # 0 = every unit
        self.assertEqual(self.on_hand(self.kabel), 98)
        self.assertFalse(InventoryMovement.objects.filter(source_type="credit_note").exclude(kind="return_kept").exists())
        self.assertEqual(self.checks(), ("ok", "ok"))

    def test_goods_kept_for_promotion_move_their_cost_to_6250(self):
        from apps.accounting.ledger import live_entry
        from apps.tax.credit_notes import void_credit_note
        self.post(condition="promo", quantity="1")
        ret = ReturnRequest.objects.get(order=self.inv.order)
        note = ret.credit_note
        self.assertEqual((ret.status, ret.condition), ("refunded", "promo"))
        self.assertEqual(self.on_hand(self.kabel), 98)          # not back on the shelf
        cost = self.kabel.cost_price
        entry = live_entry(self.store, "credit_note_promo", note.pk)
        lines = {line.account.code: line.debit - line.credit for line in entry.lines.select_related("account")}
        self.assertEqual(lines, {"6250": cost, "5100": -cost})
        self.assertEqual(self.checks(), ("ok", "ok"))
        page = self.client.get(reverse("merchant-return-detail", args=[ret.pk]))
        self.assertContains(page, "dipakai untuk promosi")
        void_credit_note(note, actor=self.owner)
        self.assertIsNone(live_entry(self.store, "credit_note_promo", note.pk))

    def test_a_refusal_leaves_nothing_behind(self):
        self.post(quantity="0")
        response = self.post(quantity="1")      # everything was already credited
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.assertEqual(ReturnRequest.objects.filter(order=self.inv.order).count(), 1)
        self.assertEqual(CreditNote.objects.filter(invoice=self.inv).count(), 1)

    def test_without_the_tick_it_is_only_recorded(self):
        self.post(received="")
        ret = ReturnRequest.objects.get(order=self.inv.order)
        self.assertEqual((ret.status, ret.credit_note_id), ("requested", None))
        self.assertEqual(self.on_hand(self.kabel), 98)

    def test_the_dialog_offers_the_tick(self):
        page = self.client.get(self.url)
        self.assertContains(page, 'name="received"')
        self.assertContains(page, f'name="issued_on" value="{self.today.isoformat()}"')


class ReceivedSizeReturnTests(Base):
    """Two sizes of one product on one invoice: returning L restocks and credits L, never M."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        record_opening_balances(self.store)
        self.kaos = Product.objects.create(store=self.store, sku="KAOS", name="Kaos", slug="kaos", price=80_000)
        self.m = ProductVariant.objects.create(product=self.kaos, name="M", sku="KAOS-M", cost_price=D(40_000))
        self.l = ProductVariant.objects.create(product=self.kaos, name="L", sku="KAOS-L", price=D(90_000),
            cost_price=D(45_000))
        for variant in (self.m, self.l):
            receive_goods(store=self.store, product=self.kaos, variant=variant, quantity=5,
                unit_cost=variant.cost_price)
        self.inv = create_sales_invoice(self.store, lines=[
            {"variant": self.m, "qty": 2, "unit_price": D(80_000)},
            {"variant": self.l, "qty": 1, "unit_price": D(90_000)}],
            buyer_name="Budi", customer=self.customer, on_credit=True)

    def test_the_size_returned_comes_back(self):
        line_l = self.inv.order.items.get(variant=self.l)
        self.client.post(reverse("merchant-return-create", args=[self.inv.order.id]), {
            "order_item": line_l.pk, "request_type": "return_refund", "reason": "wrong_size", "quantity": "1",
            "received": "1", "condition": "good", "refund_method": "credit"})
        ret = ReturnRequest.objects.get(order=self.inv.order)
        item = ret.credit_note.items.get()
        self.assertEqual((item.variant, item.line_total), (self.l, D(90_000)))
        for v in (self.m, self.l):
            v.refresh_from_db()
        self.assertEqual((self.m.stock, self.l.stock), (3, 5))


class ReturOrTukarDialogTests(Base):
    """One "Retur / tukar" button; the dialog offers both and opens on the one asked for."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.inv = self.invoice(kabel=2, credit=True)
        self.url = reverse("merchant-invoice-detail", args=[self.inv.pk])

    def test_one_button_and_both_choices(self):
        page = self.client.get(self.url)
        self.assertContains(page, 'data-open="return-dialog"', count=1)
        self.assertContains(page, 'value="retur" data-rt-mode')
        self.assertContains(page, 'value="tukar" data-rt-mode')
        self.assertContains(page, 'data-start="retur"')
        self.assertNotContains(page, 'name="request_type"><option')   # no second "tukar" inside the retur form

    def test_tukar_link_opens_on_tukar(self):
        page = self.client.get(self.url + "?tukar=1")
        self.assertContains(page, 'data-start="tukar"')
        self.assertContains(page, "data-autoopen")

    def test_paid_through_a_channel_is_not_shown_as_owed(self):
        self.inv.status = "paid"
        self.inv.save(update_fields=["status"])
        page = self.client.get(self.url)
        self.assertEqual(page.context["amount_due"], 0)
        self.assertEqual((page.context["amount_paid"], page.context["paid_pct"]), (self.inv.total, 100))
        self.assertContains(page, "Lunas lewat")

    def test_an_invoice_paid_through_the_shop_payment_stays_paid_after_a_return(self):
        from apps.orders.models import PaymentTransaction
        from apps.tax.posting import status_for
        PaymentTransaction.objects.create(order=self.inv.order, provider="demo", external_id="gw-1",
            status="succeeded", amount=self.inv.total)
        self.inv.status = "paid"
        self.inv.save(update_fields=["status"])
        self.assertEqual(status_for(self.inv), "paid")     # no InvoicePayment rows, yet paid

    def test_the_lookup_finds_invoices_by_buyer_and_opens_the_chosen_kind(self):
        page = self.client.get(reverse("merchant-return-lookup"), {"q": self.inv.buyer_name[:3], "jenis": "tukar"})
        self.assertContains(page, self.inv.number)
        self.assertContains(page, "?tukar=1")
        self.assertContains(self.client.get(reverse("merchant-return-lookup"), {"q": "zzz-tidak-ada"}),
            "Tidak ada invoice")


class SettleOpenReturnTests(Base):
    """A return request recorded earlier (no photo, not approved) is settled at once when the goods are here,
    and the invoice's return form then offers only the units left."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        record_opening_balances(self.store)
        self.inv = self.invoice(kabel=2, credit=True)
        self.line = self.inv.order.items.get()
        self.ret = ReturnRequest.objects.create(order=self.inv.order, order_item=self.line, quantity=1,
            request_type="return_refund", reason="defective")

    def test_settle_now_skips_the_steps(self):
        url = reverse("merchant-return-detail", args=[self.ret.pk])
        self.assertContains(self.client.get(url), 'value="settle_now"')
        self.client.post(url, {"action": "settle_now", "condition": "good", "refund_method": "credit",
            "issued_on": self.today.isoformat()})
        self.ret.refresh_from_db()
        self.assertEqual((self.ret.status, self.ret.condition), ("refunded", "good"))
        self.assertEqual(self.on_hand(self.kabel), 99)
        page = self.client.get(url)
        self.assertContains(page, "Retur selesai")
        self.assertEqual(page.context["returned_units"], 1)
        invoice_page = self.client.get(reverse("merchant-invoice-detail", args=[self.inv.pk]))
        self.assertContains(invoice_page, "sisa 1 dari 2")

    def test_list_tabs_group_the_statuses(self):
        page = self.client.get(reverse("merchant-returns"), {"status": "open"})
        self.assertContains(page, reverse("merchant-return-detail", args=[self.ret.pk]))
        self.assertEqual(dict((k, n) for k, _label, n in page.context["statuses"])["open"], 1)
        done = self.client.get(reverse("merchant-returns"), {"status": "done"})
        self.assertNotContains(done, reverse("merchant-return-detail", args=[self.ret.pk]))


class ParcelReturnTests(Base):
    """Two items of one sale come back together: one credit note, both restocked, two rows on the list."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        record_opening_balances(self.store)
        self.inv = self.invoice(kabel=2, lampu=1, credit=True)
        self.kabel_line = self.inv.order.items.get(product=self.kabel)
        self.lampu_line = self.inv.order.items.get(product=self.lampu)
        self.url = reverse("merchant-invoice-detail", args=[self.inv.pk])

    def test_one_credit_note_for_the_parcel(self):
        kabel_before, lampu_before = self.on_hand(self.kabel), self.on_hand(self.lampu)
        self.client.post(reverse("merchant-return-create", args=[self.inv.order.id]), {
            "pick": [self.kabel_line.pk, self.lampu_line.pk], f"qty_{self.kabel_line.pk}": "2",
            f"qty_{self.lampu_line.pk}": "1", "request_type": "return_refund", "reason": "wrong_item",
            "received": "1", "condition": "good", "refund_method": "credit", "next": self.url})
        rets = list(ReturnRequest.objects.filter(order=self.inv.order).order_by("pk"))
        self.assertEqual(len(rets), 2)
        self.assertEqual({r.credit_note_id for r in rets}, {rets[0].credit_note_id})
        self.assertEqual({r.status for r in rets}, {"refunded"})
        self.assertEqual(rets[0].credit_note.items.count(), 2)
        self.assertEqual((self.on_hand(self.kabel), self.on_hand(self.lampu)), (kabel_before + 2, lampu_before + 1))
        page = self.client.get(reverse("merchant-return-detail", args=[rets[1].pk]))
        self.assertEqual(page.context["returned_units"], 1)
        self.assertContains(page, "Satu nota kredit dengan")

    def test_nothing_ticked_records_nothing(self):
        self.client.post(reverse("merchant-return-create", args=[self.inv.order.id]), {
            "request_type": "return_refund", "received": "1", "condition": "good", "next": self.url})
        self.assertFalse(ReturnRequest.objects.filter(order=self.inv.order).exists())

    def test_the_form_lists_every_item_and_the_invoice_list_has_the_shortcut(self):
        page = self.client.get(self.url)
        self.assertContains(page, 'name="pick"', count=2)
        listing = self.client.get(reverse("merchant-sales-invoices"))
        self.assertContains(listing, f"{self.url}?retur=1")


class ReturnDocumentsTests(ParcelReturnTests):
    """After a parcel return: each invoice line says what came back, and the credit note names its returns,
    shows the promotion entry and offers a WhatsApp message to the buyer."""

    def test_invoice_lines_and_credit_note(self):
        self.client.post(reverse("merchant-return-create", args=[self.inv.order.id]), {
            "pick": [self.kabel_line.pk, self.lampu_line.pk], f"qty_{self.kabel_line.pk}": "1",
            f"qty_{self.lampu_line.pk}": "1", "request_type": "return_refund", "reason": "wrong_item",
            "received": "1", "condition": "promo", "refund_method": "credit", "next": self.url})
        rets = list(ReturnRequest.objects.filter(order=self.inv.order).order_by("pk"))
        page = self.client.get(self.url)
        self.assertContains(page, "↳ Diretur 1", count=2)
        self.assertContains(page, f"Retur #{rets[0].pk}", count=1)   # each line names its own return
        note = rets[0].credit_note
        detail = self.client.get(reverse("merchant-credit-note-detail", args=[note.pk]))
        self.assertContains(detail, f"Retur #{rets[1].pk}")
        self.assertContains(detail, "Kirim lewat WhatsApp")
        self.assertContains(detail, "Sampel")                    # the 6250 entry is in the journal card
        self.assertContains(detail, "Dipakai untuk promosi")
