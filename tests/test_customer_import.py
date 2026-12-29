import io
import json

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from apps.catalog.models import Product
from apps.shops.models import Customer, Store, StoreStaff

HEAD = "nomor_pelanggan,nama,perusahaan,telepon,email,alamat,npwp,termin_hari,batas_kredit,tag\n"


class CustomerImportTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("imp", password="x")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-imp")
        self.client.force_login(self.owner)

    def post(self, text, name="p.csv", url="merchant-customer-import"):
        page = self.client.post(reverse(url), {"file": SimpleUploadedFile(name, text.encode())}, follow=True)
        shown = (page.context or {}).get("import_rows") if url == "merchant-customer-import" else None
        return self.send("save", shown["rows"], shown["file"]) if shown else page

    def upload(self, text):
        return self.client.post(reverse("merchant-customer-import"),
            {"file": SimpleUploadedFile("p.csv", text.encode())}).context["import_rows"]

    def send(self, action, rows, name="p.csv", client=None, **extra):
        return (client or self.client).post(reverse("merchant-customer-import"), {"action": action, "file_name": name,
            "rows": SimpleUploadedFile("rows.json", json.dumps(rows).encode()), **extra})

    def test_template_downloads_and_page_opens(self):
        self.assertContains(self.client.get(reverse("merchant-customer-import")), "nomor_pelanggan")
        page = self.client.get(reverse("merchant-customer-import-template") + "?format=csv")
        self.assertIn("nomor_pelanggan,nama", page.content.decode())

    def test_import_creates_numbers_and_updates_without_doubling(self):
        self.post(HEAD + "C-1,Budi,,0812-345,b@x.com,Bandung,,30,5.000.000,vip\n,Sari,,,,Jakarta,,,,\n")
        budi = Customer.objects.get(store=self.store, customer_code="C-1")
        self.assertEqual((budi.phone, budi.payment_terms_days, int(budi.credit_limit)), ("0812345", 30, 5000000))
        self.assertEqual(Customer.objects.get(name="Sari").customer_code, "PLG-00001")
        self.post(HEAD + "C-1,Budi Baru,,,,,,,,\n")
        self.assertEqual(Customer.objects.filter(store=self.store).count(), 2)
        budi.refresh_from_db()
        self.assertEqual((budi.name, budi.address), ("Budi Baru", "Bandung"))   # empty cell keeps the address

    def test_a_customer_is_found_by_phone_in_any_spelling_or_by_name_and_address(self):
        """User, 2026-12-17: "name and the address maybe, so yeah please connect them" (customer_match): the same
        list uploaded again is not doubled even without numbers; a phone in another format is the same customer;
        a shared name at another address is another person."""
        rows = HEAD + ",Budi,,0812-1212-3111,,Bandung,,,,\n,H. Aman SP,,,,Jl. Melati 3 Depok,,,,\n"
        self.post(rows)
        self.post(HEAD + ",Budi S.,,+62 812 1212 3111,,,,,,\n,H Aman SP,,,,jl melati 3  depok,,,,\n"
            ",Budi,,,,Surabaya,,,,\n")
        names = sorted(Customer.objects.filter(store=self.store).values_list("name", flat=True))
        self.assertEqual(names, ["Budi", "Budi S.", "H Aman SP"])   # 3, not 5: Budi renamed by his phone, Aman by
        self.assertEqual(Customer.objects.get(name="Budi S.").address, "Bandung")   # name + address; Surabaya is new
        self.assertEqual(Customer.objects.get(name="Budi").address, "Surabaya")

    def test_one_bad_row_saves_nothing(self):
        response = self.post(HEAD + "C-1,Budi,,,,,,,,\nC-2,,,,,,,,,\n")
        self.assertEqual(response.status_code, 400)
        self.assertIn("kolom nama kosong", response.json()["results"][1]["problem"].lower())
        self.assertFalse(Customer.objects.filter(store=self.store).exists())

    def test_xlsx_is_read(self):
        from openpyxl import Workbook
        book = Workbook()
        book.active.append(["nomor_pelanggan", "nama"])
        book.active.append(["X-9", "Dewi"])
        buffer = io.BytesIO()
        book.save(buffer)
        page = self.client.post(reverse("merchant-customer-import"),
            {"file": SimpleUploadedFile("c.xlsx", buffer.getvalue())})
        self.send("save", page.context["import_rows"]["rows"])
        self.assertTrue(Customer.objects.filter(store=self.store, customer_code="X-9").exists())

    def test_product_import_stock_is_optional(self):
        self.post("name,sku,price\nKemeja,KMJ,99000.0\n", url="merchant-product-import")
        self.assertEqual(int(Product.objects.get(store=self.store, sku="KMJ").price), 99000)

    def test_the_check_shows_every_row_and_saves_nothing(self):
        Customer.objects.create(store=self.store, name="Budi", phone="081212123111", address="Bandung")
        shown = self.upload(HEAD + ",Budi S,,+62 812 1212 3111,,Cimahi,,,,\n\n,Sari,CV Sari,,s@x.com,Solo,,14,2.500.000,vip\n"
            ",Ani,,,bukan email,,,,,\n")
        old, new, bad = shown["results"]
        self.assertEqual((old["status"], old["before"]), ("ubah", {"nama": "Budi", "alamat": "Bandung"}))
        self.assertEqual((new["status"], new["code"]), ("baru", "PLG-00001"))
        self.assertEqual(bad["status"], "salah")
        self.assertEqual([r["baris"] for r in shown["rows"]], [2, 4, 5])      # the file's own lines, blank one counted
        self.assertEqual((shown["rows"][1]["batas_kredit"], shown["rows"][1]["perusahaan"]), ("2.500.000", "CV Sari"))
        self.assertEqual(Customer.objects.get(store=self.store).name, "Budi")

    def test_a_corrected_row_is_checked_again_and_saved_with_its_source(self):
        shown = self.upload(HEAD + ",Ani,,,bukan email,,,,,\n")
        rows = shown["rows"]
        self.assertEqual(self.send("save", rows).status_code, 400)
        rows[0]["email"] = "ani@x.com"
        self.assertEqual(self.send("check", rows).json()["results"][0]["status"], "baru")
        self.assertFalse(Customer.objects.filter(store=self.store).exists())
        self.assertIn("url", self.send("save", rows, "daftar.csv", idem="k1").json())
        self.assertIn("url", self.send("save", rows, "daftar.csv", idem="k1").json())    # pressed twice: once
        ani = Customer.objects.get(store=self.store)
        self.assertEqual((ani.email, ani.source, ani.source_note), ("ani@x.com", "import", "daftar.csv"))

    def test_a_number_given_out_never_takes_one_used_later_in_the_file(self):
        self.post(HEAD + ",Ani,,,,,,,,\nPLG-00001,Budi,,,,,,,,\n")
        self.assertEqual(dict(Customer.objects.values_list("name", "customer_code")),
            {"Ani": "PLG-00002", "Budi": "PLG-00001"})

    def test_a_new_phone_is_saved_unless_someone_else_has_it(self):
        Customer.objects.create(store=self.store, name="Budi", phone="0811111111", customer_code="C-1")
        Customer.objects.create(store=self.store, name="Sari", phone="0822222222", customer_code="C-2")
        taken = self.upload(HEAD + "C-1,Budi,,0822222222,,,,,,\n")["results"][0]
        self.assertIn("sudah dipakai Sari", taken["notes"][0])
        self.post(HEAD + "C-1,Budi,,0833333333,,,,,,\n")
        self.assertEqual(Customer.objects.get(customer_code="C-1").phone, "0833333333")

    def test_a_short_number_already_on_file_is_that_customer(self):
        Customer.objects.create(store=self.store, name="Toko", phone="021555")
        self.post(HEAD + ",Toko Maju,,021-555,,,,,,\n")
        self.assertEqual(Customer.objects.get(store=self.store).name, "Toko Maju")

    def test_the_credit_limit_of_an_existing_customer_needs_the_permission(self):
        Customer.objects.create(store=self.store, name="Budi", customer_code="C-1", credit_limit=1000)
        cs = User.objects.create_user("cs", password="x")
        StoreStaff.objects.create(store=self.store, user=cs, role="customer_service")
        other = Client()
        other.force_login(cs)
        rows = self.upload(HEAD + "C-1,Budi,,,,,,,9.000.000,\n")["rows"]
        self.assertIn("url", self.send("save", rows, client=other).json())
        self.assertEqual(Customer.objects.get(customer_code="C-1").credit_limit, 1000)

    def test_a_viewer_and_a_broken_list_are_refused(self):
        viewer = User.objects.create_user("lihat", password="x")
        StoreStaff.objects.create(store=self.store, user=viewer, role="viewer")
        other = Client()
        other.force_login(viewer)
        self.assertEqual(self.send("save", [{"baris": 2, "nama": "X"}], client=other).status_code, 404)
        for broken in ([], [{"nama": "X"}], ["x"], {"a": 1}):
            self.assertEqual(self.send("save", broken).status_code, 400)
        self.assertFalse(Customer.objects.exists())
