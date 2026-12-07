"""Mutasi otomatis (Brick): Brick's transactions become statement lines once, matched where the pair is clear.
Brick itself is never called: ``bank_feeds.fetch`` and the token request are replaced."""
import datetime
from decimal import Decimal
from unittest import mock

from django.urls import reverse
from test_sales_docs import Base

from apps.accounting import bank, bank_feeds
from apps.accounting.models import BankFeed, BankStatementLine
from apps.shops.models import PlatformSettings

D = Decimal


def brick_payload(day):
    return {"status": 200, "data": [
        {"id": "t1", "date": day.isoformat(), "amount": 25000, "direction": "out", "description": "PARKIR",
         "status": "confirmed"},
        {"id": "t2", "date": day.isoformat(), "amount": "1500000.00", "direction": "in", "description": "TRF BUDI"},
        {"id": "t3", "date": day.isoformat(), "amount": 9, "direction": "in", "status": "pending"},
        {"id": "t4", "date": "bukan tanggal", "amount": 1},
    ]}


class BankFeedTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        conf = PlatformSettings.get()
        conf.brick_client_id = "client-1"
        conf.brick_client_secret = "secret-1"
        conf.save()
        self.account = bank.add_bank_account(self.store, name="BCA Operasional", bank_name="BCA",
            account_number="123")
        bank.record_cash_transaction(self.store, kind="spend", bank_account=self.account, date=self.today,
            lines=[("6900", "Parkir", D(25_000))])

    def test_rows_are_read_loosely(self):
        rows = bank_feeds.rows_from_brick(brick_payload(self.today))
        self.assertEqual([(r["amount"], r["reference"]) for r in rows], [(D(-25_000), "t1"), (D(1_500_000), "t2")])

    def test_sync_imports_once_and_auto_matches(self):
        feed = bank_feeds.connect(self.store, self.account, "user-token", actor=self.owner)
        self.assertEqual(BankFeed.objects.get().token, "user-token")
        self.assertNotIn("user-token", BankFeed.objects.get().encrypted_token)
        with mock.patch.object(bank_feeds, "fetch", return_value=brick_payload(self.today)) as fetch:
            added, matched = bank_feeds.sync(feed, today=self.today)
            since = fetch.call_args.args[1]
            self.assertEqual(since, self.today - datetime.timedelta(days=bank_feeds.BACKFILL_DAYS))
            self.assertEqual((added, matched), (2, 1))                     # the parkir line has its pair
            again = bank_feeds.sync(BankFeed.objects.get(), today=self.today)
            self.assertEqual(again, (0, 0))
            self.assertEqual(fetch.call_args.args[1], self.today - datetime.timedelta(days=bank_feeds.OVERLAP_DAYS))
        lines = BankStatementLine.objects.filter(bank_account=self.account)
        self.assertEqual(lines.count(), 2)
        self.assertEqual(lines.get(amount=D(-25_000)).status, BankStatementLine.MATCHED)

    def test_a_provider_failure_is_kept_and_the_worker_goes_on(self):
        from apps.integrations.http import ProviderError
        feed = bank_feeds.connect(self.store, self.account, "user-token")
        with mock.patch.object(bank_feeds, "fetch", side_effect=ProviderError("HTTP 401")):
            with self.assertRaises(bank_feeds.FeedError):
                bank_feeds.sync(feed)
            self.assertEqual(bank_feeds.sync_due(), 0)
        feed.refresh_from_db()
        self.assertEqual((feed.status, feed.last_error), (BankFeed.ERROR, "HTTP 401"))

    def test_connect_round_trip_through_the_callback(self):
        page = self.client.get(reverse("merchant-bank-account", args=[self.account.pk]))
        self.assertContains(page, "Hubungkan rekening")
        with mock.patch.object(bank_feeds, "_public_token", return_value="public-1"):
            start = self.client.post(reverse("merchant-bank-feed", args=[self.account.pk]), {"action": "connect"})
        self.assertTrue(start["Location"].startswith("https://cdn.onebrick.io/sandbox-widget/v1/?accessToken=public-1"))
        state = bank_feeds.state_for(self.store, self.account)
        with mock.patch.object(bank_feeds, "fetch", return_value=brick_payload(self.today)):
            back = self.client.post(reverse("merchant-bank-feed-callback") + f"?state={state}",
                {"user_access_token": "user-2"})
        self.assertRedirects(back, reverse("merchant-bank-account", args=[self.account.pk]),
            fetch_redirect_response=False)
        self.assertEqual(BankFeed.objects.get(bank_account=self.account).token, "user-2")
        forged = self.client.get(reverse("merchant-bank-feed-callback") + "?state=nope&token=x")
        self.assertRedirects(forged, reverse("merchant-bank-accounts"), fetch_redirect_response=False)
        self.client.post(reverse("merchant-bank-feed", args=[self.account.pk]), {"action": "disconnect"})
        self.assertEqual(BankFeed.objects.get().status, BankFeed.DISCONNECTED)
