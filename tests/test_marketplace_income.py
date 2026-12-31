"""Income reports give each marketplace order its real fees and book the payout."""
import io
from datetime import date
from decimal import Decimal

import openpyxl
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from apps.accounting.ledger import CASH, FEES, MARKETPLACE, account_balances, post_pending_entries
from apps.accounting.models import Payout
from apps.catalog.models import InventoryLevel, Product, Warehouse
from apps.channels.adapters import MarketplaceOrder, OrderLine
from apps.channels.income import import_income
from apps.channels.models import ChannelOrderIncome, SalesChannel
from apps.channels.parsers.income import parse_income
from apps.channels.services import ChannelImportError, import_order
from apps.shops.models import Store

HEADER = ["No. Pesanan", "Tanggal Dana Dilepaskan", "Total Penghasilan", "Biaya Komisi",
    "Biaya Layanan", "Biaya Administrasi", "Voucher Ditanggung Penjual", "Biaya Afiliasi",
    "Harga Produk"]


def _xlsx(rows, header=HEADER):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["Laporan Penghasilan"])
    sheet.append(header)
    for row in rows:
        sheet.append(row)
    stream = io.BytesIO()
    book.save(stream)
    stream.seek(0)
    return stream


def _balance(store, code):
    return {a.code: a.balance for a in account_balances(store)}.get(code, Decimal(0))


class ParserTests(TestCase):
    def test_reads_fees_by_header_keywords(self):
        rows = parse_income(_xlsx([["S1", "2026-11-10", 88000, -6000, 2000, 1000, 3000, 0, 100000],
            ["Total", None, 88000, None, None, None, None, None, None]]))

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row.order_id, row.net, row.released_on), ("S1", Decimal(88000),
            date(2026, 11, 10)))
        self.assertEqual(row.fees, {"commission": Decimal(6000), "service_fee": Decimal(2000),
            "admin_fee": Decimal(1000), "voucher": Decimal(3000)})

    def test_indonesian_number_text_and_csv(self):
        csv = ("No. Pesanan,Total Penghasilan,Biaya Komisi\nS1,\"Rp 88.000\",\"(6.000)\"\n")
        rows = parse_income(csv, "laporan.csv")

        self.assertEqual((rows[0].net, rows[0].fees["commission"]), (Decimal(88000), Decimal(6000)))

    def test_shipping_the_buyer_paid_is_not_a_cost_of_the_seller(self):
        """Shopee's report has the courier's whole charge and the buyer's payment for it in two columns."""
        header = ["No. Pesanan", "Total Penghasilan", "Harga Produk", "Ongkir Dibayar Pembeli",
            "Ongkos Kirim yang Dibayarkan ke Jasa Kirim", "Gratis Ongkir dari Shopee", "Biaya Administrasi"]
        same, short = parse_income(_xlsx([["S1", 91000, 100000, 20000, -20000, 0, -9000],
            ["S2", 88000, 100000, 15000, -20000, 2000, -9000]], header=header))
        self.assertEqual(same.fees, {"admin_fee": Decimal(9000)})
        self.assertEqual(short.fees, {"shipping_fee": Decimal(3000), "admin_fee": Decimal(9000)})
        for row in (same, short):      # what the report itemises is exactly what was kept
            self.assertEqual(sum(line[2] for line in row.lines), Decimal(100000) - row.net)

    def test_a_file_without_the_needed_columns_is_refused(self):
        with self.assertRaises(ChannelImportError):
            parse_income(_xlsx([["a", "b"]], header=["Nama", "Alamat"]))


