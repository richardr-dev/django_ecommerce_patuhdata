import csv
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.text import slugify

from apps.billing.plans import product_limit_error
from apps.catalog.models import (
    InventoryLevel,
    Product,
    ProductVariant,
    Warehouse,
    _lock_store,
)
from apps.shops.models import AuditLog, Store
from apps.shops.tabular import RowProblems
from apps.shops.tenancy import store_url

from .models import InventoryMovement, ShippingMethod


def _setup_store(request):
    stores = (Store.objects.filter(owner=request.user) |
        Store.objects.filter(staff_members__user=request.user)).distinct().order_by("name")
    requested = str(request.GET.get("store") or request.POST.get("store") or "").strip()
    if requested.isdigit() and stores.filter(id=requested).exists():
        request.session["merchant_store_id"] = int(requested)
    store = stores.filter(id=request.session.get("merchant_store_id")).first() or stores.first()
    if not store:
        raise Http404
    role = "admin" if store.owner_id == request.user.id else store.staff_members.get(user=request.user).role
    if role not in {"admin", "manager", "ops"}:
        raise Http404
    request.session["merchant_store_id"] = store.id
    from apps.shops import rls
    rls.narrow(store)
    return store, stores, role


MAX_IMPORT_ROWS = 10000
MAX_IMPORT_BYTES = 10 * 1024 * 1024
BULK_BATCH_SIZE = 500


# Column names a catalogue export may use (ours, Indonesian, Accurate's item list) → our field.
HEADER_ALIASES = {
    "name": ("name", "nama", "nama produk", "nama barang", "item name", "item description", "product name"),
    # The model code of a product with sizes (Shopee "SKU Induk"): rows sharing it are one product, each row one size.
    "parent_sku": ("parent_sku", "sku_induk", "sku induk", "kode induk", "parent sku", "sku produk induk"),
    "sku": ("sku", "kode", "kode barang", "kode produk", "item no", "item no.", "no. barang", "seller sku"),
    "price": ("price", "harga", "harga jual", "unit price", "unitprice", "sales price"),
    "stock": ("stock", "stok", "qty", "quantity", "kuantitas", "jumlah"),
    "category": ("category", "kategori", "item category", "kategori barang"),
    "description": ("description", "deskripsi", "keterangan"),
    "weight_grams": ("weight_grams", "berat", "berat (gram)", "weight", "berat gram"),
    "image_url": ("image_url", "foto", "url foto", "gambar", "image"),
    "cost_price": ("cost_price", "harga pokok", "harga modal", "hpp", "unit cost", "cost", "harga beli"),
    # The general mitra price (shown as "Harga mitra"); a mitra's own list still wins (settlements.pricing).
    "ab_shop_price": ("harga_mitra", "harga mitra", "partner_price", "mitra price", "harga reseller", "ab_shop_price"),
    "length_cm": ("length_cm", "panjang", "panjang (cm)", "length", "p (cm)"),
    "width_cm": ("width_cm", "lebar", "lebar (cm)", "width", "l (cm)"),
    "height_cm": ("height_cm", "tinggi", "tinggi (cm)", "height", "t (cm)"),
    "dimensions": ("dimensions", "dimensi", "dimensi (cm)", "ukuran paket", "p x l x t", "pxlxt"),
    "brand": ("brand", "merek", "merk"),
    "barcode": ("barcode", "kode barcode", "ean", "upc"),
    "color": ("color", "colour", "warna"),
    "size": ("size", "ukuran"),
    "material": ("material", "bahan"),
    # Aktif / Nonaktif (the product list's CSV writes it); without the column an imported row is switched on.
    "is_active": ("status", "is_active", "aktif"),
}
HEADER_ALIASES.update({
    "condition": ("condition", "kondisi", "kondisi produk"),
    "model_number": ("model_number", "model", "no. artikel", "nomor artikel", "kode model"),
    "min_order": ("min_order", "minimal pembelian", "min. pembelian", "min order", "minimum pembelian"),
    "max_order": ("max_order", "maksimal pembelian", "maks. pembelian", "max order", "batas pembelian"),
    "country_of_origin": ("country_of_origin", "negara asal", "asal negara", "country of origin"),
    "warranty_type": ("warranty_type", "jenis garansi", "tipe garansi"),
    "warranty_months": ("warranty_months", "masa garansi (bulan)", "masa garansi", "garansi (bulan)"),
    "shelf_life_days": ("shelf_life_days", "masa simpan (hari)", "masa simpan", "masa kedaluwarsa (hari)"),
    "bpom_number": ("bpom_number", "no. bpom", "nomor bpom", "bpom"),
    "halal_number": ("halal_number", "no. sertifikat halal", "sertifikat halal", "no. halal", "halal"),
    "sni_number": ("sni_number", "no. sni", "nomor sni", "sni"),
    "dangerous_goods": ("dangerous_goods", "barang berbahaya", "dangerous goods"),
    "insurance_required": ("insurance_required", "wajib asuransi", "asuransi"),
    "showcase": ("showcase", "etalase", "etalase toko"),
    "video_url": ("video_url", "video", "link video", "url video"),
    "size_chart_url": ("size_chart_url", "tabel ukuran", "size chart", "link tabel ukuran"),
    "shopee_category": ("shopee_category", "kategori shopee"),
    "tokopedia_category": ("tokopedia_category", "kategori tokopedia", "kategori tiktok", "kategori tiktok shop"),
})
ATTRIBUTE_PREFIXES = ("atribut:", "atribut ", "attribute:")
TEXT_FIELDS = ("brand", "barcode", "color", "size", "material", "model_number", "country_of_origin", "bpom_number",
    "halal_number", "sni_number", "showcase", "shopee_category", "tokopedia_category")
