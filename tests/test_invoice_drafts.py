"""Invoice drafts on the one invoice form: saving books nothing, issuing goes through create_sales_invoice."""
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.accounting.models import JournalEntry
from apps.tax.models import CreditNote, Invoice, InvoiceDraft

NEW = reverse("merchant-invoice-new")
DRAFTS = reverse("merchant-invoice-drafts")


class DraftForm(Base):
    """A signed-in owner and the invoice form's fields."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def form(self, buyer="Budi", qty="2", **extra):
        return {"idem": "", "buyer_name": buyer, "issued_on": self.today.isoformat(), "payment_status": "credit",
            "channel": "manual", "product[]": [str(self.kabel.pk)], "description[]": [""], "qty[]": [qty],
            "unit_price[]": ["100.000"], "line_discount[]": [""], "unit[]": [""], "note[]": [""], "code[]": [""],
            **extra}



class DraftTests(DraftForm):
    def test_a_draft_takes_no_number_stock_or_journal(self):
        entries = JournalEntry.objects.count()
        response = self.client.post(NEW, self.form(next="draft"))
        self.assertRedirects(response, NEW, fetch_redirect_response=False)
        draft = InvoiceDraft.objects.get()
        self.assertEqual((draft.buyer_name, draft.line_count, draft.subtotal), ("Budi", 1, Decimal(200_000)))
        self.assertFalse(Invoice.objects.exists())
        self.assertEqual(self.on_hand(self.kabel), 100)
        self.assertEqual(JournalEntry.objects.count(), entries)
        page = self.client.get(NEW)
        self.assertContains(page, "Draft invoice")
        self.assertContains(page, f"?draft={draft.pk}")

    def test_an_unfinished_draft_is_kept_as_typed(self):
        self.client.post(NEW, {"buyer_name": "", "next": "draft", "product[]": [""], "description[]": ["Jasa"],
            "qty[]": ["abc"], "unit_price[]": [""]})
        draft = InvoiceDraft.objects.get()
        page = self.client.get(NEW + f"?draft={draft.pk}")
        self.assertContains(page, "Lanjutkan draft invoice")
        self.assertContains(page, f'name="draft_id" value="{draft.pk}"')

    def test_opening_a_draft_fills_the_form_and_saving_it_removes_the_draft(self):
        self.client.post(NEW, self.form(buyer="Sari", next="draft"))
        draft = InvoiceDraft.objects.get()
        page = self.client.get(NEW + f"?draft={draft.pk}")
        self.assertContains(page, 'value="Sari"')
        self.client.post(NEW + f"?draft={draft.pk}", self.form(buyer="Sari", draft_id=str(draft.pk), idem="d-1"))
        self.assertEqual(Invoice.objects.get().buyer_name, "Sari")
        self.assertFalse(InvoiceDraft.objects.exists())

    def test_saving_an_open_draft_again_updates_it(self):
        self.client.post(NEW, self.form(next="draft"))
        draft = InvoiceDraft.objects.get()
        self.client.post(NEW, self.form(qty="5", next="draft", draft_id=str(draft.pk)))
        draft.refresh_from_db()
        self.assertEqual((InvoiceDraft.objects.count(), draft.subtotal), (1, Decimal(500_000)))

    def test_issue_many_drafts_each_its_own_invoice_and_a_refused_one_stays(self):
        self.client.post(NEW, self.form(buyer="A", next="draft"))
        self.client.post(NEW, self.form(buyer="B", qty="500", next="draft"))   # more than the shelf holds
        self.client.post(NEW, self.form(buyer="C", qty="3", next="draft"))
        picked = [str(pk) for pk in InvoiceDraft.objects.values_list("pk", flat=True)]
        self.client.post(DRAFTS, {"action": "issue", "draft": picked})
        self.assertEqual(sorted(Invoice.objects.values_list("buyer_name", flat=True)), ["A", "C"])
        self.assertEqual(self.on_hand(self.kabel), 95)
        left = InvoiceDraft.objects.get()
        self.assertEqual(left.buyer_name, "B")
        self.assertTrue(left.error)
        self.client.post(DRAFTS, {"action": "issue", "draft": picked})   # pressed again: nothing twice
        self.assertEqual(Invoice.objects.count(), 2)

    def test_delete_drafts(self):
        self.client.post(NEW, self.form(next="draft"))
        self.client.post(DRAFTS, {"action": "delete", "draft": [str(InvoiceDraft.objects.get().pk)]})
        self.assertFalse(InvoiceDraft.objects.exists())

    def test_drafts_of_another_store_are_out_of_reach(self):
        from django.contrib.auth.models import User

        from apps.shops.models import Store
        other_owner = User.objects.create_user("other-owner")
        other = Store.objects.create(owner=other_owner, name="Lain", slug="lain")
        foreign = InvoiceDraft.objects.create(store=other, buyer_name="X", data={"buyer_name": ["X"]})
        self.assertNotContains(self.client.get(NEW + f"?draft={foreign.pk}"), "Lanjutkan draft")
        self.client.post(DRAFTS, {"action": "delete", "draft": [str(foreign.pk)]})
        self.assertTrue(InvoiceDraft.objects.filter(pk=foreign.pk).exists())


MANY = NEW + "?banyak=1"


class MultiPage(Base):
    """Helpers that post the Banyak invoice page as the browser does."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def card(self, key, buyer, qty="2", **extra):
        fields = {"buyer_name": buyer, "issued_on": self.today.isoformat(), "payment_status": "credit",
            "product[]": [str(self.kabel.pk), ""], "description[]": ["", ""], "qty[]": [qty, ""],
            "unit_price[]": ["100.000", ""], "line_discount[]": ["", ""], **extra}
        return {f"c{key}-{name}": value for name, value in fields.items()}

    def page(self, *cards, action="save", idem="m-1"):
        data = {"multi": "1", "idem": idem, "action": action, "channel": "manual",
            "card": [str(k) for k in range(1, len(cards) + 1)]}
        for card in cards:
            data.update(card)
        return self.client.post(MANY, data)



