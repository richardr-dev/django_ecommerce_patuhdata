"""File impor: the uploaded marketplace file is kept, and every order points to its file and row (made-up data).

Worked example: an order file with SP1 on rows 2 and 3 and SP2 on row 4."""
import hashlib
import tempfile
import time
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.urls import reverse
from test_marketplace_import_fixes import SHOPEE, Base, _shopee, _xlsx
from test_marketplace_income import _xlsx as _income_xlsx

from apps.channels import import_files
from apps.channels.models import ChannelOrder, ChannelOrderIncome, ImportedFile, SalesChannel
from apps.channels.parsers import parse_order_file
from apps.shops.models import AuditLog, Store, StoreStaff


class ImportFileTests(Base):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        media = override_settings(MEDIA_ROOT=folder.name)
        media.enable()
        self.addCleanup(media.disable)
        self.client = self.login(self.owner)
        self.content = _xlsx(SHOPEE, [_shopee("SP1", "KOPI-01", listed=100000, after=100000),
            _shopee("SP1", "KOPI-01", listed=100000, after=100000), _shopee("SP2", "KOPI-01", listed=100000,
                after=100000)]).read()

    def login(self, user):
        client = Client()
        client.force_login(user)
        return client

    def upload(self, content=None, name="pesanan.xlsx"):
        return self.client.post(reverse("merchant-import") + "?platform=shopee", {"platform": "shopee",
            "states": ["completed"], "file": SimpleUploadedFile(name, content or self.content)})

    def income(self):
        return self.client.post(reverse("merchant-income-import"), {"channel": self.channel.pk,
            "file": SimpleUploadedFile("penghasilan.xlsx", _income_xlsx([["SP1", "2026-11-25", 190000, -10000, 0, 0, 0, 0,
                200000]]).read())})

    def test_the_file_is_kept_and_each_order_names_its_rows(self):
        self.upload()
        kept = ImportedFile.objects.get()
        self.assertEqual((kept.kind, kept.row_count, kept.order_count, str(kept.first_date)), ("orders", 3, 2, "2026-11-20"))
        self.assertEqual(kept.sha256, hashlib.sha256(self.content).hexdigest())
        self.assertEqual(kept.file.open("rb").read(), self.content)
        self.assertEqual(list(kept.rows.values_list("number", "reference")), [(2, "SP1"), (3, "SP1"), (4, "SP2")])
        self.assertTrue(kept.file.name.startswith(f"imports/{self.store.pk}/"))

    def test_the_same_file_again_adds_nothing(self):
        self.upload()
        self.upload(name="pesanan (1).xlsx")
        kept = ImportedFile.objects.get()
        self.assertEqual((kept.uploads, kept.rows.count(), ChannelOrder.objects.count(), self.stock()), (2, 3, 2, 47))

    def test_the_per_order_page_links_the_order_and_the_income_row(self):
        self.upload()
        self.income()
        self.assertEqual(ChannelOrderIncome.objects.count(), 1)
        income = ImportedFile.objects.get(kind="income")
        self.assertEqual([(r.sheet, r.number, r.reference) for r in income.rows.all()], [("Sheet", 3, "SP1")])
        page = self.client.get(reverse("merchant-order-recon", args=[self.channel.pk]) + "?month=2026-11")
        self.assertContains(page, "File pesanan · baris 2, 3")
        self.assertContains(page, "File penghasilan · baris 3")

    def test_a_refused_file_is_not_kept(self):
        self.upload(b"bukan excel")
        self.assertFalse(ImportedFile.objects.exists())

    def test_download_and_removal_are_logged_and_the_rows_stay(self):
        self.upload()
        kept = ImportedFile.objects.get()
        page, download = reverse("merchant-import-file", args=[kept.pk]), reverse("merchant-import-file-download", args=[kept.pk])
        self.assertEqual(b"".join(self.client.get(download).streaming_content), self.content)
        self.assertContains(self.client.get(reverse("merchant-import-files") + "?q=SP2"), "pesanan.xlsx")
        self.client.post(page, {"action": "remove"})
        kept.refresh_from_db()
        self.assertEqual((bool(kept.file), kept.rows.count()), (False, 3))
        self.assertEqual(self.client.get(download).status_code, 404)
        self.assertContains(self.client.get(page), "Isi file dihapus")
        self.assertEqual(set(AuditLog.objects.filter(action__startswith="import_file.").values_list("action", flat=True)),
            {"import_file.downloaded", "import_file.removed"})

    def test_another_company_and_the_wrong_role_get_nothing(self):
        self.upload()
        kept = ImportedFile.objects.get()
        links = [reverse(name, args=[kept.pk]) for name in ("merchant-import-file", "merchant-import-file-download")]
        other = User.objects.create_user("lain")
        Store.objects.create(owner=other, name="Lain", slug="lain-file")
        staff = {}
        for role in ("finance", "ops", "viewer"):
            staff[role] = User.objects.create_user(f"file-{role}")
            StoreStaff.objects.create(store=self.store, user=staff[role], role=role)
        for link in links:
            self.assertEqual(self.login(other).get(link).status_code, 404)
            self.assertEqual(self.login(staff["ops"]).get(link).status_code, 200)
            for role in ("finance", "viewer"):       # finance imports income reports, not order files
                self.assertIn(self.login(staff[role]).get(link).status_code, (403, 404))

    def test_a_storage_failure_never_stops_the_import(self):
        with mock.patch("apps.channels.models.ImportedFile.file.field.storage.save", side_effect=OSError("S3")), \
                self.assertLogs("apps.channels.import_files", "ERROR"):
            self.upload()
        self.assertEqual((ChannelOrder.objects.count(), bool(ImportedFile.objects.get().file)), (2, False))
        self.upload()       # the same file again stores what was missing
        self.assertTrue(ImportedFile.objects.get().file)

    def test_one_file_for_two_shops_is_kept_for_each(self):
        second = SalesChannel.objects.create(store=self.store, platform="shopee", name="Kedua")
        for channel in (self.channel, second):
            upload = SimpleUploadedFile("a.xlsx", self.content)
            orders, _skipped = parse_order_file("shopee", upload)
            import_files.keep_orders(channel, upload, orders)
        self.assertEqual(ImportedFile.objects.count(), 2)
        self.assertEqual(set(import_files.sources(second, ["SP1"])), {"SP1"})

    def test_fifty_thousand_rows_are_kept_in_time(self):
        head = "No. Pesanan;Status Pesanan;Nama Produk;Nomor Referensi SKU;Harga Awal;Harga Setelah Diskon;Jumlah\n"
        upload = SimpleUploadedFile("besar.csv", (head + "".join(f"B{n};Selesai;Kopi;KOPI-01;100000;100000;1\n"
            for n in range(50_000))).encode())
        started = time.monotonic()
        orders, _skipped = parse_order_file("shopee", upload)
        kept = import_files.keep_orders(self.channel, upload, orders)
        self.assertEqual((kept.rows.count(), kept.rows.last().number), (50_000, 50_001))
        self.assertLess(time.monotonic() - started, 40)      # a request may take 60 seconds
