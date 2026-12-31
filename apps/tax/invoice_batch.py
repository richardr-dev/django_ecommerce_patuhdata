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
from apps.shops.currency import angka
from apps.shops.customer_match import Matcher, phone_key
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
    "Diskon", "Telepon", "Alamat", "Saluran", "Ongkir ditagih", "Ongkir dibayar", "Status", "Penjualan bersih"]
MARKETPLACES = {"shopee", "tokopedia", "tiktok_shop", "lazada"}
SHIPPING_COST_CATEGORY = "6700"   # Transportasi & ongkos kirim
# Order.channel for the words a sales sheet uses ("Shopee Toko Mitra", "Tokopedia", "TikTok"...).
CHANNEL_WORDS = (("shopee", "shopee"), ("tokopedia", "tokopedia"), ("tokped", "tokopedia"),
    ("tiktok", "tiktok_shop"), ("tik tok", "tiktok_shop"), ("lazada", "lazada"),
    ("pos", "pos"), ("kasir", "pos"), ("web", "web"), ("tv", "tv"))


def channel_for(text):
    text = (text or "").lower()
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
    existing: str = ""                             # number of the live invoice left as it is (same rows, or locked)
    keep_reason: str = ""                          # why that invoice is left as it is
    replaces: object = None                        # the live invoice this No. Pesanan's new rows will replace
    keep_expense: bool = False                     # its ongkir expense stands for the new invoice too
    fingerprint: str = ""
    fee: Decimal = ZERO                            # marketplace cut (Penjualan less Penjualan bersih), a cost
    unknown: list = field(default_factory=list)    # codes that look like SKUs but are not in the catalog
    priced: int = 0                                # item rows whose price (or Penjualan) came from the file
    sample: bool = False                           # Status Sample: goods given away, a Penyesuaian stok, no invoice
    sample_ref: str = ""                           # its No. Pesanan, kept in the penyesuaian so it is made once
    catalog_priced: list = field(default_factory=list)   # indexes of lines priced from the catalog (no price in file)
    price_basis: dict = field(default_factory=dict)      # index -> where that price came from (mitra, list, retail)

    @property
    def marketplace(self):
        """Sold on a marketplace by the company itself: paid through the marketplace, its cut is a fee."""
        return self.channel in MARKETPLACES and self.partner is None

    @property
    def ok(self):
        return not self.errors

    @property
    def channel_key(self):
        """Which "Saluran" this sale counts under for the channel choice: the mitra, else the channel."""
        return f"mitra:{self.partner.pk}" if self.partner is not None else self.channel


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


RETAIL, CUSTOMER_LIST = "Harga jual", "Daftar harga pelanggan"
MITRA_AT_RETAIL = "Harga jual · harga mitra belum diisi"


def _line(text, qty, price, discount, *, products, customer, partner=None):
    """One line from its typed cells: ``(line, error)``. Without a price a mitra's sale takes the mitra's price
    (as "Jual ke mitra" on the invoice form), else the customer's price list, else retail."""
    text = (text or "").strip()
    product, variant = products.get(text.lower()), None
    if isinstance(product, ProductVariant):
        product, variant = product.product, product
    elif product is not None and product.variants.filter(is_active=True).exists():
        return None, f"{product.sku} punya varian; tulis SKU variannya (ukuran/warna)"
    qty_value = parse_amount(qty) if (qty or "").strip() else Decimal(1)
    if qty_value is None or qty_value <= 0:
        return None, f"jumlah “{qty}” tidak terbaca"
    basis = ""
    if (price or "").strip():
        unit_price = parse_amount(price)
        if unit_price is None:
            return None, f"harga “{price}” tidak terbaca"
    elif product is not None:
        from apps.settlements.pricing import partner_price
        listed, basis = partner_price(partner, product, variant), f"Harga mitra {getattr(partner, 'name', '')}"
        if listed is None:
            listed, basis = customer_price(customer, product, variant), CUSTOMER_LIST
        if listed is None:   # the lists say nothing: sell at retail
            listed, basis = (variant.effective_price if variant else product.price), RETAIL
            if partner is not None:   # a mitra sale at retail is almost always a harga mitra not filled in yet
                basis = MITRA_AT_RETAIL
        unit_price = Decimal(listed)
    elif _looks_like_sku(text):
        return None, (f"SKU “{text}” belum ada di katalog: cocokkan di daftar “SKU belum dikenal” di bawah, "
            "atau tambahkan produknya")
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
        "unit_price": unit_price, "discount": line_discount, "_basis": basis}, ""


def _price(store, planned, *, inclusive):
    """Check the lines and work out the totals the invoice will have."""
    from apps.orders.wholesale import quantity_prices
    place = {id(line): index for index, line in enumerate(planned.lines)}
    if not planned.returned:
        for line in quantity_prices(planned.lines, lambda line: planned.price_basis.get(place[id(line)]) in (RETAIL, CUSTOMER_LIST)):
            planned.price_basis[place[id(line)]] = "Harga grosir"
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


