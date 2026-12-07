"""Buat banyak invoice: many sales invoices in one go, every one through ``create_sales_invoice``, so they
price, tax, take stock and post exactly like an invoice made on the form.

Two ways in, one plan:

- **Paste from Excel**: one row per line, ``no. ref; pelanggan; tanggal; jatuh tempo; barang atau jasa; jumlah;
  harga; diskon; telepon; alamat; saluran; ongkir ditagih; ongkir dibayar; status; penjualan bersih`` (tab or ``;``). Rows that share a reference are one invoice; the reference is kept as the
  invoice's Referensi. "Barang atau jasa" is a product SKU (stock and HPP) or else the text of a service line.
  An empty price takes the customer's price list, else the product's price.
  "Saluran" naming a mitra (its name inside the text, e.g. "Shopee ABShop") records the sale under that mitra.
  "Ongkir ditagih" is charged to the buyer (4200); "ongkir dibayar" is the courier cost the company paid: an
  Expense (6700 Transportasi & ongkos kirim) from the account chosen on the page, one per invoice.
  "Status" ``retur`` marks a line that came back: the invoice is made as usual, then one credit note
  ("Barang diretur", restocked) for those lines on the invoice date, so the sale and its return are both on the
  books and the stock is back.
  "Penjualan bersih" (what the company keeps of the line): on a marketplace sale (Shopee, Tokopedia, TikTok,
  Lazada, not through a mitra) the invoice stays at the full price, is paid through the marketplace (Piutang
  marketplace 1300) and the difference is the marketplace's fee, booked with its ongkir by ``marketplace_costs``
  (6110 / 6700 against 1300), so revenue and PPN keluaran are on the full price. On any other sale it is a line
  discount. Other sales are left on credit, or paid at once into the account chosen on the page (``paid_account``).
- **The same lines to many customers** (a monthly fee, a rent): the lines once, the customers ticked.

``plan`` reads the input and prices every invoice without writing anything, naming what is wrong per invoice,
so the page can show a preview. ``create_all`` makes every planned invoice or none (one transaction: an
invoice that fails rolls back the ones before it, and the gapless numbers with them)."""
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_DOWN, Decimal

from django.db import transaction
from django.utils import timezone

from apps.accounting.ledger import LedgerError
from apps.accounting.opening_paste import parse_amount, parse_date
from apps.catalog.models import Product, ProductVariant
from apps.shops.models import Customer

from .credit_notes import CreditNoteError, create_credit_note
from .models import CreditNote, InvoicePayment
from .pricing import customer_price, due_date_for
from .sales import clean_lines, create_sales_invoice, from_inclusive, price_lines
from .services import InvoiceError, vat_for

ZERO = Decimal(0)
MAX_INVOICES = 300
HEADER_WORDS = {"no", "no.", "ref", "referensi", "no ref", "no. ref", "nomor", "kelompok"}
COLUMNS = ["No. ref", "Pelanggan", "Tanggal", "Jatuh tempo", "Barang (SKU) atau jasa", "Jumlah", "Harga",
    "Diskon", "Telepon", "Alamat", "Saluran", "Ongkir ditagih", "Ongkir dibayar", "Status", "Penjualan bersih",
    "Dari gudang"]
MARKETPLACES = {"shopee", "tokopedia", "tiktok_shop", "lazada"}
SHIPPING_COST_CATEGORY = "6700"   # Transportasi & ongkos kirim
# Order.channel for the words a sales sheet uses ("Shopee Toko Mitra", "Tokopedia", "TikTok"...).
CHANNEL_WORDS = (("shopee", "shopee"), ("tokopedia", "tokopedia"), ("tiktok", "tiktok_shop"), ("lazada", "lazada"),
    ("pos", "pos"), ("kasir", "pos"), ("web", "web"), ("tv", "tv"))


def channel_for(text):
    text = _squash(text)      # "Toko Pedia AB Shop" and "TVABShop" read like "Tokopedia" and "TV"
    return next((code for word, code in CHANNEL_WORDS if word in text), "manual")


class BatchError(InvoiceError):
    pass


