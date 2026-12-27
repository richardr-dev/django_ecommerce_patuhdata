"""Laporan konsolidasi: several companies of one Organization shown as if they were one (PSAK 110). Reads only: the
eliminations below live on this report and are never posted in any company's books.

Who owns whom comes from ``GroupMember`` (typed by a person). A company without a row is held directly by the group's
owner for 100%, so a group of sister companies gives combined statements without any setup.

What is eliminated, each as a balanced journal (``journals``):

* goods sold inside the group: Penjualan antar perusahaan 4150 against HPP;
* the profit still inside the buyer's stock (``unrealised``): Persediaan down, HPP up; last period's part comes off the
  opening earnings. It is charged to the **seller**, so outside owners of a selling subsidiary bear their share;
* 1260 against 2360, services 7160 against the expense, dividends 7150 against the payer's Laba ditahan;
* the investment 1650 against the subsidiary's net assets on the day it was bought. What was paid above them is
  Goodwill, or, when the person chose "sepengendali", a deduction in equity; paid below, it is added to equity;
* the outside owners' share (KNP, NCI), at their part of the subsidiary's net assets.

A subsidiary counts from the day after ``since``. For a chain (Induk 80% Anak, Anak 60% Cucu) each level takes its own
part of the level below (``_equity`` / ``_profit``), so the shares never count twice.

Worked example (pinned by ``tests/test_consolidation.py``): Induk buys 80% of Anak for Rp100.000.000 when Anak's net
assets are Rp100.000.000: goodwill Rp20.000.000. Anak then earns Rp10.000.000: Rp2.000.000 of it is KNP, whose equity
becomes 20% x 110.000.000 = Rp22.000.000. Induk sells Anak goods that cost 6.000.000 for 10.000.000 and Anak still
holds half: Rp2.000.000 of profit is taken out of stock and out of Induk's profit.

Not computed, said on the page: fair values at the purchase, impairment of goodwill, deferred tax on the eliminated
profit, goods sold on inside the group a second time."""
from dataclasses import dataclass, field
from datetime import date as Date
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace

from . import reports
from .ledger import (
    CASH,
    COGS,
    EQUITY,
    INTERCO_DIVIDEND,
    INTERCO_PAYABLE,
    INTERCO_RECEIVABLE,
    INTERCO_SALES,
    INTERCO_SERVICE,
    INVENTORY,
    INVESTMENT,
    RETAINED,
    account_balances,
    chart_of_accounts,
    is_cash_code,
)
from .models import GroupMember, IntercompanyEntry, IntercompanyTransfer

ZERO, CENT, HUNDRED = Decimal(0), Decimal("0.01"), Decimal(100)
DAY = timedelta(days=1)
DEBIT_NORMAL = {"asset", "expense"}


class ConsolidationError(ValueError):
    pass


def _q(value):
    return Decimal(value).quantize(CENT, ROUND_HALF_UP)


@dataclass
class Member:
    store: object
    parent_id: int | None = None
    share: Decimal = Decimal(1)
    since: Date | None = None
    cost: Decimal = ZERO
    typed_equity: Decimal | None = None
    as_equity: bool = False
    recorded: bool = False
    children: list = field(default_factory=list)


def check_ownership(stores, member):
    """Raise when ``member`` (an unsaved or changed ``GroupMember``) would not make a tree inside the group."""
    ids = {s.pk for s in stores}
    if member.percent is None or not ZERO < member.percent <= HUNDRED:
        raise ConsolidationError("Persentase kepemilikan harus di atas 0 dan paling banyak 100.")
    if member.cost < 0:
        raise ConsolidationError("Harga perolehan tidak boleh negatif.")
    if member.parent_id is None:
        return
    if member.parent_id not in ids:
        raise ConsolidationError("Induk harus perusahaan dalam grup yang sama.")
    if member.since is None:
        raise ConsolidationError("Isi tanggal sejak kapan perusahaan ini dimiliki induknya.")
    above = {m.store_id: m.parent_id for m in GroupMember.objects.filter(store__in=ids)}
    above[member.store_id] = member.parent_id
    seen, at = set(), member.store_id
    while at is not None:
        if at in seen:
            raise ConsolidationError("Kepemilikan melingkar: sebuah perusahaan tidak bisa menjadi induk dari induknya.")
        seen.add(at)
        at = above.get(at)


