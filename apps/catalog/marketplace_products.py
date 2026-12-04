"""Impor produk dari Shopee / TikTok Shop: the product files a Seller Center lets a seller download (Shopee's
"Ubah massal / Informasi Penjualan" or mass-upload sheet, TikTok Shop's batch-edit sheet) become products, with
their varian and sizes.

One row is one product, or one variation of a product (rows of one product share its product ID or name). The
variation text ("Hitam,41", or two columns Variasi 1 / Variasi 2) is split into a varian (colour, model) and a size:
two parts are varian + size, one part is a size when it looks like one (41, XL, All size) and a varian otherwise.
Each size is an ordinary ``ProductVariant`` made through ``variant_groups`` and keeps the file's SKU (Nomor
Referensi SKU / Seller SKU), so the marketplace's order files match it without any mapping. A row without a SKU
gets one made from the product, and the code the order import gives such a line (``[Tanpa SKU: …]``) is saved as
its ``SkuAlias``.

Headers are read loosely (``HEADERS``: Indonesian and English, letters and digits only), and the header row is
found among the first rows, because Shopee puts machine keys and instructions around it. Not yet checked against a
real downloaded product file of either marketplace.

Prices are set for every row. Stock is set for items made by this import only (an item that already exists keeps
its stock: change it on Kelola stok): before the books start with a movement, afterwards as Penyesuaian stok "stok
lama belum tercatat", which needs a harga pokok, so a new item without one gets no stock and the plan says so.
``plan`` writes nothing; ``apply`` does everything or nothing."""
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils.text import slugify

from .models import Product, ProductVariant, SkuAlias

MAX_ROWS = 5000

HEADERS = {
    "product_id": ("kodeproduk", "productid", "idproduk", "ettitleproductid"),
    "name": ("namaproduk", "productname", "nama", "judulproduk", "producttitle"),
    "parent_sku": ("skuinduk", "parentsku", "skuproduk", "productsku"),
    "variation": ("namavariasi", "variationname", "variasi", "variation", "nilaivariasi", "variationvalue",
        "variationvalues", "namavarian"),
    "var1": ("varianuntukvariasi1", "variasi1", "variation1", "nilaivariasi1", "variationvalue1", "opsivariasi1"),
    "var2": ("varianuntukvariasi2", "variasi2", "variation2", "nilaivariasi2", "variationvalue2", "opsivariasi2"),
    "sku": ("sku", "sellersku", "skupenjual", "nomorreferensisku", "skuvariasi", "kodesku", "referensisku"),
    "price": ("harga", "price", "hargajual", "retailprice", "hargaproduk", "hargasatuan", "hargaasli"),
    "stock": ("stok", "stock", "quantity", "kuantitas", "jumlahstok", "stoktersedia", "availablestock",
        "totalstock"),
    "weight": ("berat", "beratgram", "weight", "weightg", "beratproduk", "packageweight"),
}
SIZE_WORDS = {"xxs", "xs", "s", "m", "l", "xl", "xxl", "xxxl", "2xl", "3xl", "4xl", "5xl", "allsize", "freesize",
    "onesize", "all size", "free size"}
DEFAULT_VARIAN = "Standar"
ONE_SIZE = "All Size"


class ImportError_(ValueError):
    pass


def _norm(text):
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _number(text):
    """A price or quantity cell as a Decimal, or None when it is not a number (a heading, an instruction)."""
    value = re.sub(r"(?i)rp|idr|\s", "", str(text or ""))
    if not value:
        return None
    if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d+)?", value):
        value = value.replace(".", "")
    elif re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", value):
        value = value.replace(",", "")
    try:
        number = Decimal(value.replace(",", "."))
    except InvalidOperation:
        return None
    return number if number >= 0 else None


def placeholder(name, variation):
    """The code the marketplace order parsers give a line without a SKU (``parsers/shopee._sku``)."""
    return f"[Tanpa SKU: {f'{name} {variation}'.strip()[:47]}]"


def _looks_like_size(text):
    low = text.strip().lower()
    return low in SIZE_WORDS or bool(re.fullmatch(r"\d{1,3}([.,]\d)?(\s?(cm|mm|eu|us|uk))?", low)) \
        or bool(re.fullmatch(r"(eu|us|uk)\s?\d{1,3}([.,]\d)?", low))


