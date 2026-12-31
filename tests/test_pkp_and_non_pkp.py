"""The same sale for a company that is not a PKP and one that is (2026-12-31, a client whose status is not known yet):
PPN on the invoice, on prices that already include it, in the ledger, and after the status changes."""
from decimal import Decimal

from django.contrib.auth.models import User
from django.db.models import Sum
from django.test import TestCase

from apps.accounting.models import JournalLine
from apps.catalog.models import InventoryLevel, Product, Warehouse
from apps.shops.models import Store
from apps.tax.sales import create_sales_invoice, from_inclusive
from apps.tax.services import ensure_vat_rate, tax_profile

D = Decimal


class PkpAndNonPkpTests(TestCase):
    def setUp(self):
        self.store = Store.objects.create(owner=User.objects.create_user("pkp-owner"), name="Ruuma", slug="ruuma-pkp")
        self.shoe = Product.objects.create(store=self.store, name="Kets", slug="kets", sku="KTS", price=D(300_000),
            cost_price=D(150_000))
        InventoryLevel.objects.create(product=self.shoe, on_hand=50,
            warehouse=Warehouse.objects.create(store=self.store, name="Gudang", code="G1"))

    def pkp(self):
        profile = tax_profile(self.store)
        profile.is_pkp, profile.npwp = True, "0012345678901000"
        profile.save()
        ensure_vat_rate(self.store, True)
        self.store.refresh_from_db()

    def sell(self, price, inclusive=False):
        lines, rounding = [{"product": self.shoe, "description": "Kets", "qty": 1, "unit_price": D(price),
            "discount": D(0)}], D(0)
        if inclusive:       # as the invoice form and the import do
            lines, _discount, rounding = from_inclusive(self.store, lines)
        invoice = create_sales_invoice(self.store, buyer_name="Budi", on_credit=True, lines=lines, rounding=rounding,
            prices_include_tax=inclusive)
        invoice.refresh_from_db()
        return invoice

    def balance(self, code):
        total = JournalLine.objects.filter(entry__store=self.store, account__code=code).aggregate(d=Sum("debit"),
            c=Sum("credit"))
        return (total["d"] or D(0)) - (total["c"] or D(0))

    def test_non_pkp_charges_no_ppn(self):
        invoice = self.sell(300_000)
        self.assertEqual((invoice.tax, invoice.total, invoice.seller_is_pkp), (D(0), D(300_000), False))
        self.assertEqual((self.balance("4100"), self.balance("2100")), (D(-300_000), D(0)))
        # the "termasuk PPN" tick means nothing for a seller who charges none
        self.assertEqual(self.sell(300_000, inclusive=True).total, D(300_000))

    def test_pkp_adds_ppn_on_top(self):
        self.pkp()
        invoice = self.sell(300_000)
        self.assertEqual((invoice.tax, invoice.total, invoice.seller_is_pkp), (D(33_000), D(333_000), True))
        self.assertEqual((self.balance("4100"), self.balance("2100"), self.balance("1250")),
            (D(-300_000), D(-33_000), D(333_000)))

    def test_pkp_with_prices_that_include_ppn(self):
        self.pkp()
        invoice = self.sell(333_000, inclusive=True)
        self.assertEqual((invoice.tax, invoice.total), (D(33_000), D(333_000)))
        self.assertEqual((self.balance("4100"), self.balance("2100")), (D(-300_000), D(-33_000)))

    def test_changing_the_status_leaves_issued_invoices_alone(self):
        before = self.sell(300_000)
        self.pkp()
        after = self.sell(300_000)
        before.refresh_from_db()
        self.assertEqual((before.tax, before.total, before.seller_is_pkp), (D(0), D(300_000), False))
        self.assertEqual((after.tax, after.seller_is_pkp), (D(33_000), True))
        self.assertEqual(self.balance("2100"), D(-33_000))