class Group:
    """The companies of one Organization with every figure asked for once."""

    def __init__(self, stores):
        self.stores = sorted(stores, key=lambda s: (s.name.casefold(), s.pk))
        if len({s.currency for s in self.stores}) > 1:
            raise ConsolidationError("Mata uang pembukuan perusahaan dalam grup ini berbeda-beda, jadi belum bisa "
                "dikonsolidasikan.")
        rows = {m.store_id: m for m in GroupMember.objects.filter(store__in=self.stores)}
        self.members = {}
        for store in self.stores:
            row = rows.get(store.pk)
            parent = row.parent_id if row else None
            self.members[store.pk] = Member(store, parent, (row.percent / HUNDRED) if row else Decimal(1),
                row.since if row and parent else None, row.cost if row and parent else ZERO,
                row.equity_at_since if row else None, bool(row and row.difference == GroupMember.EQUITY), bool(row))
        for member in self.members.values():
            if member.parent_id in self.members:
                self.members[member.parent_id].children.append(member)
            else:
                member.parent_id = None
        self.tops = [m for m in self.members.values() if m.parent_id is None]
        for top in self.tops:
            chart_of_accounts(top.store)
        self._memo = {}
        transfers = list(IntercompanyTransfer.objects.filter(from_store__in=self.stores, to_store__in=self.stores)
            .prefetch_related("lines"))
        self.transfers = {str(t.pk): t for t in transfers}
        self.entries = list(IntercompanyEntry.objects.filter(from_store__in=self.stores, to_store__in=self.stores,
            voided_at__isnull=True))

    def _once(self, key, make):
        if key not in self._memo:
            self._memo[key] = make()
        return self._memo[key]

    # --- who is in, and when ---

    def joined(self, member):
        """The day after which the company counts for the group: the latest purchase up its chain (None: always)."""
        days = []
        while member is not None and member.parent_id is not None:
            days.append(member.since)
            member = self.members[member.parent_id]
        return max(days) if days else None

    def inside(self, store_id, day):
        """Whether the company belongs to the group at the end of ``day``."""
        joined = self.joined(self.members[store_id])
        return joined is None or joined <= day

    def _both_after(self, one, other, day):
        """Whether a transaction on ``day`` was between two companies already in the group."""
        return self.inside(one, day - DAY) and self.inside(other, day - DAY)

    def window(self, member, start, end):
        """The part of the period the company counts for, or None."""
        joined = self.joined(member)
        first = max(start, joined + DAY) if joined else start
        return (first, end) if first <= end else None

    # --- figures of one company ---

    def balances(self, member, day):
        return self._once(("b", member.store.pk, day),
            lambda: account_balances(member.store, end=day, exclude_closing=True))

    def net_assets(self, member, day):
        found = self.balances(member, day)
        return (sum((a.balance for a in found if a.type == "asset"), ZERO)
            - sum((a.balance for a in found if a.type == "liability"), ZERO))

    def moves(self, member, start, end):
        """Revenue and expense accounts of the company for its part of the period."""
        window = self.window(member, start, end)
        if window is None:
            return []
        return self._once(("m", member.store.pk, *window), lambda: [a for a in account_balances(member.store,
            start=window[0], end=window[1], exclude_closing=True) if a.type in ("revenue", "expense")])

    def _docs(self, kind, start, end):
        return [e for e in self.entries if e.kind == kind and start <= e.entry_date <= end
            and self._both_after(e.from_store_id, e.to_store_id, e.entry_date)]

    def sold(self, start, end):
        """Goods sold inside the group in the period."""
        return [t for t in self.transfers.values() if start <= t.transfer_date <= end
            and self._both_after(t.from_store_id, t.to_store_id, t.transfer_date)]

    # --- profit still in stock ---

    def unrealised(self, day):
        """``{seller's store id: profit still inside the buyers' stock at the end of day}``. The buyer's stock is a
        moving average, so the profit is too: it joins with the goods and leaves in proportion to what leaves."""
        return self._once(("u", day), lambda: self._unrealised(day))

    def _unrealised(self, day):
        from apps.orders.models import InventoryMovement

        from .inventory_reports import ledger_moves
        from .payables import _find_goods
        margins, items = {}, {}
        for transfer in self.sold(Date.min + DAY, day):
            for line in transfer.lines.all():
                product, variant = _find_goods(self.members[transfer.to_store_id].store, line.sku)
                product = product or line.to_product
                key = (transfer.to_store_id, product.pk, variant.pk if variant else None)
                margins[(str(transfer.pk), key)] = (margins.get((str(transfer.pk), key), ZERO)
                    + line.quantity * (line.unit_price - line.unit_cost))
                items.setdefault(key, set()).add(str(transfer.pk))
        found = {}
        for store_id, product_id, variant_id in items:
            moves = ledger_moves(InventoryMovement.objects.filter(store_id=store_id))
            moves = (moves.filter(variant_id=variant_id) if variant_id else
                moves.filter(variant__isnull=True, inventory_level__product_id=product_id))
            # Between two locations of the same company nothing leaves it.
            rows = []
            for m in moves.select_related("order_item__order"):
                if m.kind in ("transfer_in", "transfer_out", "consign_out", "consign_in") and m.source_type != "ic_transfer":
                    continue
                transfer = self.transfers.get(m.source_id) if m.source_type == "ic_transfer" else None
                when = (transfer.transfer_date if transfer else (m.order_item.order.created_at if m.order_item_id
                    else m.created_at).astimezone().date())
                if when <= day:
                    rows.append((when, m.created_at, m.pk, m.ledger_delta, transfer))
            held, pool, counted = 0, {}, set()
            for _when, _at, _pk, delta, transfer in sorted(rows, key=lambda r: r[:3]):
                if delta < 0:
                    left = max(held + delta, 0)
                    pool = {seller: value * left / held for seller, value in pool.items()} if held > 0 else {}
                key = (str(transfer.pk), (store_id, product_id, variant_id)) if transfer else None
                if key in margins and transfer.to_store_id == store_id and key not in counted:
                    counted.add(key)
                    pool[transfer.from_store_id] = pool.get(transfer.from_store_id, ZERO) + margins[key]
                held += delta
            for seller, value in pool.items():
                found[seller] = found.get(seller, ZERO) + value
        return {seller: _q(value) for seller, value in found.items() if _q(value)}

    # --- a subsidiary's price ---

    def added_capital(self, child, day):
        """Capital the parent paid in after the purchase, up to ``day``."""
        return sum((e.amount for e in self.entries if e.kind == IntercompanyEntry.CAPITAL
            and e.to_store_id == child.store.pk and e.from_store_id == child.parent_id
            and child.since < e.entry_date <= day), ZERO)

    def bought_equity(self, child):
        """Net assets of the company on the day it was bought: typed, else from its own books on that day."""
        if child.typed_equity is not None:
            return child.typed_equity
        return self._once(("e0", child.store.pk), lambda: self._equity(child, child.since))

    def price(self, child, day):
        """The investment against the net assets bought: what is Goodwill and what goes through equity."""
        added = self.added_capital(child, day)
        bought = _q(child.share * self.bought_equity(child))
        gap = child.cost - bought
        goodwill = gap if gap > 0 and not child.as_equity else ZERO
        outside = _q((1 - child.share) * added)       # capital paid in alone also benefits the outside owners
        return SimpleNamespace(cost=child.cost + added, bought=bought + added - outside, goodwill=goodwill,
            through_equity=gap - goodwill + outside, base=self.bought_equity(child) + added)

    def _equity(self, member, day):
        """Net assets of the company with its own subsidiaries at their real worth instead of their price."""
        total = self.net_assets(member, day) - self.unrealised(day).get(member.store.pk, ZERO)
        for child in member.children:
            if child.since <= day:
                price = self.price(child, day)
                total += _q(child.share * (self._equity(child, day) - price.base)) - price.through_equity
        return total

    def outside_equity(self, day):
        """``[(member, KNP)]`` for every company with outside owners."""
        return [(m, _q((1 - m.share) * self._equity(m, day))) for m in self.members.values()
            if m.share < 1 and self.inside(m.store.pk, day)]

    # --- profit ---

    def own_profit(self, member, start, end):
        window = self.window(member, start, end)
        if window is None:
            return ZERO
        accounts = self.moves(member, start, end)
        net = (sum((a.balance for a in accounts if a.type == "revenue"), ZERO)
            - sum((a.balance for a in accounts if a.type == "expense"), ZERO))
        dividends = sum((e.amount for e in self._docs(IntercompanyEntry.DIVIDEND, start, end)
            if e.to_store_id == member.store.pk), ZERO)
        me = member.store.pk
        return net - dividends - (self.unrealised(end).get(me, ZERO) - self.unrealised(start - DAY).get(me, ZERO))

    def _profit(self, member, start, end):
        return self.own_profit(member, start, end) + sum((_q(c.share * self._profit(c, start, end))
            for c in member.children), ZERO)

    def outside_profit(self, start, end):
        return [(m, _q((1 - m.share) * self._profit(m, start, end))) for m in self.members.values() if m.share < 1]