class ImportTests(TestCase):
    def setUp(self):
        owner = User.objects.create_user("income-owner")
        self.store = Store.objects.create(owner=owner, name="Toko", slug="toko-income")
        gudang = Warehouse.objects.create(store=self.store, name="G", code="G1")
        kopi = Product.objects.create(store=self.store, name="Kopi", slug="kopi", sku="KOPI",
            price=50000)
        InventoryLevel.objects.create(warehouse=gudang, product=kopi, on_hand=50)
        self.channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="S")
        for order_id in ("S1", "S2"):
            import_order(self.channel, MarketplaceOrder(external_id=order_id, buyer_name="B",
                phone="0812", address="x", lines=[OrderLine(sku="KOPI", quantity=2,
                    unit_price=Decimal(50000))]))
        post_pending_entries()

    def test_income_moves_the_marketplace_receivable_to_cash_less_fees(self):
        rows = parse_income(_xlsx([["S1", "2026-11-10", 88000, -6000, 2000, 1000, 3000, 0, 100000],
            ["S2", "2026-11-10", 90000, -6000, 2000, 0, 0, 0, 100000]]))

        summary = import_income(self.channel, rows)

        self.assertEqual((summary["orders"], summary["payouts"], summary["errors"]), (2, 1, []))
        self.assertEqual(summary["net"], Decimal(178000))
        income = ChannelOrderIncome.objects.get(channel_order__external_order_id="S1")
        # 100.000 charged, 88.000 released: 12.000 of fees, itemised 6.000 + 2.000 + 1.000 +
        # 3.000 voucher, so nothing is left unexplained.
        self.assertEqual((income.commission, income.voucher, income.other_fee, income.total_fees),
            (Decimal(6000), Decimal(3000), Decimal(0), Decimal(12000)))
        self.assertEqual(_balance(self.store, MARKETPLACE), 0)
        self.assertEqual(_balance(self.store, CASH), Decimal(178000))
        # The 22.000 kept by Shopee is split over the fee accounts, by what each charge was.
        from django.db.models import Sum
        by = lambda *names: sum((ChannelOrderIncome.objects.aggregate(t=Sum(n))["t"] or 0
            for n in names), Decimal(0))
        self.assertEqual(_balance(self.store, "6110"), by("commission"))
        self.assertEqual(_balance(self.store, "6120"), by("service_fee", "admin_fee"))
        self.assertEqual(_balance(self.store, "6140"), by("voucher"))
        self.assertEqual(_balance(self.store, FEES), by("other_fee"))
        total = sum((_balance(self.store, code) for code in ("6100", "6110", "6120", "6130",
            "6140", "6150")), Decimal(0))
        self.assertEqual(total, Decimal(22000))
        self.assertGreater(_balance(self.store, "6110"), 0)
        self.assertGreater(_balance(self.store, "6140"), 0)

    def test_unitemised_deductions_become_other_fee(self):
        rows = parse_income(_xlsx([["S1", "2026-11-10", 90000, -4000, 0, 0, 0, 0, 100000]]))

        import_income(self.channel, rows)

        income = ChannelOrderIncome.objects.get()
        self.assertEqual((income.commission, income.other_fee), (Decimal(4000), Decimal(6000)))

    def test_reuploading_is_safe_and_new_orders_still_pay_out(self):
        first = parse_income(_xlsx([["S1", "2026-11-10", 90000, -4000, 0, 0, 0, 0, 100000]]))
        import_income(self.channel, first)

        again = import_income(self.channel, first)
        self.assertEqual((again["orders"], again["already"], again["payouts"]), (0, 1, 0))

        both = parse_income(_xlsx([["S1", "2026-11-10", 90000, -4000, 0, 0, 0, 0, 100000],
            ["S2", "2026-11-10", 90000, -4000, 0, 0, 0, 0, 100000]]))
        later = import_income(self.channel, both)
        self.assertEqual((later["orders"], later["already"], later["payouts"]), (1, 1, 1))
        self.assertEqual(Payout.objects.count(), 2)

    def test_unknown_orders_and_missing_dates_are_reported(self):
        rows = parse_income(_xlsx([["NOPE", "2026-11-10", 90000, 0, 0, 0, 0, 0, 0]]))
        self.assertIn("belum diimpor", import_income(self.channel, rows)["errors"][0])

        rows = parse_income(_xlsx([["S1", None, 90000, 0, 0, 0, 0, 0, 0]]))
        self.assertIn("tanggal pencairan", import_income(self.channel, rows)["errors"][0])
        summary = import_income(self.channel, rows, default_release=date(2026, 11, 11))
        self.assertEqual(summary["orders"], 1)

    def test_cancelled_orders_are_skipped(self):
        cancelled = MarketplaceOrder(external_id="S1", buyer_name="B", phone="0812", address="x",
            status_text="Batal", lines=[OrderLine(sku="KOPI", quantity=2,
                unit_price=Decimal(50000))])
        import_order(self.channel, cancelled)
        rows = parse_income(_xlsx([["S1", "2026-11-10", 0, 0, 0, 0, 0, 0, 0]]))

        summary = import_income(self.channel, rows)

        self.assertEqual((summary["orders"], len(summary["warnings"])), (0, 1))

    def test_page_imports_a_file(self):
        self.client.force_login(self.store.owner)
        upload = SimpleUploadedFile("income.xlsx", _xlsx(
            [["S1", "2026-11-10", 90000, -4000, 0, 0, 0, 0, 100000]]).read())

        response = self.client.post(f"/books/marketplace/penghasilan/?store={self.store.id}",
            {"channel": self.channel.id, "file": upload})

        self.assertContains(response, "Hasil impor")
        self.assertEqual(ChannelOrderIncome.objects.count(), 1)