@dataclass
class Planned:
    """One invoice to make. ``errors`` empty: it can be made."""
    key: str
    customer: Customer | None
    buyer_name: str
    issued_on: date
    due_date: date | None
    reference: str = ""
    lines: list = field(default_factory=list)
    rows: list = field(default_factory=list)       # source line numbers of a paste
    errors: list = field(default_factory=list)
    new_customer: bool = False
    subtotal: Decimal = ZERO
    tax: Decimal = ZERO
    total: Decimal = ZERO
    discount: Decimal = ZERO
    rounding: Decimal = ZERO
    shipping: Decimal = ZERO                       # ongkir charged to the buyer (4200, no PPN)
    shipping_cost: Decimal = ZERO                  # ongkir the company paid the courier (an Expense)
    partner: object = None                         # the mitra the sale went through
    channel_text: str = ""
    returned: list = field(default_factory=list)   # indexes of lines that came back (credit note)
    fees_seen: set = field(default_factory=set)    # (kind, amount) already counted from an item row
    returned_total: Decimal = ZERO                 # what the credit note will take off, PPN included
    inclusive: bool = False                        # prices typed with PPN in them
    phone: str = ""                                # optional: for a customer that is not in the CRM yet
    address: str = ""
    channel: str = "manual"
    existing: str = ""                             # number of the live invoice this No. Pesanan already has
    fee: Decimal = ZERO                            # marketplace cut (Penjualan less Penjualan bersih), a cost
    unknown: list = field(default_factory=list)    # codes that look like SKUs but are not in the catalog
    warehouse: object = None                       # "Barang dari gudang X": the location the goods leave from

    @property
    def marketplace(self):
        """Sold on a marketplace by the company itself: paid through the marketplace, its cut is a fee."""
        return self.channel in MARKETPLACES and self.partner is None

    @property
    def ok(self):
        return not self.errors


def find_customer(store, name):
    name = (name or "").strip()
    if not name:
        return None
    found = Customer.objects.filter(store=store)
    return (found.filter(name__iexact=name).first() or found.filter(company_name__iexact=name).first()
        or (found.filter(phone=name).first() if name.replace("+", "").isdigit() else None))


def _products(store, *, aliases=True):
    """``{sku: product or variant}``: a variant's SKU (or barcode) sells that size or colour. A ``SkuAlias`` the
    company saved (another system's code for the item) is found too, but never over a real SKU or barcode."""
    from apps.catalog.models import SkuAlias
    products = list(Product.objects.filter(store=store, is_active=True))
    found = {}
    if aliases:
        for alias in SkuAlias.objects.filter(store=store, product__is_active=True).select_related(
                "product", "variant"):
            found[alias.alias] = alias.variant or alias.product
    found.update({p.barcode.lower(): p for p in products if p.barcode})   # a product barcode scans like its SKU
    found.update({p.sku.lower(): p for p in products if p.sku})
    for variant in ProductVariant.objects.filter(product__store=store, product__is_active=True,
            is_active=True).select_related("product"):
        for code in (variant.barcode, variant.sku):
            if code:
                found[code.lower()] = variant
    return found


def _squash(text):
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


def warehouse_for(store, text, warehouses=None):
    """The active warehouse a remark names ("Gudang Abshop", "AB Shop", its code), else None."""
    from apps.catalog.models import Warehouse
    wanted = _squash(text).removeprefix("gudang").removeprefix("gdg")
    if len(wanted) < 2:
        return None
    if warehouses is None:
        warehouses = list(Warehouse.objects.filter(store=store, is_active=True))
    for warehouse in warehouses:
        names = {_squash(warehouse.name), _squash(warehouse.name).removeprefix("gudang"), _squash(warehouse.code)}
        if wanted in names or any(len(n) >= 3 and (n in wanted or wanted in n) for n in names):
            return warehouse
    return None


def _partners(store):
    from apps.settlements.models import ConsignmentPartner
    found = [(_squash(p.name), p) for p in ConsignmentPartner.objects.filter(store=store, is_active=True)]
    return sorted([item for item in found if len(item[0]) >= 3], key=lambda item: -len(item[0]))


def partner_for(partners, text):
    """The mitra whose name appears in a sales-channel text ("Shopee ABShop" → ABShop), longest name first."""
    squashed = _squash(text)
    return next((partner for name, partner in partners if name in squashed), None)


def _fee(text, label, planned, number):
    value = parse_amount(text)
    if value is None or value < 0:
        planned.errors.append(f"baris {number}: {label} “{text}” tidak terbaca")
        return ZERO
    return value


def _looks_like_sku(text):
    """One word with a digit or a joining mark in it (W2601-39, KBL01, KBL-Hitam): a product code, never a
    service's name ("Ongkir", "Jasa pasang rak")."""
    return (bool(text) and len(text) <= 60 and not any(ch.isspace() for ch in text)
        and any(ch.isdigit() or ch in "-_./" for ch in text))


