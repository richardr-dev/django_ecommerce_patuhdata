"""Transaksi antar perusahaan: what two companies of one Organization do with each other besides selling goods
(that is ``intercompany.py``). One document writes one entry in each book, in one transaction, so the two can never
disagree:

  kind      the giving company (from)                        the other company (to)
  loan      1260 Piutang antar perusahaan / bank             bank / 2360 Utang antar perusahaan
  repay     2360 / bank                                      bank / 1260
  cost      1260 / the expense it paid for the other         expense / 2360
  service   1260 / 7160 Pendapatan jasa antar perusahaan     expense / 2360
  capital   1650 Investasi pada entitas anak / bank          bank / 3100 Modal
  dividend  3300 Laba ditahan / bank                         bank / 7150 Pendapatan dividen

Worked example (pinned by ``tests/test_group_books.py``): PT Induk lends Rp50.000.000 to PT Anak, PT Anak repays
Rp20.000.000: Induk's 1260 and Anak's 2360 are both Rp30.000.000.

Dates are strict in both books. PPN and PPh on a service are not worked out here. Capital and dividends need the
ownership to be known (``GroupMember``), because the consolidated statements eliminate them by it. A mistake is voided:
both entries are reversed today, refused while either bank line is matched in bank reconciliation."""
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.shops import rls

from . import approvals
from .bank import is_matched
from .ledger import (
    EQUITY,
    INTERCO_DIVIDEND,
    INTERCO_PAYABLE,
    INTERCO_RECEIVABLE,
    INTERCO_SERVICE,
    INVESTMENT,
    RETAINED,
    LedgerError,
    account_balances,
    chart_of_accounts,
    is_cash_code,
    money,
    post_entry,
    register_backlog,
    reverse_source,
)
from .models import BankAccount, GroupMember, IntercompanyEntry, IntercompanyTransfer

ZERO = Decimal(0)
SOURCE = "ic_entry"
E = IntercompanyEntry
# (what the giving side's own account is, what the other side's is): a money account or an expense account
SIDES = {E.LOAN: ("bank", "bank"), E.REPAY: ("bank", "bank"), E.COST: ("expense", "expense"),
    E.SERVICE: (INTERCO_SERVICE, "expense"), E.CAPITAL: ("bank", "bank"), E.DIVIDEND: ("bank", "bank")}


class EntryError(ValueError):
    pass


def sides(entry):
    """``(amounts for the giving company, amounts for the other)``: debit positive."""
    a = entry.amount
    mine, theirs = entry.from_code, entry.to_code
    return {
        E.LOAN: ({INTERCO_RECEIVABLE: a, mine: -a}, {theirs: a, INTERCO_PAYABLE: -a}),
        E.REPAY: ({INTERCO_PAYABLE: a, mine: -a}, {theirs: a, INTERCO_RECEIVABLE: -a}),
        E.COST: ({INTERCO_RECEIVABLE: a, mine: -a}, {theirs: a, INTERCO_PAYABLE: -a}),
        E.SERVICE: ({INTERCO_RECEIVABLE: a, mine: -a}, {theirs: a, INTERCO_PAYABLE: -a}),
        E.CAPITAL: ({INVESTMENT: a, mine: -a}, {theirs: a, EQUITY: -a}),
        E.DIVIDEND: ({RETAINED: a, mine: -a}, {theirs: a, INTERCO_DIVIDEND: -a}),
    }[entry.kind]


def _memo(entry):
    names = entry.from_store.name, entry.to_store.name
    return f"{entry.number} · {entry.get_kind_display()} {names[0]} → {names[1]}: {entry.description}"


def post(entry, *, strict=False, actor=None):
    """Both entries, one per book. Safe to repeat: each is posted once per company."""
    giving, receiving = sides(entry)
    return (post_entry(entry.from_store, date=entry.entry_date, memo=_memo(entry), amounts=giving, strict=strict,
            source=("ic_entry", entry.pk), actor=actor),
        post_entry(entry.to_store, date=entry.entry_date, memo=_memo(entry), amounts=receiving, strict=strict,
            source=("ic_entry", entry.pk), actor=actor))