class FeeAccountTests(ImportTests):
    def test_the_profit_and_loss_shows_each_marketplace_charge_on_its_own_line(self):
        import datetime

        from apps.accounting import reports
        rows = parse_income(_xlsx([["S1", "2026-11-10", 88000, -6000, 2000, 1000, 3000, 0, 100000]]))
        import_income(self.channel, rows)
        names = {r["name"] for r in reports.profit_and_loss(self.store, datetime.date(2026, 11, 1),
            datetime.date(2026, 11, 30))["sections"]["operating"]}
        self.assertIn("Komisi marketplace", names)
        self.assertIn("Voucher & promo ditanggung penjual", names)

    def test_a_plain_payout_file_still_books_all_fees_in_the_general_account(self):
        from datetime import date

        from apps.accounting.models import Payout
        from apps.accounting.payouts import import_payout
        from apps.orders.models import PaymentTransaction
        payment = PaymentTransaction.objects.filter(order__store=self.store).first()
        payout, _ = import_payout(self.store, "shopee", "CSV-1", {"paid_on": date(2026, 11, 2),
            "lines": [{"number": 2, "order": payment.external_id, "amount": payment.amount,
                "fee": Decimal(7000)}]})
        self.assertEqual(Payout.objects.get(pk=payout.pk).fee_breakdown, {})
        self.assertEqual(_balance(self.store, FEES), Decimal(7000))
        self.assertEqual(_balance(self.store, "6110"), 0)

    def test_the_split_always_adds_up_to_the_payout_fees_even_with_a_rounding_remainder(self):
        from apps.accounting.ledger import _fee_amounts
        from apps.accounting.models import Payout
        payout = Payout(fees=Decimal(1000), fee_breakdown={"6110": "600.00", "6140": "300.00"})
        split = _fee_amounts(payout)
        self.assertEqual(sum(split.values()), Decimal(1000))
        self.assertEqual(split[FEES], Decimal(100))
        over = Payout(fees=Decimal(500), fee_breakdown={"6110": "600.00"})
        self.assertEqual(sum(_fee_amounts(over).values()), Decimal(500))


class InvoiceMarketplacePanelTests(ImportTests):
    def test_the_invoice_shows_the_shop_the_fees_and_the_payout(self):
        from django.urls import reverse

        from apps.tax.models import Invoice
        client = self.client
        client.force_login(self.store.owner)
        invoice = Invoice.objects.filter(order__external_order_id="S1").get()
        before = client.get(reverse("merchant-invoice-detail", args=[invoice.id]))
        self.assertContains(before, "Shopee")
        self.assertContains(before, "Impor laporan penghasilan")   # no fees known yet
        rows = parse_income(_xlsx([["S1", "2026-11-10", 88000, -6000, 2000, 1000, 3000, 0, 100000]]))
        import_income(self.channel, rows)
        page = client.get(reverse("merchant-invoice-detail", args=[invoice.id]))
        self.assertContains(page, "Dana diterima")
        self.assertContains(page, "88.000")
        self.assertContains(page, "Komisi")
        self.assertContains(page, "−Rp6.000")
        self.assertContains(page, "Pencairan")

    def test_a_manual_invoice_has_no_marketplace_panel(self):
        from django.urls import reverse
        self.client.force_login(self.store.owner)
        from apps.catalog.models import Product
        from apps.tax.sales import create_sales_invoice
        invoice = create_sales_invoice(self.store, buyer_name="X", lines=[{
            "product": Product.objects.get(sku="KOPI"), "qty": 1, "unit_price": Decimal(50000)}])
        self.assertNotContains(self.client.get(reverse("merchant-invoice-detail", args=[invoice.id])),
            "Status di marketplace")


