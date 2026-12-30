import csv
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import IntegrityError
from django.db.models import Count, Sum
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from apps.accounting.templatetags.books import rp
from apps.billing.plans import channel_limit_error
from apps.catalog.views import paginate
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import sites
from apps.shops.buyer_privacy import mask_phone
from apps.shops.dates import local_day
from apps.shops.models import AuditLog
from apps.shops.permissions import can, roles

from . import shop_profile, shopee_api
from .adapters import PLATFORMS
from .connectors import for_channel
from .forms import OrdersImportForm, SalesChannelForm
from .import_prefs import (
    STATES as IMPORT_STATES,  # marketplace statuses a person can choose to import
)
from .models import ChannelBuyer, ImportBatch, SalesChannel
from .services import (
    CSV_COLUMNS,
    ChannelImportError,
    ShopNotChosen,
    channel_for_import,
    get_or_create_channel,
    import_orders,
    match_listings,
    shops_on,
)

logger = logging.getLogger(__name__)

CHANNEL_ROLES = roles("channels.manage")
# The invoice list admits sales.view, so every page an invoice opens on (detail, PDF, print, CSV, Excel) does too;
# acting on one (payment, write-off, early-pay) follows sales.edit, the invoice form's permission.
INVOICE_READ_ROLES = CHANNEL_ROLES | roles("sales.view")
INVOICE_EDIT_ROLES = CHANNEL_ROLES | roles("sales.edit")
SHOPEE_SALT = "shopee-connect"
TIKTOK_SALT = "tiktok-connect"


@login_required(login_url="/login/")
def merchant_channels(request):
    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES | {"viewer"})
    form = SalesChannelForm(request.POST or None)
    if request.method == "POST":
        _require_roles(request, store, CHANNEL_ROLES)
        limit_error = channel_limit_error(store, store.sales_channels.count() + 1)
        if limit_error:
            form.add_error(None, limit_error)
        elif form.is_valid():
            form.instance.store = store
            try:
                channel = form.save()
            except IntegrityError:
                form.add_error("name", "Toko marketplace ini sudah terhubung.")
            else:
                match_listings(channel)
                AuditLog.objects.create(store=store, actor=request.user, action="channel.created",
                    object_type="SalesChannel", object_id=str(channel.id),
                    details={"platform": channel.platform})
                messages.success(request, f"{channel} terhubung. SKU katalog sudah dicocokkan.")
                return redirect("merchant-channel-detail", channel_id=channel.id)
    channels = list(store.sales_channels.prefetch_related("terms"))
    for channel in channels:
        channel.seller_type = shop_profile.seller_type_on(channel, timezone.localdate())
    return render(request, "merchant/channels.html", _merchant_context(request, store,
        channels=channels, form=form, platforms=PLATFORMS))


@login_required(login_url="/login/")
def merchant_channel_detail(request, channel_id):
    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES | {"viewer"})
    channel = get_object_or_404(SalesChannel, id=channel_id, store=store)
    import_form, summary = OrdersImportForm(), None
    if request.method == "POST":
        _require_roles(request, store, CHANNEL_ROLES)
        action = request.POST.get("action")
        if action == "match":
            added = match_listings(channel)
            messages.success(request, f"{added} SKU baru dicocokkan.")
            return redirect("merchant-channel-detail", channel_id=channel.id)
        if (action or "").startswith("profile_"):
            try:
                messages.success(request, shop_profile.act(channel, action.split("_", 1)[1], request.POST, actor=request.user))
            except shop_profile.ProfileError as error:
                messages.error(request, str(error))
            return redirect(reverse("merchant-channel-detail", args=[channel.id]) + "#profil")
        connector = for_channel(channel)
        if connector and action.startswith(("shopee_", "api_")):
            return _api_action(request, store, channel, connector, action.split("_", 1)[1])
        if action == "toggle":
            channel.is_active = not channel.is_active
            channel.save(update_fields=["is_active"])
            return redirect("merchant-channel-detail", channel_id=channel.id)
        if action == "import":
            import_form = OrdersImportForm(request.POST, request.FILES)
            if import_form.is_valid():
                upload = import_form.cleaned_data["file"]
                try:
                    from .parsers import parse_order_file
                    orders, skipped = parse_order_file(channel.platform, upload)
                    from . import import_files
                    kept = import_files.keep_orders(channel, upload, orders, actor=request.user)
                    summary = import_orders(channel, orders, file_name=upload.name, imported_by=request.user)
                    summary["skipped"] = skipped
                except (ChannelImportError, UnicodeDecodeError, csv.Error) as error:
                    import_form.add_error("file", f"File tidak dapat dibaca: {error}")
                else:
                    AuditLog.objects.create(store=store, actor=request.user,
                        action="channel.orders_imported", object_type="SalesChannel",
                        object_id=str(channel.id), details={"created": summary["created"],
                            "duplicates": summary["duplicates"],
                            "skipped": summary.get("skipped", 0),
                            "errors": len(summary["errors"]), "file": upload.name[:200],
                            "imported_file": kept.pk})
        else:
            raise Http404
    listings = channel.listings.select_related("product", "variant")[:500]
    imported = channel.orders.select_related("order").order_by("-imported_at")[:50]
    return render(request, "merchant/channel_detail.html", _merchant_context(request, store,
        channel=channel, listings=listings, imported=imported, can_profile=can(request.user, store, "channels.manage"),
        profile=shop_profile.panel(channel, timezone.localdate()),
        csv_form=import_form,  # template still uses csv_form variable name
        import_form=import_form,
        summary=summary, platform=PLATFORMS[channel.platform],
        api=for_channel(channel), api_ready=bool(for_channel(channel) and for_channel(channel).ready),
        banks=_banks(store) if for_channel(channel) else [],
        holds=channel.holds.aggregate(orders=Count("external_order_id", distinct=True), units=Sum("quantity")),
        api_listings=channel.listings.exclude(external_item_id="").count() if channel.connection == "api" else 0))


def _banks(store):
    from apps.accounting.bank import bank_accounts
    return list(bank_accounts(store))


def _shopee_redirect(store, channel):
    """Where Shopee sends the seller back; ``state`` is signed so nobody can attach a shop to another company."""
    state = signing.dumps({"c": channel.id, "s": store.id}, salt=SHOPEE_SALT)
    return f"{settings.PUBLIC_BASE_URL}{reverse('merchant-shopee-callback')}?state={state}"


def _tiktok_state(store, channel):
    return signing.dumps({"c": channel.id, "s": store.id}, salt=TIKTOK_SALT)


def _api_action(request, store, channel, connector, action):
    """Connect, sync, match products, payout account and disconnect, for Shopee and TikTok Shop alike."""
    from apps.integrations.http import ProviderError

    from .adapters import ChannelNotReady
    from .services import pull_one_channel
    back = redirect("merchant-channel-detail", channel_id=channel.id)
    label = connector.label
    try:
        if action == "connect":
            if connector.key == "shopee":
                return redirect(shopee_api.auth_url(_shopee_redirect(store, channel)))
            return redirect(connector.module.authorize_url(_tiktok_state(store, channel)))
        if action == "disconnect":
            connector.module.disconnect(channel)
            AuditLog.objects.create(store=store, actor=request.user, action="channel.api_disconnected",
                object_type="SalesChannel", object_id=str(channel.id), details={})
            messages.success(request, f"Koneksi API {label} diputus. Toko ini kembali memakai impor file.")
        elif action == "sync":
            summary = pull_one_channel(channel, imported_by=request.user)
            if summary["errors"]:
                messages.error(request, f"Sinkron {label} belum berhasil: {summary['errors'][0]}")
            else:
                income = summary.get("income") or {}
                text = f"Sinkron {label}: {summary['created']} pesanan baru, {summary.get('updated', 0)} diperbarui."
                if income.get("waiting"):
                    text += " " + income["waiting"]
                elif "orders" in income:
                    text += (f" Dana cair: {income['orders']} pesanan, {income['payouts']} pencairan dicatat"
                        f" (biaya {rp(income['fees'])}, PPh 22 {rp(income['pph22'])}).")
                returns = summary.get("returns") or {}
                if returns.get("credited"):
                    text += f" Retur: {returns['credited']} pesanan dibuatkan nota kredit."
                messages.success(request, text)
                for problem in ((income.get("errors") or []) + (returns.get("errors") or []))[:3]:
                    messages.warning(request, problem)
        elif action == "payout_bank":
            from apps.accounting.bank import bank_accounts
            channel.payout_bank_account = next((b for b in bank_accounts(store)
                if str(b.pk) == request.POST.get("bank_account")), None)
            channel.save(update_fields=["payout_bank_account"])
            messages.success(request, f"Rekening pencairan {label} disimpan." if channel.payout_bank_account
                else "Rekening pencairan dikosongkan: biaya dan dana cair tidak ditarik otomatis.")
        elif action == "items":
            match_listings(channel)
            matched, unknown = connector.module.match_items(channel)
            messages.success(request, f"{matched} SKU cocok dengan produk {label}."
                + (f" {len(unknown)} SKU {label} belum ada di katalog: {', '.join(unknown[:5])}." if unknown else ""))
        else:
            raise Http404
    except (ChannelNotReady, ProviderError) as error:
        messages.error(request, str(error))
    return back


@login_required(login_url="/login/")
def merchant_tiktok_callback(request):
    """TikTok Shop sends the seller back here (the redirect URL set on the app in Partner Center) with ``code``
    and our signed ``state`` after they approve the app."""
    from apps.integrations.http import ProviderError

    from . import tiktok_api
    from .adapters import ChannelNotReady
    try:
        state = signing.loads(request.GET.get("state", ""), salt=TIKTOK_SALT, max_age=3600)
    except signing.BadSignature as error:
        raise Http404 from error
    channel = get_object_or_404(SalesChannel, id=state["c"], store_id=state["s"],
        platform__in=("tiktok_shop", "tokopedia"))
    _require_roles(request, channel.store, CHANNEL_ROLES)
    code = request.GET.get("code", "")
    if not code:
        messages.error(request, "TikTok Shop tidak mengirim izin. Coba Hubungkan TikTok Shop lagi.")
    else:
        try:
            tiktok_api.connect(channel, code)
        except (ChannelNotReady, ProviderError, KeyError) as error:
            messages.error(request, f"Gagal menghubungkan TikTok Shop: {error}")
        else:
            AuditLog.objects.create(store=channel.store, actor=request.user, action="channel.api_connected",
                object_type="SalesChannel", object_id=str(channel.id), details={"shop_id": channel.external_shop_id})
            messages.success(request, "Toko TikTok Shop terhubung. Pesanan dan stok kini disinkronkan otomatis.")
    return redirect(reverse("merchant-channel-detail", args=[channel.id]) + f"?store={channel.store_id}")


