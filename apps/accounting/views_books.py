"""Back-office pages for kas & bank, bank reconciliation, the journal, account ledgers, fixed
assets, and the profit-and-loss and cash-flow statements."""
import csv
import datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q, Sum
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import listing
from apps.shops.audit import trail as audit_trail
from apps.shops.currency import angka
from apps.shops.models import AuditLog
from apps.shops.permissions import roles

from . import assets as asset_service
from . import bank as bank_service
from . import idempotency, recon_center, recon_engine, reports
from .attachments import for_record as attachment_list
from .ledger import (
    ACCUMULATED_DEPRECIATION,
    CONTROL_ACCOUNTS,
    EQUITY,
    LOANS,
    PAYABLE,
    LedgerError,
    chart_of_accounts,
    entries_for,
    is_cash_code,
    locked_through,
    reverse_entry,
)
from .models import (
    ASSET_GROUPS,
    Account,
    BankAccount,
    BankRule,
    BankStatementLine,
    CashTransaction,
    FixedAsset,
    JournalEntry,
    JournalLine,
)
from .reports import SOURCE_LABELS, source_link

VIEW_ROLES = roles("books.view")
EDIT_ROLES = roles("books.edit")
LOGIN = "/login/"


def _store(request, roles=VIEW_ROLES):
    store = _staff_store(request)
    _require_roles(request, store, roles)
    return store


def _can_edit(request, store):
    return store.owner_id == request.user.id or store.staff_members.filter(
        user=request.user, role__in=EDIT_ROLES).exists()


def _date(value, default=None):
    try:
        return datetime.date.fromisoformat(value) if value else default
    except ValueError:
        return default


def _amount(value):
    """A rupiah amount typed as 1.250.000 or 1250000 or 1250000,50."""
    text = str(value or "").strip().replace(" ", "")
    if not text:
        return Decimal(0)
    parsed = bank_service.parse_amount(text)
    if parsed is None:
        raise InvalidOperation(value)
    return parsed


def _audit(request, store, action, obj, **details):
    AuditLog.objects.create(store=store, actor=request.user, action=action,
        object_type=type(obj).__name__, object_id=str(obj.pk), details=details)


def _posting_accounts(store, *, exclude_cash=True):
    accounts = sorted(chart_of_accounts(store).values(), key=lambda a: a.code)
    extra = Account.objects.filter(store=store).exclude(code__in=[a.code for a in accounts])
    accounts += list(extra)
    accounts.sort(key=lambda a: a.code)
    if exclude_cash:
        accounts = [a for a in accounts if not is_cash_code(a.code)]
    return [a for a in accounts if a.code not in CONTROL_ACCOUNTS]


def _grouped(accounts):
    labels = dict(Account.TYPES)
    groups = {}
    for account in accounts:
        groups.setdefault(labels.get(account.type, account.type), []).append(account)
    return list(groups.items())


# ---------------------------------------------------------------------------
# Kas & bank
# ---------------------------------------------------------------------------

@login_required(login_url=LOGIN)
def merchant_bank_accounts(request):
    store = _store(request)
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        try:
            account = bank_service.add_bank_account(store, name=request.POST.get("name", ""),
                kind=request.POST.get("kind", "bank") if request.POST.get("kind") in
                    dict(BankAccount.KINDS) else "bank",
                bank_name=request.POST.get("bank_name", ""),
                account_number=request.POST.get("account_number", ""))
        except bank_service.BankError as error:
            messages.error(request, str(error))
        else:
            _audit(request, store, "bank_account.created", account, name=account.name)
            messages.success(request, f"Rekening {account.name} ditambahkan "
                f"(akun {account.account.code}).")
            return redirect("merchant-bank-account", account.pk)
        return redirect("merchant-bank-accounts")
    accounts = bank_service.bank_accounts(store)
    book = bank_service.balances(store, accounts)
    for account in accounts:
        account.book_balance = book[account.id]
        account.summary = bank_service.reconciliation_summary(account)
    recent = (CashTransaction.objects.filter(store=store)
        .select_related("bank_account", "to_bank_account")[:15])
    return render(request, "merchant/bank_accounts.html", _merchant_context(request, store,
        accounts=accounts, total=sum(book.values(), Decimal(0)), recent=recent,
        kinds=BankAccount.KINDS, can_edit=_can_edit(request, store)))


@login_required(login_url=LOGIN)
def merchant_bank_account(request, account_id):
    """Rekonsiliasi: the bank's statement on the left, the books on the right."""
    store = _store(request)
    bank = get_object_or_404(BankAccount.objects.select_related("account"), pk=account_id,
        store=store)
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        return _reconcile_action(request, store, bank)
    tab = request.GET.get("tab", "match")
    lines = bank.statement_lines.select_related("matched_line__entry")
    if tab == "match":
        shown = list(lines.filter(status=BankStatementLine.UNMATCHED)[:100])
        for line in shown:
            line.suggestions = bank_service.suggestions(line)
        recon_engine.annotate(shown, bank)
    else:
        shown = []
    rows, lf = listing.narrow(request, lines.order_by("-date", "-id"), day="date", keep=("tab",),
        search=("description", "reference")) if tab == "all" else ([], {})
    open_lines = list(bank_service.open_ledger_lines(bank)[:300])
    summary = bank_service.reconciliation_summary(bank)
    return render(request, "merchant/bank_account.html", _merchant_context(request, store,
        bank=bank, tab=tab, lines=shown, page=listing.page(request, rows), lf=lf, open_lines=open_lines, summary=summary,
        rules=recon_engine.rules_for(bank) if tab == "rules" else [], directions=BankRule.DIRECTIONS,
        breaks=recon_center.running_breaks(bank)[:5],
        accounts=_grouped(_posting_accounts(store)), can_edit=_can_edit(request, store),
        today=timezone.localdate().isoformat(), feed=getattr(bank, "feed", None), feed_ready=_feed_ready(bank)))


def _plain_amount(request, name):
    """A figure the page itself put in a hidden field ("6500.00"); anything else is refused, never guessed."""
    from decimal import InvalidOperation
    try:
        return Decimal(request.POST.get(name) or 0)
    except InvalidOperation as error:
        raise bank_service.BankError("Jumlah tidak terbaca.") from error


def _done_text(done):
    parts = [(done.get("ledger"), "dengan pembukuan"), (done.get("invoices"), "pembayaran invoice"),
        (done.get("bills"), "pembayaran tagihan"), (done.get("rules"), "dengan aturan")]
    return ", ".join(f"{count} {label}" for count, label in parts if count)


def _rule_action(request, store, bank, action, back):
    if action == "rule_delete":
        rule = get_object_or_404(BankRule, pk=request.POST.get("rule"), store=store)
        _audit(request, store, "bank_rule.deleted", bank, words=rule.words, account=rule.account_code)
        rule.delete()
        messages.success(request, "Aturan dihapus.")
        return back
    try:
        rule = recon_engine.save_rule(store, words=request.POST.get("words", ""),
            account_code=request.POST.get("account", ""), direction=request.POST.get("direction", BankRule.ANY),
            bank_account=None if request.POST.get("all_accounts") else bank,
            description=request.POST.get("description", "").strip(), auto=bool(request.POST.get("auto")),
            actor=request.user)
    except bank_service.BankError as error:
        messages.error(request, str(error))
        return back
    _audit(request, store, "bank_rule.saved", bank, words=rule.words, account=rule.account_code)
    messages.success(request, f"Aturan \u201c{rule.words}\u201d disimpan.")
    return back