def _row(code, name, amount):
    return {"code": code, "name": name, "amount": amount, "previous": ZERO}


def _merge(found, member, accounts):
    """Add one company's accounts into ``{(code, type): row}``. Every bank and cash account is one row."""
    for account in accounts:
        cash = is_cash_code(account.code)
        code = CASH if cash else account.code
        row = found.setdefault((code, account.type), SimpleNamespace(code=code, type=account.type,
            name="Kas & bank" if cash else account.name, by={}, elimination=ZERO))
        row.by[member.store.pk] = row.by.get(member.store.pk, ZERO) + account.balance
    return found


def _total(row):
    return sum(row.by.values(), ZERO) + row.elimination


class _Journals:
    def __init__(self):
        self.rows = []

    def add(self, title, note, *lines):
        """``lines``: ``(name, debit positive amount)``; must balance."""
        lines = [(name, amount) for name, amount in lines if amount]
        if lines:
            self.rows.append({"title": title, "note": note, "balanced": not sum((a for _n, a in lines), ZERO),
                "lines": [{"name": name, "debit": max(amount, ZERO), "credit": max(-amount, ZERO)}
                    for name, amount in lines]})


def _statement(rows, kinds):
    """The accounts as ``reports`` lays them out, with ``balance`` the consolidated figure."""
    out = []
    for row in rows:
        if row.type in kinds:
            out.append(SimpleNamespace(code=row.code, name=row.name, type=row.type, balance=_total(row)))
    return sorted(out, key=lambda a: a.code)