@login_required(login_url="/login/")
def merchant_shopee_callback(request):
    """Shopee sends the seller back here with ``code`` and ``shop_id`` after they approve the app."""
    from apps.integrations.http import ProviderError

    from .adapters import ChannelNotReady
    try:
        state = signing.loads(request.GET.get("state", ""), salt=SHOPEE_SALT, max_age=3600)
    except signing.BadSignature as error:
        raise Http404 from error
    channel = get_object_or_404(SalesChannel, id=state["c"], store_id=state["s"], platform="shopee")
    _require_roles(request, channel.store, CHANNEL_ROLES)
    code, shop_id = request.GET.get("code", ""), request.GET.get("shop_id", "")
    if not code or not shop_id.isdigit():
        messages.error(request, "Shopee tidak mengirim izin. Coba Hubungkan Shopee lagi.")
    else:
        try:
            shopee_api.connect(channel, code, shop_id)
        except (ChannelNotReady, ProviderError) as error:
            messages.error(request, f"Gagal menghubungkan Shopee: {error}")
        else:
            AuditLog.objects.create(store=channel.store, actor=request.user, action="channel.api_connected",
                object_type="SalesChannel", object_id=str(channel.id), details={"shop_id": shop_id})
            messages.success(request, "Toko Shopee terhubung. Pesanan dan stok kini disinkronkan otomatis.")
    return redirect(reverse("merchant-channel-detail", args=[channel.id]) + f"?store={channel.store_id}")




@login_required(login_url="/login/")
def merchant_import(request):
    """3-step import wizard: pick platform → upload file → results saved to ImportBatch."""
    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES)

    import csv as _csv

    # Step metadata per platform
    IMPORT_PLATFORMS = {
        "shopee": {
            "label": "Shopee", "icon": "🟠", "file_type": "xlsx", "mark": "S",
            "color": "#EE4D2D", "text_color": "#fff",
            "tagline": "Ekspor langsung dari Seller Center",
            "badge": ".xlsx / .csv",
            "instructions": [
                "Buka Shopee Seller Center → Pesanan Saya",
                "Pilih rentang tanggal, klik Ekspor Pesanan (semua status juga boleh: yang belum selesai dilewati)",
                "Unduh file .xlsx yang dikirim ke email",
                "Upload file tersebut di sini — tidak perlu reformatting",
            ],
            "accept": ".xlsx,.csv",
        },
        "tokopedia": {
            "label": "Tokopedia / TikTok Shop", "icon": "🟢", "file_type": "xlsx", "mark": "T",
            "color": "#42B549", "text_color": "#fff",
            "tagline": "Satu Seller Center, satu file ekspor untuk keduanya",
            "badge": ".xlsx",
            "instructions": [
                "Buka Seller Center Tokopedia / TikTok Shop → Pesanan → Kelola pesanan",
                "Klik Ekspor, pilih rentang tanggal (semua status juga boleh: yang belum selesai dilewati)",
                "Unduh file .xlsx yang dihasilkan (bukan template CSV)",
                "Upload langsung di sini — tidak perlu reformatting",
            ],
            "accept": ".xlsx,.csv",
        },
        "lazada": {
            "label": "Lazada", "icon": "🔵", "file_type": "xlsx", "mark": "L",
            "color": "#0F146D", "text_color": "#fff",
            "tagline": "Ekspor langsung dari Seller Center",
            "badge": ".xlsx / .csv",
            "instructions": [
                "Buka Lazada Seller Center → Pesanan → Semua pesanan",
                "Klik Ekspor, pilih rentang tanggal",
                "Unduh file hasil ekspor (.xlsx atau .csv)",
                "Upload langsung di sini — tidak perlu reformatting",
            ],
            "accept": ".xlsx,.csv",
        },
        "manual": {
            "label": "Manual / Lainnya", "icon": "📋", "file_type": "csv", "mark": "M",
            "color": "#6B7280", "text_color": "#fff",
            "tagline": "Channel lain atau input manual",
            "badge": ".csv",
            "instructions": [
                "Unduh template CSV Patuhdata",
                "Isi data pesanan dari channel manapun",
                "Upload file .csv di sini",
            ],
            "accept": ".csv",
        },
    }

    platform = request.GET.get("platform") or request.POST.get("platform", "")
    if platform == "tiktok_shop":
        platform = "tokopedia"  # one Seller Center and one export file: imported as one channel
    selected = IMPORT_PLATFORMS.get(platform)
    form = OrdersImportForm()
    summary = None
    from . import import_prefs
    pref = import_prefs.get(request.user, store)
    if request.method == "POST" and selected and request.POST.get("save_default") == "1":
        import_prefs.save_import_defaults(request.user, store, states=set(request.POST.getlist("states")),
            category=request.POST.get("category", "regular"), soft=request.POST.get("soft") == "1",
            show_in_orders=request.POST.get("show_in_orders", "1") == "1")
        pref = import_prefs.get(request.user, store)

    if request.method == "POST" and selected and any(request.POST.getlist("match_to")):
        try:
            _save_sku_matches(request, store)
        except ValueError as error:
            messages.error(request, str(error))
    if request.method == "POST" and selected:
        form = OrdersImportForm(request.POST, request.FILES)
        uploads = request.FILES.getlist("file")
        channel, shop_error = None, ""
        try:
            channel = channel_for_import(store, platform, request.POST.get("shop", ""))
        except ShopNotChosen as error:
            shop_error = str(error)
        if len(uploads) > 20:
            form.add_error("file", "Maksimal 20 file sekaligus.")
        elif shop_error:
            form.add_error(None, shop_error)
        elif form.is_valid():
            uploads = uploads or [form.cleaned_data["file"]]
            soft = request.POST.get("soft") == "1"
            replace_sheet = request.POST.get("replace_sheet") == "1"
            category = request.POST.get("category", "regular")
            show_in_orders = request.POST.get("show_in_orders", "1") == "1"
            if platform == "manual":
                states = None
            else:
                chosen = set(request.POST.getlist("states"))
                states = {st for st in IMPORT_STATES if st in chosen}
            from . import status_choice
            status_map = {}
            if platform != "manual":
                posted = status_choice.from_post(request.POST, platform)
                status_choice.remember(request.user, store, platform, posted)
                status_map = {**status_choice.saved(request.user, store, platform), **posted}
            from apps.shops.models import AuditLog

            from .parsers import parse_order_file
            summary = None
            # Read every file first: a large upload goes to the worker in parts (``order_jobs``), a small one is
            # imported now.
            from . import import_files, order_jobs
            parsed = []
            for upload in uploads:
                try:
                    problem = OrdersImportForm.check_upload(upload)
                    if problem:
                        raise ChannelImportError(problem)
                    orders, skipped = parse_order_file(platform, upload)
                except (ChannelImportError, UnicodeDecodeError, _csv.Error) as error:
                    if len(uploads) == 1:
                        form.add_error("file", f"File tidak dapat dibaca: {error}")
                    else:
                        summary = summary or {"errors": [], "soft": soft}
                        summary.setdefault("errors", []).append(f"{upload.name}: file tidak dapat dibaca: {error}")
                    continue
                parsed.append((upload, orders, skipped))
            if parsed and channel is None:
                channel = get_or_create_channel(store, platform, name=f"Toko {selected['label']}")
            files = {upload: import_files.keep_orders(channel, upload, orders, actor=request.user)
                for upload, orders, _skipped in parsed}
            if sum(len(orders) for _u, orders, _s in parsed) > order_jobs.DIRECT_LIMIT:
                options = {"soft": soft, "category": category, "finished_only": platform != "manual",
                    "include_cancelled": True, "states": sorted(states) if states is not None else None,
                    "show_in_orders": show_in_orders, "status_map": status_map, "replace_sheet": replace_sheet}
                jobs = [order_jobs.queue(channel, orders, file_name=upload.name, actor=request.user,
                    options={**options, "skipped": skipped}) for upload, orders, skipped in parsed]
                for error in (summary or {}).get("errors", []):
                    messages.error(request, error)
                return redirect(reverse("merchant-import-jobs") + "?" + "&".join(f"id={job.pk}" for job in jobs))
            for upload, orders, skipped in parsed:
                kept = files[upload]
                one = import_orders(channel, orders, soft=soft,
                    file_name=upload.name, imported_by=request.user, skipped=skipped,
                    category=category, finished_only=platform != "manual",
                    include_cancelled=True, states=states, show_in_orders=show_in_orders,
                    status_map=status_map, replace_sheet=replace_sheet)
                one["skipped"] = skipped
                one["platform_label"] = selected["label"]
                AuditLog.objects.create(store=store, actor=request.user,
                    action="channel.orders_imported", object_type="SalesChannel",
                    object_id=str(channel.id),
                    details={"platform": platform, "file": upload.name, "created": one["created"],
                             "duplicates": one["duplicates"],
                             "updated": one["updated"], "cancelled": one["cancelled"],
                             "skipped": skipped, "not_finished": one["not_finished"],
                             "cancelled_skipped": one["cancelled_skipped"],
                             "status_skipped": one["status_skipped"], "status_map": status_map,
                             "states": sorted(states) if states is not None else "all",
                             "show_in_orders": show_in_orders, "replaced_sheet": one["replaced_sheet"],
                             "soft": soft, "errors": len(one["errors"]), "imported_file": kept.pk})
                if summary is None:
                    summary = one
                else:
                    for key, value in one.items():
                        if isinstance(value, bool) or key in {"batch_id", "platform_label"}:
                            continue
                        if isinstance(value, int):
                            summary[key] = summary.get(key, 0) + value
                        elif isinstance(value, list):
                            summary.setdefault(key, []).extend(f"{upload.name}: {v}" for v in value)
                if len(uploads) > 1 and one["errors"]:
                    one["errors"] = [f"{upload.name}: {e}" for e in one["errors"]]
            if summary is not None:
                summary.setdefault("platform_label", selected["label"])
                for key in ("created", "updated", "cancelled", "duplicates", "not_finished",
                            "cancelled_skipped", "status_skipped", "no_stock", "new_products", "skipped"):
                    summary.setdefault(key, 0)
                summary["files"] = len(uploads)
                if summary["created"] or summary["updated"]:
                    messages.success(request,
                        f"{summary['created']} pesanan baru dari {selected['label']} diimpor, "
                        f"{summary['updated']} pesanan diperbarui statusnya"
                        + (f", {summary['cancelled']} dibatalkan/diretur dan stoknya dikembalikan."
                           if summary["cancelled"] else "."))
                if summary.get("before_books"):
                    messages.info(request, f"{summary['before_books']} pesanan dijual sebelum tanggal mulai "
                        "pembukuan: dicatat sebagai saldo awal piutang marketplace (tanpa penjualan, PPN, atau stok), "
                        "agar pencairannya nanti cocok. Jangan isi Piutang marketplace yang sama di Saldo awal.")
                if summary.get("replaced_sheet"):
                    messages.info(request, f"{summary['replaced_sheet']} pesanan sebelumnya dicatat dari impor "
                        "penjualan Excel: invoice lamanya dibatalkan dan diganti data file pesanan ini.")

    return render(request, "merchant/import.html", _merchant_context(request, store,
        import_platforms=IMPORT_PLATFORMS,
        import_states=[("completed", "Selesai", "Jadi penjualan penuh (invoice, stok, pembayaran)."),
                       ("shipped", "Sedang dikirim", "Invoice dibuat, status pesanan: dikirim."),
                       ("active", "Diproses / dikemas", "Invoice dibuat, pesanan menunggu dikirim."),
                       ("cancelled", "Dibatalkan", "Hanya dicatat dengan statusnya, bukan penjualan."),
                       ("returned", "Retur / dikembalikan", ("Hanya dicatat dengan statusnya, bukan penjualan; "
                        "bila sudah pernah diimpor sebagai penjualan, penjualannya ditarik kembali."))],
        default_states=set(request.POST.getlist("states")) if request.method == "POST" else import_prefs.states_of(pref),
        pref=pref, saved_default=bool(pref.pk),
        categories=ImportBatch.CAT_CHOICES,
        chosen_category=request.POST.get("category") if request.method == "POST" else pref.category,
        chosen_soft=(request.POST.get("soft") == "1") if request.method == "POST" else pref.soft,
        chosen_show=(request.POST.get("show_in_orders", "1") == "1") if request.method == "POST" else pref.show_in_orders,
        shops=shops_on(store, platform) if selected else [], chosen_shop=request.POST.get("shop") or request.GET.get("toko", ""),
        platform=platform, selected=selected, sheet_sales=_sheet_sales(store, platform),
        chosen_replace=(request.POST.get("replace_sheet") == "1") if request.method == "POST" else True,
        form=form, summary=summary,
    ))


