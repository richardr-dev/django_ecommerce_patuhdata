"""Laporan konsolidasi: goodwill, outside owners, profit still in stock, chains of ownership, the cash flow, access."""
from datetime import date
from decimal import Decimal
from io import BytesIO

from django.contrib.auth.models import User
from django.urls import reverse
from openpyxl import load_workbook
from test_group_books import E, GroupBase

from apps.accounting import consolidation, intercompany
from apps.accounting.ledger import post_entry, post_journal
from apps.accounting.models import GroupMember, IntercompanyTransfer
from apps.catalog.models import InventoryLevel, Product, Warehouse
from apps.shops.models import Store, StoreStaff

D = Decimal
START, END = date(2026, 1, 1), date(2026, 11, 30)


class ConsolidationBase(GroupBase):
    def journal(self, store, day, *lines):
        return post_journal(store, date=day, memo="uji", lines=lines)

    def capital(self, store, amount, day=date(2026, 1, 1)):
        self.journal(store, day, ("1100", amount, 0), ("3100", 0, amount))

    def sale(self, store, amount, cost=0, day=date(2026, 6, 1)):
        self.journal(store, day, ("1100", amount, 0), ("4100", 0, amount))
        if cost:
            self.journal(store, day, ("5100", cost, 0), ("1400", 0, cost))

    def report(self, start=START, end=END, stores=None):
        r = consolidation.build(stores or list(self.org.stores.all()), start, end)
        self.assertTrue(r["ok"], (r["position"]["difference"], [j for j in r["journals"] if not j["balanced"]]))
        self.assertEqual(r["position"]["difference"], 0)
        self.assertEqual(r["income"]["difference"], 0)
        self.assertEqual(r["cash"]["difference"], 0)
        return r

    @staticmethod
    def rows(r):
        """Every row of the balance sheet by name."""
        return {row["name"]: row["amount"] for part in r["position"]["sections"].values() for row in part}

    @staticmethod
    def net(r):
        return r["income"]["totals"]["net"]["amount"]