class MultiTests(MultiPage):
    """Banyak invoice: several invoice cards on the invoice page."""

    def test_page_opens_with_one_card_and_the_mode_switch(self):
        page = self.client.get(MANY)
        self.assertContains(page, "Tambah invoice")
        self.assertContains(page, "Simpan semua")
        self.assertContains(self.client.get(NEW), "?banyak=1")

    def test_each_card_picks_its_customer_like_the_single_invoice(self):
        """Every card has the single form's customer section: search, Pelanggan baru, the linked chip with Lepas,
        Nama / Perusahaan / NPWP / No. HP / Alamat, and Penjual; a card posts them and the invoice keeps them."""
        from apps.tax import salespeople
        page = self.client.get(MANY)
        for text in ("Cari nama, perusahaan, no. HP, atau kode pelanggan", "Pelanggan baru", "Terhubung ke pelanggan",
                     "Lepas", "Alamat tagihan / pengiriman", "mi-customer-dialog"):
            self.assertContains(page, text)
        rina = salespeople.save(self.store, name="Rina", commission_rate="2")
        self.assertContains(self.client.get(MANY), "Penjual")
        response = self.page(self.card(1, "Budi", customer_id=str(self.customer.pk), company_name="CV Budi Jaya",
                            buyer_npwp="0123456789012345", phone="0812", address="Jl. Melati 1",
                            salesperson=str(rina.pk)),
                  self.card(2, "Pembeli Baru", phone="0813", address="Jl. Mawar 2"))
        self.assertEqual(response.status_code, 302, [str(m) for m in response.context["messages"]]
                         if response.context else "")
        budi = Invoice.objects.get(buyer_name="CV Budi Jaya (Budi)")     # the single form's naming
        self.assertEqual((budi.order.customer, budi.buyer_npwp, budi.salesperson),
                         (self.customer, "0123456789012345", rina))
        self.assertIn("Jl. Melati 1", budi.buyer_address)
        new = Invoice.objects.get(buyer_name="Pembeli Baru")
        self.assertEqual((new.order.customer, new.order.phone), (None, "0813"))   # typed, not picked: as on one
        self.assertIn("Jl. Mawar 2", new.buyer_address)

    def test_save_all_makes_one_invoice_per_card(self):
        response = self.page(self.card(1, "A"), self.card(2, "B", qty="3"), {"c3-issued_on": self.today.isoformat(), "c3-payment_status": "paid", "c3-product[]": [""],
            "c3-description[]": [""], "c3-qty[]": [""]})  # third left untouched
        self.assertRedirects(response, reverse("merchant-sales-invoices"), fetch_redirect_response=False)
        self.assertEqual(sorted(Invoice.objects.values_list("buyer_name", flat=True)), ["A", "B"])
        self.assertEqual(self.on_hand(self.kabel), 95)
        self.page(self.card(1, "A"), self.card(2, "B", qty="3"))   # pressed twice: same key, nothing more
        self.assertEqual(Invoice.objects.count(), 2)

    def test_one_refused_card_makes_none_and_keeps_every_card(self):
        page = self.page(self.card(1, "A"), self.card(2, "B", qty="500"))
        self.assertEqual(page.status_code, 200)
        self.assertFalse(Invoice.objects.exists())
        self.assertEqual(self.on_hand(self.kabel), 100)
        self.assertContains(page, "Invoice 2 (B)")
        self.assertContains(page, 'data-error="2"')
        self.assertContains(page, '"buyer_name": "A"')

    def test_save_as_draft_then_reopen_together_and_issue(self):
        response = self.page(self.card(1, "A"), self.card(2, "B", qty=""), action="draft", idem="")
        self.assertEqual(InvoiceDraft.objects.count(), 2)
        self.assertFalse(Invoice.objects.exists())
        ids = list(InvoiceDraft.objects.order_by("pk").values_list("pk", flat=True))
        self.assertRedirects(response, MANY + f"&draft={ids[0]},{ids[1]}", fetch_redirect_response=False)
        page = self.client.get(MANY + f"&draft={ids[0]},{ids[1]}")
        self.assertContains(page, f'"draft_id": "{ids[1]}"')
        # Saving again from the reopened cards updates those drafts rather than adding new ones.
        self.page(self.card(1, "A", draft_id=str(ids[0])), self.card(2, "B2", draft_id=str(ids[1])),
            action="draft", idem="")
        self.assertEqual(sorted(InvoiceDraft.objects.values_list("buyer_name", flat=True)), ["A", "B2"])
        self.page(self.card(1, "A", draft_id=str(ids[0])), self.card(2, "B2", draft_id=str(ids[1])), idem="m-2")
        self.assertEqual(Invoice.objects.count(), 2)
        self.assertFalse(InvoiceDraft.objects.exists())

    def test_drafts_list_opens_ticked_drafts_as_cards(self):
        self.page(self.card(1, "A"), self.card(2, "B"), action="draft", idem="")
        ids = [str(pk) for pk in InvoiceDraft.objects.order_by("pk").values_list("pk", flat=True)]
        response = self.client.post(DRAFTS, {"action": "multi", "draft": ids})
        self.assertRedirects(response, MANY + "&draft=" + ",".join(ids), fetch_redirect_response=False)

    def test_a_draft_from_the_cards_opens_in_the_single_form(self):
        self.page(self.card(1, "Sari"), action="draft", idem="")
        draft = InvoiceDraft.objects.get()
        self.assertContains(self.client.get(NEW + f"?draft={draft.pk}"), 'value="Sari"')