def _sheet_sales(store, platform):
    """How many live invoices a sales sheet made for this marketplace (by order number): the import page then
    offers to replace them with the order file's own, so one sale is never booked twice."""
    from apps.tax.models import Invoice
    if not platform or platform == "manual":
        return 0
    platforms = {"tokopedia", "tiktok_shop"} if platform in ("tokopedia", "tiktok_shop") else {platform}
    return (Invoice.objects.filter(store=store, order__channel__in=platforms, order__channel_order__isnull=True)
            .exclude(status=Invoice.STATUS_VOID).exclude(order__external_order_id="")
            .exclude(order__external_order_id__startswith="AUTO-").count())


@login_required(login_url="/login/")
def merchant_import_jobs(request):
    """Progress of large order files the worker imports in parts; the page refreshes itself until they end."""
    from .models import OrderImportJob
    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES)
    ids = [value for value in request.GET.getlist("id") if value.isdigit()][:20]
    jobs = list(OrderImportJob.objects.filter(store=store, pk__in=ids).select_related("channel", "batch")) if ids else \
        list(OrderImportJob.objects.filter(store=store).select_related("channel", "batch").order_by("-created_at")[:10])
    running = any(job.running for job in jobs)
    template = "merchant/_import_jobs.html" if request.headers.get("HX-Request") else "merchant/import_jobs.html"
    return render(request, template, _merchant_context(request, store, jobs=jobs, running=running,
        query=request.GET.urlencode()))


@login_required(login_url="/login/")
def merchant_import_statuses(request):
    """"Periksa dulu": read the chosen files and show what the import will do (``import_check``): every status
    in them with what it will become, the orders that become sales, SKUs to match and stock that is short.
    Writes nothing, except the SKU matches the person confirms with "Simpan pencocokan" (``?match=1``)."""
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES)
    import csv as _csv

    from . import import_check, status_choice
    from .parsers import parse_order_file
    platform = request.POST.get("platform", "")
    if platform == "tiktok_shop":
        platform = "tokopedia"
    saved, match_error = 0, ""
    if request.GET.get("match") == "1":
        try:
            saved = _save_sku_matches(request, store)
        except ValueError as error:
            match_error = str(error)
    texts, problems, orders, skipped = [], [], [], 0
    for upload in request.FILES.getlist("file")[:20]:
        try:
            problem = OrdersImportForm.check_upload(upload)
            if problem:
                raise ChannelImportError(problem)
            found, unpaid = parse_order_file(platform, upload)
        except (ChannelImportError, UnicodeDecodeError, _csv.Error) as error:
            problems.append(f"{upload.name}: {error}")
            continue
        texts += [order.status_text for order in found]
        orders += found
        skipped += unpaid
    mapping = {**status_choice.saved(request.user, store, platform), **status_choice.from_post(request.POST, platform)}
    report, channel = None, None
    try:
        channel = channel_for_import(store, platform, request.POST.get("shop", ""))
    except ShopNotChosen as error:      # what is new or already in depends on the shop
        problems.append(str(error))
        orders = []
    if orders:
        states = None
        if platform != "manual":
            chosen = set(request.POST.getlist("states"))
            states = {st for st in IMPORT_STATES if st in chosen}
        report = import_check.check(store, platform, orders, states=states,
            status_map=mapping if platform != "manual" else None, soft=request.POST.get("soft") == "1",
            skipped=skipped, channel=channel)
    from apps.tax.invoice_batch import catalog_codes
    return render(request, "merchant/_import_status_map.html", {
        "rows": status_choice.table(platform, texts, mapping) if platform != "manual" else [],
        "choices": status_choice.MARKETPLACE, "problems": problems, "picked": bool(request.FILES.getlist("file")),
        "kind": "marketplace", "report": report, "saved_matches": saved, "match_error": match_error,
        "catalog_codes": catalog_codes(store) if report and report["unknown"] else []})


def _save_sku_matches(request, store):
    """Save the "Samakan dengan" pairs of the check (``match_from`` / ``match_to``) as SKU aliases. Returns how
    many were saved; raises ValueError naming a SKU that is not in the catalog."""
    from apps.tax.invoice_batch import BatchError, save_aliases
    pairs = list(zip(request.POST.getlist("match_from"), request.POST.getlist("match_to"), strict=False))
    try:
        return save_aliases(store, pairs, actor=request.user)
    except BatchError as error:
        raise ValueError(str(error)) from error


@login_required(login_url="/login/")
def merchant_sales(request):
    """Ringkasan penjualan: every channel together for a period (``channels/sales_summary.py``)."""
    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES | roles("sales.view"))
    from .sales_summary import summary
    data = summary(store, request.GET)
    data["recent_batches"] = (ImportBatch.objects.filter(store=store, imported_at__date__gte=data["date_from"],
        imported_at__date__lte=data["date_to"]).select_related("channel").order_by("-imported_at")[:10])
    from django.utils import timezone

    from . import sales_recon
    if can(request.user, store, "reports.view"):
        data["recon_card"] = sales_recon.card(store, timezone.localdate())
    if can(request.user, store, "analysis.digest"):
        from . import digest
        data["sales_digest"] = digest.settings_for(store)
    return render(request, "merchant/sales.html", _merchant_context(request, store, **data))


