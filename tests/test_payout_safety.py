"""What an income report says is booked exactly, or refused by name: nothing passes silently (made-up data).

Worked example: two Shopee orders of 100.000 each (setUp of ``test_marketplace_income``)."""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.db.models import Sum
from django.test import Client, TestCase
from django.urls import reverse
from test_buyer_returns import BuyerReturnTests as _Buyer
from test_marketplace_import_fixes import SHOPEE, _shopee
from test_marketplace_import_fixes import Base as _ImportBase
from test_marketplace_import_fixes import _order as _file_order
from test_marketplace_import_fixes import _xlsx as _orders_xlsx
from test_marketplace_income import ImportTests as _Income
from test_marketplace_income import _balance, _xlsx

from apps.accounting import marketplace_adjustments
from apps.accounting.ledger import CASH, FEES, MARKETPLACE, chart_of_accounts
from apps.accounting.models import JournalLine, MarketplaceAdjustment, Payout
from apps.channels import order_jobs
from apps.channels.income import import_income
from apps.channels.models import ChannelOrder, ChannelOrderIncome, SalesChannel
from apps.channels.parsers.income import IncomeRow, parse_income
from apps.channels.services import ChannelImportError, channel_for_import
from apps.orders.models import Order, ReturnRequest

HEAD = ["No. Pesanan", "Tanggal Dana Dilepaskan", "Total Penghasilan", "Biaya Komisi", "Biaya Layanan",
    "Biaya Administrasi", "Voucher Ditanggung Penjual"]


def row(order_id, net, day=10, **fees):
    return IncomeRow(order_id=order_id, net=Decimal(net), released_on=date(2026, 11, day),
        fees={name: Decimal(value) for name, value in fees.items()}, line=day)


class SignTests(TestCase):
    def read(self, *lines):
        return [r.fees for r in parse_income(_xlsx([list(line) for line in lines], header=HEAD))]

    def test_a_fee_given_back_is_not_read_as_a_charge(self):
        first, second, third = self.read(["S1", "2026-11-10", 90000, -6000, -2000, -1000, 0],
            ["S2", "2026-11-10", 90000, -6000, -2000, -1000, 0], ["S3", "2026-11-10", 99000, 500, -2000, -1000, 0])
        self.assertEqual((first["commission"], third["commission"]), (Decimal(6000), Decimal(-500)))
        self.assertEqual(second["service_fee"], Decimal(2000))

    def test_a_report_that_writes_charges_with_a_plus_reads_the_same(self):
        first, second, third = self.read(["S1", "2026-11-10", 90000, 6000, 2000, 1000, 0],
            ["S2", "2026-11-10", 90000, 6000, 2000, 1000, 0], ["S3", "2026-11-10", 99000, -500, 2000, 1000, 0])
        self.assertEqual((first["commission"], third["commission"]), (Decimal(6000), Decimal(-500)))
        self.assertEqual(second["service_fee"], Decimal(2000))


