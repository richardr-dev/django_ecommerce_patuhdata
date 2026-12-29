"""Resep: a dish sold takes its ingredients off the shelf.

The sale itself does not change. Just before an invoice or a receipt takes a dish off the shelf, ``cook_for_sale``
cooks what the shelf does not hold: the ingredients leave at their cost (``cook_out``) and the dish arrives at the sum
of those costs (``cook_in``). The ordinary sale then sells it, so HPP is the real cost of the ingredients, and voids,
returns, stock cards and controls work as for any other goods. Persediaan only changes shape (ingredients become a
dish), so cooking posts no entry.

* A dish with ``on_sale`` is cooked per sale. One without is cooked beforehand on the page Masak (sambal, rendang) and
  sold from what was cooked.
* Voiding or editing the invoice uncooks what was cooked for it: the ingredients come back. Food really cooked and
  thrown away is a Penyesuaian stok "Barang rusak".
* Not enough ingredients refuses the sale by name. A company that allows stok minus sells the dish short as usual, and
  the next cooking first covers what is open.
* Quantities are whole base units, so ingredients are counted in gram, ml or butir and bought per sak or krat through
  Satuan barang."""
from decimal import ROUND_HALF_UP, Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from apps.catalog.models import InventoryLevel, Product, ProductVariant, VariantStock
from apps.orders.models import InventoryMovement
from apps.orders.stock import (
    StockError,
    default_warehouse,
    follow_cost,
    moving_average,
    on_shelf,
    stock_in,
    stock_out,
    with_mitra,
)

from .models import Cooking, CookingLine, Recipe, RecipeLine

CENT = Decimal("0.01")
SOURCE = "cooking"


class RecipeError(ValueError):
    pass


def cost_of(product, variant=None):
    return variant.cost_price if variant is not None and variant.cost_price is not None else product.cost_price


def _label(product, variant=None):
    return f"{product.name} · {variant.name}" if variant is not None else product.name


def in_use(store):
    """Whether this company works with recipes. Read from the company row alone, because every page's menu asks:
    writing a recipe adds the way "kuliner", and it stays chosen while a recipe exists (``start_guide.set_ways``)."""
    return "kuliner" in (store.selling_ways or [])


@transaction.atomic
def _new_product(store, *, name, sku, base, price=0, pack="", pack_size=0, actor=None):
    from apps.billing.plans import product_limit_error
    from apps.catalog.models import ensure_store_sku_available
    from apps.catalog.units import UnitError, save_unit
    from apps.catalog.variant_merge import _unique_slug
    from apps.shops.audit import log
    name, sku, base = (name or "").strip()[:160], (sku or "").strip()[:80], (base or "").strip()[:20]
    if not name or not sku or not base:
        raise RecipeError("Isi nama, SKU, dan satuannya.")
    limit = product_limit_error(store, Product.objects.filter(store=store, is_active=True).count() + 1)
    if limit:
        raise RecipeError(limit)
    try:
        ensure_store_sku_available(store.pk, sku)
        product = Product.objects.create(store=store, name=name, sku=sku, slug=_unique_slug(store, name), price=price,
            base_unit=base)
        InventoryLevel.objects.create(product=product, warehouse=default_warehouse(store))
        if (pack or "").strip():
            save_unit(product, name=pack, factor=pack_size)
    except ValidationError as error:
        raise RecipeError(" ".join(error.messages)) from error
    except (UnitError, StockError) as error:
        raise RecipeError(str(error)) from error
    log(store, actor, "product.created", product, name=name, sku=sku, satuan=base)
    return product


def add_ingredient(store, *, name, sku, base, pack="", pack_size=0, actor=None):
    """A new ingredient in one step: a product without a selling price, counted per ``base`` (gram), and optionally
    the unit it is bought in (``pack`` "sak" of ``pack_size`` 25000). Its stock and cost come from the purchase."""
    return _new_product(store, name=name, sku=sku, base=base, pack=pack, pack_size=pack_size, actor=actor)


def add_dish(store, *, name, sku, price=0, base="porsi", actor=None):
    """A new dish, made while its recipe is written. Price 0 is for what is only cooked with (sambal, kaldu)."""
    return _new_product(store, name=name, sku=sku, base=base, price=price, actor=actor)


# ── writing a recipe ─────────────────────────────────────────────────────────