@login_required(login_url="/login/")
def merchant_sales_invoices(request):
    """Unified sales invoice list — all orders from all channels."""
    from decimal import Decimal

    from django.db.models import Count, Sum

    from apps.orders.models import Order

    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES | roles("sales.view"))

    # Bulk issue invoices for all uninvoiced orders
    if request.method == "POST":
        _require_roles(request, store, CHANNEL_ROLES)
        if request.POST.get("action") == "bulk_issue" and sites.limited(request.user, store):
            raise Http404     # issues invoices for every site's orders
        if request.POST.get("action") == "bulk_issue":
            from apps.orders.models import Order as _Ord
            from apps.tax.services import NOT_INVOICED, issue_invoice_for_order
            count = 0
            for _o in _Ord.objects.filter(store=store, invoice__isnull=True).exclude(status__in=NOT_INVOICED):
                try:
                    _, created = issue_invoice_for_order(_o)
                    if created:
                        count += 1
                except Exception:  # one bad order must not stop the batch; it stays without invoice
                    logger.exception("issuing invoice for order %s failed", _o.pk)
            messages.success(request, f"{count} invoice berhasil diterbitkan.")
            return redirect("merchant-sales-invoices")

    # Keep "Jatuh tempo" current even if the books worker has not run today
    import datetime as _dt

    from apps.tax.models import Invoice as _Inv
    from apps.tax.posting import mark_overdue
    mark_overdue(store)


    REVENUE_STATUSES = {"paid", "confirmed", "allocated", "picking", "packed",
                        "shipped", "delivered", "completed",
                        "refund_requested", "partially_refunded", "refunded"}

    # --- Filters: one shared implementation (invoice_filters) for the page and its exports ---
    from django.db.models import Value
    from django.db.models.functions import Coalesce

    from apps.accounting.views import render_partial
    from apps.tax.models import InvoicePayment as _Pay

    from .invoice_filters import (
        KEYS,
        PRESETS,
        SORTS,
        TABS,
        apply_filters,
        apply_sort,
        apply_tab,
        origin_table,
        values,
    )

    params = request.GET
    every_sale = qs = sites.scope(Order.objects.filter(store=store), request.user, store, "invoice__warehouse").select_related(
        "invoice", "customer", "consignment_partner").order_by("-created_at")
    qs, active_filters = apply_filters(qs, params, _dt.date.today())
    status_filter = params.get("status", "")
    inv_filter = params.get("inv", "")
    tab_base = qs
    invoice_tabs = [(code, label, tab_base.filter(cond).count() if cond is not None
        else tab_base.count()) for code, label, cond in TABS]
    qs = apply_sort(apply_tab(qs, inv_filter), params.get("sort", ""))
    tab_labels = {code: label for code, label, _ in TABS}
    if inv_filter and inv_filter in tab_labels:
        active_filters.append({"label": tab_labels[inv_filter],
            "keys": ["inv"]})

    # Money still owed on the invoices in view, and how much of it is late.
    open_statuses = [_Inv.STATUS_ISSUED, _Inv.STATUS_PARTIAL, _Inv.STATUS_OVERDUE]
    open_invoices = _Inv.objects.filter(store=store, order__in=qs, status__in=open_statuses)
    def _owed(invoices):
        billed = invoices.aggregate(t=Sum("total"))["t"] or Decimal(0)
        paid = _Pay.objects.filter(invoice__in=invoices).aggregate(t=Sum("amount"))["t"] or Decimal(0)
        from apps.tax.models import CreditNote as _CN
        credited = _CN.objects.filter(invoice__in=invoices).exclude(status=_CN.STATUS_VOID
            ).aggregate(t=Sum("applied"))["t"] or Decimal(0)
        return billed - paid - credited
    outstanding = _owed(open_invoices)
    # The bottom line of the table: every invoice in this view (all pages), without drafts and voided ones.
    billed = _Inv.objects.filter(store=store, order__in=qs, status__in=[*open_statuses, _Inv.STATUS_PAID])
    grand = {"count": billed.count(), "total": billed.aggregate(t=Sum("total"))["t"] or Decimal(0),
        "paid": _Pay.objects.filter(invoice__in=billed).aggregate(t=Sum("amount"))["t"] or Decimal(0), "left": outstanding}
    grand["credited"] = grand["total"] - grand["paid"] - grand["left"]
    overdue_total = _owed(open_invoices.filter(status=_Inv.STATUS_OVERDUE))
    # Paid invoices less what credit notes took off them, so a sale that came back is not counted as paid.
    paid_invoices = _Inv.objects.filter(store=store, order__in=qs, status=_Inv.STATUS_PAID)
    from apps.tax.models import CreditNote as _CreditNote
    paid_total = (paid_invoices.aggregate(t=Sum("total"))["t"] or Decimal(0)) - (_CreditNote.objects.filter(
        invoice__in=paid_invoices).exclude(status=_CreditNote.STATUS_VOID).aggregate(t=Sum("applied"))["t"] or Decimal(0))

    rev_qs = qs.filter(status__in=REVENUE_STATUSES)
    totals = rev_qs.aggregate(revenue=Sum("total"), orders=Count("id"))
    revenue = totals["revenue"] or Decimal(0)
    order_count = totals["orders"] or 0

    used_statuses = (Order.objects.filter(store=store)
                     .values_list("status", flat=True).distinct().order_by("status"))
    status_label_map = dict(Order._meta.get_field("status").choices)
    status_choices = [(s, status_label_map.get(s, s)) for s in used_statuses]

    recent_batches = (ImportBatch.objects.filter(store=store)
                      .select_related("channel").order_by("-imported_at")[:5])

    qs = qs.annotate(inv_paid=Coalesce(Sum("invoice__payments__amount"), Value(Decimal(0))))
    # Each row shows amount_due, which reads the invoice's payments and credit notes: load them once per page.
    qs = qs.prefetch_related("invoice__payments", "invoice__credit_notes", "invoice__exchanges_out",
        "invoice__items")
    page, page_range, page_query = paginate(request, qs, 50)
    today = _dt.date.today()
    for order in page.object_list:
        invoice = getattr(order, "invoice", None)
        order.inv_due = invoice.amount_due if invoice and invoice.status not in (
            _Inv.STATUS_VOID, _Inv.STATUS_DRAFT) else None
        lines = list(invoice.items.all()) if invoice else []
        order.goods, order.pieces = lines, sum((line.quantity for line in lines), Decimal(0))
        order.overdue_days = ((today - invoice.due_date).days if invoice and invoice.due_date
            and invoice.due_date < today and order.inv_due else 0)

    from urllib.parse import urlencode
    filter_query = urlencode([(key, value) for key in KEYS
        for value in (values(params, key) if key in ("channel", "mitra", "asal") else [params.get(key, "")]) if value])

    # Own shop / mitra by marketplace, counted within every other filter.
    from apps.settlements.models import ConsignmentPartner

    from .models import SalesChannel
    others = {key: params.get(key) for key in KEYS if key not in ("channel", "jenis", "asal", "mitra")}
    others["mitra"] = ",".join(values(params, "mitra"))
    origin_base = apply_tab(apply_filters(every_sale, others, today)[0], inv_filter)
    origin = origin_table(origin_base, params, with_mitra=ConsignmentPartner.objects.filter(store=store).exists(),
        extra=SalesChannel.objects.filter(store=store).values_list("platform", flat=True))
    mitra_filter = {int(v) for v in values(params, "mitra") if v.isdigit()}
    # Every mitra is offered (0 before its first sale), counted within the chosen boxes: Shopee + ABShop.
    boxes = {key: ",".join(values(params, key)) for key in ("channel", "jenis", "asal")}
    per_mitra = dict(apply_filters(every_sale, boxes, today)[0].filter(consignment_partner__isnull=False,
        invoice__isnull=False).exclude(invoice__status__in=(_Inv.STATUS_DRAFT, _Inv.STATUS_VOID)).order_by()
        .values_list("consignment_partner").annotate(n=Count("pk")))
    mitra_chips = [{"id": partner.pk, "label": partner.name, "count": per_mitra.get(partner.pk, 0),
        "active": partner.pk in mitra_filter}
        for partner in ConsignmentPartner.objects.filter(store=store).order_by("name")
        if partner.is_active or partner.pk in per_mitra or partner.pk in mitra_filter]

    from .invoice_filters import date_range
    start, end, _label = date_range(params, today)
    return render_partial(request, "merchant/sales_invoices.html", "merchant/_sales_invoices_list.html",
        _merchant_context(request, store,
        orders=page.object_list, page_obj=page, page_range=page_range, page_query=page_query,
        origin=origin, grand=grand, mitra_value=",".join(values(params, "mitra")), status_filter=status_filter, inv_filter=inv_filter,
        presets=PRESETS, sorts=SORTS, sort=params.get("sort", "newest"), crm=params.get("crm", ""),
        draft_count=__import__("apps.tax.models", fromlist=["InvoiceDraft"]).InvoiceDraft.objects.filter(
            store=store).count(),
        active_filters=active_filters, range_preset=params.get("range", ""),
        oob=bool(request.headers.get("HX-Request") and not request.headers.get("HX-History-Restore-Request")),
        date_from=params.get("date_from") or (start.isoformat() if start and not params.get("range") else ""),
        date_to=params.get("date_to") or (end.isoformat() if end and not params.get("range") else ""),
        min_total=params.get("min_total", ""), max_total=params.get("max_total", ""),
        query=params.get("q", "").strip(), filter_query=filter_query,
        mitra_chips=mitra_chips, status_choices=status_choices,
        revenue=revenue, order_count=order_count, outstanding=outstanding,
        overdue_total=overdue_total, paid_total=paid_total,
        invoice_tabs=invoice_tabs, recent_batches=recent_batches,
    ))


@login_required(login_url="/login/")
def merchant_channel_buyers(request):
    """Marketplace buyer profiles auto-created from XLSX/CSV imports."""
    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES | {"viewer"})

    qs = ChannelBuyer.objects.filter(store=store)

    platform_filter = request.GET.get("platform", "")
    if platform_filter:
        qs = qs.filter(platform=platform_filter)

    q = request.GET.get("q", "").strip()
    if q:
        from django.db.models import Q
        qs = qs.filter(
            Q(name__icontains=q) | Q(external_id__icontains=q) |
            Q(city__icontains=q) | Q(province__icontains=q)
        )

    member_filter = request.GET.get("member", "")
    if member_filter == "1":
        qs = qs.filter(is_member=True)

    page, page_range, page_query = paginate(request, qs, 25)

    return render(request, "merchant/channel_buyers.html", _merchant_context(request, store,
        buyers=page.object_list, page_obj=page, page_range=page_range, page_query=page_query,
        platforms=ChannelBuyer.PLATFORMS, platform_filter=platform_filter,
        query=q, member_filter=member_filter,
        total_buyers=ChannelBuyer.objects.filter(store=store).count(),
        member_count=ChannelBuyer.objects.filter(store=store, is_member=True).count(),
    ))


@login_required(login_url="/login/")
def channel_orders_template(request):
    _staff_store(request)
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="template-pesanan-marketplace.csv"'
    writer = csv.writer(response)
    writer.writerow(CSV_COLUMNS)
    writer.writerow(["SHP-240001", "Budi Santoso", "081234567890", "Jl. Merdeka 1, Bandung 40111",
        "SKU-001", "2", "75000", "12000", "5000", "J&T Express", "JT1234567890"])
    writer.writerow(["SHP-240001", "", "", "", "SKU-002", "1", "50000", "", "", "", ""])
    return response


