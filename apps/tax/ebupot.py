"""e-Bupot for Coretax: the month's bukti potong as worksheets for DJP's converter, and the 1721-A1 per employee.

Three documents come out of the books:

* **BPPU** (bukti potong unifikasi): PPh 23 and PPh 4(2) held back when paying suppliers and expenses
  (``Withholding`` rows of those kinds), one row each with the payee's NPWP, the Kode Objek Pajak, DPP, rate, PPh
  and the document the payment was for.
* **BPMP** (bukti potong bulanan pegawai tetap): PPh 21 of each posted payroll line of the month.
* **BP21** (bukti potong PPh 21 selain pegawai tetap): PPh 21 held back when paying a person who is not an employee
  (honorarium, tenaga ahli, freelancer) from a bill or an expense: Pasal 17 rates on 50% of the gross, per payment
  (PMK 168/2023 Pasal 12 ayat 3).
* **BPNR** (bukti potong non-residen): PPh 26 held back when paying a party abroad, with its country and TIN; a
  rate below 20% (tax treaty) needs the payee's Form DGT, which the Periksa sheet reminds.
* **1721-A1** per employee per year: the yearly statement built from the year's payroll lines with the same
  December recalculation as ``pph21.annual``.

What Coretax needs and the books do not hold is kept once in ``BupotSettings``: the Kode Objek Pajak per kind (a
PPh 23 "jasa" may be one of many objects) and the company's NITKU. Two codes are filled in by default because they
have one object each: 21-100-01 (pegawai tetap) and 28-403-02 (sewa tanah dan/atau bangunan). Everything a row
is missing is listed on a Periksa sheet, never dropped silently.

**Not yet import-tested in Coretax**: like the faktur worksheet, these are worksheets to fill DJP's template
with, not XML. The page says so.
"""
import datetime
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from apps.accounting.models import (
    WITHHOLDING_KINDS,
    BillPayment,
    BupotSettings,
    Expense,
    PayrollLine,
    PayrollRun,
    Withholding,
)
from apps.accounting.pph21 import JOB_COST_MONTHLY_CAP, JOB_COST_RATE, ptkp

from .faktur import _digits, month_range

ZERO = Decimal(0)
UNIFIED = ("pph23_jasa", "pph23_royalti", "pph4_2_sewa", "pph4_2_konstruksi", "pph4_2_konstr_265", "pph4_2_konstr_4",
    "pph4_2_konsultan", "pph4_2_konsultan_6")
# PPh 21 of non-employees: the new kind, plus "pph21" rows recorded from a bill or an expense before it existed.
NON_EMPLOYEE_SOURCES = ("bill_payment", "expense")
DEFAULT_CODES = {"pph21": "21-100-01", "pph4_2_sewa": "28-403-02"}
# Codes this page once prefilled wrongly, corrected when read (persewaan tanah dan/atau bangunan is 28-403-02).
CORRECTED_CODES = {("pph4_2_sewa", "28-403-01"): "28-403-02"}
KIND_LABELS = {code: label for code, label, _t, _r in WITHHOLDING_KINDS}
LIMITATION = ("Lembar kerja untuk template e-Bupot dari DJP, bukan file XML Coretax. Periksa lembar Periksa, salin "
    "ke template BPPU / BPMP terbaru dari Coretax, konversi, lalu impor di Coretax › e-Bupot. Belum diuji impor di "
    "Coretax.")


def settings_for(store):
    return BupotSettings.objects.get_or_create(store=store)[0]


def codes(store):
    """Kode Objek Pajak per kind: the company's own, else the default for kinds with only one object."""
    saved = {k: CORRECTED_CODES.get((k, v), v) for k, v in (settings_for(store).codes or {}).items() if v}
    return {**DEFAULT_CODES, **saved}