def _code(store, want, code):
    """The checked account code of one side: its own money account, or its own expense account."""
    if want == "bank":
        found = BankAccount.objects.filter(store=store, is_active=True, account__code=code or "").first()
        if found is None:
            raise EntryError(f"Pilih rekening kas atau bank {store.name}.")
        return code
    if want == "expense":
        account = chart_of_accounts(store).get(code or "")
        if account is None or account.type != "expense":
            raise EntryError(f"Pilih akun beban {store.name}.")
        return code
    return want


def balance(store, code):
    return next((a.balance for a in account_balances(store) if a.code == code), ZERO)


def pair_balance(store, other):
    """What ``other`` owes ``store`` by the documents between them (negative: ``store`` owes ``other``). A balance typed
    in a manual journal is in the ledger only."""
    total = ZERO
    for t in IntercompanyTransfer.objects.filter(from_store__in=(store, other), to_store__in=(store, other)
            ).prefetch_related("lines"):
        total += t.price_total if t.from_store_id == store.pk else -t.price_total
    for e in E.objects.filter(from_store__in=(store, other), to_store__in=(store, other), voided_at__isnull=True,
            kind__in=(E.LOAN, E.REPAY, E.COST, E.SERVICE)):
        # A loan, a cost or a service: the giver is owed. A repayment: the giver owed, and owes less now.
        total += e.amount if e.from_store_id == store.pk else -e.amount
    return total


@transaction.atomic
def create(from_store, to_store, *, kind, entry_date, amount, description, from_code="", to_code="", actor=None,
        approved=False):
    """Record it in both books. Above the giving company's ``intercompany`` approval threshold nothing is booked: the
    ``ApprovalRequest`` is returned instead."""
    from apps.tax.numbering import next_number
    if kind not in SIDES:
        raise EntryError("Pilih jenis transaksinya.")
    if from_store.pk == to_store.pk:
        raise EntryError("Pilih perusahaan lawan yang berbeda.")
    if not from_store.organization_id or from_store.organization_id != to_store.organization_id:
        raise EntryError("Transaksi ini hanya antar perusahaan dalam satu grup.")
    if from_store.currency != to_store.currency:
        raise EntryError("Mata uang pembukuan kedua perusahaan berbeda.")
    amount = money(amount or 0)
    if amount <= 0:
        raise EntryError("Jumlah harus lebih dari nol.")
    description = (description or "").strip()[:200]
    if not description:
        raise EntryError("Isi keterangannya.")
    if entry_date > timezone.localdate():
        raise EntryError("Tanggal tidak boleh di masa depan.")
    want_from, want_to = SIDES[kind]
    from_code, to_code = _code(from_store, want_from, from_code), _code(to_store, want_to, to_code)
    owner_of = GroupMember.objects.filter(parent__isnull=False)
    if kind == E.CAPITAL and not owner_of.filter(store=to_store, parent=from_store).exists():
        raise EntryError(f"{to_store.name} belum tercatat sebagai anak perusahaan {from_store.name}. Isi dulu di "
            "Struktur grup.")
    if kind == E.DIVIDEND and not owner_of.filter(store=from_store, parent=to_store).exists():
        raise EntryError(f"{from_store.name} belum tercatat sebagai anak perusahaan {to_store.name}. Isi dulu di "
            "Struktur grup.")
    if kind == E.REPAY:
        owed = min(balance(from_store, INTERCO_PAYABLE), balance(to_store, INTERCO_RECEIVABLE))
        if amount > owed:
            from apps.shops.currency import angka
            raise EntryError(f"Melebihi utang antar perusahaan yang tercatat ({angka(max(owed, ZERO))}).")
    if not approved and approvals.required(from_store, "intercompany", amount, actor):
        return approvals.submit(from_store, "intercompany", amount,
            f"{dict(E.KINDS)[kind]} {from_store.name} → {to_store.name}: {description}",
            {"to_store": to_store.pk, "kind": kind, "entry_date": entry_date.isoformat(), "amount": str(amount),
                "description": description, "from_code": from_code, "to_code": to_code}, actor, subject=from_store)
    entry = E.objects.create(organization_id=from_store.organization_id, kind=kind,
        number=next_number(from_store, "TAP", entry_date), from_store=from_store, to_store=to_store,
        entry_date=entry_date, amount=amount, description=description, from_code=from_code, to_code=to_code,
        created_by=actor)
    try:
        post(entry, strict=True, actor=actor)
    except LedgerError as error:
        raise EntryError(str(error)) from error
    return entry