URL_FIELDS = ("video_url", "size_chart_url")
SMALL_NUMBERS = ("min_order", "max_order", "warranty_months", "shelf_life_days")
# Words a sheet may use for a choice → the stored code.
CHOICE_WORDS = {
    "condition": {"baru": "new", "new": "new", "bekas": "used", "used": "used", "second": "used"},
    "warranty_type": {"tidak ada": "", "tidak": "", "tanpa garansi": "", "-": "", "toko": "shop",
        "garansi toko": "shop", "shop": "shop", "seller": "shop", "distributor": "distributor",
        "garansi distributor": "distributor", "resmi": "manufacturer", "produsen": "manufacturer",
        "garansi resmi": "manufacturer", "garansi resmi produsen": "manufacturer", "manufacturer": "manufacturer",
        "internasional": "international", "garansi internasional": "international", "international": "international"},
    "dangerous_goods": {"tidak": "", "tidak berbahaya": "", "-": "", "baterai": "battery", "battery": "battery",
        "mengandung baterai": "battery", "cairan": "liquid", "liquid": "liquid", "mudah terbakar": "flammable",
        "flammable": "flammable", "magnet": "magnet", "mengandung magnet": "magnet"},
}
MARKETPLACE_COLUMNS = ("condition", "model_number", "min_order", "max_order", "country_of_origin", "warranty_type",
    "warranty_months", "shelf_life_days", "bpom_number", "halal_number", "sni_number", "dangerous_goods",
    "insurance_required", "showcase", "video_url", "size_chart_url", "shopee_category", "tokopedia_category")
YES = {"ya", "yes", "y", "1", "true", "wajib"}
NO = {"tidak", "no", "n", "0", "false", "-"}
KEYS = (("sku", "SKU"), ("name", "Nama produk"))


def normalise_headers(rows):
    """Rows keyed by our field names, whatever names the file used for them (first match wins). Columns named
    "Atribut: Garansi" become ``{"attributes": {"Garansi": value}}``."""
    out = []
    for row in rows:
        clean = {}
        for target, names in HEADER_ALIASES.items():
            found = next((name for name in names if name in row), None)
            if found is not None:
                clean[target] = row[found]
        extra = {}
        for header, value in row.items():
            prefix = next((p for p in ATTRIBUTE_PREFIXES if header.startswith(p)), None)
            if prefix and header[len(prefix):].strip() and (value or "").strip():
                extra[header[len(prefix):].strip().title()[:60]] = value.strip()[:200]
        if extra:
            clean["attributes"] = extra
        out.append(clean)
    return out


def _dimensions(text):
    """"30x20x12", "30 × 20 × 12 cm", "30*20*12" → (30, 20, 12); None when unreadable."""
    import re
    parts = re.split(r"\s*[x×*]\s*", re.sub(r"(?i)\s*cm\s*$", "", (text or "").strip().lower()))
    if len(parts) != 3:
        return None
    try:
        return tuple(round(float(part.replace(",", "."))) for part in parts)
    except ValueError:
        return None


def _number(text, kind):
    text = (text or "").strip()
    text = text.removesuffix(".0")          # spreadsheets write 99000.0
    if not text:
        return None
    return int(text) if kind is int else Decimal(text)


class ImportProblems(RowProblems):
    """The product import's list of rows to fix (``tabular.RowProblems``)."""

    def __init__(self, problems):
        super().__init__(problems)
        if len(problems) > self.SHOWN:
            self.args = (self.args[0].rstrip(".") + " (tekan Periksa dulu untuk daftar lengkap).",)


def parse_import_rows(rows, *, key="sku"):
    """Validate every row before touching the database, so a bad row fails fast.

    ``key`` is what identifies a product: its SKU (the default), or its name (to give products made by hand
    their SKU, or rename nothing and only refresh prices). A blank cell means "keep what the product has";
    a new product needs a name, a SKU and a price."""
    parsed, seen, problems = [], {}, []
    for number, row in enumerate(rows, 2):
        try:
            parsed.append(_import_row(number, row, key, seen))
        except ValueError as error:
            problems.append(str(error))
    if problems:
        raise ImportProblems(problems)
    return parsed


# What each number column means, said beside its template title in a message.
NUMBER_LABELS = {"price": "harga jual", "cost_price": "harga pokok", "ab_shop_price": "harga mitra", "stock": "stok", "weight_grams": "berat gram",
                 "length_cm": "panjang cm", "width_cm": "lebar cm", "height_cm": "tinggi cm"}


def _cell_number(row, col, kind, number):
    """A number cell read as people type it ("55000", "55.000", "Rp 55.000", "55.000,50"); None when empty.
    Raises a message naming the column, what was there and how to write it."""
    from apps.channels.parsing import ChannelImportError, parse_amount
    text = str(row.get(col) or "").strip().removesuffix(".0")
    if not text:
        return None
    label = f"{col} ({NUMBER_LABELS[col]})"
    try:
        value = parse_amount(text)
    except (ChannelImportError, InvalidOperation, ValueError):
        raise ValueError(f"Baris {number}: {label} “{text}” bukan angka. Tulis angkanya saja, mis. "
            f"{'55000 atau 55.000' if kind is Decimal else '12'}.") from None
    if kind is int:
        if value != value.to_integral_value():
            raise ValueError(f"Baris {number}: {label} “{text}” harus bilangan bulat, mis. 12.")
        return int(value)
    return value


