"""Papan pajak grup: every company a person keeps the books of against every tax duty of one month, so nobody opens the
companies one by one. A cell is the duty as ``tax_calendar.obligations`` gives it (status, amount, NTPN / BPE) and links
to that company's own worksheet. Beside it: what still stops the month's Coretax worksheets (a faktur without a 16-digit
NPWP, a bukti potong without its Kode Objek Pajak), and the company's own duties. Reads only."""
from apps.billing.modules import full_books

from . import compliance, ebupot, faktur, tax_calendar
from .services import tax_profile

COLUMNS = [("pph_deposit", "Setor PPh dipotong"), ("pph_report", "Lapor PPh Unifikasi"), ("pph_final", "PPh Final UMKM"),
    ("pph25", "PPh 25"), ("ppn", "SPT Masa PPN"), ("spt_tahunan", "SPT Tahunan")]


def coretax_problems(store, year, month, profile=None):
    """``[(what, how many, route)]`` to correct before the worksheets of the activity month go to Coretax."""
    found = []
    if (profile or tax_profile(store)).is_pkp:
        count = len({number for number, _text in faktur.rows(store, year, month)["problems"]})
        if count:
            found.append((f"{count} faktur keluaran", "merchant-spt-ppn"))
    slips = [slip for part in (ebupot.unified, ebupot.non_residents, ebupot.non_employees, ebupot.monthly_employees)
        for slip in part(store, year, month)]
    # "belum disetor" is the deposit duty beside it, not something wrong with the slip.
    count = sum(1 for slip in slips if any(not p.startswith("belum disetor") for p in slip.problems))
    if count:
        found.append((f"{count} bukti potong", "merchant-ebupot"))
    return found


def row(store, year, month, today):
    from apps.accounting.models import LedgerLock
    duties = tax_calendar.obligations(store, year, month, today)
    by_kind = {}
    for duty in duties:
        by_kind.setdefault(duty["code"].split(":")[0], []).append(duty)
    activity = tax_calendar._prev(year, month)
    own = compliance.month_rows(store, year, month, today)
    lock = LedgerLock.objects.filter(store=store).first()
    everything = duties + own
    return {"store": store, "profile": tax_profile(store), "cells": [by_kind.get(key, []) for key, _name in COLUMNS],
        "own": own, "problems": coretax_problems(store, *activity), "locked_through": lock.locked_through if lock else None,
        "late": sum(1 for d in everything if d["status"] == "overdue"),
        "soon": sum(1 for d in everything if d["status"] == "soon"),
        "open": sum(1 for d in everything if d["status"] != "done"), "total": len(everything)}


def build(stores, year, month, today):
    """The caller holds ``rls.companies`` over ``stores``. A Starter company has no tax pages, so it is only named."""
    open_to = [s for s in stores if full_books(s)]
    rows = sorted((row(s, year, month, today) for s in open_to), key=lambda r: (-r["late"], -r["soon"], -r["open"],
        r["store"].name.casefold()))
    used = [i for i in range(len(COLUMNS)) if any(r["cells"][i] for r in rows)]
    for r in rows:
        r["cells"] = [r["cells"][i] for i in used]
    done = sum(r["total"] - r["open"] for r in rows)
    return {"rows": rows, "columns": [COLUMNS[i][1] for i in used], "activity": tax_calendar._prev(year, month),
        "starter": [s for s in stores if not full_books(s)],
        "totals": {"companies": len(rows), "late": sum(r["late"] for r in rows), "soon": sum(r["soon"] for r in rows),
            "done": done, "total": sum(r["total"] for r in rows), "fix": sum(1 for r in rows if r["problems"])}}