@login_required(login_url="/login/")
def channel_stock_csv(request, channel_id):
    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES | {"viewer"})
    channel = get_object_or_404(SalesChannel, id=channel_id, store=store)
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="stok-{channel.platform}-{store.slug}.csv"'
    writer = csv.writer(response)
    writer.writerow(["sku", "produk", "varian", "stok_tersedia"])
    for listing in channel.listings.select_related("product", "variant"):
        writer.writerow([listing.sku, listing.product.name,
            listing.variant.name if listing.variant_id else "", listing.available_stock])
    return response


@login_required(login_url="/login/")
def merchant_invoice_issue(request, order_id):
    """Issue (create) an invoice for an existing order that doesn't have one yet."""
    import uuid as _uuid

    from apps.orders.models import Order
    from apps.tax.services import issue_invoice_for_order

    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES)
    order = get_object_or_404(Order, id=_uuid.UUID(str(order_id)), store=store)

    if request.method == "POST":
        try:
            invoice, created = issue_invoice_for_order(order)
            if created:
                messages.success(request, f"Invoice {invoice.number} berhasil diterbitkan.")
            else:
                messages.info(request, f"Invoice {invoice.number} sudah ada.")
            return redirect("merchant-invoice-detail", invoice_id=invoice.id)
        except Exception as exc:
            logger.exception("issuing invoice for order %s failed", order.pk)
            messages.error(request, f"Gagal menerbitkan invoice: {exc}")
            return redirect("merchant-sales-invoices")

    raise Http404


def _returnable_doc(invoice):
    """Goods on this invoice can come back or be swapped (not void, draft or an opening balance)."""
    return invoice.status not in {"void", "draft"} and invoice.order.order_type != "opening"


@login_required(login_url="/login/")
def merchant_invoice_detail(request, invoice_id):
    """Sales invoice detail page — shows issued invoice with line items and payment history."""
    import uuid as _uuid

    from apps.tax.models import Invoice, InvoicePayment
    from apps.tax.services import record_payment

    store = _staff_store(request)
    _require_roles(request, store, INVOICE_READ_ROLES)

    # Invoice lookup by UUID
    try:
        invoice_uuid = _uuid.UUID(str(invoice_id))
        invoice = get_object_or_404(Invoice, id=invoice_uuid, store=store)
    except (ValueError, AttributeError):
        raise Http404

    if request.method == "POST":
        _require_roles(request, store, INVOICE_EDIT_ROLES)
        action = request.POST.get("action", "")

        if action == "pay":
            import datetime
            from decimal import Decimal, InvalidOperation

            from apps.tax.services import InvoiceError
            try:
                amount = Decimal(request.POST.get("amount", "0").replace(",", ""))
                paid_on_str = request.POST.get("paid_on", "")
                paid_on = datetime.date.fromisoformat(paid_on_str) if paid_on_str else datetime.date.today()
                method = request.POST.get("method", "transfer")
                reference = request.POST.get("reference", "")[:120]
                note = request.POST.get("note", "")[:200]
                withheld = Decimal(request.POST.get("withheld", "0").replace(".", "").replace(",", "") or "0")
                from apps.accounting.bank import bank_accounts
                bank = next((b for b in bank_accounts(store)
                    if str(b.pk) == request.POST.get("bank_account")), None)
                if invoice.currency:   # received in the invoice's own currency at the day's rate (foreign_sales.py)
                    from apps.tax.invoice_form_views import _number
                    payment = record_payment(invoice, 0, paid_on, method, reference, note, request.user,
                        bank_account=bank, foreign_amount=_number(request.POST.get("foreign_amount")),
                        fx_rate=request.POST.get("fx_rate"))
                    amount = payment.amount + payment.fx_difference
                else:
                    record_payment(invoice, amount, paid_on, method, reference, note, request.user,
                        bank_account=bank, withheld=withheld)
                from apps.shops.audit import log as audit_log
                audit_log(store, request.user, "invoice.paid", invoice, amount=amount, method=method)
                messages.success(request, "Pembayaran berhasil dicatat.")
            except (InvoiceError, InvalidOperation, ValueError) as exc:
                messages.error(request, f"Gagal: {exc}" if str(exc) else "Jumlah atau tanggal tidak valid.")
            return redirect("merchant-invoice-detail", invoice_id=invoice.id)

        if action == "early_pay":
            import datetime

            from apps.shops.audit import log as audit_log
            from apps.tax import early_pay
            try:
                note = early_pay.apply(invoice, datetime.date.today(), actor=request.user)
            except early_pay.EarlyPayError as error:
                messages.error(request, str(error))
            else:
                audit_log(store, request.user, "invoice.early_pay_taken", invoice, amount=note.total)
                messages.success(request, f"Diskon bayar cepat {early_pay.label(invoice)} diterapkan: {note.number}.")
            return redirect("merchant-invoice-detail", invoice_id=invoice.id)

        if action == "writeoff":
            import datetime

            from apps.accounting import approvals
            from apps.tax.services import InvoiceError
            from apps.tax.writeoff import write_off_invoice
            reason = request.POST.get("reason", "")
            try:
                when = datetime.date.fromisoformat(request.POST.get("date", "")) if request.POST.get("date") else datetime.date.today()
            except ValueError:
                messages.error(request, "Isi tanggal penghapusan dengan benar.")
                return redirect("merchant-invoice-detail", invoice_id=invoice.id)
            if approvals.required(store, "invoice_writeoff", invoice.amount_due, request.user):
                approvals.submit(store, "invoice_writeoff", invoice.amount_due,
                    f"Hapus piutang invoice {invoice.number}", {"invoice_id": str(invoice.pk),
                    "date": when.isoformat(), "reason": reason}, request.user, subject=invoice)
                messages.info(request, "Penghapusan piutang ini perlu persetujuan orang lain. Sudah diajukan di menu Persetujuan.")
            else:
                try:
                    write_off_invoice(invoice, date=when, reason=reason, actor=request.user)
                except InvoiceError as error:
                    messages.error(request, str(error))
                else:
                    messages.success(request, "Piutang invoice dihapus.")
            return redirect("merchant-invoice-detail", invoice_id=invoice.id)

        if action == "void":
            return _void_invoice_by_person(request, store, invoice)

        if action == "void_payment":
            from apps.tax import invoice_rules
            from apps.tax.services import InvoiceError
            payment = invoice.payments.filter(pk=request.POST.get("payment") or 0).first()
            if payment is None:
                messages.error(request, "Pembayaran tidak ditemukan.")
            else:
                try:
                    invoice_rules.void_payment(payment, reason=request.POST.get("reason", ""), actor=request.user)
                except InvoiceError as error:
                    messages.error(request, str(error))
                else:
                    messages.success(request, "Pembayaran dibatalkan: jurnalnya dibalik dan invoice terbuka lagi.")
            return redirect("merchant-invoice-detail", invoice_id=invoice.id)

    from apps.tax import mitra_lines
    items, mitra_gap = mitra_lines.annotate(invoice, invoice.items.select_related(
        "product", "variant__group", "variant__product").all())   # harga jual beside harga mitra on a mitra's sale
    payments = invoice.payments.all()
    amount_paid = sum(p.amount for p in payments)
    credited = invoice.credited
    order_lines_list = list(invoice.order.items.select_related("product", "variant__group", "variant__product"))
    for line in order_lines_list:   # a picture per line, so the return checklist is easy to scan
        if line.variant_id:
            line.photo = line.variant.image_url
        else:
            first = line.product.images.first()
            line.photo = first.image_url if first else ""
    if invoice.status != "void":   # a return form offers only what has not come back yet
        from apps.tax.returns import units_left
        left = units_left(invoice, order_lines_list)
        for line in order_lines_list:
            line.left = left.get(line.pk, line.quantity)
        order_lines_list = [line for line in order_lines_list if line.left > 0]
    amount_due = invoice.amount_due if invoice.status != "void" else invoice.total - amount_paid
    # Paid through the online shop, a gateway or a marketplace: settled without an InvoicePayment row
    # (the customer statement shows the same as "Lunas lewat ...").
    paid_elsewhere = 0
    if invoice.status == "paid" and amount_due > 0:
        paid_elsewhere = max(invoice.total - amount_paid, 0)   # what the buyer paid there
        amount_paid += paid_elsewhere
        amount_due = 0

    import datetime
    today = datetime.date.today().isoformat()

    from apps.accounting.bank import bank_accounts
    from apps.accounting.ledger import entries_for
    from apps.tax.receipts import credit_balance
    order = invoice.order
    credit_notes = list(invoice.credit_notes.all())
    journal = entries_for(store, [("invoice", invoice.pk)]
        + [("credit_note", note.pk) for note in credit_notes]
        + [("credit_note_promo", note.pk) for note in credit_notes]   # returns kept for promotion
        + [("invoice_payment", payment.pk) for payment in payments]
        + [("payment", tx.pk) for tx in order.payment_transactions.all()]
        + [("refund", refund.pk) for refund in order.refunds.all()])
    paid_pct = min(100, int((amount_paid + credited) * 100 / invoice.total)) if invoice.total else 0
    from apps.accounting.ledger import RECEIVABLE, control_tie
    ledger_tie = None   # does Piutang usaha in the books equal what the invoice says is owed?
    if not credit_notes_off_ledger(credit_notes):
        ledger_tie = control_tie(journal, RECEIVABLE, 0 if invoice.status == Invoice.STATUS_VOID else amount_due,
            label="Piutang usaha")
    from datetime import date as _date

    from apps.accounting import idempotency
    from apps.accounting.attachments import for_record as attachment_list
    from apps.tax import early_pay as _early_pay
    from apps.tax import foreign_sales as _fx
    fx = {"open": _fx.foreign_open(invoice)} if invoice.currency and invoice.fx_rate else None
    _today = _date.today()
    early = None
    if invoice.early_pay_percent and invoice.early_pay_days:
        _gone = _early_pay.taken(invoice)
        _cut = _early_pay.available(invoice, _today) if not _gone else 0
        early = {"label": _early_pay.label(invoice), "deadline": _early_pay.deadline(invoice), "taken": _gone,
            "discount": _cut, "open": bool(_cut) and _today <= _early_pay.deadline(invoice)}
    from apps.shops.audit import trail as audit_trail
    from apps.tax import mailing, sharing
    from apps.tax.exchanges import exchange_context

    from .invoice_recap import marketplace_summary
    swap = exchange_context(store, invoice, items)
    # Units that came back by return (credit notes outside exchanges), shown under their line like a swap.
    from apps.tax.models import CreditNoteItem
    swap_notes = {x.credit_note_id for x in swap["swaps"]}
    returned = {}
    for row in (CreditNoteItem.objects.filter(note__invoice=invoice).exclude(note__status="void")
            .exclude(note_id__in=swap_notes).exclude(invoice_item=None)
            .select_related("note").prefetch_related("note__return_requests__order_item")):
        returned.setdefault(row.invoice_item_id, []).append(row)
    for item in items:
        item.return_rows = returned.get(item.pk, [])
        for row in item.return_rows:   # the returns of this line's product and size, not the whole parcel
            row.returns = [ret for ret in row.note.return_requests.all() if ret.order_item
                and ret.order_item.product_id == item.product_id
                and (not item.variant_id or ret.order_item.variant_id == item.variant_id)]
    share_url, text = "", ""
    if invoice.status not in (Invoice.STATUS_VOID, Invoice.STATUS_DRAFT):
        share_url = sharing.public_url(request, invoice)
        text = sharing.message_text(invoice, share_url, amount_due)
    contacts = can(request.user, store, "customers.contacts")
    return render(request, "merchant/invoice_detail.html", _merchant_context(request, store,
        early=early, fx=fx, share_url=share_url,
        handover_line=invoice.handover_lines.filter(handover__status="live").select_related("handover").first(),
        giro_lines=invoice.giro_lines.filter(giro__status="open").select_related("giro"),
        wa_link=sharing.whatsapp_link(order.phone if contacts else "", text) if text else "",
        wa_account=__import__("apps.tax.share_views", fromlist=["_whatsapp_account"])._whatsapp_account(store) is not None,
        reminder_rows=__import__("apps.tax.share_views", fromlist=["reminder_rows"]).reminder_rows(invoice),
        reminder=bool(invoice.due_date and invoice.due_date < _date.today() and amount_due > 0),
        mail_text=mailing.default_message(invoice, invoice.amount_due) if text else "",
        mail_reply=mailing.reply_address(store, request.user), mail_autoopen=request.GET.get("kirim") == "1",
        buyer_email=(order.customer.email if order.customer_id and contacts else ""),
        marketplace=marketplace_summary(store, order), audit=audit_trail(store, invoice),
        attachments=attachment_list(store, "invoice", invoice.pk), attach_kind="invoice", attach_id=invoice.pk,
        invoice=invoice, items=items, mitra_gap=mitra_gap,
        item_cols=5 + int(invoice.has_line_discount) + int(mitra_gap is not None), payments=payments, order=order, credited=credited,
        credit_notes=credit_notes, banks=bank_accounts(store),
        credit_available=max(credit_balance(store, order.customer, invoice.buyer_name), 0),
        amount_paid=amount_paid, amount_due=amount_due, paid_pct=paid_pct,
        today=today, journal=journal, ledger_tie=ledger_tie,
        payment_methods=InvoicePayment.METHOD_CHOICES, swap=swap, idem_key=idempotency.new_key(),
        may_exchange=_can_exchange(request, store), paid_elsewhere=paid_elsewhere,
        may_return=_can_return(request, store), order_lines=order_lines_list,
        may_style=_can_style(request, store),
        open_retur=request.GET.get("retur") == "1", open_swap=request.GET.get("tukar") == "1",
        can_retur=_returnable_doc(invoice) and _can_return(request, store) and bool(order_lines_list),
        can_tukar=_returnable_doc(invoice) and _can_exchange(request, store) and bool(swap and swap.get("lines")),
        order_returns=list(order.return_requests.order_by("-created_at")),
        **_void_context(invoice),
    ))


