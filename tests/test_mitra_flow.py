"""The whole mitra day: goods out, goods back, what the mitra sold, the bill and the payment, and the books after each."""
from decimal import Decimal as D

from django.urls import reverse
from django.utils import timezone
from test_stock_ledger import Base, _balance

from apps.accounting.inventory import reconciliation
from apps.accounting.ledger import COGS, CONSIGNED, INVENTORY, RECEIVABLE, SALES
from apps.orders.models import Order
from apps.settlements.models import (
    ConsignmentMovement,
    ConsignmentPartner,
    ConsignmentStock,
    Settlement,
)
from apps.settlements.services import (
    SettlementError,
    add_sell_through_orders,
    create_settlement,
    mitra_total,
    record_payment,
    transition,
)


class MitraFlowTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.store.owner)
        self.today = timezone.localdate()
        self.partner = ConsignmentPartner.objects.create(store=self.store, name="Mitra Jaya", kind="consignment")
        self.url = reverse("partner-stock")
        self.sale = reverse("mitra-invoice-new", args=[self.partner.pk])

    def move(self, lines, action="send", idem="", **extra):
        return self.client.post(self.url, {"partner": self.partner.pk, "action": action, "idem": idem,
            "date": self.today.isoformat(), "sku[]": [s for s, _ in lines], "qty[]": [q for _, q in lines], **extra},
            follow=True)

    def held(self):
        return {row.sku: row.quantity for row in ConsignmentStock.objects.all()}

    def sell(self, lines, discount="0", idem=""):
        return self.client.post(self.sale, {"idem": idem, "invoice_date": self.today.isoformat(), "discount": discount,
            "sku[]": [x[0] for x in lines], "qty[]": [x[1] for x in lines], "unit_price[]": [x[2] for x in lines]}, follow=True)

    def test_many_goods_in_one_delivery_and_a_double_click_sends_once(self):
        self.move([("KOPI", "3"), ("teh-m", "2")], idem="a")
        self.move([("KOPI", "3"), ("teh-m", "2")], idem="a")
        self.assertEqual(self.held(), {"KOPI": 3, "TEH-M": 2})
        self.assertEqual(ConsignmentMovement.objects.count(), 2)

    def test_one_refused_line_moves_nothing_and_keeps_what_was_typed(self):
        page = self.move([("KOPI", "3"), ("TEH-M", "99")], idem="b")
        self.assertContains(page, "Belum dicatat")
        self.assertEqual((self.held(), self.on_hand()), ({}, 10))
        self.assertEqual(_balance(self.store, CONSIGNED), 0)
        self.assertEqual([row["sku"] for row in page.context["typed"]], ["TEH-M", "KOPI"])
        self.move([("KOPI", "3")], idem="b")      # the refusal gave the key back
        self.assertEqual(self.held(), {"KOPI": 3})

    def test_wrong_input_is_a_message(self):
        for lines, extra in (([("TIDAKADA", "1")], {}), ([("KOPI", "1,5")], {}), ([("KOPI", "")], {}), ([], {}),
                ([(self.teh.sku or "TEH", "1")], {}), ([("KOPI", "1")], {"date": "2026-13-45"}),
                ([("KOPI", "1")], {"partner": "x"}), ([("KOPI", "1")], {"action": "x"})):
            self.assertContains(self.move(lines, **extra), "Belum dicatat")
        self.assertEqual(self.held(), {})

    def test_the_mitra_is_billed_what_was_typed_and_sizes_leave_its_stock(self):
        self.kopi.ab_shop_price = D(20000)
        self.kopi.save()
        self.move([("KOPI", "4"), ("TEH-M", "2")])
        self.move([("KOPI", "1")], action="return")
        self.assertEqual(self.held(), {"KOPI": 3, "TEH-M": 2})

        self.sell([("KOPI", "2", "25.000"), ("TEH-M", "1", "30.000")], discount="5.000")
        order = Order.objects.get(consignment_partner=self.partner)
        self.assertEqual((order.total, mitra_total(order)), (D(75000), D(75000)))

        bill = create_settlement(self.store, self.partner, self.today, self.today)
        self.assertEqual(add_sell_through_orders(bill, [order.pk]), 1)
        for status in (Settlement.STATUS_SENT, Settlement.STATUS_CONFIRMED, Settlement.STATUS_INVOICED):
            transition(bill, status)
        self.assertEqual(self.held(), {"KOPI": 1, "TEH-M": 1})
        self.assertEqual(_balance(self.store, RECEIVABLE), D(75000))
        self.assertEqual(abs(_balance(self.store, SALES)), D(75000))
        cost = _balance(self.store, COGS)
        self.assertGreater(cost, 0)
        self.assertEqual(_balance(self.store, INVENTORY) + _balance(self.store, CONSIGNED), -cost)
        self.assertEqual(reconciliation(self.store)["difference_mitra"], 0)
        record_payment(bill, D(75000), self.today)
        self.assertEqual(_balance(self.store, RECEIVABLE), 0)

    def test_the_sale_form_offers_sizes_and_refuses_the_product_that_has_them(self):
        self.assertIn("TEH-M", [row["sku"] for row in self.client.get(self.sale).context["products"]])
        self.assertContains(self.sell([(self.teh.sku or "TEH", "1", "1000")]), "pilih SKU ukurannya")
        self.assertFalse(Order.objects.filter(consignment_partner=self.partner).exists())

    def test_an_order_not_typed_here_keeps_the_mitra_price_and_ignores_the_buyers_discount(self):
        self.kopi.ab_shop_price = D(20000)
        self.kopi.save()
        self.sell([("KOPI", "2", "25000")])
        order = Order.objects.get(consignment_partner=self.partner)
        order.items.update(ab_shop_price=None)
        Order.objects.filter(pk=order.pk).update(payment_method="", discount=5000)
        self.assertEqual(mitra_total(Order.objects.get(pk=order.pk)), D(40000))

    def test_the_bill_form_starts_with_the_mitra_and_the_oldest_sale_waiting(self):
        other = ConsignmentPartner.objects.create(store=self.store, name="Mitra Lain")
        self.sell([("KOPI", "2", "25000")])
        start = self.today - timezone.timedelta(days=9)
        Order.objects.update(created_at=timezone.make_aware(timezone.datetime(start.year, start.month, start.day, 9)))
        url = reverse("settlement-new")
        page = self.client.get(url, {"partner": self.partner.pk})
        self.assertEqual((page.context["partner"], page.context["start"], page.context["end"], len(page.context["unbilled_orders"])),
            (self.partner, start.isoformat(), self.today.isoformat(), 1))
        self.assertEqual(self.client.get(url, {"partner": other.pk}).context["unbilled_orders"], [])
        self.assertEqual(self.client.get(url, {"partner": "x"}).status_code, 200)
        page = self.client.post(url, {"partner_id": self.partner.pk, "period_start": start.isoformat(),
            "period_end": self.today.isoformat()}, follow=True)
        self.assertEqual(Settlement.objects.get().total_due, D(50000))

    def test_paid_is_never_a_choice_only_the_result_of_a_payment(self):
        self.sell([("KOPI", "2", "25000")])
        bill = create_settlement(self.store, self.partner, self.today, self.today)
        add_sell_through_orders(bill, list(Order.objects.values_list("pk", flat=True)))
        for status in (Settlement.STATUS_SENT, Settlement.STATUS_CONFIRMED, Settlement.STATUS_INVOICED):
            transition(bill, status)
        url = reverse("settlement-detail", args=[bill.pk])
        page = self.client.get(url)
        self.assertEqual(page.context["allowed_transitions"], [])
        self.assertContains(page, f'name="payment_date" value="{self.today.isoformat()}"')
        for status in ("paid", "partially_paid"):
            self.client.post(url, {"action": "transition", "new_status": status})
            bill.refresh_from_db()
            self.assertEqual(bill.status, "invoiced")
        stale = Settlement.objects.get(pk=bill.pk)     # a second tab opened before the first payment
        record_payment(bill, D(30000), self.today)
        with self.assertRaises(SettlementError):
            record_payment(stale, D(30000), self.today)
        self.assertEqual(_balance(self.store, RECEIVABLE), D(20000))

    def test_the_invoice_form_knows_what_the_mitra_already_holds(self):
        """An ordinary invoice to a mitra takes new goods from the warehouse; the form warns when it still holds some."""
        form = reverse("merchant-invoice-new")
        self.assertEqual(self.client.get(form).context["mitra_held"], {})
        self.move([("KOPI", "3"), ("TEH-M", "2")])
        held = self.client.get(form).context["mitra_held"][str(self.partner.pk)]
        self.assertEqual((held["url"], held["items"]), (self.sale, {str(self.kopi.pk): 3, f"v{self.teh_m.pk}": 2}))
        self.move([("KOPI", "3")], action="return")
        self.assertEqual(len(self.client.get(form).context["mitra_held"][str(self.partner.pk)]["items"]), 1)