def split_variation(text, second=""):
    """``(varian, size)`` of a variation: ``"Hitam,41"`` → (Hitam, 41); ``"41"`` → (Standar, 41); ``"Hitam"`` →
    (Hitam, All Size). ``second`` is a separate Variasi 2 column."""
    first = " ".join(str(text or "").split())
    second = " ".join(str(second or "").split())
    if second:
        return (first or DEFAULT_VARIAN)[:80], second[:40]
    parts = [part.strip() for part in re.split(r"[,;|]", first) if part.strip()]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return (DEFAULT_VARIAN, parts[0][:40]) if _looks_like_size(parts[0]) else (parts[0][:80], ONE_SIZE)
    return " ".join(parts[:-1])[:80], parts[-1][:40]


@dataclass
class Size:
    varian: str
    size: str
    sku: str
    price: Decimal
    stock: int | None
    code: str                     # what the order files call it when there is no SKU
    variant: ProductVariant | None = None
    note: str = ""


@dataclass
class Planned:
    number: int                   # first row of the product in the file
    name: str
    sku: str
    price: Decimal
    stock: int | None = None      # a product without variations
    weight: int | None = None
    code: str = ""
    sizes: list = field(default_factory=list)
    product: Product | None = None
    errors: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    @property
    def action(self):
        return "error" if self.errors else ("update" if self.product else "create")

    @property
    def new_sizes(self):
        return [size for size in self.sizes if size.variant is None]


def read(rows):
    """Rows of the file (lists of cells) → the products in it, in file order: ``[dict]`` with name, sku, price,
    stock, weight, number and ``rows`` (each variation's dict). Raises ImportError_ when no header row is found."""
    head_at, index = None, {}
    for position, row in enumerate(rows[:15]):
        names = {}
        for column, cell in enumerate(row):
            names.setdefault(_norm(cell), column)
        found = {}
        for key, options in HEADERS.items():
            option = next((o for o in options if o in names), None)
            if option is not None:
                found[key] = names[option]
        if ("name" in found or "product_id" in found) and ("price" in found or "sku" in found) and \
                len(found) > len(index):
            head_at, index = position, found
    if head_at is None:
        raise ImportError_("Judul kolom tidak ditemukan. File harus punya kolom Nama Produk dan Harga (atau SKU), "
            "seperti file Ubah massal Shopee atau file edit massal TikTok Shop.")

    def cell(row, key):
        column = index.get(key)
        return str(row[column]).strip() if column is not None and column < len(row) and row[column] is not None \
            else ""

    products, current, skipped = [], None, 0
    for number, row in enumerate(rows[head_at + 1:], start=head_at + 2):
        if not any(str(value or "").strip() for value in row):
            continue
        price, stock = _number(cell(row, "price")), _number(cell(row, "stock"))
        sku = cell(row, "sku")
        if price is None and not (sku and stock is not None):
            skipped += 1    # a heading, a machine key or an instruction row
            continue
        pid, name = cell(row, "product_id"), cell(row, "name")
        same = current is not None and ((pid and pid == current["pid"]) or (not pid and name and
            name == current["name"]) or (not pid and not name))
        if not same:
            if not name:
                raise ImportError_(f"Baris {number}: Nama Produk kosong.")
            current = {"pid": pid, "name": name[:160], "parent_sku": cell(row, "parent_sku"), "number": number,
                "weight": _number(cell(row, "weight")), "rows": []}
            products.append(current)
        variation = cell(row, "variation")
        varian, size = split_variation(cell(row, "var1") or variation, cell(row, "var2"))
        current["rows"].append({"number": number, "varian": varian, "size": size, "sku": sku[:80],
            "price": price, "stock": int(stock) if stock is not None else None,
            "code": placeholder(current["name"], variation or " ".join(filter(None, (cell(row, "var1"),
                cell(row, "var2")))))})
    if not products:
        raise ImportError_("Tidak ada produk di bawah judul kolom.")
    if sum(len(p["rows"]) for p in products) > MAX_ROWS:
        raise ImportError_(f"Maksimal {MAX_ROWS:,} baris per impor.".replace(",", "."))
    return products, skipped


def _code(text):
    return re.sub(r"[^A-Z0-9]+", "", (text or "").upper())


