"""Invoice drafts on the one invoice form: saving books nothing, issuing goes through create_sales_invoice."""
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.accounting.models import JournalEntry
from apps.tax.models import Invoice, InvoiceDraft

NEW = reverse("merchant-invoice-new")
DRAFTS = reverse("merchant-invoice-drafts")


class DraftTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def form(self, buyer="Budi", qty="2", **extra):
        return {"idem": "", "buyer_name": buyer, "issued_on": self.today.isoformat(), "payment_status": "credit",
            "channel": "manual", "product[]": [str(self.kabel.pk)], "description[]": [""], "qty[]": [qty],
            "unit_price[]": ["100.000"], "line_discount[]": [""], "unit[]": [""], "note[]": [""], "code[]": [""],
            **extra}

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