def _line(text, qty, price, discount, *, products, customer):
    """One line from its typed cells: ``(line, error)``."""
    text = (text or "").strip()
    product, variant = products.get(text.lower()), None
    if isinstance(product, ProductVariant):
        product, variant = product.product, product
    elif product is not None and product.variants.filter(is_active=True).exists():
        return None, f"{product.sku} punya varian; tulis SKU variannya (ukuran/warna)"
    if (qty or "").strip().startswith("- ("):
        return None, f"Qty kosong di file {qty.strip()[2:]}: isi jumlahnya"
    qty_value = parse_amount(qty) if (qty or "").strip() else Decimal(1)
    if qty_value is None or qty_value <= 0:
        return None, f"jumlah “{qty}” tidak terbaca"
    if (price or "").strip():
        unit_price = parse_amount(price)
        if unit_price is None:
            return None, f"harga “{price}” tidak terbaca"
    elif product is not None:
        listed = customer_price(customer, product, variant)   # None: the list says nothing, sell at retail
        unit_price = Decimal(listed if listed is not None else (variant.effective_price if variant else product.price))
    else:
        return None, f"“{text}” bukan SKU produk; isi harganya untuk baris jasa"
    if product is None and _looks_like_sku(text):
        # A sales sheet always carries a price, so a mistyped or missing SKU would otherwise pass as a service
        # line: no stock out and no HPP. A service is named in words ("Jasa pasang"), not with a code.
        return None, (f"SKU “{text}” tidak ada di katalog. Tambahkan produknya (atau SKU variannya), "
            "atau tulis nama jasa dengan kata-kata")
    line_discount = parse_amount(discount) if (discount or "").strip() else ZERO
    if line_discount is None:
        return None, f"diskon “{discount}” tidak terbaca"
    return {"product": product, "variant": variant, "description": "" if product else text, "qty": qty_value,
        "unit_price": unit_price, "discount": line_discount}, ""


def _price(store, planned, *, inclusive):
    """Check the lines and work out the totals the invoice will have."""
    try:
        lines = clean_lines(planned.lines)
    except InvoiceError as error:
        planned.errors.append(str(error))
        return
    discount, rounding = ZERO, ZERO
    if inclusive:
        lines, discount, rounding = from_inclusive(store, lines, discount)
    planned.lines = lines
    planned.subtotal, planned.tax, total = price_lines(lines, discount, planned.shipping, store=store)
    planned.total = total + rounding
    planned.rounding, planned.discount, planned.inclusive = rounding, discount, inclusive
    if planned.returned:
        back = sum((_credit_price(line) * line["qty"] for i, line in enumerate(lines) if i in planned.returned), ZERO)
        planned.returned_total = back + (vat_for(store, back)[1] if planned.tax else ZERO)


def statuses_in(text):
    """The status column of every pasted row (the 14th cell), for the page's status table."""
    found = []
    for raw in (text or "").splitlines():
        if not raw.strip():
            continue
        cells = [c.strip() for c in (raw.split("\t") if "\t" in raw else raw.split(";"))]
        if cells and cells[0].lower() in HEADER_WORDS:
            continue
        found.append(cells[13] if len(cells) > 13 else "")
    return found


def parse_paste(store, text, *, inclusive=False, status_map=None):
    """Pasted rows → ``[Planned]`` in the order their references first appear. Each row's status becomes a
    sale, a return (invoiced, then credited back) or is left out: ``status_map`` (the person's choice per status
    text, ``status_choice.SHEET``) else the guess from the words."""
    from apps.catalog.models import Warehouse
    from apps.channels.status_choice import RETURN, SHEET_KIND, SKIP, resolve
    products, plans, order, partners = _products(store), {}, [], _partners(store)
    warehouses = list(Warehouse.objects.filter(store=store, is_active=True))
    for number, raw in enumerate((text or "").splitlines(), start=1):
        if not raw.strip():
            continue
        cells = [c.strip() for c in (raw.split("\t") if "\t" in raw else raw.split(";"))]
        if not order and cells and cells[0].lower() in HEADER_WORDS:
            continue
        cells += [""] * (16 - len(cells))
        ref, name, issued, due, item, qty, price, discount, phone, address, channel, ongkir, paid, status, net = cells[:15]
        kind = resolve(SHEET_KIND, status, status_map or {})
        if kind == SKIP:
            continue
        key = ref or f"baris-{number}"   # a row without a reference is an invoice of its own
        planned = plans.get(key)
        if planned is None:
            customer = find_customer(store, name) or (find_customer(store, phone) if phone else None)
            issued_on = parse_date(issued) if issued else timezone.localdate()
            planned = Planned(key=key, customer=customer, buyer_name=(customer.name if customer else name)[:120],
                issued_on=issued_on or timezone.localdate(), due_date=parse_date(due) if due else None,
                reference=ref[:100], new_customer=customer is None and bool(name),
                phone=phone[:30], address=address, channel=channel_for(channel),
                partner=partner_for(partners, channel), channel_text=channel[:100])
            if not name:
                planned.errors.append(f"baris {number}: nama pelanggan wajib")
            if issued and issued_on is None:
                planned.errors.append(f"baris {number}: tanggal “{issued}” tidak terbaca (pakai 31/12/2025)")
            if due and planned.due_date is None:
                planned.errors.append(f"baris {number}: jatuh tempo “{due}” tidak terbaca")
            if cells[15]:
                planned.warehouse = warehouse_for(store, cells[15], warehouses)
            plans[key] = planned
            order.append(key)
        elif name and name.lower() not in {planned.buyer_name.lower(), (planned.customer.company_name.lower()
                if planned.customer else "")}:
            planned.errors.append(f"baris {number}: pelanggan berbeda dari baris pertama ref {ref}")
        planned.rows.append(number)
        # A marketplace or hand-kept sheet repeats the order's ongkir on every item row of the same No. Pesanan:
        # the same amount again on an item row is that one ongkir, not a second one. A row with only an ongkir
        # (Accurate's expense rows) or a different amount still adds up.
        for cell, label, attr in ((ongkir, "ongkir", "shipping"), (paid, "ongkir dibayar", "shipping_cost")):
            if not cell:
                continue
            value = _fee(cell, label, planned, number)
            seen = (attr, value)
            if item and ref and seen in planned.fees_seen:
                continue
            if item:
                planned.fees_seen.add(seen)
            setattr(planned, attr, getattr(planned, attr) + value)
        if not item and (ongkir or paid):
            continue        # a row carrying only the ongkir of the invoice above
        if not item:
            planned.errors.append(f"baris {number}: isi barang (SKU) atau nama jasa")
            continue
        line, error = _line(item, qty, price, discount, products=products, customer=planned.customer)
        if not error and net:
            line["_net"] = _fee(net, "penjualan bersih", planned, number)
        if error:
            planned.errors.append(f"baris {number}: {error}")
            if item.strip().lower() not in products and _looks_like_sku(item.strip()):
                planned.unknown.append(item.strip())
        else:
            if kind == RETURN:
                planned.returned.append(len(planned.lines))
            planned.lines.append(line)
    found = [plans[key] for key in order]
    _finish(store, found, inclusive=inclusive)
    return found