def _feed_ready(bank):
    """Mutasi otomatis is offered for a bank (not cash) account once the partner has Brick keys."""
    from .bank_feeds import keys
    return bank.kind == "bank" and keys().ready


def _reconcile_action(request, store, bank):
    action = request.POST.get("action")
    back = redirect(f"{request.path}?tab={request.POST.get('tab', 'match')}")
    if action == "import":
        upload = request.FILES.get("file")
        if not upload:
            messages.error(request, "Pilih file mutasi rekening (CSV atau Excel).")
            return back
        if upload.size > 5 * 1024 * 1024:
            messages.error(request, "File terlalu besar (maksimal 5 MB).")
            return back
        try:
            rows, skipped = bank_service.parse_statement(upload.read())
        except bank_service.BankError as error:
            messages.error(request, str(error))
            return back
        added, duplicates = bank_service.import_statement(bank, rows)
        done = recon_engine.auto_reconcile(bank, actor=request.user)
        auto = sum(done.values())
        _audit(request, store, "bank_statement.imported", bank, added=added,
            duplicates=duplicates, auto_matched=auto, **{f"auto_{k}": v for k, v in done.items()})
        note = f"{added} mutasi baru diimpor"
        if auto:
            note += f", {auto} langsung cocok ({_done_text(done)})"
        if duplicates:
            note += f", {duplicates} sudah ada sebelumnya"
        if skipped:
            note += f", {skipped} baris dilewati (saldo/pending)"
        messages.success(request, note + ".")
        return back
    if action == "auto":
        done = recon_engine.auto_reconcile(bank, actor=request.user)
        auto = sum(done.values())
        _audit(request, store, "bank_statement.auto_matched", bank, matched=auto, **done)
        if auto:
            messages.success(request, f"{auto} mutasi dicocokkan otomatis: {_done_text(done)}.")
        else:
            messages.info(request, "Tidak ada mutasi dengan pasangan pasti. Cocokkan sisanya satu per satu.")
        return back
    if action in ("rule_save", "rule_delete"):
        return _rule_action(request, store, bank, action, back)
    statement = get_object_or_404(BankStatementLine, pk=request.POST.get("line"),
        bank_account=bank)
    try:
        if action == "match":
            journal_line = get_object_or_404(JournalLine, pk=request.POST.get("journal_line"),
                account=bank.account)
            bank_service.match_line(statement, journal_line, actor=request.user)
            messages.success(request, "Mutasi dicocokkan.")
        elif action == "group":
            picked = list(JournalLine.objects.filter(pk__in=request.POST.getlist("journal_line"),
                account=bank.account).select_related("entry"))
            bank_service.match_group(statement, picked, actor=request.user)
            _audit(request, store, "bank_statement.group_matched", bank, line=statement.pk, lines=len(picked))
            messages.success(request, f"Mutasi dicocokkan dengan {len(picked)} baris pembukuan.")
        elif action == "receive":
            from apps.tax.models import Invoice
            invoices = list(Invoice.objects.filter(store=store, pk__in=request.POST.getlist("doc"))
                .select_related("order__customer").prefetch_related("payments", "credit_notes"))
            receipt = recon_engine.receive(statement, invoices, withheld=_plain_amount(request, "withheld"),
                fee=_plain_amount(request, "fee"), actor=request.user)
            _audit(request, store, "bank_statement.invoice_received", bank, line=statement.pk,
                receipt=receipt.number, invoices=[i.number for i in invoices])
            messages.success(request, f"Penerimaan {receipt.number} dicatat untuk "
                f"{', '.join(i.number for i in invoices)} dan dicocokkan.")
        elif action == "pay":
            from .models import Bill
            bills = list(Bill.objects.filter(store=store, pk__in=request.POST.getlist("doc"))
                .select_related("supplier").prefetch_related("payments"))
            count = recon_engine.pay(statement, bills, fee=_plain_amount(request, "fee"), actor=request.user)
            _audit(request, store, "bank_statement.bill_paid", bank, line=statement.pk, payments=count)
            messages.success(request, f"{count} tagihan dibayar dan dicocokkan.")
        elif action == "apply_rule":
            rule = get_object_or_404(BankRule, pk=request.POST.get("rule"), store=store)
            recon_engine.apply_rule(statement, rule, actor=request.user)
            messages.success(request, f"Dicatat ke akun {rule.account_code} dengan aturan \u201c{rule.words}\u201d.")
        elif action == "create":
            bank_service.create_and_match(statement, account_code=request.POST.get("account", ""),
                description=request.POST.get("description", "").strip(),
                contact=request.POST.get("contact", ""), actor=request.user)
            note = "Transaksi dicatat dan dicocokkan."
            if request.POST.get("save_rule") and request.POST.get("rule_words", "").strip():
                try:
                    rule = recon_engine.save_rule(store, words=request.POST["rule_words"],
                        account_code=request.POST.get("account", ""),
                        direction=BankRule.IN if statement.amount > 0 else BankRule.OUT,
                        description=request.POST.get("description", "").strip(), actor=request.user)
                except bank_service.BankError as error:
                    messages.error(request, f"Aturan tidak disimpan: {error}")
                else:
                    _audit(request, store, "bank_rule.saved", bank, words=rule.words, account=rule.account_code)
                    note += f" Aturan \u201c{rule.words}\u201d disimpan untuk mutasi berikutnya."
            messages.success(request, note)
        elif action == "unmatch":
            bank_service.unmatch_line(statement)
            messages.success(request, "Pencocokan dibatalkan.")
        elif action == "ignore":
            bank_service.ignore_line(statement)
            messages.success(request, "Mutasi diabaikan.")
        elif action == "restore":
            bank_service.unmatch_line(statement)
        else:
            raise Http404
    except (bank_service.BankError, LedgerError) as error:
        messages.error(request, str(error))
    return back


