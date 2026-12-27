"""Laporan keuangan lengkap: the full set of annual financial statements in the layout of a listed company's report
(laporan posisi keuangan with current / non-current classification, laba rugi by function with penghasilan
komprehensif lain, perubahan ekuitas, arus kas by the direct method, and numbered notes), two years side by side,
plus an internal review appendix (``review``) of every check and tie behind the figures.

It is a draft for the company's accountant and its auditor, never an audit: an opinion on financial statements is
issued only by a registered public accounting firm (KAP), so the pack says "belum diaudit" on every page and lists
what the accountant still has to add before it is issued.

Everything is read from the ledger and the documents dated up to 31 December of the year (receivables, payables,
loans, assets and prepaid items as they stood on that day, not as they stand today), with the same services as the
screens, so the pack cannot disagree with the books."""
import datetime
from collections import OrderedDict
from decimal import Decimal

from django.db.models import Q, Sum

from apps.shops.dates import local_day

from . import assets as asset_service
from . import reports
from .adjustments import amortized
from .ledger import account_balances, chart_of_accounts
from .models import Bill, FixedAsset, JournalEntry, Loan, PrepaidExpense

ZERO = Decimal(0)

FRAMEWORKS = {
    "sakep": ("Standar Akuntansi Keuangan Entitas Privat (SAK EP)",
        ("Laporan keuangan disusun sesuai dengan Standar Akuntansi Keuangan Entitas Privat (SAK EP) yang diterbitkan "
        "Dewan Standar Akuntansi Keuangan Ikatan Akuntan Indonesia.")),
    "sak": ("Standar Akuntansi Keuangan di Indonesia",
        ("Laporan keuangan disusun sesuai dengan Standar Akuntansi Keuangan di Indonesia, yang mencakup Pernyataan dan "
        "Interpretasi yang diterbitkan Dewan Standar Akuntansi Keuangan Ikatan Akuntan Indonesia, dengan penyajian "
        "mengikuti PSAK 201 Penyajian Laporan Keuangan.")),
}

# Statement captions, in the order a listed company presents them. Each account code maps to one caption.
CURRENT_ASSETS = [("cash", "Kas dan setara kas"), ("receivables", "Piutang usaha - neto"),
    ("other_receivables", "Piutang lain-lain"), ("inventory", "Persediaan"),
    ("prepaid_tax", "Pajak dibayar di muka"), ("prepaid", "Biaya dibayar di muka"),
    ("other_current_assets", "Aset lancar lainnya")]
NONCURRENT_ASSETS = [("fixed", "Aset tetap - neto"), ("other_noncurrent_assets", "Aset tidak lancar lainnya")]
CURRENT_LIABILITIES = [("payables", "Utang usaha"), ("taxes", "Utang pajak"),
    ("accrued", "Beban masih harus dibayar"), ("advances", "Uang muka pelanggan"),
    ("other_payables", "Utang lain-lain"), ("loans_current", "Pinjaman bank jangka pendek dan bagian lancar")]
NONCURRENT_LIABILITIES = [("loans_noncurrent", "Pinjaman bank jangka panjang - setelah dikurangi bagian lancar")]

SELLING = ("61", "64", "6700", "6250")       # marketplace & gateway fees, ads, shipping out, samples


def _asset_caption(code):
    if "1100" <= code <= "1199":
        return "cash"
    if code in ("1250", "1255"):
        return "receivables"
    if code.startswith(("12", "13")):
        return "other_receivables"
    if code.startswith("14"):
        return "inventory"
    if code in ("1500", "1520", "1525") or code.startswith("15") and code < "1550":
        return "prepaid_tax"
    if code.startswith("155"):
        return "prepaid"
    if code.startswith("16") and code != "1650":      # 1650: an investment in a subsidiary, not a fixed asset
        return "fixed"
    return "other_current_assets" if code < "1600" else "other_noncurrent_assets"