def for_customers(store, customers, *, items, issued_on, due_date=None, reference="", inclusive=False):
    """The same lines (``[(text, qty, price, discount)]``) billed to each customer: ``[Planned]``. A product
    without a typed price is priced per customer (their price list)."""
    products = _products(store)
    found = []
    for customer in customers:
        planned = Planned(key=str(customer.pk), customer=customer, buyer_name=customer.name[:120],
            issued_on=issued_on, due_date=due_date, reference=reference[:100])
        for text, qty, price, discount in items:
            if not (text or "").strip():
                continue
            line, error = _line(text, qty, price, discount, products=products, customer=customer)
            if error:
                planned.errors.append(error)
            else:
                planned.lines.append(line)
        found.append(planned)
    _finish(store, found, inclusive=inclusive)
    return found


def _already_invoiced(store, plans):
    """A No. Pesanan that already has a live invoice (an earlier upload, an overlapping month, or the same
    marketplace order imported from its own file) is shown as "sudah ada" and left out, never invoiced twice."""
    from .models import Invoice
    refs = {p.reference for p in plans if p.reference}
    if not refs:
        return
    found = {}
    for number, ref in Invoice.objects.filter(store=store, order__external_order_id__in=refs).exclude(
            status=Invoice.STATUS_VOID).values_list("number", "order__external_order_id"):
        found.setdefault(ref, number)
    for planned in plans:
        planned.existing = found.get(planned.reference, "")


# ── Unknown SKUs: one list for the whole file, matched once and remembered (SkuAlias) ──

def unknown_skus(plans):
    """``[(code, rows)]`` of every unknown SKU in the plans, in the order first met."""
    counts = {}
    for planned in plans:
        for code in planned.unknown:
            counts[code] = counts.get(code, 0) + 1
    return list(counts.items())


def _squash_code(text):
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


def suggest_sku(code, catalog):
    """The catalog SKU an unknown code most likely means: the same letters and digits (``m2601 41`` ↔
    ``M2601-41``), else the longest catalog SKU the code starts with up to a separator (``M2601-41-Black`` →
    ``M2601-41``). "" when nothing fits."""
    squashed = _squash_code(code)
    lowered = code.lower()
    same = [sku for sku in catalog if _squash_code(sku) == squashed]
    if same:
        return same[0]
    starts = [sku for sku in catalog if lowered.startswith(sku) and lowered[len(sku):len(sku) + 1] in {"-", "_", " ",
        ".", "/"}]
    if starts:
        return max(starts, key=len)
    # The other way round: the book writes M2601-41 for the only catalog item M2601-41-Black.
    longer = [sku for sku in catalog if sku.startswith(lowered) and sku[len(lowered):len(lowered) + 1] in {"-", "_",
        " ", ".", "/"}]
    return longer[0] if len(longer) == 1 else ""


def catalog_codes(store):
    """``[(sku, label)]`` a code may be matched to: products without sizes, and every size."""
    out = []
    for product in Product.objects.filter(store=store, is_active=True).exclude(sku="").prefetch_related("variants"):
        sizes = [v for v in product.variants.all() if v.is_active and v.sku]
        if sizes:
            out.extend((v.sku, f"{product.name} · {v.name}") for v in sizes)
        else:
            out.append((product.sku, product.name))
    return sorted(out)


