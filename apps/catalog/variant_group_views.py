"""Varian with sizes on the product page: add, change and remove a varian. Logic in catalog/variant_groups.py."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse

from apps.orders.views import _require_roles, _staff_store
from apps.shops import permissions
from apps.shops.audit import log as audit_log

from . import variant_groups as service
from .models import Product, VariantGroup

EDIT_ROLES = permissions.roles("catalog.edit")


def _back(product):
    return redirect(reverse("merchant-entity-edit", args=["products", product.pk]) + "#variants")


def _fields(post):
    """Attributes from the dialog's name/value rows (``attr_key`` / ``attr_val``), or the older text box."""
    if "attr_key" not in post and "fields" in post:
        return service.parse_fields(post.get("fields", ""))
    found = {}
    for key, value in zip(post.getlist("attr_key"), post.getlist("attr_val"), strict=False):
        key, value = key.strip()[:40], value.strip()[:80]
        if not key:
            continue
        if key in {service.SIZE_KEY, service.GROUP_KEY}:
            raise service.VariantGroupError(f"“{key}” sudah diisi otomatis; pakai nama atribut lain.")
        found[key] = value
    return found


def _price(text):
    digits = "".join(ch for ch in (text or "") if ch.isdigit())
    return int(digits) if digits else None


def typed_sizes(post, size_field="new_size", sku_field="new_size_sku", text_field="sizes"):
    """The new sizes and the SKU typed for each: ``(sizes, {size: SKU})``. The page lists one row per size
    (``new_size`` / ``new_size_sku``); a post with only the sizes box (no script) has no SKUs, so every size is
    refused until its SKU is typed."""
    names = post.getlist(size_field)
    if names:
        sizes, skus = [], {}
        for raw, sku in zip(names, post.getlist(sku_field) + [""] * len(names), strict=False):
            size = " ".join(raw.split()).upper()[:20]
            if size and size not in skus:
                sizes.append(size)
                skus[size] = sku
        return sizes, skus
    sizes = service.parse_sizes(post.get(text_field, ""))
    return sizes, {}


@login_required(login_url="/login/")
def merchant_sku_check(request):
    """Live check while a SKU is typed: ``{"free": bool, "message": text}``. Writes nothing."""
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    sku = service.clean_sku(request.GET.get("sku", ""))
    variant = request.GET.get("variant", "")
    owner = service.sku_owner(store.pk, sku, variant_id=int(variant) if variant.isdigit() else None)
    from .models import ProductVariant
    holder = ProductVariant.objects.filter(product__store=store, sku__iexact=sku).values_list("pk", flat=True).first()
    return JsonResponse({"sku": sku, "free": not owner, "variant": holder,
        "message": f"Sudah dipakai {owner}. Pakai SKU lain." if owner else ""})


@login_required(login_url="/login/")
def merchant_variant_group(request, product_id):
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    product = get_object_or_404(Product, pk=product_id, store=store)
    action, post = request.POST.get("action", ""), request.POST
    try:
        if action == "add":
            service.require_sku(post.get("sku", ""))
            sizes, skus = typed_sizes(post)
            group = service.create_group(product, name=post.get("name", ""),
                sizes=sizes, size_skus=skus, photo=request.FILES.get("photo"),
                fields=_fields(post), price=_price(post.get("price")),
                sku=post.get("sku", ""), notes=post.get("notes", ""))
            audit_log(store, request.user, "product.variant_group_added", product, varian=group.name,
                sizes=group.sizes.count())
            messages.success(request, f"Varian {group.name} dengan {group.sizes.count()} ukuran ditambahkan. Stok "
                "awalnya 0: isi lewat Kelola stok atau penerimaan barang.")
        elif action in {"edit", "delete"}:
            group = get_object_or_404(VariantGroup, pk=post.get("group") or 0, product=product)
            if action == "edit":
                service.require_sku(post.get("sku", ""))
                before = group.sizes.count()
                sizes, skus = typed_sizes(post)
                group = service.update_group(group, name=post.get("name", ""),
                    photo=request.FILES.get("photo"), remove_photo=post.get("remove_photo") == "1",
                    fields=_fields(post),
                    add_sizes=sizes, new_size_skus=skus, price=_price(post.get("price")),
                    sku=post.get("sku", ""), notes=post.get("notes", ""),
                    size_skus={int(k[9:]): v for k, v in post.items() if k.startswith("size_sku_") and k[9:].isdigit()},
                    size_prices={int(k[11:]): _price(v) for k, v in post.items()
                        if k.startswith("size_price_") and k[11:].isdigit()})
                added = group.sizes.count() - before
                audit_log(store, request.user, "product.variant_group_changed", product, varian=group.name,
                    added=added)
                messages.success(request, f"Varian {group.name} disimpan" + (f", {added} ukuran baru." if added
                    else "."))
            else:
                name = group.name
                kept = service.delete_group(group)
                audit_log(store, request.user, "product.variant_group_removed", product, varian=name, kept=kept)
                messages.success(request, f"Varian {name} dihapus." if not kept else
                    f"{kept} ukuran varian {name} sudah punya riwayat, jadi dinonaktifkan dan variannya disimpan.")
        else:
            raise Http404
    except service.VariantGroupError as error:
        messages.error(request, str(error))
    return _back(product)