def parse_paste(store, text, *, inclusive=False, status_map=None, skip_channels=(), dates=None):
    """Pasted rows → ``[Planned]`` in the order their references first appear. Each row's status becomes a
    sale, a return (invoiced, then credited back) or is left out: ``status_map`` (the person's choice per status
    text, ``status_choice.SHEET``) else the guess from the words. ``dates`` ``(first, last)``, either None: orders
    dated outside are left out (``OUT_OF_RANGE``), so a whole year's file can be imported up to a cut-off."""
    from apps.channels.status_choice import RETURN, SAMPLE, SHEET_KIND, SKIP, resolve
    products, plans, order, partners = _products(store), {}, [], _partners(store)
    matcher, new_by_phone = Matcher(store), {}
    for number, raw in enumerate((text or "").splitlines(), start=1):
        if not raw.strip():
            continue
        cells = [c.strip() for c in (raw.split("\t") if "\t" in raw else raw.split(";"))]
        if not order and cells and cells[0].lower() in HEADER_WORDS:
            continue
        cells += [""] * (15 - len(cells))
        ref, name, issued, due, item, qty, price, discount, phone, address, channel, ongkir, paid, status, net = cells[:15]
        kind = resolve(SHEET_KIND, status, status_map or {})
        if kind == SKIP:
            continue
        key = ref or f"baris-{number}"   # a row without a reference is an invoice of its own
        if kind == SAMPLE:
            key += "~sampel"             # samples of an order are one penyesuaian, apart from its sale
        planned = plans.get(key)
        if planned is None:
            # customer_match: the phone number in any spelling, then name + address, then the name ("H Aman SP" is
            # "H. Aman SP"); two new rows sharing a number take the first row's name.
            number_key = phone_key(phone)
            customer = matcher.find(name, phone, address) or (find_customer(store, phone) if phone else None)
            if customer is None and number_key and name:
                name = new_by_phone.setdefault(number_key, name)
            issued_on = parse_date(issued) if issued else timezone.localdate()
            planned = Planned(key=key, customer=customer, buyer_name=(customer.name if customer else name)[:120],
                issued_on=issued_on or timezone.localdate(), due_date=parse_date(due) if due else None,
                reference=ref[:100], new_customer=customer is None and bool(name),
                phone=phone[:30], address=address, channel=channel_for(channel),
                partner=partner_for(partners, channel), channel_text=channel[:100])
            if kind == SAMPLE:
                planned.sample, planned.sample_ref, planned.reference = True, ref[:100], ""
            if not name:
                planned.errors.append(f"baris {number}: nama pelanggan wajib")
            if issued and issued_on is None:
                planned.errors.append(f"baris {number}: tanggal “{issued}” tidak terbaca (pakai 31/12/2025)")
            if due and planned.due_date is None:
                planned.errors.append(f"baris {number}: jatuh tempo “{due}” tidak terbaca")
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
        line, error = _line(item, qty, price, discount, products=products, customer=planned.customer,
            partner=planned.partner)
        planned.priced += int(bool((price or "").strip()))
        if not error and net:
            line["_net"] = _fee(net, "penjualan bersih", planned, number)
        if not error and planned.sample and not line.get("product"):
            error = f"sampel harus barang dengan SKU, bukan “{item}”"
        if error:
            planned.errors.append(f"baris {number}: {error}")
            if item.strip().lower() not in products and _looks_like_sku(item.strip()):
                planned.unknown.append(item.strip())
        else:
            if kind == RETURN:
                planned.returned.append(len(planned.lines))
            basis = line.pop("_basis", "")
            if not (price or "").strip() and line.get("product"):
                planned.price_basis[len(planned.lines)] = basis
                planned.catalog_priced.append(len(planned.lines))
            planned.lines.append(line)
    found = [plans[key] for key in order]
    _finish(store, found, inclusive=inclusive, skip_channels=skip_channels, dates=dates)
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
                basis = line.pop("_basis", "")
                if not (price or "").strip():
                    planned.price_basis[len(planned.lines)] = basis
                planned.lines.append(line)
        found.append(planned)
    _finish(store, found, inclusive=inclusive)
    return found


def fingerprint(planned):
    """A digest of what the rows of one No. Pesanan say: buyer, date, channel, lines, amounts, returns. Equal digests
    mean the same rows were uploaded again."""
    import hashlib
    lines = [(getattr(line.get("product"), "pk", None), getattr(line.get("variant"), "pk", None),
              line.get("description", ""), str(line.get("qty")), str(line.get("unit_price")), str(line.get("discount")),
              str(line.get("_net", ""))) for line in planned.lines]
    parts = [" ".join(planned.buyer_name.lower().split()), str(planned.issued_on), str(planned.due_date or ""),
             planned.channel, planned.channel_text.lower(), str(getattr(planned.partner, "pk", "")),
             planned.phone, " ".join(planned.address.split()), lines, str(planned.shipping), str(planned.shipping_cost),
             str(planned.fee), str(planned.discount), sorted(planned.returned), planned.inclusive]
    return hashlib.sha1(repr(parts).encode()).hexdigest()


IMPORT_PAYMENT_NOTE = "Dibayar saat impor penjualan"
IMPORT_RETURN_NOTE = "Retur dari impor penjualan"