def save_codes(store, values, *, nitku=""):
    """``values`` {kind: code}. A code is NN-NNN-NN; empty clears it."""
    clean = {}
    for kind, code in values.items():
        code = (code or "").strip()
        if kind not in KIND_LABELS:
            continue
        if code and not _is_code(code):
            raise ValueError(f"Kode objek pajak “{code}” untuk {KIND_LABELS[kind]} harus berbentuk 24-104-01.")
        clean[kind] = code
    nitku = _digits(nitku)
    if nitku and len(nitku) != 22:
        raise ValueError("NITKU harus 22 digit (NPWP 16 digit + 6 digit tempat usaha).")
    row = settings_for(store)
    row.codes, row.nitku = clean, nitku
    row.save()
    return row


def _is_code(code):
    parts = code.split("-")
    return len(parts) == 3 and [len(p) for p in parts] == [2, 3, 2] and all(p.isdigit() for p in parts)


def nitku(store):
    from .services import tax_profile
    own = settings_for(store).nitku
    if own:
        return own
    npwp = _digits(tax_profile(store).npwp)
    return npwp + "000000" if len(npwp) == 16 else ""


@dataclass
class Slip:
    number: str
    date: datetime.date
    kind: str
    code: str
    payee: str
    tin: str               # 16-digit NPWP/NIK, or what was typed
    base: Decimal
    rate: Decimal
    amount: Decimal
    doc_type: str = ""
    doc_number: str = ""
    doc_date: datetime.date | None = None
    deposited: bool = False
    ntpn: str = ""
    problems: list = field(default_factory=list)


def _document(row):
    """The document the payment was for (Coretax asks for its type, number and date)."""
    if row.source_type == "bill_payment":
        payment = BillPayment.objects.filter(pk=row.source_id).select_related("bill").first()
        if payment:
            return "Invoice", payment.bill.number or str(payment.bill.pk)[:8], payment.bill.bill_date
    if row.source_type == "expense":
        expense = Expense.objects.filter(pk=row.source_id).first()
        if expense:
            return "Bukti Pembayaran", row.number, expense.date
    return "Bukti Pembayaran", row.number, row.date


def unified(store, year, month):
    """BPPU slips of the month: PPh 23 and 4(2)."""
    first, last = month_range(year, month)
    own = codes(store)
    out = []
    for row in Withholding.objects.filter(store=store, kind__in=UNIFIED, date__gte=first, date__lte=last
            ).select_related("deposit").order_by("date", "id"):
        doc_type, doc_number, doc_date = _document(row)
        tin = _digits(row.payee_npwp)
        slip = Slip(number=row.number, date=row.date, kind=row.kind, code=own.get(row.kind, ""),
            payee=row.payee_name, tin=tin, base=row.base, rate=row.rate, amount=row.amount, doc_type=doc_type,
            doc_number=doc_number, doc_date=doc_date, deposited=bool(row.deposit_id),
            ntpn=row.deposit.reference if row.deposit_id else "")
        if len(tin) == 15:
            slip.problems.append("NPWP 15 digit: Coretax memakai 16 digit (NIK, atau 0 + NPWP lama)")
        elif len(tin) != 16:
            slip.problems.append("NPWP/NIK penerima kosong atau bukan 16 digit: Coretax tidak membuat bukti potong "
                "tanpa NIK/NPWP (isi di halaman supplier)")
        if not slip.code:
            slip.problems.append(f"kode objek pajak untuk {KIND_LABELS[row.kind]} belum diisi")
        if not slip.deposited:
            slip.problems.append("belum disetor (setor sebelum tanggal 15 bulan berikutnya)")
        out.append(slip)
    return out