class WorkedExampleTests(ConsolidationBase):
    """Induk buys 80% of Anak for 100.000.000 while Anak's net assets are 100.000.000."""

    def setUp(self):
        super().setUp()
        self.capital(self.induk, 300_000_000)
        self.capital(self.anak, 100_000_000)
        self.journal(self.induk, date(2026, 1, 31), ("1650", 100_000_000, 0), ("1100", 0, 100_000_000))
        self.own(80, date(2026, 1, 31), cost=100_000_000)

    def test_goodwill_and_the_outside_owners(self):
        self.sale(self.anak, 10_000_000)
        r = self.report()
        rows = self.rows(r)
        self.assertEqual(rows["Goodwill"], 20_000_000)                       # 100 − 80% x 100
        self.assertEqual(rows["Kepentingan nonpengendali"], 22_000_000)      # 20% x 110
        self.assertNotIn("Investasi pada entitas anak", rows)
        self.assertEqual(rows["Modal pemilik"], 300_000_000)                 # Anak's own capital is eliminated
        self.assertEqual(rows["Kas & bank"], 310_000_000)
        self.assertEqual((self.net(r), r["income"]["minority"], r["income"]["attributed"]),
            (10_000_000, 2_000_000, 8_000_000))
        self.assertEqual(r["position"]["totals"]["assets"]["amount"], 330_000_000)
        self.assertEqual(r["warnings"], [])

    def test_common_control_and_a_bargain_go_through_equity(self):
        GroupMember.objects.update(difference="equity")
        rows = self.rows(self.report())
        self.assertNotIn("Goodwill", rows)
        self.assertEqual(rows["Selisih nilai transaksi dengan entitas anak"], -20_000_000)
        GroupMember.objects.update(difference="goodwill", equity_at_since=150_000_000)        # typed: worth more
        rows = self.rows(self.report())
        self.assertNotIn("Goodwill", rows)
        self.assertEqual(rows["Selisih nilai transaksi dengan entitas anak"], 20_000_000)

    def test_profit_before_the_purchase_is_not_the_groups(self):
        self.sale(self.anak, 7_000_000, day=date(2026, 1, 20))               # part of what was bought: E0 = 107
        self.sale(self.anak, 10_000_000)
        r = self.report()
        self.assertEqual(self.net(r), 10_000_000)
        self.assertEqual(self.rows(r)["Goodwill"], D("14400000.00"))         # 100 − 80% x 107
        self.assertEqual([x["amount"] for s in r["cash"]["sections"] for x in s["rows"]
            if x["name"].startswith("Kas entitas anak")], [107_000_000])
        before = self.report(end=date(2026, 1, 30))
        self.assertEqual(before["position"]["totals"]["assets"]["amount"], 300_000_000)       # Anak not in it yet

    def test_loan_service_dividend_and_capital_cancel_out(self):
        self.sale(self.anak, 10_000_000)
        day = date(2026, 7, 1)
        plain = self.report()
        self.entry(E.LOAN, 5_000_000, day=day)
        self.entry(E.SERVICE, 1_000_000, day=day, from_code="", to_code="6300")
        self.entry(E.COST, 500_000, day=day, from_code="6300", to_code="6300")
        self.entry(E.REPAY, 2_000_000, day=day, frm=self.anak, to=self.induk)
        self.entry(E.DIVIDEND, 800_000, day=day, frm=self.anak, to=self.induk)
        r = self.report()
        self.assertEqual(self.net(r), self.net(plain))
        self.assertEqual(r["position"]["totals"]["assets"], plain["position"]["totals"]["assets"])
        self.assertEqual(r["income"]["sections"]["other_income"], [])
        self.assertEqual(r["warnings"], [])
        # Anak earns 1.500.000 less (service, rent): 20% of 8.500.000. Its equity also paid a dividend of 800.000.
        self.assertEqual(r["income"]["minority"], 1_700_000)
        self.assertEqual(self.rows(r)["Kepentingan nonpengendali"], D("21540000.00"))      # 20% x 107.700.000
        self.assertEqual(r["cash"]["net"], plain["cash"]["net"])
        self.assertFalse([x for s in r["cash"]["sections"] for x in s["rows"] if "Dividen" in x["name"]])
        self.entry(E.CAPITAL, 10_000_000, day=day)          # the outside owners gain 20% of it, the owners give it
        rows = self.rows(self.report())
        self.assertEqual(rows["Goodwill"], 20_000_000)
        self.assertEqual(rows["Kepentingan nonpengendali"], D("23540000.00"))

    def test_what_only_one_book_knows_is_named(self):
        self.journal(self.induk, date(2026, 3, 1), ("1260", 3_000_000, 0), ("1100", 0, 3_000_000))
        self.journal(self.induk, date(2026, 3, 1), ("1650", 1_000_000, 0), ("1100", 0, 1_000_000))
        self.journal(self.induk, date(2026, 3, 1), ("1100", 400_000, 0), ("4150", 0, 400_000))
        r = self.report()
        self.assertEqual(self.rows(r)["Piutang antar perusahaan"], 3_000_000)
        text = " ".join(r["warnings"])
        for words in ("3.000.000", "1.000.000", "400.000"):
            self.assertIn(words, text)