def _income(group, start, end, journals=None):
    """The consolidated profit and loss with its eliminations."""
    rows = {}
    for member in group.members.values():
        _merge(rows, member, group.moves(member, start, end))
    names = {row.code: row.name for row in rows.values()}

    def take(code, kind, amount):
        row = rows.setdefault((code, kind), SimpleNamespace(code=code, type=kind, by={}, elimination=ZERO,
            name=names.get(code) or chart_name(code)))
        row.elimination += amount

    sold = sum((t.price_total for t in group.sold(start, end)), ZERO)
    held, before = (sum(group.unrealised(d).values(), ZERO) for d in (end, start - DAY))
    take(INTERCO_SALES, "revenue", -sold)
    take(COGS, "expense", held - before - sold)
    services = {}
    for entry in group._docs(IntercompanyEntry.SERVICE, start, end):
        services[entry.to_code] = services.get(entry.to_code, ZERO) + entry.amount
    for code, amount in services.items():
        take(code, "expense", -amount)
        take(INTERCO_SERVICE, "revenue", -amount)
    dividends = sum((e.amount for e in group._docs(IntercompanyEntry.DIVIDEND, start, end)), ZERO)
    take(INTERCO_DIVIDEND, "revenue", -dividends)
    if journals is not None:
        journals.add("Penjualan barang antar perusahaan", "Barang yang dijual ke perusahaan sendiri bukan penjualan grup.",
            (chart_name(INTERCO_SALES), sold), (chart_name(COGS), -sold))
        journals.add("Laba yang masih ada di persediaan", "Barang dari perusahaan sendiri yang belum terjual ke luar "
            "dikembalikan ke harga pokok aslinya.", (chart_name(COGS), held - before),
            ("Saldo laba awal periode", before), (chart_name(INVENTORY), -held))
        journals.add("Jasa dan bunga antar perusahaan", "Pendapatan satu perusahaan adalah beban perusahaan lain.",
            (chart_name(INTERCO_SERVICE), sum(services.values(), ZERO)),
            *[(names.get(code) or code, -amount) for code, amount in sorted(services.items())])
        journals.add("Dividen antar perusahaan", "Dividen dari anak bukan laba grup.",
            (chart_name(INTERCO_DIVIDEND), dividends), (chart_name(RETAINED), -dividends))
    accounts = _statement(rows.values(), {"revenue", "expense"})
    revenue, cogs, operating, other_income, other_expense = reports._pl_sections(accounts)
    sections = {key: [_row(a.code, a.name, a.balance) for a in found if a.balance] for key, found in
        (("revenue", revenue), ("cogs", cogs), ("operating", operating), ("other_income", other_income),
            ("other_expense", other_expense))}
    sums = {key: sum((r["amount"] for r in found), ZERO) for key, found in sections.items()}
    sums["gross"] = sums["revenue"] - sums["cogs"]
    sums["operating_profit"] = sums["gross"] - sums["operating"]
    sums["net"] = sums["operating_profit"] + sums["other_income"] - sums["other_expense"]
    outside = group.outside_profit(start, end)
    minority = sum((amount for _m, amount in outside), ZERO)
    attributed = sum((_q(m.share * group._profit(m, start, end)) for m in group.tops), ZERO)
    return {"sections": sections, "totals": {k: {"amount": v, "previous": ZERO} for k, v in sums.items()},
        "outside": outside, "minority": minority, "attributed": attributed,
        "difference": sums["net"] - minority - attributed, "rows": rows}