class ChannelRecapMarketplaceTests(ImportTests):
    def test_the_recap_shows_fees_money_received_and_orders_not_yet_paid_out(self):
        import datetime

        from django.urls import reverse
        from django.utils import timezone

        from apps.channels.invoice_recap import invoice_recap
        rows = parse_income(_xlsx([["S1", "2026-11-10", 88000, -6000, 2000, 1000, 3000, 0, 100000]]))
        import_income(self.channel, rows)   # S1 has its income report, S2 does not
        today = timezone.localdate()
        recap = invoice_recap(self.store, today - datetime.timedelta(days=5), today, today=today)
        shopee = next(r for r in recap["channels"] if r["channel"] == "shopee")
        self.assertEqual((shopee["fees"], shopee["released"], shopee["income_count"]),
            (Decimal(12000), Decimal(88000), 1))
        self.assertEqual((shopee["awaiting_count"], shopee["awaiting_value"]), (1, Decimal(100000)))
        self.assertTrue(recap["has_marketplace"])
        self.client.force_login(self.store.owner)
        page = self.client.get(reverse("merchant-channel-recap"))
        self.assertContains(page, "Dana diterima")
        self.assertContains(page, "Belum cair")

    def test_stores_without_marketplace_orders_do_not_get_the_extra_columns(self):
        from django.urls import reverse
        other = Store.objects.create(owner=self.store.owner, name="Polos", slug="polos-x")
        self.client.force_login(self.store.owner)
        page = self.client.get(reverse("merchant-channel-recap"), {"store": other.id})
        self.assertNotContains(page, "Biaya marketplace")


class WholeShopeeChainTests(TestCase):
    """Order file -> invoice -> income report with fees -> payout into a bank account -> bank
    statement line -> every reconciliation check. If these tie, the books are usable."""

    def test_from_the_order_file_to_a_reconciled_bank_account(self):
        import datetime

        from django.utils import timezone

        from apps.accounting import bank, controls
        from apps.accounting.ledger import post_everything
        from apps.accounting.models import BankStatementLine
        from apps.tax.models import Invoice
        owner = User.objects.create_user("chain-owner")
        store = Store.objects.create(owner=owner, name="Toko Rantai", slug="toko-rantai")
        gudang = Warehouse.objects.create(store=store, name="G", code="G1")
        kopi = Product.objects.create(store=store, name="Kopi", slug="kopi", sku="KOPI", price=50000,
            cost_price=Decimal(30000))
        InventoryLevel.objects.create(warehouse=gudang, product=kopi, on_hand=50)
        channel = SalesChannel.objects.create(store=store, platform="shopee", name="Toko Shopee")
        bank.bank_accounts(store)[0]
        bca = bank.add_bank_account(store, name="BCA")
        from apps.accounting import inventory
        inventory.adjust_books(store, date=datetime.date(2026, 10, 1))   # opening stock, as a client does
        placed = timezone.make_aware(datetime.datetime(2026, 10, 20, 10, 0))
        import_order(channel, MarketplaceOrder(external_id="S100", buyer_name="Rina", phone="0812",
            address="Bandung", status_text="Selesai", placed_at=placed, paid_at=placed,
            lines=[OrderLine(sku="KOPI", quantity=2, unit_price=Decimal(50000))]))
        post_everything()

        invoice = Invoice.objects.get(order__external_order_id="S100")
        self.assertEqual((invoice.issued_on, invoice.status, invoice.total),
            (datetime.date(2026, 10, 20), "paid", Decimal(100000)))
        self.assertEqual(_balance(store, MARKETPLACE), Decimal(100000))   # owed by Shopee, in October
        self.assertEqual(_balance(store, "5100"), Decimal(60000))          # cost of the 2 units

        rows = parse_income(_xlsx([["S100", "2026-10-27", 88000, -6000, 2000, 1000, 3000, 0, 100000]]))
        summary = import_income(channel, rows, bank_account=bca)
        self.assertEqual((summary["orders"], summary["payouts"], summary["errors"]), (1, 1, []))
        post_everything()

        self.assertEqual(_balance(store, MARKETPLACE), 0)
        self.assertEqual(_balance(store, bca.account.code), Decimal(88000))
        self.assertEqual(_balance(store, CASH), 0)
        self.assertEqual(_balance(store, "6110"), Decimal(6000))     # commission
        self.assertEqual(_balance(store, "6140"), Decimal(3000))     # seller voucher

        statement, _ = bank.parse_statement("Tanggal,Keterangan,Debit,Kredit,Saldo\n"
            "27/10/2026,CR SHOPEE PENCAIRAN,,88.000,88.000\n")
        bank.import_statement(bca, statement)
        line = BankStatementLine.objects.get()
        suggested = bank.suggestions(line)
        self.assertEqual(len(suggested), 1)
        bank.match_line(line, suggested[0])

        results = {c.key: c for c in controls.run_checks(store, datetime.date(2026, 11, 1))}
        for key in ("trial_balance", "unposted", "invoice_journal", "invoice_status", "receivable",
                f"bank_{bca.pk}", "providers", "income", "negative_inventory", "inventory"):
            self.assertEqual(results[key].status, "ok", f"{key}: {results[key].summary}")


