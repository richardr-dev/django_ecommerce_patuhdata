"""Several settlements for one marketplace order (made-up data). Worked example in ``later_settlements``: 100.000 sold,
90.000 released, 30.000 returned afterwards of which the marketplace takes 27.000 and gives 3.000 commission back."""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from test_marketplace_income import ImportTests as _Income
from test_marketplace_income import _balance, _xlsx
from test_payout_safety import row

from apps.accounting.controls import OK, WARN, held_by_providers, marketplace_pph22_tie
from apps.accounting.ledger import MARKETPLACE, account_balances
from apps.accounting.models import CashTransaction, JournalEntry, Payout
from apps.accounting.money_position import build as position
from apps.channels import marketplace_tax, order_recon, recon, wallet
from apps.channels.income import import_income
from apps.channels.lifecycle import take_back_sale
from apps.channels.models import ChannelOrder, ChannelOrderIncome, LaterSettlement
from apps.channels.wallet import WalletRow
from apps.orders.models import Order
from apps.shops.dates import local_day
from apps.tax.credit_notes import create_credit_note
from apps.tax.models import CreditNote, Invoice
from apps.tax.services import issue_pending_invoices, marketplace_pph22

HEAD = ["No. Pesanan", "Tanggal Dana Dilepaskan", "Total Penghasilan", "Jumlah Pengembalian Dana ke Pembeli",
    "Biaya Komisi", "Biaya Layanan", "Kompensasi", "PPh 22"]