def unknown_rows(store, plans):
    """What the page shows: ``[{"code", "rows", "suggested"}]``."""
    found = unknown_skus(plans)
    if not found:
        return []
    shown = {sku.lower(): sku for sku, _label in catalog_codes(store)}
    return [{"code": code, "rows": rows, "suggested": shown.get(suggest_sku(code, list(shown)), "")}
        for code, rows in found]


def save_aliases(store, pairs, *, actor=None):
    """``pairs`` is ``[(unknown code, catalog SKU)]``; an empty SKU is skipped. Each code is remembered as that
    item's alias. Raises BatchError naming a SKU that is not in the catalog or a parent that has sizes."""
    from apps.catalog.models import SkuAlias
    real = _products(store, aliases=False)
    saved = 0
    for code, target in pairs:
        code, target = (code or "").strip(), (target or "").strip()
        if not code or not target:
            continue
        item = real.get(target.lower())
        if item is None:
            raise BatchError(f"SKU “{target}” tidak ada di katalog.")
        if isinstance(item, Product) and item.variants.filter(is_active=True).exists():
            raise BatchError(f"{item.sku} punya varian; pilih SKU ukurannya untuk “{code}”.")
        if code.lower() in real:
            continue    # it is a real SKU after all
        product, variant = (item.product, item) if isinstance(item, ProductVariant) else (item, None)
        SkuAlias.objects.update_or_create(store=store, alias=code.lower(),
            defaults={"product": product, "variant": variant})
        saved += 1
    if saved and actor is not None:
        from apps.shops.models import AuditLog
        AuditLog.objects.create(store=store, actor=actor, action="sku_alias.saved", object_type="SkuAlias",
            object_id="", details={"count": saved})
    return saved


# ── Stock for the whole file, checked in Periksa ──

def stock_check(store, plans, *, actor=None, warehouse=None):
    """The items the whole file sells beyond the shelf: ``{"short": [(label, sku, wanted, available)], "allowed"}``.
    When the person may not sell short, each invoice holding such an item gets an error, so nothing is made until
    stock is added (the same rule ``create_sales_invoice`` applies, seen before pressing Buat)."""
    from apps.orders.deficits import may_sell_short
    from apps.orders.inventory import stock_shortages

    from .sales import _variant_shortages, _wants
    live = [p for p in plans if p.ok and not p.existing]
    by_place = {}
    for planned in live:      # a sale "dari gudang X" is counted against X's shelf, the rest against the page's
        place = planned.warehouse or warehouse
        by_place.setdefault(place.pk if place else None, (place, []))[1].extend(
            line for line in planned.lines if line.get("product"))
    if not any(lines for _place, lines in by_place.values()):
        return {"short": [], "allowed": False}
    short_products, short_sizes = [], []
    for place, lines in by_place.values():
        if lines:
            short_products += stock_shortages(store, _wants(lines), place)
            short_sizes += _variant_shortages(lines, place)
    short = [(p.name, p.sku, wanted, available) for p, wanted, available in short_products] + [
        (str(v), v.sku, wanted, available) for v, wanted, available in short_sizes]
    allowed = bool(short) and may_sell_short(store, actor)
    if short and not allowed:
        product_ids = {p.pk for p, *_rest in short_products}
        variant_ids = {v.pk for v, *_rest in short_sizes}
        for planned in live:
            names = sorted({str(line["variant"]) if line.get("variant") else line["product"].name
                for line in planned.lines if line.get("product") and (
                    (line.get("variant") and line["variant"].pk in variant_ids)
                    or (not line.get("variant") and line["product"].pk in product_ids))})
            if names:
                planned.errors.append("stok tidak cukup untuk seluruh file: " + ", ".join(names))
    return {"short": short, "allowed": allowed}


def _split_net(planned):
    """Penjualan bersih per line: on a marketplace sale the cut is the marketplace's fee (lines that came back
    carry none); on any other sale it is taken off the line as a discount."""
    planned.fee = ZERO
    for index, line in enumerate(planned.lines):
        net = line.pop("_net", None)
        if net is None:
            continue
        gross = Decimal(line["qty"]) * Decimal(line["unit_price"]) - Decimal(line.get("discount") or 0)
        cut = max(gross - net, ZERO)
        if planned.marketplace:
            if index not in planned.returned:
                planned.fee += cut
        else:
            line["discount"] = Decimal(line.get("discount") or 0) + cut


def _finish(store, plans, *, inclusive):
    _already_invoiced(store, plans)
    for planned in plans:
        _split_net(planned)
        if not planned.lines and not planned.errors:
            planned.errors.append("tidak ada baris barang atau jasa")
        if planned.due_date is None and planned.customer is not None:
            planned.due_date = due_date_for(planned.customer, planned.issued_on)
        if planned.due_date and planned.due_date < planned.issued_on:
            planned.errors.append("jatuh tempo sebelum tanggal invoice")
        if not planned.errors:
            _price(store, planned, inclusive=inclusive)