def non_residents(store, year, month):
    """BPNR slips of the month: PPh 26."""
    first, last = month_range(year, month)
    code = codes(store).get("pph26", "")
    out = []
    for row in Withholding.objects.filter(store=store, kind="pph26", date__gte=first, date__lte=last
            ).select_related("deposit").order_by("date", "id"):
        doc_type, doc_number, doc_date = _document(row)
        slip = Slip(number=row.number, date=row.date, kind=row.kind, code=code, payee=row.payee_name,
            tin=(row.payee_npwp or "").strip(), base=row.base, rate=row.rate, amount=row.amount, doc_type=doc_type,
            doc_number=doc_number, doc_date=doc_date, deposited=bool(row.deposit_id),
            ntpn=row.deposit.reference if row.deposit_id else "")
        slip.country = row.payee_country
        if not row.payee_country:
            slip.problems.append("negara penerima belum diisi (halaman supplier)")
        if not slip.tin:
            slip.problems.append("TIN penerima di luar negeri belum diisi (halaman supplier)")
        if row.rate < 20:
            slip.problems.append(f"tarif {row.rate:g}% di bawah 20%: lampirkan Form DGT penerima yang berlaku")
        if not code:
            slip.problems.append("kode objek pajak PPh 26 belum diisi")
        if not slip.deposited:
            slip.problems.append("belum disetor (setor sebelum tanggal 15 bulan berikutnya)")
        out.append(slip)
    return out


def non_employees(store, year, month):
    """BP21 slips of the month: PPh 21 held back from a person who is not an employee. ``base`` is the gross; the
    DPP on the slip is half of it (``slip.dpp``)."""
    from django.db.models import Q
    first, last = month_range(year, month)
    code = codes(store).get("pph21_bukan_pegawai", "")
    out = []
    for row in Withholding.objects.filter(Q(kind="pph21_bukan_pegawai") | Q(kind="pph21",
            source_type__in=NON_EMPLOYEE_SOURCES), store=store, date__gte=first, date__lte=last
            ).select_related("deposit").order_by("date", "id"):
        doc_type, doc_number, doc_date = _document(row)
        tin = _digits(row.payee_npwp)
        slip = Slip(number=row.number, date=row.date, kind=row.kind, code=code, payee=row.payee_name, tin=tin,
            base=row.base, rate=row.rate, amount=row.amount, doc_type=doc_type, doc_number=doc_number,
            doc_date=doc_date, deposited=bool(row.deposit_id), ntpn=row.deposit.reference if row.deposit_id else "")
        slip.dpp = (row.base / 2).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        if row.kind == "pph21":
            slip.problems.append(f"dicatat dengan tarif tetap {row.rate:g}% sebelum aturan 50% × tarif Pasal 17 "
                "dipakai: periksa jumlahnya sebelum diunggah")
        if len(tin) != 16:
            slip.problems.append("NIK/NPWP penerima belum 16 digit (isi di halaman supplier)")
        if not code:
            slip.problems.append("kode objek pajak PPh 21 bukan pegawai belum diisi (mis. 21-100-07 tenaga ahli)")
        if not slip.deposited:
            slip.problems.append("belum disetor (setor sebelum tanggal 15 bulan berikutnya)")
        out.append(slip)
    return out


def monthly_employees(store, year, month):
    """BPMP slips: PPh 21 of each employee on the month's posted payroll. The last month of the year (December, or the
    month an employee leaves: recalculated with Pasal 17, method ``annual``) is not a BPMP in Coretax: it goes on
    the 1721-A1 (BPA1), so those lines are left out here."""
    code = codes(store).get("pph21", "")
    period = datetime.date(year, month, 1)
    out = []
    lines = PayrollLine.objects.filter(run__store=store, run__period=period,
        run__status__in=[PayrollRun.POSTED, PayrollRun.PAID]).exclude(pph21_method="annual").select_related(
        "employee", "run")
    held = {w.source_id: w for w in Withholding.objects.filter(store=store, kind="pph21",
        source_type="payroll_line").select_related("deposit")}
    for line in lines:
        employee, row = line.employee, held.get(str(line.pk))
        tin = _digits(employee.nik) or _digits(employee.npwp)
        slip = Slip(number=row.number if row else "", date=line.run.posted_on or period, kind="pph21", code=code,
            payee=employee.name, tin=tin, base=line.pph21_base, rate=line.pph21_rate, amount=line.pph21,
            doc_type="Penggajian", doc_number=line.run.number or f"{period:%m/%Y}", doc_date=line.run.posted_on,
            deposited=bool(row and row.deposit_id), ntpn=row.deposit.reference if row and row.deposit_id else "")
        slip.ptkp = employee.ptkp_status
        slip.method = {"ter": "TER", "manual": "Tarif manual", "annual": "Pasal 17 (masa terakhir)"}.get(
            line.pph21_method, line.pph21_method)
        if len(tin) != 16:
            slip.problems.append("NIK karyawan belum 16 digit")
        if not code:
            slip.problems.append("kode objek pajak PPh 21 belum diisi")
        if line.pph21 and not slip.deposited:
            slip.problems.append("belum disetor")
        out.append(slip)
    return out


