"""Sinkron produk: the catalog's SKUs on one marketplace shop (2026-12-12, user: "and also sync products").

Every active SKU of the catalog is a ``ChannelListing`` of the shop (a product without sizes, or each size). This
module keeps that list current (``refresh``: new SKUs added, a SKU renamed in the catalog followed), shows per SKU
whether it is matched to the marketplace's item, what stock the shop should show now (free stock less units held
for another shop's running flash sale) against what it was last told, and any refusal; and gets the stock across:
pushed through the API for a connected shop (``push_now``), or as a file to upload in Seller Center for one that
imports files (``stock_csv``). Marketplace SKUs seen in orders that match nothing wait in Pemetaan SKU.

Statuses: ``gagal`` (the marketplace refused the last push), ``belum_cocok`` (connected, but the SKU was not found
on the marketplace: "Ambil produk"), ``menunggu`` (stock changed since the last push), ``sinkron``, ``file`` (a
shop without API: the file carries the stock), ``nonaktif`` (switched off in the catalog: sent as 0)."""
import csv

from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone

from .connectors import for_channel
from .models import UnmappedSku

STATUSES = {"gagal": "Gagal dikirim", "belum_cocok": "Belum ditemukan di marketplace", "menunggu": "Stok berubah",
    "sinkron": "Sinkron", "file": "Lewat file", "nonaktif": "Nonaktif di katalog"}
ORDER = list(STATUSES)


def is_api(channel):
    connector = for_channel(channel)
    return channel.connection == "api" and bool(connector and connector.ready)


def _active(listing):
    item = listing.variant if listing.variant_id else listing.product
    return bool(listing.product.is_active and item.is_active)


def refresh(channel):
    """Add every active SKU not listed yet, and follow a SKU renamed in the catalog (the marketplace ids stay: the
    listing is the same item). Returns ``{"added", "renamed"}``."""
    from .services import match_listings
    renamed = 0
    with transaction.atomic():
        listings = list(channel.listings.select_related("product", "variant"))
        taken = {listing.sku for listing in listings}
        for listing in listings:
            current = (listing.variant.sku if listing.variant_id else listing.product.sku) or ""
            if current and current != listing.sku and current not in taken:
                taken.discard(listing.sku)
                taken.add(current)
                listing.sku = current
                listing.save(update_fields=["sku"])
                renamed += 1
        added = match_listings(channel)
    return {"added": added, "renamed": renamed}


def rows(channel):
    """One row per listing with the stock to show now, worst status first."""
    from .flash_sales import held_for_campaigns, pushed_stock
    api = is_api(channel)
    held = held_for_campaigns(channel)
    out = []
    for listing in channel.listings.select_related("product", "variant", "product__category"):
        active = _active(listing)
        stock = pushed_stock(listing, held) if active else 0
        if not active:
            status = "nonaktif"
        elif not api:
            status = "file"
        elif listing.sync_error:
            status = "gagal"
        elif not listing.external_item_id:
            status = "belum_cocok"
        elif stock != listing.last_pushed_stock:
            status = "menunggu"
        else:
            status = "sinkron"
        name = listing.product.name + (f" · {listing.variant.name}" if listing.variant_id else "")
        out.append({"listing": listing, "name": name, "stock": stock, "status": status, "label": STATUSES[status],
            "held": held.get((listing.product_id, listing.variant_id), 0),
            "price": listing.variant.effective_price if listing.variant_id else listing.product.price})
    out.sort(key=lambda row: (ORDER.index(row["status"]), row["listing"].sku))
    return out


def not_listed(channel):
    """How many active catalog SKUs this shop's list does not carry yet (what "Perbarui daftar SKU" would add)."""
    from apps.catalog.models import Product, ProductVariant
    listed = set(channel.listings.values_list("sku", flat=True))
    skus = set(ProductVariant.objects.filter(product__store=channel.store, is_active=True,
        product__is_active=True).exclude(sku="").values_list("sku", flat=True))
    skus |= set(Product.objects.filter(store=channel.store, is_active=True).exclude(sku="")
        .exclude(variants__is_active=True).values_list("sku", flat=True))
    return len(skus - listed)


def summary(channel, found=None):
    found = rows(channel) if found is None else found
    counts = {key: sum(1 for row in found if row["status"] == key) for key in STATUSES}
    return {"counts": counts, "total": len(found), "api": is_api(channel), "not_listed": not_listed(channel),
        "unmapped": UnmappedSku.objects.filter(channel=channel, resolved=False).count(),
        "last_push": channel.listings.exclude(last_pushed_at=None).order_by("-last_pushed_at")
            .values_list("last_pushed_at", flat=True).first()}


def unmapped(channel, limit=50):
    return list(UnmappedSku.objects.filter(channel=channel, resolved=False).order_by("-times_seen")[:limit])


def push_now(channel):
    """Push this shop's changed stock at once (connected shops only). Returns ``(pushed, failed)``."""
    from .services import push_listings
    if not is_api(channel):
        raise ValueError("Toko ini belum terhubung lewat API. Unduh file stok lalu unggah di Seller Center.")
    listings = list(channel.listings.select_related("channel", "product", "variant"))
    pushed = push_listings(listings)
    failed = channel.listings.exclude(sync_error="").count()
    return pushed, failed


def stock_csv(channel):
    """SKU, name, price and the stock the shop should show now, for Seller Center's mass update (copy the Stok
    column into the marketplace's sheet by SKU). A switched-off item goes out as 0."""
    found = rows(channel)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (f'attachment; filename="stok-{channel.platform}-'
        f'{timezone.localdate():%Y%m%d}.csv"')
    response.write("﻿")
    w = csv.writer(response, delimiter=";")
    w.writerow(["SKU", "Nama", "Harga", "Stok", "Ditahan untuk flash sale toko lain", "Status"])
    for row in sorted(found, key=lambda r: r["listing"].sku):
        w.writerow([row["listing"].sku, row["name"], f"{row['price']:.0f}" if row["price"] is not None else "",
            row["stock"], row["held"] or "", row["label"]])
    return response