AUTOSAVE = reverse("merchant-invoice-draft-autosave")


class AutosaveTests(DraftForm):
    def test_autosave_keeps_one_draft_per_form(self):
        first = self.client.post(AUTOSAVE, self.form(idem="f-1")).json()
        self.assertTrue(first["id"] and first["saved"])
        again = self.client.post(AUTOSAVE, self.form(qty="4", idem="f-1", draft_id=first["id"])).json()
        self.assertEqual(again["id"], first["id"])
        draft = InvoiceDraft.objects.get()
        self.assertEqual((draft.subtotal, draft.form_key), (Decimal(400_000), "f-1"))

    def test_an_empty_form_is_not_kept(self):
        self.client.post(AUTOSAVE, {"idem": "f-2", "buyer_name": "", "product[]": [""], "description[]": [""]})
        self.assertFalse(InvoiceDraft.objects.exists())

    def test_the_invoice_removes_its_autosave_even_one_sent_without_the_draft_id(self):
        self.client.post(AUTOSAVE, self.form(idem="f-3"))      # the answer never reached the page
        self.client.post(NEW, self.form(idem="f-3"))
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertFalse(InvoiceDraft.objects.exists())
        late = self.client.post(AUTOSAVE, self.form(idem="f-3"))   # arrives after the invoice
        self.assertEqual(late.status_code, 410)
        self.assertFalse(InvoiceDraft.objects.exists())

    def test_a_draft_issued_elsewhere_is_not_brought_back(self):
        saved = self.client.post(AUTOSAVE, self.form(idem="f-4")).json()
        InvoiceDraft.objects.all().delete()
        self.assertEqual(self.client.post(AUTOSAVE, self.form(idem="f-4", draft_id=saved["id"])).status_code, 410)
        self.assertFalse(InvoiceDraft.objects.exists())

    def test_invoice_list_links_to_banyak_invoice_and_drafts(self):
        page = self.client.get(reverse("merchant-sales-invoices"))
        self.assertContains(page, "?banyak=1")
        self.assertNotContains(page, "Draft invoice (")
        self.client.post(NEW, self.form(next="draft"))
        self.assertContains(self.client.get(reverse("merchant-sales-invoices")), "Draft invoice (1)")


