"""Resep & bahan: the recipes with their cost, cooking in advance, and what the ingredients were used for."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from apps.accounting import idempotency
from apps.catalog.models import Product, ProductVariant
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.audit import log as audit_log
from apps.shops.audit import trail as audit_trail
from apps.shops.currency import angka, current
from apps.shops.dates import parse_date
from apps.shops.permissions import can, roles

from . import services
from .models import Cooking, Recipe

LOGIN = "/login/"
UNITS = ("gram", "ml", "butir", "lembar", "pcs", "porsi")
WRITE, COOK = roles("stock.recipe"), roles("stock.cook")


def _items(store):
    """Everything on the shelf that can be an ingredient or a dish, for the search box."""
    shelf, out = services._shelf(store), []
    sizes = {}
    for variant in ProductVariant.objects.filter(product__store=store, product__is_active=True, is_active=True):
        sizes.setdefault(variant.product_id, []).append(variant)
    for product in Product.objects.filter(store=store, is_active=True).order_by("name"):
        base = product.base_unit or "pcs"
        for variant in sizes.get(product.pk, [None]):
            cost = services.cost_of(product, variant)
            sku = variant.sku if variant else product.sku
            if sku:
                out.append({"sku": sku, "name": product.name, "var": " · ".join(x for x in (variant.name if variant else "",
                    f"per {base}") if x), "codes": [c.lower() for c in [variant.barcode if variant else product.barcode] if c],
                    "label": " · ".join(x for x in (product.name, variant.name if variant else "", sku) if x),
                    "held": shelf.get((product.pk, variant.pk if variant else None), 0),
                    "price": float((variant.effective_price if variant else product.price) or 0),
                    "cost": float(cost) if cost is not None else None, "base": base})
    return out


def _find(store, sku):
    """``(product, variant)`` for a SKU of this company."""
    sku = (sku or "").strip()
    if " · " in sku:   # the search box writes "Beras · BRS"
        sku = sku.rsplit(" · ", 1)[1]
    variant = ProductVariant.objects.select_related("product").filter(product__store=store, sku__iexact=sku).first() if sku else None
    if variant is not None:
        return variant.product, variant
    product = Product.objects.filter(store=store, sku__iexact=sku).first() if sku else None
    if product is None and sku:   # a name typed in full, when only one product has it
        named = list(Product.objects.filter(store=store, is_active=True, name__iexact=sku)[:2])
        product = named[0] if len(named) == 1 else None
    if product is None:
        raise services.RecipeError(f"{sku or 'Barang tanpa nama'} tidak ditemukan. Pilih dari daftar.")
    return product, None


def _whole(text):
    digits = "".join(c for c in str(text or "") if c.isdigit())
    return int(digits) if digits and len(digits) < 10 else 0


def _typed(request):
    return [{"sku": sku.strip(), "qty": str(_whole(qty))} for sku, qty in zip(request.POST.getlist("sku[]"),
        request.POST.getlist("qty[]"), strict=False) if sku.strip()]


def _unit_price(cost):
    """The cost of one gram needs its cents (Rp12,49); a whole amount does not."""
    money = current()
    if cost is None:
        return ""
    return money.format(cost) if cost >= 100 or cost == int(cost) else f"{money.symbol}{angka(cost, 2)}"


@login_required(login_url=LOGIN)
def recipe_list(request):
    store = _staff_store(request)
    _require_roles(request, store, WRITE)
    return render(request, "merchant/recipes.html", _merchant_context(request, store, rows=services.menu(store),
        tab="menu", can_write=True))


@login_required(login_url=LOGIN)
def ingredient_list(request):
    """Bahan: stock and price per ingredient, and the dialog that adds one (also opened from the recipe form, which
    asks for JSON so nothing typed there is lost)."""
    store = _staff_store(request)
    _require_roles(request, store, WRITE)
    typed = {}
    if request.method == "POST":
        inline = request.headers.get("Accept") == "application/json"
        try:
            made = services.add_ingredient(store, name=request.POST.get("name"), sku=request.POST.get("sku"),
                base=request.POST.get("base"), pack=request.POST.get("pack", ""),
                pack_size=_whole(request.POST.get("pack_size")), actor=request.user)
        except services.RecipeError as error:
            if inline:
                return JsonResponse({"error": str(error)}, status=400)
            messages.error(request, str(error))
            typed = request.POST
        else:
            if inline:
                return JsonResponse({"item": next(item for item in _items(store) if item["sku"] == made.sku)})
            messages.success(request, f"Bahan {made.name} ditambahkan. Stok dan harganya terisi saat dibeli.")
            return redirect("merchant-ingredients")
    rows = services.ingredients(store)
    for row in rows:
        row["each"] = _unit_price(row["cost"])
    return render(request, "merchant/ingredients.html", _merchant_context(request, store, rows=rows, tab="bahan",
        typed=typed, units=UNITS, can_write=True, can_buy=can(request.user, store, "purchase.cash"),
        empty=sum(1 for row in rows if row["held"] <= 0 and row["dishes"])))


@login_required(login_url=LOGIN)
def recipe_edit(request, pk=None):
    store = _staff_store(request)
    _require_roles(request, store, WRITE)
    recipe = get_object_or_404(Recipe.objects.select_related("product", "variant"), pk=pk, store=store) if pk else None
    post = request.POST if request.method == "POST" else {}
    if request.method == "POST" and post.get("action") == "toggle" and recipe is not None:
        recipe.is_active = not recipe.is_active
        recipe.save(update_fields=["is_active", "updated_at"])
        audit_log(store, request.user, "recipe.enabled" if recipe.is_active else "recipe.disabled", recipe, menu=recipe.name)
        messages.success(request, f"Resep {recipe.name} {'dipakai lagi' if recipe.is_active else 'tidak dipakai'}.")
        return redirect("merchant-recipes")
    if request.method == "POST":
        try:
            product, variant = (recipe.product, recipe.variant) if recipe else (None, None)
            fresh = recipe is None and post.get("dish") == "new"
            if recipe is None and not fresh:
                product, variant = _find(store, post.get("menu"))
            if recipe is None and not fresh and Recipe.objects.filter(product=product, variant=variant).exists():
                raise services.RecipeError(f"{product.name} sudah punya resep. Buka resepnya untuk mengubah.")
            on_sale = post.get("when") != "batch"
            lines = [(*_find(store, line["sku"]), int(line["qty"])) for line in _typed(request)]
            with transaction.atomic():   # a recipe that is refused leaves no new dish behind
                if fresh:
                    product = services.add_dish(store, name=post.get("dish_name"), sku=post.get("dish_sku"),
                        price=_whole(post.get("dish_price")), base=post.get("dish_base"), actor=request.user)
                saved = services.save_recipe(store, product=product, variant=variant, on_sale=on_sale,
                    portions=1 if on_sale else _whole(post.get("portions")), actor=request.user, lines=lines)
        except services.RecipeError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, f"Resep {saved.name} disimpan.")
            return redirect("merchant-recipes")
    if request.method == "POST":
        typed = _typed(request)
    else:
        typed = [{"sku": line.sku, "qty": str(line.quantity)} for line in recipe.lines.select_related("product", "variant")] if recipe else []
    items = _items(store)
    return render(request, "merchant/recipe_edit.html", _merchant_context(request, store, recipe=recipe, items=items,
        typed=typed, menu=post.get("menu", ""), post=post, units=UNITS,
        batch=post.get("when") == "batch" if post else bool(recipe and not recipe.on_sale),
        portions=post.get("portions") or (recipe.portions if recipe and not recipe.on_sale else ""),
        price=float((recipe.variant.effective_price if recipe.variant_id else recipe.product.price) or 0) if recipe else 0,
        audit=audit_trail(store, recipe) if recipe else []))


@login_required(login_url=LOGIN)
def cooking(request):
    """Masak: dishes made before they are sold, and the list of everything cooked."""
    store = _staff_store(request)
    _require_roles(request, store, COOK)
    warehouses = list(store.warehouses.filter(is_active=True).order_by("priority", "id"))
    if request.method == "POST" and request.POST.get("action") == "void":
        _require_roles(request, store, WRITE)
        row = get_object_or_404(Cooking, pk=request.POST.get("cooking"), store=store, order__isnull=True,
            delivery__isnull=True)
        try:
            services.uncook(row, actor=request.user)
        except services.RecipeError as error:
            messages.error(request, str(error))
        else:
            audit_log(store, request.user, "cooking.voided", row, number=row.number)
            messages.success(request, f"{row.number} dibatalkan. Bahannya kembali ke stok.")
        return redirect("merchant-cooking")
    if request.method == "POST":
        with idempotency.once(store, "cooking", request.POST.get("idem")) as run:
            if run.repeat:
                messages.info(request, "Masakan ini sudah dicatat.")
                return redirect("merchant-cooking")
            recipe = get_object_or_404(Recipe, pk=_whole(request.POST.get("recipe")), store=store, is_active=True)
            warehouse = next((w for w in warehouses if str(w.pk) == request.POST.get("warehouse")), None)
            try:
                if warehouse is None:
                    raise services.RecipeError("Pilih lokasi dapur.")
                row = services.cook(recipe, _whole(request.POST.get("quantity")), warehouse=warehouse, actor=request.user)
            except services.RecipeError as error:
                messages.error(request, str(error))
            else:
                run.finish(row.pk)
                audit_log(store, request.user, "cooking.created", row, number=row.number, menu=row.name, jumlah=row.quantity)
                messages.success(request, f"{row.quantity} {row.name} masuk stok {warehouse.name}. Bahannya sudah berkurang.")
        return redirect("merchant-cooking")
    rows = Cooking.objects.filter(store=store).select_related("product", "variant", "warehouse", "created_by",
        "order__invoice", "delivery").prefetch_related("lines__product", "lines__variant")
    show = "batch" if request.GET.get("show") == "batch" else "all"
    if show == "batch":
        rows = rows.filter(order__isnull=True, delivery__isnull=True)
    recipes = sorted(Recipe.objects.filter(store=store, is_active=True).select_related("product", "variant"),
        key=lambda recipe: (recipe.on_sale, recipe.name.lower()))   # what is cooked beforehand first
    return render(request, "merchant/cooking.html", _merchant_context(request, store, tab="masak", rows=rows[:100],
        show=show, warehouses=warehouses, recipes=recipes, can_write=can(request.user, store, "stock.recipe"),
        idem_key=idempotency.new_key(), guide=_guide(store, recipes, warehouses)))


def _guide(store, recipes, warehouses):
    """For the form: what one batch of each recipe needs and what every location holds of it."""
    shelves = {warehouse.pk: services._shelf(store, warehouse) for warehouse in warehouses}
    return {recipe.pk: {"portions": recipe.portions, "unit": recipe.product.base_unit or "pcs", "lines": [
        {"name": line.name, "qty": line.quantity, "unit": line.product.base_unit or "pcs",
         "held": {pk: shelf.get((line.product_id, line.variant_id), 0) for pk, shelf in shelves.items()}}
        for line in recipe.lines.select_related("product", "variant")]} for recipe in recipes}


@login_required(login_url=LOGIN)
def usage(request):
    store = _staff_store(request)
    _require_roles(request, store, WRITE)
    today = timezone.localdate()
    start = parse_date(request.GET.get("dari")) or today.replace(day=1)
    end = parse_date(request.GET.get("sampai")) or today
    if end < start:
        start, end = end, start
    warehouses = list(store.warehouses.filter(is_active=True).order_by("priority", "id"))
    chosen = next((w for w in warehouses if str(w.pk) == request.GET.get("gudang")), None)
    rows = services.usage(store, start, end, warehouse=chosen)
    return render(request, "merchant/ingredient_usage.html", _merchant_context(request, store, tab="pemakaian", rows=rows,
        start=start, end=end, can_write=True, warehouses=warehouses, chosen=chosen,
        totals={key: sum(row[key] for row in rows) for key in ("used_value", "waste_value", "count_value")}))
