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
from apps.tax.models import MarketplaceSaleCost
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