@login_required(login_url=LOGIN)
def merchant_cash_new(request):
    """Terima uang / kirim uang / transfer antar rekening."""
    store = _store(request, EDIT_ROLES)
    banks = bank_service.bank_accounts(store)
    kind = request.POST.get("kind") or request.GET.get("kind") or CashTransaction.SPEND
    if kind not in dict(CashTransaction.KINDS):
        kind = CashTransaction.SPEND
    if request.method == "POST":
        with idempotency.once(store, "cash", request.POST.get("idem")) as run:
            if run.repeat:
                messages.info(request, "Transaksi ini sudah dicatat.")
                return redirect("merchant-cash-detail", run.earlier) if run.earlier else redirect("merchant-bank-accounts")
            try:
                bank = next(b for b in banks if str(b.pk) == request.POST.get("bank_account"))
                target = next((b for b in banks if str(b.pk) == request.POST.get("to_bank_account")),
                    None)
                lines = [(code, text, _amount(value)) for code, text, value in zip(
                    request.POST.getlist("account[]"), request.POST.getlist("line_description[]"),
                    request.POST.getlist("amount[]"), strict=False)]
                txn = bank_service.record_cash_transaction(store, kind=kind, bank_account=bank,
                    date=_date(request.POST.get("date"), timezone.localdate()), lines=lines,
                    contact=request.POST.get("contact", ""), reference=request.POST.get("reference", ""),
                    description=request.POST.get("description", ""), tax=_amount(request.POST.get("tax")),
                    to_bank_account=target, amount=_amount(request.POST.get("amount")),
                    actor=request.user)
            except StopIteration:
                messages.error(request, "Pilih rekening.")
            except (bank_service.BankError, LedgerError, InvalidOperation) as error:
                messages.error(request, f"Gagal: {error}" if str(error) else "Jumlah tidak valid.")
            else:
                run.finish(txn.pk)
                _audit(request, store, "cash.created", txn, kind=kind, total=str(txn.total))
                messages.success(request, f"{txn.get_kind_display()} Rp{txn.total:,.0f} dicatat."
                    .replace(",", "."))
                if request.POST.get("next") == "new":
                    return redirect(f"{request.path}?kind={kind}&bank={txn.bank_account_id}")
                return redirect("merchant-cash-detail", txn.pk)
    return render(request, "merchant/cash_new.html", _merchant_context(request, store,
        kind=kind, kinds=CashTransaction.KINDS, banks=banks,
        selected_bank=request.GET.get("bank") or request.POST.get("bank_account") or (
            banks[0].pk if banks else ""),
        accounts=_grouped(_posting_accounts(store)), today=timezone.localdate().isoformat(),
        locked_through=locked_through(store), post=request.POST,
        idem_key=request.POST.get("idem") if request.POST.get("next") != "new" and request.POST.get("idem")
            else idempotency.new_key(),
        suggested={"receive": EQUITY, "spend": "6900"}.get(kind, "")))


@login_required(login_url=LOGIN)
def merchant_cash_detail(request, txn_id):
    store = _store(request)
    txn = get_object_or_404(CashTransaction.objects.select_related(
        "bank_account__account", "to_bank_account", "created_by"), pk=txn_id, store=store)
    if request.method == "POST" and request.POST.get("action") == "void":
        _require_roles(request, store, EDIT_ROLES)
        try:
            bank_service.void_cash_transaction(txn, actor=request.user)
        except (bank_service.BankError, LedgerError) as error:
            messages.error(request, str(error))
        else:
            _audit(request, store, "cash.voided", txn)
            messages.success(request, "Transaksi dibatalkan dan jurnalnya dibalik.")
        return redirect("merchant-cash-detail", txn.pk)
    journal = entries_for(store, [("cash", txn.pk)])
    matched = BankStatementLine.objects.filter(Q(matched_line__entry__in=journal)
        | Q(extra_lines__journal_line__entry__in=journal)).first()
    from .ledger import control_tie
    # The account the money left or reached must move by the transaction's total (nothing once voided).
    expected = 0 if txn.voided else (txn.total if txn.kind == CashTransaction.RECEIVE else -txn.total)
    ledger_tie = control_tie(journal, txn.bank_account.account.code, expected, label=txn.bank_account.name,
        document_label="nilai transaksi")
    return render(request, "merchant/cash_detail.html", _merchant_context(request, store,
        attachments=attachment_list(store, "cash", txn.pk), attach_kind="cash", attach_id=txn.pk,
        audit=audit_trail(store, txn),
        txn=txn, items=txn.lines.select_related("account"), journal=journal, matched=matched, ledger_tie=ledger_tie,
        can_edit=_can_edit(request, store)))


# ---------------------------------------------------------------------------
# Jurnal & buku besar
# ---------------------------------------------------------------------------

@login_required(login_url=LOGIN)
def merchant_journal_list(request):
    store = _store(request)
    entries = JournalEntry.objects.filter(store=store).annotate(
        amount=Sum("lines__debit")).select_related("created_by")
    start, end = _date(request.GET.get("start")), _date(request.GET.get("end"))
    query = request.GET.get("q", "").strip()
    kind = request.GET.get("type", "")
    if start:
        entries = entries.filter(date__gte=start)
    if end:
        entries = entries.filter(date__lte=end)
    if query:
        entries = entries.filter(Q(memo__icontains=query) | Q(source_id__icontains=query))
    if kind == "manual":
        entries = entries.filter(source_type="journal")
    elif kind:
        entries = entries.filter(source_type=kind)
    entries = entries.order_by("-date", "-id")
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="jurnal-{store.slug}.csv"'
        writer = csv.writer(response)
        writer.writerow(["Tanggal", "No. jurnal", "Sumber", "Keterangan", "Kode akun",
            "Nama akun", "Debit", "Kredit"])
        for line in JournalLine.objects.filter(entry__in=entries).select_related(
                "entry", "account").order_by("entry__date", "entry_id", "-debit").iterator():
            writer.writerow([line.entry.date.isoformat(), f"JU-{line.entry_id}",
                SOURCE_LABELS.get(line.entry.source_type, line.entry.source_type),
                line.entry.memo, line.account.code, line.account.name, line.debit, line.credit])
        return response
    page = Paginator(entries, 50).get_page(request.GET.get("page"))
    types = (JournalEntry.objects.filter(store=store).values_list("source_type", flat=True)
        .distinct().order_by("source_type"))
    filters = request.GET.copy()
    filters.pop("page", None)
    for entry in page:
        entry.source_label = SOURCE_LABELS.get(entry.source_type, entry.source_type)
    return render(request, "merchant/journal_list.html", _merchant_context(request, store,
        page=page, start=start, end=end, query=query, kind=kind,
        types=[(t, SOURCE_LABELS.get(t, t)) for t in types if t],
        filter_query=filters.urlencode(), locked_through=locked_through(store)))


@login_required(login_url=LOGIN)
def merchant_journal_detail(request, entry_id):
    store = _store(request)
    entry = get_object_or_404(JournalEntry.objects.select_related("created_by", "reverses"),
        pk=entry_id, store=store)
    if request.method == "POST" and request.POST.get("action") == "reverse":
        _require_roles(request, store, EDIT_ROLES)
        if entry.source_type != "journal" or entry.superseded:
            messages.error(request, "Hanya jurnal umum yang belum dibatalkan yang bisa dibalik "
                "di sini. Batalkan dokumen sumbernya untuk jurnal otomatis.")
        else:
            try:
                reversal = reverse_entry(entry, date=_date(request.POST.get("date"),
                    timezone.localdate()), strict=True, actor=request.user)
            except LedgerError as error:
                messages.error(request, str(error))
            else:
                _audit(request, store, "journal.reversed", entry, reversal=reversal.pk)
                messages.success(request, "Jurnal dibalik.")
                return redirect("merchant-journal-detail", reversal.pk)
        return redirect("merchant-journal-detail", entry.pk)
    rows = sorted(entry.lines.select_related("account"), key=lambda l: (l.credit > 0, l.account.code))
    label, url = source_link(entry)
    reversal = JournalEntry.objects.filter(reverses=entry).first()
    total = sum((row.debit for row in rows), Decimal(0))
    return render(request, "merchant/journal_detail.html", _merchant_context(request, store,
        entry=entry, rows=rows, total=total, source_label=label, source_url=url,
        audit=audit_trail(store, entry), attachments=attachment_list(store, "journal", entry.pk),
        attach_kind="journal", attach_id=entry.pk,
        reversal=reversal, can_edit=_can_edit(request, store), can_reverse=entry.source_type == "journal" and not entry.superseded
            and _can_edit(request, store), today=timezone.localdate().isoformat()))