def _import_row(number, row, key, seen):
    """One catalogue row read and checked; raises ValueError naming the row and the column to fix."""
    name, sku = (row.get("name") or "").strip(), (row.get("sku") or "").strip()[:80]
    parent = (row.get("parent_sku") or "").strip()[:80]
    # A row whose sku_induk differs from its own SKU is one size of that product: always matched by its SKU.
    is_variant = bool(parent) and parent.lower() != sku.lower()
    if is_variant and not sku:
        raise ValueError(f"Baris {number}: isi sku untuk varian ini (sku_induk {parent}). Setiap warna × ukuran "
            "punya SKU sendiri.")
    by_sku = key == "sku" or is_variant
    ident = sku.lower() if by_sku else name.lower()
    if not ident:
        raise ValueError(f"Baris {number}: kolom {'sku' if key == 'sku' else 'name'} kosong. Isi "
            f"{'SKU barang' if key == 'sku' else 'nama produk'} (kunci impor: {dict(KEYS)[key]}), atau hapus baris ini "
            "bila memang kosong.")
    if (by_sku, ident) in seen:
        raise ValueError(f"Baris {number}: {'SKU ' + sku if by_sku else 'nama ' + name} sudah muncul di "
            f"baris {seen[(by_sku, ident)]}.")
    seen[(by_sku, ident)] = number
    price = _cell_number(row, "price", Decimal, number)
    stock = _cell_number(row, "stock", int, number)
    weight = _cell_number(row, "weight_grams", int, number)
    cost = _cell_number(row, "cost_price", Decimal, number)
    partner = _cell_number(row, "ab_shop_price", Decimal, number)
    dims = [_cell_number(row, name, int, number) for name in ("length_cm", "width_cm", "height_cm")]
    combined = (row.get("dimensions") or "").strip()
    if combined:
        parsed_dims = _dimensions(combined)
        if parsed_dims is None:
            raise ValueError(f"Baris {number}: dimensi “{combined}” tidak terbaca (pakai P x L x T, mis. 30x20x12).")
        dims = [dims[i] if dims[i] is not None else parsed_dims[i] for i in range(3)]
    numbers = [value for value in (price, stock, weight, cost, partner, *dims) if value is not None]
    if any(not Decimal(value).is_finite() or value < 0 for value in numbers):
        raise ValueError(f"Baris {number}: harga, stok, berat dan dimensi tidak boleh minus.")
    if max(price or 0, cost or 0, partner or 0) >= 10 ** 12:
        raise ValueError(f"Baris {number}: harga jual, harga pokok atau harga mitra terlalu besar; "
            "periksa jumlah angka nolnya.")
    extra = {}
    for col in SMALL_NUMBERS:
        text = (row.get(col) or "").strip().removesuffix(".0")
        if text:
            if not text.isdigit() or int(text) > 32000:
                raise ValueError(f"Baris {number}: {col} “{text}” harus angka bulat.")
            extra[col] = int(text)
    for col, words in CHOICE_WORDS.items():
        text = (row.get(col) or "").strip().lower()
        if text:
            if text not in words:
                raise ValueError(f"Baris {number}: isi {col} “{row[col]}” tidak dikenali "
                    f"(pilihan: {', '.join(sorted({w for w in words if w != '-'}))}).")
            extra[col] = words[text] or None   # None: set back to "none" (kept apart from a blank cell)
    status = (row.get("is_active") or "").strip().lower()
    if status:
        if status not in YES | NO | {"aktif", "nonaktif", "non-aktif", "tidak aktif", "active", "inactive"}:
            raise ValueError(f"Baris {number}: status “{status}” harus Aktif atau Nonaktif.")
        extra["is_active"] = status in YES | {"aktif", "active"}
    insured = (row.get("insurance_required") or "").strip().lower()
    if insured:
        if insured not in YES | NO:
            raise ValueError(f"Baris {number}: wajib asuransi “{insured}” harus Ya atau Tidak.")
        extra["insurance_required"] = insured in YES
    for col in URL_FIELDS:
        link = (row.get(col) or "").strip()
        if link:
            if not link.startswith(("http://", "https://")):
                raise ValueError(f"Baris {number}: {col} harus berupa link (http…).")
            extra[col] = link[:300]
    if extra.get("min_order") is not None and extra.get("max_order") and extra["max_order"] < extra["min_order"]:
        raise ValueError(f"Baris {number}: maksimal pembelian lebih kecil dari minimal pembelian.")
    values = {"name": name[:160], "price": price, "weight_grams": weight,
        "description": (row.get("description") or "").strip(),
        "image_url": (row.get("image_url") or "").strip()[:200], "cost_price": cost, "ab_shop_price": partner,
        "length_cm": dims[0], "width_cm": dims[1], "height_cm": dims[2],
        **{field: (row.get(field) or "").strip()[:160 if field.endswith("category") else 80] for field in TEXT_FIELDS}}
    return {"number": number, "sku": sku, "key": sku if key == "sku" else ident, "stock": stock,
        "parent": parent if parent.lower() != sku.lower() else "", "is_parent": bool(parent) and not is_variant,
        "varian": " ".join((row.get("color") or "").split())[:80], "size": " ".join((row.get("size") or "").split()
            ).upper()[:20], "attributes": row.get("attributes") or {},
        "category": (row.get("category") or "").strip(),
        # A blank cell keeps what the product already has.
        "values": {**{field: value for field, value in values.items() if value not in (None, "")},
            **{field: ("" if value is None else value) for field, value in extra.items()}}}


@dataclass
class PlannedRow:
    number: int
    sku: str
    name: str
    action: str                     # "create", "update" or "error"
    product: object = None
    error: str = ""
    changes: list = field(default_factory=list)
    variant: object = None          # a size row: the size it updates (None: a new size)
    parent_sku: str = ""            # a size row: its product's SKU induk
    varian: str = ""                # a size row: its varian (colour / model)
    size: str = ""
    fold: object = None             # a size row whose SKU is still a product of its own: folded in (variant_merge)


def split_rows(store, parsed):
    """``(product rows, size rows)``. A row with a ``sku_induk`` other than its own SKU is a size of that product; a
    row without one whose SKU is already a size's SKU updates that size (price, cost, stock by its own SKU)."""
    sizes = {variant.sku.lower(): variant for variant in ProductVariant.objects.filter(product__store=store)
        .select_related("product")}
    products, variants = [], []
    for row in parsed:
        if row["parent"]:
            variants.append(row)
        elif row["sku"] and row["sku"].lower() in sizes and not row["is_parent"]:
            variants.append({**row, "parent": sizes[row["sku"].lower()].product.sku})
        else:
            products.append(row)
    return products, variants


