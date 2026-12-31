"""Excel/CSV files into invoices, receipts and customers: our template, a hand-kept sales sheet, and Accurate's
own import files (the headers of ``sales-invoice-import-file``, ``sales-receipt-import-file`` and
``customer-import-id``)."""
import io
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from openpyxl import Workbook
from test_sales_docs import Base

from apps.shops.models import Customer
from apps.tax import invoice_batch as batch
from apps.tax import receipt_import, sheet_import
from apps.tax.models import Invoice

D = Decimal


def standard(rows):
    """A sheet completed to the standard template's required columns: Saluran Penjualan "Langsung" and Status
    "Penjualan" when the test leaves them out."""
    head, *body = rows
    extra = [(name, value) for name, value in (("Sales Channel", "Langsung"), ("Status", "Penjualan"))
             if name not in head and {"Sales Channel": "Saluran Penjualan"}.get(name) not in head]
    return [list(head) + [n for n, _v in extra]] + [list(row) + [v for _n, v in extra] for row in body]


def xlsx(rows, name="f.xlsx"):
    book = Workbook()
    for row in standard(rows):
        book.active.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return SimpleUploadedFile(name, buffer.getvalue())


SALES_HEAD = ["Date", "No. Pesanan", "SKU", "Qty", "Customer Name", "Address", "Phone Number", "District", "Province",
              "Sales Channel", "Status", "Sales", "Net Sales", "Ongkir"]
ACC_HEAD = ["CUSTOMER NO", "NUMBER", "DATE", "DUE DATE", "ITEM:ITEM NO", "ITEM:QUANTITY", "ITEM:UNITPRICE",
            "ITEM:ITEM DISCOUNT (RP)", "EXPENSE:EXPENSE VALUE", "EXPENSE:EXPENSE NAME"]