@login_required(login_url=LOGIN)
def merchant_account_ledger(request, code):
    store = _store(request)
    chart_of_accounts(store)
    account = get_object_or_404(Account, store=store, code=code)
    today = timezone.localdate()
    start = _date(request.GET.get("start"), today.replace(month=1, day=1))
    end = _date(request.GET.get("end"), today)
    ledger = reports.account_ledger(account, start=start, end=end)
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="buku-besar-{code}.csv"'
        writer = csv.writer(response)
        writer.writerow(["Tanggal", "No. jurnal", "Keterangan", "Debit", "Kredit", "Saldo"])
        writer.writerow([start.isoformat(), "", "Saldo awal", "", "", ledger["opening"]])
        for line in ledger["lines"]:
            writer.writerow([line.entry.date.isoformat(), f"JU-{line.entry_id}", line.entry.memo,
                line.debit, line.credit, line.running])
        return response
    bank = BankAccount.objects.filter(account=account).first()
    accounts = Account.objects.filter(store=store).order_by("code")
    return render(request, "merchant/account_ledger.html", _merchant_context(request, store,
        account=account, ledger=ledger, start=start, end=end, bank=bank, accounts=accounts,
        type_label=dict(Account.TYPES).get(account.type, account.type),
        debit_normal=account.type in {"asset", "expense"}))


# ---------------------------------------------------------------------------
# Aset tetap
# ---------------------------------------------------------------------------

def _funding_accounts(store):
    banks = bank_service.bank_accounts(store)
    chart = chart_of_accounts(store)
    return [(b.account.code, f"{b.name} ({b.account.code})") for b in banks] + [
        (code, f"{chart[code].name} ({code})") for code in (PAYABLE, LOANS, EQUITY)]


@login_required(login_url=LOGIN)
def merchant_assets(request):
    store = _store(request)
    today = timezone.localdate()
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        action = request.POST.get("action")
        if action == "depreciate":
            through = _date(request.POST.get("through"), today)
            posted = asset_service.depreciate(store, through=through, actor=request.user)
            total = sum((e.lines.filter(account__code=ACCUMULATED_DEPRECIATION).aggregate(
                c=Sum("credit", default=0))["c"] for e in posted), Decimal(0))
            if posted:
                messages.success(request, f"{len(posted)} jurnal penyusutan dicatat, total "
                    f"Rp{angka(total)}.")
            else:
                messages.success(request, "Penyusutan sudah tercatat sampai tanggal itu.")
            return redirect("merchant-assets")
        if action == "opening":
            try:
                created = asset_service.import_opening(store, asset_service.parse_opening(
                    request.POST.get("rows", "")), actor=request.user)
            except (asset_service.AssetError, LedgerError) as error:
                messages.error(request, f"Gagal: {error}")
                return redirect("merchant-assets")
            for asset in created:
                _audit(request, store, "asset.opening_registered", asset, cost=str(asset.cost),
                    accumulated=str(asset.opening_accumulated))
            messages.success(request, f"{len(created)} aset dari saldo awal didaftarkan; penyusutannya berlanjut "
                "dari bulan setelah tanggal saldo awal.")
            return redirect("merchant-assets")
        try:
            group = request.POST.get("group", "x")
            years = asset_service.GROUP_LIFE.get(group, 0)
            months = years * 12 if years else int(request.POST.get("useful_life_months") or 0)
            asset = asset_service.acquire(store, name=request.POST.get("name", ""),
                number=request.POST.get("number", "").strip(), group=group,
                acquired_on=_date(request.POST.get("acquired_on"), today),
                cost=_amount(request.POST.get("cost")),
                residual_value=_amount(request.POST.get("residual_value")),
                useful_life_months=months, paid_from_code=request.POST.get("paid_from", ""),
                notes=request.POST.get("notes", ""), actor=request.user)
        except (asset_service.AssetError, LedgerError, InvalidOperation, ValueError) as error:
            messages.error(request, f"Gagal: {error}")
            return redirect("merchant-assets")
        _audit(request, store, "asset.created", asset, cost=str(asset.cost))
        messages.success(request, f"Aset {asset.name} dicatat.")
        return redirect("merchant-asset-detail", asset.pk)
    items = list(FixedAsset.objects.filter(store=store))
    totals = {"cost": Decimal(0), "accumulated": Decimal(0), "book": Decimal(0)}
    due = 0
    last_month_end = today.replace(day=1) - datetime.timedelta(days=1)
    for asset in items:
        asset.accumulated = asset_service.accumulated(asset)
        asset.book_value = asset.cost - asset.accumulated
        asset.monthly = asset_service.monthly_charge(asset)
        if asset.status == FixedAsset.ACTIVE:
            totals["cost"] += asset.cost
            totals["accumulated"] += asset.accumulated
            totals["book"] += asset.book_value
            asset.due = asset_service.due(asset, last_month_end)
            due += asset.due
    return render(request, "merchant/assets.html", _merchant_context(request, store,
        assets=items, totals=totals, due=due, last_month_end=last_month_end,
        groups=ASSET_GROUPS, funding=_funding_accounts(store), today=today.isoformat(),
        can_edit=_can_edit(request, store), opening_entry=_opening_entry(store),
        unregistered=_unregistered_assets(store, items)))


def _opening_entry(store):
    from .opening import existing
    return existing(store)


def _unregistered_assets(store, items):
    """Aset tetap in the books (1600) that the register does not explain: brought in with the Saldo awal and not
    registered yet."""
    from .ledger import account_balances
    book = sum((a.balance for a in account_balances(store) if a.code == "1600"), Decimal(0))
    registered = sum((a.cost for a in items if a.status == FixedAsset.ACTIVE), Decimal(0))
    return max(book - registered, Decimal(0))


@login_required(login_url=LOGIN)
def merchant_asset_detail(request, asset_id):
    store = _store(request)
    asset = get_object_or_404(FixedAsset.objects.select_related("paid_from", "disposal_to",
        "created_by"), pk=asset_id, store=store)
    if request.method == "POST" and request.POST.get("action") == "dispose":
        _require_roles(request, store, EDIT_ROLES)
        try:
            asset, gain = asset_service.dispose(asset,
                disposed_on=_date(request.POST.get("disposed_on"), timezone.localdate()),
                proceeds=_amount(request.POST.get("proceeds")),
                received_into_code=request.POST.get("received_into"), actor=request.user)
        except (asset_service.AssetError, LedgerError, InvalidOperation) as error:
            messages.error(request, f"Gagal: {error}")
        else:
            _audit(request, store, "asset.disposed", asset, gain=str(gain))
            word = "Laba" if gain >= 0 else "Rugi"
            messages.success(request, f"Aset dilepas. {word} pelepasan Rp{abs(gain):,.0f}."
                .replace(",", "."))
        return redirect("merchant-asset-detail", asset.pk)
    plan = asset_service.schedule(asset)
    posted = set(JournalEntry.objects.filter(store=store, source_type="depreciation",
        source_id__startswith=f"{asset.pk}:", superseded=False).values_list("source_id", flat=True))
    for row in plan:
        row["posted"] = f"{asset.pk}:{row['month']:%Y-%m}" in posted
    accumulated = asset_service.accumulated(asset)
    depreciable = asset.cost - asset.residual_value
    journal = entries_for(store, [("asset", asset.pk), ("asset_disposal", asset.pk)])
    return render(request, "merchant/asset_detail.html", _merchant_context(request, store,
        asset=asset, plan=plan, accumulated=accumulated, book_value=asset.cost - accumulated,
        monthly=asset_service.monthly_charge(asset), journal=journal,
        pct=int(accumulated / depreciable * 100) if depreciable else 100,
        months_posted=len(posted), funding=_funding_accounts(store)[:-3],
        today=timezone.localdate().isoformat(), can_edit=_can_edit(request, store)))