def summary(plans):
    existing = [p for p in plans if p.existing]
    plans = [p for p in plans if not p.existing]
    good = [p for p in plans if p.ok]
    return {"count": len(plans), "ready": len(good), "bad": len(plans) - len(good), "existing": len(existing),
        "shipping_cost": sum((p.shipping_cost for p in good), ZERO),
        "marketplace": sum(1 for p in good if p.marketplace), "fees": sum((p.fee for p in good), ZERO),
        "marketplace_shipping": sum((p.shipping_cost for p in good if p.marketplace), ZERO),
        "returns": sum(1 for p in good if p.returned), "returned_total": sum((p.returned_total for p in good), ZERO),
        "total": sum((p.total for p in good), ZERO), "new_customers": sorted({p.buyer_name for p in plans
            if p.new_customer})}


@transaction.atomic
def create_all(store, plans, *, actor=None, warehouse=None, credit_check=True, cost_account=None, paid_account=None):
    """Make every planned invoice, or none: ``[Invoice]``. Raises ``BatchError`` naming the invoice that
    could not be made (stock short, credit limit, a closed period...). A customer not in the CRM yet is added
    by name. Every invoice is on credit (Piutang usaha) with its due date; receive the money afterwards.
    Ongkir the company paid becomes one Expense per invoice from ``cost_account`` (a ``BankAccount``; the main
    cash account when None), through the expense approval like any other.

    A marketplace sale (``Planned.marketplace``) is paid through the marketplace on its date (Piutang marketplace
    1300) and what the marketplace kept, its fee and the ongkir, is booked against 1300 instead of an expense paid
    from a bank; a return on it is taken off the payout. Any other sale is paid at once into ``paid_account`` (a
    ``BankAccount``) when one is given, a return refunded from it; else it stays on credit."""
    if plans and all(p.existing for p in plans):
        raise BatchError("Semua pesanan di daftar ini sudah punya invoice; tidak ada yang dibuat.")
    plans = [p for p in plans if not p.existing]
    if not plans:
        raise BatchError("Tidak ada invoice untuk dibuat.")
    if len(plans) > MAX_INVOICES:
        raise BatchError(f"Paling banyak {MAX_INVOICES} invoice sekali buat; bagi daftarnya.")
    bad = [p for p in plans if not p.ok]
    if bad:
        raise BatchError(f"{_label(bad[0])}: {bad[0].errors[0]}.")
    created, added = [], {}
    for planned in plans:
        customer = planned.customer or added.get(planned.buyer_name.lower())
        if customer is None:
            customer = Customer.objects.create(store=store, name=planned.buyer_name, address=planned.address,
                phone=planned.phone if not Customer.objects.filter(store=store, phone=planned.phone).exists() else "",
                status=Customer.STATUS_ACTIVE)
            added[planned.buyer_name.lower()] = customer
        planned.customer = customer
        notes = f"Saluran: {planned.channel_text}" if planned.partner and planned.channel_text else ""
        settled = planned.marketplace or paid_account is not None
        try:
            created.append(create_sales_invoice(store, lines=planned.lines, buyer_name=planned.buyer_name,
                customer=customer, company_name=customer.company_name, buyer_npwp=customer.npwp or "",
                phone=customer.phone or planned.phone or "-", address=customer.address or planned.address or "-",
                channel=planned.channel, issued_on=planned.issued_on,
                due_date=planned.due_date, on_credit=True, external_order_id=planned.reference,
                discount=planned.discount, shipping=planned.shipping, rounding=planned.rounding, warehouse=planned.warehouse or warehouse, actor=actor,
                credit_check=credit_check and not settled, prices_include_tax=planned.inclusive,
                partner=planned.partner, notes=notes))
            invoice = created[-1]
            if planned.marketplace:
                _settle(invoice, InvoicePayment.METHOD_MARKETPLACE, None, actor)
                from .marketplace_costs import record as record_cost
                record_cost(invoice, fee=planned.fee, shipping=planned.shipping_cost, actor=actor)
            else:
                if paid_account is not None:
                    _settle(invoice, InvoicePayment.METHOD_CASH if paid_account.kind == "cash"
                        else InvoicePayment.METHOD_TRANSFER, paid_account, actor)
                if planned.shipping_cost:
                    _shipping_expense(store, invoice, planned.shipping_cost, cost_account, actor)
            if planned.returned:
                if planned.marketplace:
                    excess, bank = CreditNote.EXCESS_PLATFORM, None
                elif paid_account is not None:
                    excess, bank = CreditNote.EXCESS_REFUND, paid_account
                else:
                    excess, bank = CreditNote.EXCESS_CREDIT, None
                _credit_returns(invoice, planned.returned, actor, excess_action=excess, bank_account=bank)
        except (InvoiceError, LedgerError, CreditNoteError) as error:
            raise BatchError(f"{_label(planned)}: {error}") from error
    return created