def _void_context(invoice):
    """What the invoice page needs for Batalkan / terbitkan ulang and cancelling a payment (tax/invoice_rules.py)."""
    from apps.tax.invoice_rules import money_payments
    if invoice.status == "void":
        return {"can_reissue": not invoice.replaced_by_id and not invoice.import_fingerprint
            and invoice.order.order_type == "direct" and not getattr(invoice.order, "channel_order", None),
            "voidable_payments": set(), "money_payment_count": 0}
    paid = money_payments(invoice)
    return {"can_reissue": False, "money_payment_count": len(paid),
        "voidable_payments": {p.pk for p in paid if not p.receipt_id and not p.fx_difference}}


def _can_style(request, store):
    from apps.tax.sales_views import STYLE_ROLES
    return store.owner_id == request.user.id or store.staff_members.filter(
        user=request.user, role__in=STYLE_ROLES).exists()


def _can_return(request, store):
    from apps.shops.permissions import can
    return can(request.user, store, "returns.manage")


def _can_exchange(request, store):
    from apps.shops.permissions import can
    return can(request.user, store, "sales.edit")


def credit_notes_off_ledger(notes):
    """A refund taken off the marketplace payout credits Piutang marketplace, not Piutang usaha."""
    from apps.tax.models import CreditNote
    return any(note.excess_action == CreditNote.EXCESS_PLATFORM for note in notes)


@login_required(login_url="/login/")
def merchant_invoice_email(request, invoice_id):
    """Email the invoice with its PDF (a payment reminder when it is late) to the buyer."""
    import uuid as _uuid

    from apps.accounting import idempotency
    from apps.shops.audit import log as audit_log
    from apps.shops.buyer_privacy import mask_email
    from apps.tax import mailing, sharing
    from apps.tax.models import Invoice

    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES)
    invoice = get_object_or_404(Invoice, id=_uuid.UUID(str(invoice_id)), store=store)
    with idempotency.once(store, "invoice_email", request.POST.get("idem")) as run:
        if run.repeat:
            messages.info(request, "Email ini sudah dikirim.")
            return redirect("merchant-invoice-detail", invoice_id=invoice.id)
        try:
            to = mailing.send_invoice(invoice, sharing.public_url(request, invoice), request.POST.get("to", ""),
                message=request.POST.get("note", ""), user=request.user,
                copy_to=request.user.email if request.POST.get("copy") else "")
        except sharing.ShareError as error:
            messages.error(request, str(error))
        else:
            run.finish(invoice.pk)
            audit_log(store, request.user, "invoice.sent", invoice, channel="email", to=", ".join(map(mask_email, to)))
            messages.success(request, f"Invoice {invoice.number} dikirim ke {', '.join(to)}.")
    return redirect("merchant-invoice-detail", invoice_id=invoice.id)


@login_required(login_url="/login/")
def merchant_invoice_sent(request, invoice_id):
    """Remember that the seller sent the invoice (the WhatsApp link was opened)."""
    import uuid as _uuid

    from apps.tax import sharing
    from apps.tax.models import Invoice

    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES)
    sharing.mark_sent(get_object_or_404(Invoice, id=_uuid.UUID(str(invoice_id)), store=store))
    return HttpResponse(status=204)


@login_required(login_url="/login/")
def merchant_invoice_delete(request, invoice_id):
    """Void (or hard-delete drafts) an invoice."""
    import uuid as _uuid

    from apps.tax.models import Invoice

    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES)
    try:
        inv = get_object_or_404(Invoice, id=_uuid.UUID(str(invoice_id)), store=store)
    except (ValueError, AttributeError):
        raise Http404

    if request.method != "POST":
        raise Http404

    inv_num = inv.number
    if inv.status == Invoice.STATUS_DRAFT:   # it holds a number from the sequence: kept as void, never deleted
        from django.utils import timezone as _tz
        Invoice.objects.filter(pk=inv.pk).update(status=Invoice.STATUS_VOID, voided_at=_tz.now(),
            voided_by=request.user, void_reason=(request.POST.get("reason") or "Draft dibuang")[:300])
        messages.success(request, f"Draft invoice {inv_num} dibuang (nomornya tetap tercatat sebagai batal).")
        return redirect("merchant-sales-invoices")
    return _void_invoice_by_person(request, store, inv)


def _void_invoice_by_person(request, store, invoice):
    """Batalkan invoice (with a reason; payments cancelled first), or Batalkan & terbitkan ulang: void, then the
    duplicate form opens to issue the corrected one, which the old one will point to."""
    from apps.accounting import approvals
    from apps.tax import invoice_rules
    from apps.tax.services import InvoiceError
    reason = request.POST.get("reason", "")
    reissue = request.POST.get("reissue") == "1"
    try:
        invoice_rules.check_void(invoice, reason)
    except InvoiceError as error:
        messages.error(request, str(error))
        return redirect("merchant-invoice-detail", invoice_id=invoice.id)
    if approvals.required(store, "invoice_void", invoice.total, request.user):
        approvals.submit(store, "invoice_void", invoice.total, f"Batalkan invoice {invoice.number}",
            {"invoice_id": str(invoice.pk), "reason": reason.strip()[:300]}, request.user, subject=invoice)
        messages.info(request, "Pembatalan ini perlu persetujuan orang lain. Sudah diajukan di menu Persetujuan.")
        return redirect("merchant-invoice-detail", invoice_id=invoice.id)
    try:
        invoice_rules.void_by_person(invoice, reason=reason, actor=request.user)
    except InvoiceError as error:
        messages.error(request, str(error))
        return redirect("merchant-invoice-detail", invoice_id=invoice.id)
    if reissue:
        messages.success(request, f"Invoice {invoice.number} dibatalkan. Perbaiki isinya di bawah lalu simpan "
            "sebagai invoice baru.")
        return redirect(reverse("merchant-invoice-duplicate", args=[invoice.pk]) + f"?replaces={invoice.pk}")
    messages.success(request, f"Invoice {invoice.number} dibatalkan.")
    return redirect("merchant-invoice-detail", invoice_id=invoice.id)