def plan_import(store, parsed, *, key="sku"):
    """What the import would do to each row, without writing: ``[PlannedRow]`` in file order."""
    products, variants = split_rows(store, parsed)
    plans = {p.number: p for p in _plan_products(store, products, key=key)}
    plans.update({p.number: p for p in plan_variants(store, products, variants, plans)})
    return [plans[row["number"]] for row in parsed]


def _plan_products(store, parsed, *, key="sku"):
    """The product rows (no size rows): ``[PlannedRow]``."""
    products = Product.objects.filter(store=store)
    by_sku = {p.sku: p for p in products.exclude(sku="")}
    by_name = {}
    for product in products:
        by_name.setdefault(product.name.strip().lower(), []).append(product)
    variant_skus = set(ProductVariant.objects.filter(product__store=store).exclude(sku="")
        .values_list("sku", flat=True))
    out = []
    for row in parsed:
        values, sku = row["values"], row["sku"]
        planned = PlannedRow(number=row["number"], sku=sku, name=values.get("name", ""), action="create")
        if key == "sku":
            planned.product = by_sku.get(sku)
        else:
            matches = by_name.get(row["key"], [])
            if len(matches) > 1:
                planned.action, planned.error = "error", f"{len(matches)} produk bernama “{planned.name}”; pakai kunci SKU"
            planned.product = matches[0] if len(matches) == 1 else None
        product = planned.product
        if planned.action != "error":
            if row["is_parent"] and row["stock"] is not None:
                planned.action, planned.error = "error", (f"{sku} adalah SKU induk: stok diisi di baris tiap ukuran, "
                    "kosongkan kolom stock di baris ini")
            elif sku and sku in variant_skus:
                planned.action, planned.error = "error", f"SKU {sku} sudah dipakai varian produk"
            elif sku and key == "name" and by_sku.get(sku) not in (None, product):
                planned.action, planned.error = "error", f"SKU {sku} sudah dipakai produk {by_sku[sku].name}"
            elif product is None and not (values.get("name") and sku and "price" in values):
                planned.action, planned.error = "error", "produk baru perlu name, sku, dan price"
            elif product is not None:
                planned.action = "update"
                planned.name = planned.name or product.name
                planned.changes = [label for field, label in (("name", "nama"), ("price", "harga"),
                    ("cost_price", "harga pokok"), ("ab_shop_price", "harga mitra"), ("description", "deskripsi"), ("weight_grams", "berat"),
                    ("image_url", "foto"), ("brand", "merek"), ("barcode", "barcode"), ("color", "warna"),
                    ("size", "ukuran"), ("material", "bahan"), ("condition", "kondisi"), ("model_number", "model"),
                    ("min_order", "min. beli"), ("max_order", "maks. beli"), ("country_of_origin", "negara asal"),
                    ("warranty_type", "garansi"), ("warranty_months", "masa garansi"), ("shelf_life_days", "masa simpan"),
                    ("bpom_number", "BPOM"), ("halal_number", "halal"), ("sni_number", "SNI"),
                    ("dangerous_goods", "barang berbahaya"), ("insurance_required", "asuransi"), ("showcase", "etalase"),
                    ("video_url", "video"), ("size_chart_url", "tabel ukuran"), ("shopee_category", "kategori Shopee"),
                    ("tokopedia_category", "kategori Tokopedia"), ("is_active", "status")) if field in values and values[field] != getattr(product, field)]
                if any(name in values and values[name] != getattr(product, name)
                        for name in ("length_cm", "width_cm", "height_cm")):
                    planned.changes.append("dimensi")
                if any((product.attributes or {}).get(key) != value for key, value in row["attributes"].items()):
                    planned.changes.append("atribut")
                if key == "name" and sku and sku != product.sku:
                    planned.changes.append("SKU")
                if row["category"]:
                    planned.changes.append("kategori")
                if row["stock"] is not None:
                    planned.changes.append("stok")
        out.append(planned)
    return out


# Fields a size row gives its size, never the product (a new product made from size rows takes the rest).
SIZE_FIELDS = ("price", "cost_price", "ab_shop_price", "barcode", "weight_grams")
SIZE_ONLY = ("color", "size", "barcode", "cost_price", "ab_shop_price", "is_active")


def _parent_problem(product):
    """Why ``product`` cannot take sizes from the file, or ""."""
    from apps.catalog.models import ProductUnit
    if product.is_digital:
        return f"{product.sku} produk digital: tidak memakai varian"
    if ProductUnit.objects.filter(product=product, is_active=True).exists():
        return f"{product.sku} punya satuan lain (dus, lusin): tidak bisa punya varian"
    if not product.variants.exists():
        held = sum(level.on_hand for level in product.inventory_levels.all())
        if held:
            return (f"produk {product.sku} masih punya stok {held} tanpa ukuran. Pindahkan dulu ke ukurannya lewat "
                "Stok & Produk › Gabung jadi varian, atau nolkan lewat Penyesuaian stok")
    return ""


def _main_warehouse(store):
    return Warehouse.objects.filter(store=store, code="MAIN").first()