def _credit_price(line):
    """The unit price a returned line is credited at: what the buyer was charged per unit, after its discount."""
    qty = Decimal(line["qty"])
    net = qty * Decimal(line["unit_price"]) - Decimal(line.get("discount") or 0)
    return (net / qty).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def _settle(invoice, method, bank_account, actor):
    """The whole invoice paid on its own date: through the marketplace, or into ``bank_account``."""
    from .services import record_payment
    invoice.refresh_from_db()
    if invoice.amount_due > 0:
        record_payment(invoice, invoice.amount_due, invoice.issued_on, method, user=actor,
            bank_account=bank_account, note="Dibayar saat impor penjualan")


def _credit_returns(invoice, indexes, actor, *, excess_action=None, bank_account=None):
    """One credit note for the lines that came back, restocked, dated with the invoice."""
    items = list(invoice.items.order_by("id"))
    lines = [{"item": items[i], "quantity": items[i].quantity, "restock": bool(items[i].product_id),
        "unit_price": _credit_price({"qty": items[i].quantity, "unit_price": items[i].unit_price,
            "discount": items[i].discount})} for i in indexes]
    note = create_credit_note(invoice, lines=lines, issued_on=invoice.issued_on, reason="return",
        notes="Retur dari impor penjualan", actor=actor,
        excess_action=excess_action or CreditNote.EXCESS_CREDIT, bank_account=bank_account)
    if len(indexes) == len(items):   # everything came back: the order is a return, not a sale
        from apps.orders.models import Order, OrderStatusEvent
        Order.objects.filter(pk=invoice.order_id).update(status="returned")
        OrderStatusEvent.objects.create(order=invoice.order, status="returned",
            note=f"Diretur (nota kredit {note.number}, impor penjualan)")
    return note


def _shipping_expense(store, invoice, amount, cost_account, actor):
    from apps.accounting import approvals
    from apps.accounting.ledger import post_expense
    from apps.accounting.models import Expense
    from apps.shops.models import AuditLog

    expense = Expense.objects.create(store=store, date=invoice.issued_on, category=SHIPPING_COST_CATEGORY,
        description=f"Ongkir {invoice.number} · {invoice.buyer_name}"[:200], amount=amount,
        bank_account=cost_account, created_by=actor)
    if actor is not None and approvals.required(store, "expense", amount, actor):
        expense.approval_pending = True
        expense.save(update_fields=["approval_pending"])
        approvals.submit(store, "expense", amount, f"Biaya: ongkos kirim · {expense.description}",
            {"expense_id": expense.pk, "pph_kind": "", "pph_rate": ""}, actor, subject=expense)
    else:
        post_expense(expense)
    AuditLog.objects.create(store=store, actor=actor, action="expense.created", object_type="Expense",
        object_id=str(expense.pk), details={"amount": str(amount), "category": SHIPPING_COST_CATEGORY,
            "label": expense.description})
    return expense


def _label(planned):
    where = f"ref {planned.reference}" if planned.reference else (
        f"baris {planned.rows[0]}" if planned.rows else planned.buyer_name)
    return f"Invoice {where} ({planned.buyer_name})" if planned.reference or planned.rows else planned.buyer_name


# ── Large runs in the background (the web request has 60 seconds; an invoice takes ~0,2 s) ──

DIRECT_LIMIT = 40        # made at once in the request
CHUNK = 25               # invoices per transaction in the worker
MAX_JOB = 5000
STALE_AFTER = 120        # seconds without progress before another worker cycle takes a running job over


def queue(store, text, plans, *, options, actor=None):
    """Keep a large run for the worker. Every invoice needs its No. Pesanan / reference, so a run that stops can be
    finished by uploading the same file again (orders already invoiced are skipped)."""
    from .models import InvoiceBatchJob
    new = [p for p in plans if not p.existing]
    if len(plans) > MAX_JOB:
        raise BatchError(f"Paling banyak {MAX_JOB} invoice sekali unggah; bagi filenya.")
    if not new:
        raise BatchError("Semua pesanan di daftar ini sudah punya invoice; tidak ada yang dibuat.")
    if any(not p.reference for p in new):
        raise BatchError(f"Lebih dari {DIRECT_LIMIT} invoice diproses bertahap di latar belakang: isi No. Pesanan di "
            "setiap baris agar yang sudah dibuat bisa dilewati bila proses diulang.")
    bad = [p for p in new if not p.ok]
    if bad:
        raise BatchError(f"{_label(bad[0])}: {bad[0].errors[0]}.")
    return InvoiceBatchJob.objects.create(store=store, created_by=actor, rows=text, options=options,
        total=len(plans), skipped=len(plans) - len(new))


def _job_accounts(store, options):
    from apps.accounting.models import BankAccount
    from apps.catalog.models import Warehouse

    def pick(model, key):
        value = options.get(key)
        return model.objects.filter(store=store, pk=value).first() if value else None
    return {"warehouse": pick(Warehouse, "warehouse"), "cost_account": pick(BankAccount, "cost_account"),
        "paid_account": pick(BankAccount, "paid_account")}