def _reaches(store, start, target):
    """Whether cooking ``start`` needs ``target`` somewhere down its recipes (keys are ``(product, variant)`` ids)."""
    needs = {}
    for line in RecipeLine.objects.filter(recipe__store=store).values_list("recipe__product_id", "recipe__variant_id",
            "product_id", "variant_id"):
        needs.setdefault(line[:2], []).append(line[2:])
    seen, todo = set(), [start]
    while todo:
        key = todo.pop()
        if key == target:
            return True
        if key not in seen:
            seen.add(key)
            todo += needs.get(key, [])
    return False


@transaction.atomic
def save_recipe(store, *, product, variant=None, portions=1, on_sale=True, lines=(), actor=None):
    """Create or replace the recipe of one dish. ``lines`` is ``[(product, variant, quantity)]``."""
    from apps.shops.audit import log
    if product.store_id != store.pk or (variant is not None and variant.product_id != product.pk):
        raise RecipeError("Menu tidak ditemukan.")
    if variant is None and product.variants.filter(is_active=True).exists():
        raise RecipeError(f"{product.name} punya ukuran atau varian. Buat resep untuk setiap ukurannya.")
    if portions < 1:
        raise RecipeError("Hasil resep minimal 1 porsi.")
    if on_sale and portions != 1:
        raise RecipeError("Menu yang dimasak saat dijual diisi bahannya untuk 1 porsi. Untuk resep sekali masak banyak, "
            "pilih dimasak lebih dulu.")
    merged = {}
    for item, size, quantity in lines:
        name = _label(item, size)
        if item.store_id != store.pk or (size is not None and size.product_id != item.pk):
            raise RecipeError("Bahan tidak ditemukan.")
        if size is None and item.variants.filter(is_active=True).exists():
            raise RecipeError(f"{name} punya varian. Pilih variannya.")
        if quantity <= 0:
            raise RecipeError(f"Jumlah {name} harus lebih dari nol.")
        key = (item.pk, size.pk if size else None)
        if _reaches(store, key, (product.pk, variant.pk if variant else None)):
            raise RecipeError(f"{name} sendiri dibuat dari {_label(product, variant)}, jadi tidak bisa menjadi bahannya.")
        merged.setdefault(key, [item, size, 0])[2] += quantity
    if not merged:
        raise RecipeError("Isi minimal satu bahan.")
    if variant is None and not InventoryLevel.objects.filter(product=product, warehouse__store=store).exists():
        try:   # without a stock row a dish counts as a service: sold short it would leave no trace
            InventoryLevel.objects.create(product=product, warehouse=default_warehouse(store))
        except StockError as error:
            raise RecipeError(str(error)) from error
    recipe, created = Recipe.objects.update_or_create(product=product, variant=variant,
        defaults={"store": store, "portions": portions, "on_sale": on_sale, "is_active": True})
    recipe.lines.all().delete()
    RecipeLine.objects.bulk_create(RecipeLine(recipe=recipe, product=item, variant=size, quantity=quantity)
        for item, size, quantity in merged.values())
    if not in_use(store):
        store.selling_ways = [*(store.selling_ways or []), "kuliner"]
        store.save(update_fields=["selling_ways"])
    log(store, actor, "recipe.created" if created else "recipe.updated", recipe, menu=recipe.name,
        bahan=", ".join(f"{quantity} {_label(item, size)}" for item, size, quantity in merged.values()))
    return recipe


# ── cooking ──────────────────────────────────────────────────────────────────

def _scaled(line, recipe, quantity):
    """Base units of an ingredient for ``quantity`` dishes; a batch of another size rounds to the nearest unit."""
    amount = Decimal(line.quantity) * quantity / recipe.portions
    return max(int(amount.quantize(Decimal(1), rounding=ROUND_HALF_UP)), 1)


def _next_number(store):
    prefix = f"MSK/{timezone.localdate():%Y}/"
    last = Cooking.objects.filter(store=store, number__startswith=prefix).order_by("-created_at", "-number").first()
    return f"{prefix}{(int(last.number.rsplit('/', 1)[1]) + 1) if last else 1:05d}"


def _lock(store):
    """One cooking at a time per company: two registers share the same rice, and numbers run on."""
    list(Recipe.objects.select_for_update().filter(store=store).order_by("pk").values_list("pk", flat=True)[:1])


