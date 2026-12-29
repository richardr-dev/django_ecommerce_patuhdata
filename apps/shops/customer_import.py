"""Bring customers over from another system (Accurate, Excel...): one row per customer.

Columns of the template: nomor_pelanggan, nama, perusahaan, telepon, email, alamat, npwp,
termin_hari, batas_kredit, tag. ``nomor_pelanggan`` is the customer's number in the old system;
left empty, the system makes a unique one (PLG-00001...). A customer already in the books (same
number, else same phone in any spelling, else same name and address: ``customer_match``) is updated, never doubled.

The page works in two steps. ``check`` says for every row what saving would do (new, updated with what changes, or
what is wrong) and writes nothing; the person corrects rows on the screen. ``import_customers`` saves with the same
``plan``, so the check and the saved result cannot differ. One bad row stops the whole import: nothing is half done."""
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.db import transaction

from apps.tax.services import normalize_npwp

from .currency import angka
from .customer_edit import check_email
from .customer_match import Matcher, phone_key
from .models import Customer
from .tabular import RowProblems


def _amount(text):
    text = (text or "").replace("Rp", "").replace(" ", "")
    if not text:
        return None
    if "," in text:                      # 1.250.000,00
        text = text.replace(".", "").replace(",", ".")
    elif text.count(".") > 1 or re.fullmatch(r"\d{1,3}(\.\d{3})+", text):   # 1.250.000
        text = text.replace(".", "")
    return Decimal(text)


# The same file may come straight from Accurate ("Template Impor Pelanggan"): its headers are read too.
ACCURATE = {"id pelanggan": "nomor_pelanggan", "handphone": "telepon", "no. telp. bisnis": "_telp_bisnis",
            "nomor wajib pajak": "npwp", "jumlah limit piutang": "batas_kredit", "syarat pembayaran": "termin_hari",
            "alamat penagihan": "alamat", "kategori": "_kategori", "kota": "_kota", "provinsi": "_provinsi"}


def from_accurate(row):
    """Our columns from a row that may use Accurate's headers; ours win when both exist."""
    row = dict(row)
    for old, new in ACCURATE.items():
        if row.get(old) and not row.get(new):
            row[new] = row[old]
    row.setdefault("nama", "")
    if not row.get("telepon") and row.get("_telp_bisnis"):
        row["telepon"] = row["_telp_bisnis"]
    if row.get("_kota") or row.get("_provinsi"):
        row["alamat"] = ", ".join(x for x in (row.get("alamat"), row.get("_kota"), row.get("_provinsi")) if x)
    if row.get("_kategori") and row["_kategori"].lower() != "umum" and not row.get("tag"):
        row["tag"] = row["_kategori"]
    if row.get("termin_hari") and not re.search(r"\d", row["termin_hari"]):
        row["termin_hari"] = ""          # "C.O.D" and the like carry no number of days
    return row


COLUMNS = ("nomor_pelanggan", "nama", "perusahaan", "telepon", "email", "alamat", "npwp", "termin_hari",
           "batas_kredit", "tag")
SAVED = {"name": "nama", "company_name": "perusahaan", "email": "email", "address": "alamat", "npwp": "npwp",
         "payment_terms_days": "termin_hari", "credit_limit": "batas_kredit", "tags": "tag"}


def clean_rows(rows, numbers=None):
    """The file's rows as the check screen holds them: the template's columns plus ``baris``, the line in the file."""
    out = []
    for index, raw in enumerate(rows):
        row = from_accurate(raw)
        out.append({"baris": numbers[index] if numbers else index + 2,
                    **{column: str(row.get(column) or "").strip() for column in COLUMNS}})
    return out


def _read(row, seen_code, seen_phone):
    """One row as values to save. Raises ValueError (without the row number)."""
    number = row["baris"]
    code = row["nomor_pelanggan"][:80]
    phone = re.sub(r"[^\d+]", "", row["telepon"])[:30]
    for key, shown, seen, label in ((code, code, seen_code, "Nomor pelanggan"),
            (phone_key(phone) or phone, phone, seen_phone, "Telepon")):
        if key:
            if key in seen:
                raise ValueError(f"{label} {shown} sudah muncul di baris {seen[key]}.")
            seen[key] = number
    name = row["nama"][:120]
    if not name:
        raise ValueError("kolom nama kosong. Isi nama pelanggan, atau hapus baris ini.")
    npwp = normalize_npwp(row["npwp"])
    email = check_email(row["email"])
    days = re.sub(r"\D", "", row["termin_hari"])
    if days and int(days) > 365:
        raise ValueError("termin_hari paling lama 365 hari.")
    try:
        limit = _amount(row["batas_kredit"])
        if limit is not None and not limit.is_finite():
            raise InvalidOperation
    except InvalidOperation:
        raise ValueError(f"batas_kredit “{row['batas_kredit']}” bukan angka. Tulis angkanya saja, mis. 5000000 atau "
            "5.000.000.") from None
    if limit is not None and (limit < 0 or limit >= 10 ** 13):
        raise ValueError("batas_kredit tidak boleh minus atau sebesar itu.")
    return {"number": number, "code": code, "phone": phone, "name": name, "company_name": row["perusahaan"][:160],
        "email": email, "address": row["alamat"], "npwp": npwp,
        "payment_terms_days": int(days) if days else None, "credit_limit": limit, "tags": row["tag"][:300]}


def read(rows):
    """``[(row, values or None, problem)]`` for every row."""
    seen_code, seen_phone, out = {}, {}, []
    for row in rows:
        try:
            out.append((row, _read(row, seen_code, seen_phone), ""))
        except ValueError as error:
            out.append((row, None, str(error)))
    return out