def plan_variants(store, products, variants, product_plans=None):
    """The size rows (``split_rows``): each is one SKU of the product named by its ``sku_induk``, matched by its
    own SKU, else by varian (color) + size, else new. A SKU that is still a product of its own (each size kept as a
    separate product) is folded into the SKU induk with its stock and history (``variant_merge``). Writes nothing:
    ``[PlannedRow]``."""
    if not variants:
        return []
    from apps.accounting.stock_adjustments import books_started
    from apps.catalog.marketplace_products import DEFAULT_VARIAN, ONE_SIZE
    from apps.catalog.variant_merge import _problems as merge_problems
    from apps.orders.variant_stock import at
    started, main = books_started(store), _main_warehouse(store)
    catalog = {p.sku.lower(): p for p in Product.objects.filter(store=store).exclude(sku="")}
    sizes = {v.sku.lower(): v for v in ProductVariant.objects.filter(product__store=store)
        .select_related("product", "group")}
    in_file = {row["sku"].lower(): row for row in products if row["sku"]}
    groups = {}
    for row in variants:
        groups.setdefault(row["parent"].lower(), []).append(row)
    out = []
    for parent_key, rows in groups.items():
        parent_sku, product, head = rows[0]["parent"], catalog.get(parent_key), in_file.get(parent_key)
        first_name = next((r["values"]["name"] for r in rows if r["values"].get("name")), "")
        problem = ""
        if parent_key in sizes:
            problem = f"sku_induk {parent_sku} adalah SKU ukuran produk {sizes[parent_key].product.name}"
        elif product is not None:
            problem = _parent_problem(product)
        elif head is None and not first_name:
            problem = f"produk {parent_sku} baru: isi name"
        elif head is None and not any("price" in r["values"] for r in rows):
            problem = f"produk {parent_sku} baru: isi price"
        parent_name = product.name if product else ((head or {}).get("values", {}).get("name") or first_name)
        parent_cost = (head or {}).get("values", {}).get("cost_price") or (product.cost_price if product else None)
        existing = {}
        if product is not None:
            for variant in product.variants.select_related("group"):
                existing[((variant.group.name if variant.group_id else "").lower(), variant.size.lower())] = variant
        taken = {}
        for row in rows:
            sku, values = row["sku"], row["values"]
            variant = sizes.get(sku.lower())
            varian = row["varian"] or (variant.group.name if variant and variant.group_id else DEFAULT_VARIAN)
            size = row["size"] or ((variant.size if variant else "") or ONE_SIZE)
            planned = PlannedRow(number=row["number"], sku=sku, name=f"{parent_name} · {varian} / {size}",
                action="create", product=product, parent_sku=parent_sku, varian=varian, size=size)
            out.append(planned)
            if problem:
                planned.action, planned.error = "error", problem
                continue
            if variant is not None and (product is None or variant.product_id != product.pk):
                planned.action, planned.error = "error", f"SKU {sku} sudah dipakai ukuran produk {variant.product.name}"
                continue
            fold = catalog.get(sku.lower()) if variant is None else None
            if fold is not None:
                problems = merge_problems(fold)
                if problems:
                    planned.action, planned.error = "error", (f"SKU {sku} masih produk sendiri ({fold.name}) dan belum "
                        f"bisa digabung jadi varian {parent_sku}: {', '.join(problems)}")
                    continue
            elif variant is None and sku.lower() in in_file:
                planned.action, planned.error = "error", (f"SKU {sku} juga ada sebagai baris produk di file ini. SKU "
                    "ukuran harus berbeda dari SKU produk / SKU induk")
                continue
            pair = (varian.lower(), size.lower())
            if fold is not None and pair in existing:
                planned.action, planned.error = "error", (f"{parent_sku} sudah punya {varian} / {size} "
                    f"(SKU {existing[pair].sku}); SKU {sku} tidak bisa ditambahkan untuk ukuran yang sama")
                continue
            if variant is None and fold is None and pair in existing:
                variant = existing[pair]
                planned.changes.append(f"SKU {variant.sku} → {sku}")
            if pair in taken:
                planned.action, planned.error = "error", (f"{varian} / {size} sudah ada di baris {taken[pair]}: isi "
                    "kolom color (warna) dan size (ukuran) yang berbeda untuk setiap SKU")
                continue
            taken[pair] = row["number"]
            planned.variant, planned.fold = variant, fold
            stock_now = 0
            if fold is not None:
                planned.action = "update"
                planned.changes.append(f"produk {fold.name} digabung jadi varian ini (stok & riwayat ikut)")
                level = fold.inventory_levels.filter(warehouse=main).first() if main else None
                stock_now = level.on_hand if level else 0
                variant = None
            elif variant is not None:
                planned.action = "update"
                planned.changes += [label for name, label in (("price", "harga"), ("cost_price", "harga pokok"),
                    ("ab_shop_price", "harga mitra"), ("barcode", "barcode"), ("weight_grams", "berat")) if name in values
                    and values[name] != getattr(variant, name)]
                stock_now = at(variant, main) if main else variant.stock
            else:
                planned.changes.append("ukuran baru")
            if row["stock"] is not None and row["stock"] != stock_now:
                planned.changes.append("stok")
                cost = (values.get("cost_price") or (variant.cost_price if variant else None)
                    or (fold.cost_price if fold else None) or parent_cost)
                if started and not cost:
                    planned.action, planned.error = "error", ("isi cost_price (harga pokok): pembukuan sudah berjalan, "
                        "jadi stok dibukukan ke Persediaan dengan harga pokoknya")
    return out