SHOPEE_HEAD = ["No.", "Lihat berdasarkan", "No. Pesanan", "No. Pengajuan", "ID Produk", "Nama Produk",
    "Waktu Pesanan Dibuat", "Tanggal Dana Dilepaskan", "Metode Pelepasan Dana", "Tipe Pesanan", "Total Penghasilan",
    "Harga Produk", "Jumlah Pengembalian Dana ke Pembeli", "Ongkir Dibayar Pembeli",
    "Ongkos Kirim yang Dibayarkan ke Jasa Kirim", "Gratis Ongkir dari Shopee", "Ongkos Kirim Pengembalian Barang",
    "Voucher disponsor oleh Penjual", "Biaya Administrasi", "Biaya Proses Pesanan", "Biaya Isi Saldo Otomatis (dari Penghasilan)",
    "PPh 22", "Kode Voucher", "Pro-rata Voucher Shopee untuk Pengembalian Barang"]


def _shopee(orders, summary_total=None):
    """A workbook laid out as Shopee's "Income sudah dilepas" download (checked against the real September and October
    2026 files): Summary first, then Seller Fee, then Penghasilan with two group-label rows above its headers and each
    order followed by its "Sku" rows repeating the order's figures. Buyer data is made up."""
    book = openpyxl.Workbook()
    summary = book.active
    summary.title = "Summary"
    for row in (["Laporan Penghasilan"], [], ["Ringkasan Penghasilan", None, None, "Rp"],
                ["1. Total Pendapatan", None, None, 1], ["3. Total yang Dilepas", None, None,
                 summary_total if summary_total is not None else sum(o["net"] for o in orders)]):
        summary.append(row)
    book.create_sheet("Seller Fee").append(["No.", "No. Pesanan", "Biaya Platform"])
    sheet = book.create_sheet("Penghasilan")
    sheet.append(["Informasi Pesanan"] + [None] * 9 + ["Rincian Jumlah Pelepasan Dana"])
    sheet.append([""] + [None] * 9 + ["Total Penghasilan", "Subtotal Pesanan"])
    sheet.append(SHOPEE_HEAD)
    for n, o in enumerate(orders, 1):
        figures = [o["net"], o["price"], -o.get("refund", 0), o.get("ship", 0), -o.get("ship", 0) - o.get("extra_ship", 0),
                   o.get("free_ship", 0), -o.get("return_ship", 0), 0, -o["admin"], -1250, -o.get("ads", 0),
                   -o.get("pph22", 0), "", "0"]
        sheet.append([n, "Order", o["id"], "", "-", "-", "2026-10-01", "2026-10-05", "Saldo Penjual", "Normal Order"] + figures)
        sheet.append([n, "Sku", o["id"], "", "4921", "Sepatu - Black", "2026-10-01", "2026-10-05", "Saldo Penjual",
                      "Normal Order"] + figures)
    stream = io.BytesIO()
    book.save(stream)
    stream.seek(0)
    return stream


