"""Laba per pesanan: every sale on one basis, and the channel margin as the sum of its sales.

Worked example (prices before PPN; Kabel sells at 100.000 and costs 60.000):
- WhatsApp (manual) sale of 2 Kabel = 200.000, HPP 120.000; one comes back and goes on the shelf (retur 100.000,
  HPP −60.000); the courier was paid 10.000 → laba 200.000 − 100.000 − 60.000 − 10.000 = 30.000.
- Shopee sale of 1 Kabel from a sales sheet, the marketplace kept fee 15.000 + ongkir 5.000 → laba 20.000 (20%).
- Shopee sale of 1 Kabel with no income report yet: the cut is estimated from the Kalkulator harga table.
- TikTok Shop sale of 1 Kabel at 55.000 (sheet, fee 0): HPP 60.000 → rugi 5.000, listed first.
"""
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.accounting.models import Expense
from apps.channels import margin_guard, order_profit
from apps.tax import credit_notes
from apps.tax.models import Invoice, MarketplaceSaleCost
from apps.tax.sales import create_sales_invoice

D = Decimal


class OrderProfitTests(Base):
    def sale(self, channel, price=100_000, qty=1):
        return create_sales_invoice(self.store, lines=[{"product": self.kabel, "qty": qty,
            "unit_price": D(price)}], buyer_name="Budi", issued_on=self.today, channel=channel, on_credit=True)

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.own = self.sale("manual", qty=2)
        credit_notes.create_credit_note(self.own, lines=self.lines(self.own), issued_on=self.today)
        Expense.objects.create(store=self.store, date=self.today, category="6700",
            description=f"Ongkir {self.own.number} · Budi", amount=D(10_000))
        self.sheet = self.sale("shopee")
        MarketplaceSaleCost.objects.create(invoice=self.sheet, fee=D(15_000), shipping=D(5_000), date=self.today)
        self.waiting = self.sale("shopee")
        self.loss = self.sale("tiktok_shop", price=55_000)
        MarketplaceSaleCost.objects.create(invoice=self.loss, fee=D(0), shipping=D(0), date=self.today)

    def test_worked_example(self):
        rows = {r.invoice.pk: r for r in order_profit.orders(self.store, self.today, self.today)}
        own = rows[self.own.pk]
        self.assertEqual((own.net_sales, own.returns, own.cogs, own.fees, own.courier),
            (D(200_000), D(100_000), D(60_000), D(0), D(10_000)))
        self.assertEqual(own.profit, D(30_000))
        self.assertEqual(own.margin_pct, D("30.0"))
        sheet = rows[self.sheet.pk]
        self.assertEqual((sheet.fees, sheet.profit, sheet.estimated), (D(20_000), D(20_000), False))
        waiting = rows[self.waiting.pk]
        rates = margin_guard.rates_for(self.store, "shopee")
        self.assertTrue(waiting.estimated)
        self.assertEqual(waiting.fees, (D(100_000) * rates.fee_pct / 100 + rates.fixed_fee).quantize(D("0.01")))
        loss = rows[self.loss.pk]
        self.assertEqual((loss.profit, loss.status), (D(-5_000), "rugi"))

        summary = order_profit.channels(self.store, self.today, self.today)
        by = {c.channel: c for c in summary["channels"]}
        self.assertEqual(by["shopee"].orders, 2)
        self.assertEqual(by["shopee"].profit, sheet.profit + waiting.profit)
        self.assertEqual(by["shopee"].estimated, 1)
        self.assertEqual(summary["total"].profit, sum((r.profit for r in rows.values()), D(0)))
        self.assertEqual(summary["channels"][0].channel, "tiktok_shop")     # worst margin first

    def test_the_page_lists_the_loss_first(self):
        page = self.client.get(reverse("merchant-order-profit"))
        self.assertContains(page, "Laba per pesanan")
        self.assertContains(page, "diperkirakan")
        body = page.content.decode()
        self.assertLess(body.index(self.loss.number), body.index(self.own.number))
        csv = self.client.get(reverse("merchant-order-profit") + "?format=csv&status=rugi")
        self.assertEqual(csv.content.decode().count("\n"), 2)        # header + the one loss

    def test_the_channel_report_counts_a_sheet_sale_s_cut(self):
        from apps.channels.reporting import sales_report
        self.store.orders.update(status="paid")     # marketplace sales are paid through the marketplace at once
        report = sales_report(self.store, self.today, self.today)
        shopee = next(c for c in report["channels"] if c["channel"] == "shopee")
        self.assertEqual(shopee["fees"], D(20_000))     # the sheet sale's fee + ongkir; the other has no figure yet
        self.assertEqual(shopee["fee_orders"], 1)