def chart_name(code):
    from .ledger import CHART
    return next((name for known, name, _kind in CHART if known == code), code)


def _position(group, day, income, journals, warnings):
    from apps.shops.currency import angka
    rows = {}
    inside = [m for m in group.members.values() if group.inside(m.store.pk, day)]
    for member in inside:
        _merge(rows, member, [a for a in group.balances(member, day) if a.type in ("asset", "liability")])

    def take(code, kind, amount, name=""):
        row = rows.setdefault((code, kind), SimpleNamespace(code=code, type=kind, by={}, elimination=ZERO,
            name=name or chart_name(code)))
        row.elimination += amount

    def ledger(code, kind):
        row = rows.get((code, kind))
        return sum(row.by.values(), ZERO) if row else ZERO

    owed, owing = ledger(INTERCO_RECEIVABLE, "asset"), ledger(INTERCO_PAYABLE, "liability")
    offset = max(min(owed, owing), ZERO)
    take(INTERCO_RECEIVABLE, "asset", -offset)
    take(INTERCO_PAYABLE, "liability", -offset)
    journals.add("Piutang dan utang antar perusahaan", "Grup tidak berutang kepada dirinya sendiri.",
        (chart_name(INTERCO_PAYABLE), offset), (chart_name(INTERCO_RECEIVABLE), -offset))
    if owed != owing:
        warnings.append(f"Piutang antar perusahaan {angka(owed)} dan utang antar perusahaan {angka(owing)} belum sama. "
            f"Selisih {angka(abs(owed - owing))} tetap tampil di neraca: cari transaksi yang baru dicatat di satu sisi.")
    held = sum(group.unrealised(day).values(), ZERO)
    take(INVENTORY, "asset", -held)
    for child in inside:
        if child.parent_id is None:
            continue
        price = group.price(child, day)
        take(INVESTMENT, "asset", -price.cost)
        if price.goodwill:
            take("1660", "asset", price.goodwill, "Goodwill")
        journals.add(f"Investasi pada {child.store.name}", "Harga perolehan induk ditukar dengan kekayaan bersih anak "
            f"saat dimiliki ({angka(child.share * 100, 2)}%).", (f"Ekuitas {child.store.name} saat dimiliki", price.bought),
            ("Goodwill", price.goodwill), ("Selisih di ekuitas", price.through_equity),
            (chart_name(INVESTMENT), -price.cost))
    left = _total(rows[(INVESTMENT, "asset")]) if (INVESTMENT, "asset") in rows else ZERO
    if left:
        warnings.append(f"Investasi pada entitas anak (1650) di buku induk berbeda {angka(abs(left))} dari harga perolehan "
            "di Struktur grup. Catat pembeliannya di buku induk, atau betulkan harga perolehannya.")

    outside = group.outside_equity(day)
    minority = sum((amount for _m, amount in outside), ZERO)
    for member, amount in outside:
        journals.add(f"Kepentingan nonpengendali {member.store.name}", "Bagian pemilik lain "
            f"({angka((1 - member.share) * 100, 2)}%) atas kekayaan bersih perusahaan ini.",
            (f"Ekuitas {member.store.name}", amount), ("Kepentingan nonpengendali", -amount))
    owners = sum((_q(m.share * group._equity(m, day)) for m in group.tops), ZERO)

    accounts = _statement(rows.values(), {"asset", "liability"})
    split = {"current_assets": [a for a in accounts if a.type == "asset" and a.code < reports.FIXED_ASSETS],
        "fixed_assets": [a for a in accounts if a.type == "asset" and a.code >= reports.FIXED_ASSETS],
        "current_liabilities": [a for a in accounts if a.type == "liability" and a.code < reports.LOANS],
        "long_liabilities": [a for a in accounts if a.type == "liability" and a.code >= reports.LOANS]}
    sections = {key: [_row(a.code, a.name, a.balance) for a in found if a.balance] for key, found in split.items()}

    # The owners' part: the paid-in accounts of the companies held directly, and the rest as earnings.
    paid_in = {}
    for top in group.tops:
        for account in group.balances(top, day):
            if account.type == "equity" and account.code != RETAINED and account.balance:
                name, amount = paid_in.get(account.code, (account.name, ZERO))
                paid_in[account.code] = (name, amount + _q(top.share * account.balance))
    equity = [_row(code, name, amount) for code, (name, amount) in sorted(paid_in.items()) if amount]
    through = sum((group.price(c, day).through_equity for c in inside if c.parent_id is not None), ZERO)
    if through:
        equity.append(_row("", "Selisih nilai transaksi dengan entitas anak", -through))
    earned = income["attributed"]
    rest = owners - sum((r["amount"] for r in equity), ZERO) - earned
    equity += [_row("", "Laba ditahan (tahun-tahun sebelumnya)", rest),
        _row("", f"Laba tahun berjalan ({day.year})", earned)]
    if any(m.share < 1 for m in inside):
        equity.append(_row("", "Kepentingan nonpengendali", minority))
    sections["equity"] = equity
    sums = {key: sum((r["amount"] for r in found), ZERO) for key, found in sections.items()}
    sums["assets"] = sums["current_assets"] + sums["fixed_assets"]
    sums["liabilities"] = sums["current_liabilities"] + sums["long_liabilities"]
    sums["liabilities_equity"] = sums["liabilities"] + sums["equity"]
    difference = sums["assets"] - sums["liabilities_equity"]
    return {"sections": sections, "totals": {k: {"amount": v, "previous": ZERO} for k, v in sums.items()},
        "difference": difference, "balanced": abs(difference) < Decimal("0.05") * max(len(group.members), 1),
        "outside": outside, "minority": minority, "owners": owners, "rows": rows, "inside": inside}


