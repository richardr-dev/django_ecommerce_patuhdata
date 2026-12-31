"""Rekonsiliasi marketplace and Saldo penjual (wallet history import). Logic in channels/recon.py and wallet.py."""
import csv
from datetime import timedelta
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from apps.accounting import bank
from apps.accounting.bank import BankError
from apps.accounting.ledger import LedgerError
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.audit import log as audit_log
from apps.shops.permissions import can, roles

from . import import_file_views, import_files, marketplace_month, order_recon, recon, wallet
from .hub_views import _month
from .models import SalesChannel
from .parsers._sheet import rows_of
from .services import ChannelImportError
from .settlement_lines import UNKNOWN

VIEW_ROLES = roles("channels.income") | roles("books.view")
EDIT_ROLES = roles("channels.income")
MAX_BYTES = 10 * 1024 * 1024


@login_required(login_url="/login/")
def merchant_marketplace_recon(request):
    from apps.tax.services import month_bounds
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    year, month = _month(request)
    start, end = month_bounds(year, month)
    channel = None
    if request.GET.get("toko", "").isdigit():
        channel = SalesChannel.objects.filter(store=store, pk=request.GET["toko"]).first()
    from apps.billing.modules import full_books
    data = recon.build(store, start, end, channel=channel)
    steps = recon.guide(store, full_books=full_books(store))
    data["guide"] = steps if not all(step["done"] for step in steps) else None
    data["full_books"] = full_books(store)
    data["pay_accounts"] = bank.bank_accounts(store)
    data["today"] = timezone.localdate()
    from apps.accounting.idempotency import new_key
    data["idem_key"] = new_key()
    if channel is None and len(data["shops"]) > 1:
        data["overview"] = marketplace_month.overview(store, data["shops"], start, end)
    if channel is not None:
        data["trend"] = recon.ads_trend(channel, end)
    return render(request, "merchant/marketplace_recon.html", _merchant_context(request, store,
        month=f"{year}-{month:02d}", all_shops=recon.shops(store), chosen=channel, late_days=recon.limits(store).late_days,
        can_edit=can(request.user, store, "channels.income"), **data))


PER_PAGE = 100


