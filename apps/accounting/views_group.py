"""Grup perusahaan: transactions between companies, ownership, one chart, the consolidated statements and the tax
board. Every page works on the companies of the open company's Organization (the tax board: on every company the person
keeps the books of) and checks the person's role in each of them, never only in the open one."""
import datetime
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from apps.orders.forms import typed_amount
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import rls
from apps.shops.audit import log as audit_log
from apps.shops.dates import parse_date
from apps.shops.permissions import roles

from . import (
    classic,
    consolidation,
    exports,
    group_accounts,
    idempotency,
    intercompany_entries,
    portfolio,
    reports,
)
from .ledger import entries_for
from .models import ApprovalRequest, GroupMember, IntercompanyEntry
from .views_books import _d, _short
from .views_intercompany import _admin_of

LOGIN = "/login/"
VIEW_ROLES = roles("books.view")


def group_stores(store):
    """The companies of the open company's group, itself included."""
    if not store.organization_id:
        return [store]
    return list(store.organization.stores.order_by("name", "pk"))


def _alone(request, store, title):
    return render(request, "merchant/group_alone.html", _merchant_context(request, store, title=title))


def _readable(user, stores):
    allowed = {s.pk for s in portfolio.companies(user)}
    return [s for s in stores if s.pk in allowed]


def _amount(raw, what, *, empty=Decimal(0)):
    """A typed amount or percentage; ``empty`` when nothing was typed."""
    raw = (raw or "").strip()
    if not raw:
        return empty
    try:
        value = Decimal(typed_amount(raw.lstrip("-")))
        if not value.is_finite() or value >= 10 ** 12:
            raise ValueError
    except (ArithmeticError, ValueError) as error:
        raise ValueError(f"{what} “{raw[:30]}” bukan angka yang benar.") from error
    return -value if raw.startswith("-") else value


# --- transactions between companies ---