def plan(store, products):
    """What the import would do, without writing: ``[Planned]``."""
    from apps.accounting.stock_adjustments import books_started
    started = books_started(store)
    catalog = Product.objects.filter(store=store)
    by_sku = {p.sku.lower(): p for p in catalog.exclude(sku="")}
    by_name = {}
    for product in catalog.filter(is_active=True):
        by_name.setdefault(product.name.strip().lower(), []).append(product)
    sizes_by_sku = {v.sku.lower(): v for v in ProductVariant.objects.filter(product__store=store).exclude(sku="")
        .select_related("product")}
    seen, out = {}, []
    for row in products:
        lines = row["rows"]
        has_variations = any(line["size"] for line in lines)
        prices = [line["price"] for line in lines if line["price"] is not None]
        planned = Planned(number=row["number"], name=row["name"], sku=row["parent_sku"][:80],
            price=min(prices) if prices else Decimal(0),
            weight=int(row["weight"]) if row["weight"] is not None else None)
        if not has_variations:
            line = lines[0]
            planned.sku = (line["sku"] or planned.sku)[:80]
            planned.stock, planned.code = line["stock"], line["code"]
            if len(lines) > 1:
                planned.notes.append(f"{len(lines)} baris tanpa variasi: hanya baris pertama yang dipakai.")
        product = None
        if planned.sku:
            product = by_sku.get(planned.sku.lower())
            if product is None and planned.sku.lower() in sizes_by_sku and not has_variations:
                planned.errors.append(f"SKU {planned.sku} sudah dipakai ukuran produk "
                    f"{sizes_by_sku[planned.sku.lower()].product.name}.")
        if product is None and has_variations:
            owners = {sizes_by_sku[line["sku"].lower()].product for line in lines
                if line["sku"] and line["sku"].lower() in sizes_by_sku}
            if len(owners) == 1:
                product = owners.pop()
            elif len(owners) > 1:
                planned.errors.append("Ukuran di file ini milik beberapa produk berbeda di katalog.")
        if product is None and not planned.errors:
            named = by_name.get(planned.name.strip().lower(), [])
            if len(named) == 1:
                product = named[0]
            elif len(named) > 1:
                planned.errors.append(f"Ada {len(named)} produk bernama “{planned.name}”; isi SKU Induk di file.")
        planned.product = product
        if has_variations:
            _plan_sizes(planned, lines, product, sizes_by_sku, started)
        elif product is not None and product.variants.filter(is_active=True).exists():
            planned.errors.append("Produk ini punya ukuran di katalog, tetapi baris di file tanpa variasi.")
        elif product is None and planned.stock and started:
            planned.notes.append("Stok tidak diisi: pembukuan sudah berjalan dan harga pokok belum ada. "
                "Isi stok lewat Terima barang atau Kelola stok.")
        for code in [planned.sku] + [size.sku for size in planned.sizes if size.variant is None]:
            if code:
                if code.lower() in seen and seen[code.lower()] is not planned:
                    planned.errors.append(f"SKU {code} muncul di dua produk di file ini.")
                seen[code.lower()] = planned
        out.append(planned)
    return out


def _plan_sizes(planned, lines, product, sizes_by_sku, started):
    if product is not None and not product.variants.exists():
        held = sum(level.on_hand for level in product.inventory_levels.all())
        if held:
            planned.errors.append(f"Produk ini punya stok {held} tanpa ukuran. Pindahkan dulu lewat Gabung jadi "
                "varian, atau impor tanpa variasi.")
            return
    existing = {}
    if product is not None:
        for variant in product.variants.select_related("group"):
            existing[(variant.group.name.lower() if variant.group_id else "", (variant.size or "").lower())] = variant
    taken = set()
    for line in lines:
        if not line["size"]:
            planned.errors.append(f"Baris {line['number']}: variasi kosong di produk yang punya variasi.")
            continue
        key = (line["varian"].lower(), line["size"].lower())
        if key in taken:
            planned.errors.append(f"Baris {line['number']}: {line['varian']} / {line['size']} tertulis dua kali.")
            continue
        taken.add(key)
        variant = None
        if line["sku"] and line["sku"].lower() in sizes_by_sku:
            variant = sizes_by_sku[line["sku"].lower()]
            if product is None or variant.product_id != product.pk:
                planned.errors.append(f"Baris {line['number']}: SKU {line['sku']} sudah dipakai produk "
                    f"{variant.product.name}.")
                continue
        variant = variant or existing.get(key)
        size = Size(varian=line["varian"], size=line["size"], sku=line["sku"], code=line["code"],
            price=line["price"] if line["price"] is not None else planned.price, stock=line["stock"],
            variant=variant)
        if variant is None and size.stock and started:
            size.note = "stok tidak diisi (harga pokok belum ada)"
        planned.sizes.append(size)
    if any(size.note for size in planned.sizes):
        planned.notes.append("Stok ukuran baru tidak diisi: pembukuan sudah berjalan dan harga pokok belum ada. "
            "Isi stok lewat Terima barang atau Kelola stok.")


