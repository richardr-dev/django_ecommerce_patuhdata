"""The filter and pager of the document lists (apps/shops/listing.py), and every list page against odd parameters."""
import datetime

from django.urls import NoReverseMatch, get_resolver, reverse

from apps.accounting.models import Supplier
from apps.accounting.payables import create_bill
from apps.channels.invoice_filters import PRESETS, date_range
from tests.test_ui_platform import Base

LISTS = ("merchant-bills", "merchant-credit-notes", "merchant-quotes", "merchant-receipts", "merchant-sales-orders",
    "merchant-deliveries", "merchant-purchase-orders", "merchant-goods-receipts", "merchant-debit-notes",
    "merchant-stock-adjustments", "merchant-stock-counts", "merchant-landed-costs", "merchant-supplier-advances",
    "settlement-list")


class PeriodTests(Base):
    def test_last_year_can_be_picked_on_new_years_day(self):
        self.assertIn(("lastyear", "Tahun lalu"), PRESETS)
        start, end, label = date_range({"range": "lastyear"}, datetime.date(2027, 1, 1))
        self.assertEqual((start, end, label), (datetime.date(2026, 1, 1), datetime.date(2026, 12, 31), "Tahun 2026"))

    def test_dates_typed_the_wrong_way_round_give_the_same_days(self):
        start, end, _label = date_range({"date_from": "2026-12-31", "date_to": "2026-12-01"}, datetime.date(2027, 1, 1))
        self.assertEqual((start, end), (datetime.date(2026, 12, 1), datetime.date(2026, 12, 31)))

    def test_a_year_still_being_typed_is_no_date(self):
        self.assertEqual(date_range({"date_from": "0002-01-01"}, datetime.date(2027, 1, 1)), (None, None, ""))


class DocumentListTests(Base):
    def test_every_document_list_has_the_same_filter(self):
        for name in LISTS:
            page = self.client.get(reverse(name))
            for box in ('name="q"', 'name="range"', 'name="date_from"', 'name="date_to"', 'id="list"', "Tahun lalu"):
                self.assertContains(page, box, msg_prefix=name)

    def test_nothing_is_cut_and_the_next_page_keeps_the_filter(self):
        supplier = Supplier.objects.create(store=self.store, name="PT Panjang")
        for n in range(53):
            create_bill(self.store, supplier=supplier, bill_date=self.today, number=f"P-{n:03d}",
                lines=[{"description": "Jasa", "qty": 1, "unit_price": 1000}])
        first = self.client.get(reverse("merchant-bills") + "?q=Panjang&range=today")
        self.assertContains(first, "53 tagihan sesuai filter")
        self.assertContains(first, "?q=Panjang&amp;range=today&amp;page=2")
        self.assertEqual(len(self.client.get(reverse("merchant-bills") + "?q=Panjang&page=2").context["page"].object_list), 3)

    def test_the_period_narrows_the_list(self):
        supplier = Supplier.objects.create(store=self.store, name="PT Tahun")
        old = datetime.date(self.today.year - 1, 6, 15)
        create_bill(self.store, supplier=supplier, bill_date=old, number="LAMA-1",
            lines=[{"description": "Jasa", "qty": 1, "unit_price": 1000}])
        create_bill(self.store, supplier=supplier, bill_date=self.today, number="BARU-1",
            lines=[{"description": "Jasa", "qty": 1, "unit_price": 1000}])
        page = self.client.get(reverse("merchant-bills") + "?range=lastyear")
        self.assertContains(page, "LAMA-1")
        self.assertNotContains(page, "BARU-1")


class OddParameterTests(Base):
    def test_no_page_breaks_on_a_mistyped_filter(self):
        """Bookmarks, hand-typed addresses and pasted text: a page may show nothing, never an error."""
        odd = {"q": "a\x00b'%_", "page": "zz", "range": "x", "date_from": "2026-13-45", "date_to": "0", "start": "31/31/2026",
            "end": "x", "month": "2026-99", "bulan": "9999-99", "year": "0", "tahun": "x", "as_of": "x", "tanggal": "x",
            "status": "x", "channel": "x", "partner": "x", "mitra": "x", "gudang": "x", "outlet": "9" * 30, "supplier": "x",
            "period": "x", "tab": "x", "show": "x", "toko": "x", "sku": "\x00", "min_total": "x", "from": "x", "to": "x",
            "center": "x", "customer": "x", "days": "x", "jenis": "x", "sort": "x", "kategori": "x", "q2": "x"}
        big = odd | {"q": "x" * 3000, "page": "-1", "month": "0000-00", "year": "99999999999", "date_from": "0001-01-01",
            "start": "0001-01-01", "end": "9999-12-31", "date_to": "9999-12-31", "supplier": "9" * 30, "partner": "9" * 30,
            "gudang": "9" * 30, "toko": "9" * 30, "days": "9" * 12, "customer": "9" * 30, "mitra": "9" * 30, "center": "9" * 30}
        self.client.raise_request_exception = False
        broken = []
        for name in sorted(key for key in get_resolver().reverse_dict if isinstance(key, str)
                and key.startswith(("merchant-", "settlement-"))):
            try:
                url = reverse(name)
            except NoReverseMatch:
                continue
            for label, params in (("odd", odd), ("big", big)):
                if self.client.get(url, params).status_code == 500:      # 503 = "not connected" from a lookup
                    broken.append(f"{name} ({label})")
        self.assertEqual(broken, [])
