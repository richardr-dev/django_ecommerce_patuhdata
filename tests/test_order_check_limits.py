"""Hasil pemeriksaan, second round: the company's own limits, charges after the payout, returns without goods, and
withdrawals that never reached the bank.

Worked example, the shop of ``test_order_recon`` (orders of 2 x 50.000, S1 released 89.000 of 89.500 expected):
- the buyer of S1 returns one unit: 50.000 credited, taken off the marketplace's payout;
- a charge of 45.000 for S1 is typed in Selisih & klaim: "potongan tambahan" 45.000;
- the returned unit never came to the shelf: "barang belum kembali" 50.000;
- 60.000 withdrawn from the balance 6 days ago, not on a bank statement: late after 5 days, not after 7.
"""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.urls import reverse

from apps.accounting import bank, controls, marketplace_adjustments
from apps.accounting.models import CashTransaction, MarketplaceAdjustment
from apps.channels import order_checks, order_recon, recon, wallet
from apps.channels.models import ChannelOrder, CheckLimits
from apps.shops.models import AuditLog, StoreStaff
from apps.tax.credit_notes import create_credit_note
from apps.tax.models import CreditNote
from tests import test_order_recon

D = Decimal


class CheckLimitTests(test_order_recon.OrderReconTests):
    for _name in [name for name in dir(test_order_recon.OrderReconTests) if name.startswith("test_")]:
        locals()[_name] = None
    del _name

    def page(self):
        return order_checks.build([self.channel], self.today - timedelta(days=30), self.today)

    def kinds(self, number):
        return {f.kind: f for f in self.page()["findings"] if f.row.number == number}

    def limits(self, **kw):
        return order_checks.save_limits(self.store, **{"late_days": D(14), "min_gap": D(1000), "gap_pct": D(3),
            "transfer_days": D(5)} | kw)

    def give_back(self, *, restock, reason="return"):
        invoice = ChannelOrder.objects.get(external_order_id="S1").order.invoice
        item = invoice.items.get()
        return create_credit_note(invoice, lines=[{"item": item, "description": item.description, "quantity": D(1),
            "unit_price": D(50000), "restock": restock}], issued_on=self.today, reason=reason,
            excess_action=CreditNote.EXCESS_PLATFORM)

    def charge(self, amount, **kw):
        accounts = {a.code: a for a in marketplace_adjustments.counter_accounts(self.store)}
        return marketplace_adjustments.record(self.store, **{"provider": "shopee", "kind": MarketplaceAdjustment.CHARGE,
            "account": accounts["6130"], "amount": amount, "date": self.today, "description": "Potongan retur",
            "reference": "S1"} | kw)

    def test_the_limits_decide_what_is_pointed_out(self):
        def status(number):
            rows = order_recon.build(self.channel, self.today - timedelta(days=30), self.today)["rows"]
            return next(r.status for r in rows if r.number == number)
        self.assertEqual((status("S2"), status("S3")), ("kurang", "telat"))
        self.limits(min_gap=D(9500))                       # S2 is 9.500 short: not below the limit any more
        self.assertEqual(status("S2"), "cocok")
        self.limits(gap_pct=D("0.4"), min_gap=D(0))        # S1 is 500 short of 100.000, 0,5%
        self.assertEqual(status("S1"), "kurang")
        self.assertEqual(recon.late_releases(self.store)[0], 1)
        _saved, changes = self.limits(late_days=D(21))
        self.assertIn("belum cair 21 hari", changes)
        self.assertEqual((status("S3"), recon.late_releases(self.store)[0]), ("belum", 0))
        self.assertFalse(recon.unreleased(self.channel)[0]["late"])
        self.assertIn("21 hari", controls.marketplace_unreleased(self.store, self.today, {}).summary)
        self.assertEqual(CheckLimits.objects.count(), 1)

    def test_a_limit_that_makes_no_sense_is_refused(self):
        for kw in ({"late_days": D(0)}, {"late_days": None}, {"late_days": D("2.5")}, {"min_gap": D(-1)},
                {"gap_pct": D(51)}, {"transfer_days": D(31)}):
            with self.subTest(kw=kw), self.assertRaises(order_checks.CheckError):
                self.limits(**kw)
        self.assertFalse(CheckLimits.objects.exists())

    def test_a_charge_after_the_payout_is_found(self):
        adjustment = self.charge(D(45000))
        found = self.kinds("S1")["tambahan"]
        self.assertEqual((found.amount, found.expected, found.actual), (D(45000), 0, D(45000)))
        self.assertNotIn("dua kali", found.reason)
        order_checks.save(self.channel, found.row.channel_order.pk, "tambahan", "recovered", recovered=D(45000),
            actor=self.owner)
        self.assertEqual(self.page()["recovered"], D(45000))
        marketplace_adjustments.void(adjustment, actor=self.owner)
        self.assertFalse(self.kinds("S1")["tambahan"].detected)

    def test_other_adjustments_are_left_alone(self):
        self.charge(D(1000), reference="LAIN")
        self.charge(D(1000), kind=MarketplaceAdjustment.CLAIM)
        self.charge(D(1000), provider="tokopedia")
        self.assertEqual(self.kinds("S1"), {})

    def test_a_return_not_taken_back_yet_is_no_double_refund(self):
        """S1 was released before the return, so the marketplace still has to take the 50.000 back once."""
        self.give_back(restock=True)
        self.charge(D(45000))
        self.assertNotIn("dua kali", self.kinds("S1")["tambahan"].reason)

    def test_a_return_taken_twice_says_so(self):
        self.give_back(restock=True)
        self.charge(D(45000))
        rows = order_recon.build(self.channel, self.today, self.today)["rows"]
        row = next(r for r in rows if r.number == "S1")
        row.pending = D(0)                                 # taken back by a later settlement
        self.assertIn("dua kali", order_checks._beside(self.channel, [row])[row.channel_order.pk]["tambahan"][3])

    def test_a_return_without_goods(self):
        note = self.give_back(restock=False)
        self.assertEqual(self.kinds("S1")["barang"].amount, note.total)
        self.assertEqual(note.total, D(50000))

    def test_goods_back_on_the_shelf_or_a_price_correction_is_fine(self):
        self.give_back(restock=True)
        self.assertNotIn("barang", self.kinds("S1"))
        self.give_back(restock=False, reason="price")
        self.assertNotIn("barang", self.kinds("S1"))

    def test_withdrawals_missing_from_the_bank(self):
        self.assertTrue(any("akun saldo" in text for text in self.page()["unchecked"]))
        account = wallet.ensure_wallet(self.channel)
        self.channel.refresh_from_db()
        bca = bank.add_bank_account(self.store, name="BCA", kind="bank", bank_name="BCA")
        bank.record_cash_transaction(self.store, kind=CashTransaction.TRANSFER, bank_account=account, to_bank_account=bca,
            date=self.today - timedelta(days=6), amount=D(60000), description="Tarik", actor=self.owner)
        data = self.page()["transfers"]
        self.assertEqual((data["total"], data["matched"], data["late_total"]), (D(60000), 0, D(60000)))
        self.limits(transfer_days=D(7))
        page = self.page()
        self.assertEqual(page["transfers"]["late"], [])
        self.assertTrue(any(text.startswith("1 penarikan belum ada") for text in page["unchecked"]))

    def test_screen_and_downloads(self):
        self.give_back(restock=False)
        self.charge(D(45000))
        url = reverse("merchant-order-checks") + f"?month={self.today:%Y-%m}"
        save = reverse("merchant-check-limits")
        self.client.post(save, {"late_days": "21", "min_gap": "2.500", "gap_pct": "2,5", "transfer_days": "7", "next": url})
        saved = CheckLimits.objects.get()
        self.assertEqual((saved.late_days, saved.min_gap, saved.gap_pct, saved.transfer_days), (21, D(2500), D("2.5"), 7))
        self.assertIn("selisih 1.000 atau 3%", AuditLog.objects.get(action="order_check.limits_set").details["changes"])
        page = self.client.get(url)
        self.assertContains(page, 'value="2,5"')
        self.assertContains(page, "Potongan tambahan setelah cair")
        self.assertContains(page, "Retur, barang belum kembali")
        self.assertContains(self.client.get(f"/books/marketplace/rekonsiliasi/{self.channel.pk}/pesanan/"), "2,5% nilai barang")
        self.assertTrue(self.client.get(url + "&format=xlsx").content.startswith(b"PK"))
        self.assertTrue(self.client.get(url + "&format=pdf").content.startswith(b"%PDF"))
        self.client.post(save, {"late_days": "abc", "min_gap": "0", "gap_pct": "0", "transfer_days": "7"})
        self.assertEqual(CheckLimits.objects.get().late_days, 21)
        reader = User.objects.create_user("baca")
        StoreStaff.objects.create(store=self.store, user=reader, role="accountant")
        self.client.force_login(reader)
        self.assertNotContains(self.client.get(url), "oc-limits-title")
        self.assertNotEqual(self.client.post(save, {"late_days": "3", "min_gap": "0", "gap_pct": "0",
            "transfer_days": "7"}).status_code, 302)
        self.assertEqual(CheckLimits.objects.get().late_days, 21)
