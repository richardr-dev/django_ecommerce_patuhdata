"""Marketplace orders typed into our own template, through the one upload box (Impor & rekonsiliasi). Made-up data.

Worked example: order SP1 (2 × 100.000, less 10.000 of the seller's discount, plus 12.000 the buyer paid for shipping)
typed for the Shopee shop is a sale of 202.000 owed by the marketplace, its buyer a customer; the income report finds
it by its number and settles it."""
import io
import tempfile
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from openpyxl import Workbook, load_workbook
from test_file_drop import _income
from test_marketplace_import_fixes import Base

from apps.channels import file_drop, order_template
from apps.channels.models import ChannelBuyer, ChannelOrder, ChannelOrderIncome, SalesChannel
from apps.channels.parsers import order_template as reader
from apps.orders.templatetags.merchant_nav import build_nav
from apps.shops.models import Customer

ROW = {"tanggal": "12/11/2026", "marketplace": "Shopee", "no_pesanan": "SP1", "sku": "KOPI-01", "jumlah": 2,
    "harga_satuan": 100000, "nama_pelanggan": "Budi Santoso", "no_hp": "0812-3456-7890", "alamat": "Jl. Merdeka 1",
    "kota": "Bandung", "provinsi": "Jawa Barat"}


def _file(*rows, active="Pesanan"):
    book = Workbook()
    book.active.title = "Contoh"
    book.active.append(reader.COLUMNS)
    book.active.append(["12/11/2026", "Shopee", "", "CONTOH", "KOPI-01", 1, 1])
    sheet = book.create_sheet("Pesanan")
    sheet.append(reader.COLUMNS)
    for row in rows:
        sheet.append([row.get(name, "") for name in reader.COLUMNS])
    book.active = book[active]
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


class OrderTemplateTests(Base):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        media = override_settings(MEDIA_ROOT=folder.name)
        media.enable()
        self.addCleanup(media.disable)
        self.client = Client()
        self.client.force_login(self.owner)

    def drop(self, content):
        return self.client.post(reverse("merchant-file-drop"), {"file": SimpleUploadedFile("t.xlsx", content)})

    def send(self, content):
        return self.client.post(reverse("merchant-order-template"), {"file": SimpleUploadedFile("t.xlsx", content)}, follow=True)

    def test_a_typed_order_is_a_sale_with_its_customer_and_the_income_report_settles_it(self):
        content = _file({**ROW, "diskon_pesanan": 10000, "ongkir_pembeli": 12000}, active="Contoh")
        plan = self.drop(content)
        self.assertContains(plan, "Masukkan 1 pesanan")
        self.assertFalse(ChannelOrder.objects.exists())             # looking writes nothing; Contoh is never read
        self.send(content)
        self.send(content)                                          # the same file again changes nothing
        order = ChannelOrder.objects.get().order
        self.assertEqual((order.channel_order.external_order_id, order.total), ("SP1", Decimal(202000)))
        self.assertEqual(str(order.invoice.issued_on), "2026-11-12")
        self.assertEqual(order.shipping_address, "Jl. Merdeka 1, Bandung, Jawa Barat")
        customer = Customer.objects.get(store=self.store, phone="0812-3456-7890")
        self.assertEqual((customer.name, customer.status, order.customer), ("Budi Santoso", "active", customer))
        self.assertNotIn("0812", ChannelBuyer.objects.get().external_id + customer.customer_code)
        self.client.post(reverse("merchant-income-import"), {"channel": self.channel.pk,
            "file": SimpleUploadedFile("i.xlsx", _income("SP1"))})
        self.assertEqual(ChannelOrderIncome.objects.get().channel_order.order, order)

    def test_a_known_customer_is_found_and_only_empty_boxes_are_filled(self):
        known = Customer.objects.create(store=self.store, name="Pak Budi", phone="+62 812 3456 7890")
        self.send(_file(ROW, {**ROW, "no_pesanan": "SP2", "alamat": "Jl. Lain 9"}))
        known.refresh_from_db()
        self.assertEqual((known.name, known.address), ("Pak Budi", "Jl. Merdeka 1, Bandung, Jawa Barat"))
        self.assertEqual(Customer.objects.filter(store=self.store).count(), 1)
        self.assertEqual(known.orders.count(), 2)

    def test_an_order_without_a_buyer_makes_no_customer(self):
        self.send(_file({**ROW, "nama_pelanggan": "", "no_hp": "", "alamat": "", "kota": "", "provinsi": ""}))
        self.assertEqual(ChannelOrder.objects.count(), 1)
        self.assertFalse(Customer.objects.filter(store=self.store).exists())

    def test_every_wrong_row_is_named_and_nothing_is_booked(self):
        content = _file(ROW, {**ROW, "no_pesanan": "SP2", "jumlah": "1,5"}, {**ROW, "no_pesanan": "SP3", "tanggal": "31/02/2026"},
            {**ROW, "no_pesanan": "SP4", "marketplace": "Bukalapak"}, {**ROW, "no_pesanan": "SP5", "harga_satuan": ""},
            {**ROW, "status": "Batal"})
        plan = self.drop(content)
        for words in ("Baris 3: jumlah harus bilangan bulat", "Baris 4: tanggal", "Baris 5: marketplace", "Baris 6: harga_satuan kosong",
                "Baris 7: status pesanan SP1 berbeda dengan baris 2"):
            self.assertContains(plan, words)
        self.send(content)
        self.assertFalse(ChannelOrder.objects.exists())

    def test_one_file_serves_several_marketplaces_and_asks_which_shop(self):
        rows = [ROW, {**ROW, "marketplace": "TikTok Shop", "no_pesanan": "TT1"}, {**ROW, "no_pesanan": "SP9", "status": "Batal"}]
        self.send(_file(*rows))
        self.assertEqual(set(ChannelOrder.objects.values_list("channel__platform", "external_order_id")),
            {("shopee", "SP1"), ("tokopedia", "TT1"), ("shopee", "SP9")})
        self.assertFalse(ChannelOrder.objects.get(external_order_id="SP9").order.payment_transactions.filter(kind="payment",
            status="paid").exists())
        SalesChannel.objects.create(store=self.store, platform="shopee", name="Toko kedua")
        self.assertContains(self.drop(_file({**ROW, "no_pesanan": "SP5"})), "isi kolom toko, Anda punya 2 toko")
        self.assertContains(self.drop(_file({**ROW, "no_pesanan": "SP5", "toko": "Toko salah"})), "tidak ada di Shopee")
        self.send(_file({**ROW, "no_pesanan": "SP5", "toko": "toko KEDUA"}))
        self.assertEqual(ChannelOrder.objects.get(external_order_id="SP5").channel.name, "Toko kedua")

    def test_the_downloaded_template_reads_back(self):
        content = self.client.get(reverse("merchant-order-template")).content
        self.assertContains(self.drop(content), "Sheet Pesanan masih kosong")
        book = load_workbook(io.BytesIO(content))
        self.assertIn("KOPI-01", [cell.value for cell in book["Daftar SKU"]["A"]])
        for row in book["Contoh"].iter_rows(min_row=2, max_col=len(reader.COLUMNS), values_only=True):
            book["Pesanan"].append(row)         # below 2000 formatted rows: empty lines are passed over
        out = io.BytesIO()
        book.save(out)
        plan = order_template.plan(self.store, SimpleUploadedFile("t.xlsx", out.getvalue()))
        self.assertEqual((plan["orders"], len(plan["groups"])), (2, 2))

    def test_the_sales_template_is_sent_to_its_own_check(self):
        content = b"tanggal,no_pesanan,sku,jumlah,nama_pelanggan,saluran_penjualan\n"
        self.assertEqual(file_drop.recognise(SimpleUploadedFile("x.csv", content)), ("sheet", ""))
        plan = self.client.post(reverse("merchant-file-drop"), {"file": SimpleUploadedFile("x.csv", content)})
        self.assertContains(plan, reverse("merchant-invoice-batch"))


