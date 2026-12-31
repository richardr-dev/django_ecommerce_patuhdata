"""Rekonsiliasi marketplace and the seller wallet (Saldo penjual).

Worked example: a Shopee shop sells S1 and S2 at 100.000 each. Its wallet history shows S1 released 93.500, a
withdrawal of 50.000 to BCA, ads of 10.000 paid from the wallet and a compensation of 5.000: the wallet ends at
38.500. Booked from the file: S1's release into the wallet (fees 6.500), a transfer wallet → BCA that bank
reconciliation matches with the bank's own line, 6410 Iklan Shopee and 7200 Pendapatan lain. S2 is sold and not
released: after 14 days it is late and the books check warns."""
import io
from datetime import timedelta
from decimal import Decimal

import openpyxl
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounting import bank
from apps.accounting.controls import marketplace_unreleased
from apps.accounting.ledger import account_balances, post_pending_entries
from apps.accounting.models import CashTransaction, JournalLine
from apps.catalog.models import InventoryLevel, Product, Warehouse
from apps.channels import recon, wallet
from apps.channels.adapters import MarketplaceOrder, OrderLine
from apps.channels.income import import_income
from apps.channels.models import ChannelOrder, ChannelOrderIncome, SalesChannel, UnmappedSku
from apps.channels.parsers.income import IncomeRow
from apps.channels.services import import_order
from apps.orders.models import Order
from apps.shops.models import Store
from apps.tax.models import Invoice
from apps.tax.services import issue_pending_invoices

D = Decimal
HEADER = ["Tanggal", "Jenis Transaksi", "Deskripsi", "No. Pesanan", "Jumlah", "Status", "Saldo Akhir"]


def _rows(today):
    day = today.isoformat()
    return [
        ["Riwayat Transaksi Saldo Penjual"],
        HEADER,
        [day, "Penghasilan dari Pesanan", "Dana pesanan", "S1", "93.500", "Selesai", "93.500"],
        [day, "Penarikan Dana", "Ke BCA ***123", "", "-50.000", "Selesai", "43.500"],
        [day, "Isi Saldo Iklan", "Iklan Shopee", "", "-10.000", "Selesai", "33.500"],
        [day, "Kompensasi", "Klaim paket hilang", "", "5.000", "Selesai", "38.500"],
        [day, "Penarikan Dana", "Ke BCA ***123", "", "-20.000", "Gagal", "38.500"],
    ]


def _file(today, extra=()):
    book = openpyxl.Workbook()
    for row in _rows(today) + list(extra):
        book.active.append(row)
    stream = io.BytesIO()
    book.save(stream)
    return SimpleUploadedFile("saldo.xlsx", stream.getvalue())


def _balance(store, code):
    return {a.code: a.balance for a in account_balances(store)}.get(code, D(0))


class Base(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("recon-owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-recon")
        gudang = Warehouse.objects.create(store=self.store, name="G", code="G1")
        kopi = Product.objects.create(store=self.store, name="Kopi", slug="kopi", sku="KOPI", price=50000,
            cost_price=30000)
        InventoryLevel.objects.create(warehouse=gudang, product=kopi, on_hand=50)
        self.channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="Kopi Official")
        for order_id in ("S1", "S2"):
            import_order(self.channel, MarketplaceOrder(external_id=order_id, buyer_name="B", phone="0812",
                address="x", lines=[OrderLine(sku="KOPI", quantity=2, unit_price=D(50000))]))
        post_pending_entries()
        issue_pending_invoices()
        self.today = timezone.localdate()
        self.bca = bank.add_bank_account(self.store, name="BCA", kind="bank")

    def parsed(self):
        from apps.channels.parsers._sheet import rows_of
        return wallet.parse(rows_of(_file(self.today)))