@transaction.atomic
def apply_variants(store, products, variants, plans, *, warehouse, categories, actor=None, report=None):
    """Make or update every size row (``plan_variants`` found no error). A product named only by its size rows is
    made from the first of them; its sizes take their price, cost, barcode, weight and stock at ``warehouse``."""
    from django.core.exceptions import ValidationError

    from apps.accounting.stock_adjustments import AdjustmentError, set_quantity
    from apps.catalog import variant_groups, variant_merge
    from apps.catalog.models import VariantGroup
    from apps.orders.variant_stock import at
    report = report if report is not None else {}
    for key in ("parents_created", "variants_created", "variants_updated", "folded"):
        report.setdefault(key, 0)
    groups = {}
    for row in variants:
        groups.setdefault(row["parent"].lower(), []).append(row)
    for parent_key, rows in groups.items():
        product = Product.objects.filter(store=store, sku__iexact=parent_key).first()
        made_here = product is None
        folding = [row for row in rows if plans[row["number"]].fold is not None]
        if folding:
            # Sizes kept as products of their own become this product's sizes: stock moves without a journal,
            # history stays on the old product, marketplace mappings follow (Gabung jadi varian).
            first = next((r for r in rows if r["values"].get("name")), rows[0])
            try:
                product = variant_merge.merge(store, [(plans[r["number"]].fold,
                    f"{plans[r['number']].varian} / {plans[r['number']].size}") for r in folding], parent=product,
                    parent_name=first["values"].get("name", ""), parent_sku=rows[0]["parent"], actor=actor)
            except variant_merge.MergeError as error:
                raise ValueError(f"Baris {folding[0]['number']}: {error}") from error
            if made_here:
                report["parents_created"] += 1
                if first["category"]:
                    product.category = categories.get(first["category"])
                    product.save(update_fields=["category"])
            groups_here = {group.name.lower(): group for group in product.variant_groups.all()}
            for row in folding:
                plan = plans[row["number"]]
                group = groups_here.get(plan.varian.lower())
                if group is None:
                    position = (product.variant_groups.order_by("-position").values_list("position", flat=True)
                        .first() or 0) + 1
                    group = groups_here[plan.varian.lower()] = VariantGroup.objects.create(product=product,
                        name=plan.varian, sku="", position=position)
                variant = product.variants.get(sku__iexact=row["sku"])
                variant.group, variant.name = group, f"{group.name} / {plan.size}"[:160]
                variant.attributes = variant_groups._attributes(group, plan.size)
                variant.save(update_fields=["group", "name", "attributes"])
                plan.variant = variant
                report["folded"] += 1
            made_here = False
        if made_here:
            first = next(r for r in rows if r["values"].get("name"))
            values = {k: v for k, v in first["values"].items() if k not in SIZE_ONLY}
            values["price"] = min(r["values"]["price"] for r in rows if "price" in r["values"])
            base = slugify(values["name"])[:45] or "produk"
            slug, n = base, 2
            while Product.objects.filter(store=store, slug=slug).exists():
                slug, n = f"{base}-{n}", n + 1
            product = Product.objects.create(store=store, sku=rows[0]["parent"], slug=slug, is_active=True,
                attributes=first["attributes"], category=categories.get(first["category"]) if first["category"]
                else None, **values)
            report["parents_created"] += 1
        cache = {group.name.lower(): group for group in product.variant_groups.all()}
        for row in rows:
            plan, values = plans[row["number"]], row["values"]
            try:
                variant = ProductVariant.objects.get(pk=plan.variant.pk) if plan.variant is not None else None
                if plan.fold is not None:
                    report["variants_updated"] -= 1    # counted as folded, not as an update
                if variant is None:
                    group = cache.get(plan.varian.lower())
                    if group is None:
                        group = variant_groups.create_group(product, name=plan.varian, sizes=[plan.size],
                            size_skus={plan.size: row["sku"]}, price=values.get("price"))
                        cache[plan.varian.lower()] = group
                        variant = group.sizes.get(sku=variant_groups.clean_sku(row["sku"]))
                    else:
                        variant = variant_groups._add_sizes(group, [plan.size], values.get("price"),
                            {plan.size: row["sku"]})[0]
                    report["variants_created"] += 1
                else:
                    report["variants_updated"] += 1
                if variant.sku != row["sku"]:          # the SKU exactly as the file writes it (marketplace's own)
                    variant.sku = row["sku"]
                    variant.save()
                changed = [name for name in SIZE_FIELDS if name in values and getattr(variant, name) != values[name]]
                if "cost_price" in changed:
                    report.setdefault("revalued", [])
                    report["revalued"] += _revalue(store, row["number"], Product.objects.get(pk=product.pk),
                        values["cost_price"], actor, variant=variant)
                for name in changed:
                    setattr(variant, name, values[name])
                if changed:
                    variant.save(update_fields=changed)
                if row["stock"] is not None:
                    variant.refresh_from_db()
                    now = at(variant, warehouse)
                    set_quantity(store, new_quantity=row["stock"], variant=variant, warehouse=warehouse,
                        reason="opening" if row["stock"] > now else "correction", notes="Impor produk",
                        actor=actor)
            except variant_groups.VariantGroupError as error:
                raise ValueError(f"Baris {row['number']}: {error}") from error
            except AdjustmentError as error:
                raise ValueError(f"Baris {row['number']}: {error}") from error
            except ValidationError as error:
                raise ValueError(f"Baris {row['number']}: {'; '.join(error.messages)}") from error
        if made_here:
            prices = [v.price for v in product.variants.all() if v.price is not None]
            if prices and product.price != min(prices):
                product.price = min(prices)
                product.save(update_fields=["price"])
    return report


def import_summary(plans):
    return {"create": sum(p.action == "create" for p in plans), "update": sum(p.action == "update" for p in plans),
        "unchanged": sum(p.action == "update" and not p.changes for p in plans),
        "error": sum(p.action == "error" for p in plans)}


def _revalue(store, number, product, cost, actor, variant=None):
    """Penyesuaian "koreksi" for a harga pokok an import changes (``stock_adjustments.revalue_cost``): the product
    itself, or each active size that follows the product's cost; refused with the row number."""
    from apps.accounting.stock_adjustments import AdjustmentError, revalue_cost
    try:
        if variant is not None:
            return revalue_cost(store, product=product, variant=variant, new_cost=cost, actor=actor)
        sizes = [v for v in product.variants.filter(is_active=True) if v.cost_price is None]
        if product.variants.filter(is_active=True).exists():
            return [doc for v in sizes for doc in revalue_cost(store, product=product, variant=v, new_cost=cost,
                actor=actor)]
        return revalue_cost(store, product=product, new_cost=cost, actor=actor)
    except AdjustmentError as error:
        raise ValueError(f"Baris {number}: harga pokok tidak bisa diubah lewat impor: {error}") from error