# ---------------------------------------------------------------------------
# Laporan: laba rugi & arus kas
# ---------------------------------------------------------------------------

def _period(request):
    today = timezone.localdate()
    preset = request.GET.get("period", "this_month")
    start, end, label = reports.period(preset, today, _date(request.GET.get("start")),
        _date(request.GET.get("end")))
    if request.GET.get("start") and request.GET.get("end"):
        preset = "custom"
    return preset, start, end, label


@login_required(login_url=LOGIN)
def merchant_profit_loss(request):
    store = _store(request)
    preset, start, end, label = _period(request)
    report = reports.profit_and_loss(store, start, end)
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="laba-rugi-{start}-{end}.csv"'
        writer = csv.writer(response)
        writer.writerow(["Laporan laba rugi", store.name, f"{start} s.d. {end}"])
        writer.writerow(["Kode", "Akun", "Periode ini", "Periode sebelumnya"])
        for key, title in [("revenue", "Pendapatan"), ("cogs", "Harga pokok penjualan"),
                ("operating", "Beban operasional"), ("other_income", "Pendapatan lain"),
                ("other_expense", "Beban lain")]:
            writer.writerow(["", title])
            for row in report["sections"][key]:
                writer.writerow([row["code"], row["name"], row["amount"], row["previous"]])
        writer.writerow(["", "Laba bersih", report["totals"]["net"]["amount"],
            report["totals"]["net"]["previous"]])
        return response
    trend = reports.monthly_profit(store, 6, today=timezone.localdate())
    peak = max([abs(row["revenue"]) for row in trend] + [abs(row["expense"]) for row in trend]
        + [Decimal(1)])
    for row in trend:
        row["revenue_pct"] = int(abs(row["revenue"]) / peak * 100)
        row["expense_pct"] = int(abs(row["expense"]) / peak * 100)
    from . import classic
    return render(request, "merchant/profit_loss.html", _merchant_context(request, store,
        report=report, start=start, end=end, label=label, preset=preset,
        presets=reports.PRESETS, trend=trend, rows=classic.profit_loss(report), company=_company_name(store),
        period=f"Untuk periode {_d(start)} sampai dengan {_d(end)}",
        col1=f"{_short(start)} – {_short(end)}",
        col2=f"{_short(report['previous_start'])} – {_short(report['previous_end'])}",
        ledger_qs=f"?start={start:%Y-%m-%d}&end={end:%Y-%m-%d}"))


@login_required(login_url=LOGIN)
def merchant_cash_flow(request):
    store = _store(request)
    preset, start, end, label = _period(request)
    flow = reports.cash_flow(store, start, end)
    from . import classic
    return render(request, "merchant/cash_flow.html", _merchant_context(request, store,
        flow=flow, start=start, end=end, label=label, preset=preset, presets=reports.PRESETS,
        rows=classic.cash_flow(flow), company=_company_name(store),
        period=f"Untuk periode {_d(start)} sampai dengan {_d(end)}", col1=f"{_short(start)} – {_short(end)}",
        ledger_qs=f"?start={start:%Y-%m-%d}&end={end:%Y-%m-%d}"))


def _d(day):
    """A date on a statement heading, in the active language (01 Des 2026)."""
    from django.utils.formats import date_format
    return date_format(day, "j F Y")


def _short(day):
    from django.utils.formats import date_format
    return date_format(day, "j M Y")


def _company_name(store):
    """The name on a statement: the legal name from the tax profile, else the company name."""
    from apps.tax.models import TaxProfile
    profile = TaxProfile.objects.filter(store=store).first()
    return (profile.legal_name if profile and profile.legal_name else store.name)


@require_POST
@login_required(login_url=LOGIN)
def merchant_bank_account_update(request, account_id):
    store = _store(request, EDIT_ROLES)
    bank = get_object_or_404(BankAccount, pk=account_id, store=store)
    bank.name = (request.POST.get("name") or bank.name).strip()[:120]
    bank.bank_name = request.POST.get("bank_name", bank.bank_name).strip()[:60]
    bank.account_number = request.POST.get("account_number", bank.account_number).strip()[:40]
    bank.is_active = request.POST.get("is_active", "1") == "1"
    bank.save()
    if bank.account.name != bank.name and bank.account.code != "1100":
        bank.account.name = bank.name
        bank.account.save(update_fields=["name"])
    messages.success(request, "Rekening diperbarui.")
    return redirect("merchant-bank-account", bank.pk)


# ---------------------------------------------------------------------------
# Nilai persediaan
# ---------------------------------------------------------------------------

@login_required(login_url=LOGIN)
def merchant_inventory_value(request):
    """Stock valued at cost against Persediaan in the books, and the adjustment between them."""
    from . import inventory
    store = _store(request)
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        contra = request.POST.get("contra", "opening")
        if contra not in inventory.CONTRA:
            contra = "opening"
        try:
            entries = inventory.adjust_books(store, contra=contra, actor=request.user,
                date=_date(request.POST.get("date"), timezone.localdate()))
        except LedgerError as error:
            messages.error(request, str(error))
        else:
            if entries:
                _audit(request, store, "inventory.adjusted", entries[0], contra=contra,
                    entries=len(entries))
                messages.success(request, "Persediaan di buku disesuaikan dengan nilai stok.")
            else:
                messages.success(request, "Buku sudah sama dengan nilai stok.")
        return redirect("merchant-inventory-value")
    data = inventory.reconciliation(store)
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="nilai-persediaan-{store.slug}.csv"'
        writer = csv.writer(response)
        writer.writerow(["SKU", "Barang", "Di gudang", "Di mitra", "Harga pokok", "Nilai gudang",
            "Nilai di mitra"])
        for row in data["rows"]:
            writer.writerow([row["sku"], row["name"], row["shelf"], row["mitra"], row["cost"],
                row["shelf_value"], row["mitra_value"]])
        return response
    return render(request, "merchant/inventory_value.html", _merchant_context(request, store,
        data=data, rows=data["rows"][:300], today=timezone.localdate().isoformat(),
        can_edit=_can_edit(request, store), contras=[("opening", "Saldo awal (modal pemilik)"),
        ("loss", "Selisih persediaan (masuk ke HPP)"), ("drawings", "Diambil pemilik (prive)")]))


# ---------------------------------------------------------------------------
# Saldo awal
# ---------------------------------------------------------------------------

