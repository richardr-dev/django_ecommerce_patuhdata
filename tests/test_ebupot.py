"""e-Bupot for Coretax: BPPU from PPh 23 / 4(2), BPMP from payroll, 1721-A1 per employee, and what is missing.

Worked example (from test_withholding / test_payroll):
  A consultant's bill of 10.000.000 + PPN 1.100.000 paid with PPh 23 jasa 2% → BPPU DPP 10.000.000, PPh 200.000,
  document = the bill. Ani's December payroll: the 1721-A1 recalculation equals ``pph21.annual``.
"""
import datetime
import io
from decimal import Decimal

from django.urls import reverse
from openpyxl import load_workbook
from test_sales_docs import Base

from apps.accounting import payroll, pph21
from apps.accounting.models import Employee, Supplier
from apps.accounting.payables import create_bill, pay_bill
from apps.tax import ebupot
from apps.tax.models import TaxProfile

D = Decimal


class EbupotTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.supplier = Supplier.objects.create(store=self.store, name="Konsultan", npwp="0123456789012345")
        self.bill = create_bill(self.store, supplier=self.supplier, number="TAG-77", lines=[{"description": "Jasa",
            "qty": 1, "unit_price": D(10_000_000)}], bill_date=self.today, tax=D(1_100_000), category="1400")
        pay_bill(self.bill, amount=D(11_100_000), paid_on=self.today, withholding=("pph23_jasa", None))

    def test_bppu_row_and_what_is_missing(self):
        slips = ebupot.unified(self.store, self.today.year, self.today.month)
        self.assertEqual(len(slips), 1)
        slip = slips[0]
        self.assertEqual((slip.tin, slip.base, slip.amount, slip.doc_type, slip.doc_number),
            ("0123456789012345", D(10_000_000), D(200_000), "Invoice", "TAG-77"))
        self.assertIn("kode objek pajak", " ".join(slip.problems))     # jasa has many objects: the person picks
        self.assertIn("belum disetor", " ".join(slip.problems))
        ebupot.save_codes(self.store, {"pph23_jasa": "24-104-01"})
        slip = ebupot.unified(self.store, self.today.year, self.today.month)[0]
        self.assertEqual(slip.code, "24-104-01")
        self.assertNotIn("kode objek pajak", " ".join(slip.problems))

    def test_codes_and_nitku_are_checked(self):
        with self.assertRaises(ValueError):
            ebupot.save_codes(self.store, {"pph23_jasa": "24104"})
        with self.assertRaises(ValueError):
            ebupot.save_codes(self.store, {}, nitku="123")
        self.assertEqual(ebupot.codes(self.store)["pph4_2_sewa"], "28-403-02")   # one object only: filled in
        TaxProfile.objects.update_or_create(store=self.store, defaults={"npwp": "1234567890123456"})
        self.assertEqual(ebupot.nitku(self.store), "1234567890123456000000")

    def test_payroll_becomes_bpmp_and_a_1721_a1(self):
        ani = Employee.objects.create(store=self.store, name="Ani", nik="3171000000000001", ptkp_status="K/1",
            base_salary=D(8_000_000), allowance=D(2_000_000))
        period = datetime.date(self.today.year, 6, 1)          # a TER month: BPMP
        run = payroll.post_run(payroll.create_run(self.store, period, actor=self.owner), actor=self.owner)
        slips = ebupot.monthly_employees(self.store, period.year, period.month)
        line = run.lines.get(employee=ani)
        self.assertEqual([(s.payee, s.tin, s.code, s.amount) for s in slips],
            [("Ani", "3171000000000001", "21-100-01", line.pph21)])
        a1 = ebupot.a1(self.store, ani, period.year)
        expected = pph21.annual("K/1", gross=line.pph21_base, pension=line.pension_employee, months=1, withheld=0)
        self.assertEqual((a1["gross"], a1["pkp"], a1["tax"], a1["withheld"]),
            (expected["gross"], expected["pkp"], expected["tax"], line.pph21))
        december = datetime.date(self.today.year, 12, 1)       # the last month goes on the 1721-A1, not BPMP
        payroll.post_run(payroll.create_run(self.store, december, actor=self.owner), actor=self.owner)
        self.assertEqual(ebupot.monthly_employees(self.store, december.year, 12), [])
        page = self.client.get(reverse("merchant-a1", args=[ani.pk, period.year]))
        self.assertContains(page, "1721-A1")
        self.assertContains(self.client.get(reverse("merchant-a1-list") + f"?year={period.year}"), "Ani")

    def test_page_and_workbook(self):
        month = f"{self.today.year}-{self.today.month:02d}"
        page = self.client.get(reverse("merchant-ebupot") + f"?month={month}")
        self.assertContains(page, "Konsultan")
        self.assertContains(page, "Belum diuji impor")
        response = self.client.get(reverse("merchant-ebupot") + f"?month={month}&format=xlsx")
        book = load_workbook(io.BytesIO(b"".join(response.streaming_content if response.streaming else
            [response.content])))
        self.assertEqual(book.sheetnames, ["BPPU", "BPMP", "BP21", "BPNR", "Periksa"])
        rows = list(book["BPPU"].iter_rows(min_row=2, values_only=True))
        self.assertEqual((rows[0][3], rows[0][8], rows[0][10]), ("0123456789012345", 10_000_000, 200_000))
        saved = self.client.post(reverse("merchant-ebupot"), {"month": month, "code_pph23_jasa": "24-104-01",
            "nitku": ""})
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(ebupot.codes(self.store)["pph23_jasa"], "24-104-01")