@login_required(login_url=LOGIN)
def merchant_ic_entries(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    others = [s for s in group_stores(store) if s.pk != store.pk]
    if not others:
        return _alone(request, store, "Transaksi antar perusahaan")
    rows = IntercompanyEntry.objects.filter(Q(from_store=store) | Q(to_store=store)).select_related("from_store",
        "to_store")[:200]
    with rls.companies([store.pk, *[s.pk for s in others]]):     # the documents between them, not the other's books
        pairs = [{"store": s, "balance": intercompany_entries.pair_balance(store, s)} for s in others]
    return render(request, "merchant/ic_entries.html", _merchant_context(request, store, rows=rows, pairs=pairs,
        owed=sum((max(p["balance"], 0) for p in pairs), Decimal(0)),
        owing=sum((max(-p["balance"], 0) for p in pairs), Decimal(0)),
        can_create=_admin_of(request.user, store) and any(_admin_of(request.user, s) for s in others)))


def _entry_from_post(store, targets, post):
    """What ``intercompany_entries.create`` takes, read from the form as seen from the open company."""
    other = next((s for s in targets if str(s.pk) == post.get("other")), None)
    if other is None:
        raise intercompany_entries.EntryError("Pilih perusahaan lawannya. Anda harus admin di kedua perusahaan.")
    kind, giving = post.get("kind", ""), post.get("arah") != "in"
    wants = intercompany_entries.SIDES.get(kind, ("bank", "bank"))
    mine, theirs = wants if giving else wants[::-1]
    my_code, their_code = post.get(f"mine_{mine}", ""), post.get(f"theirs_{theirs}", "")
    day = parse_date(post.get("entry_date") or "")
    if day is None:
        raise intercompany_entries.EntryError("Isi tanggalnya.")
    return {"from_store": store if giving else other, "to_store": other if giving else store, "kind": kind,
        "entry_date": day, "amount": _amount(post.get("amount"), "Jumlah"), "description": post.get("description", ""),
        "from_code": my_code if giving else their_code, "to_code": their_code if giving else my_code}


@login_required(login_url=LOGIN)
def merchant_ic_entry_new(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("intercompany.create"))
    if len(group_stores(store)) < 2:
        return _alone(request, store, "Transaksi antar perusahaan")
    targets = [s for s in group_stores(store) if s.pk != store.pk and _admin_of(request.user, s)]
    key = request.POST.get("idem") or idempotency.new_key()
    if request.method == "POST":
        with idempotency.once(store, "ic_entry", key) as run:
            if run.repeat:
                messages.info(request, "Transaksi ini sudah disimpan.")
                return redirect("merchant-ic-entries")
            try:
                fields = _entry_from_post(store, targets, request.POST)
                with rls.companies([fields["from_store"].pk, fields["to_store"].pk]):
                    made = intercompany_entries.create(**fields, actor=request.user)
                    if not isinstance(made, ApprovalRequest):
                        for company in (fields["from_store"], fields["to_store"]):
                            audit_log(company, request.user, "intercompany.entry_created", made, number=made.number,
                                amount=str(made.amount))
            except ValueError as error:
                messages.error(request, f"Belum disimpan: {error}")
            else:
                run.finish(made.pk)
                if isinstance(made, ApprovalRequest):
                    messages.info(request, "Transaksi ini menunggu persetujuan. Belum ada yang dibukukan.")
                    return redirect("merchant-ic-entries")
                messages.success(request, f"{made.number} dibukukan di {made.from_store.name} dan {made.to_store.name}.")
                return redirect("merchant-ic-entry", entry_id=made.pk)
    choices = {}
    for target in targets:
        with rls.companies([target.pk]):
            choices[str(target.pk)] = {"name": target.name, **intercompany_entries.choices(target)}
    return render(request, "merchant/ic_entry_new.html", _merchant_context(request, store, targets=targets,
        kinds=IntercompanyEntry.KINDS, sides=intercompany_entries.SIDES, mine=intercompany_entries.choices(store),
        choices=choices, post=request.POST, today=timezone.localdate().isoformat(), idem_key=key))


@login_required(login_url=LOGIN)
def merchant_ic_entry(request, entry_id):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    entry = get_object_or_404(IntercompanyEntry.objects.select_related("from_store", "to_store", "created_by",
        "voided_by"), Q(from_store=store) | Q(to_store=store), pk=entry_id)
    may_void = _admin_of(request.user, entry.from_store) and _admin_of(request.user, entry.to_store)
    if request.method == "POST":
        if not may_void:
            raise Http404
        try:
            with rls.companies([entry.from_store_id, entry.to_store_id]):
                intercompany_entries.void(entry, reason=request.POST.get("reason", ""), actor=request.user)
                for company in (entry.from_store, entry.to_store):
                    audit_log(company, request.user, "intercompany.entry_voided", entry, number=entry.number,
                        reason=request.POST.get("reason", "")[:300])
        except intercompany_entries.EntryError as error:
            messages.error(request, f"Belum dibatalkan: {error}")
        else:
            messages.success(request, f"{entry.number} dibatalkan di kedua perusahaan.")
        return redirect("merchant-ic-entry", entry_id=entry.pk)
    return render(request, "merchant/ic_entry.html", _merchant_context(request, store, entry=entry, may_void=may_void,
        journal=entries_for(store, [(intercompany_entries.SOURCE, entry.pk)]),
        other=entry.to_store if entry.from_store_id == store.pk else entry.from_store))


# --- ownership ---

@login_required(login_url=LOGIN)
def merchant_group_structure(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    stores = group_stores(store)
    if len(stores) < 2:
        return _alone(request, store, "Struktur grup")
    typed, refused = {}, None
    with rls.companies([s.pk for s in stores]):
        saved = {m.store_id: m for m in GroupMember.objects.filter(store__in=stores).select_related("parent")}
        if request.method == "POST":
            _require_roles(request, store, roles("group.manage"))
            typed = request.POST
            try:
                refused = _save_member(request, stores, saved)
            except (consolidation.ConsolidationError, ValueError) as error:
                messages.error(request, f"Belum disimpan: {error}")
                refused = typed.get("company")
            else:
                return redirect("merchant-group-structure")
    rows = [{"store": s, "member": saved.get(s.pk), "may": _admin_of(request.user, s),
        "typed": typed if str(s.pk) == refused else None} for s in stores]
    return render(request, "merchant/group_structure.html", _merchant_context(request, store, rows=rows, stores=stores,
        differences=GroupMember.DIFFERENCES, can_edit=_admin_of(request.user, store)))


def _save_member(request, stores, saved):
    post = request.POST
    by_id = {str(s.pk): s for s in stores}
    company = by_id.get(post.get("company"))
    if company is None:
        raise Http404
    parent = by_id.get(post.get("parent") or "")
    old = saved.get(company.pk)
    for involved in (company, parent, old.parent if old else None):
        if involved is not None and not _admin_of(request.user, involved):
            raise ValueError(f"Anda bukan admin di {involved.name}.")
    row = GroupMember.objects.filter(store=company).first() or GroupMember(store=company)
    row.parent = parent
    row.percent = _amount(post.get("percent"), "Persentase", empty=Decimal(100))
    row.since = parse_date(post.get("since") or "") if parent else None
    row.cost = _amount(post.get("cost"), "Harga perolehan") if parent else Decimal(0)
    row.equity_at_since = _amount(post.get("equity_at_since"), "Kekayaan bersih", empty=None) if parent else None
    row.difference = post.get("difference") if post.get("difference") in dict(GroupMember.DIFFERENCES) else (
        GroupMember.GOODWILL)
    row.updated_by = request.user
    consolidation.check_ownership(stores, row)
    row.save()
    for involved in {company, parent} - {None}:
        audit_log(involved, request.user, "group.ownership_set", row, label=company.name, percent=str(row.percent),
            parent=parent.name if parent else "", cost=str(row.cost))
    messages.success(request, f"Kepemilikan {company.name} disimpan.")


# --- one chart of accounts ---

@login_required(login_url=LOGIN)
def merchant_group_accounts(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    everyone = group_stores(store)
    if len(everyone) < 2:
        return _alone(request, store, "Bagan akun grup")
    stores = _readable(request.user, everyone)
    with rls.companies([s.pk for s in stores]):
        if request.method == "POST":
            _require_roles(request, store, roles("group.manage"))
            source = next((s for s in stores if str(s.pk) == request.POST.get("source")), None)
            if source is None:
                raise Http404
            code = request.POST.get("code", "")[:10]
            targets = [s for s in stores if s.pk != source.pk and _admin_of(request.user, s)]
            try:
                changed = group_accounts.share(code, source, targets)
            except group_accounts.SharedAccountError as error:
                messages.error(request, f"Belum disamakan: {error}")
            else:
                for company in changed:
                    audit_log(company, request.user, "group.account_shared", company, label=code, source=source.name)
                messages.success(request, f"Akun {code} disamakan di {len(changed)} perusahaan." if changed
                    else f"Akun {code} sudah sama di perusahaan yang Anda kelola.")
            return redirect("merchant-group-accounts")
        rows = group_accounts.compare(stores)
    return render(request, "merchant/group_accounts.html", _merchant_context(request, store, rows=rows, stores=stores,
        hidden=[s for s in everyone if s not in stores], can_edit=_admin_of(request.user, store),
        clashes=sum(1 for r in rows if r["name_differs"] or r["type_differs"]),
        missing=sum(1 for r in rows if r["missing"])))


# --- consolidated statements ---

TABS = [("laba-rugi", "Laba rugi"), ("neraca", "Neraca"), ("arus-kas", "Arus kas"), ("eliminasi", "Eliminasi"),
    ("lembar-kerja", "Lembar kerja")]


def _shares(r):
    """The attribution lines under the profit and loss: the owners' part and the outside owners' part."""
    rows = [classic._row("head", 0, "LABA (RUGI) BERSIH YANG DAPAT DIATRIBUSIKAN KEPADA"),
        classic._row("line", 1, "Pemilik entitas induk", r["income"]["attributed"])]
    rows += [classic._row("line", 1, f"Kepentingan nonpengendali · {m.store.name}", amount)
        for m, amount in r["income"]["outside"]]
    return rows


def _statement_rows(r, tab):
    """The classic rows of one tab, without account codes: a consolidated line belongs to no single ledger."""
    if tab == "neraca":
        found = classic.balance_sheet(r["position"])
    elif tab == "arus-kas":
        found = classic.cash_flow(r["cash"])
    else:
        found = classic.profit_loss(r["income"])
        if r["income"]["outside"]:
            found += _shares(r)
    return [{**row, "code": "", "previous": None} for row in found]


def _workbook(r, name):
    from openpyxl import Workbook
    book = Workbook()
    during = f"{r['start']:%d/%m/%Y} s.d. {r['end']:%d/%m/%Y}"
    for index, (tab, title) in enumerate(TABS):
        sheet = exports.Sheet(book, title, first=index == 0)
        sheet.line(name, bold=True, size=14)
        sheet.line(f"{title} konsolidasi · " + (f"per {r['end']:%d/%m/%Y}" if tab == "neraca" else during),
            color="526685")
        sheet.blank()
        if tab == "eliminasi":
            sheet.header("Akun", "Debit", "Kredit")
            for journal in r["journals"]:
                sheet.section(journal["title"], 3)
                for line in journal["lines"]:
                    sheet.add(line["name"], line["debit"] or None, line["credit"] or None)
        elif tab == "lembar-kerja":
            stores = r["worksheet"]["stores"]
            sheet.header("Akun", *[s.name for s in stores], "Eliminasi", "Konsolidasi")
            for part in r["worksheet"]["parts"]:
                sheet.section(part["title"], len(stores) + 3)
                for row in part["rows"]:
                    sheet.add(f"{row['code']} {row['name']}".strip(), *row["cells"], row["elimination"], row["total"],
                        total=bool(row.get("sum")))
        else:
            sheet.header("Keterangan", "Jumlah")
            for row in _statement_rows(r, tab):
                if row["kind"] == "head":
                    sheet.section(row["label"], 2)
                else:
                    sheet.add("   " * row["level"] + row["label"], row["amount"], total=row["kind"] in ("sub", "grand"),
                        bold=row["kind"] == "key")
        sheet.finish("B5" if tab == "lembar-kerja" else "A5")
    return book


@login_required(login_url=LOGIN)
def merchant_consolidation(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    stores = group_stores(store)
    if len(stores) < 2:
        return _alone(request, store, "Laporan konsolidasi")
    today = timezone.localdate()
    preset = request.GET.get("period", "this_year")
    typed = parse_date(request.GET.get("start") or ""), parse_date(request.GET.get("end") or "")
    start, end, _label = reports.period(preset, today, *typed)
    if all(typed):
        preset = "custom"
    tab = request.GET.get("lihat") if request.GET.get("lihat") in dict(TABS) else "laba-rugi"
    shown = {"start": start, "end": end, "preset": preset, "presets": reports.PRESETS, "tabs": TABS, "tab": tab,
        "qs": f"start={start:%Y-%m-%d}&end={end:%Y-%m-%d}", "company": store.organization.name}
    readable = {s.pk for s in _readable(request.user, stores)}
    closed = [s for s in stores if s.pk not in readable]
    if closed:       # half a group is not a consolidation, and the other half is not theirs to read
        return render(request, "merchant/consolidation.html", _merchant_context(request, store, closed=closed, **shown))
    try:
        with rls.companies([s.pk for s in stores]):
            r = consolidation.build(stores, start, end)
    except consolidation.ConsolidationError as error:
        return render(request, "merchant/consolidation.html", _merchant_context(request, store, error=str(error),
            **shown))
    if request.GET.get("format") == "xlsx":
        audit_log(store, request.user, "report.exported", store, label=f"Laporan konsolidasi {start} s.d. {end}")
        return exports.response(_workbook(r, store.organization.name), f"konsolidasi-{start}-{end}.xlsx")
    during = f"Untuk periode {_d(start)} sampai dengan {_d(end)}"
    return render(request, "merchant/consolidation.html", _merchant_context(request, store, r=r, **shown,
        rows=_statement_rows(r, tab) if tab in ("laba-rugi", "neraca", "arus-kas") else [],
        title={"laba-rugi": "Laporan Laba Rugi Konsolidasi", "neraca": "Laporan Posisi Keuangan Konsolidasi",
            "arus-kas": "Laporan Arus Kas Konsolidasi"}.get(tab, ""),
        during=f"Per {_d(end)}" if tab == "neraca" else during,
        col1=_short(end) if tab == "neraca" else f"{_short(start)} – {_short(end)}"))


# --- tax board ---

@login_required(login_url=LOGIN)
def merchant_group_tax(request):
    from apps.tax import group_board
    store = _staff_store(request)
    stores = portfolio.companies(request.user)
    if not stores:
        raise Http404
    today = timezone.localdate()
    day = parse_date(f"{request.GET.get('month') or ''}-01") or today.replace(day=1)
    if not 2000 <= day.year <= 2100:
        day = today.replace(day=1)
    with rls.companies([s.pk for s in stores]):
        board = group_board.build(stores, day.year, day.month, today)
    before, after = day - datetime.timedelta(days=1), day + datetime.timedelta(days=32)
    return render(request, "merchant/group_tax.html", _merchant_context(request, store, b=board, day=day,
        prev=f"{before:%Y-%m}", next=f"{after:%Y-%m}", activity=datetime.date(*board["activity"], 1)))