def _liability_caption(code):
    if code in ("2300", "2350"):
        return "payables"
    if code.startswith("21") and code not in ("2160", "2170"):
        return "taxes"
    if code in ("2160", "2170", "2310"):
        return "accrued"
    if code == "2400":
        return "advances"
    if code.startswith("25"):
        return "loans"
    return "other_payables"


def _pl_caption(account):
    code = account.code
    if account.type == "revenue":
        return "revenue" if code.startswith("4") else "other_income"
    if code.startswith("5"):
        return "cogs"
    if code == "6990":
        return "final_tax"
    if code == "8200":
        return "finance_cost"
    if code == "9100":
        return "income_tax"
    if code.startswith(("8", "9")):
        return "other_expense"
    if code.startswith(SELLING):
        return "selling"
    return "admin"


def _balances(store, *, start=None, end=None):
    return [a for a in account_balances(store, start=start, end=end, exclude_closing=True) if a.balance]


# ---------------------------------------------------------------------------
# Documents as they stood on a day
# ---------------------------------------------------------------------------

def receivables_at(store, day):
    """Open sales invoices on ``day``: what each customer owed then, by age."""
    from apps.tax.models import CreditNote, Invoice
    rows = OrderedDict()
    invoices = (Invoice.objects.filter(store=store, issued_on__lte=day).exclude(status__in=[Invoice.STATUS_VOID,
        Invoice.STATUS_DRAFT]).select_related("order__customer").prefetch_related("payments", "credit_notes"))
    for invoice in invoices:
        paid = sum((p.amount for p in invoice.payments.all() if p.paid_on <= day), ZERO)
        credited = sum((n.applied for n in invoice.credit_notes.all()
            if n.status != CreditNote.STATUS_VOID and n.issued_on <= day), ZERO)
        due = invoice.total - paid - credited
        if due <= 0:
            continue
        customer = invoice.order.customer if invoice.order_id and invoice.order.customer_id else None
        name = customer.name if customer else invoice.buyer_name
        row = rows.setdefault(name, {"name": name, "total": ZERO, **{k: ZERO for k, _ in AGES}})
        row[_age(invoice.due_date or invoice.issued_on, day)] += due
        row["total"] += due
    return _aged(rows)


def payables_at(store, day):
    """Open supplier bills on ``day``."""
    rows = OrderedDict()
    for bill in (Bill.objects.filter(store=store, bill_date__lte=day).exclude(status__in=["void", "draft"])
            .select_related("supplier").prefetch_related("payments", "debit_notes")):
        paid = sum((p.amount for p in bill.payments.all() if p.paid_on <= day), ZERO)
        noted = sum((n.total for n in bill.debit_notes.all() if n.status == "issued" and n.note_date <= day), ZERO)
        due = bill.total - paid - noted
        if due <= 0:
            continue
        row = rows.setdefault(bill.supplier.name, {"name": bill.supplier.name, "total": ZERO,
            **{k: ZERO for k, _ in AGES}})
        row[_age(bill.due_date or bill.bill_date, day)] += due
        row["total"] += due
    return _aged(rows)


AGES = [("current", "Belum jatuh tempo"), ("d30", "1-30 hari"), ("d60", "31-60 hari"), ("d90", "61-90 hari"),
    ("over", "Lebih dari 90 hari")]


def _age(due, day):
    late = (day - due).days
    return "current" if late <= 0 else "d30" if late <= 30 else "d60" if late <= 60 else "d90" if late <= 90 \
        else "over"


def _aged(rows):
    ordered = sorted(rows.values(), key=lambda r: -r["total"])
    totals = {k: sum((r[k] for r in ordered), ZERO) for k, _ in AGES}
    totals["total"] = sum((r["total"] for r in ordered), ZERO)
    top, rest = ordered[:10], ordered[10:]
    if rest:
        top.append({"name": f"Lain-lain ({len(rest)} pihak)", "total": sum((r["total"] for r in rest), ZERO),
            **{k: sum((r[k] for r in rest), ZERO) for k, _ in AGES}})
    return {"rows": top, "totals": totals, "count": len(ordered)}