def parse(rows):
    """All rows as values, or ``RowProblems`` naming every row that is wrong. ``rows`` come from ``clean_rows``, or are the file's own."""
    if rows and "baris" not in rows[0]:
        rows = clean_rows(rows)
    found = read(rows)
    problems = [f"Baris {row['baris']}: {problem}" for row, _values, problem in found if problem]
    if problems:
        raise RowProblems(problems)
    return [values for _row, values, _problem in found]


def _next_code(store, taken=()):
    used = {*Customer.objects.filter(store=store, customer_code__startswith="PLG-")
            .values_list("customer_code", flat=True), *taken}
    highest = max([int(c[4:]) for c in used if c.startswith("PLG-") and c[4:].isdigit()] or [0])
    while True:
        highest += 1
        yield f"PLG-{highest:05d}"


@dataclass
class Planned:
    values: dict
    customer: Customer                                 # with the row's values set on it, not saved
    new: bool
    before: dict = field(default_factory=dict)         # {column of the template: the value it replaces}
    notes: list = field(default_factory=list)          # what the row says and this import leaves alone
    credit: Decimal | None = None                      # a credit limit another person has to approve


def _text(key, value):
    if value in (None, ""):
        return ""
    return angka(value) if key == "credit_limit" else str(value)


def plan(store, parsed, *, actor=None, may_credit=True, file_name=""):
    """What saving these rows would do, one ``Planned`` per row, in order. Writes nothing."""
    from apps.tax.credit_limit import needs_approval
    known = list(Customer.objects.filter(store=store).order_by("pk"))
    by_code = {c.customer_code: c for c in known if c.customer_code}
    exact = {c.phone: c for c in known if c.phone}     # a short number (021-555) has no phone_key
    matcher = Matcher(store, known)
    codes = _next_code(store, {row["code"] for row in parsed})
    out = []
    for row in parsed:
        found = (by_code.get(row["code"]) if row["code"] else None) or exact.get(row["phone"]) or matcher.find(
            row["name"], row["phone"], row["address"], by_name=False)
        if found is None:
            customer = Customer(store=store, customer_code=row["code"] or next(codes), phone=row["phone"],
                status=Customer.STATUS_ACTIVE, source=Customer.SOURCE_IMPORT, source_note=file_name[:160],
                **{key: "" if row[key] is None and key not in ("payment_terms_days", "credit_limit") else row[key]
                   for key in SAVED})
            item = Planned(row, customer, True)
        else:
            item = Planned(row, found, False)
            for key, column in SAVED.items():
                value, old = row[key], getattr(found, key)
                if value in ("", None) or value == old:   # an empty cell keeps what is already saved
                    continue
                if key == "credit_limit" and not may_credit:
                    item.notes.append("Batas kredit tidak diubah: peran Anda tidak boleh mengaturnya.")
                    continue
                if key == "credit_limit" and actor is not None and needs_approval(store, old, value, actor):
                    item.notes.append("Kenaikan batas kredit diajukan ke menu Persetujuan.")
                    item.credit = value
                    continue
                item.before[column] = _text(key, old)
                setattr(found, key, value)
            phone, key = row["phone"], phone_key(row["phone"])
            if phone and phone != found.phone and not (key and key == phone_key(found.phone)):
                holder = exact.get(phone) or (matcher.by_phone.get(key) if key else None)
                if holder is not None and holder is not found:
                    item.notes.append(f"Telepon tidak diubah: {phone} sudah dipakai {holder.name}.")
                else:
                    item.before["telepon"] = found.phone
                    exact.pop(found.phone, None)
                    if matcher.by_phone.get(phone_key(found.phone)) is found:
                        del matcher.by_phone[phone_key(found.phone)]
                    found.phone = phone
            if row["code"] and row["code"] != found.customer_code:
                if found.customer_code:
                    item.notes.append(f"Nomor pelanggan tetap {found.customer_code}.")
                else:
                    item.before["nomor_pelanggan"] = ""
                    found.customer_code = row["code"]
        customer = item.customer
        by_code[customer.customer_code] = customer
        if customer.phone:
            exact[customer.phone] = customer
        matcher.add(customer)
        out.append(item)
    return out


def check(store, rows, **options):
    """The check screen: ``[{status, problem, before, notes, code, customer}]``, one per row. Writes nothing."""
    found = read(rows)
    planned = iter(plan(store, [values for _r, values, _p in found if values], **options))
    lines, out = {}, []
    for row, values, problem in found:
        if values is None:
            out.append({"status": "salah", "problem": problem[:1].upper() + problem[1:]})
            continue
        item = next(planned)
        pk = item.customer.pk
        out.append({"status": "baru" if item.new else "ubah" if item.before or item.credit is not None else "sama",
            "before": item.before, "notes": item.notes, "code": item.customer.customer_code,
            "twin": lines.get(pk, 0), "customer": "" if item.new or pk in lines else str(pk)})
        if item.new:
            lines[pk] = row["baris"]
    return out


@transaction.atomic
def import_customers(store, parsed, *, actor=None, may_credit=True, file_name=""):
    """Create or update customers. Returns ``(created, updated)``."""
    from apps.tax.credit_limit import submit_raise
    created = updated = 0
    planned = plan(store, parsed, actor=actor, may_credit=may_credit, file_name=file_name)
    for item in planned:
        item.customer.save()
        created, updated = created + item.new, updated + (not item.new)
    for item in planned:
        if item.credit is not None:
            submit_raise(store, item.customer, item.credit, actor)
    return created, updated