def _already_invoiced(store, plans):
    """No. Pesanan is the key of an uploaded sale. A No. Pesanan that already has a live invoice is:
    - left as it is ("sudah ada") when its rows are the same as when that invoice was made, so the same file
      uploaded twice changes nothing and a stopped background run picks up where it stopped;
    - replaced by the new rows (buyer, items, date...) otherwise: the old invoice is voided by reversal when Buat
      runs and a new one is made under the same No. Pesanan (``create_all``);
    - left as it is, with the reason, when something happened to it since (a payment, a return or exchange, a
      bank match, an ongkir already booked at another amount) or it came from a marketplace order file."""
    from .models import Invoice
    refs = {p.reference for p in plans if p.reference}
    if not refs:
        return
    found = {}
    invoices = (Invoice.objects.filter(store=store, order__external_order_id__in=refs)
                .exclude(status=Invoice.STATUS_VOID).select_related("order").order_by("pk"))
    for invoice in invoices:
        found.setdefault(invoice.order.external_order_id, invoice)
    for planned in plans:
        invoice = found.get(planned.reference)
        if invoice is None:
            continue
        if planned.ok:
            planned.fingerprint = fingerprint(planned)
            if invoice.import_fingerprint and invoice.import_fingerprint == planned.fingerprint:
                planned.existing, planned.keep_reason = invoice.number, "isinya sama"
                continue
        reason = _locked(invoice, planned)
        if reason:
            planned.existing, planned.keep_reason = invoice.number, reason
        else:
            planned.replaces = invoice