def create_from_payload(store, p, actor):
    """What an approval runs (``approvals.EXECUTORS``), as the person who asked, who was admin of both."""
    import datetime

    from apps.shops.audit import log
    from apps.shops.models import Store
    other = Store.objects.get(pk=p["to_store"])
    with rls.companies([store.pk, other.pk]):
        entry = create(store, other, kind=p["kind"], entry_date=datetime.date.fromisoformat(p["entry_date"]),
            amount=Decimal(p["amount"]), description=p["description"], from_code=p["from_code"], to_code=p["to_code"],
            actor=actor, approved=True)
        for company in (store, other):
            log(company, actor, "intercompany.entry_created", entry, number=entry.number, amount=entry.amount,
                approved=True)


@transaction.atomic
def void(entry, *, reason, actor=None):
    """Reverse both entries today."""
    entry = E.objects.select_for_update(of=("self",)).select_related("from_store", "to_store").get(pk=entry.pk)
    if entry.voided_at:
        raise EntryError("Transaksi ini sudah dibatalkan.")
    reason = (reason or "").strip()[:300]
    if len(reason) < 5:
        raise EntryError("Tulis alasan pembatalannya (minimal 5 huruf).")
    if is_matched(entry__source_type=SOURCE, entry__source_id=str(entry.pk), entry__superseded=False):
        raise EntryError("Transaksi ini sudah dicocokkan dengan mutasi bank di salah satu perusahaan. Batalkan "
            "pencocokannya dulu di Rekonsiliasi bank.")
    try:
        for store in (entry.from_store, entry.to_store):
            reverse_source(store, SOURCE, entry.pk, strict=True, actor=actor, date=timezone.localdate(),
                memo=f"Batal {entry.number}: {reason}")
    except LedgerError as error:
        raise EntryError(str(error)) from error
    entry.voided_at, entry.voided_by, entry.void_reason = timezone.now(), actor, reason
    entry.save(update_fields=["voided_at", "voided_by", "void_reason"])
    return entry


@register_backlog
def post_unposted_entries():
    """An entry missing in either book (a failed posting) is completed by the worker."""
    from django.db.models import Count

    from .models import JournalEntry
    booked = {row["source_id"]: row["n"] for row in JournalEntry.objects.filter(source_type=SOURCE, superseded=False)
        .order_by().values("source_id").annotate(n=Count("id"))}
    posted = 0
    for entry in E.objects.filter(voided_at__isnull=True).select_related("from_store", "to_store"):
        if booked.get(str(entry.pk), 0) < 2:
            post(entry)
            posted += 1
    return posted


def choices(store):
    """The money and expense accounts of one company, for the form."""
    from .bank import bank_accounts
    return {"bank": [{"code": b.account.code, "name": b.name} for b in bank_accounts(store)],
        "expense": [{"code": a.code, "name": f"{a.code} {a.name}"} for a in sorted(chart_of_accounts(store).values(),
            key=lambda a: a.code) if a.type == "expense" and not is_cash_code(a.code)]}