def loans_at(store, day):
    """Bank loans on ``day``: principal still owed, the part due within twelve months, the rest."""
    out = []
    horizon = day + datetime.timedelta(days=365)
    for loan in Loan.objects.filter(store=store, start_date__lte=day).prefetch_related("installments"):
        owed = [i for i in loan.installments.all() if not i.paid_on or i.paid_on > day]
        if not owed:
            continue
        total = sum((i.principal for i in owed), ZERO)
        current = sum((i.principal for i in owed if i.due_date <= horizon), ZERO)
        out.append({"lender": loan.lender, "rate": loan.annual_rate, "term": loan.term_months,
            "start": loan.start_date, "method": "anuitas" if loan.method == "annuity" else "flat",
            "maturity": max(i.due_date for i in loan.installments.all()), "total": total, "current": current,
            "noncurrent": total - current})
    return out


def assets_schedule(store, start, end):
    """Each fixed asset's cost and accumulated depreciation at the start of the year, what moved, and at the end."""
    rows = []
    before = start - datetime.timedelta(days=1)
    for asset in FixedAsset.objects.filter(store=store, acquired_on__lte=end).order_by("acquired_on"):
        gone_before = asset.disposed_on and asset.disposed_on < start
        if gone_before:
            continue
        held_at_start = asset.acquired_on < start
        disposed = bool(asset.disposed_on and asset.disposed_on <= end)
        acc_start = asset_service.accumulated(asset, through=before) if held_at_start else ZERO
        acc_end = ZERO if disposed else asset_service.accumulated(asset, through=end)
        charge = (asset_service.accumulated(asset, through=asset.disposed_on) if disposed
            else acc_end) - acc_start
        rows.append({"name": asset.name, "life": asset.useful_life_months, "acquired": asset.acquired_on,
            "cost_start": asset.cost if held_at_start else ZERO, "additions": ZERO if held_at_start else asset.cost,
            "disposals": asset.cost if disposed else ZERO, "cost_end": ZERO if disposed else asset.cost,
            "acc_start": acc_start, "charge": charge,
            "acc_disposals": (acc_start + charge) if disposed else ZERO, "acc_end": acc_end,
            "book_end": ZERO if disposed else asset.cost - acc_end})
    keys = ("cost_start", "additions", "disposals", "cost_end", "acc_start", "charge", "acc_disposals", "acc_end",
        "book_end")
    return {"rows": rows, "totals": {k: sum((r[k] for r in rows), ZERO) for k in keys}}


# ---------------------------------------------------------------------------
# The statements
# ---------------------------------------------------------------------------

def position(store, day):
    """Laporan posisi keuangan on ``day`` by caption, with the loan split into current and non-current."""
    chart_of_accounts(store)
    figures = {key: ZERO for key, _ in CURRENT_ASSETS + NONCURRENT_ASSETS + CURRENT_LIABILITIES
        + NONCURRENT_LIABILITIES}
    detail = {}
    capital = drawings = ZERO
    for account in _balances(store, end=day):
        if account.type == "asset":
            key = _asset_caption(account.code)
        elif account.type == "liability":
            key = _liability_caption(account.code)
        elif account.type == "equity":
            if account.code == "3100":
                capital += account.balance
            elif account.code == "3200":
                drawings += account.balance
            continue
        else:
            continue
        if key == "loans":
            figures.setdefault("loans", ZERO)
            figures["loans"] += account.balance
        else:
            figures[key] += account.balance
        detail.setdefault(key, []).append({"code": account.code, "name": account.name, "amount": account.balance})
    loans = loans_at(store, day)
    booked = figures.pop("loans", ZERO)
    current = min(sum((loan["current"] for loan in loans), ZERO), booked) if booked > 0 else ZERO
    figures["loans_current"], figures["loans_noncurrent"] = current, booked - current
    total = {"current_assets": sum((figures[k] for k, _ in CURRENT_ASSETS), ZERO),
        "noncurrent_assets": sum((figures[k] for k, _ in NONCURRENT_ASSETS), ZERO),
        "current_liabilities": sum((figures[k] for k, _ in CURRENT_LIABILITIES), ZERO),
        "noncurrent_liabilities": sum((figures[k] for k, _ in NONCURRENT_LIABILITIES), ZERO)}
    total["assets"] = total["current_assets"] + total["noncurrent_assets"]
    total["liabilities"] = total["current_liabilities"] + total["noncurrent_liabilities"]
    equity = total["assets"] - total["liabilities"]
    figures.update({"capital": capital, "drawings": drawings, "retained": equity - capital - drawings})
    total["equity"] = equity
    total["liabilities_equity"] = total["liabilities"] + equity
    return {"day": day, "figures": figures, "total": total, "detail": detail, "loans": loans,
        "loans_booked": booked}