@login_required(login_url=LOGIN)
def merchant_opening_balances(request):
    """Start the books: bank balances, receivables, stock, payables and loans on one day."""
    from . import inventory, opening
    store = _store(request)
    banks = bank_service.bank_accounts(store)
    standing = opening.existing(store)
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        try:
            if request.POST.get("action") == "undo":
                opening.undo_opening(store, actor=request.user)
                _audit(request, store, "opening.undone", store)
                messages.success(request, "Saldo awal dibatalkan. Anda bisa mencatatnya lagi.")
                return redirect("merchant-opening-balances")
            valuation = inventory.opening_stock(store)
            entry = opening.post_opening(store,
                date=_date(request.POST.get("date"), timezone.localdate()),
                banks={bank: _amount(request.POST.get(f"bank_{bank.pk}")) for bank in banks},
                receivable=_amount(request.POST.get("receivable")),
                payable=_amount(request.POST.get("payable")),
                loans=_amount(request.POST.get("loans")),
                stock=(valuation["shelf_value"], valuation["mitra_value"])
                    if request.POST.get("include_stock") else None, actor=request.user)
        except (LedgerError, InvalidOperation) as error:
            messages.error(request, f"Gagal: {error}" if str(error) else "Jumlah tidak valid.")
        else:
            _audit(request, store, "opening.posted", entry, date=str(entry.date))
            messages.success(request, "Saldo awal dicatat. Neraca dimulai dari tanggal itu.")
            return redirect("merchant-opening-balances")
        return redirect("merchant-opening-balances")
    valuation = inventory.opening_stock(store)
    from apps.tax.opening_invoices import totals
    opened = totals(store)
    from .opening_bills import totals as bill_totals
    owed_bills = bill_totals(store)
    return render(request, "merchant/opening_balances.html", _merchant_context(request, store,
        banks=banks, standing=standing, lines=opening.breakdown(standing) if standing else [],
        valuation=valuation, today=timezone.localdate().isoformat(),
        opening_count=opened[0], opening_owed=opened[2],
        opening_bill_count=owed_bills[0], opening_bill_owed=owed_bills[2],
        can_edit=_can_edit(request, store), locked_through=locked_through(store)))


# ---------------------------------------------------------------------------
# Pemeriksaan pembukuan
# ---------------------------------------------------------------------------

@login_required(login_url=LOGIN)
def merchant_books_checks(request):
    """Does everything reconcile? Every tie between the books and the documents behind them."""
    from . import controls
    from .ledger import post_everything
    store = _store(request)
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        from apps.shops import rls
        with rls.system():   # the backlog is every company's, as in the worker
            posted = post_everything()
        messages.success(request, f"{posted} dokumen yang tertinggal dijurnal." if posted
            else "Tidak ada dokumen yang bisa dijurnal sekarang.")
        return redirect("merchant-books-checks")
    results = controls.run_checks(store, timezone.localdate())
    results.sort(key=lambda c: controls.ORDER[c.status])  # stable: the listed order within a status
    return render(request, "merchant/books_checks.html", _merchant_context(request, store,
        results=results, summary=controls.summarize(results), can_edit=_can_edit(request, store)))


# ── Anggaran (budget) and cost centres ───────────────────────────────────────

BUDGET_VIEW = VIEW_ROLES
BUDGET_EDIT = EDIT_ROLES


def _center(store, value):
    from .models import CostCenter
    try:
        return CostCenter.objects.filter(store=store, pk=int(value)).first() if value else None
    except (TypeError, ValueError):
        return None


@login_required(login_url="/login/")
def merchant_budget(request):
    """Anggaran vs realisasi: what was planned against what the books say, per account."""
    from . import budgets
    from .models import CostCenter

    store = _staff_store(request)
    _require_roles(request, store, BUDGET_VIEW)
    today = timezone.localdate()
    try:
        year = int(request.GET.get("year") or today.year)
        first = int(request.GET.get("from") or today.month)
        last = int(request.GET.get("to") or first)
        if not 2000 <= year <= 2100:  # a typed 99999999 is no year (datetime refuses it)
            raise ValueError
    except ValueError:
        year, first, last = today.year, today.month, today.month
    center = _center(store, request.GET.get("center"))
    data = budgets.report(store, year, first, last, center)
    return render(request, "merchant/budget.html", _merchant_context(request, store,
        r=data, year=year, first=data["start"].month, last=data["end"].month, center=center,
        centers=CostCenter.objects.filter(store=store, is_active=True), months=budgets.MONTHS,
        years=range(today.year - 2, today.year + 2), has_budget=bool(budgets.get_budget(store, year, center))))


@login_required(login_url="/login/")
def merchant_budget_edit(request):
    """The budget grid: every cost account, twelve months."""
    from . import budgets
    from .models import CostCenter

    store = _staff_store(request)
    _require_roles(request, store, BUDGET_EDIT)
    today = timezone.localdate()
    try:
        year = int(request.GET.get("year") or request.POST.get("year") or today.year)
        if not 2000 <= year <= 2100:  # a typed 99999999 is no year (datetime refuses it)
            raise ValueError
    except ValueError:
        year = today.year
    center = _center(store, request.GET.get("center") or request.POST.get("center"))
    accounts = budgets.budget_accounts(store)
    if request.method == "POST":
        rows = {}
        for account in accounts["expense"] + accounts["revenue"]:
            values = []
            for month in range(1, 13):
                raw = (request.POST.get(f"b_{account.code}_{month}") or "").strip().replace(".", "").replace(",", ".")
                try:
                    values.append(Decimal(raw) if raw else Decimal(0))
                    if abs(values[-1]) >= Decimal(10) ** 14:
                        raise InvalidOperation
                except InvalidOperation:
                    messages.error(request, f"Angka tidak valid di {account.name}, bulan {month}.")
                    return redirect(request.get_full_path())
            rows[account.code] = values
        try:
            saved = budgets.save_budget(store, year, rows, center)
        except budgets.BudgetError as error:
            messages.error(request, str(error))
        else:
            AuditLog.objects.create(store=store, actor=request.user, action="budget.saved", object_type="Budget",
                object_id=f"{year}", details={"year": year, "center": center.code if center else "", "lines": saved})
            messages.success(request, f"Anggaran {year} disimpan ({saved} baris).")
            return redirect(f"{request.path}?year={year}" + (f"&center={center.pk}" if center else ""))
    table = budgets.get_budget(store, year, center)
    grid = [{"account": a, "values": table.get(a.code, [Decimal(0)] * 12)} for a in accounts["expense"]]
    targets = [{"account": a, "values": table.get(a.code, [Decimal(0)] * 12)} for a in accounts["revenue"]]
    return render(request, "merchant/budget_edit.html", _merchant_context(request, store, year=year, center=center,
        centers=CostCenter.objects.filter(store=store, is_active=True), grid=grid, targets=targets,
        months=budgets.MONTHS, years=range(today.year - 1, today.year + 3)))


@login_required(login_url="/login/")
def merchant_cost_centers(request):
    """Pusat biaya: the branches, outlets or departments costs are tracked for."""
    from .models import CostCenter

    store = _staff_store(request)
    _require_roles(request, store, BUDGET_VIEW)
    if request.method == "POST":
        _require_roles(request, store, BUDGET_EDIT)
        action = request.POST.get("action")
        if action == "add":
            code, name = request.POST.get("code", "").strip().upper()[:12], request.POST.get("name", "").strip()[:80]
            if not code or not name:
                messages.error(request, "Isi kode dan nama pusat biaya.")
            elif CostCenter.objects.filter(store=store, code=code).exists():
                messages.error(request, f"Kode {code} sudah dipakai.")
            else:
                CostCenter.objects.create(store=store, code=code, name=name)
                messages.success(request, f"Pusat biaya {name} ditambahkan.")
        elif action in {"deactivate", "activate"}:
            center = _center(store, request.POST.get("center"))
            if center:
                center.is_active = action == "activate"
                center.save(update_fields=["is_active"])
        return redirect("merchant-cost-centers")
    return render(request, "merchant/cost_centers.html", _merchant_context(request, store,
        centers=CostCenter.objects.filter(store=store)))


