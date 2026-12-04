"""Impor produk dari Shopee / TikTok Shop. Logic in catalog/marketplace_products.py."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import permissions

from . import marketplace_products as service

EDIT_ROLES = permissions.roles("catalog.edit")
MAX_BYTES = 10 * 1024 * 1024


def _read(upload):
    from apps.channels.parsers._sheet import rows_of
    from apps.channels.services import ChannelImportError
    if upload is None:
        raise service.ImportError_("Pilih file produk dari Shopee atau TikTok Shop.")
    if upload.size > MAX_BYTES:
        raise service.ImportError_("Ukuran file maksimal 10 MB.")
    if not upload.name.lower().endswith((".xlsx", ".csv")):
        raise service.ImportError_("Gunakan file .xlsx atau .csv dari Seller Center.")
    try:
        return service.read(rows_of(upload))
    except ChannelImportError as error:
        raise service.ImportError_(str(error)) from error


@login_required(login_url="/login/")
def merchant_marketplace_product_import(request):
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    if request.method == "POST":
        preview = request.POST.get("action") == "preview"
        try:
            products, skipped = _read(request.FILES.get("file"))
            plans = service.plan(store, products)
            if preview:
                return render(request, "merchant/_marketplace_product_preview.html", {"plans": plans[:300],
                    "more": max(0, len(plans) - 300), "summary": service.summary(plans), "skipped": skipped})
            counts = service.apply(store, plans, actor=request.user)
        except (service.ImportError_, UnicodeDecodeError, ValueError) as error:
            if preview:
                return render(request, "merchant/_marketplace_product_preview.html", {"error": str(error)})
            messages.error(request, str(error))
        else:
            messages.success(request, f"Impor selesai: {counts['created']} produk dibuat, {counts['updated']} "
                f"diperbarui, {counts['sizes']} ukuran baru.")
            return redirect("merchant-entity-list", section="products")
    return render(request, "merchant/marketplace_product_import.html", _merchant_context(request, store))