PL_ORDER = ["revenue", "cogs", "selling", "admin", "other_income", "other_expense", "finance_cost", "final_tax", "income_tax"]


def profit_loss(store, start, end):
    """Laba rugi by function. PPh final is shown apart from income tax (it is a tax on turnover)."""
    figures = {key: ZERO for key in PL_ORDER}
    detail = {key: [] for key in PL_ORDER}
    for account in _balances(store, start=start, end=end):
        if account.type not in ("revenue", "expense"):
            continue
        key = _pl_caption(account)
        figures[key] += account.balance
        detail[key].append({"code": account.code, "name": account.name, "amount": account.balance})
    for rows in detail.values():
        rows.sort(key=lambda row: row["code"])
    f = figures
    gross = f["revenue"] - f["cogs"]
    operating = gross - f["selling"] - f["admin"]
    before_final = operating + f["other_income"] - f["other_expense"] - f["finance_cost"]
    before_tax = before_final - f["final_tax"]
    income_tax = f["income_tax"]   # PPh badan booked from the SPT Tahunan worksheet (tax/income_tax.py)
    net = before_tax - income_tax
    return {"figures": f, "detail": detail, "gross": gross, "operating": operating, "before_final": before_final,
        "before_tax": before_tax, "income_tax": income_tax, "net": net, "oci": ZERO, "comprehensive": net}


CASH_GROUPS = [
    ("customers", "Penerimaan kas dari pelanggan"),
    ("suppliers", "Pembayaran kas kepada pemasok"),
    ("employees", "Pembayaran kas kepada karyawan"),
    ("expenses", "Pembayaran beban usaha"),
    ("taxes", "Pembayaran pajak - neto"),
    ("interest", "Pembayaran bunga"),
    ("other_operating", "Penerimaan (pembayaran) lain-lain - neto"),
    ("capex", "Perolehan dan pelepasan aset tetap - neto"),
    ("loans_in", "Penerimaan pinjaman bank"),
    ("loans_out", "Pembayaran pokok pinjaman bank"),
    ("capital", "Setoran modal"),
    ("drawings", "Prive / pembagian kepada pemilik"),
    ("other_financing", "Arus kas pendanaan lainnya"),
]
CASH_SECTIONS = [("operating", "ARUS KAS DARI AKTIVITAS OPERASI",
    ("customers", "suppliers", "employees", "expenses", "taxes", "interest", "other_operating")),
    ("investing", "ARUS KAS DARI AKTIVITAS INVESTASI", ("capex",)),
    ("financing", "ARUS KAS DARI AKTIVITAS PENDANAAN", ("loans_in", "loans_out", "capital", "drawings",
        "other_financing"))]


CASH_GROUPS_INTERNAL = ["loans"]