def _free(product, variant, warehouse):
    if variant is not None:
        held = ProductVariant.objects.get(pk=variant.pk).available_stock
        if warehouse is not None:
            from apps.orders.variant_stock import at
            held = min(held, at(variant, warehouse))
        return max(held, 0)
    levels = InventoryLevel.objects.filter(product=product, warehouse__store=product.store, warehouse__is_active=True)
    if warehouse is not None:
        levels = levels.filter(warehouse=warehouse)
    return max(sum(level.available for level in levels), 0)


def _open_minus(store, product, variant):
    from apps.orders.deficits import open_deficits
    return sum(deficit.open for deficit in open_deficits(store, product, variant))


@transaction.atomic
def cook(recipe, quantity, *, warehouse=None, order=None, actor=None, _above=(), _made=None):
    """Turn the ingredients for ``quantity`` dishes into those dishes at ``warehouse``. An ingredient that is itself
    cooked on sale and runs short is cooked first. Raises ``RecipeError`` naming what is short."""
    store = recipe.store
    if quantity < 1:
        raise RecipeError("Jumlah yang dimasak minimal 1.")
    _lock(store)
    lines = list(recipe.lines.select_related("product__store", "variant").order_by("product_id", "variant_id"))
    if not lines:
        raise RecipeError(f"Resep {recipe.name} belum punya bahan.")
    needs, short = [], []
    for line in lines:
        amount = _scaled(line, recipe, quantity)
        free = _free(line.product, line.variant, warehouse)
        if free < amount and recipe.pk not in _above:
            below = Recipe.objects.filter(store=store, product=line.product, variant=line.variant, is_active=True,
                on_sale=True).first()
            if below is not None:
                cook(below, amount - free, warehouse=warehouse, order=order, actor=actor, _above=(*_above, recipe.pk), _made=_made)
                free = _free(line.product, line.variant, warehouse)
        if free < amount:
            short.append(f"{line.name} butuh {amount}, tersedia {free}")
        needs.append((line, amount))
    if short:
        raise RecipeError(f"Bahan {recipe.name} tidak cukup: {'; '.join(short)}.")
    used = []
    for line, amount in needs:   # read again: cooking an ingredient just now set its cost
        product = Product.objects.get(pk=line.product_id)
        variant = ProductVariant.objects.get(pk=line.variant_id) if line.variant_id else None
        cost = cost_of(product, variant)
        if cost is None:
            raise RecipeError(f"{line.name} belum punya harga pokok. Catat pembeliannya atau isi harga pokoknya dulu.")
        used.append((product, variant, amount, Decimal(cost)))
    value = sum(amount * cost for _p, _v, amount, cost in used)
    place = warehouse or default_warehouse(store)
    cooking = Cooking.objects.create(store=store, number=_next_number(store), product=recipe.product,
        variant=recipe.variant, warehouse=place, quantity=quantity, order=order, created_by=actor,
        unit_cost=(value / quantity).quantize(CENT, rounding=ROUND_HALF_UP))
    CookingLine.objects.bulk_create(CookingLine(cooking=cooking, product=product, variant=variant, quantity=amount,
        unit_cost=cost) for product, variant, amount, cost in used)
    try:
        for product, variant, amount, cost in used:
            stock_out(store=store, product=product, variant=variant, quantity=amount, kind="cook_out",
                reason=f"Bahan {recipe.name} · {cooking.number}"[:200], source=(SOURCE, str(cooking.pk)), unit_cost=cost,
                actor=actor, warehouse=warehouse)
        _serve(cooking, actor)
    except StockError as error:
        raise RecipeError(str(error)) from error
    if _made is not None:
        _made.append(cooking)
    return cooking


def _serve(cooking, actor):
    """The dishes arrive: open stok minus first (as a goods receipt does), the rest joins the average cost."""
    from apps.orders.deficits import cover
    product = Product.objects.select_for_update().get(pk=cooking.product_id)
    variant = ProductVariant.objects.select_for_update().get(pk=cooking.variant_id) if cooking.variant_id else None
    held = on_shelf(product, variant) + with_mitra(product, variant)
    stock_in(store=cooking.store, product=product, variant=variant, quantity=cooking.quantity, kind="cook_in",
        reason=f"Dimasak · {cooking.number}", source=(SOURCE, str(cooking.pk)), warehouse=cooking.warehouse,
        unit_cost=cooking.unit_cost, actor=actor)
    used = cover(store=cooking.store, product=product, variant=variant, quantity=cooking.quantity,
        unit_cost=cooking.unit_cost, warehouse=cooking.warehouse, actor=actor, via=cooking.number)
    holder = ProductVariant.objects.get(pk=variant.pk) if variant is not None else product
    left = cooking.quantity - used
    if left > 0:
        cost = moving_average(max(held, 0), holder.cost_price, left, cooking.unit_cost)
    elif held <= 0:
        cost = cooking.unit_cost
    else:
        return
    type(holder).objects.filter(pk=holder.pk).update(cost_price=cost)