class ParseTests(Base):
    def test_rows_and_kinds(self):
        rows = wallet.plan(self.channel, self.parsed())
        self.assertEqual([(r.kind, r.amount) for r in rows], [("income", D(93500)), ("withdrawal", D(-50000)),
            ("ads", D(-10000)), ("credit", D(5000))])          # the failed withdrawal is left out
        self.assertEqual(rows[-1].balance, D(38500))
        self.assertEqual([r.account for r in rows[2:]], ["6410", "7200"])

    def test_classify(self):
        self.assertEqual(wallet.classify("Denda keterlambatan", D(-1000), ""), "fee")
        self.assertEqual(wallet.classify("Penyesuaian biaya", D(1000), ""), "credit")
        self.assertEqual(wallet.classify("Sesuatu", D(-1000), ""), "other")
        self.assertEqual(wallet.classify("Apa saja", D(1000), "S9"), "income")

    def test_a_file_without_the_columns_is_refused(self):
        with self.assertRaises(wallet.WalletError):
            wallet.parse([["Nama", "Alamat"], ["a", "b"]])

    def test_an_unknown_row_waits_for_an_account(self):
        rows = wallet.parse([HEADER, [self.today.isoformat(), "Penyesuaian", "", "", "-2.000", "Selesai", ""]])
        wallet.ensure_wallet(self.channel)
        row = wallet.plan(self.channel, rows)[0]
        self.assertEqual((row.kind, row.status), ("other", "wait"))
        row = wallet.plan(self.channel, rows, choices={row.key: "6130"})[0]
        self.assertEqual((row.account, row.status), ("6130", "new"))


class BookingTests(Base):
    def test_worked_example(self):
        account = wallet.ensure_wallet(self.channel)
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.payout_bank_account, account)
        self.assertEqual(account.kind, "ewallet")
        rows = wallet.plan(self.channel, self.parsed())
        done = wallet.apply(self.channel, rows, bank_account=self.bca, actor=self.owner)
        self.assertEqual((done["income"], done["withdrawals"], done["other"]), (1, 1, 2))
        post_pending_entries()
        income = ChannelOrderIncome.objects.get(channel_order__external_order_id="S1")
        self.assertEqual((income.net_released, income.total_fees), (D(93500), D(6500)))
        balances = bank.balances(self.store, [account, self.bca])
        self.assertEqual((balances[account.id], balances[self.bca.id]), (D(38500), D(50000)))
        self.assertEqual(_balance(self.store, "6410"), D(10000))
        transfer = CashTransaction.objects.get(kind=CashTransaction.TRANSFER)
        self.assertEqual((transfer.bank_account, transfer.to_bank_account, transfer.total),
            (account, self.bca, D(50000)))
        summary = wallet.summary(rows, wallet=account)
        self.assertEqual((summary["file_balance"], summary["balance_gap"]), (D(38500), D(0)))

        again = wallet.plan(self.channel, self.parsed())
        self.assertEqual({r.status for r in again}, {"done"})
        self.assertEqual(wallet.apply(self.channel, again, bank_account=self.bca)["other"], 0)
        self.assertEqual(CashTransaction.objects.count(), 3)

    def test_a_release_already_booked_from_the_income_report_is_not_booked_again(self):
        account = wallet.ensure_wallet(self.channel)
        import_income(self.channel, [IncomeRow(order_id="S1", net=D(93500), released_on=self.today, fees={},
            line=2)], bank_account=account)
        row = wallet.plan(self.channel, self.parsed())[0]
        self.assertEqual((row.kind, row.status), ("income", "done"))

    def test_two_identical_transactions_are_two(self):
        """Two ads top-ups of 10.000 on one day: a first file with one of them, then the full day with both."""
        ads = [self.today.isoformat(), "Isi Saldo Iklan", "Iklan Shopee", "", "-10.000", "Selesai", ""]
        wallet.ensure_wallet(self.channel)
        self.channel.refresh_from_db()

        def book(count):
            rows = wallet.plan(self.channel, wallet.parse([HEADER, *[ads] * count]))
            wallet.apply(self.channel, rows, bank_account=None)
            return [r.status for r in rows]
        self.assertEqual((book(1), book(2), book(2)), (["new"], ["done", "new"], ["done", "done"]))
        self.assertEqual(_balance(self.store, "6410"), D(20000))

    def test_a_second_settlement_of_an_order_is_booked_once_a_person_says_what_it_is(self):
        """S1 releases 93.500, then 7.000 return shipping is taken back: the wallet holds 86.500."""
        day = self.today.isoformat()
        lines = [HEADER, [day, "Penghasilan dari Pesanan", "Dana pesanan", "S1", "93.500", "Selesai", ""],
            [day, "Penghasilan dari Pesanan", "Ongkir retur", "S1", "-7.000", "Selesai", ""]]
        account = wallet.ensure_wallet(self.channel)
        self.channel.refresh_from_db()
        extra = wallet.plan(self.channel, wallet.parse(lines))[1]
        self.assertEqual((extra.kind, extra.status), ("other", "wait"))
        self.assertIn("Penyelesaian lain", extra.note)
        for expected in (["new", "new"], ["done", "done"]):
            rows = wallet.plan(self.channel, wallet.parse(lines), choices={extra.key: "6130"})
            self.assertEqual([r.status for r in rows], expected)
            wallet.apply(self.channel, rows, bank_account=None)
        self.assertEqual(_balance(self.store, account.account.code), D(86500))
        alone = wallet.plan(self.channel, wallet.parse([HEADER, [day, "Penghasilan dari Pesanan", "x", "S1", "7.000",
            "Selesai", ""]]))[0]
        self.assertEqual(alone.status, "wait")
        self.assertIn("tercatat cair 93.500", alone.note)

    def test_a_withdrawal_needs_a_bank(self):
        wallet.ensure_wallet(self.channel)
        rows = wallet.plan(self.channel, self.parsed())
        with self.assertRaises(wallet.WalletError):
            wallet.apply(self.channel, rows, bank_account=None)

    def test_the_withdrawal_is_what_bank_reconciliation_matches(self):
        account = wallet.ensure_wallet(self.channel)
        wallet.apply(self.channel, wallet.plan(self.channel, self.parsed()), bank_account=self.bca)
        rows = recon.withdrawals(account, self.today, self.today)
        self.assertEqual([(r["amount"], r["matched"]) for r in rows], [(D(50000), False)])
        line = JournalLine.objects.get(entry__source_type="cash", account=self.bca.account)
        from apps.accounting.models import BankStatementLine
        BankStatementLine.objects.create(store=self.store, bank_account=self.bca, date=self.today,
            description="SHOPEE", amount=D(50000), matched_line=line)
        self.assertTrue(recon.withdrawals(account, self.today, self.today)[0]["matched"])


