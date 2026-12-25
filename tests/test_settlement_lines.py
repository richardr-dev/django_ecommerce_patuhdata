"""Settlement lines: every deduction keeps the report's own name, nothing is lost in "other".

Worked example (made-up data): order S1 sold at 100.000 releases 80.000, so 20.000 was kept. The report names
Biaya Komisi 10.000, PPh 22 500, Denda Keterlambatan 3.000 (a column nobody mapped) and Kompensasi 1.500 back.
Lines: 10.000 + 500 + 3.000 − 1.500 = 12.000, so 8.000 is "tidak dirinci". The books are as before: komisi 10.000,
other_fee 9.500, PPh 22 500.
Order S2 sold at 100.000 releases 90.000 with Biaya Komisi 10.000: nothing left over."""
import csv
import io
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounting.ledger import post_pending_entries
from apps.catalog.models import Category, InventoryLevel, Product, Warehouse
from apps.channels import order_recon, settlement_lines
from apps.channels.adapters import MarketplaceOrder, OrderLine
from apps.channels.income import import_income
from apps.channels.models import ChannelOrderIncome, SalesChannel
from apps.channels.parsers.income import IncomeRow, parse_income
from apps.channels.services import import_order
from apps.channels.shopee_api import income_from_escrow
from apps.shops.models import Store
from apps.tax.services import issue_pending_invoices

D = Decimal
HEAD = ["No. Pesanan", "Tanggal Dana Dilepaskan", "Total Penghasilan", "Biaya Komisi", "PPh 22",
    "Denda Keterlambatan", "Kompensasi", "Total Biaya", "Dasar Pengenaan Pajak", "No. Telepon", "Username (Pembeli)"]


def _csv(rows):
    out = io.StringIO()
    csv.writer(out).writerows([HEAD, *rows])
    return out.getvalue()


def _rows(on):
    return [["S1", on, 80000, -10000, -500, -3000, 1500, -20000, 90000, "081200000001", "pembeli1"],
        ["S2", on, 90000, -10000, 0, 0, 0, -10000, 90000, "081200000002", "pembeli2"]]


class ReadingTests(SimpleTestCase):
    def setUp(self):
        self.s1, self.s2 = parse_income(_csv(_rows("2026-11-05")), "income.csv")

    def test_an_unknown_column_keeps_its_name_and_sign(self):
        self.assertEqual(self.s1.lines, [("Biaya Komisi", "commission", D(10000)), ("PPh 22", "pph22", D(500)),
            ("Denda Keterlambatan", "unknown", D(3000)), ("Kompensasi", "unknown", D(-1500))])

    def test_what_is_booked_does_not_change(self):
        self.assertEqual(self.s1.fees, {"commission": D(10000), "pph22": D(500)})

    def test_totals_tax_bases_and_buyer_details_are_never_lines(self):
        names = {name for row in (self.s1, self.s2) for name, *_ in row.lines}
        self.assertFalse(names & {"Total Biaya", "Dasar Pengenaan Pajak", "No. Telepon", "Username (Pembeli)"})

    def test_api_income_keeps_shopees_field_names(self):
        row = income_from_escrow("S9", None, 88000, {"order_income": {"commission_fee": 9000,
            "seller_transaction_fee": 1000, "credit_card_transaction_fee": 2000}})
        self.assertEqual(row.lines, [("commission_fee", "commission", D(9000)),
            ("seller_transaction_fee", "admin_fee", D(1000)), ("credit_card_transaction_fee", "admin_fee", D(2000))])


class BookedLinesTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("sl-owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-sl")
        gudang = Warehouse.objects.create(store=self.store, name="G", code="G1")
        kopi = Product.objects.create(store=self.store, category=Category.objects.create(name="K", slug="k-sl",
            store=self.store), name="Kopi", slug="kopi", sku="KOPI", price=50000, cost_price=30000)
        InventoryLevel.objects.create(warehouse=gudang, product=kopi, on_hand=50)
        self.channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="Kopi Official")
        for order_id in ("S1", "S2"):
            import_order(self.channel, MarketplaceOrder(external_id=order_id, buyer_name="B", phone="0812",
                address="x", lines=[OrderLine(sku="KOPI", quantity=2, unit_price=D(50000))]))
        post_pending_entries()
        issue_pending_invoices()
        self.today = timezone.localdate()

    def book(self):
        return import_income(self.channel, parse_income(_csv(_rows(f"{self.today:%Y-%m-%d}")), "income.csv"))

    def income(self, number):
        return ChannelOrderIncome.objects.get(channel_order__external_order_id=number)

    def test_the_worked_example(self):
        summary = self.book()
        self.assertEqual(summary["errors"], [])
        s1 = self.income("S1")
        self.assertEqual((s1.commission, s1.other_fee, s1.pph22), (D(10000), D(9500), D(500)))
        lines, rest = settlement_lines.of(s1)
        self.assertEqual((sum(line.amount for line in lines), rest), (D(12000), D(8000)))
        self.assertEqual(settlement_lines.of(self.income("S2"))[1], 0)
        self.assertEqual([w for w in summary["warnings"] if "belum dikenal" in w], [
            ("Kolom “Denda Keterlambatan” belum dikenal: Rp3.000 di 1 pesanan. Dicatat di biaya lain dan ditampilkan "
            "dengan nama aslinya di Rekonsiliasi per pesanan."),
            ("Kolom “Kompensasi” belum dikenal: -Rp1.500 di 1 pesanan. Dicatat di biaya lain dan ditampilkan "
            "dengan nama aslinya di Rekonsiliasi per pesanan.")])

    def test_lines_and_the_remainder_always_add_up_to_what_was_kept(self):
        self.book()
        data = order_recon.build(self.channel, self.today, self.today)["deductions"]
        self.assertEqual(sum(row["total"] for row in data["rows"]) + data["remainder"], data["total"])
        self.assertEqual((data["total"], data["remainder"]), (D(30000), D(8000)))
        self.assertEqual([row["name"] for row in data["unknown"]], ["Denda Keterlambatan", "Kompensasi"])

    def test_two_parts_of_one_day_keep_all_their_lines(self):
        parts = [IncomeRow(order_id="S1", net=D(net), released_on=self.today, fees={"commission": D(fee)}, line=n,
            lines=[("Biaya Komisi", "commission", D(fee))]) for n, (net, fee) in enumerate([(50000, 6000), (40000, 4000)], 2)]
        self.assertEqual(import_income(self.channel, parts)["errors"], [])
        self.assertEqual(settlement_lines.of(self.income("S1")),
            ([settlement_lines.Line("Biaya Komisi", "commission", D(10000))], D(0)))

    def test_an_order_settled_before_lines_were_kept_shows_its_fee_fields(self):
        self.book()
        ChannelOrderIncome.objects.update(lines=None)
        lines, rest = settlement_lines.of(self.income("S1"))
        self.assertEqual(({line.name: line.amount for line in lines}, rest),
            ({"Komisi": D(10000), "Biaya lain": D(9500), "PPh 22": D(500)}, 0))

    def test_the_page_and_the_csv_show_them(self):
        self.book()
        self.client.force_login(self.owner)
        url = reverse("merchant-order-recon", args=[self.channel.pk])
        page = self.client.get(url)
        for text in ("Denda Keterlambatan", "belum dikenal", "Tidak dirinci di laporan", "Total potongan"):
            self.assertContains(page, text)
        self.assertNotContains(page, "081200000001")
        text = self.client.get(url + "?format=csv").content.decode("utf-8-sig")
        s1 = next(row for row in csv.DictReader(io.StringIO(text), delimiter=";") if row["No. pesanan"] == "S1")
        self.assertEqual((s1["Belum dikenal"], s1["Tidak dirinci"]), ("1500", "8000"))
        self.assertIn("Denda Keterlambatan: 3000", s1["Rincian potongan"])
