"""The classic layout of Laba rugi, Neraca and Arus kas (the "Standar" report of desktop accounting software): one
sheet, Deskripsi / Nilai, headings in capitals, accounts indented under their group, "Jumlah …" subtotals and a
double-underlined grand total. Presentation only: the figures come from ``reports`` unchanged.

A row is ``{"kind", "level", "label", "amount", "previous", "code"}`` with kind one of ``head`` (heading, no
figure), ``line`` (one account), ``sub`` (Jumlah …), ``key`` (an intermediate result such as Laba kotor) and
``grand`` (the bottom line)."""
from decimal import Decimal

ZERO = Decimal(0)


def _row(kind, level, label, amount=None, previous=None, code=""):
    return {"kind": kind, "level": level, "label": label, "amount": amount, "previous": previous, "code": code}


def _lines(rows, level, *, sign=1):
    return [_row("line", level, r["name"], sign * r["amount"], sign * r["previous"], r.get("code", "")) for r in rows]


def _sum(rows, field):
    return sum((r[field] for r in rows), ZERO)


def _block(out, title, accounts, level, total_label, *, sign=1, empty=""):
    """Heading, its accounts one level in, and the Jumlah row. Returns (amount, previous)."""
    out.append(_row("head", level, title))
    lines = _lines(accounts, level + 1, sign=sign)
    out.extend(lines or ([_row("line", level + 1, empty, None, None)] if empty else []))
    amount, previous = _sum(accounts, "amount") * sign, _sum(accounts, "previous") * sign
    out.append(_row("sub", level, total_label, amount, previous))
    return amount, previous


def profit_loss(report):
    s, t = report["sections"], report["totals"]
    out = []
    _block(out, "PENDAPATAN", s["revenue"], 0, "Jumlah Pendapatan", empty="Belum ada pendapatan.")
    _block(out, "HARGA POKOK PENJUALAN", s["cogs"], 0, "Jumlah Harga Pokok Penjualan")
    out.append(_row("key", 0, "LABA KOTOR", t["gross"]["amount"], t["gross"]["previous"]))
    _block(out, "BEBAN OPERASIONAL", s["operating"], 0, "Jumlah Beban Operasional", empty="Belum ada beban.")
    out.append(_row("key", 0, "LABA (RUGI) OPERASIONAL", t["operating_profit"]["amount"],
        t["operating_profit"]["previous"]))
    if s["other_income"] or s["other_expense"]:
        out.append(_row("head", 0, "PENDAPATAN DAN BEBAN LAIN-LAIN"))
        income = _block(out, "Pendapatan Lain-lain", s["other_income"], 1, "Jumlah Pendapatan Lain-lain") \
            if s["other_income"] else (ZERO, ZERO)
        expense = _block(out, "Beban Lain-lain", s["other_expense"], 1, "Jumlah Beban Lain-lain") \
            if s["other_expense"] else (ZERO, ZERO)
        out.append(_row("sub", 0, "Jumlah Pendapatan dan Beban Lain-lain", income[0] - expense[0],
            income[1] - expense[1]))
    out.append(_row("grand", 0, "LABA (RUGI) BERSIH", t["net"]["amount"], t["net"]["previous"]))
    return out


CURRENT_GROUPS = [("Kas dan Setara Kas", "1100", "1200"), ("Piutang", "1200", "1400"),
    ("Persediaan", "1400", "1500"), ("Aset Lancar Lainnya", "1500", "1600")]


def balance_sheet(sheet):
    s, t = sheet["sections"], sheet["totals"]
    out = [_row("head", 0, "ASET"), _row("head", 1, "ASET LANCAR")]
    placed = set()
    for label, low, high in CURRENT_GROUPS:
        accounts = [r for r in s["current_assets"] if low <= r["code"] < high]
        placed.update(id(r) for r in accounts)
        if accounts:
            _block(out, label, accounts, 2, f"Jumlah {label}")
    rest = [r for r in s["current_assets"] if id(r) not in placed]
    if rest:
        _block(out, "Aset Lancar Lainnya", rest, 2, "Jumlah Aset Lancar Lainnya")
    out.append(_row("sub", 1, "Jumlah Aset Lancar", t["current_assets"]["amount"], t["current_assets"]["previous"]))
    _block(out, "ASET TIDAK LANCAR", s["fixed_assets"], 1, "Jumlah Aset Tidak Lancar")
    out.append(_row("grand", 0, "JUMLAH ASET", t["assets"]["amount"], t["assets"]["previous"]))
    out.append(_row("head", 0, "KEWAJIBAN DAN EKUITAS"))
    out.append(_row("head", 1, "KEWAJIBAN"))
    _block(out, "Kewajiban Jangka Pendek", s["current_liabilities"], 2, "Jumlah Kewajiban Jangka Pendek")
    _block(out, "Kewajiban Jangka Panjang", s["long_liabilities"], 2, "Jumlah Kewajiban Jangka Panjang")
    out.append(_row("sub", 1, "Jumlah Kewajiban", t["liabilities"]["amount"], t["liabilities"]["previous"]))
    _block(out, "EKUITAS", s["equity"], 1, "Jumlah Ekuitas")
    out.append(_row("grand", 0, "JUMLAH KEWAJIBAN DAN EKUITAS", t["liabilities_equity"]["amount"],
        t["liabilities_equity"]["previous"]))
    return out


def cash_flow(flow):
    out = []
    for section in flow["sections"]:
        label = section["label"].title()
        out.append(_row("head", 0, f"ARUS KAS DARI {label.upper()}"))
        for r in section["rows"]:
            name, amount = (r["name"], r["amount"]) if isinstance(r, dict) else r
            out.append(_row("line", 1, name, amount, code=r.get("code", "") if isinstance(r, dict) else ""))
        if not section["rows"]:
            out.append(_row("line", 1, "Tidak ada."))
        out.append(_row("sub", 0, f"Arus Kas Bersih dari {label}", section["net"]))
    out.append(_row("key", 0, "KENAIKAN (PENURUNAN) BERSIH KAS", flow["net"]))
    out.append(_row("line", 0, "Kas dan Setara Kas Awal Periode", flow["opening"]))
    out.append(_row("grand", 0, "KAS DAN SETARA KAS AKHIR PERIODE", flow["closing"]))
    return out
