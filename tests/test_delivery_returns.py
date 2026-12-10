"""Retur surat jalan: goods that come back from a surat jalan before it is invoiced.

Worked example (Kabel, sold at 100.000, cost 60.000; 8 on the shelf; order of 10):
- surat jalan of 6 → shelf 2, 1410 = 360.000;
- the buyer sends 2 back in good condition → shelf 4, 1410 = 240.000, Persediaan +120.000, the order waits for 6 again;
- 1 more comes back damaged → shelf stays 4, 1410 = 180.000, 6965 Persediaan rusak = 60.000;
- invoicing the surat jalan bills the 3 the buyer kept: 300.000, HPP 180.000 from 1410, which ends at 0.
"""
from decimal import Decimal

from django.urls import reverse
from test_sales_orders import Base, balance

from apps.accounting import controls
from apps.accounting.inventory_reports import document_label, documents
from apps.orders.models import InventoryMovement
from apps.tax import sales_orders
from apps.tax.models import DeliveryReturn

D = Decimal


class DeliveryReturnTests(Base):
    def ship(self, order, qty):
        line = order.lines.get()
        return line, sales_orders.create_delivery(order, quantities={line.pk: qty}, actor=self.owner)

    def test_worked_example(self):
        order = self.order(10)
        line, sj = self.ship(order, 6)
        row = sj.lines.get()
        good = sales_orders.return_delivery(sj, quantities={row.pk: 2}, reason="Pembeli menolak", actor=self.owner)
        self.assertEqual(good.number[:4], "RSJ/")
        self.assertEqual(self.shelf(), 4)
        self.assertEqual(balance(self.store, "1410"), D(240_000))
        self.assertEqual(balance(self.store, "1400"), D(-240_000))
        line.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual((line.delivered_quantity, line.remaining, order.status), (4, 6, "partial"))
        move = InventoryMovement.objects.get(source_type="delivery_return", kind="return")
        self.assertEqual(document_label(move, documents([move])), f"Retur surat jalan {good.number}")

        damaged = sales_orders.return_delivery(sj, quantities={row.pk: 1}, condition=DeliveryReturn.DAMAGED,
            actor=self.owner)
        self.assertEqual(self.shelf(), 4)
        self.assertEqual(balance(self.store, "1410"), D(180_000))
        self.assertEqual(balance(self.store, "6965"), D(60_000))
        self.assertTrue(InventoryMovement.objects.filter(source_type="delivery_return", source_id=str(damaged.pk),
            kind="return_kept").exists())
        self.assertEqual(sales_orders.delivered_not_invoiced(self.store), D(180_000))
        self.assertEqual(controls.delivered_tie(self.store, self.today, controls._balances(self.store)).status, "ok")

        with self.assertRaisesMessage(sales_orders.SalesOrderError, "melebihi"):
            sales_orders.return_delivery(sj, quantities={row.pk: 4}, actor=self.owner)
        with self.assertRaisesMessage(sales_orders.SalesOrderError, "retur"):
            sales_orders.cancel_delivery(sj, actor=self.owner)

        invoice = sales_orders.invoice_deliveries(order, [sj], due_date=self.today, actor=self.owner)
        self.assertEqual(invoice.subtotal, D(300_000))
        self.assertEqual(balance(self.store, "5100"), D(180_000))
        self.assertEqual(balance(self.store, "1410"), D(0))
        line.refresh_from_db()
        self.assertEqual(line.invoiced_quantity, 3)
        with self.assertRaisesMessage(sales_orders.SalesOrderError, "nota kredit"):
            sales_orders.return_delivery(sj, quantities={row.pk: 1}, actor=self.owner)

    def test_void_puts_everything_back(self):
        order = self.order(10)
        line, sj = self.ship(order, 6)
        row = sj.lines.get()
        ret = sales_orders.return_delivery(sj, quantities={row.pk: 2}, actor=self.owner)
        with self.assertRaisesMessage(sales_orders.SalesOrderError, "alasan"):
            sales_orders.void_delivery_return(ret, actor=self.owner)
        sales_orders.void_delivery_return(ret, reason="Salah ketik", actor=self.owner)
        self.assertEqual(self.shelf(), 2)
        self.assertEqual(balance(self.store, "1410"), D(360_000))
        line.refresh_from_db()
        row.refresh_from_db()
        self.assertEqual((line.delivered_quantity, row.returned_quantity), (6, 0))
        ret.refresh_from_db()
        self.assertIsNotNone(ret.voided_at)
        sales_orders.cancel_delivery(sj, actor=self.owner)        # no live return left: cancelling works again
        self.assertEqual(self.shelf(), 8)

    def test_void_is_refused_once_the_units_were_sent_again(self):
        order = self.order(6)
        _, sj = self.ship(order, 6)
        ret = sales_orders.return_delivery(sj, quantities={sj.lines.get().pk: 2}, actor=self.owner)
        self.ship(order, 2)                                         # the 2 go out again on a new surat jalan
        with self.assertRaisesMessage(sales_orders.SalesOrderError, "dikirim ulang"):
            sales_orders.void_delivery_return(ret, reason="x", actor=self.owner)

    def test_a_fully_returned_surat_jalan_bills_nothing(self):
        order = self.order(10)
        _, sj = self.ship(order, 2)
        sales_orders.return_delivery(sj, quantities={sj.lines.get().pk: 2}, actor=self.owner)
        with self.assertRaisesMessage(sales_orders.SalesOrderError, "sudah diretur"):
            sales_orders.invoice_deliveries(order, [sj], due_date=self.today, actor=self.owner)

    def test_the_page(self):
        order = self.order(10)
        _, sj = self.ship(order, 6)
        row = sj.lines.get()
        url = reverse("merchant-delivery-detail", args=[sj.pk])
        page = self.client.get(url)
        self.assertContains(page, "Retur barang")
        form = {"action": "return", "idem": "k1", f"qty_{row.pk}": "2", "condition": "good",
            "returned_on": self.today.isoformat(), "reason": "Ditolak"}
        self.client.post(url, form)
        self.client.post(url, form)                                 # a double click records it once
        self.assertEqual(DeliveryReturn.objects.count(), 1)
        ret = DeliveryReturn.objects.get()
        page = self.client.get(url)
        self.assertContains(page, ret.number)
        self.assertContains(page, "Ditolak")
        self.assertRedirects(self.client.get(reverse("merchant-delivery-return", args=[ret.pk])), url + "#retur",
            fetch_redirect_response=False)
        self.client.post(url, {"action": "void_return", "return_id": ret.pk, "void_reason": "Salah"})
        ret.refresh_from_db()
        self.assertIsNotNone(ret.voided_at)