class ReturnCardTests(MultiPage):
    """Retur barang on the Banyak invoice page: a card that becomes a nota kredit on an earlier invoice."""

    def setUp(self):
        super().setUp()
        self.sold = self.invoice(kabel=3)            # Budi bought 3 cables on credit, Rp333.000 with PPN
        self.item = self.sold.items.get()

    def ret(self, key, qty="1", restock="1", **extra):
        fields = {"type": "return", "customer_id": str(self.customer.pk), "buyer_name": "Budi",
            "issued_on": self.today.isoformat(), "invoice_id": str(self.sold.pk), "ret_item[]": [str(self.item.pk)],
            "ret_qty[]": [qty], "ret_restock[]": [restock], "refund": "credit", **extra}
        return {f"c{key}-{name}": value for name, value in fields.items()}

    def test_returnable_lists_the_customers_goods_left_to_return(self):
        found = self.client.get(reverse("merchant-invoice-returnable"), {"customer": self.customer.pk}).json()
        self.assertEqual([i["number"] for i in found["invoices"]], [self.sold.number])
        line = found["invoices"][0]["lines"][0]
        self.assertEqual((line["item"], line["left"], line["price"]), (str(self.item.pk), "3", "100000.00"))
        by_number = self.client.get(reverse("merchant-invoice-returnable"), {"q": self.sold.number[-4:]}).json()
        self.assertEqual(len(by_number["invoices"]), 1)

    def test_good_goods_come_back_on_the_shelf_and_off_the_bill(self):
        before = self.on_hand(self.kabel)
        response = self.page(self.ret(1, qty="2"))
        self.assertRedirects(response, reverse("merchant-sales-invoices"), fetch_redirect_response=False)
        note = CreditNote.objects.get()
        self.assertEqual((note.invoice_id, note.total, note.reason), (self.sold.pk, Decimal(222_000), "return"))
        self.assertEqual(self.on_hand(self.kabel), before + 2)
        self.sold.refresh_from_db()
        self.assertEqual(self.sold.amount_due, Decimal(111_000))
        self.assertEqual(self.client.get(reverse("merchant-invoice-returnable"),
            {"customer": self.customer.pk}).json()["invoices"][0]["lines"][0]["left"], "1")

    def test_damaged_goods_stay_off_the_shelf(self):
        before = self.on_hand(self.kabel)
        self.page(self.ret(1, qty="1", restock="0"))
        self.assertEqual(CreditNote.objects.get().total, Decimal(111_000))
        self.assertEqual(self.on_hand(self.kabel), before)

    def test_sales_and_returns_on_one_page_are_all_or_nothing(self):
        page = self.page(self.card(1, "A"), self.ret(2, qty="9"))       # only 3 were sold
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Retur 2 (Budi)")
        self.assertEqual((Invoice.objects.count(), CreditNote.objects.count()), (1, 0))   # only the earlier sale
        self.page(self.card(1, "A"), self.ret(2, qty="1"), idem="m-2")
        self.assertEqual((Invoice.objects.count(), CreditNote.objects.count()), (2, 1))

    def test_a_return_card_needs_an_invoice_and_a_quantity(self):
        self.assertContains(self.page(self.ret(1, invoice_id="")), "Pilih invoice")
        self.assertContains(self.page(self.ret(1, qty="0"), idem="m-3"), "Isi jumlah barang")
        self.assertFalse(CreditNote.objects.exists())

    def test_a_return_saved_as_draft_reopens_as_a_return_and_issues(self):
        self.page(self.ret(1, qty="1"), action="draft", idem="")
        draft = InvoiceDraft.objects.get()
        self.assertEqual((draft.line_count, draft.subtotal), (1, Decimal(100_000)))
        page = self.client.get(NEW)
        self.assertContains(page, f"?banyak=1&amp;draft={draft.pk}")
        self.assertContains(page, "Retur</span>")
        self.client.post(DRAFTS, {"action": "issue", "draft": [str(draft.pk)]})
        self.assertEqual(CreditNote.objects.get().total, Decimal(111_000))
        self.assertFalse(InvoiceDraft.objects.exists())

    def test_refund_from_a_bank_account(self):
        from apps.tax.services import record_payment
        record_payment(self.sold, self.sold.total, self.today, "transfer", bank_account=self.main)
        self.page(self.ret(1, qty="1", refund=str(self.main.pk)))
        note = CreditNote.objects.get()
        self.assertEqual((note.excess_action, note.bank_account_id, note.paid_out),
            (CreditNote.EXCESS_REFUND, self.main.pk, Decimal(111_000)))