def _cash_group(code, activity):
    if activity == "investing":
        return "capex"
    if activity == "financing":
        return "loans" if code.startswith("25") else "capital" if code == "3100" else \
            "drawings" if code == "3200" else "other_financing"
    if code.startswith(("4", "12", "13")) or code in ("2400", "2200"):
        return "customers"
    if code.startswith(("14", "5")) or code in ("2300", "2350", "2360"):
        return "suppliers"
    if code in ("2160", "2170", "6200", "6210"):
        return "employees"
    if code in ("1500", "1520", "1525", "2100", "2150", "2155", "6990"):
        return "taxes"
    if code == "8200":
        return "interest"
    if code.startswith("7"):
        return "other_operating"
    return "expenses"


def cash_flow_direct(store, start, end):
    flow = reports.cash_flow(store, start, end)
    groups = {key: ZERO for key in [k for k, _ in CASH_GROUPS] + CASH_GROUPS_INTERNAL}
    for section in flow["sections"]:
        for row in section["rows"]:
            groups[_cash_group(row["code"], section["key"])] += row["amount"]
    # loans gross: money borrowed and principal repaid, from the loan lines of entries that moved cash
    from .models import JournalLine
    loan = JournalLine.objects.filter(entry__store=store, entry__date__range=(start, end), account__code__startswith="25",
        entry__lines__account__code__gte="1100", entry__lines__account__code__lte="1199").distinct().aggregate(
        d=Sum("debit"), c=Sum("credit"))
    borrowed, repaid = loan["c"] or ZERO, loan["d"] or ZERO
    if groups["loans"] == borrowed - repaid:
        groups["loans_in"], groups["loans_out"] = borrowed, -repaid
    else:
        groups["loans_in"] = groups["loans"]
    groups.pop("loans")
    sections = [{"key": key, "label": label, "rows": [(g, dict(CASH_GROUPS)[g], groups[g]) for g in keys],
        "net": sum((groups[g] for g in keys), ZERO)} for key, label, keys in CASH_SECTIONS]
    return {"groups": groups, "sections": sections, "net": flow["net"], "opening": flow["opening"],
        "closing": flow["closing"], "difference": flow["difference"]}


def _inventory_rollforward(store, start, end):
    """Persediaan barang (1400) through the year from the ledger, by what moved it."""
    from .models import JournalLine
    kinds = {"bill": "purchases", "goods_receipt": "purchases", "landed_cost": "purchases", "ic_in": "purchases",
        "debit_note": "returns_out", "credit_note": "returns_in", "return_exchange": "returns_in",
        "invoice": "cost_of_sales", "delivery": "cost_of_sales", "delivery_cancel": "cost_of_sales",
        "ic_out": "cost_of_sales", "ic_transfer": "cost_of_sales", "deficit": "cost_of_sales",
        "stock_revalue": "cost_of_sales", "settlement": "cost_of_sales", "consignment": "adjustments",
        "consignment_move": "adjustments", "stock_request": "adjustments",
        "stock_adjustment": "adjustments", "stock_count": "adjustments", "opening": "opening"}
    opening = sum((a.balance for a in account_balances(store, end=start - datetime.timedelta(days=1))
        if a.code == "1400"), ZERO)
    moved = {"purchases": ZERO, "cost_of_sales": ZERO, "returns_in": ZERO, "returns_out": ZERO, "adjustments": ZERO,
        "other": ZERO}
    for row in (JournalLine.objects.filter(entry__store=store, account__code="1400", entry__date__range=(start, end))
            .values("entry__source_type", "entry__reverses__source_type").annotate(d=Sum("debit"), c=Sum("credit"))):
        source = row["entry__source_type"]
        if source == "reversal":
            source = row["entry__reverses__source_type"]
        key = kinds.get(source, "other")
        if key == "opening":
            key = "adjustments"
        moved[key] += (row["d"] or ZERO) - (row["c"] or ZERO)
    closing = opening + sum(moved.values(), ZERO)
    return {"opening": opening, **moved, "closing": closing}