# ── Attachments ──────────────────────────────────────────────────────────────

@login_required(login_url="/login/")
@require_POST
def merchant_attachment_add(request):
    from . import attachments
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES | roles("approval.decide"))
    try:
        attachments.add(store, request.POST.get("kind", ""), request.POST.get("object_id", ""),
            request.FILES.get("file"), actor=request.user, note=request.POST.get("note", ""))
    except attachments.AttachmentError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Lampiran disimpan.")
    return attachments.back(request)


@login_required(login_url="/login/")
def merchant_attachment_file(request, attachment_id):
    from . import attachments
    from .models import Attachment
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    attachment = get_object_or_404(Attachment, pk=attachment_id, store=store)
    return attachments.response(attachment)


@login_required(login_url="/login/")
@require_POST
def merchant_attachment_delete(request, attachment_id):
    from . import attachments
    from .models import Attachment
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    attachment = get_object_or_404(Attachment, pk=attachment_id, store=store)
    record = attachments._target(store, attachment.kind, attachment.object_id)
    if record is not None:
        from apps.shops.audit import log as audit_log
        audit_log(store, request.user, "attachment.removed", record, file=attachment.name)
    attachment.file.delete(save=False)
    attachment.delete()
    messages.success(request, "Lampiran dihapus.")
    return attachments.back(request)


# ── Persetujuan (maker and checker) ──────────────────────────────────────────

@login_required(login_url="/login/")
def merchant_approvals(request):
    """Requests waiting for a second person, and the rules that create them."""
    from . import approvals
    from .models import ApprovalPolicy, ApprovalRequest

    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    is_admin = store.owner_id == request.user.id or store.staff_members.filter(
        user=request.user, role="admin").exists()
    if request.method == "POST":
        if not is_admin:
            raise Http404
        for kind, _label in ApprovalPolicy.KINDS:
            enabled = request.POST.get(f"on_{kind}") == "1"
            raw = (request.POST.get(f"min_{kind}") or "0").replace(".", "").replace(",", ".")
            try:
                threshold = max(Decimal(raw), Decimal(0))
                if threshold >= Decimal(10) ** 14:
                    raise InvalidOperation
            except InvalidOperation:
                threshold = Decimal(0)
            ApprovalPolicy.objects.update_or_create(store=store, kind=kind,
                defaults={"enabled": enabled, "threshold": threshold})
        AuditLog.objects.create(store=store, actor=request.user, action="approval.policy_saved",
            object_type="ApprovalPolicy", object_id=str(store.pk), details={})
        messages.success(request, "Aturan persetujuan disimpan.")
        return redirect("merchant-approvals")
    policies = {p.kind: p for p in ApprovalPolicy.objects.filter(store=store)}
    rules = [{"kind": kind, "label": label, "policy": policies.get(kind)} for kind, label in ApprovalPolicy.KINDS]
    pending = ApprovalRequest.objects.filter(store=store, status=ApprovalRequest.PENDING).select_related("requester")
    done = ApprovalRequest.objects.filter(store=store).exclude(status=ApprovalRequest.PENDING).select_related(
        "requester", "decided_by")[:30]
    for item in pending:
        item.can_decide = approvals.can_decide(store, request.user, item)
    return render(request, "merchant/approvals.html", _merchant_context(request, store, pending=pending,
        done=done, rules=rules, is_admin=is_admin, others=len(approvals.approvers(store, exclude=request.user))))


@login_required(login_url="/login/")
@require_POST
def merchant_approval_decide(request, request_id):
    from . import approvals
    from .models import ApprovalRequest

    store = _staff_store(request)
    _require_roles(request, store, roles("approval.decide"))
    item = get_object_or_404(ApprovalRequest, pk=request_id, store=store)
    try:
        if request.POST.get("decision") == "approve":
            approvals.approve(item, request.user)
            messages.success(request, f"Disetujui dan dijalankan: {item.summary}.")
        else:
            approvals.reject(item, request.user, request.POST.get("note", ""))
            messages.success(request, "Permintaan ditolak.")
    except approvals.ApprovalError as error:
        messages.error(request, str(error))
    return redirect("merchant-approvals")


# ── PPh dipotong (withholding tax) ───────────────────────────────────────────

def _month_param(request):
    today = timezone.localdate()
    try:
        year, month = (int(x) for x in (request.GET.get("month") or "").split("-"))
        datetime.date(year, month, 1)
    except ValueError:
        year, month = today.year, today.month
    return year, month


@login_required(login_url="/login/")
def merchant_withholdings(request):
    """PPh 21/23/4(2) held back from payments: the month's register, bukti potong, and deposits."""
    from . import withholding as pph
    from .bank import bank_accounts
    from .models import WithholdingDeposit

    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    year, month = _month_param(request)
    rows = list(pph.month_rows(store, year, month))
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="pph-dipotong-{year}-{month:02d}.csv"'
        response.write("﻿")
        writer = csv.writer(response)
        writer.writerow(["No. bukti potong", "Tanggal", "Jenis", "Nama penerima", "NPWP penerima", "DPP", "Tarif (%)",
            "PPh dipotong", "Sudah disetor", "NTPN"])
        for r in rows:
            writer.writerow([r.number, r.date.isoformat(), r.tax_name + " " + r.get_kind_display(), r.payee_name,
                r.payee_npwp, r.base, r.rate, r.amount, "Ya" if r.deposit_id else "Tidak",
                r.deposit.reference if r.deposit_id else ""])
        return response
    by_tax = {}
    for r in rows:
        by_tax[r.tax_name] = by_tax.get(r.tax_name, Decimal(0)) + r.amount
    waiting = pph.undeposited(store)
    return render(request, "merchant/withholdings.html", _merchant_context(request, store, rows=rows,
        year=year, month=month, month_label=datetime.date(year, month, 1), by_tax=by_tax,
        owed=sum((r.amount for r in waiting), Decimal(0)), waiting=waiting, banks=bank_accounts(store),
        deposits=WithholdingDeposit.objects.filter(store=store)[:10], today=timezone.localdate().isoformat()))


@login_required(login_url="/login/")
@require_POST
def merchant_withholding_deposit(request):
    from . import withholding as pph
    from .bank import bank_accounts

    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    try:
        date = datetime.date.fromisoformat(request.POST.get("date", ""))
        bank = next((b for b in bank_accounts(store) if str(b.pk) == request.POST.get("bank_account")), None)
        paid = pph.deposit(store, request.POST.getlist("ids"), date=date, bank_account=bank,
            reference=request.POST.get("reference", ""), actor=request.user)
    except (pph.WithholdingError, ValueError) as error:
        messages.error(request, str(error) or "Isi tanggal setor.")
    else:
        messages.success(request, f"Setoran PPh Rp{paid.amount:,.0f} dicatat.".replace(",", "."))
    return redirect("merchant-withholdings")