def summary(plans):
    return {"create": sum(p.action == "create" for p in plans), "update": sum(p.action == "update" for p in plans),
        "error": sum(p.action == "error" for p in plans),
        "sizes": sum(len(p.new_sizes) for p in plans if p.action != "error")}


def _slug(store, name):
    base = (slugify(name) or "produk")[:44]
    slug, n = base, 2
    while Product.objects.filter(store=store, slug=slug).exists():
        slug, n = f"{base}-{n}", n + 1
    return slug


def _free_sku(store, wanted):
    from django.core.exceptions import ValidationError

    from .models import ensure_store_sku_available
    stem, n = wanted[:76], 2
    candidate = stem
    while True:
        try:
            ensure_store_sku_available(store.id, candidate)
            return candidate
        except ValidationError:
            candidate, n = f"{stem}-{n}", n + 1


@transaction.atomic
def apply(store, plans, *, actor=None):
    """Make and update every planned product, or nothing. Returns ``{"created", "updated", "sizes"}``."""
    from apps.accounting.stock_adjustments import AdjustmentError, books_started, set_quantity
    from apps.billing.plans import product_limit_error
    from apps.catalog.models import InventoryLevel
    from apps.orders.stock import default_warehouse

    from . import variant_groups
    bad = next((p for p in plans if p.errors), None)
    if bad:
        raise ImportError_(f"{bad.name}: {bad.errors[0]}")
    new = sum(p.product is None for p in plans)
    limit = product_limit_error(store, Product.objects.filter(store=store, is_active=True).count() + new)
    if limit:
        raise ImportError_(limit)
    started = books_started(store)
    warehouse = default_warehouse(store)
    counts = {"created": 0, "updated": 0, "sizes": 0}

    def stock(level=None, variant=None, quantity=None):
        if not quantity or started:
            return
        try:
            set_quantity(store, new_quantity=quantity, level=level, variant=variant, reason="opening",
                notes="Impor produk dari marketplace", actor=actor)
        except AdjustmentError as error:
            raise ImportError_(str(error)) from error

    for planned in plans:
        product = planned.product
        if product is None:
            sku = _free_sku(store, planned.sku or _code(planned.name)[:20] or "PRD")
            product = Product.objects.create(store=store, name=planned.name, slug=_slug(store, planned.name),
                sku=sku, price=planned.price, is_active=True,
                **({"weight_grams": planned.weight} if planned.weight else {}))
            counts["created"] += 1
            if not planned.sizes:
                level, _ = InventoryLevel.objects.get_or_create(warehouse=warehouse, product=product,
                    defaults={"on_hand": 0})
                stock(level=level, quantity=planned.stock)
                _alias(store, planned.code, product, None, planned_sku=planned.sku)
        else:
            if not planned.sizes and planned.price and product.price != planned.price:
                product.price = planned.price
                product.save(update_fields=["price"])
            counts["updated"] += 1
        if planned.sizes:
            _apply_sizes(store, product, planned, variant_groups, stock, counts)
    if actor is not None:
        from apps.shops.models import AuditLog
        AuditLog.objects.create(store=store, actor=actor, action="products.marketplace_imported",
            object_type="Product", object_id="bulk", details=counts)
    return counts


def _apply_sizes(store, product, planned, variant_groups, stock, counts):
    groups = {group.name.lower(): group for group in product.variant_groups.all()}
    for size in planned.sizes:
        variant = size.variant
        if variant is None:
            group = groups.get(size.varian.lower())
            if group is None:
                group = variant_groups.create_group(product, name=size.varian, sizes=[size.size], price=size.price)
                groups[size.varian.lower()] = group
                made = list(group.sizes.all())
            else:
                made = variant_groups._add_sizes(group, [size.size], size.price)
            variant = made[0]
            if size.sku and size.sku.lower() != variant.sku.lower():
                variant.sku = _free_sku(store, size.sku)
                variant.save(update_fields=["sku"])
            counts["sizes"] += 1
            if not size.note:
                stock(variant=variant, quantity=size.stock)
            _alias(store, size.code, product, variant, planned_sku=size.sku)
        elif size.price is not None and variant.price != size.price:
            variant.price = size.price
            variant.save(update_fields=["price"])
    prices = [size.price for size in planned.sizes if size.price]
    if prices and product.price != min(prices):
        product.price = min(prices)
        product.save(update_fields=["price"])


def _alias(store, code, product, variant, *, planned_sku):
    """A row without a SKU: remember what the order files will call it, so their sales find this item."""
    if planned_sku or not code:
        return
    SkuAlias.objects.update_or_create(store=store, alias=code.lower(),
        defaults={"product": product, "variant": variant})