def cook_for_sale(store, lines, *, warehouse=None, actor=None):
    """Called by ``tax/sales.py`` before it checks the shelf. ``lines`` are cleaned invoice lines. Returns the cookings
    made (``tie`` them to the order once it exists). Raises ``RecipeError`` when ingredients are short."""
    products = {line["product"].pk for line in lines if line.get("product")}
    recipes = {(r.product_id, r.variant_id): r for r in Recipe.objects.filter(store=store, product__in=products,
        is_active=True, on_sale=True).select_related("store", "product__store", "variant")} if products else {}
    if not recipes:
        return []
    wants = {}
    for line in lines:
        variant = line.get("variant")
        key = (line["product"].pk if line.get("product") else None, variant.pk if variant else None)
        if key in recipes:
            wants[key] = wants.get(key, 0) + int(line["qty"]) * int(line.get("unit_factor") or 1)
    made = []
    with transaction.atomic():
        _lock(store)
        for key, wanted in sorted(wants.items(), key=lambda pair: (pair[0][0], pair[0][1] or 0)):
            recipe = recipes[key]
            missing = wanted - _free(recipe.product, recipe.variant, warehouse)
            if missing > 0:
                missing += _open_minus(store, recipe.product, recipe.variant)
                cook(recipe, missing, warehouse=warehouse, actor=actor, _made=made)   # and what is cooked on the way
    return made


def provisional_costs(store, lines):
    """A dish sold short before it was ever cooked has no cost yet: take its recipe's, at today's ingredient costs. The
    cooking that covers it later corrects HPP to the real one. An ingredient without a cost leaves it empty (refused)."""
    for line in lines:
        product, variant = line.get("product"), line.get("variant")
        if product is None or cost_of(product, variant) is not None:
            continue
        recipe = Recipe.objects.filter(store=store, product=product, variant=variant, is_active=True, on_sale=True).first()
        cost = _recipe_cost(recipe) if recipe is not None else None
        if cost is not None:
            holder = variant or product
            holder.cost_price = cost
            type(holder).objects.filter(pk=holder.pk, cost_price__isnull=True).update(cost_price=cost)


def _recipe_cost(recipe):
    """The ingredients of one portion at today's cost; None while one of them has none."""
    costs = [(line.quantity, cost_of(line.product, line.variant)) for line in recipe.lines.all()]
    if not costs or any(cost is None for _q, cost in costs):
        return None
    return (sum(q * Decimal(cost) for q, cost in costs) / recipe.portions).quantize(CENT, rounding=ROUND_HALF_UP)


def tie(cookings, order=None, *, delivery=None):
    if cookings:
        Cooking.objects.filter(pk__in=[cooking.pk for cooking in cookings]).update(order=order, delivery=delivery)


@transaction.atomic
def uncook(cooking, *, actor=None):
    """The dish was not cooked after all: it leaves the shelf and its ingredients come back at what they cost."""
    cooking = Cooking.objects.select_for_update().select_related("store", "warehouse").get(pk=cooking.pk)
    if cooking.status == Cooking.VOID:
        return cooking
    _lock(cooking.store)
    memo, source = f"Batal masak · {cooking.number}", (SOURCE, str(cooking.pk))
    try:
        stock_out(store=cooking.store, product=cooking.product, variant=cooking.variant, quantity=cooking.quantity,
            kind="cook_in", reason=memo, source=source, unit_cost=cooking.unit_cost, actor=actor,
            warehouse=cooking.warehouse)
    except StockError as error:
        raise RecipeError(f"{cooking.number} tidak bisa dibatalkan: {error}") from error
    follow_cost(cooking.product, cooking.variant, -cooking.quantity, cooking.unit_cost)
    places = _taken_from(cooking)
    for line in cooking.lines.select_related("product__store", "variant"):
        for warehouse, quantity in places.get((line.product_id, line.variant_id), [(cooking.warehouse, line.quantity)]):
            stock_in(store=cooking.store, product=line.product, variant=line.variant, quantity=quantity, kind="cook_out",
                reason=memo, source=source, warehouse=warehouse, unit_cost=line.unit_cost, actor=actor)
        follow_cost(line.product, line.variant, line.quantity, line.unit_cost)
    cooking.status = Cooking.VOID
    cooking.save(update_fields=["status"])
    return cooking