class LaterSettlementTests(_Income):
    def setUp(self):
        super().setUp()
        issue_pending_invoices()
        self.wallet = wallet.ensure_wallet(self.channel)
        self.first = row("S1", 90000, commission=10000)

    def run_import(self, *rows):
        return import_income(self.channel, list(rows), bank_account=self.wallet)

    def give_back(self, amount, order_id="S1", day=15):
        invoice = Invoice.objects.exclude(status="void").get(order__channel_order__external_order_id=order_id)
        return create_credit_note(invoice, issued_on=date(2026, 11, day), excess_action=CreditNote.EXCESS_PLATFORM,
            lines=[{"description": "Retur", "quantity": Decimal(1), "unit_price": Decimal(amount), "restock": False}])

    def income(self, order_id="S1"):
        return ChannelOrderIncome.objects.get(channel_order__external_order_id=order_id)

    def in_wallet(self):
        return _balance(self.store, self.wallet.account.code)

    def check(self):
        ledger = {a.code: a.balance for a in account_balances(self.store)}
        return held_by_providers(self.store, date(2026, 12, 25), ledger)

    def test_a_partial_refund_after_the_payout(self):
        self.run_import(self.first)
        self.give_back(30000)
        self.assertEqual(self.check().status, OK, self.check())            # S2 100.000 less the 30.000 to be taken back
        later = row("S1", -27000, day=20, commission=-3000)
        later.refund = Decimal(30000)
        summary = self.run_import(later)
        self.assertEqual((summary["errors"], summary["later"], summary["net"]), ([], 1, Decimal(-27000)))
        booked = LaterSettlement.objects.get()
        self.assertEqual((booked.amount, booked.net_released, booked.fee("commission")),
            (Decimal(-30000), Decimal(-27000), Decimal(-3000)))
        self.assertEqual((self.in_wallet(), _balance(self.store, "6110"), _balance(self.store, MARKETPLACE)),
            (Decimal(63000), Decimal(7000), Decimal(100000)))              # S2 is still owed
        income = self.income()
        self.assertEqual((income.net_released, income.commission, income.released_on),
            (Decimal(63000), Decimal(7000), date(2026, 11, 10)))
        entry = JournalEntry.objects.get(payout=booked.payout)
        self.assertEqual(entry.date, date(2026, 11, 20))
        self.assertEqual(self.check().status, OK)
        held = position(self.store)["held"]
        self.assertFalse([r for r in held.rows if r.name == "Belum terinci"])

    def test_the_same_files_again_book_nothing(self):
        rows = [self.first, row("S1", -5000, day=20, service_fee=5000)]
        self.assertEqual(self.run_import(*rows)["later"], 1)
        again = self.run_import(*rows)
        self.assertEqual((again["already"], again["later"], again["errors"]), (2, 0, []))
        self.assertEqual((Payout.objects.count(), self.in_wallet()), (2, Decimal(85000)))

    def test_both_settlements_in_one_file_after_the_return_was_recorded(self):
        """The return is known before either row is read: it belongs to the second one, not to the first."""
        self.give_back(30000)
        summary = self.run_import(self.first, row("S1", -27000, day=20, commission=-3000))
        self.assertEqual((summary["errors"], summary["warnings"], summary["orders"], summary["later"]), ([], [], 1, 1))
        self.assertEqual((self.in_wallet(), _balance(self.store, "6110"), _balance(self.store, MARKETPLACE)),
            (Decimal(63000), Decimal(7000), Decimal(100000)))

    def test_a_refund_without_its_return_waits_for_it(self):
        later = row("S1", -27000, day=20, commission=-3000)
        later.refund = Decimal(30000)
        summary = self.run_import(self.first, later)
        self.assertEqual((summary["later"], summary["refunds"][0]["missing"]), (0, Decimal(30000)))
        self.assertIn("Catat retur", summary["errors"][0])
        self.give_back(30000)
        self.assertEqual(self.run_import(self.first, later)["later"], 1)
        self.assertEqual(self.check().status, OK)

    def test_what_nobody_can_explain_is_never_guessed(self):
        self.run_import(self.first)
        unknown = row("S1", -12000, day=20)
        unknown.lines = [("Penyesuaian", "unknown", Decimal(12000))]
        restated = row("S1", 60000, day=21, commission=10000)              # a corrected total, not a new payment
        summary = self.run_import(unknown, restated, row("S1", -4000, day=22))
        self.assertEqual((summary["later"], len(summary["errors"])), (0, 3))
        self.assertEqual((self.in_wallet(), LaterSettlement.objects.count()), (Decimal(90000), 0))

    def test_an_unknown_name_for_a_recorded_return_is_the_return_not_a_cost(self):
        self.run_import(self.first)
        self.give_back(30000)
        later = row("S1", -30000, day=20)
        later.lines = [("Penyesuaian", "unknown", Decimal(30000))]
        self.assertEqual(self.run_import(later)["later"], 1)
        self.assertEqual((_balance(self.store, "6130"), _balance(self.store, "6110"), _balance(self.store, MARKETPLACE)),
            (0, Decimal(10000), Decimal(100000)))

    def test_shipping_charged_on_an_order_cancelled_before_its_payout(self):
        order = Order.objects.get(channel_order__external_order_id="S1")
        take_back_sale(order, reason="batal")
        Order.objects.filter(pk=order.pk).update(status="cancelled")
        self.assertEqual(self.check().status, OK)
        summary = self.run_import(row("S1", -8000, day=20, shipping_fee=8000))
        self.assertEqual((summary["errors"], summary["later"]), ([], 1))
        self.assertEqual((self.in_wallet(), _balance(self.store, MARKETPLACE)), (Decimal(-8000), Decimal(100000)))
        self.assertEqual((self.income().net_released, self.income().shipping_fee), (Decimal(-8000), Decimal(8000)))
        again = self.run_import(row("S1", -8000, day=20, shipping_fee=8000))
        self.assertEqual((again["already"], again["later"]), (1, 0))
        self.assertIn("S1: ", self.run_import(row("S1", 90000))["errors"][0])

    def test_an_order_returned_in_full_after_its_payout(self):
        self.run_import(self.first)
        order = Order.objects.get(channel_order__external_order_id="S1")
        take_back_sale(order, reason="retur")
        Order.objects.filter(pk=order.pk).update(status="returned")
        self.assertEqual(self.check().status, OK)                          # 100.000 is still to be taken back
        summary = self.run_import(self.first, row("S1", -90000, day=25, commission=-10000))
        self.assertEqual((summary["errors"], summary["already"], summary["later"]), ([], 1, 1))
        self.assertEqual((self.in_wallet(), _balance(self.store, "6110"), _balance(self.store, MARKETPLACE)),
            (0, 0, Decimal(100000)))
        self.assertEqual(self.check().status, OK)

    def test_money_already_booked_from_the_balance_history_is_not_booked_again(self):
        self.run_import(self.first)
        rows = wallet.plan(self.channel, [WalletRow(line=1, on=date(2026, 11, 10), text="Penghasilan", amount=Decimal(90000),
            order_id="S1"), WalletRow(line=2, on=date(2026, 11, 20), text="Penyesuaian", amount=Decimal(-5000), order_id="S1")])
        self.assertEqual([r.status for r in rows], ["done", "wait"])
        rows = wallet.plan(self.channel, rows, choices={rows[1].key: "6130"})
        wallet.apply(self.channel, rows, bank_account=None)
        self.assertEqual(CashTransaction.objects.filter(reference__startswith="mw-").count(), 1)
        summary = self.run_import(row("S1", -5000, day=20, service_fee=5000))
        self.assertEqual((summary["already"], summary["later"], self.in_wallet()), (1, 0, Decimal(85000)))

    def test_the_balance_history_after_the_income_report_knows_both(self):
        self.run_import(self.first, row("S1", -5000, day=20, service_fee=5000))
        rows = [WalletRow(line=1, on=date(2026, 11, 10), text="Penghasilan", amount=Decimal(90000), order_id="S1"),
            WalletRow(line=2, on=date(2026, 11, 20), text="Penyesuaian", amount=Decimal(-5000), order_id="S1")]
        self.assertEqual([r.status for r in wallet.plan(self.channel, rows)], ["done", "done"])

    def test_each_settlement_counts_in_its_own_month(self):
        self.run_import(row("S1", 89500, commission=10000, pph22=500))
        self.give_back(30000)
        later = row("S1", -26850, day=20, commission=-3000, pph22=-150)
        later.released_on = date(2026, 12, 3)
        self.assertEqual(self.run_import(later)["later"], 1)
        nov, dec = (date(2026, 11, 1), date(2026, 11, 30)), (date(2026, 12, 1), date(2026, 12, 31))
        self.assertEqual([marketplace_pph22(self.store, *m) for m in (nov, dec)], [Decimal(500), Decimal(-150)])
        for month, net, fees in ((nov, 89500, 10000), (dec, -26850, -3000)):
            shop = marketplace_tax.build(self.store, *month)["shops"][0]
            self.assertEqual((shop["net"], shop["fees_total"], shop["gross_released"]),
                (Decimal(net), Decimal(fees), shop["net"] + shop["fees_total"] + shop["pph22"]))
        self.assertEqual(recon.shop_ads(self.channel, *nov)["income"], 0)
        ledger = {a.code: a.balance for a in account_balances(self.store)}
        self.assertNotEqual(marketplace_pph22_tie(self.store, date(2026, 12, 25), ledger).status, WARN)

    def test_the_page_shows_what_is_open_and_then_the_settlement(self):
        self.run_import(self.first)
        self.give_back(30000)
        co = ChannelOrder.objects.get(external_order_id="S1")
        sold = local_day(co.order.created_at)
        month = (sold.replace(day=1), sold)
        found = next(r for r in order_recon.build(self.channel, *month)["rows"] if r.number == "S1")
        self.assertEqual((found.pending, found.later), (Decimal(-30000), []))
        self.run_import(row("S1", -27000, day=20, commission=-3000))
        found = next(r for r in order_recon.build(self.channel, *month)["rows"] if r.number == "S1")
        self.assertEqual((found.pending, len(found.later), found.released), (0, 1, Decimal(63000)))
        self.client.force_login(self.store.owner)
        page = self.client.get(reverse("merchant-order-recon", args=[self.channel.pk]) + f"?month={sold:%Y-%m}")
        payout = LaterSettlement.objects.get().payout
        self.assertContains(page, reverse("merchant-payout-detail", args=[payout.pk]))
        detail = self.client.get(reverse("merchant-payout-detail", args=[payout.pk]))
        self.assertContains(detail, "Penyelesaian lanjutan")
        self.assertContains(detail, "S1")
        csv = self.client.get(reverse("merchant-order-recon", args=[self.channel.pk]) + f"?month={sold:%Y-%m}&format=csv")
        self.assertIn("20/11/2026: -27000", csv.content.decode())

    def test_from_files_on_the_page(self):
        """The person's way: income file, return, next income file with the refund in it, and the same file again."""
        self.client.force_login(self.store.owner)

        def upload(*lines):
            return self.client.post(reverse("merchant-income-import"), {"channel": self.channel.pk,
                "bank_account": self.wallet.pk, "file": SimpleUploadedFile("november.xlsx",
                _xlsx([list(line) for line in lines], header=HEAD).read())})
        one = ["S1", "2026-11-10", 90000, 0, -10000, 0, 0, 0]
        two = ["S2", "2026-11-20", 88000, 0, -10000, -2000, 0, 0]
        back = ["S1", "2026-11-20", -27000, -30000, 3000, 0, 0, 0]
        upload(one)
        self.assertContains(upload(one, two, back), 'id="refund-waiting"')
        self.give_back(30000)
        drop = self.client.post(reverse("merchant-file-drop"), {"file": SimpleUploadedFile("november.xlsx",
            _xlsx([one, two, back], header=HEAD).read())})
        self.assertEqual((drop.context["plan"]["ready"], drop.context["plan"]["done"]), (1, 1))
        page = upload(one, two, back)
        self.assertContains(page, "Penyelesaian lanjutan")
        self.assertEqual(self.in_wallet(), Decimal(151000))
        self.assertEqual(_balance(self.store, MARKETPLACE), 0)
        self.assertEqual(self.check().status, OK)
        upload(one, two, back)
        self.assertEqual(self.in_wallet(), Decimal(151000))

    def test_another_company_never_sees_the_settlement(self):
        self.run_import(self.first, row("S1", -5000, day=20, service_fee=5000))
        from apps.shops.models import Store
        other = User.objects.create_user("lain")
        Store.objects.create(owner=other, name="Lain", slug="lain")
        self.client.force_login(other)
        payout = LaterSettlement.objects.get().payout
        self.assertEqual(self.client.get(reverse("merchant-payout-detail", args=[payout.pk])).status_code, 404)

    def test_the_company_export_has_it(self):
        self.run_import(self.first, row("S1", -5000, day=20, service_fee=5000))
        from apps.shops.data_export import TABLES
        self.assertIn(("penyelesaian_lanjutan_marketplace", "channels.LaterSettlement"), TABLES)


for _name in [n for n in dir(_Income) if n.startswith("test_")]:      # the base's own tests run in its own file
    setattr(LaterSettlementTests, _name, None)
del _Income, _name