def _revenue_by_channel(store, start, end):
    from apps.tax.models import Invoice
    rows = (Invoice.objects.filter(store=store, issued_on__range=(start, end)).exclude(
        status__in=[Invoice.STATUS_VOID, Invoice.STATUS_DRAFT]).exclude(order__order_type="opening")
        .values("order__channel").annotate(total=Sum("tax_base")).order_by("-total"))
    labels = {"manual": "Penjualan langsung", "pos": "Kasir (POS)", "shopee": "Shopee", "tokopedia": "Tokopedia",
        "tiktok_shop": "TikTok Shop", "lazada": "Lazada", "online": "Toko online", "web": "Toko online"}
    return [{"name": labels.get(r["order__channel"] or "", (r["order__channel"] or "Lainnya").replace("_", " ")
        .capitalize()), "amount": r["total"] or ZERO} for r in rows]


def build(store, year, *, framework="sakep"):
    start, end = datetime.date(year, 1, 1), datetime.date(year, 12, 31)
    prev_start, prev_end = datetime.date(year - 1, 1, 1), datetime.date(year - 1, 12, 31)
    profile = getattr(store, "tax_profile", None)
    framework = framework if framework in FRAMEWORKS else "sakep"
    now, before = position(store, end), position(store, prev_end)
    pl, pl_prev = profit_loss(store, start, end), profit_loss(store, prev_start, prev_end)
    cash, cash_prev = cash_flow_direct(store, start, end), cash_flow_direct(store, prev_start, prev_end)
    opening_equity = position(store, prev_start - datetime.timedelta(days=1))
    # A year that holds only the Saldo awal (books moved here on 31 December) has no trading to compare with.
    has_prev = JournalEntry.objects.filter(store=store, date__range=(prev_start, prev_end)).exclude(
        source_type="opening").exists()
    sheet = reports.balance_sheet(store, end)
    regime = getattr(profile, "pph_regime", "")
    prepaid = []
    for item in PrepaidExpense.objects.filter(store=store, start_date__lte=end):
        left = item.total - (amortized(item, through=end) or ZERO)
        if left > 0:
            prepaid.append({"name": item.name, "total": item.total, "left": left, "months": item.months,
                "start": item.start_date})
    from .models import Employee
    employees = Employee.objects.filter(store=store, is_active=True).filter(
        Q(joined_on__isnull=True) | Q(joined_on__lte=end)).count()
    pack = {
        "year": year, "start": start, "end": end, "prev_end": prev_end, "store": store,
        "entity": (profile.legal_name if profile and profile.legal_name else store.name),
        "npwp": getattr(profile, "npwp", ""), "address": getattr(profile, "address", ""),
        "pkp": getattr(profile, "is_pkp", False), "regime": regime,
        "framework": framework, "framework_name": FRAMEWORKS[framework][0], "framework_text": FRAMEWORKS[framework][1],
        "now": now, "before": before, "has_prev": has_prev, "opening_equity": opening_equity, "pl": pl, "pl_prev": pl_prev,
        "cash": cash, "cash_prev": cash_prev, "balanced": sheet["balanced"], "difference": sheet["difference"],
        "receivables": receivables_at(store, end), "payables": payables_at(store, end),
        "assets": assets_schedule(store, start, end), "inventory": _inventory_rollforward(store, start, end),
        "channels": _revenue_by_channel(store, start, end), "prepaid": prepaid, "employees": employees,
        "captions": {"current_assets": CURRENT_ASSETS, "noncurrent_assets": NONCURRENT_ASSETS,
            "current_liabilities": CURRENT_LIABILITIES, "noncurrent_liabilities": NONCURRENT_LIABILITIES},
    }
    pack["equity"] = _equity_movement(pack)
    if regime != "umkm_final":
        from apps.tax import fiscal
        pack["fiscal"] = fiscal.worksheet(store, year)
    pack["notes"] = _note_numbers(pack)
    pack["review"] = review(store, pack)
    return pack