class InvoiceSheetTests(Base):
    def test_a_hand_kept_sales_sheet_becomes_one_invoice_per_row(self):
        text, notes = sheet_import.invoice_rows(self.store, xlsx([SALES_HEAD,
            ["03/08/2026", "P-1", "KBL", 2, "Budi Baru", "Jl. Pakan 29", "08123", "Hulu", "Kalsel", "Shopee Toko Mitra", "Sales",
             240000, 150000, ""],
            ["04/08/2026", "P-2", "LMP", 1, "Marulak", "Jl. Cut Mutia", "082115", "Lampung", "Lampung", "Mitra", "Retur",
             50000, 30000, 5000],
            ["04/08/2026", "P-3", "LMP", 1, "Joko", "", "", "", "", "Manual", "Batal", 50000, "", ""],
            ["05/08/2026", "P-4", "LMP", 1, "Sari", "", "", "", "", "Manual", "Sales", 50000, "", ""]]))
        self.assertEqual(len(text.splitlines()), 4)     # every row travels; the Batal row is left out when planned
        self.assertTrue(any("Retur" in n for n in notes) and any("selain Penjualan" in n for n in notes))
        plans = batch.parse_paste(self.store, text)
        self.assertEqual([(p.buyer_name, p.channel, p.phone, p.ok, bool(p.returned)) for p in plans],
            [("Budi Baru", "shopee", "08123", True, False), ("Marulak", "manual", "082115", True, True),
             ("Sari", "manual", "", True, False)])
        self.assertEqual(plans[0].lines[0]["unit_price"], D(120000))   # Sales / Qty
        made = batch.create_all(self.store, plans)
        self.assertEqual([i.order.channel for i in made], ["shopee", "manual", "manual"])
        self.assertEqual(Customer.objects.get(name="Budi Baru").address, "Jl. Pakan 29, Hulu, Kalsel")

    def test_accurate_invoice_file_continues_rows_and_needs_known_customers(self):
        rows = [ACC_HEAD,
            ["C.00001", "SI.1", "21/04/2026", "", "KBL", 5, 20000, "", "", ""],
            ["", "", "", "", "LMP", 6, 60000, 1000, 25000, "Biaya administrasi"],   # item and a charge, one row
            ["", "", "", "", "", "", "", "", 1000000, "Ongkos kirim"]]             # an expense row: no item
        with self.assertRaisesRegex(ValueError, "C.00001 belum ada"):
            sheet_import.invoice_rows(self.store, xlsx(rows))
        Customer.objects.create(store=self.store, name="PT Cipta", customer_code="C.00001")
        text, notes = sheet_import.invoice_rows(self.store, xlsx(rows))
        plans = batch.parse_paste(self.store, text)
        self.assertEqual(len(plans), 1)
        self.assertEqual((plans[0].reference, plans[0].buyer_name, len(plans[0].lines)), ("SI.1", "PT Cipta", 3))
        self.assertEqual((plans[0].lines[2]["description"], plans[0].lines[2]["unit_price"]),
            ("Biaya administrasi", D(25000)))                      # a charge on an item row is not lost
        self.assertEqual(plans[0].shipping, D(1000000))          # the shipping expense is the invoice's ongkir
        self.assertTrue(any("ongkir" in n for n in notes))
        made = batch.create_all(self.store, plans)[0]
        self.assertEqual(made.shipping, D(1000000))
        self.assertEqual(made.total, made.subtotal - made.discount + made.tax + D(1000000))

    def test_the_owners_sales_sheet_keeps_net_sales_ongkir_and_the_mitra(self):
        """The sheet from the photo: Sales at retail, Net Sales after the mitra's cut, Ongkir paid to the courier."""
        from apps.accounting.models import Expense, JournalLine
        from apps.settlements.models import ConsignmentPartner
        abshop = ConsignmentPartner.objects.create(store=self.store, name="ABShop")
        text, notes = sheet_import.invoice_rows(self.store, xlsx([SALES_HEAD,
            ["03/08/2026", "P-1", "KBL", 1, "Budi", "Jalan Pakan Dalam no.29, Kec. Daha Utara, Kab. Hulu Sungai Selatan",
             "", "Hulu Sungai Selatan", "Kalimantan Selatan", "Shopee ABShop", "Sales", 1198000, 718800, ""],
            ["04/08/2026", "P-2", "LMP", 1, "Marulak Purba", "Jl. Cut Mutia No. 42", "082115108880", "Bandar Lampung",
             "Lampung", "ABShop", "Sales", 998000, 598800, 26996],
            ["05/08/2026", "P-3", "KBL", 1, "H. Aidil Azwar", "JL. Palem Raya no. 9", "", "Bekasi", "Jawa Barat",
             "Tokopedia", "Sales", "1,198,000", "", ""]]))
        self.assertTrue(any("Penjualan Bersih" in n for n in notes) and any("6700" in n for n in notes))
        plans = batch.parse_paste(self.store, text)
        self.assertTrue(all(p.ok for p in plans), [p.errors for p in plans])
        budi, marulak, aidil = plans
        self.assertEqual((budi.lines[0]["unit_price"], budi.lines[0]["discount"]), (D(1198000), D(479200)))
        self.assertEqual(budi.subtotal, D(718800))                        # the invoice is worth Net Sales
        self.assertEqual((budi.partner, marulak.partner, aidil.partner), (abshop, abshop, None))
        self.assertEqual((budi.address, aidil.channel), (
            "Jalan Pakan Dalam no.29, Kec. Daha Utara, Kab. Hulu Sungai Selatan, Kalimantan Selatan", "tokopedia"))
        self.assertEqual((marulak.shipping, marulak.shipping_cost), (0, D(26996)))
        self.assertEqual(aidil.lines[0]["discount"], 0)                   # no Net Sales: no discount
        made = batch.create_all(self.store, plans, cost_account=self.main)
        self.assertEqual(made[0].order.consignment_partner, abshop)
        self.assertIn("Shopee ABShop", made[0].notes)
        # The mitra's sale keeps its marketplace: until 2026-12-28 every one of them showed as "Langsung".
        self.assertEqual([invoice.order.sold_on for invoice in made], ["Shopee", "Langsung", "Tokopedia"])
        self.assertEqual([invoice.order.through_mitra for invoice in made], [True, True, False])
        self.assertEqual(made[1].total, D(598800) + D("65868"))          # Net Sales + PPN; ongkir not billed
        cost = Expense.objects.get(store=self.store)
        self.assertEqual((cost.amount, cost.category, cost.bank_account), (D(26996), "6700", self.main))
        self.assertTrue(JournalLine.objects.filter(entry__expense=cost, account__code="6700",
            debit=D(26996)).exists())

    def test_no_pesanan_groups_rows_into_one_invoice_and_is_its_reference(self):
        head = ["Date", "No. Pesanan", "SKU", "Qty", "Customer Name", "Status", "Sales", "Net Sales", "Ongkir"]
        text, _notes = sheet_import.invoice_rows(self.store, xlsx([head,
            ["05/08/2026", "SHP-2", "KBL", 1, "Aidil", "Sales", 100000, 60000, 21000],
            ["05/08/2026", "SHP-2", "LMP", 1, "Aidil", "Sales", 50000, 30000, ""]]))
        plans = batch.parse_paste(self.store, text)
        self.assertEqual((len(plans), plans[0].reference, len(plans[0].lines), plans[0].subtotal,
            plans[0].shipping_cost), (1, "SHP-2", 2, D(90000), D(21000)))

    def test_an_ongkir_repeated_on_each_row_of_one_order_counts_once(self):
        """Two sizes in one Shopee order: the sheet repeats the order's ongkir on both rows."""
        head = ["Date", "No. Pesanan", "SKU", "Qty", "Customer Name", "Status", "Sales", "Net Sales", "Ongkir"]
        text, _notes = sheet_import.invoice_rows(self.store, xlsx([head,
            ["02/10/2026", "261002HDV75HDU", "KBL", 1, "drskhariri", "Sales", 100000, 100000, 25000],
            ["02/10/2026", "261002HDV75HDU", "LMP", 1, "drskhariri", "Sales", 50000, 50000, 25000]]))
        plans = batch.parse_paste(self.store, text)
        self.assertEqual((len(plans), len(plans[0].lines), plans[0].subtotal, plans[0].shipping_cost),
            (1, 2, D(150000), D(25000)))

    def test_an_unknown_sku_is_refused_not_turned_into_a_service(self):
        """The sheet always has a price, so a SKU missing from the catalog must not pass as a service line."""
        head = ["Date", "No. Pesanan", "SKU", "Qty", "Customer Name", "Status", "Sales", "Net Sales", "Ongkir"]
        text, _notes = sheet_import.invoice_rows(self.store, xlsx([head,
            ["02/10/2026", "SHP-9", "KBL", 1, "Budi", "Sales", 100000, 100000, ""],
            ["02/10/2026", "SHP-9", "W2601-99", 1, "Budi", "Sales", 1498000, 1498000, ""]]))
        plans = batch.parse_paste(self.store, text)
        self.assertEqual(len(plans[0].lines), 1)
        self.assertIn("SKU “W2601-99” tidak ada di katalog", " ".join(plans[0].errors))
        service = batch.parse_paste(self.store, "S-1;Budi;;;Jasa pasang rak;1;50000")
        self.assertEqual((service[0].errors, service[0].lines[0]["description"]), ([], "Jasa pasang rak"))

    def test_other_order_number_headers_group_rows_too(self):
        for name in ("No. Order", "ID Pesanan", "Order SN", "nomor_pesanan"):
            head = ["Date", name, "SKU", "Qty", "Customer Name", "Sales"]
            text, _notes = sheet_import.invoice_rows(self.store, xlsx([head,
                ["02/10/2026", "261002HDV75HDU", "KBL", 1, "drskhariri", 100000],
                ["02/10/2026", "261002HDV75HDU", "LMP", 1, "drskhariri", 50000]]))
            plans = batch.parse_paste(self.store, text)
            self.assertEqual((name, len(plans), len(plans[0].lines)), (name, 1, 2))

    def test_rows_without_an_order_number_group_per_day_customer_and_channel(self):
        head = ["Date", "No. Pesanan", "SKU", "Qty", "Customer Name", "Sales Channel", "Sales"]
        rows = [head,
                ["02/10/2026", "", "KBL", 1, "Budi", "TV ABShop", 100000],
                ["02/10/2026", "", "LMP", 1, " budi ", "TV ABShop", 50000],     # same buyer, same day: one invoice
                ["02/10/2026", "", "KBL", 1, "Budi", "Langsung", 100000],      # another channel: its own
                ["03/10/2026", "", "KBL", 1, "Budi", "TV ABShop", 100000],     # another day: its own
                ["03/10/2026", "SHP-9", "KBL", 1, "Sari", "Shopee", 100000]]
        text, notes = sheet_import.invoice_rows(self.store, xlsx(rows))
        plans = batch.parse_paste(self.store, text)
        self.assertEqual(sorted(len(p.lines) for p in plans), [1, 1, 1, 2])
        self.assertTrue(all(p.reference.startswith("AUTO-2610") for p in plans if p.reference != "SHP-9"))
        self.assertTrue(any("4 baris tanpa No. Pesanan digabung" in n and "menjadi 3 invoice" in n for n in notes))
        again, _notes = sheet_import.invoice_rows(self.store, xlsx(rows))   # the same rows, the same numbers
        self.assertEqual(text, again)

    def test_a_workbook_kept_one_sheet_per_month_is_read_whole(self):
        book = Workbook()
        head = ["Tanggal", "SKU", "Jumlah", "Nama Pelanggan", "Saluran Penjualan"]
        august = book.active
        august.title = "Agustus"
        for row in (head, ["05/08/2026", "KBL", 1, "Budi", "Langsung"]):
            august.append(row)
        september = book.create_sheet("September")
        for row in (head, ["06/09/2026", "LMP", "", "Sari", "Langsung"]):
            september.append(row)
        recap = book.create_sheet("Sales Nov")                    # a recap without SKU / Jumlah titles: left out
        recap.append(["Tanggal Penjualan", "Total"])
        recap.append(["01/11/2026", 5])
        helper = book.create_sheet("Bukan penjualan")             # SKU and Qty but no buyer titles: said, not refused
        helper.append(["SKU", "Qty", "Kenapa"])
        helper.append(["KBL", 1, "Sampel"])
        buffer = io.BytesIO()
        book.save(buffer)
        upload = lambda: SimpleUploadedFile("bulanan.xlsx", buffer.getvalue())
        text, notes = sheet_import.invoice_rows(self.store, upload())
        self.assertTrue(any("tanpa Jumlah dihitung 1: sheet September baris 2" in n for n in notes))
        plans = batch.parse_paste(self.store, text)
        self.assertEqual((len(plans), [p.errors for p in plans]), (2, [[], []]))
        self.assertTrue(any("dari 2 sheet" in n for n in notes))
        self.assertTrue(any(n.startswith("Sheet Bukan penjualan dilewati: kolom tanggal, nama_pelanggan") for n in notes))

    def upload(self, *rows):
        head = ["Date", "No. Pesanan", "SKU", "Qty", "Customer Name", "Sales Channel", "Status", "Sales", "Ongkir"]
        text, _notes = sheet_import.invoice_rows(self.store, xlsx([head, *rows]))
        return batch.parse_paste(self.store, text)

    def test_the_same_rows_uploaded_again_change_nothing(self):
        rows = (["02/10/2026", "261002HDV75HDU", "KBL", 1, "drskhariri", "Langsung", "Penjualan", 100000, ""],
                ["02/10/2026", "261002HDV75HDU", "LMP", 1, "drskhariri", "Langsung", "Penjualan", 50000, ""])
        made = batch.create_all(self.store, self.upload(*rows))
        plans = self.upload(*rows, ["03/10/2026", "SHP-NEW", "LMP", 1, "Budi", "Langsung", "Penjualan", 50000, ""])
        self.assertEqual([(p.existing, p.keep_reason, p.replaces) for p in plans],
                         [(made[0].number, "isinya sama", None), ("", "", None)])
        again = batch.create_all(self.store, plans)
        self.assertEqual([i.order.external_order_id for i in again], ["SHP-NEW"])
        self.assertEqual(Invoice.objects.filter(order__external_order_id="261002HDV75HDU").count(), 1)
        with self.assertRaisesRegex(batch.BatchError, "sudah punya invoice"):
            batch.create_all(self.store, self.upload(*rows))

    def test_a_no_pesanan_uploaded_with_other_rows_replaces_its_invoice(self):
        """No. Pesanan is the key: new rows (another buyer, other items) replace the invoice. The old one is voided
        by reversal (stock back, sale reversed), the new one takes its stock and keeps the No. Pesanan."""
        old, = batch.create_all(self.store, self.upload(
            ["02/10/2026", "ORD-7", "KBL", 2, "drskhariri", "Langsung", "Penjualan", 200000, ""]))
        self.assertEqual((self.on_hand(self.kabel), self.on_hand(self.lampu)), (98, 100))
        plans = self.upload(["02/10/2026", "ORD-7", "LMP", 3, "Sari Dewi", "Langsung", "Penjualan", 150000, ""])
        self.assertEqual((plans[0].replaces, plans[0].existing), (old, ""))
        self.assertEqual(batch.summary(plans)["replaced"], 1)
        new, = batch.create_all(self.store, plans, actor=self.owner)
        old.refresh_from_db()
        self.assertEqual((old.status, old.replaced_by), (Invoice.STATUS_VOID, new))
        self.assertEqual((new.buyer_name, new.order.external_order_id, [i.quantity for i in new.items.all()]),
                         ("Sari Dewi", "ORD-7", [3]))
        self.assertEqual((self.on_hand(self.kabel), self.on_hand(self.lampu)), (100, 97))
        self.assertEqual(Invoice.objects.filter(order__external_order_id="ORD-7").exclude(
            status=Invoice.STATUS_VOID).count(), 1)
        self.assertEqual(self.upload(["02/10/2026", "ORD-7", "LMP", 3, "Sari Dewi", "Langsung", "Penjualan", 150000,
                                      ""])[0].keep_reason, "isinya sama")      # the new rows again: left alone
        page = self.client
        page.force_login(self.owner)
        self.assertContains(page.get(reverse("merchant-invoice-detail", args=[old.pk])), "diganti <a")
        self.assertContains(page.get(reverse("merchant-invoice-detail", args=[new.pk])), "Menggantikan <a")

    def test_a_marketplace_sale_with_a_return_is_replaced_cleanly(self):
        from apps.accounting.controls import voids_after_payment
        from apps.tax.models import CreditNote
        old, = batch.create_all(self.store, self.upload(
            ["02/10/2026", "SHP-5", "KBL", 1, "Budi", "Shopee", "Penjualan", 100000, ""],
            ["02/10/2026", "SHP-5", "LMP", 1, "Budi", "Shopee", "Retur", 50000, ""]))
        self.assertEqual(old.credit_notes.count(), 1)
        new, = batch.create_all(self.store, self.upload(
            ["02/10/2026", "SHP-5", "KBL", 2, "Budi Santoso", "Shopee", "Penjualan", 200000, ""]), actor=self.owner)
        self.assertEqual(old.credit_notes.get().status, CreditNote.STATUS_VOID)
        self.assertEqual((self.on_hand(self.kabel), self.on_hand(self.lampu)), (98, 100))
        new.refresh_from_db()
        self.assertEqual(new.status, Invoice.STATUS_PAID)                 # paid through Shopee again
        from test_books import balance

        from apps.tax.marketplace_costs import owed_on_invoices
        self.assertEqual(owed_on_invoices(self.store), new.total)        # only the new sale is owed by Shopee
        self.assertEqual(balance(self.store, "1300"), new.total)          # and the books say the same
        self.assertEqual(voids_after_payment(self.store, None, None).status, "ok")

    def test_an_invoice_paid_or_changed_since_is_not_replaced(self):
        from apps.tax.services import record_payment
        old, = batch.create_all(self.store, self.upload(
            ["02/10/2026", "ORD-8", "KBL", 1, "Budi", "Langsung", "Penjualan", 100000, ""]))
        record_payment(old, D(50000), old.issued_on, "transfer", bank_account=self.main)
        plans = self.upload(["02/10/2026", "ORD-8", "KBL", 2, "Budi", "Langsung", "Penjualan", 200000, ""])
        self.assertEqual((plans[0].existing, plans[0].replaces), (old.number, None))
        self.assertIn("sudah ada pembayaran", plans[0].keep_reason)

    def merged_sheet(self, *, sales_merged, status="Sales"):
        """An order written the way sellers keep it in Excel: date, buyer, address, channel, status (and maybe the
        order's Penjualan) merged over its item rows."""
        book = Workbook()
        ws = book.active
        ws.append(["Tanggal", "No. Pesanan", "SKU", "Jumlah", "Nama Pelanggan", "Alamat", "Saluran Penjualan",
            "Status", "Penjualan", "Ongkir"])
        ws.append(["19/10/2026", "261018VPUUWD0R", "KBL", 1, "Erna Todialing", "Jl. Suling Raya, Makassar",
            "Shopee Zenko", status, 150000 if sales_merged else 100000, 20000])
        ws.append(["", "261018VPUUWD0R", "LMP", 1, "", "", "", "", "" if sales_merged else 50000, ""])
        for col in "AEFGHJ" + ("I" if sales_merged else ""):
            ws.merge_cells(f"{col}2:{col}3")
        buffer = io.BytesIO()
        book.save(buffer)
        text, notes = sheet_import.invoice_rows(self.store, SimpleUploadedFile("s.xlsx", buffer.getvalue()))
        return batch.parse_paste(self.store, text), notes

    def test_merged_order_cells_are_one_invoice_with_the_order_total(self):
        for sales_merged in (False, True):
            plans, notes = self.merged_sheet(sales_merged=sales_merged)
            self.assertEqual(len(plans), 1)
            plan = plans[0]
            self.assertEqual((plan.buyer_name, plan.issued_on.isoformat(), plan.subtotal, plan.shipping_cost,
                plan.errors), ("Erna Todialing", "2026-10-19", D(150000), D(20000), []))
            self.assertEqual([line["product"].sku for line in plan.lines], ["KBL", "LMP"])
            self.assertEqual(any("sel gabungan" in n for n in notes), sales_merged)

    def test_a_merged_retur_status_covers_every_item(self):
        plans, _notes = self.merged_sheet(sales_merged=False, status="Retur")
        self.assertEqual(plans[0].returned, [0, 1])

    def test_the_sample_file_gives_four_invoices_and_a_credit_note_for_the_retur(self):
        """contoh-penjualan-abshop.xlsx: 5 rows, two share an order number, one is Retur."""
        from apps.accounting.models import Expense
        from apps.tax.models import CreditNote
        head = ["Date", "No. Pesanan", "SKU", "Qty", "Customer Name", "Status", "Sales", "Net Sales", "Ongkir"]
        text, notes = sheet_import.invoice_rows(self.store, xlsx([head,
            ["03/08/2026", "S-1", "KBL", 1, "Budi", "Sales", 100000, 60000, 18500],
            ["04/08/2026", "S-2", "LMP", 1, "Marulak", "Sales", 50000, 30000, 26996],
            ["05/08/2026", "S-3", "KBL", 1, "Aidil", "Sales", 100000, 60000, 21000],
            ["05/08/2026", "S-3", "LMP", 1, "Aidil", "Sales", 50000, 30000, ""],
            ["06/08/2026", "S-4", "KBL", 1, "Sari", "Retur", 100000, 60000, 19000]]))
        self.assertTrue(any("Retur" in n for n in notes))
        plans = batch.parse_paste(self.store, text)
        self.assertEqual([len(p.lines) for p in plans], [1, 1, 2, 1])
        self.assertEqual((plans[3].returned, plans[3].returned_total), ([0], D(66600)))   # 60.000 + PPN
        before = self.on_hand(self.kabel)
        made = batch.create_all(self.store, plans)
        self.assertEqual(len(made), 4)
        note = CreditNote.objects.get(invoice=made[3])
        self.assertEqual((note.total, note.issued_on, note.reason), (D(66600), made[3].issued_on, "return"))
        made[3].refresh_from_db()
        self.assertEqual(made[3].amount_due, 0)
        self.assertTrue(made[3].fully_returned)                       # shown as "Diretur", never "Lunas"
        self.assertEqual(made[3].order.status, "returned")
        self.assertFalse(made[0].fully_returned)
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-sales-invoices"))
        self.assertContains(page, "Diretur")
        self.assertEqual(page.context["paid_total"], 0)               # the returned sale is not counted as paid
        self.assertEqual(self.on_hand(self.kabel), before - 2)        # Budi and Aidil keep theirs; Sari's came back
        self.assertEqual(sorted(int(e.amount) for e in Expense.objects.all()), [18500, 19000, 21000, 26996])

    def test_indonesian_headers_read_like_the_english_ones(self):
        head = ["Tanggal", "No. Pesanan", "SKU", "Jumlah", "Nama Pelanggan", "Alamat", "No. HP", "Kecamatan", "Provinsi",
                "Saluran Penjualan", "Status", "Penjualan", "Penjualan Bersih", "Ongkir"]
        text, _notes = sheet_import.invoice_rows(self.store, xlsx([head,
            ["03/08/2026", "A-1", "KBL", 2, "Budi", "Jl. Pakan 29", "08123", "Hulu", "Kalsel", "Shopee", "Sales",
             240000, 150000, 9000],
            ["04/08/2026", "A-2", "LMP", 1, "Sari", "", "", "", "", "Manual", "Sales", 50000, "", ""]]))
        plans = batch.parse_paste(self.store, text)
        self.assertEqual([(p.reference, p.buyer_name, p.channel, p.phone) for p in plans],
            [("A-1", "Budi", "shopee", "08123"), ("A-2", "Sari", "manual", "")])
        # Shopee (no mitra): the sale stays at the full price and the cut is the marketplace's fee
        self.assertEqual((plans[0].lines[0]["unit_price"], plans[0].lines[0]["discount"], plans[0].fee,
            plans[0].marketplace, plans[0].shipping_cost, plans[0].address),
            (D(120000), D(0), D(90000), True, D(9000), "Jl. Pakan 29, Hulu, Kalsel"))

    def test_the_template_downloads_as_a_workbook_with_help(self):
        from openpyxl import load_workbook
        self.client.force_login(self.owner)
        response = self.client.get(reverse("merchant-invoice-batch-template"))
        book = load_workbook(io.BytesIO(response.content))
        self.assertEqual([c.value for c in book["Penjualan"][1]], ["tanggal", "no_pesanan", "sku", "jumlah",
            "nama_pelanggan", "no_hp", "alamat", "kecamatan", "provinsi", "saluran_penjualan", "status", "penjualan",
            "penjualan_bersih", "ongkir"])
        self.assertEqual(book["Penjualan"]["E1"].font.color.rgb[-6:], "FFFFFF")     # required: white on dark blue
        self.assertIn("nama_pelanggan *", [c.value for c in book["Petunjuk"]["A"]])
        self.assertEqual(book.sheetnames, ["Penjualan", "Contoh", "Daftar SKU", "Pilihan", "Petunjuk"])
        self.assertEqual(book["Penjualan"].max_row, 2001)            # empty rows, formatted: no example to invoice
        sample = [[c.value for c in row] for row in book["Contoh"].iter_rows(min_row=2)]
        self.assertEqual(len(sample), 8)
        self.assertEqual({row[2] for row in sample}, {"KBL", "LMP"})   # only its own SKUs, never a made-up one
        self.assertEqual([row[10] for row in sample], ["Penjualan", "Penjualan", None, "Penjualan", "Penjualan",
                                                       "Retur", "Batal", "Sample"])
        self.assertIn("KBL", [c.value for c in book["Daftar SKU"]["A"]])
        rules = {str(rule.sqref).split(":")[0]: rule for rule in book["Penjualan"].data_validations.dataValidation}
        self.assertEqual((rules["C2"].type, rules["D2"].type, rules["K2"].type), ("list", "whole", "list"))
        with self.assertRaisesRegex(ValueError, "Sheet Penjualan masih kosong. Sheet Contoh hanya contoh"):
            sheet_import.invoice_rows(self.store, SimpleUploadedFile("t.xlsx", response.content))
        sheet = book["Penjualan"]
        for column, value in zip("ABCDEJKL", ("03/08/2026", "SHP-1", "KBL", 2, "Budi", "Shopee", "Penjualan", 200000),
                                 strict=True):
            sheet[f"{column}2"] = value
        buffer = io.BytesIO()
        book.save(buffer)
        text, _notes = sheet_import.invoice_rows(self.store, SimpleUploadedFile("t.xlsx", buffer.getvalue()))
        plans = batch.parse_paste(self.store, text)
        self.assertEqual([(p.reference, p.channel, p.ok) for p in plans], [("SHP-1", "shopee", True)])

    def test_the_contoh_rows_read_as_the_template_promises(self):
        """Each example row copied to the Penjualan sheet does what its explanation says."""
        from openpyxl import load_workbook

        from apps.tax import sales_template
        book = load_workbook(io.BytesIO(sales_template.build(self.store)))
        rows = [[c.value for c in row][:14] for row in book["Contoh"].iter_rows(min_row=2)]
        book["Penjualan"].delete_rows(2, 2000)                      # the formatted empty rows first
        for row in rows:
            book["Penjualan"].append(row)
        buffer = io.BytesIO()
        book.save(buffer)
        text, notes = sheet_import.invoice_rows(self.store, SimpleUploadedFile("t.xlsx", buffer.getvalue()))
        plans = batch.parse_paste(self.store, text)
        kept = [p for p in plans if p.lines]
        self.assertEqual([p.errors for p in kept], [[], [], [], [], []])
        # Shopee order, Ibu Sari's two rows as one, the nota, the retur, and the sample (no invoice)
        self.assertEqual([p.sample for p in kept], [False, False, False, False, True])
        sari = next(p for p in kept if p.buyer_name == "Ibu Sari")
        self.assertEqual((len(sari.lines), sari.reference[:5]), (2, "AUTO-"))
        self.assertTrue(any("2 baris tanpa Penjualan" in n for n in notes))

    def test_the_tanggal_box_never_walls_off_a_date_excel_turned_into_a_number(self):
        """A date typed in a cell Excel reads as a date is stored as its serial (46197, five characters), which a
        6-10 character rule refused ("Tanggal tidak benar"): the rule accepts a number or d/m/y text, and only warns."""
        from openpyxl import load_workbook

        from apps.tax import sales_template
        book = load_workbook(io.BytesIO(sales_template.build(self.store)))
        rule = next(r for r in book["Penjualan"].data_validations.dataValidation if "A2" in str(r.sqref))
        self.assertEqual((rule.type, rule.errorStyle), ("custom", "warning"))
        self.assertIn("ISNUMBER(A2)", rule.formula1)

    def test_a_file_off_the_template_is_refused_naming_every_row(self):
        head = ["Tanggal", "No. Pesanan", "SKU", "Jumlah", "Nama Pelanggan", "Saluran Penjualan", "Status",
                "Penjualan"]
        with self.assertRaises(ValueError) as refused:
            sheet_import.invoice_rows(self.store, xlsx([head,
                ["03/08/2026", "A-1", "KBL", 1, "Budi", "Shopee", "Penjualan", 100000],
                ["", "A-2", "KBL", "", "Sari", "Shopee", "Slaes", 100000],
                ["14/11/2099", "", "", 1.5, "", "", "Penjualan", "seratus"]]))
        message = str(refused.exception)
        # Row 3 is what a hand-kept book leaves out (no date: the row above's; no Jumlah: 1), so it is filled, not
        # refused; a status is chosen on the page. Row 4 cannot be read as anything and is named.
        self.assertIn("Perbaiki 1 baris", message)
        self.assertNotIn("Baris 3", message)
        self.assertIn("Baris 4: Tanggal 14/11/2099 belum terjadi, SKU kosong, Jumlah “1.5”", message)
        self.assertIn("Penjualan “seratus” bukan angka", message)

    def test_the_template_is_easy_to_get_right(self):
        """Made easy for a person filling it in (2026-12-18, user: "make sure the user can be easily for this"): the
        Contoh sheet prices each SKU at its own catalog price; a phone Excel stored as a number gets its 0 back; the
        upload page shows the three steps, and a refused file lists every row to fix on the page."""
        from openpyxl import load_workbook

        from apps.catalog.models import Product
        from apps.tax import sales_template
        book = load_workbook(io.BytesIO(sales_template.build(self.store)))
        prices = {p.sku: int(p.price) for p in Product.objects.filter(store=self.store)}
        for row in book["Contoh"].iter_rows(min_row=2, values_only=True):
            if row[11]:
                self.assertEqual(row[11], prices[row[2]] * int(row[3]), row)

        text, _notes = sheet_import.invoice_rows(self.store, xlsx([SALES_HEAD,
            ["03/08/2026", "P-1", "KBL", 1, "Budi", "", 81298765432, "", "", "Langsung", "Sales", 100000, "", ""]]))
        self.assertIn("081298765432", text)

        self.client.force_login(self.store.owner)
        page = self.client.get(reverse("merchant-invoice-batch"))
        self.assertContains(page, "Unduh template")
        self.assertContains(page, "Isi sheet Penjualan")
        bad = xlsx([["Tanggal", "No. Pesanan", "SKU", "Jumlah", "Nama Pelanggan", "Saluran Penjualan", "Penjualan"],
                    ["14/11/2099", "A-1", "", 1, "Budi", "Shopee", 100000]])
        page = self.client.post(reverse("merchant-invoice-batch"), {"action": "upload", "file": bad})
        self.assertContains(page, "1 baris perlu diperbaiki")
        self.assertContains(page, "Baris 2: Tanggal 14/11/2099 belum terjadi, SKU kosong")

    def test_a_sample_row_takes_the_goods_out_of_stock_without_an_invoice(self):
        """Status Sample (2026-12-18, user: "please add sample to this template… does the status affect my data"):
        no invoice, no sale, no PPN; the units leave the shelf as one Penyesuaian stok "Sampel & promosi" at cost
        (Dr 6250 / Cr 1400) on the row's date. The same file again books nothing twice."""
        from apps.accounting.ledger import account_balances
        from apps.accounting.models import StockAdjustment
        from apps.catalog.models import InventoryLevel
        rows = [SALES_HEAD,
                ["03/08/2026", "P-1", "KBL", 2, "Budi", "", "", "", "", "Langsung", "Penjualan", 200000, "", ""],
                ["03/08/2026", "S-1", "KBL", 3, "Rina endorse", "", "", "", "", "Langsung", "Sample", "", "", ""],
                ["03/08/2026", "S-1", "LMP", 1, "Rina endorse", "", "", "", "", "Langsung", "Sample", "", "", ""]]
        text, notes = sheet_import.invoice_rows(self.store, xlsx(rows))
        self.assertTrue(any("1 baris Sample" in n or "2 baris Sample" in n for n in notes))
        plans = batch.parse_paste(self.store, text)
        self.assertEqual([(p.sample, p.sample_ref, len(p.lines)) for p in plans], [(False, "", 1), (True, "S-1", 2)])
        summary = batch.summary(plans)
        self.assertEqual((summary["count"], summary["samples"], summary["sample_units"]), (1, 1, 4))
        samples = []
        made = batch.create_all(self.store, plans, samples=samples)
        self.assertEqual(len(made), 1)
        adjustment = StockAdjustment.objects.get(pk=samples[0].pk)
        self.assertEqual((adjustment.reason, str(adjustment.adjusted_on)), ("sample", "2026-08-03"))
        self.assertIn("[impor S-1]", adjustment.notes)
        self.assertEqual(InventoryLevel.objects.get(product=self.kabel).on_hand, 95)    # 2 sold, 3 given away
        self.assertEqual(InventoryLevel.objects.get(product=self.lampu).on_hand, 99)
        balances = {a.code: a.balance for a in account_balances(self.store)}
        self.assertEqual(balances.get("6250"), D(3 * 60000 + 30000))                    # at cost, never at price
        again = batch.parse_paste(self.store, sheet_import.invoice_rows(self.store, xlsx(rows))[0])
        self.assertEqual([p.keep_reason for p in again], ["isinya sama", batch.SAMPLE_DONE])
        with self.assertRaises(batch.BatchError):
            batch.create_all(self.store, again)
        self.assertEqual(StockAdjustment.objects.filter(store=self.store, reason="sample").count(), 1)

    def stock_keluar(self, rows, title=None):
        """The owner's own Stock Keluar layout: rows 1-2 empty, English titles on row 3 (with "Adress" and
        "Sales Chanel (Pilih Salah Satu)"), a hint line on row 4, sales from row 5, and no Penjualan column."""
        book = Workbook()
        sheet = book.active
        if title:
            sheet.title = title
        lines = [["Date", "No Order", "SKU", "Qty", "Customer Name", "Phone Number", "Adress", "Provinsi",
                  "Sales Chanel (Pilih Salah Satu)", "Status", "Description (Isi Jika ada)", "Ongkir"],
                 ["", "", "", "", "", "", "", "", "Direct/ Shopee/ Tokopedia"], *rows]
        for number, line in enumerate(lines, 3):
            for column, value in enumerate(line, 1):
                sheet.cell(number, column, value if value != "" else None)
        buffer = io.BytesIO()
        book.save(buffer)
        return SimpleUploadedFile("Stock Keluar.xlsx", buffer.getvalue())

    def test_the_owners_stock_keluar_layout_uploads_priced_from_the_catalog(self):
        text, notes = sheet_import.invoice_rows(self.store, self.stock_keluar([
            ["05/08/2026", "SK-1", "KBL", 2, "Aidil", "0812", "Jl. Mawar 1", "Jawa Barat", "Langsung", "Sales", "", ""],
            ["5//8/26", "SK-1", "LMP", 1, "Aidil", "0812", "Jl. Mawar 1", "Jawa Barat", "Langsung", "Sales", "", "COD"],
            ["", "", "", 3],                                          # the sheet's total row
        ]))
        plans = batch.parse_paste(self.store, text)
        kbl, lmp = self.kabel, self.lampu
        self.assertEqual((len(plans), plans[0].reference, plans[0].errors, plans[0].subtotal),
                         (1, "SK-1", [], kbl.price * 2 + lmp.price))
        self.assertTrue(any("2 baris tanpa Penjualan" in note for note in notes))
        self.assertEqual(plans[0].issued_on.isoformat(), "2026-08-05")
        self.assertTrue(any("kolom Ongkir, dianggap tanpa ongkir: Baris 6 “COD”" in note for note in notes))

    def test_a_stock_keluar_mistake_is_named_by_its_excel_row(self):
        with self.assertRaises(ValueError) as refused:
            sheet_import.invoice_rows(self.store, self.stock_keluar([
                ["05/08/2026", "SK-1", "KBL", 1, "Aidil", "", "", "", "Langsung", "Sales", "", ""],
                [],
                ["31/02/2026", "SK-2", "KBL", "1,5", "Sari", "", "", "", "Langsung", "Sales", "", ""],
            ]))
        self.assertIn("Perbaiki 1 baris", str(refused.exception))
        self.assertIn("Baris 7: Tanggal “31/02/2026” tidak terbaca", str(refused.exception))
        self.assertIn("Jumlah “1,5” bukan bilangan bulat", str(refused.exception))

    def test_a_hand_kept_book_goes_in_as_the_person_meant_it(self):
        """The owner's real Stock Keluar (2026-12-10): Excel turned 02/11 into 11 February, the fill handle counted the
        year up, the second pair of an order sits on a row of its own, Tokopedia hid the buyer, Jumlah was left
        empty, and stock sent to the other warehouse was written as a row without buyer or channel."""
        import datetime as dt
        text, notes = sheet_import.invoice_rows(self.store, self.stock_keluar([
            [dt.datetime(2026, 2, 11), "", "KBL", 1, "Lia", "", "Jl. A", "Jakarta", "Shopee ABShop", "Sales", "", ""],
            ["", "", "LMP", 1],                                                  # her second item
            [dt.datetime(2026, 2, 11), "", "KBL", "", "", "", "Jl. B", "Bali", "Tokopedia ABShop", "Sales", "", ""],
            ["14/11/2026", "N-1", "KBL", 1, "Zidan", "", "", "", "Shopee Zenko", "Sales", "", ""],
            ["14/11/2027", "N-2", "KBL", 1, "Ai", "", "", "", "Shopee Zenko", "Sales", "", ""],   # fill handle
            ["17/11/2026", "", "LMP", 1, "", "", "", "", "", "Sales", "", "Kirim Ke ABShop"],   # not a sale
            ["", "", "KBL", 1],                                                  # sent with it
            ["18/11/2026", "", "KBL", 1, "", "", "Jl. C", "", "Shopee ABShop", "Sales", "", "Ke Gudang AB Shop"],
            [dt.datetime(2026, 1, 13), "261102ABCDEF", "LMP", 1, "Anaa", "", "", "", "Shopee Zenko", "Slaes", "", ""],
            ["19/11/2026", "", "KBL", 1, "Dwi", "", "Jl. D", "", "", "", "", ""],   # no channel: the person decides
        ], title="November"))
        plans = {p.buyer_name: p for p in batch.parse_paste(self.store, text) if not p.errors}
        lia = plans["Lia"]
        self.assertEqual((lia.issued_on.isoformat(), len(lia.lines)), ("2026-11-02", 2))
        self.assertEqual(plans["Pembeli Tokopedia ABShop"].lines[0]["qty"], 1)
        self.assertEqual((plans["Ai"].issued_on.isoformat(), len(plans["Ai"].lines)), ("2026-11-14", 1))
        self.assertNotIn("Tanpa pembeli", plans)                                  # skipped, with its item
        self.assertNotIn("Pembeli Shopee ABShop", plans)                          # sent to the warehouse
        self.assertEqual(plans["Anaa"].issued_on.isoformat(), "2026-11-02")       # from Shopee's order number
        self.assertNotIn("Dwi", plans)                                            # "Tanpa saluran", listed
        said = " ".join(notes)
        for words in ("barang kedua dari pesanan", "tertukar hari dan bulannya", "tahun ikut bertambah",
                      "Pembeli <saluran>", "tanpa Jumlah dihitung 1", "Tanpa pembeli", "dari No. Pesanan",
                      "Tanpa saluran"):
            self.assertIn(words, said)

    def test_an_unknown_code_missing_its_first_letter_is_suggested(self):
        self.assertEqual(batch.suggest_sku("2602-38", ["m2602-38", "w2601-38"]), "m2602-38")
        self.assertEqual(batch.suggest_sku("2602-38", ["m2602-38", "w2602-38"]), "")   # two fit: the person picks
        self.assertEqual(batch.suggest_sku("M2601-41", ["m2601-41-black", "m2601-42-black"]), "m2601-41-black")
        self.assertEqual(batch.suggest_sku("M2601-41", ["m2601-41-black", "m2601-41-white"]), "")   # two colours

    def test_a_pasted_ongkir_that_is_not_a_number_is_named(self):
        plans = batch.parse_paste(self.store, "A;Budi;03/08/2026;;KBL;1;100000;;;;;;abc")
        self.assertIn("ongkir dibayar “abc” tidak terbaca", plans[0].errors[0])

    def test_the_page_checks_an_upload_then_creates(self):
        self.client.force_login(self.owner)
        upload = xlsx([SALES_HEAD, ["03/08/2026", "P-1", "KBL", 1, "Budi", "", "", "", "", "Manual", "Sales", 100000, "", ""]])
        page = self.client.post(reverse("merchant-invoice-batch"), {"action": "upload", "file": upload})
        self.assertContains(page, "Buat 1 invoice")
        self.assertEqual(Invoice.objects.count(), 0)