def _cash(group, start, end):
    """The consolidated cash flow, direct method: what moved between the companies cancels out."""
    flows, opening, closing, arrived = {}, ZERO, ZERO, ZERO
    for member in group.members.values():
        window = group.window(member, start, end)
        if window is None:
            continue
        flow = reports.cash_flow(member.store, *window)
        joined = group.joined(member)
        if joined is None or joined < start:
            opening += flow["opening"]
        else:
            arrived += flow["opening"]
        closing += flow["closing"]
        for section in flow["sections"]:
            for row in section["rows"]:
                key = (section["key"], row["code"])
                name, amount = flows.get(key, (row["name"], ZERO))
                flows[key] = (name, amount + row["amount"])

    def take(activity, code, amount):
        name, now = flows.get((activity, code), (chart_name(code), ZERO))
        flows[(activity, code)] = (name, now + amount)

    for entry in group._docs(IntercompanyEntry.CAPITAL, start, end):
        take("investing", INVESTMENT, entry.amount)
        take("financing", EQUITY, -entry.amount)
    for entry in group._docs(IntercompanyEntry.DIVIDEND, start, end):
        take("financing", RETAINED, entry.amount)
        take("operating", INTERCO_DIVIDEND, -entry.amount)
    between = sum((flows.pop(("operating", code), ("", ZERO))[1] for code in (INTERCO_RECEIVABLE, INTERCO_PAYABLE)), ZERO)
    if between:
        flows[("operating", INTERCO_RECEIVABLE)] = ("Antar perusahaan, baru tercatat di satu sisi", between)
    if arrived:
        flows[("investing", "")] = ("Kas entitas anak saat bergabung dengan grup", arrived)
    sections = []
    for key, label in reports.CASH_LABELS.items():
        rows = [{"code": code, "name": name, "amount": amount} for (activity, code), (name, amount) in
            sorted(flows.items()) if activity == key and amount]
        sections.append({"key": key, "label": label, "rows": rows, "net": sum((r["amount"] for r in rows), ZERO)})
    net = sum((s["net"] for s in sections), ZERO)
    return {"sections": sections, "opening": opening, "closing": closing, "net": net,
        "difference": closing - opening - net}