class ShopeeIncomeFileTests(ImportTests):
    """The real Shopee income file (2026-12-10, user: "the income ... for the shopee reconciliation"): it opens on its
    Summary sheet, so the importer refused it; it repeats each order on Sku rows, which would have counted it twice."""

    def test_reads_the_penghasilan_sheet_once_per_order_with_its_charges(self):
        rows = parse_income(_shopee([
            {"id": "S1", "net": 83750, "price": 100000, "ship": 9000, "extra_ship": 2000, "free_ship": 500,
             "return_ship": 0, "admin": 8000, "ads": 5000, "pph22": 500},
            {"id": "S2", "net": 90250, "price": 100000, "admin": 8500}]), "Income.sudah dilepas.xlsx")
        self.assertEqual([r.order_id for r in rows], ["S1", "S2"])            # Sku rows left out
        s1 = rows[0]
        self.assertEqual(s1.net, Decimal(83750))
        self.assertEqual(s1.fees, {"shipping_fee": Decimal(1500), "admin_fee": Decimal(9250), "ads": Decimal(5000),
                                   "pph22": Decimal(500)})                    # 11.000 to the courier − 9.000 from the buyer − 500 back
        self.assertEqual(sum(s1.fees.values()), Decimal(100000) - s1.net)    # the report explains all that was kept
        self.assertEqual(rows[1].fees, {"admin_fee": Decimal(9750)})

    def test_a_file_that_does_not_add_up_to_its_summary_is_refused(self):
        with self.assertRaisesRegex(ChannelImportError, "tidak sama dengan ringkasan"):
            parse_income(_shopee([{"id": "S1", "net": 90000, "price": 100000, "admin": 8750}], summary_total=91000))

    def test_a_refund_is_settled_by_its_return_never_booked_as_a_fee(self):
        from apps.tax.credit_notes import create_credit_note
        from apps.tax.models import CreditNote, Invoice
        file = [{"id": "S1", "net": 40000, "price": 100000, "refund": 50000, "admin": 8750}]
        summary = import_income(self.channel, parse_income(_shopee(file)))
        self.assertIn("returnya belum dicatat", summary["errors"][0])       # nothing booked yet
        self.assertFalse(ChannelOrderIncome.objects.exists())
        from apps.channels.models import ChannelOrder
        invoice = Invoice.objects.get(order=ChannelOrder.objects.get(external_order_id="S1").order)
        item = invoice.items.first()
        create_credit_note(invoice, issued_on=date(2026, 10, 3), excess_action=CreditNote.EXCESS_PLATFORM,
            lines=[{"item": item, "quantity": 1, "unit_price": item.unit_price, "restock": True}])
        summary = import_income(self.channel, parse_income(_shopee(file)), default_release=date(2026, 10, 5))
        self.assertEqual(summary["errors"], [])
        income = ChannelOrderIncome.objects.get()
        # 100.000 sold − 50.000 returned = 50.000 owed; 40.000 released, so 10.000 kept: 8.750 + 1.250 admin.
        self.assertEqual((income.admin_fee, income.other_fee, income.total_fees), (Decimal(10000), Decimal(0),
                                                                                   Decimal(10000)))
        post_pending_entries()
        self.assertEqual(_balance(self.store, MARKETPLACE), Decimal(100000))   # only S2 is still owed

    def test_the_upload_page_lists_a_refund_waiting_for_its_return_with_a_button(self):
        self.client.force_login(self.store.owner)
        file = [{"id": "S1", "net": 40000, "price": 100000, "refund": 50000, "admin": 8750}]
        upload = SimpleUploadedFile("Income.sudah dilepas.xlsx", _shopee(file).read())
        response = self.client.post(reverse("merchant-income-import"), {"channel": self.channel.pk, "file": upload,
            "release_date": "2026-10-05"})
        page = response.content.decode()
        self.assertIn('id="refund-waiting"', page)
        self.assertIn("returnya belum dicatat (1)", page)
        self.assertIn(reverse("merchant-return-start") + "?q=S1", page)
        self.assertNotIn("S1: Shopee mengembalikan", page)          # listed once, as a row, not as an error line
        self.assertFalse(ChannelOrderIncome.objects.exists())