class MarketplaceFeeAccrualTests(Base):
    """Month-end accrual of the marketplace's cut on sales whose income report has not come in.

    Worked example: two Shopee sales of 100.000 on the 20th of last month, no income report yet. At the month end
    the estimated cut of both (the Kalkulator harga table: fee % × 100.000 + fixed fee, each) is 6110 / 2310, and
    the next day it is reversed, so 2310 is empty again and the real cut books on release. One sale then gets its
    cut from a sales sheet (booked with the sale): the accrual is trued up to the other sale only.
    """
    def setUp(self):
        super().setUp()
        import datetime
        last_end = self.today.replace(day=1) - datetime.timedelta(days=1)
        self.end, self.sold_on = last_end, last_end.replace(day=20)
        self.first = self.shopee()
        self.second = self.shopee()
        rates = margin_guard.rates_for(self.store, "shopee")
        self.each = (D(100_000) * rates.fee_pct / 100 + rates.fixed_fee).quantize(D("0.01"))

    def shopee(self):
        return create_sales_invoice(self.store, lines=[{"product": self.kabel, "qty": 1, "unit_price": D(100_000)}],
            buyer_name="Pembeli Shopee", issued_on=self.sold_on, channel="shopee", on_credit=True,
            external_order_id=f"SP{self.sold_on:%y%m%d}{Invoice.objects.count()}")

    def month_balance(self, code, end):
        from apps.accounting.ledger import account_balances
        return next((a.balance for a in account_balances(self.store, start=self.end.replace(day=1), end=end)
            if a.code == code), D(0))

    def test_worked_example(self):
        from apps.accounting import period_accruals
        posted = period_accruals.accrue_marketplace_fees(self.store, through=self.end)
        self.assertEqual(len(posted), 1)
        self.assertEqual(self.month_balance("6110", self.end), 2 * self.each)
        self.assertEqual(self.month_balance("2310", self.end), 2 * self.each)
        self.assertEqual(self.month_balance("2310", self.today), D(0))      # reversed the next day
        self.assertEqual(period_accruals.accrue_marketplace_fees(self.store, through=self.end), [])   # once

        MarketplaceSaleCost.objects.create(invoice=self.first, fee=D(12_000), shipping=D(0), date=self.sold_on)
        period_accruals.accrue_marketplace_fees(self.store, through=self.end)
        self.assertEqual(self.month_balance("2310", self.end), self.each)
        self.assertEqual(self.month_balance("2310", self.today), D(0))

    def test_the_same_order_twice_is_reported(self):
        from apps.accounting.controls import marketplace_double
        self.assertEqual(marketplace_double(self.store, self.today, {}).status, "ok")
        create_sales_invoice(self.store, lines=[{"product": self.kabel, "qty": 1, "unit_price": D(100_000)}],
            buyer_name="Pembeli Shopee", issued_on=self.sold_on, channel="shopee", on_credit=True,
            external_order_id=self.first.order.external_order_id)
        check = marketplace_double(self.store, self.today, {})
        self.assertEqual(check.status, "warn")
        self.assertIn(self.first.order.external_order_id, check.items[0])