def _worksheet(group, income, position):
    """Lembar kerja: each account per company, the elimination and the group."""
    members = [m for m in group.members.values()]

    def lines(rows, kinds):
        found = [r for r in rows.values() if r.type in kinds and (_total(r) or r.elimination or any(r.by.values()))]
        return [{"code": r.code, "name": r.name, "cells": [r.by.get(m.store.pk, ZERO) for m in members],
            "elimination": r.elimination, "total": _total(r)} for r in sorted(found, key=lambda r: (r.type, r.code))]

    def sum_row(name, plus, minus=()):
        cells = [sum((r["cells"][i] for r in plus), ZERO) - sum((r["cells"][i] for r in minus), ZERO)
            for i in range(len(members))]
        return {"code": "", "name": name, "cells": cells, "sum": True,
            "elimination": sum((r["elimination"] for r in plus), ZERO) - sum((r["elimination"] for r in minus), ZERO),
            "total": sum((r["total"] for r in plus), ZERO) - sum((r["total"] for r in minus), ZERO)}

    revenue, expense = lines(income["rows"], {"revenue"}), lines(income["rows"], {"expense"})
    assets, debts = lines(position["rows"], {"asset"}), lines(position["rows"], {"liability"})
    return {"stores": [m.store for m in members], "parts": [
        {"title": "Laba rugi", "rows": [*revenue, *[dict(r, name=f"{r['name']} (beban)") for r in expense],
            sum_row("Laba (rugi) bersih", revenue, expense)]},
        {"title": "Neraca", "rows": [*assets, sum_row("Jumlah aset", assets), *debts,
            sum_row("Jumlah kewajiban", debts), sum_row("Kekayaan bersih (ekuitas)", assets, debts)]}]}


def build(stores, start, end):
    """The three consolidated statements for ``start``..``end`` (the balance sheet on ``end``), the elimination
    journals, the worksheet and what still needs a person. The caller has checked that the person may read every
    company's books and holds ``rls.companies`` over them."""
    group = Group(stores)
    journals, warnings = _Journals(), []
    income = _income(group, start, end, journals)
    year = income if start == Date(end.year, 1, 1) else _income(group, Date(end.year, 1, 1), end)
    position = _position(group, end, year, journals, warnings)
    from apps.shops.currency import angka
    for code, name in ((INTERCO_SALES, "Penjualan antar perusahaan"), (INTERCO_SERVICE, "Pendapatan jasa antar perusahaan"),
            (INTERCO_DIVIDEND, "Pendapatan dividen antar perusahaan")):
        row = income["rows"].get((code, "revenue"))
        if row is not None and _total(row):
            warnings.append(f"{name} ({code}) masih tersisa {angka(_total(row))} yang tidak berasal dari dokumen antar "
                "perusahaan, jadi belum dieliminasi.")
    from . import group_accounts
    clashes = group_accounts.conflicts(group.stores)
    if clashes:
        warnings.append(f"{len(clashes)} kode akun berbeda nama atau tipe antar perusahaan. Samakan di Bagan akun grup.")
    return {"group": group, "start": start, "end": end, "income": income, "position": position,
        "cash": _cash(group, start, end), "journals": journals.rows, "warnings": warnings,
        "worksheet": _worksheet(group, income, position),
        "combined": all(m.parent_id is None for m in group.members.values()),
        "unset": [m.store for m in group.members.values() if not m.recorded],
        "ok": position["balanced"] and all(j["balanced"] for j in journals.rows)}