@transaction.atomic
def import_products(store, parsed, *, actor=None, key="sku", report=None):
    """Add or update products, matched by SKU (``key="sku"``) or by name, with a fixed number of queries per
    batch rather than per row, then the size rows (``sku_induk``, ``apply_variants``). Refuses the whole file when
    any row cannot be applied (``plan_import``). The store row lock serialises this with Product.save()'s SKU
    uniqueness check. ``report`` (a dict) gets the size counts."""
    _lock_store(store.id)
    every_plan = plan_import(store, parsed, key=key)
    bad = next((p for p in every_plan if p.action == "error"), None)
    if bad:
        raise ValueError(f"Baris {bad.number}: {bad.error}.")
    all_rows = parsed
    parsed, variant_rows = split_rows(store, all_rows)
    by_number = {p.number: p for p in every_plan}
    plans = [by_number[row["number"]] for row in parsed]
    parent_keys = {row["parent"].lower() for row in variant_rows}
    known = {sku.lower() for sku in Product.objects.filter(store=store).values_list("sku", flat=True)}
    new_parents = len(parent_keys - known - {row["sku"].lower() for row in parsed})
    new_count = sum(p.action == "create" for p in plans) + new_parents
    # Imported rows are saved active, so they all count toward the plan's product limit.
    touched = [p.product.pk for p in plans if p.product is not None]
    limit_error = product_limit_error(store, new_count + len(touched) + Product.objects.filter(
        store=store, is_active=True).exclude(pk__in=touched).count())
    if limit_error:
        raise ValueError(limit_error)
    warehouse, _ = Warehouse.objects.get_or_create(store=store, code="MAIN",
        defaults={"name": "Gudang Utama", "priority": 10})

    from apps.catalog.categories import ensure_paths
    categories = ensure_paths(store, [row["category"] for row in all_rows])

    taken_slugs = set(Product.objects.filter(store=store).values_list("slug", flat=True))
    to_create, to_update, product_of, new_costs = [], [], {}, []
    for row, planned in zip(parsed, plans, strict=True):
        values = dict(row["values"])
        if row["category"]:
            values["category"] = categories.get(row["category"])
        product = planned.product
        if product is not None:
            if values.get("cost_price") is not None and values["cost_price"] != product.cost_price:
                new_costs.append((row["number"], product.pk, values["cost_price"]))
            for name, value in values.items():
                setattr(product, name, value)
            if row["attributes"]:
                product.attributes = {**(product.attributes or {}), **row["attributes"]}
            if row["sku"]:
                product.sku = row["sku"]
            if "is_active" not in values:
                product.is_active = True
            to_update.append(product)
            product_of[row["number"]] = product
            continue
        base_slug = slugify(values["name"])[:45] or slugify(row["sku"])[:45] or "product"
        candidate, suffix = base_slug, 2
        while candidate in taken_slugs:
            candidate, suffix = f"{base_slug}-{suffix}", suffix + 1
        taken_slugs.add(candidate)
        values.setdefault("is_active", True)
        product = Product(store=store, sku=row["sku"], slug=candidate, attributes=row["attributes"], **values)
        to_create.append(product)
    # Only the columns the file filled: fewer columns keep the batches large (SQLite caps the parameters).
    used = {name for row in parsed for name in row["values"]} | {"sku", "is_active"}
    if any(row["category"] for row in parsed):
        used.add("category")
    if any(row["attributes"] for row in parsed):
        used.add("attributes")
    # A new harga pokok for an item still holding stock once the books run is re-valued by a Penyesuaian stok,
    # like the product page (never a silent edit of the moving average), before the new figure is saved.
    report = report if report is not None else {}
    report.setdefault("revalued", [])
    for number, product_id, cost in new_costs:
        report["revalued"] += _revalue(store, number, Product.objects.get(pk=product_id), cost, actor)
    if to_update:
        Product.objects.bulk_update(to_update, sorted(used), batch_size=BULK_BATCH_SIZE)
    Product.objects.bulk_create(to_create, batch_size=BULK_BATCH_SIZE)
    created_ids = dict(Product.objects.filter(store=store, sku__in=[p.sku for p in to_create])
        .values_list("sku", "id"))
    product_ids = {}
    for row, planned in zip(parsed, plans, strict=True):
        product_ids[row["number"]] = (product_of[row["number"]].pk if planned.product is not None
            else created_ids[row["sku"]])

    levels = {level.product_id: level for level in InventoryLevel.objects.select_for_update()
        .filter(warehouse=warehouse, product_id__in=product_ids.values())}
    now, new_levels, changed_levels, before = timezone.now(), [], [], {}
    actions = {p.number: p.action for p in plans}
    for row in parsed:
        product_id = product_ids[row["number"]]
        level = levels.get(product_id)
        if row["is_parent"] or row["sku"].lower() in parent_keys:
            continue                     # a SKU induk holds no stock: its sizes do
        if level is None:
            if row["stock"] is None and actions[row["number"]] == "update":
                continue                 # an existing product with a blank stock cell keeps its stock
            before[product_id] = 0
            new_levels.append(InventoryLevel(warehouse=warehouse, product_id=product_id,
                on_hand=row["stock"] or 0))
        elif row["stock"] is not None:
            before[product_id] = level.on_hand
            level.on_hand, level.updated_at = max(row["stock"], level.reserved), now
            changed_levels.append(level)
    InventoryLevel.objects.bulk_create(new_levels, batch_size=BULK_BATCH_SIZE)
    InventoryLevel.objects.bulk_update(changed_levels, ["on_hand", "updated_at"],
        batch_size=BULK_BATCH_SIZE)
    # Every stock change leaves a movement (the movement ledger must replay every level), like a
    # manual edit on Kelola stok. Before the books start that is all (Saldo awal books the stock);
    # afterwards the changes are Penyesuaian stok documents booked to Persediaan, so the import
    # cannot put the shelf and the books apart.
    from apps.accounting import stock_adjustments
    changed = [level for level in InventoryLevel.objects.filter(warehouse=warehouse, product_id__in=before)
        .select_related("product") if level.on_hand != before[level.product_id]]
    sources = {}
    if changed and stock_adjustments.books_started(store):
        for reason, sign in (("opening", 1), ("correction", -1)):
            picked = [level for level in changed if sign * (level.on_hand - before[level.product_id]) > 0]
            if picked:
                document = stock_adjustments.book_moved(store, warehouse=warehouse, reason=reason, actor=actor,
                    notes="Impor produk (CSV)", lines=[{"product": level.product,
                        "quantity": level.on_hand - before[level.product_id]} for level in picked])
                sources.update({level.pk: str(document.pk) for level in picked})
    movements = [InventoryMovement(store=store, inventory_level=level, kind="adjust",
            quantity=abs(level.on_hand - before[level.product_id]), reason="Impor produk (CSV)",
            actor=actor, previous_on_hand=before[level.product_id], new_on_hand=level.on_hand,
            previous_reserved=level.reserved, new_reserved=level.reserved,
            source_type="stock_adjustment" if level.pk in sources else "product_import",
            source_id=sources.get(level.pk, ""), unit_cost=level.product.cost_price)
        for level in changed]
    InventoryMovement.objects.bulk_create(movements, batch_size=BULK_BATCH_SIZE)
    report = report if report is not None else {}
    apply_variants(store, parsed, variant_rows, by_number, warehouse=warehouse, categories=categories, actor=actor,
        report=report)
    return len(to_create) + report["parents_created"], len(to_update)



