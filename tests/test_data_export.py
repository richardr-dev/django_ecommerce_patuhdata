"""Ekspor semua data (2026-12-19): the partner downloads one company's data as a ZIP of CSVs from Konsol partner,
with a reason, logged; only that company's rows, never a secret."""
import csv
import io
import zipfile

from django.contrib.auth.models import User
from django.urls import reverse
from test_sales_docs import Base

from apps.shops import data_export
from apps.shops.models import AuditLog, PlatformLog, Store


class DataExportTests(Base):
    def setUp(self):
        super().setUp()
        self.partner = User.objects.create_superuser("partner@x.id", "partner@x.id", "pw-partner-1")
        self.mine = self.invoice(kabel=2)
        other = Store.objects.create(owner=User.objects.create_user("lain"), name="Toko Lain", slug="toko-lain")
        from apps.shops.models import Customer
        Customer.objects.create(store=other, name="Orang Lain")

    def test_the_partner_downloads_one_company_as_csvs(self):
        self.client.force_login(self.partner)
        url = reverse("platform-company", args=[self.store.pk])
        self.assertContains(self.client.get(url), "Ekspor semua data")
        refused = self.client.post(url, {"section": "export", "reason": "x"}, follow=True)
        self.assertContains(refused, "Tulis alasan ekspor")
        response = self.client.post(url, {"section": "export", "reason": "arsip klien 2026"})
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertIn('filename="data-toko-sales-', response["Content-Disposition"])
        archive = zipfile.ZipFile(io.BytesIO(response.content))
        names = set(archive.namelist())
        self.assertTrue({"README.txt", "invoice.csv", "invoice_baris.csv", "jurnal_baris.csv", "pelanggan.csv",
            "produk.csv"} <= names)
        invoices = list(csv.DictReader(io.StringIO(archive.read("invoice.csv").decode("utf-8-sig"))))
        self.assertEqual([row["number"] for row in invoices], [self.mine.number])
        customers = [row["name"] for row in csv.DictReader(io.StringIO(archive.read("pelanggan.csv")
            .decode("utf-8-sig")))]
        self.assertEqual(customers, ["Budi"])                     # never another company's rows
        for name in names - {"README.txt"}:
            header = archive.read(name).decode("utf-8-sig").splitlines()[0].lower()
            self.assertFalse(any(word in header for word in data_export.SECRET_WORDS), name)
        self.assertIn("invoice.csv: 1", archive.read("README.txt").decode())
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="data.exported").exists())
        self.assertTrue(PlatformLog.objects.filter(action="company.data_exported", store=self.store).exists())

    def test_only_the_partner_may_export(self):
        self.client.force_login(self.owner)
        response = self.client.post(reverse("platform-company", args=[self.store.pk]),
            {"section": "export", "reason": "arsip klien 2026"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(PlatformLog.objects.filter(action="company.data_exported").exists())
