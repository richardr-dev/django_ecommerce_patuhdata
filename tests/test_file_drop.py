"""One upload box for every Seller Center file (Bulan marketplace). Made-up data.

Worked example: a new company drops a Shopee order file (SP1 and SP2, 100.000 each): the shop is made and both become
sales. The income report then finds that shop by its order numbers; the balance history makes the shop's wallet."""
import re
import tempfile

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.urls import reverse
from test_marketplace_import_fixes import SHOPEE, Base, _shopee, _xlsx
from test_marketplace_income import _xlsx as _income_xlsx
from test_marketplace_parsers import LAZADA_HEADER, _lz
from test_marketplace_recon import _file as _wallet_file

from apps.channels import file_drop
from apps.channels.models import ChannelOrder, ChannelOrderIncome, SalesChannel
from apps.channels.parsing import ChannelImportError
from apps.shops.models import Store, StoreStaff


def _orders(*numbers):
    return _xlsx(SHOPEE, [_shopee(number, "KOPI-01", listed=100000, after=100000) for number in numbers]).read()


def _income(*numbers):
    return _income_xlsx([[number, "2026-11-25", 90000, -10000, 0, 0, 0, 0, 100000] for number in numbers]).read()


class FileDropTests(Base):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        media = override_settings(MEDIA_ROOT=folder.name)
        media.enable()
        self.addCleanup(media.disable)
        self.client = self.login(self.owner)

    def login(self, user):
        client = Client()
        client.force_login(user)
        return client

    def drop(self, content, name="file.xlsx", client=None, **fields):
        return (client or self.client).post(reverse("merchant-file-drop"),
            {"file": SimpleUploadedFile(name, content), **fields}, headers={"HX-Request": "true"})

    def press(self, response, content, name="file.xlsx"):
        """Press the plan's button: its hidden fields and the file go to the page the button names."""
        html = response.content.decode()
        fields = {}
        for key, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', html):
            fields.setdefault(key, []).append(value)
        url = re.search(r'class="btn-primary" (?:name="\w+" value="\w+" )?formaction="([^"]+)"', html).group(1)
        return self.client.post(url, {**fields, "file": SimpleUploadedFile(name, content)})

    def test_each_file_is_recognised(self):
        lazada = ",".join(LAZADA_HEADER) + "\n" + ",".join(str(c) for c in _lz(1, "LZ9", "KOPI", 50000)) + "\n"
        from django.utils import timezone
        for name, content, wanted in (("a.xlsx", _orders("SP1"), ("orders", "shopee")),
                ("b.xlsx", _income("SP1"), ("income", "")), ("c.csv", lazada.encode(), ("orders", "lazada")),
                ("d.xlsx", _wallet_file(timezone.localdate()).read(), ("wallet", ""))):
            self.assertEqual(file_drop.recognise(SimpleUploadedFile(name, content)), wanted)

    def test_other_files_are_refused_in_plain_words(self):
        own = b"tanggal,no_pesanan,sku,jumlah,nama_pelanggan,penjualan,saldo\n"
        self.assertContains(self.drop(own, "x.csv"), "Impor penjualan dari Excel")      # our sales sheet: sent to its own check
        for name, content, words in (("x.csv", b"nama,alamat\na,b\n",
                "belum dikenali"), ("x.xlsx", b"rusak", "tidak dapat dibuka"), ("x.pdf", b"%PDF", ".xlsx atau .csv")):
            with self.assertRaisesMessage(ChannelImportError, words):
                file_drop.recognise(SimpleUploadedFile(name, content))
            self.assertContains(self.drop(content, name), words)
        self.assertContains(self.client.post(reverse("merchant-file-drop")), "Pilih file dulu")

    def test_a_new_seller_starts_with_the_order_file_alone(self):
        self.channel.delete()
        self.assertContains(self.client.get(reverse("merchant-marketplace-month")), "tokonya dibuat otomatis")
        self.assertContains(self.drop(_income("SP1")), "Masukkan laporan pesanan dulu")
        plan = self.drop(_orders("SP1", "SP2"))
        self.assertContains(plan, "Masukkan 2 pesanan")
        self.assertFalse(SalesChannel.objects.filter(store=self.store).exists())       # looking writes nothing
        self.press(plan, _orders("SP1", "SP2"))
        self.assertEqual(ChannelOrder.objects.filter(channel__store=self.store).count(), 2)
        self.press(plan, _orders("SP1", "SP2"))
        self.assertEqual(ChannelOrder.objects.filter(channel__store=self.store).count(), 2)

    def test_the_income_report_finds_its_shop_and_is_booked_once(self):
        other = SalesChannel.objects.create(store=self.store, platform="shopee", name="Toko kedua")
        ask = self.drop(_orders("SP1"))
        self.assertContains(ask, "milik toko mana")
        self.press(self.drop(_orders("SP1"), shop=self.channel.pk), _orders("SP1"))
        plan = self.drop(_income("SP1", "SP9"))
        self.assertEqual(plan.context["plan"]["channel"], self.channel)
        self.assertContains(plan, "1 pesanan di file ini belum ada di sistem")
        self.press(plan, _income("SP1", "SP9"))
        self.assertEqual(ChannelOrderIncome.objects.get().channel_order.channel, self.channel)
        again = self.drop(_income("SP1", "SP9"))
        self.assertEqual((again.context["plan"]["ready"], again.context["plan"]["done"]), (0, 1))
        self.assertNotContains(again, "formaction")
        self.assertFalse(ChannelOrder.objects.filter(channel=other).exists())

    def test_the_balance_history_makes_the_wallet_in_one_press(self):
        from django.utils import timezone

        from apps.channels import wallet
        content = _wallet_file(timezone.localdate()).read()
        self.assertContains(self.drop(content), "Buat akun saldo")
        self.assertIsNone(wallet.wallet_of(self.channel))
        made = self.drop(content, make_wallet="1", shop=self.channel.pk)
        self.channel.refresh_from_db()
        self.assertIsNotNone(wallet.wallet_of(self.channel))
        self.assertContains(made, reverse("merchant-wallet-import", args=[self.channel.pk]))

    def test_another_company_and_the_wrong_role(self):
        stranger = User.objects.create_user("fd-stranger")
        theirs = Store.objects.create(owner=stranger, name="Lain", slug="lain-fd")
        SalesChannel.objects.create(store=theirs, platform="shopee", name="Toko orang lain")
        shop = SalesChannel.objects.get(store=theirs)
        self.assertNotContains(self.drop(_income("SP1"), shop=shop.pk), "Toko orang lain")
        for role, content, allowed in (("ops", _orders("SP1"), True), ("ops", _income("SP1"), False),
                ("finance", _orders("SP1"), False), ("finance", _income("SP1"), True)):
            user = User.objects.create_user(f"fd-{role}-{allowed}")
            StoreStaff.objects.create(store=self.store, user=user, role=role)
            page = self.drop(content, client=self.login(user))
            (self.assertNotContains if allowed else self.assertContains)(page, "peran Anda tidak boleh")
        viewer = User.objects.create_user("fd-viewer")
        StoreStaff.objects.create(store=self.store, user=viewer, role="viewer")
        self.assertIn(self.drop(_orders("SP1"), client=self.login(viewer)).status_code, (403, 404))
        self.assertEqual(self.client.get(reverse("merchant-file-drop")).status_code, 404)