def create_store_defaults(store):
    """The main warehouse and a flat-rate shipping method a store needs before its first sale."""
    _warehouse, warehouse_created = Warehouse.objects.get_or_create(store=store, code="MAIN",
        defaults={"name": "Gudang Utama", "priority": 10, "is_active": True})
    _shipping, shipping_created = ShippingMethod.objects.get_or_create(store=store, code="reguler",
        defaults={"name": "Pengiriman Reguler", "provider": "manual", "flat_rate": 15000,
            "eta": "2–4 hari kerja", "is_active": True})
    return warehouse_created, shipping_created


@login_required(login_url="/login/")
def merchant_quick_defaults(request):
    if request.method != "POST":
        raise Http404
    store, _, _ = _setup_store(request)
    with transaction.atomic():
        warehouse_created, shipping_created = create_store_defaults(store)
        AuditLog.objects.create(store=store, actor=request.user, action="store.quick_defaults_created",
            object_type="Store", object_id=str(store.id), details={"warehouse": warehouse_created,
                "shipping": shipping_created})
    created = sum((warehouse_created, shipping_created))
    messages.success(request, f"Setup operasional siap. {created} data bawaan dibuat.")
    return redirect("merchant-settings")


@login_required(login_url="/login/")
def merchant_product_import_template(request):
    from apps.orders.views import _require_roles, _staff_store
    from apps.shops import import_templates
    from apps.shops.permissions import roles
    template = import_templates.TEMPLATES["products"]
    _require_roles(request, _staff_store(request), roles(template.permission))
    return import_templates.download(template, as_csv=request.GET.get("format") == "csv")


def _read_import(upload, key):
    """``(parsed, rows)`` from an uploaded catalogue; raises ValueError with the message to show."""
    if not upload:
        raise ValueError("Pilih file CSV atau Excel terlebih dahulu.")
    if upload.size > MAX_IMPORT_BYTES:
        raise ValueError("Ukuran file maksimal 10 MB.")
    from apps.shops.tabular import read_rows
    headers, rows = read_rows(upload, max_rows=MAX_IMPORT_ROWS)
    rows = normalise_headers(rows)
    found = {target for target, names in HEADER_ALIASES.items() if set(names) & set(headers)}
    need = {"sku"} if key == "sku" else {"name"}
    if not need <= found or not ({"name", "sku"} & found):
        raise ValueError(f"Kolom {'sku' if key == 'sku' else 'name'} tidak ditemukan. Gunakan template yang bisa "
            "diunduh di halaman ini (nama kolom Indonesia juga dikenali).")
    return parse_import_rows(rows, key=key), rows


@login_required(login_url="/login/")
def merchant_product_import(request):
    store, stores, role = _setup_store(request)
    key = (request.POST or request.GET).get("key", "sku")
    key = key if key in dict(KEYS) else "sku"
    context = {"merchant_store": store, "merchant_stores": stores, "merchant_role": role,
        "merchant_store_url": store_url(store), "keys": KEYS, "key": key}
    if request.method == "POST":
        try:
            parsed, rows = _read_import(request.FILES.get("file"), key)
            if request.POST.get("action") == "preview":
                plans = plan_import(store, parsed, key=key)
                context.update(plans=plans[:300], more=max(0, len(plans) - 300), summary=import_summary(plans))
                return render(request, "merchant/_product_import_preview.html", context)
            report = {}
            with transaction.atomic():
                created, updated = import_products(store, parsed, actor=request.user, key=key, report=report)
                revalued = [doc.number for doc in report.pop("revalued", [])]
                if revalued:
                    report["revalued"] = ", ".join(revalued)
                AuditLog.objects.create(store=store, actor=request.user, action="products.csv_imported",
                    object_type="Product", object_id="bulk", details={"created": created,
                        "updated": updated, "rows": len(rows), "key": key, **report})
            sizes = (f" Varian (SKU per warna × ukuran): {report['variants_created']} baru, "
                f"{report['variants_updated']} diperbarui." if report.get("variants_created")
                or report.get("variants_updated") else "")
            if revalued:
                sizes += (" Harga pokok barang yang masih ada stoknya dinilai ulang lewat Penyesuaian stok "
                    + ", ".join(revalued) + " (koreksi).")
            messages.success(request, f"Impor selesai: {created} produk dibuat, {updated} diperbarui.{sizes}")
            return redirect("merchant-entity-list", section="products")
        except (UnicodeDecodeError, csv.Error, ValueError) as error:
            if request.POST.get("action") == "preview":
                context["error"] = str(error)
                context["problems"] = getattr(error, "problems", None)
                return render(request, "merchant/_product_import_preview.html", context)
            messages.error(request, str(error))
    return render(request, "merchant/product_import.html", context)
