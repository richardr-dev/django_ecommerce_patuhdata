"""The one upload box on Bulan marketplace: read the file, say what it is, hand it to the import that books it."""
import csv

from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import render

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.audit import log as audit_log
from apps.shops.permissions import can, roles

from . import file_drop, import_check, import_prefs, status_choice, wallet
from .parsing import ChannelImportError
from .recon_views import wallet_context
from .services import ShopNotChosen, channel_for_import, shops_on


@login_required(login_url="/login/")
def merchant_file_drop(request):
    """The plan for one file (an htmx partial). Books nothing; "Buat akun saldo" only makes the shop's own account."""
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, roles("channels.manage") | roles("channels.income"))
    context = {"kind": "", "chosen": request.POST.get("shop", "")}
    upload = request.FILES.get("file")
    try:
        if upload is None:
            raise ChannelImportError("Pilih file dulu.")
        kind, platform = file_drop.recognise(upload)
        needed = "channels.manage" if kind == file_drop.ORDERS else "channels.income"
        if not can(request.user, store, needed):
            raise ChannelImportError("File dikenali, tetapi peran Anda tidak boleh mengimpornya. Minta admin perusahaan.")
        context.update(kind=kind, file_name=upload.name)
        if kind == file_drop.ORDERS:
            _orders(request, store, platform, upload, context)
        elif kind == file_drop.INCOME:
            context["plan"] = file_drop.income_plan(store, upload, context["chosen"])
            context["shops"] = file_drop.shops(store)
        else:
            _wallet(request, store, upload, context)
    except (ChannelImportError, wallet.WalletError, UnicodeDecodeError, csv.Error) as error:
        context.update(kind="", error=str(error))
    return render(request, "merchant/_file_drop_plan.html", _merchant_context(request, store, **context))


def _orders(request, store, platform, upload, context):
    from apps.tax.invoice_batch import catalog_codes

    from .views import _sheet_sales
    plan = file_drop.orders_plan(platform, upload)
    pref = import_prefs.get(request.user, store)
    states = import_prefs.states_of(pref)
    context.update(plan=plan, platform=platform, pref=pref, states=sorted(states),
        sheet_sales=_sheet_sales(store, platform), shops=shops_on(store, platform),
        platform_label="Tokopedia / TikTok Shop" if platform == "tokopedia" else platform.capitalize())
    try:
        channel = channel_for_import(store, platform, context["chosen"])
    except ShopNotChosen:
        return                      # the page asks which shop first
    report = import_check.check(store, platform, plan["orders"], states=states, soft=pref.soft,
        status_map=status_choice.saved(request.user, store, platform), skipped=plan["skipped"], channel=channel)
    context.update(report=report, channel=channel, checked=True, todo=report["counts"]["new"] + report["counts"]["update"]
        + report["counts"]["cancelled"], catalog_codes=catalog_codes(store) if report["unknown"] else [])


def _wallet(request, store, upload, context):
    channel, rows = file_drop.wallet_rows(store, upload, context["chosen"])
    context.update(channel=channel, shops=file_drop.shops(store))
    if channel is None:
        return
    if request.POST.get("make_wallet") == "1" and wallet.wallet_of(channel) is None:
        account = wallet.ensure_wallet(channel)
        audit_log(store, request.user, "channel.wallet_set", channel, account=account.name)
    context.update(wallet_context(store, channel))
    if context["wallet"] is not None:
        planned = wallet.plan(channel, rows)
        context.update(rows=planned, summary=wallet.summary(planned, wallet=context["wallet"]), source="file")