def problems(slips):
    return [(slip.number or slip.payee, text) for slip in slips for text in slip.problems]


def a1(store, employee, year):
    """1721-A1 for one employee and year, from the year's payroll lines in runs that stand. ``None`` without any."""
    lines = list(PayrollLine.objects.filter(employee=employee, run__store=store, run__period__year=year,
        run__status__in=[PayrollRun.POSTED, PayrollRun.PAID]).select_related("run").order_by("run__period"))
    if not lines:
        return None
    salary = sum((line.salary for line in lines), ZERO)
    allowance = sum((line.allowance for line in lines), ZERO)
    extra = sum((line.extra for line in lines), ZERO)
    premiums = sum((line.bpjs_taxable for line in lines), ZERO)
    gross = salary + allowance + extra + premiums
    months = len(lines)
    job_cost = min((gross * JOB_COST_RATE / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP), JOB_COST_MONTHLY_CAP * months)
    pension = sum((line.pension_employee for line in lines), ZERO)
    net = gross - job_cost - pension
    allowance_ptkp = ptkp(employee.ptkp_status)
    pkp = max(net - allowance_ptkp, ZERO) // 1000 * 1000
    from apps.accounting.pph21 import pasal_17
    tax = pasal_17(pkp)
    withheld = sum((line.pph21 for line in lines), ZERO)
    first, last = lines[0].run.period, lines[-1].run.period
    return {"employee": employee, "year": year, "first_month": first.month, "last_month": last.month,
        "months": months, "salary": salary, "allowance": allowance, "extra": extra, "premiums": premiums,
        "gross": gross, "job_cost": job_cost, "pension": pension, "net": net, "ptkp": allowance_ptkp,
        "ptkp_status": employee.ptkp_status, "pkp": pkp, "tax": tax, "withheld": withheld,
        "difference": tax - withheld, "lines": lines}


def a1_employees(store, year):
    from apps.accounting.models import Employee
    ids = PayrollLine.objects.filter(run__store=store, run__period__year=year,
        run__status__in=[PayrollRun.POSTED, PayrollRun.PAID]).values_list("employee_id", flat=True)
    return Employee.objects.filter(store=store, pk__in=set(ids)).order_by("name")


BPPU_HEAD = ["No", "Masa Pajak", "Tahun Pajak", "NPWP/NIK Penerima", "Nama Penerima", "NITKU Pemotong",
    "Kode Objek Pajak", "Jenis", "DPP", "Tarif (%)", "PPh Dipotong", "Jenis Dokumen", "Nomor Dokumen",
    "Tanggal Dokumen", "Tanggal Pemotongan", "No. Bukti Potong (aplikasi)", "Disetor", "NTPN"]
BPNR_HEAD = ["No", "Masa Pajak", "Tahun Pajak", "TIN Penerima", "Nama Penerima", "Negara", "NITKU Pemotong",
    "Kode Objek Pajak", "DPP", "Tarif (%)", "PPh 26 Dipotong", "Form DGT", "Jenis Dokumen", "Nomor Dokumen",
    "Tanggal Dokumen", "Tanggal Pemotongan", "No. Bukti Potong (aplikasi)", "Disetor", "NTPN"]