def _taken_from(cooking):
    """Where each ingredient left from (a sale without a location may draw on two warehouses)."""
    places = {}
    for move in InventoryMovement.objects.filter(store=cooking.store, source_type=SOURCE, source_id=str(cooking.pk),
            kind="cook_out").select_related("inventory_level__warehouse", "warehouse"):
        level = move.inventory_level
        key = (level.product_id, None) if level else (ProductVariant.objects.get(pk=move.variant_id).product_id, move.variant_id)
        places.setdefault(key, []).append((level.warehouse if level else move.warehouse or cooking.warehouse,
            move.previous_on_hand - move.new_on_hand))
    return places


def undo_for(order=None, *, delivery=None, actor=None):
    """The invoice was voided or edited, or the surat jalan cancelled, and its goods came back: uncook what was cooked for it, the dish before the
    ingredients cooked for it. A dish that has gone elsewhere since stays cooked."""
    of = {"delivery": delivery} if delivery is not None else {"order": order}
    for cooking in Cooking.objects.filter(**of, status=Cooking.POSTED).order_by("-created_at"):
        try:
            with transaction.atomic():
                uncook(cooking, actor=actor)
        except RecipeError:
            continue


# ── reading ──────────────────────────────────────────────────────────────────

def _shelf(store, warehouse=None):
    """Free units per ``(product, variant)``, in one warehouse or all."""
    levels = InventoryLevel.objects.filter(warehouse__store=store, warehouse__is_active=True)
    sizes = VariantStock.objects.filter(warehouse__store=store, warehouse__is_active=True)
    if warehouse is not None:
        levels, sizes = levels.filter(warehouse=warehouse), sizes.filter(warehouse=warehouse)
    out = {}
    for product_id, on_hand, reserved in levels.values_list("product_id", "on_hand", "reserved"):
        out[(product_id, None)] = out.get((product_id, None), 0) + max(on_hand - reserved, 0)
    for product_id, variant_id, on_hand in sizes.values_list("variant__product_id", "variant_id", "on_hand"):
        out[(product_id, variant_id)] = out.get((product_id, variant_id), 0) + on_hand
    return out