@login_required(login_url="/login/")
def merchant_invoices_csv(request):
    """CSV export of the sales invoice list."""
    import csv as _csv

    from django.utils.timezone import localtime

    from apps.orders.models import Order

    store = _staff_store(request)
    _require_roles(request, store, INVOICE_READ_ROLES)

    from .invoice_filters import apply_filters, apply_tab
    qs = sites.scope(Order.objects.filter(store=store), request.user, store, "invoice__warehouse").select_related(
        "invoice", "customer", "consignment_partner").order_by("-created_at")
    qs, _active = apply_filters(qs, request.GET)
    qs = apply_tab(qs, request.GET.get("inv", ""))

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="invoice-penjualan.csv"'
    response.write("﻿")  # BOM for Excel
    writer = _csv.writer(response)
    writer.writerow(["Tanggal", "No. Pesanan", "Channel", "Pembeli", "No. HP",
                     "Subtotal", "Diskon", "Ongkir", "Total", "Status Pesanan",
                     "No. Invoice", "Status Invoice", "Dijual di", "Penjual", "Jatuh Tempo", "Dibayar", "Sisa Tagihan"])
    channel_map = dict(Order.CHANNELS)
    phone = str if can(request.user, store, "customers.contacts") else mask_phone
    qs = qs.prefetch_related("invoice__payments", "invoice__credit_notes", "invoice__exchanges_out")
    for order in qs:
        inv = getattr(order, "invoice", None)  # a missing reverse one-to-one raises an AttributeError subclass
        writer.writerow([
            localtime(order.created_at).strftime("%Y-%m-%d %H:%M"),
            order.invoice_number or str(order.id)[:8],
            channel_map.get(order.channel, order.channel),
            order.customer_name,
            phone(order.phone or ""),
            order.subtotal, order.discount, order.shipping_cost, order.total,
            order.get_status_display(),
            inv.number if inv else "",
            inv.get_status_display() if inv else "",
            order.sold_on, order.consignment_partner.name if order.consignment_partner else
                "Mitra" if order.through_mitra else "Toko sendiri",
            inv.due_date.isoformat() if inv and inv.due_date else "",
            inv.amount_paid if inv else "",
            inv.amount_due if inv and inv.status not in ("void", "draft") else "",
        ])
    return response


MONTHS_ID = ("Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli", "Agustus",
    "September", "Oktober", "November", "Desember")


@login_required(login_url="/login/")
def merchant_sales_report(request):
    """Monthly sales report — revenue by channel and invoice status per month."""
    from collections import defaultdict
    from decimal import Decimal

    from django.db.models import Count, Sum
    from django.db.models.functions import TruncMonth

    from apps.orders.models import Order
    from apps.tax.models import Invoice

    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES | roles("reports.view"))

    year_filter = request.GET.get("year", "")
    try:
        year = int(year_filter)
        if not 2000 <= year <= 2100:
            raise ValueError
    except (ValueError, TypeError):
        from django.utils import timezone
        year = timezone.localdate().year

    REVENUE_STATUSES = {"paid", "confirmed", "allocated", "picking", "packed",
                        "shipped", "delivered", "completed",
                        "refund_requested", "partially_refunded", "refunded"}

    base_qs = Order.objects.filter(store=store, status__in=REVENUE_STATUSES,
                                   created_at__year=year)

    monthly_rows = list(base_qs
        .annotate(month=TruncMonth("created_at"))
        .values("month", "channel")
        .annotate(revenue=Sum("total"), orders=Count("id"))
        .order_by("month", "channel"))

    months = list(range(1, 13))
    channels_used = sorted({r["channel"] for r in monthly_rows})
    channel_label = dict(Order.CHANNELS)
    channel_headers = [(ch, channel_label.get(ch, ch)) for ch in channels_used]

    # matrix[month_int][channel] = revenue
    matrix = defaultdict(lambda: defaultdict(Decimal))
    month_totals = defaultdict(Decimal)
    for row in monthly_rows:
        m = row["month"].month
        matrix[m][row["channel"]] = row["revenue"] or Decimal(0)
        month_totals[m] += row["revenue"] or Decimal(0)

    # Invoice status per month
    inv_rows = list(Invoice.objects.filter(store=store, issued_on__year=year)
        .values("issued_on__month", "status")
        .annotate(count=Count("id"), total=Sum("total"))
        .order_by("issued_on__month"))
    inv_by_month = defaultdict(dict)
    for r in inv_rows:
        inv_by_month[r["issued_on__month"]][r["status"]] = r["count"]

    year_total = sum(month_totals.values(), Decimal(0))

    # Pre-compute table rows — no custom template filters needed
    table_rows = []
    for m in months:
        channel_vals = [(ch, channel_label.get(ch, ch), matrix[m].get(ch, Decimal(0)))
                        for ch in channels_used]
        inv_s = inv_by_month.get(m, {})
        inv_total = sum(inv_s.values())
        table_rows.append({
            "month": m,
            "name": MONTHS_ID[m - 1],
            "abbr": MONTHS_ID[m - 1][:3],
            "channels": channel_vals,
            "total": month_totals.get(m, Decimal(0)),
            "inv_paid": inv_s.get("paid", 0),
            "inv_issued": inv_s.get("issued", 0),
            "inv_partial": inv_s.get("partial", 0),
            "inv_overdue": inv_s.get("overdue", 0),
            "inv_total": inv_total,
            "has_data": bool(month_totals.get(m) or inv_total),
        })

    first_order = Order.objects.filter(store=store).order_by("created_at").first()
    first_year = local_day(first_order.created_at).year if first_order else year
    available_years = list(range(first_year, year + 1))

    return render(request, "merchant/sales_report.html", _merchant_context(request, store,
        year=year, available_years=available_years,
        channels_used=channels_used, channel_label=channel_label, channel_headers=channel_headers,
        table_rows=table_rows, year_total=year_total,
    ))


@login_required(login_url="/login/")
def merchant_channel_stock(request):
    """Stock tracker — units sold per product broken down by channel."""
    from decimal import Decimal

    from django.db.models import Count, Sum

    from apps.catalog.models import Product
    from apps.orders.models import Order, OrderItem
    from apps.shops.dates import parse_date as _pd

    store = _staff_store(request)
    _require_roles(request, store, CHANNEL_ROLES | {"viewer"})

    REVENUE_STATUSES = {"paid", "confirmed", "allocated", "picking", "packed",
                        "shipped", "delivered", "completed",
                        "refund_requested", "partially_refunded", "refunded"}

    # --- Date range filter ---
    date_from_raw = request.GET.get("date_from", "")
    date_to_raw = request.GET.get("date_to", "")

    from django.utils import timezone
    today = timezone.localdate()
    try:
        date_from = (_pd(date_from_raw) if date_from_raw else None) or today.replace(day=1)
    except (ValueError, AttributeError):
        date_from = today.replace(day=1)
    try:
        date_to = (_pd(date_to_raw) if date_to_raw else None) or today
    except (ValueError, AttributeError):
        date_to = today

    # Channels present in orders for this store
    channel_label = dict(Order.CHANNELS)
    used_channels = list(
        Order.objects.filter(store=store, status__in=REVENUE_STATUSES)
        .values_list("channel", flat=True).distinct().order_by("channel")
    )

    # Units sold per product per channel in the period
    sales_qs = (
        OrderItem.objects.filter(
            order__store=store,
            order__status__in=REVENUE_STATUSES,
            order__created_at__date__gte=date_from,
            order__created_at__date__lte=date_to,
        )
        .values("sku", "name", "order__channel")
        .annotate(units=Sum("quantity"), revenue=Sum("line_total"))
        .order_by("sku", "order__channel")
    )

    # Pivot into {sku: {channel: {units, revenue}}}
    from collections import defaultdict
    pivot = defaultdict(lambda: {"name": "", "total_units": 0, "total_revenue": Decimal(0),
                                  "channels": defaultdict(lambda: {"units": 0, "revenue": Decimal(0)})})
    for row in sales_qs:
        sku = row["sku"] or row["name"]
        pivot[sku]["name"] = row["name"]
        pivot[sku]["channels"][row["order__channel"]]["units"] += row["units"] or 0
        pivot[sku]["channels"][row["order__channel"]]["revenue"] += row["revenue"] or Decimal(0)
        pivot[sku]["total_units"] += row["units"] or 0
        pivot[sku]["total_revenue"] += row["revenue"] or Decimal(0)

    # Attach current available stock from catalog
    products_by_sku = {
        p.sku: p for p in Product.objects.filter(store=store, is_active=True)
    }

    # Build rows sorted by total units desc
    rows = []
    for sku, data in sorted(pivot.items(), key=lambda x: -x[1]["total_units"]):
        product = products_by_sku.get(sku)
        channel_vals = [(ch, data["channels"][ch]["units"], data["channels"][ch]["revenue"])
                        for ch in used_channels]
        rows.append({
            "sku": sku,
            "name": data["name"],
            "total_units": data["total_units"],
            "total_revenue": data["total_revenue"],
            "available_stock": product.available_stock if product else None,
            "channels": channel_vals,
        })

    # Aggregate channel totals directly from DB
    ch_summary = (
        OrderItem.objects.filter(
            order__store=store,
            order__status__in=REVENUE_STATUSES,
            order__created_at__date__gte=date_from,
            order__created_at__date__lte=date_to,
        )
        .values("order__channel")
        .annotate(units=Sum("quantity"), revenue=Sum("line_total"), orders=Count("order", distinct=True))
        .order_by("-revenue")
    )
    ch_summary_rows = [
        {"channel": r["order__channel"],
         "label": channel_label.get(r["order__channel"], r["order__channel"]),
         "units": r["units"] or 0,
         "revenue": r["revenue"] or Decimal(0),
         "orders": r["orders"] or 0}
        for r in ch_summary
    ]
    total_units = sum(r["units"] for r in ch_summary_rows)

    channel_headers = [(ch, channel_label.get(ch, ch)) for ch in used_channels]

    return render(request, "merchant/channel_stock.html", _merchant_context(request, store,
        rows=rows, used_channels=used_channels, channel_label=channel_label,
        channel_headers=channel_headers,
        ch_summary_rows=ch_summary_rows, total_units=total_units,
        date_from=date_from, date_to=date_to,
    ))


# ── Invoice PDF export ────────────────────────────────────────────────────────