BP21_HEAD = ["No", "Masa Pajak", "Tahun Pajak", "NIK/NPWP Penerima", "Nama Penerima", "NITKU Pemotong",
    "Kode Objek Pajak", "Penghasilan Bruto", "DPP (50% bruto)", "Tarif efektif atas bruto (%)", "PPh 21 Dipotong",
    "Jenis Dokumen", "Nomor Dokumen", "Tanggal Dokumen", "Tanggal Pemotongan", "No. Bukti Potong (aplikasi)",
    "Disetor", "NTPN"]
BPMP_HEAD = ["No", "Masa Pajak", "Tahun Pajak", "NIK Pegawai", "Nama Pegawai", "Status PTKP", "NITKU Pemotong",
    "Kode Objek Pajak", "Penghasilan Bruto", "Metode", "Tarif (%)", "PPh 21 Dipotong", "Tanggal Pemotongan",
    "Disetor", "NTPN"]


def workbook(store, year, month):
    """One Excel with BPPU, BPMP, BP21, BPNR and Periksa sheets. ``(workbook, count)``."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    own_nitku = nitku(store)
    bppu, bpmp = unified(store, year, month), monthly_employees(store, year, month)
    bpnr, bp21 = non_residents(store, year, month), non_employees(store, year, month)
    book = Workbook()
    sheet = book.active
    sheet.title = "BPPU"
    sheet.append(BPPU_HEAD)
    for number, s in enumerate(bppu, start=1):
        sheet.append([number, month, year, s.tin, s.payee, own_nitku, s.code, KIND_LABELS[s.kind], s.base, s.rate,
            s.amount, s.doc_type, s.doc_number, s.doc_date, s.date, s.number, "Ya" if s.deposited else "Belum",
            s.ntpn])
    sheet2 = book.create_sheet("BPMP")
    sheet2.append(BPMP_HEAD)
    for number, s in enumerate(bpmp, start=1):
        sheet2.append([number, month, year, s.tin, s.payee, s.ptkp, own_nitku, s.code, s.base, s.method, s.rate,
            s.amount, s.date, "Ya" if s.deposited else "Belum", s.ntpn])
    sheet4 = book.create_sheet("BP21")
    sheet4.append(BP21_HEAD)
    for number, s in enumerate(bp21, start=1):
        sheet4.append([number, month, year, s.tin, s.payee, own_nitku, s.code, s.base, s.dpp, s.rate, s.amount,
            s.doc_type, s.doc_number, s.doc_date, s.date, s.number, "Ya" if s.deposited else "Belum", s.ntpn])
    sheet3 = book.create_sheet("BPNR")
    sheet3.append(BPNR_HEAD)
    for number, s in enumerate(bpnr, start=1):
        sheet3.append([number, month, year, s.tin, s.payee, s.country, own_nitku, s.code, s.base, s.rate, s.amount,
            "Ya" if s.rate < 20 else "Tidak", s.doc_type, s.doc_number, s.doc_date, s.date, s.number,
            "Ya" if s.deposited else "Belum", s.ntpn])
    check = book.create_sheet("Periksa")
    check.append(["Bukti potong", "Yang perlu dilengkapi sebelum diunggah"])
    if not own_nitku:
        check.append(["Perusahaan", "NPWP perusahaan / NITKU belum diisi (Pajak › PPh dipotong › Kode objek pajak)"])
    for who, text in problems(bppu + bpmp + bp21 + bpnr):
        check.append([who, text])
    check.append([])
    check.append(["", LIMITATION])
    for ws in (sheet, sheet2, sheet4, sheet3, check):
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for column in ws.columns:
            letter = column[0].column_letter
            ws.column_dimensions[letter].width = max(12, min(48, max(len(str(c.value or "")) for c in column) + 2))
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value, datetime.date):
                    cell.number_format = "DD/MM/YYYY"
                elif isinstance(cell.value, Decimal):
                    cell.number_format = "#,##0"
    return book, len(bppu) + len(bpmp) + len(bp21) + len(bpnr)