class ReconTests(Base):
    def test_unreleased_and_late(self):
        names = [row["number"] for row in recon.unreleased(self.channel)]
        self.assertEqual(sorted(names), ["S1", "S2"])
        self.assertEqual(recon.late_releases(self.store, self.today)[0], 0)
        later = self.today + timedelta(days=recon.LATE_DAYS)
        count, total = recon.late_releases(self.store, later)
        self.assertEqual((count, total), (2, D(200000)))
        check = marketplace_unreleased(self.store, later, None)
        self.assertEqual((check.status, check.key), ("warn", "mp_unreleased"))
        self.assertEqual(marketplace_unreleased(self.store, self.today, None).status, "ok")

    def test_build_has_the_five_steps(self):
        start = self.today.replace(day=1)
        data = recon.build(self.store, start, self.today)
        shop = data["shops"][0]
        self.assertEqual([s["key"] for s in shop["steps"]],
            ["sold", "released", "unreleased", "wallet", "withdrawn"])
        self.assertIsNone(shop["wallet"])


class AllShopsTests(Base):
    """Shop 1: S1 and S2 sold (200.000), S1 paid 93.500 after 6.500 fees. Shop 2: T1 sold (50.000), not paid."""
    def setUp(self):
        super().setUp()
        self.other = SalesChannel.objects.create(store=self.store, platform="tiktok_shop", name="Kopi TikTok")
        import_order(self.other, MarketplaceOrder(external_id="T1", buyer_name="B", phone="0812", address="x",
            lines=[OrderLine(sku="KOPI", quantity=1, unit_price=D(50000))]))
        post_pending_entries()
        issue_pending_invoices()
        import_income(self.channel, [IncomeRow(order_id="S1", net=D(93500), released_on=self.today,
            fees={"commission": D(6500)}, line=2)])
        self.client.force_login(self.owner)
        self.url = reverse("merchant-marketplace-recon")

    def test_the_rows_add_up_to_the_total(self):
        table = self.client.get(self.url).context["overview"]
        rows = {row["channel"].name: row for row in table["rows"]}
        figures = ("sold", "fees", "released", "unreleased")
        self.assertEqual([rows["Kopi Official"][k] for k in figures], [D(200000), D(6500), D(93500), D(100000)])
        self.assertEqual([rows["Kopi TikTok"][k] for k in figures], [D(50000), 0, 0, D(50000)])
        self.assertEqual([table["totals"][k] for k in figures], [D(250000), D(6500), D(93500), D(150000)])

    def test_what_is_missing_is_named_and_linked(self):
        UnmappedSku.objects.create(store=self.store, channel=self.other, sku="X-1", name="Barang baru")
        page = self.client.get(self.url)
        self.assertContains(page, "Semua toko</h2>")
        self.assertContains(page, "1 SKU belum dipetakan")
        self.assertEqual(page.context["overview"]["ready"], 1)

    def test_one_chosen_shop_needs_no_table(self):
        self.assertNotIn("overview", self.client.get(self.url + f"?toko={self.channel.pk}").context)

    def test_a_shop_switched_off_keeps_its_money_in_the_total(self):
        SalesChannel.objects.filter(pk=self.other.pk).update(is_active=False)
        page = self.client.get(self.url)
        self.assertEqual(page.context["overview"]["totals"]["sold"], D(250000))
        self.assertContains(page, "nonaktif")

    def test_more_than_200_waiting_orders_are_all_counted(self):
        order = ChannelOrder.objects.get(external_order_id="S2").order
        base = {f.attname: getattr(order, f.attname) for f in Order._meta.concrete_fields if not f.unique}
        invoice = {f.attname: getattr(order.invoice, f.attname) for f in Invoice._meta.concrete_fields if not f.unique}
        for n in range(205):
            copy = Order.objects.create(**{**base, "idempotency_key": f"COPY-{n}"})
            Invoice.objects.create(**{**invoice, "order_id": copy.pk, "number": f"COPY-{n}"})
            ChannelOrder.objects.create(channel=self.channel, order=copy, external_order_id=f"COPY-{n}")
        self.assertEqual(len(recon.unreleased(self.channel)), 206)


class PageTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def test_recon_page(self):
        page = self.client.get(reverse("merchant-marketplace-recon"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Kopi Official")
        self.assertContains(page, "S2")
        page = self.client.get(reverse("merchant-marketplace-recon") + f"?toko={self.channel.pk}")
        self.assertEqual(page.status_code, 200)

    def test_setup_preview_and_book(self):
        url = reverse("merchant-wallet-import", args=[self.channel.pk])
        self.client.post(reverse("merchant-wallet-setup", args=[self.channel.pk]))
        account = wallet.wallet_of(SalesChannel.objects.get(pk=self.channel.pk))
        self.assertIsNotNone(account)
        self.assertEqual(self.client.get(url).status_code, 200)
        preview = self.client.post(url, {"file": _file(self.today), "bank": self.bca.pk}, HTTP_HX_REQUEST="true")
        self.assertContains(preview, "Penarikan ke bank")
        self.assertEqual(CashTransaction.objects.count(), 0)
        booked = self.client.post(url, {"file": _file(self.today), "bank": self.bca.pk, "action": "book"})
        self.assertEqual(booked.status_code, 302)
        self.assertEqual(CashTransaction.objects.count(), 3)
        self.assertEqual(bank.balances(self.store, [account])[account.id], D(38500))
        page = self.client.get(reverse("merchant-marketplace-recon") + f"?toko={self.channel.pk}")
        self.assertContains(page, account.name)

    def test_income_import_defaults_to_the_wallet(self):
        account = wallet.ensure_wallet(self.channel)
        self.channel.refresh_from_db()
        book = openpyxl.Workbook()
        book.active.append(["No. Pesanan", "Tanggal Dana Dilepaskan", "Total Penghasilan", "Biaya Komisi"])
        book.active.append(["S2", self.today.isoformat(), 94000, -6000])
        stream = io.BytesIO()
        book.save(stream)
        self.client.post(reverse("merchant-income-import"), {"channel": self.channel.pk,
            "file": SimpleUploadedFile("income.xlsx", stream.getvalue())})
        income = ChannelOrderIncome.objects.get(channel_order__external_order_id="S2")
        from apps.accounting.models import Payout
        self.assertEqual(Payout.objects.get(reference=income.payout_reference).bank_account, account)


class AdsTests(Base):
    """S1 (100.000) releases 84.000 after commission 6.000 and GMV Max ads 10.000 taken out of the release; 10.000 more ads
    are paid from the wallet and 5.000 from BCA: the shop spent 25.000 on ads on 200.000 of sales."""

    def _release_with_ads(self, account=None):
        from apps.channels.parsers.income import parse_income
        book = openpyxl.Workbook()
        book.active.append(["No. Pesanan", "Tanggal Dana Dilepaskan", "Total Penghasilan", "Biaya Komisi",
            "Biaya Iklan GMV Max"])
        book.active.append(["S1", self.today.isoformat(), 84000, -6000, -10000])
        stream = io.BytesIO()
        book.save(stream)
        stream.seek(0)
        rows = parse_income(stream)
        self.assertEqual(rows[0].fees, {"commission": D(6000), "ads": D(10000)})
        return import_income(self.channel, rows, bank_account=account)

    def test_ads_taken_out_of_a_release_are_ads_not_fees(self):
        summary = self._release_with_ads()
        post_pending_entries()
        income = ChannelOrderIncome.objects.get()
        self.assertEqual((income.ads, income.commission, income.other_fee), (D(10000), D(6000), D(0)))
        self.assertEqual(income.fees_without_ads, D(6000))
        self.assertEqual(summary["net"], D(84000))
        self.assertEqual((_balance(self.store, "6410"), _balance(self.store, "6130")), (D(10000), D(0)))
        from apps.channels.reporting import sales_report
        report = sales_report(self.store, self.today.replace(day=1), self.today)
        shopee = next(r for r in report["channels"] if r["channel"] == "shopee")
        self.assertEqual((shopee["fees"], shopee["ads"]), (D(6000), D(10000)))   # never twice

    def test_the_recon_page_splits_ads_by_where_they_were_paid(self):
        account = wallet.ensure_wallet(self.channel)
        self._release_with_ads(account)
        rows = wallet.parse([HEADER, [self.today.isoformat(), "Isi Saldo Iklan", "", "", "-10.000", "Selesai", ""]])
        wallet.apply(self.channel, wallet.plan(self.channel, rows), bank_account=self.bca)
        bank.record_cash_transaction(self.store, kind=CashTransaction.SPEND, bank_account=self.bca,
            date=self.today, lines=[("6410", "Iklan Shopee kartu kredit", D(5000))])
        post_pending_entries()
        start = self.today.replace(day=1)
        ads = recon.build(self.store, start, self.today)["shops"][0]["ads"]
        self.assertEqual((ads["income"], ads["wallet"], ads["other"], ads["total"], ads["shared"]),
            (D(10000), D(10000), D(5000), D(25000), D(0)))
        self.assertEqual((ads["pct"], ads["roas"]), (D("12.5"), D("8.00")))
        self.assertEqual(ads["after"], D(84000) - D(10000) - D(5000))
        SalesChannel.objects.create(store=self.store, platform="shopee", name="Toko kedua")
        ads = recon.build(self.store, start, self.today, channel=self.channel)["shops"][0]["ads"]
        self.assertEqual((ads["other"], ads["shared"], ads["total"]), (D(0), D(5000), D(20000)))
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-marketplace-recon"))
        self.assertContains(page, "Dibayar dari saldo penjual")
        self.assertContains(page, "ROAS")


class AutoMatchTests(Base):
    def _bank_line(self, amount, day=None, text="TRF SHOPEE"):
        from apps.accounting.models import BankStatementLine
        return BankStatementLine.objects.create(store=self.store, bank_account=self.bca, date=day or self.today,
            description=text, amount=amount, import_key=f"{text}-{amount}-{day}")

    def test_a_withdrawal_pairs_with_the_bank_line_already_imported(self):
        line = self._bank_line(D(50000), self.today + timedelta(days=1))
        wallet.ensure_wallet(self.channel)
        done = wallet.apply(self.channel, wallet.plan(self.channel, self.parsed()), bank_account=self.bca)
        self.assertEqual(done["matched"], 1)
        line.refresh_from_db()
        self.assertEqual(line.status, "matched")

    def test_the_bank_line_imported_later_pairs_on_auto_match(self):
        wallet.ensure_wallet(self.channel)
        wallet.apply(self.channel, wallet.plan(self.channel, self.parsed()), bank_account=self.bca)
        line = self._bank_line(D(50000))
        self.assertEqual(bank.auto_match(self.bca), 1)
        line.refresh_from_db()
        self.assertEqual(line.status, "matched")

    def test_two_possibilities_are_left_for_a_person(self):
        for _ in range(2):
            bank.record_cash_transaction(self.store, kind=CashTransaction.RECEIVE, bank_account=self.bca,
                date=self.today, lines=[("7200", "Masuk", D(70000))])
        line = self._bank_line(D(70000))
        far = self._bank_line(D(70000), self.today + timedelta(days=10), text="LAIN")
        self.assertEqual(bank.auto_match(self.bca), 0)
        line.refresh_from_db()
        far.refresh_from_db()
        self.assertEqual((line.status, far.status), ("unmatched", "unmatched"))

    def test_the_button(self):
        wallet.ensure_wallet(self.channel)
        wallet.apply(self.channel, wallet.plan(self.channel, self.parsed()), bank_account=self.bca)
        line = self._bank_line(D(50000))
        self.client.force_login(self.owner)
        url = reverse("merchant-bank-account", args=[self.bca.pk])
        self.assertContains(self.client.get(url), "Cocokkan otomatis")
        self.client.post(url, {"action": "auto", "tab": "match"})
        line.refresh_from_db()
        self.assertEqual(line.status, "matched")


class TrendTests(Base):
    def test_six_months_with_this_month_last(self):
        account = wallet.ensure_wallet(self.channel)
        wallet.apply(self.channel, wallet.plan(self.channel, self.parsed()), bank_account=self.bca)
        post_pending_entries()
        trend = recon.ads_trend(self.channel, self.today)
        self.assertEqual(len(trend), 6)
        self.assertEqual(trend[-1]["start"], self.today.replace(day=1))
        self.assertEqual((trend[-1]["ads"], trend[-1]["bar"], trend[0]["ads"]), (D(10000), 100, D(0)))
        self.assertTrue(account)
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-marketplace-recon") + f"?toko={self.channel.pk}")
        self.assertContains(page, "Iklan 6 bulan terakhir")
        self.assertContains(self.client.get(reverse("merchant-marketplace-recon")), "Lihat tren iklan")


class StarterTests(TestCase):
    """A UMKM on Starter (no Kas & bank, no Biaya operasional) uses the whole flow from the Marketplace pages: no link
    on them leads to a page its plan locks."""

    def setUp(self):
        from test_platform import _store

        from apps.billing.models import Plan
        self.store = _store("umkm-recon", plan=Plan.objects.get(code="free"))
        self.owner = self.store.owner
        gudang = Warehouse.objects.create(store=self.store, name="G", code="G1")
        kopi = Product.objects.create(store=self.store, name="Kopi", slug="kopi", sku="KOPI", price=50000,
            cost_price=30000)
        InventoryLevel.objects.create(warehouse=gudang, product=kopi, on_hand=50)
        self.channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="Kopi Shopee")
        for order_id in ("S1", "S2"):
            import_order(self.channel, MarketplaceOrder(external_id=order_id, buyer_name="B", phone="0812",
                address="x", lines=[OrderLine(sku="KOPI", quantity=2, unit_price=D(50000))]))
        post_pending_entries()
        issue_pending_invoices()
        self.today = timezone.localdate()
        self.client.force_login(self.owner)
        self.url = reverse("merchant-marketplace-recon") + f"?toko={self.channel.pk}"

    def _no_locked_links(self, page):
        import re

        from apps.billing.modules import path_open
        for href in set(re.findall(r'href="(/books/[^"?#]*)', page.content.decode())):
            self.assertTrue(path_open(href), href)

    def test_the_guide_and_the_whole_flow_on_starter(self):
        page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Cara pakai")
        self.assertEqual([(g["key"], g["done"]) for g in page.context["guide"]], [("orders", True), ("sku", True),
            ("income", False), ("wallet", False), ("history", False)])     # Starter: no Saldo awal step
        self._no_locked_links(page)

        self.client.post(reverse("merchant-wallet-setup", args=[self.channel.pk]), {"next": self.url})
        url = reverse("merchant-wallet-import", args=[self.channel.pk])
        form = self.client.get(url)
        self.assertTrue(form.context["ask_new_bank"])        # only Kas utama: the page asks for the bank's name
        self._no_locked_links(form)
        booked = self.client.post(url, {"file": _file(self.today), "bank": "new", "new_bank": "BCA 1234",
            "action": "book"})
        self.assertEqual(booked.status_code, 302)
        from apps.accounting.models import BankAccount
        bca = BankAccount.objects.get(store=self.store, name="BCA 1234")
        self.assertEqual(bank.balances(self.store, [bca])[bca.id], D(50000))

        page = self.client.get(self.url)
        self.assertIsNone(page.context["guide"])              # every step done: the guide goes away
        self.assertContains(page, "paket Akuntansi lengkap")
        self._no_locked_links(page)

    def test_the_full_books_guide_starts_with_the_start_date_and_asks_for_unknown_skus(self):
        from apps.channels import recon
        from apps.channels.models import UnmappedSku
        steps = {g["key"]: g["done"] for g in recon.guide(self.store, full_books=True)}
        self.assertEqual(list(steps)[:3], ["start", "orders", "sku"])
        self.assertFalse(steps["start"])                      # no Saldo awal yet
        self.assertTrue(steps["sku"])
        UnmappedSku.objects.create(store=self.store, channel=self.channel, sku="X-9")
        self.assertFalse({g["key"]: g["done"] for g in recon.guide(self.store, full_books=True)}["sku"])

    def test_catat_iklan(self):
        kas = bank.bank_accounts(self.store)[0]
        url = reverse("merchant-marketplace-ads", args=[self.channel.pk])
        data = {"date": self.today.isoformat(), "amount": "25000", "paid_from": kas.pk, "idem": "k1"}
        self.client.post(url, data)
        self.client.post(url, data)                            # a double click books once
        post_pending_entries()
        self.assertEqual(_balance(self.store, "6410"), D(25000))
        ads = self.client.get(self.url).context["shops"][0]["ads"]
        self.assertEqual((ads["other"], ads["total"]), (D(25000), D(25000)))
        self.assertIn("Catat iklan", self.client.get(self.url).content.decode())
        refused = self.client.post(url, {"date": self.today.isoformat(), "amount": "", "paid_from": kas.pk},
            follow=True)
        self.assertContains(refused, "Isi jumlah iklan")

    def test_marketplace_pages_link_only_to_open_pages(self):
        for name in ("merchant-import", "merchant-income-import", "merchant-marketplace-month",
                "merchant-product-import-marketplace", "merchant-import-hub", "merchant-channels"):
            page = self.client.get(reverse(name))
            self.assertEqual(page.status_code, 200, name)
            with self.subTest(page=name):
                self._no_locked_links(page)


class ShopeeWalletApiTests(Base):
    """The wallet read from Shopee's get_wallet_transaction_list instead of a file: same plan, same booking."""

    def _api_rows(self):
        import calendar
        at = calendar.timegm(timezone.now().utctimetuple())
        return [
            {"transaction_id": 1, "status": "COMPLETED", "transaction_type": "ESCROW_VERIFIED_ADD", "amount": 93500,
                "current_balance": 93500, "create_time": at, "order_sn": "S1"},
            {"transaction_id": 2, "status": "COMPLETED", "transaction_type": "WITHDRAWAL_CREATED", "amount": -50000,
                "current_balance": 43500, "create_time": at, "withdrawal_id": 77},
            {"transaction_id": 3, "status": "COMPLETED", "transaction_type": "PAID_ADS", "amount": -10000,
                "current_balance": 33500, "create_time": at, "description": "Iklan Shopee"},
            {"transaction_id": 4, "status": "COMPLETED", "transaction_type": "WITHDRAWAL_CREATED", "amount": -9000,
                "create_time": at, "withdrawal_id": 78},
            {"transaction_id": 5, "status": "COMPLETED", "transaction_type": "WITHDRAWAL_CANCELLED", "amount": 9000,
                "create_time": at, "withdrawal_id": 78},
            {"transaction_id": 6, "status": "FAILED", "transaction_type": "ADJUSTMENT_ADD", "amount": 1000,
                "create_time": at},
        ]

    def test_transactions_are_read_like_the_file(self):
        from apps.channels.shopee_api import wallet_transactions
        rows = wallet_transactions(self._api_rows())
        self.assertEqual([(text.split(" · ")[0], amount) for _day, text, amount, *_ in rows],
            [("Penghasilan pesanan", D(93500)), ("Penarikan dana", D(-50000)), ("Iklan", D(-10000))])

    def test_booked_once_and_by_transaction_id(self):
        from unittest import mock

        from apps.channels.shopee_api import ShopeeAdapter, wallet_transactions
        wallet.ensure_wallet(self.channel)
        found = wallet_transactions(self._api_rows())
        with mock.patch.object(ShopeeAdapter, "fetch_wallet", return_value=found):
            rows = wallet.plan(self.channel, wallet.from_api(self.channel, self.today, self.today))
            self.assertEqual([(r.kind, r.status) for r in rows],
                [("income", "new"), ("withdrawal", "new"), ("ads", "new")])
            done = wallet.apply(self.channel, rows, bank_account=self.bca)
            self.assertEqual((done["income"], done["withdrawals"], done["other"]), (1, 1, 1))
            again = wallet.plan(self.channel, wallet.from_api(self.channel, self.today, self.today))
            self.assertEqual({r.status for r in again}, {"done"})

    def test_the_page_offers_it_when_connected(self):
        from unittest import mock

        from apps.channels.shopee_api import ShopeeAdapter, wallet_transactions
        wallet.ensure_wallet(self.channel)
        self.client.force_login(self.owner)
        url = reverse("merchant-wallet-import", args=[self.channel.pk])
        self.assertNotContains(self.client.get(url), "Ambil dari Shopee")
        found = wallet_transactions(self._api_rows())
        with mock.patch("apps.channels.wallet.api_ready", return_value=True), \
                mock.patch.object(ShopeeAdapter, "fetch_wallet", return_value=found):
            self.assertContains(self.client.get(url), "Ambil dari Shopee")
            preview = self.client.post(url, {"source": "api", "bank": self.bca.pk}, HTTP_HX_REQUEST="true")
            self.assertContains(preview, "Penarikan ke bank")
            self.assertContains(preview, 'name="source" value="api"')
            self.client.post(url, {"source": "api", "bank": self.bca.pk, "action": "book"})
        self.assertEqual(CashTransaction.objects.count(), 2)          # the withdrawal and the ads
        self.assertTrue(ChannelOrderIncome.objects.filter(channel_order__external_order_id="S1").exists())


class BerandaTests(Base):
    def test_late_money_and_unmatched_withdrawals_are_on_beranda(self):
        later = self.today + timedelta(days=recon.LATE_DAYS)
        rows = recon.todo_items(self.store, later)
        self.assertEqual([r["count"] for r in rows], [2])
        self.assertIn("belum cair", rows[0]["label"])
        wallet.ensure_wallet(self.channel)
        wallet.apply(self.channel, wallet.plan(self.channel, self.parsed()), bank_account=self.bca)
        rows = recon.todo_items(self.store, self.today + timedelta(days=recon.LATE_TRANSFER))
        self.assertIn("penarikan saldo marketplace belum ada di mutasi bank", [r["label"] for r in rows])
        self.assertEqual(len(recon.todo_items(self.store, self.today + timedelta(days=recon.LATE_TRANSFER),
            full_books=False)), 0)       # Starter cannot match bank lines: no row it cannot act on

    def test_the_rows_show_on_beranda(self):
        from unittest import mock
        self.client.force_login(self.owner)
        row = {"count": 2, "label": "pesanan marketplace belum cair lewat 14 hari (Rp200.000)",
            "url": reverse("merchant-marketplace-recon"), "action": "Periksa →", "icon": "alert", "tone": "warn"}
        with mock.patch("apps.channels.recon.todo_items", return_value=[row]):
            page = self.client.get(reverse("merchant-dashboard"))
        self.assertContains(page, "pesanan marketplace belum cair")