def _equity_movement(p):
    """Laporan perubahan ekuitas over two years, columns modal disetor / prive / saldo laba."""
    def cols(pos):
        f = pos["figures"]
        return {"capital": f["capital"], "drawings": f["drawings"], "retained": f["retained"],
            "total": pos["total"]["equity"]}
    first, middle, last = cols(p["opening_equity"]), cols(p["before"]), cols(p["now"])

    def change(a, b, profit):
        moved = {k: b[k] - a[k] for k in ("capital", "drawings", "retained", "total")}
        other = moved["retained"] - profit
        return moved, other
    m1, o1 = change(first, middle, p["pl_prev"]["net"])
    m2, o2 = change(middle, last, p["pl"]["net"])
    return {"opening": first, "prev_end": middle, "end": last,
        "prev": {"profit": p["pl_prev"]["net"], "capital": m1["capital"], "drawings": m1["drawings"], "other": o1},
        "now": {"profit": p["pl"]["net"], "capital": m2["capital"], "drawings": m2["drawings"], "other": o2}}


def _note_numbers(p):
    """Note numbers by caption, only for notes that have something to say."""
    order = ["general", "policies", "cash", "receivables", "inventory", "prepaid", "taxes", "fixed", "payables",
        "accrued", "loans", "equity", "revenue", "cogs", "expenses", "finance", "income_tax", "employees",
        "related", "subsequent", "approval"]
    skip = set()
    if not p["prepaid"] and not p["now"]["figures"]["prepaid"]:
        skip.add("prepaid")
    if not p["now"]["loans_booked"] and not p["before"]["loans_booked"]:
        skip.add("loans")
    if not p["assets"]["rows"]:
        skip.add("fixed")
    if not p["employees"] and not p["pl"]["figures"]["admin"]:
        skip.add("employees")
    numbers, n = {}, 0
    for key in order:
        if key in skip:
            continue
        n += 1
        numbers[key] = n
    return numbers


# ---------------------------------------------------------------------------
# Internal review: what an auditor would test first, from the books themselves
# ---------------------------------------------------------------------------

def _ratio(a, b, scale=1):
    return round(a / b * scale, 1) if b else None


