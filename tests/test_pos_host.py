"""The cashier app at its own address (2026-12-18, user: "make the cashier separated to pos.patuhdata.id, later
commerce.patuhdata.id only manage the back office"; apps/pos/hosts.py).

pos.patuhdata.id serves only the cashier app: "/" opens the register picker, the selling screen, shift, receipts,
refund and tukar barang work there, and any back-office address is sent to commerce.patuhdata.id. The back office
sends its selling pages to the cashier host and links there; the shift report and receipts still open on both.
Without POS_HOST nothing changes (every other test)."""
import json

from django.test import override_settings
from django.urls import reverse
from test_pos import PosBase

from apps.pos.hosts import pos_url
from apps.shops.staff_views import sign_in_url
from apps.shops.tenancy import subdomain_slug

POS = "pos.patuhdata.id"
BOOKS = "commerce.patuhdata.id"
HOSTS = {"POS_HOST": POS, "ALLOWED_HOSTS": [POS, BOOKS, "testserver"], "PLATFORM_DOMAIN": BOOKS,
    "PLATFORM_BASE_URL": f"https://{BOOKS}"}


@override_settings(**HOSTS)
class CashierHostTests(PosBase):
    def at_pos(self, method, path, **kwargs):
        return getattr(self.client, method)(path, HTTP_HOST=POS, **kwargs)

    def at_books(self, method, path, **kwargs):
        return getattr(self.client, method)(path, HTTP_HOST=BOOKS, **kwargs)

    def test_the_cashier_host_opens_the_cashier_app_only(self):
        self.assertRedirects(self.at_pos("get", "/"), "/kasir/", fetch_redirect_response=False)
        self.assertRedirects(self.at_pos("get", "/login/"), "/kasir/login/", fetch_redirect_response=False)
        login = self.at_pos("get", "/kasir/login/")
        self.assertEqual(login.status_code, 200)
        self.assertContains(login, f'href="https://{BOOKS}/login/"')             # "Bukan kasir?" goes to the books
        self.client.force_login(self.owner)
        for path in ("/books/", "/books/sales/invoices/", "/books/accounting/"):
            response = self.at_pos("get", path)
            self.assertEqual((response.status_code, response["Location"]), (302, f"https://{BOOKS}{path}"))
        self.assertEqual(self.at_pos("post", "/books/sales/invoices/new/").status_code, 404)

    def test_a_cashier_sells_on_the_cashier_host(self):
        self.client.force_login(self.kasir)
        self.assertContains(self.at_pos("get", "/kasir/"), "Buka shift")
        opened = self.at_pos("post", f"/books/pos/{self.register.pk}/open/",
            data={"opening_float": "500.000", "fund_from": self.main.id})
        self.assertRedirects(opened, f"/books/pos/{self.register.pk}/sell/", fetch_redirect_response=False)
        self.assertEqual(self.at_pos("get", f"/books/pos/{self.register.pk}/sell/").status_code, 200)
        body = {"idem": "h-1", "lines": [{"id": self.kabel.id, "qty": 1}],
            "tenders": [{"method": "cash", "amount": 100_000}]}
        sold = self.at_pos("post", f"/books/pos/{self.register.pk}/sell/", data=json.dumps(body),
            content_type="application/json")
        self.assertEqual(sold.status_code, 200, sold.content[:300])
        receipt = sold.json().get("receipt_url", None)
        if receipt:
            self.assertEqual(self.at_pos("get", receipt).status_code, 200)
        from apps.pos.models import PosSale
        sale = PosSale.objects.get()
        self.assertEqual(self.at_pos("get", reverse("merchant-pos-shift", args=[sale.shift_id])).status_code, 200)
        self.assertEqual(self.at_pos("get", reverse("pos-receipt-public", args=[sale.token])).status_code, 200)
        self.client.force_login(self.owner)                                    # tukar barang: standalone there too
        page = self.at_pos("get", reverse("merchant-pos-exchange", args=[sale.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'id="pd-nav"')
        self.assertContains(page, "Tukar barang struk")

    def test_the_back_office_sends_selling_to_the_cashier_host(self):
        self.client.force_login(self.owner)
        for path in ("/kasir/", "/kasir/login/", f"/books/pos/{self.register.pk}/sell/"):
            response = self.at_books("get", path)
            self.assertEqual((response.status_code, response["Location"]), (302, f"https://{POS}{path}"))
        page = self.at_books("get", "/books/pos/")                              # registers and settings stay
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, f'href="https://{POS}/kasir/"')               # open the shift at the register
        self.assertNotContains(page, f'id="open-{self.register.pk}"')
        self.open()
        self.assertContains(self.at_books("get", "/books/pos/"), f"https://{POS}/books/pos/{self.register.pk}/sell/")

    def test_addresses_certificates_and_invites(self):
        self.assertEqual(sign_in_url("cashier"), f"https://{POS}/kasir/")
        self.assertEqual(sign_in_url("admin"), f"https://{BOOKS}/login/")
        self.assertEqual(pos_url("/kasir/"), f"https://{POS}/kasir/")
        with self.settings(PLATFORM_DOMAIN="patuhdata.id"):
            self.assertIsNone(subdomain_slug(POS))                              # never read as a shop "pos"
        self.assertEqual(self.client.get("/internal/tls-ask/", {"domain": POS}).status_code, 200)
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode
        uid = urlsafe_base64_encode(force_bytes(self.kasir.pk))
        url = reverse("staff-invite-accept", args=[uid, default_token_generator.make_token(self.kasir)])
        done = self.at_books("post", url, data={"new_password1": "Kasir-rahasia-91", "new_password2": "Kasir-rahasia-91"})
        self.assertEqual(done["Location"], f"https://{POS}/kasir/login/")
        self.assertNotIn("_auth_user_id", self.client.session)                  # not signed in on the books


class WithoutACashierHostTests(PosBase):
    def test_nothing_moves(self):
        self.client.force_login(self.kasir)
        self.assertEqual(self.client.get("/kasir/").status_code, 200)
        self.assertEqual(sign_in_url("cashier")[-7:], "/kasir/")