@login_required(login_url="/login/")
def merchant_order_recon(request, channel_id):
    """Rekonsiliasi per pesanan of one shop (``order_recon.py``): every order paid, and paid right?"""
    from apps.tax.services import month_bounds
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    channel = _channel(store, channel_id)
    year, month = _month(request)
    start, end = month_bounds(year, month)
    data = order_recon.build(channel, start, end, basis=request.GET.get("dasar", "jual"))
    status, q = request.GET.get("status", ""), request.GET.get("q", "")
    rows = order_recon.search(data["rows"], q, status)
    if request.GET.get("format") == "csv":
        return _order_recon_csv(channel, data, rows)
    try:
        page = max(int(request.GET.get("hal", "1")), 1)
    except ValueError:
        page = 1
    pages = max((len(rows) + PER_PAGE - 1) // PER_PAGE, 1)
    page = min(page, pages)
    shown = rows[(page - 1) * PER_PAGE:page * PER_PAGE]
    found_in = import_files.sources(channel, [r.number for r in shown])
    kinds = import_file_views.visible_kinds(request.user, store)
    for r in shown:
        r.files = [s for s in found_in.get(r.number, []) if s["file"].kind in kinds]
    problems = data["counts"]["batal"] + data["counts"]["kurang"] + data["counts"]["telat"]
    return render(request, "merchant/order_recon.html", _merchant_context(request, store, channel=channel,
        month=f"{year}-{month:02d}", status=status, q=q, shown=shown,
        found=len(rows), page=page, pages=pages, problems=problems,
        latest=None if data["rows"] else order_recon.latest_month([channel], start, data["basis"]), statuses=order_recon.STATUSES,
        bases=order_recon.BASES, all_shops=recon.shops(store), **data))


def _order_recon_csv(channel, data, rows):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (f'attachment; filename="rekonsiliasi-pesanan-{channel.platform}-'
        f'{data["start"]:%Y%m}.csv"')
    response.write("\ufeff")
    w = csv.writer(response, delimiter=";")
    w.writerow(["No. pesanan", "Tanggal pesanan", "Status", "Dibayar pembeli", "Ongkir pembeli", "Retur",
        "Perkiraan potongan", "Perkiraan PPh 22", "Seharusnya cair", "Dana cair (+ iklan)", "Selisih", "Biaya",
        "Iklan", "PPh 22", "Tanggal cair", "Ref. pencairan", "Hari", "Rincian potongan", "Belum dikenal",
        "Tidak dirinci", "Penyelesaian lanjutan", "Belum dipotong / dilepas"])

    def n(value):
        return "" if value is None else f"{value:.0f}"
    for r in rows:
        w.writerow([r.number, f"{r.placed:%d/%m/%Y}", r.label, n(r.paid), n(r.shipping), n(r.returns),
            n(r.expected_cut if r.checkable else None), n(r.expected_pph if r.checkable else None), n(r.expected), n(r.released), n(r.gap), n(r.fees), n(r.ads),
            n(r.pph22), f"{r.released_on:%d/%m/%Y}" if r.released_on else "", r.reference, r.days,
            " | ".join(f"{line.name}: {n(line.amount)}" for line in r.lines),
            n(sum((line.amount for line in r.lines if line.kind == UNKNOWN), Decimal(0))), n(r.remainder),
            " | ".join(f"{s.released_on:%d/%m/%Y}: {n(s.net_released)}" for s in r.later), n(r.pending)])
    return response


def _channel(store, channel_id):
    return get_object_or_404(SalesChannel, store=store, pk=channel_id, platform__in=recon.MARKETPLACES)


@login_required(login_url="/login/")
def merchant_wallet_setup(request, channel_id):
    """Make the shop's "Saldo <marketplace>" account and send its released money there."""
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    channel = _channel(store, channel_id)
    if request.method != "POST":
        raise Http404
    try:
        account = wallet.ensure_wallet(channel)
    except BankError as error:
        messages.error(request, str(error))
    else:
        audit_log(store, request.user, "channel.wallet_set", channel, account=account.name)
        messages.success(request, f"Dana cair {channel.name} sekarang masuk ke {account.name}.")
    return redirect(request.POST.get("next") or reverse("merchant-wallet-import", args=[channel.pk]))


@login_required(login_url="/login/")
def merchant_marketplace_ads(request, channel_id):
    """Catat iklan: ads of one shop paid from a money account, booked to the marketplace's Iklan account."""
    from apps.accounting.idempotency import claim, finish, release
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    channel = _channel(store, channel_id)
    if request.method != "POST":
        raise Http404
    back = reverse("merchant-marketplace-recon") + f"?toko={channel.pk}"
    key = request.POST.get("idem", "")
    if key and claim(store, "marketplace_ads", key) is not None:
        return redirect(back)     # a double click: the first one already booked it
    paid_from = next((a for a in bank.bank_accounts(store) if str(a.pk) == request.POST.get("paid_from")), None)
    try:
        with transaction.atomic():
            txn = recon.record_ads(channel, on=_date(request.POST.get("date")), amount=_amount(request.POST.get(
                "amount")), paid_from=paid_from, note=request.POST.get("note", "").strip(), actor=request.user)
    except (BankError, LedgerError) as error:
        if key:
            release(store, "marketplace_ads", key)
        messages.error(request, str(error))
        return redirect(back)
    if key:
        finish(store, "marketplace_ads", key, txn.pk)
    audit_log(store, request.user, "channel.ads_recorded", channel, amount=str(txn.total))
    messages.success(request, f"Iklan {channel.name} dicatat dari {paid_from.name}.")
    return redirect(back)


def _amount(text):
    from apps.accounting.bank import parse_amount
    try:
        return parse_amount(text or "")
    except (BankError, ArithmeticError, ValueError):
        return None


def _date(text):
    from apps.accounting.bank import parse_date
    try:
        return parse_date(text or "") or timezone.localdate()
    except (BankError, ValueError):
        return timezone.localdate()


def _api_period(post, context):
    """The dates asked of the Shopee API (default the last 30 days; at most 90 days)."""
    start = _date(post.get("api_from")) if post.get("api_from") else context["api_from"]
    end = _date(post.get("api_to")) if post.get("api_to") else context["api_to"]
    if start > end:
        start, end = end, start
    if (end - start).days > 90:
        raise wallet.WalletError("Ambil paling lama 90 hari sekali.")
    context["api_from"], context["api_to"] = start, end
    return start, end


def _choices(post):
    return {key[4:]: value for key, value in post.items() if key.startswith("acc_") and value}


def wallet_context(store, channel):
    """What the balance history page (and the one upload box) needs to show a plan: the shop's wallet, the banks a
    withdrawal may go to, and the accounts to choose from."""
    account = wallet.wallet_of(channel)
    banks = [b for b in bank.bank_accounts(store) if b.kind != "ewallet"]
    # Many small sellers have only "Kas utama": then the page asks for their bank's name straight away.
    # "Kas & bank utama" (1100) is made for every company and is no real bank account.
    from apps.accounting.ledger import CASH

    def real_bank(b):
        return b.kind == "bank" and b.account.code != CASH
    banks.sort(key=lambda b: not real_bank(b))
    return {"channel": channel, "wallet": account, "banks": banks, "kinds": wallet.KINDS,
        "ask_new_bank": not any(real_bank(b) for b in banks), "api_ready": wallet.api_ready(channel),
        "api_label": wallet.api_label(channel),
        "api_from": timezone.localdate() - timedelta(days=30), "api_to": timezone.localdate(),
        "account_choices": _accounts(store)}


@login_required(login_url="/login/")
def merchant_wallet_import(request, channel_id):
    """Riwayat Saldo Penjual: read the wallet's history, show what each row becomes, book it."""
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    channel = _channel(store, channel_id)
    context = wallet_context(store, channel)
    account, banks = context["wallet"], context["banks"]
    if request.method == "POST" and account is not None:
        upload = request.FILES.get("file")
        chosen_bank = next((b for b in banks if str(b.pk) == request.POST.get("bank")), None)
        new_name = request.POST.get("new_bank", "").strip()
        if request.POST.get("bank") == "new" and new_name and request.POST.get("action") == "book":
            try:
                chosen_bank = (next((b for b in banks if b.name.lower() == new_name.lower()), None)
                    or bank.add_bank_account(store, name=new_name, kind="bank"))
            except BankError as error:
                context["error"] = str(error)
        context["chosen_bank"] = chosen_bank
        context["new_bank"] = new_name
        context["ask_new_bank"] = request.POST.get("bank") == "new"
        source = "api" if request.POST.get("source") == "api" and context["api_ready"] else "file"
        context["source"] = source
        try:
            if source == "api":
                start, end = _api_period(request.POST, context)
                found = wallet.from_api(channel, start, end)
                name = f"{wallet.api_label(channel)} {start:%d/%m/%Y}–{end:%d/%m/%Y}"
            else:
                if upload is None:
                    raise wallet.WalletError("Pilih file riwayat saldo.")
                if upload.size > MAX_BYTES:
                    raise wallet.WalletError("Ukuran file maksimal 10 MB.")
                if not upload.name.lower().endswith((".xlsx", ".csv")):
                    raise wallet.WalletError("Gunakan file .xlsx atau .csv.")
                found, name = wallet.parse(rows_of(upload)), upload.name
            rows = wallet.plan(channel, found, choices=_choices(request.POST))
            if request.POST.get("action") == "book" and not context.get("error"):
                with transaction.atomic():
                    done = wallet.apply(channel, rows, bank_account=chosen_bank, actor=request.user)
                audit_log(store, request.user, "channel.wallet_imported", channel, file=name,
                    income=done["income"], withdrawals=done["withdrawals"], other=done["other"])
                text = (f"{done['income']} dana cair pesanan, {done['withdrawals']} penarikan ke bank, "
                    f"{done['other']} transaksi lain dicatat dari saldo {channel.name}.")
                if done["matched"]:
                    text += f" {done['matched']} penarikan langsung cocok dengan mutasi bank."
                messages.success(request, text)
                for error in done["errors"][:10]:
                    messages.error(request, error)
                return redirect(reverse("merchant-marketplace-recon") + f"?toko={channel.pk}")
            context.update(rows=rows, summary=wallet.summary(rows, wallet=account), file_name=name)
        except (wallet.WalletError, ChannelImportError, BankError, LedgerError, UnicodeDecodeError) as error:
            context["error"] = str(error)
        if request.headers.get("HX-Request"):
            return render(request, "merchant/_wallet_plan.html", context)
    return render(request, "merchant/wallet_import.html", _merchant_context(request, store, **context))


def _accounts(store):
    from apps.accounting.cash_import import account_choices
    return [(code, label) for code, label in account_choices(store) if not label.startswith("Transfer")]