class StockProfitTests(ConsolidationBase):
    def setUp(self):
        super().setUp()
        self.items = {}
        for store, held in ((self.induk, 100), (self.anak, 0)):
            warehouse = Warehouse.objects.create(store=store, code="G", name="Gudang")
            product = Product.objects.create(store=store, sku="KBL", name="Kabel", slug=f"kabel-{store.pk}",
                price=200_000, cost_price=60_000 if held else 0)
            InventoryLevel.objects.create(warehouse=warehouse, product=product, on_hand=held)
            self.items[store.pk] = product
        self.journal(self.induk, date(2026, 1, 1), ("1400", 6_000_000, 0), ("3100", 0, 6_000_000))

    def transfer(self, frm, to, qty, price):
        return intercompany.create_transfer(frm, to, transfer_date=self.today, lines=[{"sku": "KBL", "qty": D(qty),
            "unit_price": D(price)}], actor=self.owner)

    def sell(self, store, qty, price=150_000):
        from apps.tax.sales import create_sales_invoice
        create_sales_invoice(store, lines=[{"product": self.items[store.pk], "qty": qty, "unit_price": D(price)}],
            buyer_name="Budi", issued_on=self.today, on_credit=True)

    def year(self):
        return self.report(start=date(self.today.year, 1, 1), end=self.today)

    def test_profit_still_in_stock_worked_example(self):
        self.transfer(self.induk, self.anak, 100, 100_000)                   # cost 6 juta, sold inside for 10 juta
        r = self.year()
        self.assertEqual(self.net(r), 0)                                     # nothing left the group
        self.assertEqual(self.rows(r)["Persediaan barang"], 6_000_000)
        self.sell(self.anak, 50)
        r = self.year()
        sums = r["income"]["totals"]
        self.assertEqual((sums["revenue"]["amount"], sums["cogs"]["amount"]), (7_500_000, 3_000_000))
        self.assertEqual(self.rows(r)["Persediaan barang"], 3_000_000)       # 50 at the group's own cost
        self.assertEqual(consolidation.Group(list(self.org.stores.all())).unrealised(self.today),
            {self.induk.pk: D(2_000_000)})

    def test_a_selling_subsidiary_shares_it_with_its_outside_owners(self):
        self.transfer(self.induk, self.anak, 50, 60_000)                     # at cost: no profit inside
        self.own(80, date(2026, 1, 1), equity_at_since=0)
        self.transfer(self.anak, self.induk, 50, 100_000)                    # Anak earns 2 juta, all still in stock
        r = self.year()
        self.assertEqual((self.net(r), r["income"]["minority"]), (0, 0))
        self.assertEqual(self.rows(r)["Persediaan barang"], 6_000_000)

    def test_a_backdated_transfer_counts_from_its_own_date(self):
        transfer = self.transfer(self.induk, self.anak, 10, 100_000)
        IntercompanyTransfer.objects.filter(pk=transfer.pk).update(transfer_date=date(2026, 5, 5))
        group = consolidation.Group(list(self.org.stores.all()))
        self.assertEqual(group.unrealised(date(2026, 5, 5)), {self.induk.pk: D(400_000)})
        self.assertEqual(group.unrealised(date(2026, 5, 4)), {})


class StructureTests(ConsolidationBase):
    def test_sister_companies_need_no_setup(self):
        self.capital(self.induk, 5_000_000)
        self.capital(self.anak, 3_000_000)
        self.sale(self.anak, 1_000_000)
        r = self.report()
        self.assertTrue(r["combined"])
        self.assertEqual(self.rows(r)["Modal pemilik"], 8_000_000)
        self.assertEqual(r["position"]["totals"]["equity"]["amount"], 9_000_000)
        GroupMember.objects.create(store=self.anak, percent=75)              # an outside owner holds 25% of the sister
        r = self.report()
        self.assertEqual((r["income"]["minority"], self.rows(r)["Kepentingan nonpengendali"]), (250_000, 1_000_000))
        self.assertEqual(self.rows(r)["Modal pemilik"], 7_250_000)

    def test_a_chain_of_three_never_counts_a_share_twice(self):
        cucu = Store.objects.create(owner=self.owner, organization=self.org, name="PT Cucu", slug="cucu")
        self.capital(self.induk, 200_000_000)
        self.capital(self.anak, 100_000_000)
        self.capital(cucu, 50_000_000)
        self.journal(self.induk, date(2026, 1, 1), ("1650", 80_000_000, 0), ("1100", 0, 80_000_000))
        self.journal(self.anak, date(2026, 1, 1), ("1650", 30_000_000, 0), ("1100", 0, 30_000_000))
        self.own(80, date(2026, 1, 1), cost=80_000_000)
        GroupMember.objects.create(store=cucu, parent=self.anak, percent=60, since=date(2026, 1, 1), cost=30_000_000)
        self.sale(cucu, 10_000_000)
        r = self.report()
        # Cucu earns 10: 4 to its outside owners, 6 to Anak, of which 20% (1,2) to Anak's outside owners.
        self.assertEqual((r["income"]["minority"], r["income"]["attributed"]), (5_200_000, 4_800_000))
        self.assertEqual(self.rows(r)["Kepentingan nonpengendali"], 24_000_000 + 21_200_000)
        self.assertNotIn("Goodwill", self.rows(r))

    def test_a_closed_year_moves_nothing(self):
        self.sale(self.anak, 4_000_000, day=date(2025, 6, 1))
        self.sale(self.anak, 1_000_000)
        before = self.report()
        post_entry(self.anak, date=date(2025, 12, 31), memo="tutup", source=("year_close", 2025),
            amounts={"4100": 4_000_000, "3300": -4_000_000})
        after = self.report()
        for r in (before, after):
            self.assertEqual(self.rows(r)["Laba ditahan (tahun-tahun sebelumnya)"], 4_000_000)
            self.assertEqual(self.net(r), 1_000_000)

    def test_ownership_must_be_a_tree(self):
        stores = list(self.org.stores.all())
        self.own(80)
        loop = GroupMember(store=self.induk, parent=self.anak, percent=D(50), since=START)
        with self.assertRaisesMessage(consolidation.ConsolidationError, "melingkar"):
            consolidation.check_ownership(stores, loop)
        for change in ({"percent": D(0)}, {"percent": D(101)}, {"since": None}):
            with self.assertRaises(consolidation.ConsolidationError):
                consolidation.check_ownership(stores, GroupMember(**{"store": self.anak, "parent": self.induk,
                    "percent": D(80), "since": START, **change}))

    def test_other_currencies_are_refused(self):
        Store.objects.filter(pk=self.anak.pk).update(currency="USD")
        with self.assertRaises(consolidation.ConsolidationError):
            consolidation.build(list(self.org.stores.all()), START, END)