def can_make(store, warehouse=None):
    """``{(product, variant): dishes}`` the ingredients on the shelf still allow, for dishes cooked on sale. What an
    ingredient could still be cooked into is not counted: the sale itself does that."""
    recipes = list(Recipe.objects.filter(store=store, is_active=True, on_sale=True).prefetch_related("lines"))
    if not recipes:
        return {}
    shelf, by_key = _shelf(store, warehouse), {(r.product_id, r.variant_id): r for r in recipes}

    def portions(recipe, depth=0):
        counts = []
        for line in recipe.lines.all():
            key = (line.product_id, line.variant_id)
            held = shelf.get(key, 0)
            if key in by_key and depth < 5:
                held += portions(by_key[key], depth + 1)
            counts.append(held // line.quantity)
        return min(counts) if counts else 0
    return {key: portions(recipe) for key, recipe in by_key.items()}


def cooked_on_sale(store):
    """``(product, variant)`` of dishes made when sold: one handed back is not put on the shelf again by itself."""
    return set(Recipe.objects.filter(store=store, on_sale=True).values_list("product_id", "variant_id"))


def ingredient_only(store):
    """Products used in a recipe and without a selling price: the register does not show them."""
    return set(RecipeLine.objects.filter(recipe__store=store, product__price__lte=0).values_list("product_id", flat=True))


def menu(store):
    """Every recipe with today's cost of its ingredients per portion, the margin at the selling price, and how many
    portions the shelf allows."""
    makes, shelf, rows = can_make(store), _shelf(store), []
    for recipe in Recipe.objects.filter(store=store).select_related("product", "variant").prefetch_related(
            "lines__product", "lines__variant"):
        unknown = [line.name for line in recipe.lines.all() if cost_of(line.product, line.variant) is None]
        cost = _recipe_cost(recipe)
        price = recipe.variant.effective_price if recipe.variant_id else recipe.product.price
        key = (recipe.product_id, recipe.variant_id)
        rows.append({"recipe": recipe, "cost": cost, "unknown": unknown, "price": price or None,
            "margin": price - cost if price and cost is not None else None,
            "share": (cost * 100 / price).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if price and cost is not None else None,
            "makes": makes.get(key) if recipe.on_sale else None, "ready": shelf.get(key, 0)})
    return rows


def ingredients(store):
    """Every ingredient (used in a recipe, or a product without a selling price): what is on the shelf, also in the
    unit it is bought in, what one costs, and the dishes that use it."""
    dishes = {}
    for line in RecipeLine.objects.filter(recipe__store=store, recipe__is_active=True).select_related(
            "recipe__product", "recipe__variant"):
        dishes.setdefault((line.product_id, line.variant_id), []).append(line.recipe.name)
    made = set(Recipe.objects.filter(store=store).values_list("product_id", "variant_id"))
    shelf, rows = _shelf(store), []
    products = Product.objects.filter(store=store, is_active=True, is_digital=False).filter(
        Q(pk__in={product for product, _variant in dishes}) | Q(price__lte=0)).prefetch_related("units", "variants")
    for product in products:
        for variant in [v for v in product.variants.all() if v.is_active] or [None]:
            key = (product.pk, variant.pk if variant else None)
            if key not in dishes and (key in made or variant is not None):
                continue
            cost, held = cost_of(product, variant), shelf.get(key, 0)
            pack = max((u for u in product.units.all() if u.is_active), key=lambda u: u.factor, default=None)
            rows.append({"name": _label(product, variant), "sku": variant.sku if variant else product.sku,
                "base": product.base_unit or "pcs", "held": held, "cost": cost, "dishes": sorted(dishes.get(key, [])),
                "pack": pack, "packs": (Decimal(held) / pack.factor).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if pack and held else None,
                "pack_cost": Decimal(cost) * pack.factor if pack and cost is not None else None})
    return sorted(rows, key=lambda row: (row["held"] > 0, row["name"].lower()))


def usage(store, start, end, *, warehouse=None):
    """Pemakaian bahan: per ingredient what the recipes used, what was thrown away or lost by a penyesuaian, and what a
    stok opname found missing (below zero) or extra, with their value at the cost each movement carried."""
    keys = set(RecipeLine.objects.filter(recipe__store=store).values_list("product_id", "variant_id"))
    keys |= set(CookingLine.objects.filter(cooking__store=store, cooking__created_at__date__range=(start, end)
        ).values_list("product_id", "variant_id"))
    if not keys:
        return []
    moves = InventoryMovement.objects.filter(store=store, created_at__date__range=(start, end),
        kind__in=("cook_out", "adjust", "opname"))
    if warehouse is not None:
        moves = moves.filter(Q(inventory_level__warehouse=warehouse) | Q(variant__isnull=False, warehouse=warehouse))
    delta = F("new_on_hand") - F("previous_on_hand")
    products, variants = Product.objects.in_bulk({p for p, _v in keys}), ProductVariant.objects.in_bulk({v for _p, v in keys if v})
    rows = {key: {"product": products[key[0]], "variant": variants.get(key[1]), "used": 0, "used_value": Decimal(0),
        "waste": 0, "waste_value": Decimal(0), "count": 0, "count_value": Decimal(0)} for key in keys}
    for row in moves.values("inventory_level__product_id", "variant__product_id", "variant_id", "kind", "unit_cost"
            ).annotate(units=Sum(delta)):
        key = (row["inventory_level__product_id"] or row["variant__product_id"], row["variant_id"])
        if key not in rows:
            continue
        cost = row["unit_cost"] if row["unit_cost"] is not None else cost_of(rows[key]["product"], rows[key]["variant"]) or 0
        name, sign = {"cook_out": ("used", -1), "adjust": ("waste", -1), "opname": ("count", 1)}[row["kind"]]
        rows[key][name] += sign * row["units"]
        rows[key][name + "_value"] += sign * row["units"] * Decimal(cost)
    shelf = _shelf(store, warehouse)
    for key, row in rows.items():
        row["name"], row["left"] = _label(row["product"], row["variant"]), shelf.get(key, 0)
        row["sku"] = row["variant"].sku if row["variant"] else row["product"].sku
        row["share"] = (Decimal(row["count"]) * 100 / row["used"]).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if row["used"] else None
    return sorted(rows.values(), key=lambda row: (row["count_value"], row["name"].lower()))