def _run_job(job, deadline):
    import time

    from django.utils import timezone

    from .models import InvoiceBatchJob
    job.status = InvoiceBatchJob.RUNNING
    job.save(update_fields=["status", "updated_at"])
    options = job.options or {}
    plans = parse_paste(job.store, job.rows, inclusive=bool(options.get("inclusive")),
        status_map=options.get("status_map") or {})
    pending = [p for p in plans if not p.existing]
    accounts = _job_accounts(job.store, options)
    while pending and time.monotonic() < deadline:
        chunk, pending = pending[:CHUNK], pending[CHUNK:]
        try:
            made = create_all(job.store, chunk, actor=job.created_by, credit_check=options.get("credit_check", True),
                **accounts)
        except InvoiceError as error:
            job.status, job.error, job.finished_at = InvoiceBatchJob.FAILED, str(error)[:2000], timezone.now()
            job.save(update_fields=["status", "error", "finished_at", "updated_at"])
            return job
        job.made += len(made)
        job.first_number = job.first_number or made[0].number
        job.last_number = made[-1].number
        job.save(update_fields=["made", "first_number", "last_number", "updated_at"])
    if not pending:
        job.status, job.finished_at = InvoiceBatchJob.DONE, timezone.now()
        job.save(update_fields=["status", "finished_at", "updated_at"])
        if job.created_by_id:
            from apps.shops.models import AuditLog
            AuditLog.objects.create(store=job.store, actor=job.created_by, action="invoice.batch_done",
                object_type="InvoiceBatchJob", object_id=str(job.pk), details={"made": job.made, "mode": "batch"})
    return job


def run_jobs(*, seconds=45):
    """Worker step: carry queued runs (and runs a stopped worker left behind) forward for about ``seconds``."""
    import time
    from datetime import timedelta

    from django.db.models import Q
    from django.utils import timezone

    from .models import InvoiceBatchJob
    deadline = time.monotonic() + seconds
    stale = timezone.now() - timedelta(seconds=STALE_AFTER)
    done = 0
    for job_id in InvoiceBatchJob.objects.filter(Q(status=InvoiceBatchJob.QUEUED)
            | Q(status=InvoiceBatchJob.RUNNING, updated_at__lt=stale)).order_by("created_at").values_list("pk", flat=True):
        if time.monotonic() >= deadline:
            break
        with transaction.atomic():
            job = InvoiceBatchJob.objects.select_for_update(skip_locked=True).filter(pk=job_id).first()
            if job is None or job.status in (InvoiceBatchJob.DONE, InvoiceBatchJob.FAILED):
                continue
            job.status = InvoiceBatchJob.RUNNING
            job.save(update_fields=["status", "updated_at"])
        _run_job(job, deadline)
        done += 1
    return done


@dataclass
class BookStockRow:
    sku: str
    label: str = ""
    opening: Decimal | None = None      # the sheet's "Stock Awal"
    current: Decimal = ZERO             # the sheet's "Current Stock"
    system: Decimal | None = None       # what the system shows now (None: SKU not in the catalog)
    sold: Decimal = ZERO                # what this file takes out (sold less returned)

    @property
    def after(self):
        return None if self.system is None else self.system - self.sold

    @property
    def difference(self):
        return None if self.after is None else self.current - self.after

    @property
    def needed_start(self):
        """The stock the system should hold before this file for its end to match the sheet."""
        return self.current + self.sold


def book_stock_check(store, rows, plans):
    """The book's stock sheet against the system after this file: ``{"sheet", "rows", "matched", "different",
    "unknown"}``. A row matches when Current Stock = stock now − what the file sells (returns put back). Reads only."""
    from apps.catalog.models import annotate_stock_shown
    if not rows:
        return None
    products = _products(store)
    sold = {}
    for planned in plans:
        if not planned.ok or planned.existing:
            continue
        for index, line in enumerate(planned.lines):
            item = line.get("variant") or line.get("product")
            if item is not None and index not in planned.returned:
                sold[item] = sold.get(item, ZERO) + Decimal(line["qty"])
    shown = dict(annotate_stock_shown(Product.objects.filter(store=store)).values_list("pk", "stock_shown"))
    out = []
    for sku, opening, current in rows:
        row = BookStockRow(sku=sku, opening=parse_amount(opening) if opening else None,
            current=parse_amount(current) or ZERO)
        item = products.get(sku.lower())
        if item is not None:
            row.label = str(item) if isinstance(item, ProductVariant) else item.name
            row.system = Decimal(item.stock_shown if isinstance(item, ProductVariant) else shown.get(item.pk, 0))
            row.sold = sold.get(item, ZERO)
        out.append(row)
    known = [r for r in out if r.system is not None]
    return {"rows": out, "matched": sum(1 for r in known if r.difference == 0),
        "different": [r for r in known if r.difference != 0], "unknown": [r for r in out if r.system is None]}