class IncomePageTests(ImportTests):
    """The upload page says one thing once: which orders are missing, and in which shop they are."""

    def upload(self, *ids, **data):
        self.client.force_login(self.store.owner)
        file = SimpleUploadedFile("Income.sudah dilepas.xlsx",
            _shopee([{"id": i, "net": 90250, "price": 100000, "admin": 8500} for i in ids]).read())
        return self.client.post(reverse("merchant-income-import"), {"channel": self.channel.pk, "file": file, **data})

    def test_orders_never_imported_are_one_message_with_a_button(self):
        response = self.upload("S1", *(f"X{n}" for n in range(40)))
        missing = response.context["missing"]
        self.assertEqual((missing["count"], len(missing["numbers"]), missing["more"], missing["elsewhere"]), (40, 30, 10, []))
        self.assertEqual((response.context["summary"]["orders"], response.context["other_errors"]), (1, []))
        page = response.content.decode()
        self.assertEqual(page.count("belum diimpor"), 1)
        self.assertIn(f"toko={self.channel.pk}", page)

    def test_a_report_of_another_shop_names_that_shop(self):
        other = SalesChannel.objects.create(store=self.store, platform="shopee", name="Toko Kedua")
        response = self.upload("S1", "S2", channel=other.pk)
        self.assertEqual(response.context["missing"]["elsewhere"], [{"name": "S", "n": 2}])
        self.assertContains(response, "Periksa apakah toko yang dipilih sudah benar")
        self.assertFalse(ChannelOrderIncome.objects.exists())

    def test_the_only_shop_is_chosen_and_a_link_can_choose_one(self):
        self.client.force_login(self.store.owner)
        url = reverse("merchant-income-import")
        self.assertContains(self.client.get(url), f'<option value="{self.channel.pk}" selected>')
        other = SalesChannel.objects.create(store=self.store, platform="lazada", name="L")
        self.assertNotContains(self.client.get(url), f'<option value="{self.channel.pk}" selected>')
        self.assertContains(self.client.get(f"{url}?toko={other.pk}"), f'<option value="{other.pk}" selected>')

    def test_an_empty_month_offers_the_last_month_with_orders(self):
        from django.utils import timezone

        from apps.orders.models import Order
        from apps.tax.models import Invoice
        from apps.tax.services import issue_pending_invoices
        issue_pending_invoices()
        Order.objects.filter(store=self.store).update(created_at=timezone.make_aware(timezone.datetime(2026, 10, 31, 23, 30)))
        Invoice.objects.filter(store=self.store).update(issued_on=date(2026, 10, 31))
        self.client.force_login(self.store.owner)
        for url in (reverse("merchant-order-recon", args=[self.channel.pk]), reverse("merchant-order-checks"),
                reverse("merchant-marketplace-month")):
            with self.subTest(url):
                empty = self.client.get(url, {"month": "2026-12"})
                self.assertEqual(empty.context["latest"], date(2026, 10, 1))
                self.assertContains(empty, "month=2026-10")
                self.assertIsNone(self.client.get(url, {"month": "2026-10"}).context["latest"])

    def test_the_shop_pages_ask_for_the_file_as_it_is(self):
        self.client.force_login(self.store.owner)
        self.assertContains(self.client.get(reverse("merchant-channels")), reverse("merchant-marketplace-month"))
        for platform in ("tiktok_shop", "tokopedia", "lazada"):
            shop = SalesChannel.objects.create(store=self.store, platform=platform, name="T")
            page = self.client.get(reverse("merchant-channel-detail", args=[shop.pk])).content.decode()
            self.assertIn("lalu unggah di sini tanpa diubah", page)
            self.assertNotIn("salin ke", page)