class ExactPayoutTests(_Income):
    def income(self, order_id="S1"):
        return ChannelOrderIncome.objects.get(channel_order__external_order_id=order_id)

    def test_more_released_than_sold_is_booked_as_it_is(self):
        """100.000 sold, 110.000 released: the bank gets 110.000, 1300 is cleared by 100.000, fees go down 10.000."""
        summary = import_income(self.channel, [row("S1", 110000)])
        self.assertEqual((summary["errors"], summary["net"]), ([], Decimal(110000)))
        self.assertIn("lebih besar dari nilai pesanan", summary["warnings"][0])
        self.assertEqual((_balance(self.store, CASH), _balance(self.store, MARKETPLACE), _balance(self.store, FEES)),
            (Decimal(110000), Decimal(100000), Decimal(-10000)))           # S2 is still owed
        self.assertEqual((self.income().net_released, self.income().total_fees), (Decimal(110000), Decimal(-10000)))

    def test_fees_itemised_above_what_was_kept_are_named_and_add_up(self):
        """10.000 kept, 15.000 itemised: the 5.000 too much is shown and taken off "biaya lain"."""
        summary = import_income(self.channel, [row("S1", 90000, commission=12000, service_fee=3000)])
        self.assertIn("lebih besar Rp5.000", summary["warnings"][0])
        self.assertEqual((self.income().other_fee, self.income().total_fees), (Decimal(-5000), Decimal(10000)))
        self.assertEqual((_balance(self.store, "6110"), _balance(self.store, "6120"), _balance(self.store, FEES)),
            (Decimal(12000), Decimal(3000), Decimal(-5000)))
        self.assertEqual(_balance(self.store, CASH), Decimal(90000))

    def test_a_settlement_below_zero_is_booked_with_the_rest_of_its_day(self):
        summary = import_income(self.channel, [row("S1", -8000), row("S2", 90000)])
        self.assertEqual((summary["errors"], summary["orders"], summary["net"]), ([], 2, Decimal(82000)))
        self.assertEqual((_balance(self.store, CASH), _balance(self.store, MARKETPLACE)), (Decimal(82000), 0))

    def test_parts_of_one_day_are_added_and_a_repeated_line_is_refused(self):
        summary = import_income(self.channel, [row("S1", 60000, commission=6000), row("S1", 30000, commission=4000),
            row("S2", 45000), row("S2", 45000)])
        self.assertEqual((self.income().net_released, self.income().commission), (Decimal(90000), Decimal(10000)))
        self.assertEqual(len(summary["errors"]), 1)
        self.assertIn("S2: ada dua baris yang sama persis", summary["errors"][0])
        self.assertEqual(_balance(self.store, CASH), Decimal(90000))

    def test_a_second_settlement_never_replaces_the_first_and_waits_until_it_is_recorded(self):
        rows = [row("S1", 90000, commission=10000), row("S1", -7000, day=20)]
        summary = import_income(self.channel, rows)
        self.assertIn("S1: pencairan pertama Rp90.000 dipakai; penyelesaian berikutnya -Rp7.000 tanggal 20/11/2026",
            summary["errors"][0])
        self.assertEqual((self.income().net_released, _balance(self.store, CASH)), (Decimal(90000), Decimal(90000)))

        again = import_income(self.channel, rows)                         # the same file: said again, nothing booked
        self.assertEqual((len(again["errors"]), again["already"], Payout.objects.count()), (1, 1, 1))

        marketplace_adjustments.record(self.store, provider="shopee", kind=MarketplaceAdjustment.CHARGE,
            account=chart_of_accounts(self.store)["6130"],
            amount=Decimal(7000), date=date(2026, 11, 20), description="Ongkir retur", reference="S1")
        settled = import_income(self.channel, rows)
        self.assertEqual((settled["errors"], settled["already"]), ([], 2))

    def test_money_for_a_cancelled_order_is_not_passed_over(self):
        Order.objects.filter(channel_order__external_order_id="S1").update(status="cancelled")
        summary = import_income(self.channel, [row("S1", 90000)])
        self.assertIn("pesanan dibatalkan, tetapi Shopee mencatat dana Rp90.000", summary["errors"][0])
        self.assertEqual(import_income(self.channel, [row("S1", 0)])["errors"], [])      # nothing moved: a note only
        self.assertFalse(Payout.objects.exists())

    def test_a_refused_payout_leaves_no_figures_on_its_orders(self):
        from apps.accounting.payouts import PayoutImportError
        with mock.patch("apps.channels.income.import_payout", side_effect=PayoutImportError("ditolak")):
            summary = import_income(self.channel, [row("S1", 90000)])
        self.assertIn("ditolak", summary["errors"][0])
        self.assertFalse(ChannelOrderIncome.objects.exists())

    def test_a_file_too_big_for_one_upload_goes_on_with_the_next(self):
        rows = [row("S1", 90000), row("S2", 90000, day=11)]
        clock = iter([0, 1, 2, 3, 99, 99, 99])         # the time runs out after the first day is booked
        with mock.patch("apps.channels.income.time.monotonic", lambda: next(clock)):
            first = import_income(self.channel, rows, seconds=40)
        self.assertEqual((first["orders"], first["left"]), (1, 1))
        self.assertIn("1 pesanan belum dicatat", first["errors"][0])
        second = import_income(self.channel, rows, seconds=40)
        self.assertEqual((second["orders"], second["already"], second["left"], second["errors"]), (1, 1, 0, []))
        self.assertEqual(_balance(self.store, CASH), Decimal(180000))

    def test_uploading_a_settled_file_again_costs_no_query_per_order(self):
        rows = [row("S1", 90000), row("S2", 90000)]
        import_income(self.channel, rows)
        with self.assertNumQueries(3):                 # the orders, their later settlements, the company's tax regime
            import_income(self.channel, rows)

    def test_a_refused_file_names_the_missing_column(self):
        for header, missing in ((["No. Pesanan", "Biaya"], "jumlah dana yang dicairkan"), (["Total Penghasilan", "Biaya"], "nomor pesanan")):
            with self.assertRaisesRegex(ChannelImportError, f"Kolom {missing}.* tidak ditemukan"):
                parse_income(_xlsx([], header=header))

    def test_the_books_balance_after_all_of_it(self):
        import_income(self.channel, [row("S1", 110000, commission=3000, pph22=500), row("S2", -4000, commission=9000)])
        total = JournalLine.objects.filter(entry__store=self.store).aggregate(d=Sum("debit"), c=Sum("credit"))
        self.assertEqual(total["d"], total["c"])
        self.assertEqual((_balance(self.store, CASH), _balance(self.store, MARKETPLACE)), (Decimal(106000), 0))
        for income in ChannelOrderIncome.objects.all():
            self.assertEqual(income.net_released + income.total_fees + income.pph22, Decimal(100000))


