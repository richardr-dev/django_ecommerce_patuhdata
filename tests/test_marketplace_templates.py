"""The guide on Impor & rekonsiliasi: a template for each report of each marketplace, and each one really imports."""
import io
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from openpyxl import load_workbook
from test_import_templates import as_upload
from test_marketplace_recon import Base

from apps.channels import file_drop, import_hub, wallet
from apps.channels.parsers._sheet import rows_of
from apps.channels.parsers.income import parse_income

D = Decimal


class MarketplaceTemplateTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def template(self, key, market="shopee"):
        response = self.client.get(reverse("merchant-import-template", args=[key]), {"untuk": market})
        self.assertEqual(response.status_code, 200)
        return response, load_workbook(io.BytesIO(response.content))

    def test_the_income_template_reads_as_an_income_report(self):
        _response, book = self.template("marketplace_income")
        upload = as_upload(book)
        self.assertEqual(file_drop.recognise(upload), ("income", ""))
        upload.seek(0)
        first, second = parse_income(upload, upload.name)
        self.assertEqual((first.order_id, first.net, str(first.released_on)), ("2610CONTOH1", D(178500), "2026-12-15"))
        self.assertEqual(first.fees, {"commission": D(12000), "service_fee": D(6000), "admin_fee": D(1250),
            "shipping_fee": D(1250), "pph22": D(1000)})
        self.assertEqual(second.net, D(69000))

    def test_every_income_column_goes_to_its_own_fee(self):
        _response, book = self.template("marketplace_income")
        book.worksheets[0].append([])
        for column, value in enumerate(["X1", "15/12/2026", 1000, 1, 2, 3, 4, 5, 6, 7, 8], start=1):
            book.worksheets[0].cell(2, column, value)
        out = io.BytesIO()
        book.save(out)
        (row,) = parse_income(SimpleUploadedFile("t.xlsx", out.getvalue()), "t.xlsx")
        self.assertEqual(row.fees, {"commission": D(1), "service_fee": D(2), "admin_fee": D(3), "voucher": D(4),
            "shipping_fee": D(5), "affiliate": D(6), "ads": D(7), "pph22": D(8)})

    def test_the_wallet_template_reads_as_a_balance_history(self):
        _response, book = self.template("marketplace_wallet")
        upload = as_upload(book)
        self.assertEqual(file_drop.recognise(upload), ("wallet", ""))
        upload.seek(0)
        rows = wallet.parse(rows_of(upload))
        self.assertEqual([(row.amount, wallet.classify(row.text, row.amount, row.order_id)) for row in rows],
            [(D(-500000), "withdrawal"), (D(-100000), "ads"), (D(75000), "credit")])

    def test_a_typed_date_nobody_can_read_is_named_not_dropped(self):
        rows = [["Tanggal", "Jenis transaksi", "Uang masuk", "Uang keluar"], ["31/12/26x", "Penarikan dana", "", "5000"]]
        with self.assertRaisesMessage(wallet.WalletError, "Baris 2"):
            wallet.parse(rows)

    def test_each_file_is_named_after_its_marketplace(self):
        response, _book = self.template("marketplace_income", "tokopedia")
        self.assertIn("template-penghasilan-marketplace-tiktok-tokopedia.xlsx", response["Content-Disposition"])
        response = self.client.get(reverse("merchant-order-template"), {"untuk": "tokopedia"})
        self.assertIn("template-pesanan-marketplace-tiktok-tokopedia.xlsx", response["Content-Disposition"])
        sample = load_workbook(io.BytesIO(response.content))["Contoh"]
        self.assertEqual({row[1] for row in sample.iter_rows(min_row=2, values_only=True)}, {"TikTok Shop"})
        response = self.client.get(reverse("merchant-order-template"), {"untuk": "lain"})
        self.assertIn("template-pesanan-marketplace.xlsx", response["Content-Disposition"])

    def test_the_guide_offers_every_template_and_opens_the_sellers_own_marketplace(self):
        page = self.client.get(reverse("merchant-marketplace-month"))
        for market in ("shopee", "tokopedia"):
            for url in (reverse("merchant-order-template"), reverse("merchant-import-template", args=["marketplace_income"]),
                    reverse("merchant-import-template", args=["marketplace_wallet"])):
                self.assertContains(page, f'href="{url}?untuk={market}"')
        shopee, tiktok = page.context["markets"][:2]
        self.assertEqual((shopee.get("picked"), tiktok.get("picked")), (True, None))
        self.assertEqual([r["done"] for r in shopee["reports"]], ["2 pesanan masuk", "", ""])
        self.assertContains(page, "1 dari 3 file ")

    def test_the_guide_does_not_change_the_shared_list(self):
        self.client.get(reverse("merchant-marketplace-month"))
        self.assertFalse(any("picked" in m or "reports" in m for m in import_hub.MARKETS))