class BuyerPaidShippingTests(TestCase):
    """The order's total holds the shipping the buyer paid (2026-12-31, found with two real monthly reports). The report
    takes it off the courier's charge, so the gap was booked as an unknown fee (6100) and raised "Tarif nyata".

    Worked example: goods 100.000 + ongkir 20.000 = 120.000; the courier takes 22.000, admin 8.000 + 1.250 proses.
    Released 120.000 - 22.000 - 9.250 = 88.750. Shipping cost 22.000, marketplace fees 9.250, nothing unexplained."""

    def setUp(self):
        self.store = Store.objects.create(owner=User.objects.create_user("ongkir-owner"), name="T", slug="toko-ongkir")
        gudang = Warehouse.objects.create(store=self.store, name="G", code="G1")
        kopi = Product.objects.create(store=self.store, name="Kopi", slug="kopi", sku="KOPI", price=50000)
        InventoryLevel.objects.create(warehouse=gudang, product=kopi, on_hand=50)
        self.channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="S")
        self.order("S1")

    def order(self, number, **extra):
        import_order(self.channel, MarketplaceOrder(external_id=number, buyer_name="B", phone="0812", address="x",
            shipping_cost=Decimal(20000), lines=[OrderLine(sku="KOPI", quantity=2, unit_price=Decimal(50000))], **extra))
        post_pending_entries()

    def test_it_is_a_shipping_cost_and_not_an_unknown_fee(self):
        from apps.channels import settlement_lines
        summary = import_income(self.channel, parse_income(_shopee([
            {"id": "S1", "net": 88750, "price": 100000, "ship": 20000, "extra_ship": 2000, "admin": 8000}])))
        self.assertEqual((summary["errors"], summary["warnings"]), ([], []))
        income = ChannelOrderIncome.objects.get()
        self.assertEqual((income.shipping_fee, income.admin_fee, income.other_fee),
            (Decimal(22000), Decimal(9250), Decimal(0)))
        lines, rest = settlement_lines.of(income)
        self.assertEqual((sum(line.amount for line in lines), rest), (Decimal(31250), Decimal(0)))
        self.assertEqual([_balance(self.store, code) for code in (MARKETPLACE, "6100", "6130", CASH)],
            [0, 0, Decimal(22000), Decimal(88750)])

    def test_the_real_rate_leaves_it_out(self):
        from datetime import timedelta

        from apps.channels import margin_guard
        import_income(self.channel, parse_income(_shopee([
            {"id": "S1", "net": 88750, "price": 100000, "ship": 20000, "extra_ship": 2000, "admin": 8000}])))
        day = ChannelOrderIncome.objects.get().released_on
        real = margin_guard.real_rates(self.store, "shopee", day + timedelta(days=1))
        self.assertEqual((real["admin_pct"], real["service_pct"], real["payment_pct"], real["cut_pct"]),
            (Decimal("9.25"), Decimal("2.00"), Decimal(0), Decimal("11.25")))

    def test_a_report_that_does_not_name_it_counts_only_the_exact_amount(self):
        self.order("S2")
        import_income(self.channel, parse_income(_xlsx([["S1", "2026-11-10", 94000, -6000, 0, 0, 0, 0, 100000],
            ["S2", "2026-11-10", 93000, -6000, 0, 0, 0, 0, 100000]])))
        found = {i.channel_order.external_order_id: (i.shipping_fee, i.other_fee) for i in ChannelOrderIncome.objects.all()}
        self.assertEqual(found, {"S1": (Decimal(20000), Decimal(0)), "S2": (Decimal(0), Decimal(21000))})
        self.assertEqual(_balance(self.store, MARKETPLACE), 0)


class ReturnedBeforeImportTests(TestCase):
    def test_an_order_returned_before_it_was_imported_does_not_ask_for_an_invoice(self):
        from django.utils import timezone

        from apps.accounting import controls
        from apps.channels import marketplace_month, marketplace_tax
        from apps.channels.models import ChannelOrder
        from apps.orders.models import Order
        store = Store.objects.create(owner=User.objects.create_user("retur-owner"), name="T", slug="toko-retur")
        channel = SalesChannel.objects.create(store=store, platform="shopee", name="S")
        order = Order.objects.create(store=store, customer_name="B", phone="1", shipping_address="-", channel="shopee",
            subtotal=Decimal(100), total=Decimal(100), status="returned", idempotency_key="r-1")
        ChannelOrder.objects.create(channel=channel, order=order, external_order_id="R1")
        today = timezone.localdate()
        self.assertEqual(controls.paid_orders_without_invoice(store, today, {}).status, "ok")
        self.assertFalse([text for _level, text, _url in marketplace_tax.checks(store, today, today, [])
            if "belum punya invoice" in text])
        month = marketplace_month.build(store, today, today)      # nothing sold in the month: this used to crash
        self.assertNotIn("belum punya invoice", str(month["shops"][0]["steps"]))
        self.client.force_login(store.owner)
        self.assertEqual(self.client.get(f"/books/marketplace/bulan/?month={today:%Y-%m}").status_code, 200)
        Order.objects.filter(pk=order.pk).update(status="completed")      # a sale still does
        self.assertEqual(controls.paid_orders_without_invoice(store, today, {}).status, "warn")