class ReceiptSheetTests(Base):
    def test_accurate_receipt_file_settles_several_invoices_in_one_receipt(self):
        self.customer.customer_code = "C.00001"
        self.customer.save()
        one, two = self.invoice(), self.invoice(kabel=1)
        head = ["CUSTOMER NO", "NUMBER", "BRANCH", "DATE", "BANK ACCOUNT NO", "DESCRIPTION", "PAYMENT TOTAL",
                "PAYMENT NUMBER", "PAYMENT VALUE", "PAYING BANK", "DISCOUNT ACCOUNT NO", "TOTAL DISCOUNT"]
        text, notes = sheet_import.receipt_rows(xlsx([head,
            ["C.00001", "RCP-1", "Pusat", "01/06/2026", "110101", "Bayar", 0, one.number, 100000, "Transfer Bank", "", 5000],
            ["", "", "", "", "", "", None, two.number, 50000, "", "", ""]]))
        self.assertTrue(any("Diskon pelunasan" in n and "nota kredit" in n for n in notes))
        plans = receipt_import.plan(self.store, text, default_bank=self.main)
        self.assertEqual((len(plans), plans[0].ok, plans[0].total), (1, True, D(150000)))
        self.assertIn("tidak dikenal", plans[0].warnings[0])        # their account code is not ours: the chosen one
        self.assertEqual(plans[0].discounts, [(one, D(5000))])   # the receipt's discount goes to its first invoice
        made = receipt_import.create_all(self.store, plans)
        self.assertEqual(made[0].amount, D(150000))
        one.refresh_from_db()
        self.assertEqual(one.amount_paid, D(100000))
        from apps.tax.models import CreditNote
        note = CreditNote.objects.get(invoice=one)
        self.assertEqual((note.reason, note.total, note.subtotal + note.tax), ("discount", D(5000), D(5000)))
        self.assertEqual(one.amount_due, D(222000) - D(100000) - D(5000))

    def test_a_discount_that_settles_the_rest_and_one_too_big_is_refused(self):
        invoice = self.invoice(kabel=1)                          # 111.000
        text = f"01/06/2026\tBudi\tRCP-7\t{invoice.number}\t108000\tTransfer\t\t\t3000\n"
        plans = receipt_import.plan(self.store, text, default_bank=self.main)
        self.assertTrue(plans[0].ok, plans[0].errors)
        receipt_import.create_all(self.store, plans)
        invoice.refresh_from_db()
        self.assertEqual((invoice.amount_due, invoice.status), (0, "paid"))
        other = self.invoice(kabel=1)
        too_big = receipt_import.plan(self.store, f"01/06/2026\tBudi\tRCP-8\t{other.number}\t108000\t\t\t\t9000\n",
            default_bank=self.main)
        self.assertIn("melebihi sisa tagihan", too_big[0].errors[0])

    def test_an_old_invoice_number_kept_as_reference_is_found(self):
        from apps.tax import invoice_batch as batch
        made = batch.create_all(self.store, batch.parse_paste(self.store, "SI.2026.001;Budi;;;KBL;1;;\n"))
        plans = receipt_import.plan(self.store, "\tBudi\tRCP-9\tsi.2026.001\t50000\t\t\t\n", default_bank=self.main)
        self.assertTrue(plans[0].ok, plans[0].errors)
        receipt_import.create_all(self.store, plans)
        made[0].refresh_from_db()
        self.assertEqual(made[0].amount_paid, D(50000))

    def test_mistakes_are_named_and_nothing_is_made(self):
        invoice = self.invoice()
        plans = receipt_import.plan(self.store, f"\tNo Such\t\t{invoice.number}\t100000\t\t\t\n"
            f"\tBudi\t\tINV-NOPE\t1000\t\t\t\n\tBudi\t\t{invoice.number}\t99999999\t\t\t\n")
        self.assertEqual([p.ok for p in plans], [False, False])
        self.assertIn("tidak ada di Pelanggan", plans[0].errors[0])
        self.assertTrue(any("tidak ditemukan" in e for e in plans[1].errors))
        self.assertTrue(any("sisa tagihan" in e for e in plans[1].errors))
        with self.assertRaises(receipt_import.receipts.ReceiptError):
            receipt_import.create_all(self.store, plans)

    def test_the_page_opens_and_the_template_downloads(self):
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse("merchant-receipt-import")), "Impor penerimaan")
        self.assertContains(self.client.get(reverse("merchant-receipt-import-template") + "?format=csv"), "No. invoice")


class AccurateCustomerTests(Base):
    def test_accurate_customer_template_is_read(self):
        from apps.shops import customer_import
        from apps.shops.tabular import read_rows
        _, rows = read_rows(xlsx([["Kategori", "ID Pelanggan", "Nama", "Handphone", "Email", "Alamat Penagihan", "Kota",
            "Nomor Wajib Pajak", "Syarat Pembayaran", "Jumlah Limit Piutang"],
            ["Member", "C.9", "Mr. Williams", "0812-111", "w@x.com", "Jl Camar", "Jakarta", "01.234.567.8-901.234", "net 30", 2000000],
            ["Umum", "", "Pelanggan Umum", "", "", "", "", "", "C.O.D", ""]]))
        created, _ = customer_import.import_customers(self.store, customer_import.parse(rows))
        self.assertEqual(created, 2)
        williams = Customer.objects.get(store=self.store, customer_code="C.9")
        self.assertEqual((williams.phone, williams.address, williams.payment_terms_days, int(williams.credit_limit)),
            ("0812111", "Jl Camar, Jakarta", 30, 2000000))
        self.assertEqual(williams.tags, "Member")
