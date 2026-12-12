"""Marketplace › Sinkron produk: the catalog's SKUs on each marketplace shop and their stock (``product_sync.py``)."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import reverse

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.audit import log as audit_log
from apps.shops.permissions import can, roles

from . import product_sync
from .connectors import for_channel
from .models import SalesChannel
from .recon import MARKETPLACES
from .services import ChannelNotReady, ProviderError

VIEW_ROLES = roles("channels.manage") | roles("channels.mapping") | {"viewer"}
EDIT_ROLES = roles("channels.manage")
PER_PAGE = 100


@login_required(login_url="/login/")
def merchant_product_sync(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    shops = list(SalesChannel.objects.filter(store=store, platform__in=MARKETPLACES).order_by("-is_active",
        "platform", "name"))
    picked = request.POST.get("toko") or request.GET.get("toko", "")
    channel = next((c for c in shops if str(c.pk) == picked), shops[0] if shops else None)
    if channel is None:
        return render(request, "merchant/product_sync.html", _merchant_context(request, store, shops=[],
            channel=None))
    back = reverse("merchant-product-sync") + f"?toko={channel.pk}"
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        action = request.POST.get("action")
        if action == "refresh":
            done = product_sync.refresh(channel)
            audit_log(store, request.user, "channel.listings_refreshed", channel, **done)
            messages.success(request, f"{done['added']} SKU baru ditambahkan, {done['renamed']} SKU yang diganti "
                "di katalog diikuti.")
        elif action == "push":
            try:
                pushed, failed = product_sync.push_now(channel)
            except (ValueError, ChannelNotReady, ProviderError) as error:
                messages.error(request, str(error))
            else:
                audit_log(store, request.user, "channel.stock_pushed", channel, pushed=pushed, failed=failed)
                messages.success(request, f"Stok {pushed} SKU dikirim ke {channel.name}."
                    + (f" {failed} SKU gagal, lihat alasannya di tabel." if failed else ""))
        return redirect(back)
    if request.GET.get("format") == "csv":
        audit_log(store, request.user, "channel.stock_file", channel)
        return product_sync.stock_csv(channel)
    found = product_sync.rows(channel)
    status, q = request.GET.get("status", ""), request.GET.get("q", "").strip().lower()
    shown = [r for r in found if (not status or r["status"] == status)
        and (not q or q in r["listing"].sku.lower() or q in r["name"].lower())]
    try:
        page = max(int(request.GET.get("hal", "1")), 1)
    except ValueError:
        page = 1
    pages = max((len(shown) + PER_PAGE - 1) // PER_PAGE, 1)
    page = min(page, pages)
    connector = for_channel(channel)
    return render(request, "merchant/product_sync.html", _merchant_context(request, store, shops=shops,
        channel=channel, rows=shown[(page - 1) * PER_PAGE:page * PER_PAGE], found=len(shown), page=page,
        pages=pages, status=status, q=request.GET.get("q", ""), statuses=product_sync.STATUSES,
        summary=product_sync.summary(channel, found), unmapped=product_sync.unmapped(channel),
        connector=connector, can_edit=can(request.user, store, "channels.manage"),
        can_map=can(request.user, store, "channels.mapping")))