def _locked(invoice, planned):
    """Why an earlier invoice of this No. Pesanan cannot be replaced by new rows, or ""."""
    from apps.accounting.bank import is_matched
    from apps.accounting.models import Expense

    from .models import InvoiceExchange
    if hasattr(invoice.order, "channel_order"):
        return FROM_ORDER_FILE
    payments = list(invoice.payments.all())
    if any(p.method != InvoicePayment.METHOD_MARKETPLACE and p.note != IMPORT_PAYMENT_NOTE for p in payments):
        return "sudah ada pembayaran yang dicatat sesudahnya; batalkan pembayarannya dulu bila ingin mengganti"
    if is_matched(entry__source_type="invoice_payment",
            entry__source_id__in=[str(p.pk) for p in payments]):
        return "pembayarannya sudah dicocokkan di rekonsiliasi bank"
    if invoice.credit_notes.exclude(status=CreditNote.STATUS_VOID).exclude(notes=IMPORT_RETURN_NOTE).exists():
        return "punya nota kredit atau retur yang dibuat sesudahnya"
    if InvoiceExchange.objects.filter(original_invoice=invoice).exists():
        return "barangnya sudah ditukar"
    expense = Expense.objects.filter(store=invoice.store, category=SHIPPING_COST_CATEGORY,
        description__startswith=f"Ongkir {invoice.number} ·").first()
    if expense is not None:
        if expense.amount != planned.shipping_cost:
            return (f"ongkir dibayar {angka(expense.amount)} sudah dibukukan sebagai biaya; ongkir di file "
                    f"{angka(planned.shipping_cost)}. Samakan, atau ganti invoicenya lewat halaman invoice")
        planned.keep_expense = True
    return ""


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
    ``M2601-41``), else the only one that starts with the code (``M2601-41`` → ``M2601-41-Black``; two colours: none).
    "" when nothing fits."""
    squashed = _squash_code(code)
    lowered = code.lower()
    same = [sku for sku in catalog if _squash_code(sku) == squashed]
    if same:
        return same[0]
    starts = [sku for sku in catalog if lowered.startswith(sku) and lowered[len(sku):len(sku) + 1] in {"-", "_", " ",
        ".", "/"}]
    if starts:
        return max(starts, key=len)
    longer = [sku for sku in catalog if sku.startswith(lowered) and sku[len(lowered):len(lowered) + 1] in {"-", "_", " ",
        ".", "/"}] if any(c.isdigit() for c in lowered) else []
    if len(longer) == 1:
        return longer[0]
    # The first letters left off (2602-38 for M2602-38): only when exactly one catalog SKU ends that way.
    ends = [sku for sku in catalog if sku.endswith(lowered) and sku != lowered and sku[:-len(lowered)].isalpha()]
    return ends[0] if len(ends) == 1 else ""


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
    lines = [line for planned in live for line in planned.lines if line.get("product")]
    if not lines:
        return {"short": [], "allowed": False, "no_cost": [], "no_cost_skus": set()}
    short_products = stock_shortages(store, _wants(lines), warehouse)
    short_sizes = _variant_shortages(lines, warehouse)
    short = [(p.name, p.sku, wanted, available) for p, wanted, available in short_products] + [
        (str(v), v.sku, wanted, available) for v, wanted, available in short_sizes]
    allowed = bool(short) and may_sell_short(store, actor)
    if short and not allowed:
        _mark_short(live, {p.pk for p, *_rest in short_products}, {v.pk for v, *_rest in short_sizes},
            "stok tidak cukup untuk seluruh file: ")
    no_cost = []
    if allowed:
        # Stok minus records the units beyond the shelf at the cost known now, so an item without a harga pokok
        # is refused by Buat (the whole file). Said here, per invoice, so "Buat yang siap" leaves those waiting.
        bare_products = {p.pk for p, *_rest in short_products if p.cost_price is None}
        bare_sizes = {v.pk for v, *_rest in short_sizes
            if v.cost_price is None and v.product.cost_price is None}
        no_cost = [row for row in short if row[1] in (
            {p.sku for p, *_rest in short_products if p.pk in bare_products}
            | {v.sku for v, *_rest in short_sizes if v.pk in bare_sizes})]
        _mark_short(live, bare_products, bare_sizes,
            "harga pokok belum diisi, jadi tidak bisa dijual melebihi stok: ")
    return {"short": short, "allowed": allowed, "no_cost": no_cost, "no_cost_skus": {row[1] for row in no_cost}}


def _mark_short(live, product_ids, variant_ids, message):
    if not product_ids and not variant_ids:
        return
    for planned in live:
        names = sorted({str(line["variant"]) if line.get("variant") else line["product"].name
            for line in planned.lines if line.get("product") and (
                (line.get("variant") and line["variant"].pk in variant_ids)
                or (not line.get("variant") and line["product"].pk in product_ids))})
        if names:
            planned.errors.append(message + ", ".join(names))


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


def _finish(store, plans, *, inclusive, skip_channels=(), dates=None):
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
    _already_invoiced(store, plans)
    _from_marketplace_files(store, plans)
    _samples_recorded(store, plans)
    first, last = dates or (None, None)
    for planned in plans:
        if planned.existing:
            continue
        if (first and planned.issued_on < first) or (last and planned.issued_on > last):
            planned.existing, planned.keep_reason = "-", OUT_OF_RANGE
        elif not planned.sample and planned.channel_key in set(skip_channels or ()):
            planned.existing, planned.keep_reason = "-", SKIPPED_CHANNEL


SKIPPED_CHANNEL = "saluran ini tidak dipilih untuk diimpor"
SAMPLE_DONE = "sampel ini sudah dicatat"
OUT_OF_RANGE = "di luar rentang tanggal yang dipilih"
LEFT_TO_FIX = "perlu diperbaiki; dibuat setelah diperbaiki dan diunggah lagi"
# Orders left out on purpose this time, not because an invoice already exists.
NOT_THIS_TIME = (SKIPPED_CHANNEL, OUT_OF_RANGE, LEFT_TO_FIX)


def leave_bad(plans):
    """"Buat yang siap": the orders that still need fixing are left out of this run (``LEFT_TO_FIX``), so one
    unknown SKU no longer holds back every other order. Uploading the corrected file later makes them; the orders
    made now are skipped then as already invoiced. Returns how many were left out."""
    left = 0
    for planned in plans:
        if not planned.existing and not planned.ok:
            planned.existing, planned.keep_reason = "-", LEFT_TO_FIX
            left += 1
    return left


def price_rows(plans):
    """The catalog prices the run will use where the file has no price, one row per SKU and price basis (mitra
    price, customer's list, retail): ``[{"sku", "basis", "name", "product_id", "qty", "low", "high", "value"}]``, biggest value first. Shown before Buat, because a wrong
    catalog price would otherwise end up on every invoice of the file."""
    rows = {}
    for planned in plans:
        if planned.existing or planned.sample or not planned.ok:
            continue
        for index in planned.catalog_priced:
            if index >= len(planned.lines):
                continue
            line = planned.lines[index]
            product, variant = line.get("product"), line.get("variant")
            if product is None:
                continue
            basis = planned.price_basis.get(index, "")
            key = ("v", variant.pk, basis) if variant else ("p", product.pk, basis)
            price = Decimal(line["unit_price"])
            row = rows.setdefault(key, {"sku": (variant.sku if variant else product.sku), "basis": basis,
                "name": product.name + (f" · {variant.name}" if variant else ""), "product_id": product.pk,
                "qty": ZERO, "low": price, "high": price, "value": ZERO, "mitra_missing": basis == MITRA_AT_RETAIL})
            row["qty"] += Decimal(line["qty"])
            row["low"], row["high"] = min(row["low"], price), max(row["high"], price)
            row["value"] += Decimal(line["qty"]) * price - Decimal(line.get("discount") or 0)
    return sorted(rows.values(), key=lambda row: (-row["value"], row["sku"]))


def size_groups(codes):
    """Unknown codes that read as one model's sizes (``M2602-36`` … ``M2602-41`` → model ``M2602``, sizes 36-41):
    ``[{"parent", "sizes": [(size, code)]}]``, sizes in size order. A model with a single size is a group too (more
    sizes come later). Codes without a size part are left out (they are added as products of their own)."""
    from apps.catalog.variant_merge import _size_order, parent_sku_for, split_sku
    found = {}
    for code in codes:
        key, size = split_sku(code)
        if key is None:
            continue
        found.setdefault(parent_sku_for(key).upper(), {}).setdefault(size, code)
    return [{"parent": parent, "sizes": sorted(sizes.items(), key=lambda item: _size_order(item[0]))}
        for parent, sizes in sorted(found.items())]


def add_sized_products(store, groups, *, actor=None):
    """One product with a size per code (the SKU rule: the item sold and counted is the size, the product's own SKU
    is the model's and never sold): ``groups`` ``[(parent SKU, [(size, code)], name, price, cost)]``; a group without
    a name is skipped. Each size keeps the file's code as its SKU, stock 0, in varian "Standar" (rename it, or add
    colours, on the product page). Returns the products made; raises BatchError naming the model."""
    from django.utils.text import slugify

    from apps.catalog.variant_groups import VariantGroupError, create_group, sku_owner
    made = []
    for parent, sizes, name, price, cost in groups:
        name = " ".join((name or "").split())[:200]
        if not name or not sizes:
            continue
        price_value = parse_amount(price) if (price or "").strip() else None
        if price_value is None or price_value <= 0:
            raise BatchError(f"{parent}: isi harga jual produk barunya.")
        cost_value = parse_amount(cost) if (cost or "").strip() else None
        if (cost or "").strip() and (cost_value is None or cost_value < 0):
            raise BatchError(f"{parent}: harga pokok “{cost}” tidak terbaca.")
        owner = sku_owner(store.pk, parent)
        if owner:
            raise BatchError(f"SKU induk {parent} sudah dipakai {owner}: tambahkan ukurannya di halaman produk itu, "
                "atau samakan kodenya dengan SKU katalog.")
        base = slugify(name)[:45] or slugify(parent)[:45] or "produk"
        slug, n = base, 2
        while Product.objects.filter(store=store, slug=slug).exists():
            slug, n = f"{base}-{n}", n + 1
        product = Product.objects.create(store=store, sku=parent, name=name, slug=slug, price=price_value,
            cost_price=cost_value, is_active=True)
        try:
            create_group(product, name="Standar", sizes=[size for size, _code in sizes],
                size_skus=dict(sizes), price=price_value)
        except VariantGroupError as error:
            raise BatchError(f"{parent}: {error}") from error
        made.append(product)
    if made and actor is not None:
        from apps.shops.models import AuditLog
        AuditLog.objects.bulk_create(AuditLog(store=store, actor=actor, action="product.created",
            object_type="Product", object_id=str(product.pk), details={"label": f"{product.sku} · {product.name}",
                "source": "invoice_batch", "sizes": [v.sku for v in product.variants.all()]}) for product in made)
    return made


def add_products(store, rows, *, actor=None):
    """Unknown SKUs added to the catalog from the import page: ``rows`` ``[(sku, name, price, cost)]`` as typed;
    a row without a name is skipped. All or nothing; returns the products made. Each gets an empty stock row at the
    first warehouse (so it is a counted item, never an untracked one sold without stock or HPP). Raises BatchError
    naming the SKU when its name, price or cost cannot be read, or the SKU is already taken."""
    from django.utils.text import slugify

    from apps.catalog.models import InventoryLevel, Warehouse
    wanted = []
    for sku, name, price, cost in rows:
        sku, name = " ".join((sku or "").split()), " ".join((name or "").split())
        if not name:
            continue
        if not sku:
            raise BatchError(f"Produk “{name}” belum punya SKU.")
        price_value = parse_amount(price) if (price or "").strip() else None
        if price_value is None or price_value <= 0:
            raise BatchError(f"{sku}: isi harga jual produk barunya.")
        cost_value = parse_amount(cost) if (cost or "").strip() else None
        if (cost or "").strip() and (cost_value is None or cost_value < 0):
            raise BatchError(f"{sku}: harga pokok “{cost}” tidak terbaca.")
        if Product.objects.filter(store=store, sku__iexact=sku).exists() or ProductVariant.objects.filter(
                product__store=store, sku__iexact=sku).exists():
            raise BatchError(f"SKU {sku} sudah ada di katalog.")
        if any(sku.lower() == other.lower() for other, *_rest in wanted):
            raise BatchError(f"SKU {sku} ditulis dua kali.")
        wanted.append((sku, name[:200], price_value, cost_value))
    if not wanted:
        return []
    warehouse = Warehouse.objects.filter(store=store, is_active=True).order_by("is_outlet", "priority", "pk").first()
    made = []
    with transaction.atomic():
        for sku, name, price_value, cost_value in wanted:
            base = slugify(name)[:45] or slugify(sku)[:45] or "produk"
            slug, n = base, 2
            while Product.objects.filter(store=store, slug=slug).exists():
                slug, n = f"{base}-{n}", n + 1
            product = Product.objects.create(store=store, sku=sku, name=name, slug=slug, price=price_value,
                cost_price=cost_value, is_active=True)
            if warehouse is not None:
                InventoryLevel.objects.get_or_create(warehouse=warehouse, product=product)
            made.append(product)
        if actor is not None:
            from apps.shops.models import AuditLog
            AuditLog.objects.bulk_create(AuditLog(store=store, actor=actor, action="product.created",
                object_type="Product", object_id=str(product.pk), details={"label": f"{product.sku} · {product.name}",
                    "source": "invoice_batch"}) for product in made)
    return made


def sample_mark(ref):
    """The text a sample's Penyesuaian stok carries, so the same No. Pesanan uploaded again is not booked twice."""
    return f"[impor {ref}]"


def _samples_recorded(store, plans):
    from apps.accounting.models import StockAdjustment
    for planned in plans:
        if planned.sample and planned.sample_ref and not planned.existing:
            done = (StockAdjustment.objects.filter(store=store, notes__contains=sample_mark(planned.sample_ref))
                    .exclude(voided_at__isnull=False).values_list("number", flat=True).first())
            if done:
                planned.existing, planned.keep_reason = done, SAMPLE_DONE
FROM_ORDER_FILE = "sudah masuk dari file pesanan marketplace"


def _from_marketplace_files(store, plans):
    """The guard against booking a marketplace sale twice: a No. Pesanan that a marketplace order file (or the
    API) already brought in is that file's sale, whether or not it has an invoice yet (an order in progress or a
    cancelled one has none). Its rows in a sales sheet are skipped, never invoiced again."""
    from apps.channels.models import ChannelOrder
    refs = {p.reference for p in plans if p.reference and not p.existing}
    if not refs:
        return
    found = {}
    for number, order_id, platform in ChannelOrder.objects.filter(channel__store=store,
            external_order_id__in=refs).values_list("external_order_id", "order_id", "channel__platform"):
        found[number] = (order_id, platform)
    if not found:
        return
    from .models import Invoice
    numbers = dict(Invoice.objects.filter(order_id__in=[o for o, _p in found.values()]).exclude(
        status=Invoice.STATUS_VOID).values_list("order_id", "number"))
    for planned in plans:
        hit = found.get(planned.reference)
        if hit and not planned.existing:
            planned.existing = numbers.get(hit[0]) or "-"
            planned.keep_reason = FROM_ORDER_FILE


def channels_in(store, plans):
    """The channels a sheet holds, for the choice of which to import: ``[{"key", "label", "count", "ready",
    "order_file", "no_prices", "leave_out"}]``. ``order_file``: the company already imports this marketplace's order
    files; ``no_prices``: none of its rows carries a price (a stock-out book), so its sales would be booked at the
    catalog price and could never be matched to the marketplace's payout. Either way a marketplace starts unticked
    (``leave_out``): its sale, fees and payout come from the order and income files."""
    from apps.channels.adapters import PLATFORMS
    from apps.channels.models import ChannelOrder
    with_files = set(ChannelOrder.objects.filter(channel__store=store).values_list(
        "channel__platform", flat=True).distinct())
    rows = {}
    for planned in plans:
        key = planned.channel_key
        if key not in rows:
            if planned.partner is not None:
                label = f"Mitra {planned.partner.name}"
            elif key in PLATFORMS:
                label = PLATFORMS[key].label
            else:
                label = {"manual": "Penjualan langsung"}.get(key, key.replace("_", " ").title())
            rows[key] = {"key": key, "label": label, "count": 0, "ready": 0, "priced": 0,
                "marketplace": planned.marketplace, "order_file": key in with_files and planned.partner is None}
        rows[key]["count"] += 1
        rows[key]["ready"] += int(planned.keep_reason not in (FROM_ORDER_FILE,))
        rows[key]["priced"] += planned.priced
    for row in rows.values():
        row["no_prices"] = row["marketplace"] and not row["priced"]
        row["leave_out"] = row["order_file"] or row["no_prices"]
    return sorted(rows.values(), key=lambda row: (-row["count"], row["label"]))


def summary(plans):
    dated = [p.issued_on for p in plans if p.issued_on]
    existing = [p for p in plans if p.existing]
    plans = [p for p in plans if not p.existing]
    samples = [p for p in plans if p.sample and p.ok]
    plans = [p for p in plans if not p.sample]
    good = [p for p in plans if p.ok]
    return {"count": len(plans), "ready": len(good), "bad": len(plans) - len(good), "existing": len(existing),
        "samples": len(samples), "sample_units": sum(int(line["qty"]) for p in samples for line in p.lines),
        "replaced": sum(1 for p in plans if p.replaces is not None),
        "locked": [p for p in existing if p.keep_reason not in ("isinya sama", FROM_ORDER_FILE, SAMPLE_DONE,
                                                                 *NOT_THIS_TIME)],
        "samples_done": sum(1 for p in existing if p.keep_reason == SAMPLE_DONE),
        "from_files": sum(1 for p in existing if p.keep_reason == FROM_ORDER_FILE),
        "skipped_channel": sum(1 for p in existing if p.keep_reason == SKIPPED_CHANNEL),
        "out_of_range": sum(1 for p in existing if p.keep_reason == OUT_OF_RANGE),
        "left_to_fix": sum(1 for p in existing if p.keep_reason == LEFT_TO_FIX),
        "first_date": min(dated) if dated else None, "last_date": max(dated) if dated else None,
        "invoiced": sum(1 for p in existing if p.keep_reason not in (FROM_ORDER_FILE, SAMPLE_DONE, *NOT_THIS_TIME)),
        "shipping_cost": sum((p.shipping_cost for p in good), ZERO),
        "marketplace": sum(1 for p in good if p.marketplace), "fees": sum((p.fee for p in good), ZERO),
        "marketplace_shipping": sum((p.shipping_cost for p in good if p.marketplace), ZERO),
        "returns": sum(1 for p in good if p.returned), "returned_total": sum((p.returned_total for p in good), ZERO),
        "total": sum((p.total for p in good), ZERO), "new_customers": sorted({p.buyer_name for p in plans
            if p.new_customer})}


@transaction.atomic
def create_all(store, plans, *, actor=None, warehouse=None, credit_check=True, cost_account=None, paid_account=None,
               samples=None, show_in_orders=True):
    """Make every planned invoice, or none: ``[Invoice]``. Raises ``BatchError`` naming the invoice that
    could not be made (stock short, credit limit, a closed period...). A customer not in the CRM yet is added
    by name. Every invoice is on credit (Piutang usaha) with its due date; receive the money afterwards.
    Ongkir the company paid becomes one Expense per invoice from ``cost_account`` (a ``BankAccount``; the main
    cash account when None), through the expense approval like any other.

    A marketplace sale (``Planned.marketplace``) is paid through the marketplace on its date (Piutang marketplace
    1300) and what the marketplace kept, its fee and the ongkir, is booked against 1300 instead of an expense paid
    from a bank; a return on it is taken off the payout. Any other sale is paid at once into ``paid_account`` (a
    ``BankAccount``) when one is given, a return refunded from it; else it stays on credit.

    A sample (Status Sample, ``Planned.sample``) is no sale: its goods leave the shelf as one Penyesuaian stok
    "Sampel & promosi" (cost to 6250) on its date, appended to ``samples`` when given.

    ``show_in_orders`` False ("Tampilkan juga di Pesanan" left unticked) keeps the invoices' orders off Pesanan:
    they are sales in the books already, not parcels to check or pack."""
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
    created, matcher = [], Matcher(store)
    for planned in plans:
        if planned.sample:
            made = _post_sample(store, planned, warehouse, actor)
            if samples is not None:
                samples.append(made)
            continue
        old = None
        if planned.replaces is not None:
            try:
                old = _retire(store, planned.replaces, actor)
            except (LedgerError, CreditNoteError, BatchError) as error:
                raise BatchError(f"{_label(planned)}: invoice lama {planned.replaces.number} tidak bisa diganti: "
                                 f"{error}") from error
        # A customer made since the plan (an earlier row, or an earlier chunk of a background job) is found again.
        customer = planned.customer or matcher.find(planned.buyer_name, planned.phone, planned.address)
        if customer is None:
            customer = Customer.objects.create(store=store, name=planned.buyer_name, address=planned.address,
                phone=planned.phone if not Customer.objects.filter(store=store, phone=planned.phone).exists() else "",
                status=Customer.STATUS_ACTIVE, source=Customer.SOURCE_SALES_IMPORT)
            matcher.add(customer)
        planned.customer = customer
        notes = f"Saluran: {planned.channel_text}" if planned.partner and planned.channel_text else ""
        settled = planned.marketplace or paid_account is not None
        try:
            created.append(create_sales_invoice(store, lines=planned.lines, buyer_name=planned.buyer_name,
                customer=customer, company_name=customer.company_name, buyer_npwp=customer.npwp or "",
                phone=customer.phone or planned.phone or "-", address=customer.address or planned.address or "-",
                channel=planned.channel, issued_on=planned.issued_on,
                due_date=planned.due_date, on_credit=True, external_order_id=planned.reference,
                discount=planned.discount, shipping=planned.shipping, rounding=planned.rounding, warehouse=warehouse, actor=actor,
                credit_check=credit_check and not settled, prices_include_tax=planned.inclusive,
                partner=planned.partner, notes=notes))
            invoice = created[-1]
            invoice.import_fingerprint = planned.fingerprint or fingerprint(planned)
            invoice.save(update_fields=["import_fingerprint"])
            if not show_in_orders:
                from apps.orders.models import Order
                Order.objects.filter(pk=invoice.order_id).update(show_in_orders=False)
            if old is not None:
                _link_replacement(store, old, invoice, actor)
            if planned.marketplace:
                _settle(invoice, InvoicePayment.METHOD_MARKETPLACE, None, actor)
                from .marketplace_costs import record as record_cost
                record_cost(invoice, fee=planned.fee, shipping=planned.shipping_cost, actor=actor)
            else:
                if paid_account is not None:
                    _settle(invoice, InvoicePayment.METHOD_CASH if paid_account.kind == "cash"
                        else InvoicePayment.METHOD_TRANSFER, paid_account, actor)
                if planned.shipping_cost and not planned.keep_expense:   # kept: the courier was paid once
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


def _post_sample(store, planned, warehouse, actor):
    """Goods given away (Status Sample): a Penyesuaian stok "Sampel & promosi" on the row's date, units out at their
    cost to 6250, from the page's warehouse else the first warehouse. Never an invoice, so no sale and no PPN."""
    from apps.accounting.models import ApprovalRequest
    from apps.accounting.stock_adjustments import AdjustmentError, post_adjustment
    from apps.catalog.models import Warehouse
    place = warehouse or (Warehouse.objects.filter(store=store, is_active=True).order_by("is_outlet", "priority", "pk")
                          .first())
    lines = [{"product": line["product"], "variant": line.get("variant"), "quantity": -int(line["qty"])}
             for line in planned.lines]
    who = f" untuk {planned.buyer_name}" if planned.buyer_name else ""
    notes = (f"Sampel{who}" + (f" · {planned.channel_text}" if planned.channel_text else "")
             + (f" {sample_mark(planned.sample_ref)}" if planned.sample_ref else " [impor]"))
    try:
        made = post_adjustment(store, warehouse=place, adjusted_on=planned.issued_on, reason="sample", lines=lines,
                               notes=notes[:300], actor=actor)
    except AdjustmentError as error:
        raise BatchError(f"{_label(planned)} (sampel): {error}") from error
    if isinstance(made, ApprovalRequest):
        raise BatchError(f"{_label(planned)} (sampel): nilainya perlu persetujuan orang lain. Hapus baris itu dari "
                         "file dan catat lewat Persediaan › Penyesuaian stok.")
    return made


def _retire(store, invoice, actor):
    """Void an invoice an upload replaces, by reversal: the returns the import credited first (their units leave
    the shelf again), then the invoice (its units come back, its sale, payment and marketplace cost reversed).
    Above the store's threshold a void needs a second person, so the upload stops and says where to do it."""
    from apps.accounting import approvals

    from .credit_notes import void_credit_note
    from .models import Invoice
    from .posting import void_invoice
    invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=invoice.pk)
    if invoice.status == Invoice.STATUS_VOID:
        raise BatchError("invoice itu sudah dibatalkan; periksa lagi")
    if actor is not None and approvals.required(store, "invoice_void", invoice.total, actor):
        raise BatchError("membatalkannya perlu persetujuan orang lain. Batalkan lewat halaman invoice itu "
                         "(tombol Batalkan), lalu unggah lagi")
    for note in invoice.credit_notes.exclude(status=CreditNote.STATUS_VOID):
        void_credit_note(note, actor=actor)
    return void_invoice(invoice, actor=actor)