class NonEmployeeAndConstructionTests(Base):
    """PPh 21 bukan pegawai (PMK 168/2023 Pasal 12 ayat 3): Pasal 17 rates on 50% of the gross, per payment.

    Worked example: a freelance designer's fee of 10.000.000 → DPP 5.000.000 × 5% = 250.000 (effective 2,5%).
    A fee of 200.000.000 → DPP 100.000.000: 60 jt × 5% + 40 jt × 15% = 9.000.000 (4,5%).
    """

    def setUp(self):
        super().setUp()
        self.person = Supplier.objects.create(store=self.store, name="Desainer lepas", npwp="3171000000000009")

    def pay(self, fee, kind, rate=None, number="H-1"):
        bill = create_bill(self.store, supplier=self.person, number=number, lines=[{"description": "Honor",
            "qty": 1, "unit_price": D(fee)}], bill_date=self.today, category="6300")
        pay_bill(bill, amount=D(fee), paid_on=self.today, withholding=(kind, rate))
        return bill

    def test_formula(self):
        from apps.accounting import withholding
        self.assertEqual(withholding.compute("pph21_bukan_pegawai", D(10_000_000)), (D("2.50"), D(250_000)))
        self.assertEqual(withholding.compute("pph21_bukan_pegawai", D(200_000_000)), (D("4.50"), D(9_000_000)))
        self.assertEqual(withholding.compute("pph21_bukan_pegawai", D(1_000_000), "3")[1], D(30_000))  # typed rate wins

    def test_bill_payment_becomes_bp21(self):
        bill = self.pay(10_000_000, "pph21_bukan_pegawai")
        bill.refresh_from_db()
        self.assertEqual(bill.amount_due, 0)
        slips = ebupot.non_employees(self.store, self.today.year, self.today.month)
        self.assertEqual(len(slips), 1)
        slip = slips[0]
        self.assertEqual((slip.tin, slip.base, slip.dpp, slip.amount), ("3171000000000009", D(10_000_000),
            D(5_000_000), D(250_000)))
        self.assertIn("21-100-07", " ".join(slip.problems))             # no code chosen yet
        self.assertEqual(ebupot.unified(self.store, self.today.year, self.today.month), [])
        page = self.client_page()
        self.assertContains(page, "BP21")
        book, count = ebupot.workbook(self.store, self.today.year, self.today.month)
        self.assertEqual(count, 1)
        row = [c.value for c in book["BP21"][2]]
        self.assertEqual((row[7], row[8], row[10]), (D(10_000_000), D(5_000_000), D(250_000)))

    def client_page(self):
        self.client.force_login(self.owner)
        return self.client.get(reverse("merchant-ebupot"))

    def test_construction_rates(self):
        expected = {"pph4_2_konstruksi": D(175_000), "pph4_2_konstr_265": D(265_000), "pph4_2_konstr_4": D(400_000),
            "pph4_2_konsultan": D(350_000), "pph4_2_konsultan_6": D(600_000)}
        for n, kind in enumerate(expected):
            self.pay(10_000_000, kind, number=f"K-{n}")
        slips = ebupot.unified(self.store, self.today.year, self.today.month)
        self.assertEqual({s.kind: s.amount for s in slips}, expected)

    def test_employee_kind_is_not_offered_on_payments(self):
        from apps.accounting.models import PAYMENT_WITHHOLDING_KINDS
        codes = [row[0] for row in PAYMENT_WITHHOLDING_KINDS]
        self.assertNotIn("pph21", codes)
        self.assertIn("pph21_bukan_pegawai", codes)