@login_required(login_url="/login/")
def merchant_withholding_slip(request, withholding_id):
    """Bukti potong to print or send to the payee."""
    from .models import Withholding

    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    item = get_object_or_404(Withholding, pk=withholding_id, store=store)
    from apps.tax.services import tax_profile
    return render(request, "tax/withholding_slip.html", {"w": item, "store": store, "profile": tax_profile(store)})


@login_required(login_url="/login/")
def merchant_month_close(request):
    """Tutup bulan: closing one month as steps to follow (``month_close.build``). The lock itself is the ordinary
    ``merchant-ledger-lock``."""
    from . import month_close

    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    today = timezone.localdate()
    year, month = month_close.parse_month(request.GET.get("month"), today)
    return render(request, "merchant/month_close.html", _merchant_context(request, store,
        close=month_close.build(store, year, month, today), can_close=_can_edit(request, store)))


@login_required(login_url="/login/")
def merchant_year_close(request):
    """Tutup buku: the month-end checklist, the year-end closing to Laba ditahan, and the lock."""
    from . import closing

    store = _staff_store(request)
    today = timezone.localdate()
    if request.method == "POST":
        _require_roles(request, store, roles("period.reopen") if request.POST.get("action") == "reopen"
            else roles("period.close"))
        try:
            year = int(request.POST.get("year", ""))
        except ValueError:
            return redirect("merchant-year-close")
        try:
            if request.POST.get("action") == "reopen":
                entry = closing.reopen_year(store, year, actor=request.user)
                AuditLog.objects.create(store=store, actor=request.user, action="year.reopened",
                    object_type="JournalEntry", object_id=str(entry.pk), details={"year": str(year)})
                messages.success(request, f"Tahun {year} dibuka kembali.")
            else:
                entry, profit = closing.close_year(store, year, today=today, actor=request.user)
                AuditLog.objects.create(store=store, actor=request.user, action="year.closed",
                    object_type="JournalEntry", object_id=str(entry.pk),
                    details={"year": str(year), "profit": str(profit)})
                messages.success(request, f"Tahun {year} ditutup. Laba dipindahkan ke Laba ditahan "
                    "dan pembukuan dikunci sampai 31 Desember.")
        except closing.ClosingError as error:
            messages.error(request, str(error))
        return redirect("merchant-year-close")
    _require_roles(request, store, VIEW_ROLES)
    previous = today.replace(day=1) - datetime.timedelta(days=1)
    try:
        year, month = (int(x) for x in (request.GET.get("month") or "").split("-"))
        datetime.date(year, month, 1)
    except ValueError:
        year, month = previous.year, previous.month
    scope = "quarter" if request.GET.get("scope") == "quarter" else "month"
    quarter = ((month - 1) // 3 + 1)
    if scope == "quarter":
        month_year = year
        try:
            year, quarter = int(request.GET.get("year", year)), int(request.GET.get("q", quarter))
            quarter = quarter if quarter in (1, 2, 3, 4) else 1
            if not 2000 <= year <= 2100:
                raise ValueError
        except ValueError:
            year, quarter = month_year, (month - 1) // 3 + 1
        steps, first, last = closing.quarter_checklist(store, year, quarter, today)
    else:
        steps, first, last = closing.month_checklist(store, year, month, today)
    return render(request, "merchant/year_close.html", _merchant_context(request, store,
        steps=steps, steps_done=sum(1 for s in steps if s["done"]), year=year, month=month, scope=scope, quarter=quarter,
        quarter_label=f"Kuartal {quarter} {year}",
        month_label=first, month_end=last, years=closing.years(store, today),
        locked_through=locked_through(store), can_close=_can_edit(request, store),
        is_admin=store.owner_id == request.user.id or store.staff_members.filter(user=request.user, role="admin").exists()))


REPORT_ROLES = roles("books.view")


@login_required(login_url=LOGIN)
def merchant_report_xlsx(request, kind):
    """Excel for one financial report, over the same period or date as the screen."""
    from . import exports
    store = _store(request, REPORT_ROLES)
    if kind not in exports.REPORTS:
        raise Http404
    today = timezone.localdate()
    if kind == "neraca" or kind == "neraca-saldo":
        end = _date(request.GET.get("as_of"), today)
        start = end
    else:
        _, start, end, _ = _period(request)
    wb = exports.report_workbook(kind, store, start, end)
    return exports.response(wb, f"{kind}-{store.slug}-{end}.xlsx")


@login_required(login_url=LOGIN)
def merchant_audit_pack(request):
    """Paket audit tahunan: the workbook an auditor or accountant asks for after year end."""
    from . import exports
    store = _store(request, REPORT_ROLES)
    try:
        year = int(request.GET.get("year", ""))
        if not 2000 <= year <= 2100:
            raise ValueError
    except ValueError:
        year = timezone.localdate().year - 1
    wb = exports.audit_workbook(store, year, with_activity=request.GET.get("log", "1") == "1")
    AuditLog.objects.create(store=store, actor=request.user, action="export.audit_pack",
        object_type="Store", object_id=str(store.pk), details={"year": str(year)})
    return exports.response(wb, f"paket-audit-{year}-{store.slug}.xlsx")


@login_required(login_url=LOGIN)
def merchant_emkm_pack(request):
    """Laporan keuangan SAK EMKM for a year: on screen, print, or PDF."""
    from django.template.loader import render_to_string

    from . import emkm
    store = _store(request, REPORT_ROLES)
    try:
        year = int(request.GET.get("year", ""))
        if not 2000 <= year <= 2100:
            raise ValueError
    except ValueError:
        year = timezone.localdate().year - 1
    pack = emkm.pack(store, year)
    if request.GET.get("format") == "pdf":
        from weasyprint import HTML
        html = render_to_string("merchant/emkm_pack.html", {"p": pack, "pdf": True}, request=request)
        out = HttpResponse(HTML(string=html, base_url=request.build_absolute_uri("/")).write_pdf(),
            content_type="application/pdf")
        out["Content-Disposition"] = f'attachment; filename="laporan-sak-emkm-{year}-{store.slug}.pdf"'
        return out
    return render(request, "merchant/emkm_pack.html", {"p": pack, "pdf": False})


@login_required(login_url=LOGIN)
def merchant_full_statements(request):
    """Laporan keuangan lengkap (listed-company layout): statements, notes and the internal review. A draft for the
    accountant and the KAP; it never claims an audit opinion."""
    from django.template.loader import render_to_string

    from apps.shops import audit

    from . import full_statements
    store = _store(request, REPORT_ROLES)
    try:
        year = int(request.GET.get("year", ""))
        if not 2000 <= year <= 2100:
            raise ValueError
    except ValueError:
        year = timezone.localdate().year - 1
    framework = request.GET.get("kerangka", "sakep")
    if framework not in full_statements.FRAMEWORKS:
        framework = "sakep"
    pack = full_statements.build(store, year, framework=framework)
    if request.GET.get("format") == "pdf":
        from weasyprint import HTML
        html = render_to_string("merchant/full_statements.html", {"p": pack, "pdf": True}, request=request)
        out = HttpResponse(HTML(string=html, base_url=request.build_absolute_uri("/")).write_pdf(),
            content_type="application/pdf")
        out["Content-Disposition"] = f'attachment; filename="laporan-keuangan-{year}-{store.slug}.pdf"'
        audit.log(store, request.user, "report.full_statements_exported", store, year=year, framework=framework)
        return out
    return render(request, "merchant/full_statements.html", {"p": pack, "pdf": False})
