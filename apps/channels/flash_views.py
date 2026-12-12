"""Marketplace › Flash sale & kampanye: the list, and one campaign's check, items and results (``flash_sales.py``)."""
from datetime import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.audit import log as audit_log
from apps.shops.audit import trail
from apps.shops.permissions import can, roles

from . import flash_sales, margin_guard
from .models import MarketplaceFlashSale, SalesChannel

VIEW_ROLES = roles("channels.income") | roles("books.view")
EDIT_ROLES = roles("channels.income")
TABS = (("", "Semua"), ("upcoming", "Akan datang"), ("running", "Berjalan"), ("ended", "Selesai"),
    ("cancelled", "Dibatalkan"))


def _moment(text):
    """``2026-12-12T00:00`` from a datetime-local box, as local time."""
    text = (text or "").strip()
    for pattern in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return timezone.make_aware(datetime.strptime(text, pattern))
        except ValueError:
            continue
    return None


def _shops(store):
    return list(SalesChannel.objects.filter(store=store, is_active=True, platform__in=margin_guard.PLATFORMS))


def _save_from_post(request, store, sale=None):
    return flash_sales.save(store, channel_id=request.POST.get("channel", ""), name=request.POST.get("name", ""),
        starts_at=_moment(request.POST.get("starts_at")), ends_at=_moment(request.POST.get("ends_at")),
        extra_fee_pct=request.POST.get("extra_fee_pct", ""), guard=bool(request.POST.get("guard")),
        note=request.POST.get("note", ""), actor=request.user, sale=sale)


def _items_from_file(request):
    """The uploaded campaign file as the paste box's lines, for the person to check before saving."""
    from .parsers.campaign import parse_campaign_items
    from .parsing import ChannelImportError
    upload = request.FILES.get("file")
    if upload is None:
        raise flash_sales.FlashSaleError("Pilih file kampanye (.xlsx atau .csv) dulu.")
    if upload.size > 5 * 1024 * 1024:
        raise flash_sales.FlashSaleError("File kampanye paling besar 5 MB.")
    try:
        lines, skipped = parse_campaign_items(upload)
    except ChannelImportError as error:
        raise flash_sales.FlashSaleError(str(error)) from None
    note = f"{len(lines)} barang dibaca dari {upload.name}" + (f" ({skipped} baris tanpa SKU atau harga dilewati)"
        if skipped else "") + ". Periksa di kotak Barang kampanye, lengkapi kuota yang kosong, lalu Simpan & periksa."
    return "\n".join(lines), note


@login_required(login_url="/login/")
def merchant_flash_sales(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        try:
            sale = _save_from_post(request, store)
            count = flash_sales.set_items(sale, request.POST.get("items", "")) if request.POST.get("items", "").strip() else 0
        except flash_sales.FlashSaleError as error:
            messages.error(request, str(error))
            return redirect("merchant-flash-sales")
        audit_log(store, request.user, "flash_sale.created", sale, name=sale.name, shop=str(sale.channel), items=count)
        messages.success(request, f"Kampanye \"{sale.name}\" dibuat." + (" Tempel barangnya di bawah." if not count else ""))
        return redirect("merchant-flash-sale", sale.pk)
    now = timezone.now()
    tab = request.GET.get("tab", "")
    sales = list(MarketplaceFlashSale.objects.filter(store=store).select_related("channel").prefetch_related("items"))
    for sale in sales:
        sale.state = flash_sales.status(sale, now)
        sale.state_label = flash_sales.STATUS_LABELS[sale.state]
        sale.units = sum(item.quota for item in sale.items.all())
    counts = {key: sum(1 for s in sales if s.state == key) for key, _ in TABS if key}
    shown = [s for s in sales if not tab or s.state == tab]
    return render(request, "merchant/flash_sales.html", _merchant_context(request, store, sales=shown, tab=tab,
        tabs=TABS, counts=counts, shops=_shops(store), can_edit=can(request.user, store, "channels.income"),
        total=len(sales)))


@login_required(login_url="/login/")
def merchant_flash_sale(request, sale_id):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    sale = MarketplaceFlashSale.objects.filter(store=store, pk=sale_id).select_related("channel", "store").first()
    if sale is None:
        raise Http404
    back = reverse("merchant-flash-sale", args=[sale.pk])
    posted_items = None
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        action = request.POST.get("action")
        try:
            if action == "items":
                count = flash_sales.set_items(sale, request.POST.get("items", ""))
                audit_log(store, request.user, "flash_sale.items_set", sale, items=count)
                messages.success(request, f"{count} barang kampanye disimpan dan diperiksa.")
                return redirect(back + "#periksa")
            if action == "upload":
                posted_items, note = _items_from_file(request)
                messages.success(request, note)
            elif action == "cancel":
                flash_sales.cancel(sale)
                audit_log(store, request.user, "flash_sale.cancelled", sale, name=sale.name)
                messages.success(request, "Kampanye dibatalkan. Kuotanya tidak lagi ditahan dari toko lain.")
                return redirect(back)
            else:
                _save_from_post(request, store, sale)
                audit_log(store, request.user, "flash_sale.changed", sale, name=sale.name)
                messages.success(request, "Kampanye disimpan.")
                return redirect(back)
        except flash_sales.FlashSaleError as error:
            messages.error(request, str(error))
            if action == "items":
                posted_items = request.POST.get("items", "")
            elif action != "upload":
                return redirect(back)
    state = flash_sales.status(sale)
    checked = flash_sales.check(sale)
    result = flash_sales.results(sale) if state != "upcoming" else None
    return render(request, "merchant/flash_sale.html", _merchant_context(request, store, sale=sale, state=state,
        state_label=flash_sales.STATUS_LABELS[state], check=checked, result=result,
        items_text=posted_items if posted_items is not None else flash_sales.items_text(sale),
        shops=_shops(store), can_edit=can(request.user, store, "channels.income") and state != "cancelled",
        platform_label=margin_guard.LABELS.get(sale.channel.platform, sale.channel.platform),
        profit_url=reverse("merchant-order-profit") + f"?start={timezone.localtime(sale.starts_at):%Y-%m-%d}"
            f"&end={timezone.localtime(sale.ends_at):%Y-%m-%d}&channel={sale.channel.platform}",
        audit=trail(store, sale)))