class OneMenuTests(Base):
    def nav(self, name, role="admin", real="owner"):
        sections = build_nav({"request": RequestFactory().get(reverse(name)), "merchant_role": role,
            "merchant_real_role": real, "merchant_store": self.store})
        return [link for s in sections for g in s["groups"] for link in g["links"]]

    def test_import_and_reconciliation_are_one_entry_that_stays_lit(self):
        for name in ("merchant-marketplace-month", "merchant-import", "merchant-income-import", "merchant-marketplace-recon",
                "merchant-order-checks", "merchant-sales-recon"):
            links = self.nav(name)
            self.assertEqual([link["label"] for link in links if link["active"]], ["Impor & rekonsiliasi"], name)
        self.assertEqual({link["label"] for link in links if link.get("tab")}, {"Impor pesanan", "Penghasilan & biaya",
            "Rekonsiliasi marketplace", "Rekonsiliasi penjualan"})

    def test_a_person_without_the_first_page_still_sees_the_ones_they_may_open(self):
        from unittest.mock import patch

        from apps.orders import nav_access
        with patch.dict(nav_access.REFUSED, {"finance": frozenset({"merchant-marketplace-month"})}):
            links = self.nav("merchant-marketplace-recon", "finance", "finance")
        self.assertEqual([(link["label"], link["tab"]) for link in links if link["active"]], [("Rekonsiliasi marketplace", False)])

    def test_the_pages_carry_the_tabs_and_the_month(self):
        self.client = Client()
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-marketplace-recon"), {"month": "2026-11"})
        self.assertContains(page, reverse("merchant-sales-recon") + "?bulan=2026-11")
        self.assertContains(page, reverse("merchant-marketplace-month") + "?month=2026-11")
        for name in ("merchant-marketplace-month", "merchant-order-checks", "merchant-sales-recon", "merchant-import",
                "merchant-income-import"):
            self.assertContains(self.client.get(reverse(name)), 'aria-label="Impor dan rekonsiliasi"')