def _link_replacement(store, old, new, actor):
    from apps.shops.audit import log as audit_log

    from .models import Invoice
    Invoice.objects.filter(pk=old.pk).update(replaced_by=new)
    audit_log(store, actor, "invoice.replaced_by_import", old, replaced_by=new.number,
              order=old.order.external_order_id)
    audit_log(store, actor, "invoice.replaces_by_import", new, replaces=old.number,
              order=new.order.external_order_id)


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
            bank_account=bank_account, note=IMPORT_PAYMENT_NOTE)


def _credit_returns(invoice, indexes, actor, *, excess_action=None, bank_account=None):
    """One credit note for the lines that came back, restocked, dated with the invoice."""
    items = list(invoice.items.order_by("id"))
    lines = [{"item": items[i], "quantity": items[i].quantity, "restock": bool(items[i].product_id),
        "unit_price": _credit_price({"qty": items[i].quantity, "unit_price": items[i].unit_price,
            "discount": items[i].discount})} for i in indexes]
    note = create_credit_note(invoice, lines=lines, issued_on=invoice.issued_on, reason="return",
        notes=IMPORT_RETURN_NOTE, actor=actor,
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
    if planned.sample:
        return f"Sampel {planned.sample_ref or (f'baris {planned.rows[0]}' if planned.rows else '')} ({planned.buyer_name})"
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
    if any(not (p.sample_ref if p.sample else p.reference) for p in new):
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
    dates = tuple(parse_date(value) if value else None for value in (options.get("dates") or (None, None)))
    plans = parse_paste(job.store, job.rows, inclusive=bool(options.get("inclusive")),
        status_map=options.get("status_map") or {}, skip_channels=options.get("skip_channels") or (), dates=dates)
    accounts = _job_accounts(job.store, options)
    if options.get("skip_bad"):
        # "Buat yang siap": the same orders the page left out are left out again (stock counted the same way).
        stock_check(job.store, plans, actor=job.created_by, warehouse=accounts["warehouse"])
        leave_bad(plans)
    pending = [p for p in plans if not p.existing]
    while pending and time.monotonic() < deadline:
        chunk, pending = pending[:CHUNK], pending[CHUNK:]
        try:
            made = create_all(job.store, chunk, actor=job.created_by, credit_check=options.get("credit_check", True),
                show_in_orders=options.get("show_in_orders", True), **accounts)
        except InvoiceError as error:
            # The rows (buyers' names, phones, addresses) go once a run ends: uploading them again finishes it.
            job.status, job.error, job.finished_at, job.rows = InvoiceBatchJob.FAILED, str(error)[:2000], timezone.now(), ""
            job.save(update_fields=["status", "error", "finished_at", "rows", "updated_at"])
            return job
        job.made += len(made)
        if made:                     # a chunk of only samples makes no invoice
            job.first_number = job.first_number or made[0].number
            job.last_number = made[-1].number
        job.save(update_fields=["made", "first_number", "last_number", "updated_at"])
    if pending:
        # Out of time with invoices left: back in the queue, so the next worker pass carries on at once (left
        # "running", it waited STALE_AFTER before anyone took it over, and a big upload crawled).
        job.status = InvoiceBatchJob.QUEUED
        job.save(update_fields=["status", "updated_at"])
    else:
        job.status, job.finished_at, job.rows = InvoiceBatchJob.DONE, timezone.now(), ""
        job.save(update_fields=["status", "finished_at", "rows", "updated_at"])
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
