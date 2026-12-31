"""The one upload box on Impor & rekonsiliasi: read the file, say what it is, hand it to the import that books it."""
import csv

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.audit import log as audit_log
from apps.shops.permissions import can, roles

from . import (
    file_drop,
    import_check,
    import_hub,
    import_prefs,
    order_template,
    status_choice,
    wallet,
)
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
        needed = {file_drop.ORDERS: "channels.manage", file_drop.TEMPLATE: "channels.manage",
            file_drop.SHEET: "sales.edit"}.get(kind, "channels.income")
        if not can(request.user, store, needed):
            raise ChannelImportError("File dikenali, tetapi peran Anda tidak boleh mengimpornya. Minta admin perusahaan.")
        context.update(kind=kind, file_name=upload.name)
        if kind == file_drop.ORDERS:
            _orders(request, store, platform, upload, context)
        elif kind == file_drop.INCOME:
            context["plan"] = file_drop.income_plan(store, upload, context["chosen"])
            context["shops"] = file_drop.shops(store)
        elif kind == file_drop.TEMPLATE:
            context["plan"] = order_template.plan(store, upload)
        elif kind == file_drop.WALLET:
            _wallet(request, store, upload, context)
    except (ChannelImportError, wallet.WalletError, UnicodeDecodeError, csv.Error) as error:
        context.update(kind="", error=str(error), problems=getattr(error, "problems", None))
    return render(request, "merchant/_file_drop_plan.html", _merchant_context(request, store, **context))


@login_required(login_url="/login/")
def merchant_order_template(request):
    """Download our marketplace order template, or import a filled one (the button under the plan; the file is read and
    checked again here, and an order already in is never made twice)."""
    store = _staff_store(request)
    _require_roles(request, store, roles("channels.manage"))
    if request.method != "POST":
        market = import_hub.market(request.GET.get("untuk", ""))
        response = HttpResponse(order_template.workbook(store, market["code"] if market else ""),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        response["Content-Disposition"] = f'attachment; filename="{import_hub.file_name(order_template.FILE, market)}"'
        return response
    back = redirect("merchant-marketplace-month")
    upload = request.FILES.get("file")
    try:
        if upload is None or file_drop.recognise(upload)[0] != file_drop.TEMPLATE:
            raise ChannelImportError("Pilih file template pesanan dulu.")
        done = order_template.apply(store, upload, actor=request.user)
    except (ChannelImportError, UnicodeDecodeError, csv.Error) as error:
        messages.error(request, " ".join([str(error), *(getattr(error, "problems", None) or [])[:5]]))
        return back
    if done["jobs"]:
        return redirect(reverse("merchant-import-jobs") + "?" + "&".join(f"id={job.pk}" for job in done["jobs"]))
    for channel, summary in done["results"]:
        messages.success(request, f"{channel.name}: {summary['created']} pesanan baru, {summary['updated']} diperbarui, "
            f"{summary['duplicates']} sudah ada" + (f", {summary['cancelled']} batal atau retur" if summary["cancelled"] else "") + ".")
        waiting = summary["no_stock"] + summary["new_products"]
        if waiting:
            messages.info(request, f"{waiting} pesanan dicatat tanpa mengurangi stok: stoknya kurang atau SKU-nya belum "
                "dikenal. Periksa di Pesanan dan Pemetaan SKU.")
        for text in summary["errors"][:5]:
            messages.error(request, f"Pesanan {text}")
        if len(summary["errors"]) > 5:
            messages.error(request, f"Dan {len(summary['errors']) - 5} pesanan lain gagal.")
    first = min((o for o in done["days"]), default=None)
    return redirect(reverse("merchant-marketplace-month") + (f"?month={first:%Y-%m}" if first else ""))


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