class ReturnPhotoTests(_Buyer):
    def test_only_the_companys_team_opens_the_photo(self):
        self.ask()
        ret = ReturnRequest.objects.get()
        url = reverse("merchant-return-photo", args=[ret.pk])
        self.assertTrue(ret.photo.name.startswith("returns/batik/"))
        self.assertEqual(Client().get("/media/" + ret.photo.name).status_code, 404)
        self.assertEqual(Client().get("/media/private/" + ret.photo.name).status_code, 404)
        self.assertEqual(Client().get(url).status_code, 302)                       # to the sign-in page
        self.assertEqual(self.client.get(url).status_code, 404)                    # the buyer has no back office
        from apps.shops.models import Store
        other = User.objects.create_user("lain")
        Store.objects.create(owner=other, name="Lain", slug="lain")
        stranger = Client()
        stranger.force_login(other)
        self.assertEqual(stranger.get(url).status_code, 404)
        team = Client()
        team.force_login(self.seller)
        photo = team.get(url)
        self.assertEqual((photo.status_code, photo["Content-Type"], photo["Cache-Control"]),
            (200, "image/png", "private, no-store"))
        self.assertTrue(b"".join(photo.streaming_content).startswith(b"\x89PNG"))
        self.assertContains(team.get(reverse("merchant-return-detail", args=[ret.pk])), url)


class ShopChoiceTests(_ImportBase):
    def upload(self, **extra):
        self.client.force_login(self.owner)
        return self.client.post(reverse("merchant-import"), {"platform": "shopee", "states": ["completed"],
            "file": _orders_xlsx(SHOPEE, [_shopee("O1", "KOPI-01", listed=100000, after=100000)]), **extra})

    def test_with_two_shops_the_file_waits_for_a_choice(self):
        second = SalesChannel.objects.create(store=self.store, platform="shopee", name="Toko Kedua")
        page = self.upload()
        self.assertContains(page, "Pilih toko marketplace pemilik file ini.")
        self.assertContains(page, "Toko Kedua")
        self.assertFalse(ChannelOrder.objects.exists())
        self.assertContains(self.upload(shop="999999"), "Toko yang dipilih tidak ditemukan")
        self.upload(shop=second.pk)
        self.assertEqual(ChannelOrder.objects.get().channel, second)
        listed = self.client.get(reverse("merchant-import") + f"?platform=shopee&toko={second.pk}")
        self.assertContains(listed, f'<option value="{second.pk}" selected>')

    def test_a_tokopedia_file_goes_to_the_tiktok_shop_it_belongs_to(self):
        """One Seller Center, one file: a shop connected as TikTok Shop gets it, no second shop is made."""
        tiktok = SalesChannel.objects.create(store=self.store, platform="tiktok_shop", name="TikTok")
        self.assertEqual(channel_for_import(self.store, "tokopedia"), tiktok)
        self.assertEqual(channel_for_import(self.store, "shopee"), self.channel)

    def test_periksa_dulu_looks_at_the_chosen_shop(self):
        second = SalesChannel.objects.create(store=self.store, platform="shopee", name="Toko Kedua")
        self.upload(shop=self.channel.pk)                         # O1 is in the first shop

        def check(**extra):
            return self.client.post(reverse("merchant-import-statuses"), {"platform": "shopee", "states": ["completed"],
                "file": _orders_xlsx(SHOPEE, [_shopee("O1", "KOPI-01", listed=100000, after=100000)]), **extra})
        self.assertContains(check(), "Pilih toko marketplace pemilik file ini.")
        self.assertEqual(check(shop=self.channel.pk).context["report"]["counts"]["new"], 0)
        self.assertEqual(check(shop=second.pk).context["report"]["counts"]["new"], 1)

    def test_with_one_shop_nothing_is_asked(self):
        self.assertNotContains(self.upload(), "Toko pemilik file ini")
        self.assertEqual(ChannelOrder.objects.get().channel, self.channel)

    def test_a_stopped_import_keeps_no_buyer_data(self):
        job = order_jobs.queue(self.channel, [_file_order("O1", "KOPI-01")], file_name="a.xlsx", actor=self.owner,
            options={"finished_only": True, "states": ["completed"]})
        with mock.patch("apps.channels.services.import_orders", side_effect=ValueError("rusak")):
            order_jobs.run_job(job)
        job.refresh_from_db()
        self.assertEqual((job.status, job.orders), ("failed", []))


class StableListTests(TestCase):
    def test_a_company_named_by_text_in_the_address_opens_the_page(self):
        from apps.shops.models import Store
        owner = User.objects.create_user("pemilik")
        Store.objects.create(owner=owner, name="Toko", slug="toko-teks")
        self.client.force_login(owner)
        self.assertEqual(self.client.get("/books/products/import/?store=toko-teks").status_code, 200)

    def test_every_sort_ends_on_the_id(self):
        from apps.channels.invoice_filters import apply_sort
        for code in ("", "oldest", "total_desc", "total_asc", "due"):
            self.assertEqual(apply_sort(Order.objects.all(), code).query.order_by[-1], "-pk")


# The bases bring their own tests; they run in their own files.
for _case, _base in ((ExactPayoutTests, _Income), (ReturnPhotoTests, _Buyer), (ShopChoiceTests, _ImportBase)):
    for _name in [n for n in dir(_base) if n.startswith("test_")]:
        setattr(_case, _name, None)
del _Income, _Buyer, _ImportBase, _case, _base