def _resolve_invoice_qs(request, store):
    """Return Invoice queryset from ?ids=... or current filter params (channel/month/status/date/q)."""
    from apps.tax.models import Invoice
    ids_param = request.GET.get("ids", "").strip()
    qs = sites.scope(Invoice.objects.filter(store=store), request.user, store).select_related(
        "store", "order"
    ).prefetch_related("items")
    if ids_param:
        import uuid as _uuid
        ids = []
        for raw in ids_param.split(","):
            raw = raw.strip()
            if raw:
                try:
                    ids.append(_uuid.UUID(raw))
                except ValueError:
                    pass
        qs = qs.filter(id__in=ids)
    else:
        # The same filter as the list page, so what you see is what you export.
        from apps.orders.models import Order

        from .invoice_filters import apply_filters, apply_tab
        orders, _active = apply_filters(Order.objects.filter(store=store), request.GET)
        orders = apply_tab(orders, request.GET.get("inv", ""))
        qs = qs.filter(order__in=orders)
    return qs.order_by("-issued_on", "-number")


@login_required(login_url="/login/")
def merchant_invoice_pdf(request, invoice_id):
    """Single-invoice PDF download."""
    import uuid as _uuid

    from apps.tax.models import Invoice
    from apps.tax.paper import invoice_pdf

    store = _staff_store(request)
    _require_roles(request, store, INVOICE_READ_ROLES)
    invoice = get_object_or_404(Invoice, id=_uuid.UUID(str(invoice_id)), store=store)
    invoice.items_list = list(invoice.items.all())

    pdf_bytes = invoice_pdf(invoice, base_url=request.build_absolute_uri("/"), request=request)

    fname = f"invoice-{invoice.number}.pdf"
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{fname}"'
    return response


@login_required(login_url="/login/")
def merchant_invoices_pdf(request):
    """Bulk PDF export — all selected invoices merged into one file, one invoice per page."""
    import io

    from pypdf import PdfReader, PdfWriter

    from apps.tax.paper import invoice_pdf

    store = _staff_store(request)
    _require_roles(request, store, INVOICE_READ_ROLES)

    invoices = list(_resolve_invoice_qs(request, store))
    if not invoices:
        from django.contrib import messages as _msg
        _msg.warning(request, "Tidak ada invoice yang dipilih.")
        return redirect("merchant-sales-invoices")

    # Render each invoice separately so page numbers reset cleanly, then merge
    writer = PdfWriter()
    for inv in invoices:
        pdf_bytes = invoice_pdf(inv, base_url=request.build_absolute_uri("/"), request=request)
        reader = PdfReader(io.BytesIO(pdf_bytes))
        for page in reader.pages:
            writer.add_page(page)

    buf = io.BytesIO()
    writer.write(buf)
    buf.seek(0)

    import datetime
    today = datetime.date.today().strftime("%Y%m%d")
    fname = f"invoices-{store.slug}-{today}-{len(invoices)}pcs.pdf"
    response = HttpResponse(buf.read(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{fname}"'
    return response


@login_required(login_url="/login/")
def merchant_invoices_combined(request):
    """Invoice gabungan: the selected invoices as one bill (product summary, each invoice with its
    subtotal, one grand total). An extra document; the separate invoices are unchanged. ``?view=1``
    shows it in the browser instead of downloading the PDF."""
    from django.template.loader import render_to_string
    from django.utils import timezone
    from weasyprint import HTML

    from apps.accounting.models import BankAccount
    from apps.tax.combined import CombinedInvoiceError, combine

    store = _staff_store(request)
    _require_roles(request, store, INVOICE_READ_ROLES)
    if not request.GET.get("ids", "").strip():
        messages.warning(request, "Pilih invoice yang ingin digabung.")
        return redirect("merchant-sales-invoices")
    invoices = _resolve_invoice_qs(request, store).select_related("order").prefetch_related(
        "items", "payments", "credit_notes")
    try:
        bill = combine(store, invoices)
    except CombinedInvoiceError as error:
        messages.error(request, str(error))
        return redirect("merchant-sales-invoices")
    banks = BankAccount.objects.filter(store=store, is_active=True).exclude(account_number="").order_by("created_at")
    context = {"bill": bill, "store": store, "banks": banks, "today": timezone.localdate()}
    html_str = render_to_string("merchant/invoice_combined.html", context, request=request)
    if request.GET.get("view"):
        return HttpResponse(html_str)
    pdf_bytes = HTML(string=html_str, base_url=request.build_absolute_uri("/")).write_pdf()
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="invoice-gabungan-{bill.number}.pdf"'
    return response


# ── Invoice XLSX export ───────────────────────────────────────────────────────

@login_required(login_url="/login/")
def merchant_invoices_xlsx(request):
    """Bulk XLSX export — summary sheet + line-items sheet."""
    import datetime
    import io

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    store = _staff_store(request)
    _require_roles(request, store, INVOICE_READ_ROLES)

    invoices = list(_resolve_invoice_qs(request, store))
    if not invoices:
        from django.contrib import messages as _msg
        _msg.warning(request, "Tidak ada invoice yang dipilih.")
        return redirect("merchant-sales-invoices")

    wb = Workbook()

    # ── Styles ──────────────────────────────────────────────────────────────
    hdr_font   = Font(bold=True, color="FFFFFF", size=10)
    hdr_fill   = PatternFill("solid", fgColor="111827")
    sub_fill   = PatternFill("solid", fgColor="F3F4F6")
    money_fmt  = '#,##0'
    date_fmt   = 'DD-MMM-YYYY'
    thin_side  = Side(border_style="thin", color="E5E7EB")
    thin_border = Border(bottom=thin_side)

    def _header_row(ws, cols):
        ws.append([c[0] for c in cols])
        row = ws.max_row
        for ci, (_, width) in enumerate(cols, 1):
            cell = ws.cell(row, ci)
            cell.font = hdr_font
            cell.fill = hdr_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")
            ws.column_dimensions[get_column_letter(ci)].width = width
        ws.row_dimensions[row].height = 20

    def _style_data_rows(ws, start, end, money_cols=()):
        for r in range(start, end + 1):
            for c in range(1, ws.max_column + 1):
                cell = ws.cell(r, c)
                cell.border = thin_border
                cell.alignment = Alignment(vertical="center")
                if c in money_cols:
                    cell.number_format = money_fmt
                    cell.alignment = Alignment(horizontal="right", vertical="center")
            ws.row_dimensions[r].height = 16

    # ── Sheet 1: Summary ─────────────────────────────────────────────────────
    ws1 = wb.active
    ws1.title = "Ringkasan Invoice"
    ws1.freeze_panes = "A2"

    summary_cols = [
        ("Tanggal", 14), ("No. Invoice", 22), ("Status", 14),
        ("Pembeli", 28), ("No. HP", 16), ("Channel", 14),
        ("No. Order", 22), ("Ref. Eksternal", 22),
        ("Subtotal (Rp)", 16), ("Diskon (Rp)", 14), ("Ongkir (Rp)", 14),
        ("PPN (Rp)", 12), ("Total (Rp)", 16),
        ("Sudah Dibayar (Rp)", 18), ("Sisa Tagihan (Rp)", 18),
    ]
    _header_row(ws1, summary_cols)

    phone = str if can(request.user, store, "customers.contacts") else mask_phone
    for inv in invoices:
        paid = inv.amount_paid
        ws1.append([
            inv.issued_on,
            inv.number,
            inv.get_status_display(),
            inv.buyer_name,
            phone(inv.order.phone or ""),
            inv.order.get_channel_display(),
            inv.order.invoice_number or "",
            inv.order.external_order_id or "",
            float(inv.subtotal),
            float(inv.discount),
            float(inv.shipping),
            float(inv.tax),
            float(inv.total),
            float(paid),
            float(inv.amount_due),
        ])
        r = ws1.max_row
        ws1.cell(r, 1).number_format = date_fmt
        ws1.row_dimensions[r].height = 16

    money_cols_s1 = (9, 10, 11, 12, 13, 14, 15)
    _style_data_rows(ws1, 2, ws1.max_row, money_cols_s1)

    # Totals row
    n = ws1.max_row
    ws1.append([
        None, None, None, f"TOTAL ({len(invoices)} invoice)", None, None, None, None,
        f"=SUM(I2:I{n})", f"=SUM(J2:J{n})", f"=SUM(K2:K{n})",
        f"=SUM(L2:L{n})", f"=SUM(M2:M{n})", f"=SUM(N2:N{n})", f"=SUM(O2:O{n})",
    ])
    total_row = ws1.max_row
    for ci in range(1, 16):
        cell = ws1.cell(total_row, ci)
        cell.font = Font(bold=True, size=10)
        cell.fill = sub_fill
        if ci in money_cols_s1:
            cell.number_format = money_fmt
            cell.alignment = Alignment(horizontal="right", vertical="center")
    ws1.row_dimensions[total_row].height = 18

    # ── Sheet 2: Line Items ──────────────────────────────────────────────────
    ws2 = wb.create_sheet("Rincian Item")
    ws2.freeze_panes = "A2"

    item_cols = [
        ("Tanggal", 14), ("No. Invoice", 22), ("Pembeli", 26),
        ("SKU", 16), ("Deskripsi", 36), ("Dimensi", 20),
        ("Qty", 8), ("Harga Satuan (Rp)", 18), ("Diskon Item (Rp)", 16), ("Subtotal Item (Rp)", 18),
    ]
    _header_row(ws2, item_cols)

    for inv in invoices:
        for item in inv.items.all():
            ws2.append([
                inv.issued_on,
                inv.number,
                inv.buyer_name,
                item.sku or "",
                item.description,
                item.dimension or "",
                float(item.quantity),
                float(item.unit_price),
                float(item.discount),
                float(item.line_total),
            ])
            r = ws2.max_row
            ws2.cell(r, 1).number_format = date_fmt
            ws2.row_dimensions[r].height = 16

    money_cols_s2 = (8, 9, 10)
    _style_data_rows(ws2, 2, ws2.max_row, money_cols_s2)
    ws2.cell(ws2.max_row + 0, 7)  # ensure column G width set

    # ── Output ───────────────────────────────────────────────────────────────
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    today_str = datetime.date.today().strftime("%Y%m%d")
    fname = f"invoices-{store.slug}-{today_str}.xlsx"
    response = HttpResponse(
        buf.read(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = f'attachment; filename="{fname}"'
    return response