def review(store, p):
    from . import controls
    end, start = p["end"], p["start"]
    f, pl = p["now"]["figures"], p["pl"]["figures"]
    checks = controls.run_checks(store, end)
    ties = []

    def tie(label, book, register, note=""):
        ties.append({"label": label, "book": book, "register": register, "difference": book - register,
            "ok": abs(book - register) < Decimal(1), "note": note})
    tie("Total aset = total liabilitas dan ekuitas", p["now"]["total"]["assets"],
        p["now"]["total"]["liabilities_equity"])
    tie("Arus kas: kas awal + arus kas = kas akhir", p["cash"]["opening"] + p["cash"]["net"], p["cash"]["closing"])
    balances = {a.code: a.balance for a in account_balances(store, end=end, exclude_closing=True)}
    tie("Piutang usaha (1250) = rincian invoice terbuka per 31 Desember", balances.get("1250", ZERO),
        p["receivables"]["totals"]["total"])
    tie("Utang usaha (2300) = rincian tagihan terbuka per 31 Desember", balances.get("2300", ZERO),
        p["payables"]["totals"]["total"])
    tie("Aset tetap neto (1600 - 1690) = register aset tetap", balances.get("1600", ZERO) + balances.get("1690", ZERO),
        p["assets"]["totals"]["book_end"])
    tie("Pinjaman bank (2500) = sisa pokok di register pinjaman", p["now"]["loans_booked"],
        sum((loan["total"] for loan in p["now"]["loans"]), ZERO))
    tie("Persediaan (1400): saldo awal + mutasi = saldo akhir", p["inventory"]["closing"], balances.get("1400", ZERO))

    revenue, cogs = pl["revenue"], pl["cogs"]
    t = p["now"]["total"]
    ratios = [
        ("Marjin laba bruto", _ratio(p["pl"]["gross"], revenue, 100), "%"),
        ("Marjin laba bersih", _ratio(p["pl"]["net"], revenue, 100), "%"),
        ("Rasio lancar", _ratio(t["current_assets"], t["current_liabilities"]), "x"),
        ("Rasio utang terhadap ekuitas", _ratio(t["liabilities"], t["equity"]), "x"),
        ("Hari piutang (DSO)", _ratio(f["receivables"], revenue, 365), "hari"),
        ("Hari persediaan (DIO)", _ratio(f["inventory"], cogs, 365), "hari"),
        ("Hari utang (DPO)", _ratio(f["payables"], cogs, 365), "hari"),
    ]
    finance = pl["finance_cost"]
    if finance:
        ratios.append(("Kemampuan bayar bunga", _ratio(p["pl"]["operating"], finance), "x"))

    swings = []
    for key, label in (("revenue", "Pendapatan"), ("cogs", "Beban pokok pendapatan"), ("selling", "Beban penjualan"),
            ("admin", "Beban umum dan administrasi"), ("finance_cost", "Beban keuangan")):
        a, b = pl[key], p["pl_prev"]["figures"][key]
        if b and abs(a - b) / abs(b) > Decimal("0.25"):
            swings.append({"label": label, "now": a, "before": b, "change": round((a - b) / abs(b) * 100, 1)})

    entries = JournalEntry.objects.filter(store=store, date__range=(start, end))
    manual = entries.filter(source_type="journal").prefetch_related("lines")
    biggest = sorted(({"date": e.date, "memo": e.memo, "amount": sum((line.debit for line in e.lines.all()), ZERO),
        "created": local_day(e.created_at) if e.created_at else None} for e in manual), key=lambda r: -r["amount"])[:10]
    backdated = sum(1 for e in entries.only("date", "created_at") if e.created_at
        and (local_day(e.created_at) - e.date).days > 31)
    from .closing import closed_years
    from .ledger import locked_through
    stats = {"entries": entries.count(), "manual": manual.count(), "reversals": entries.filter(
        source_type="reversal").count(), "backdated": backdated, "closed": year_closed(store, p["year"], closed_years),
        "locked": locked_through(store)}

    todo = ["Opini auditor independen dari Kantor Akuntan Publik (KAP) terdaftar.",
        "Surat pernyataan direksi ditandatangani di atas meterai.",
        "Catatan peristiwa setelah periode pelaporan, komitmen, dan kontinjensi."]
    if p["employees"]:
        todo.append("Liabilitas imbalan kerja (pesangon dan imbalan pascakerja sesuai PP 35/2021) belum dihitung: "
            "perlu perhitungan aktuaria atau metode yang diizinkan standar yang dipakai.")
    if p["regime"] != "umkm_final":
        from apps.tax import income_tax
        entry, _sheet, current = income_tax.status(store, p["year"])
        if entry is None:
            todo.append("Beban pajak penghasilan badan belum dibukukan: buka Pajak › SPT Tahunan, lengkapi koreksi "
                "fiskal dan kredit pajak, lalu Bukukan PPh badan.")
        elif not current:
            todo.append("Lembar kerja SPT Tahunan berubah setelah PPh badan dibukukan: bukukan ulang.")
        todo.append("Pajak tangguhan (beda temporer fiskal dan komersial) dihitung dan dibukukan oleh akuntan.")
    todo.append("Transaksi dan saldo dengan pihak berelasi (pemegang saham, direksi, perusahaan sekelompok) "
        "ditandai dan diungkapkan.")
    if p["inventory"]["other"]:
        todo.append("Sebagian mutasi persediaan berasal dari dokumen yang tidak dikelompokkan; periksa rincian buku "
            "besar akun 1400.")
    return {"checks": checks, "ties": ties, "ratios": ratios, "swings": swings, "manual": biggest, "stats": stats,
        "todo": todo, "bad": [c for c in checks if c.status in ("warn", "fail", "error")]}


def year_closed(store, year, closed_years):
    return year in closed_years(store)
