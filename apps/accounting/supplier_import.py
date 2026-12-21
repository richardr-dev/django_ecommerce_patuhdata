"""Bring suppliers over from another system (Accurate, Excel...): one row per supplier.

Columns of the template: kode_supplier, nama, kontak, telepon, email, alamat, npwp, termin_hari, catatan.
``kode_supplier`` is the supplier's number in the old system (Accurate "V.00001"); imported purchase bills name their
supplier by it. A supplier already here (same code, else same name) is updated, never doubled; an empty cell keeps
what is saved. All rows are checked first; one bad row stops the whole import."""
import re

from django.db import transaction

from apps.shops.tabular import RowProblems
from apps.tax.services import normalize_npwp

from .models import Supplier

COLUMNS = ["kode_supplier", "nama", "kontak", "telepon", "email", "alamat", "npwp", "termin_hari", "catatan"]
SAMPLE = [
    ["V.00001", "PT Sumber Kulit Jaya", "Pak Hendra", "0215551234", "order@sumberkulit.co.id",
     "Jl. Industri 8, Tangerang", "0123456789012345", "30", "Bahan kulit"],
    ["V.00002", "CV Kardus Makmur", "", "081311112222", "", "Jl. Raya Bogor 21, Depok", "", "14", "Kemasan"],
]
# The same columns under the names Indonesian sheets and Accurate's vendor list use; ours win when both exist.
ALIASES = {
    "kode_supplier": ("kode supplier", "kode pemasok", "id pemasok", "no. pemasok", "nomor pemasok", "vendor no",
                      "id vendor", "kode vendor", "supplier code", "code"),
    "nama": ("nama supplier", "nama pemasok", "name", "vendor name", "supplier"),
    "kontak": ("contact", "nama kontak", "kontak person"),
    "telepon": ("handphone", "no. telp. bisnis", "phone", "no. hp", "no hp", "telp"),
    "alamat": ("alamat penagihan", "address", "alamat pemasok"),
    "npwp": ("nomor wajib pajak", "tax id"),
    "termin_hari": ("syarat pembayaran", "termin", "payment terms", "termin pembayaran"),
    "catatan": ("keterangan", "notes", "note"),
    "_kota": ("kota", "city"),
    "_provinsi": ("provinsi", "province"),
}


def normalise(row):
    row = dict(row)
    for ours, names in ALIASES.items():
        if not row.get(ours):
            found = next((row[name] for name in names if row.get(name)), "")
            if found:
                row[ours] = found
    if row.get("_kota") or row.get("_provinsi"):
        row["alamat"] = ", ".join(x for x in (row.get("alamat"), row.get("_kota"), row.get("_provinsi")) if x)
    return row


def parse(rows):
    parsed, seen_code, seen_name = [], {}, {}
    problems = []
    for number, row in enumerate((normalise(r) for r in rows), 2):
        try:
            name = (row.get("nama") or "").strip()[:160]
            if not name:
                raise ValueError(f"Baris {number}: kolom nama kosong. Isi nama supplier, atau hapus baris ini.")
            code = (row.get("kode_supplier") or "").strip()[:40]
            for key, seen, label in ((code.lower(), seen_code, f"Kode {code}"), (name.lower(), seen_name, f"Nama {name}")):
                if key:
                    if key in seen:
                        raise ValueError(f"Baris {number}: {label} sudah muncul di baris {seen[key]}.")
                    seen[key] = number
            try:
                npwp = normalize_npwp(row.get("npwp", "") or "")
            except ValueError as error:
                raise ValueError(f"Baris {number}: {error}") from None
            days = re.sub(r"\D", "", row.get("termin_hari", "") or "")
            if days and int(days) > 365:
                raise ValueError(f"Baris {number}: termin_hari paling lama 365 hari.")
            parsed.append({"number": number, "code": code, "name": name,
                "contact": (row.get("kontak") or "").strip()[:120],
                "phone": re.sub(r"[^\d+]", "", row.get("telepon", "") or "")[:30],
                "email": (row.get("email") or "").strip()[:254], "address": (row.get("alamat") or "").strip(),
                "npwp": npwp, "payment_terms_days": int(days) if days else None,
                "notes": (row.get("catatan") or "").strip()})
        except ValueError as error:
            problems.append(str(error))
    if problems:
        raise RowProblems(problems)
    return parsed


@transaction.atomic
def import_suppliers(store, parsed):
    """Create or update suppliers. Returns ``(created, updated)``."""
    suppliers = list(Supplier.objects.filter(store=store))
    by_code = {s.code.lower(): s for s in suppliers if s.code}
    by_name = {s.name.lower(): s for s in suppliers}
    created = updated = 0
    for row in parsed:
        supplier = (by_code.get(row["code"].lower()) if row["code"] else None) or by_name.get(row["name"].lower())
        fields = {key: row[key] for key in ("contact", "phone", "email", "address", "npwp", "payment_terms_days",
            "notes")}
        if supplier is None:
            supplier = Supplier.objects.create(store=store, name=row["name"], code=row["code"],
                **{key: ("" if value is None and key != "payment_terms_days" else value) for key, value in fields.items()})
            created += 1
        else:
            for key, value in fields.items():
                if value not in ("", None):   # an empty cell keeps what is already saved
                    setattr(supplier, key, value)
            if row["code"]:
                supplier.code = row["code"]
            if row["name"] != supplier.name and not Supplier.objects.filter(store=store, name__iexact=row["name"]).exclude(
                    pk=supplier.pk).exists():
                supplier.name = row["name"]
            supplier.save()
            updated += 1
        if supplier.code:
            by_code[supplier.code.lower()] = supplier
        by_name[supplier.name.lower()] = supplier
    return created, updated