class PageTests(ConsolidationBase):
    def setUp(self):
        super().setUp()
        self.capital(self.induk, 5_000_000)
        self.sale(self.anak, 1_000_000)
        self.client.force_login(self.owner)
        self.url = reverse("merchant-consolidation") + f"?store={self.induk.pk}&start=2026-01-01&end=2026-11-30"

    def test_every_tab_and_the_workbook(self):
        for tab in ("laba-rugi", "neraca", "arus-kas", "eliminasi", "lembar-kerja"):
            page = self.client.get(self.url + f"&lihat={tab}")
            self.assertEqual(page.status_code, 200, tab)
        self.assertContains(self.client.get(self.url), "LABA (RUGI) BERSIH")
        file = self.client.get(self.url + "&format=xlsx")
        book = load_workbook(BytesIO(file.content))
        self.assertEqual(book.sheetnames, ["Laba rugi", "Neraca", "Arus kas", "Eliminasi", "Lembar kerja"])

    def test_needs_the_books_of_every_company(self):
        half = User.objects.create_user("separuh")
        StoreStaff.objects.create(store=self.induk, user=half, role="finance")
        self.client.force_login(half)
        page = self.client.get(self.url)
        self.assertContains(page, "PT Anak")
        self.assertNotIn("r", page.context)
        self.assertNotIn("Content-Disposition", self.client.get(self.url + "&format=xlsx"))
        StoreStaff.objects.create(store=self.anak, user=half, role="accountant")            # the auditor reads
        self.assertIn("r", self.client.get(self.url).context)

    def test_the_structure_page_saves_and_refuses(self):
        url = reverse("merchant-group-structure") + f"?store={self.induk.pk}"
        self.assertContains(self.client.get(url), "PT Anak")
        form = {"company": self.anak.pk, "parent": self.induk.pk, "percent": "80,5", "since": "2026-01-31",
            "cost": "100.000.000", "equity_at_since": "", "difference": "goodwill"}
        self.client.post(url, form)
        row = GroupMember.objects.get()
        self.assertEqual((row.percent, row.cost, row.equity_at_since), (D("80.5"), D(100_000_000), None))
        self.client.post(url, {**form, "percent": "180"})
        row.refresh_from_db()
        self.assertEqual(row.percent, D("80.5"))
        StoreStaff.objects.create(store=self.induk, user=(finance := User.objects.create_user("fin")), role="finance")
        self.client.force_login(finance)
        self.assertEqual(self.client.post(url, form).status_code, 404)

    def test_a_company_alone_is_told_so(self):
        alone = Store.objects.create(owner=self.owner, name="Sendiri", slug="sendiri")
        for name in ("merchant-consolidation", "merchant-group-structure", "merchant-ic-entries", "merchant-group-accounts"):
            self.assertContains(self.client.get(reverse(name) + f"?store={alone.pk}"), "satu grup", msg_prefix=name)
