import logging
from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from django.utils.text import slugify

from apps.catalog.models import InventoryLevel, Product, ProductVariant
from apps.integrations.http import ProviderError
from apps.integrations.reconciliation import confirm_payment
from apps.orders.inventory import commit_order_inventory, reserve_from_levels, reserve_variant
from apps.orders.models import Order, OrderItem, OrderStatusEvent, PaymentTransaction
from apps.tax.services import issue_invoice_for_order

from .adapters import (
    PLATFORMS,
    STATE_COMPLETED,
    STATE_SHIPPED,
    ChannelNotReady,
    MarketplaceOrder,
    OrderLine,
    adapter_for,
)
from .lifecycle import ORDER_STATUS, REVERSING, _note, apply_partial_returns, sync_order_state
from .mapping import MappingError, expand_bundle, find_mapping, note_unmapped
from .models import ChannelBuyer, ChannelListing, ChannelOrder, ImportBatch, SalesChannel
from .parsers.template import parse_orders_csv  # noqa: F401  (re-exported)
from .parsing import ChannelImportError, parse_amount  # noqa: F401  (re-exported)

CSV_COLUMNS = ["order_id", "buyer_name", "phone", "address", "sku", "quantity", "unit_price",
    "shipping_cost", "discount", "courier", "tracking_number"]


logger = logging.getLogger(__name__)


class StockShortage(ChannelImportError):
    """The marketplace sold more of a SKU than the system holds."""


class UnknownSku(ChannelImportError):
    """A marketplace line whose SKU matches nothing in the catalog (or has no SKU at all)."""


def _catalog_item(store, sku):
    """The active size or product a marketplace SKU names, as ``(product, variant)`` or None. The code is read
    without minding spaces around it or upper/lower case (``m3601-blk-41 `` is ``M3601-BLK-41``); an exact SKU
    wins, then a barcode, then a ``SkuAlias`` the company saved ("Samakan dengan"), the same list Buat banyak
    invoice reads."""
    from apps.catalog.models import SkuAlias
    code = (sku or "").strip()
    if not code:
        return None
    variants = ProductVariant.objects.select_related("product").filter(product__store=store, is_active=True)
    products = Product.objects.filter(store=store)
    for lookup in ({"sku": code}, {"sku__iexact": code}, {"barcode__iexact": code}):
        variant = variants.filter(**lookup).first()
        if variant:
            return variant.product, variant
        product = products.filter(**lookup).order_by("-is_active").first()
        if product:
            return product, None
    alias = SkuAlias.objects.select_related("product", "variant").filter(store=store,
        alias=code.lower()).first()
    if alias:
        return alias.product, alias.variant
    return None


def _resolve_sku(store, sku):
    found = _catalog_item(store, sku)
    if not found:
        raise UnknownSku(f"SKU {sku} tidak ada di katalog Patuhdata.")
    product, variant = found
    if variant is None and product.variants.filter(is_active=True).exists():
        raise ChannelImportError(f"SKU {sku} punya varian: gunakan SKU varian di marketplace.")
    return product, variant


def import_order(channel, data: MarketplaceOrder, soft: bool = False, batch=None):
    """Import one marketplace order. Returns (order, created); see ``import_order_outcome``."""
    order, outcome = import_order_outcome(channel, data, soft=soft, batch=batch)
    return order, outcome == "created"


REPLACE_SHEET_HINT = ("Centang \u201cGanti invoice dari impor Excel\u201d agar penjualannya diambil dari file pesanan "
    "ini (harga, potongan, dan pencairannya ikut, jadi bisa direkonsiliasi).")


def sheet_invoice(store, number):
    """The live invoice a sales sheet (Impor penjualan dari Excel) made for marketplace order ``number``, or None."""
    from apps.tax.models import Invoice
    return (Invoice.objects.filter(store=store, order__external_order_id=number, order__channel_order__isnull=True)
            .exclude(status=Invoice.STATUS_VOID).select_related("order").order_by("pk").first())


def _sheet_lock(invoice):
    """Why a sheet invoice cannot give way to the order file, or "" (the sheet import's own rule)."""
    from types import SimpleNamespace

    from apps.tax.invoice_batch import _locked
    return _locked(invoice, SimpleNamespace(shipping_cost=None, keep_expense=False))


def _retire_sheet(store, invoice, actor):
    """Void the sheet's invoice by reversal (its stock back, sale, payment and marketplace cost reversed)."""
    from apps.accounting.ledger import LedgerError
    from apps.tax.credit_notes import CreditNoteError
    from apps.tax.invoice_batch import BatchError, _retire
    from apps.tax.services import InvoiceError
    try:
        return _retire(store, invoice, actor)
    except (LedgerError, CreditNoteError, BatchError, InvoiceError) as error:
        raise ChannelImportError(f"invoice {invoice.number} dari impor Excel tidak bisa diganti: {error}") from error


def import_order_outcome(channel, data: MarketplaceOrder, soft: bool = False, batch=None, replace_sheet=False,
                         actor=None):
    """Create the paid Lakuin order for a marketplace order. Returns (order, created).

    soft=True: historical import mode — auto-creates placeholder products for unrecognised
    SKUs and skips stock deduction. Use for importing past orders when catalog isn't set up yet.
    soft=False (default): strict mode — raises ChannelImportError on unknown SKU or low stock.

    The same order already invoiced from a sales sheet (the guard against booking one sale twice): refused, or
    with ``replace_sheet`` that invoice is voided by reversal in the same transaction and the file's order (real
    price, discounts, fees and payout) takes its place; one the sheet import would itself not replace (a payment
    or return recorded since, a bank match) is refused with the reason.
    """
    from . import holds
    if data.state not in holds.IN_PROGRESS:   # the order moved on: what the API held for it is free again first
        holds.release(channel, data.external_id)
    existing = ChannelOrder.objects.filter(channel=channel,
        external_order_id=data.external_id).select_related("order").first()
    if existing:
        changed = sync_order_state(channel, existing.order, data)
        redated = apply_marketplace_dates(existing.order, data)
        credited = apply_partial_returns(channel, existing.order, data)
        return existing.order, "updated" if changed or redated or credited else "duplicate"
    if not data.lines:
        raise ChannelImportError("Pesanan tanpa produk.")
    store = channel.store
    label = PLATFORMS[channel.platform].label
    sheet = sheet_invoice(store, data.external_id)
    if sheet is not None:
        if not replace_sheet:
            raise ChannelImportError(f"sudah dicatat dari impor penjualan Excel di {sheet.number}. "
                + REPLACE_SHEET_HINT)
        reason = _sheet_lock(sheet)
        if reason:
            raise ChannelImportError(f"sudah dicatat dari impor penjualan Excel di {sheet.number} dan tidak bisa "
                f"diganti: {reason}.")

    if data.state in REVERSING:
        # Never seen, already cancelled or returned: keep it as a record, never as a sale.
        with transaction.atomic():
            if sheet is not None:
                _retire_sheet(store, sheet, actor)
                _log_sheet_retired(store, actor, sheet, None, data.external_id)
            return _record_dead_order(channel, data, batch), "created"
    before_books = sold_before_books(store, data)
    if before_books:
        soft = True       # its goods left the shelf before the stock count of the Saldo awal
    resolved = resolve_lines(channel, data.lines, soft=soft)

    try:
        with transaction.atomic():
            if sheet is not None:      # its stock comes back first, so the file's order can take it again
                _retire_sheet(store, sheet, actor)
            subtotal = data.subtotal
            notes = "Stok belum dikurangi — perlu review SKU produk." if soft else ""
            if before_books:
                notes = ("Dijual sebelum tanggal mulai pembukuan: hanya piutang marketplace di saldo awal, "
                         "tanpa penjualan, PPN, atau stok.")
            order = Order.objects.create(store=store, order_type="opening" if before_books else "direct",
                channel=channel.platform,
                external_order_id=data.external_id[:100],
                customer_name=(data.buyer_name or f"Pembeli {label}")[:120],
                phone=data.phone[:30] or "-", shipping_address=data.address or "-",
                subtotal=subtotal, discount=min(data.discount, subtotal),
                shipping_cost=data.shipping_cost, total=data.total,
                payment_provider=channel.platform, payment_method="marketplace",
                payment_reference=f"{channel.platform}-{data.external_id}"[:160],
                paid_to_store_account=True, shipping_service=data.courier[:80],
                tracking_number=data.tracking_number[:100],
                delivery_notes=notes[:300],
                idempotency_key=f"ch{channel.id}-{data.external_id}"[:64])
            event_note = f"Diimpor dari {label} · {channel.name}"
            if before_books:
                event_note += " (sebelum tanggal mulai pembukuan — saldo awal piutang marketplace)"
            elif soft:
                event_note += " (mode historis — stok belum dikurangi)"
            OrderStatusEvent.objects.create(order=order, status="pending", note=event_note)
            for line, product, variant in resolved:
                item = OrderItem.objects.create(order=order, product=product, variant=variant,
                    name=(line.name or product.name)[:160], sku=line.sku,
                    variant_name=variant.name if variant else "", unit_price=line.unit_price, bundle_sku=line.bundle,
                    quantity=line.quantity, line_total=_line_total(line))
                if not soft:
                    _reserve(item, product, variant, line.quantity)
            confirm_payment(order, provider=channel.platform, external_id=data.external_id,
                amount=order.total, currency="IDR", payload=data.raw,
                note=f"Dibayar melalui {label}")
            ChannelOrder.objects.create(channel=channel, order=order,
                external_order_id=data.external_id,
                batch=batch)
            _upsert_buyer(channel, data, order)
            apply_marketplace_dates(order, data)
    except IntegrityError:  # imported concurrently
        existing = ChannelOrder.objects.filter(channel=channel,
            external_order_id=data.external_id).select_related("order").first()
        if existing:
            return existing.order, "duplicate"
        raise
    # Invoice the sale (dated by the order) and take its stock. A failure here never loses the
    # import: the order stays, the error is logged, and the books' worker issues the missing
    # invoice later (see ``tax.posting.issue_missing_invoices``).
    try:
        issue_invoice_for_order(order, notes=event_note,
            issued_on=timezone.localdate(data.placed_at) if data.placed_at else None)
    except Exception:
        logger.exception("invoice for marketplace order %s could not be issued", order.pk)
    if sheet is not None:
        from apps.tax.models import Invoice
        _log_sheet_retired(store, actor, sheet, Invoice.objects.filter(order=order).first(), data.external_id)
    if not soft:
        try:
            commit_order_inventory(order)
        except Exception:  # the stock stays reserved; the order is kept and the log says why
            logger.exception("stock of marketplace order %s could not be committed", order.pk)
    if data.state in {STATE_SHIPPED, STATE_COMPLETED}:
        sync_order_state(channel, order, data)
    if before_books:
        if any(line.returned for line in data.lines):
            ChannelOrder.objects.filter(order=order).update(attention="Sebagian barang diretur, tetapi pesanan ini "
                "dari sebelum tanggal mulai pembukuan: catat selisihnya lewat Selisih & klaim marketplace.")
        return order, "created"
    apply_partial_returns(channel, order, data)
    return order, "created"


def sold_before_books(store, data):
    """Whether a marketplace order was placed before the Saldo awal date: its sale belongs to the old books (and its
    goods to the stock counted for the Saldo awal), so only what the marketplace still owes for it comes in, as
    opening Piutang marketplace, which its payout then settles. No Saldo awal yet: no cut-off, an ordinary sale."""
    if not data.placed_at:
        return False
    from apps.accounting import opening
    start = opening.existing(store)
    return start is not None and timezone.localdate(data.placed_at) < start.date


def _log_sheet_retired(store, actor, old, new, number):
    """Both invoices say what happened: the sheet's was replaced by the order file's (or voided, when the file says
    the order was cancelled)."""
    from apps.shops.audit import log as audit_log
    from apps.tax.models import Invoice
    if new is not None:
        Invoice.objects.filter(pk=old.pk).update(replaced_by=new)
        audit_log(store, actor, "invoice.replaced_by_order_file", old, replaced_by=new.number, order=number)
        audit_log(store, actor, "invoice.replaces_sheet_invoice", new, replaces=old.number, order=number)
    else:
        audit_log(store, actor, "invoice.voided_by_order_file", old, order=number,
                  reason="dibatalkan atau diretur menurut file pesanan marketplace")


def apply_marketplace_dates(order, data):
    """Date the order, its payment and its invoice by the marketplace's own order time, not by
    the day the file was imported: the sale belongs to the month the buyer ordered it (PPN,
    PPh Final and the profit and loss all follow). Returns True when anything moved."""
    from apps.accounting.ledger import redate_payment
    from apps.tax.models import Invoice
    if not data.placed_at:
        return False
    placed, paid = data.placed_at, data.paid_at or data.placed_at
    day, moved = timezone.localdate(placed), False
    if timezone.localdate(order.created_at) != day:
        Order.objects.filter(pk=order.pk).update(created_at=placed)
        order.created_at, moved = placed, True
    for payment in order.payment_transactions.filter(kind="payment"):
        if order.order_type == "opening":
            break         # booked on the day the books start, whenever it was paid (ledger.post_payment)
        if timezone.localdate(payment.updated_at) != timezone.localdate(paid):
            PaymentTransaction.objects.filter(pk=payment.pk).update(created_at=paid, updated_at=paid)
            payment.updated_at = paid
            redate_payment(payment, timezone.localdate(paid))
            moved = True
    invoice = Invoice.objects.filter(order=order).first()
    if invoice and invoice.issued_on != day:
        Invoice.objects.filter(pk=invoice.pk).update(issued_on=day)
        moved = True
    if moved:
        OrderStatusEvent.objects.create(order=order, status=order.status,
            note=f"Tanggal disesuaikan dengan waktu pesanan di marketplace ({day:%d/%m/%Y})")
    return moved


def _record_dead_order(channel, data, batch):
    """An order that reached us already cancelled or returned: kept so cancellations can be
    counted per channel, with no stock, payment, invoice or ledger entry."""
    store, label = channel.store, PLATFORMS[channel.platform].label
    resolved = resolve_lines(channel, data.lines, soft=True)
    with transaction.atomic():
        order = Order.objects.create(store=store, channel=channel.platform,
            external_order_id=data.external_id[:100], status=ORDER_STATUS[data.state],
            marketplace_status=data.status_text[:60],
            shipping_service=data.courier[:80], tracking_number=data.tracking_number[:100],
            customer_name=(data.buyer_name or f"Pembeli {label}")[:120],
            phone=data.phone[:30] or "-", shipping_address=data.address or "-",
            subtotal=data.subtotal, discount=min(data.discount, data.subtotal),
            shipping_cost=data.shipping_cost, total=data.total, payment_provider=channel.platform,
            payment_method="marketplace", paid_to_store_account=True,
            idempotency_key=f"ch{channel.id}-{data.external_id}"[:64])
        OrderStatusEvent.objects.create(order=order, status=order.status,
            note=_note(channel, data.state, data.status_text) + " · diimpor tanpa penjualan")
        for line, product, variant in resolved:
            OrderItem.objects.create(order=order, product=product, variant=variant,
                name=(line.name or product.name)[:160], sku=line.sku,
                variant_name=variant.name if variant else "", unit_price=line.unit_price, bundle_sku=line.bundle,
                quantity=line.quantity, line_total=_line_total(line))
        ChannelOrder.objects.create(channel=channel, order=order,
            external_order_id=data.external_id, batch=batch)
        if data.placed_at:
            Order.objects.filter(pk=order.pk).update(created_at=data.placed_at)
            order.created_at = data.placed_at
    return order


def _line_total(line):
    return line.line_total if line.line_total is not None else line.unit_price * line.quantity


def resolve_line(channel, line, *, soft=False):
    """Match one marketplace line to the catalog: the channel's SKU map, a bundle, then the
    master SKU. A SKU that matches nothing is queued for review, then refused (strict) or given
    a placeholder product (historical mode). Returns ``[(OrderLine, product, variant)]``."""
    product, variant, bundle = find_mapping(channel, line.sku)
    if bundle:
        try:
            return expand_bundle(bundle, line)
        except MappingError as error:
            raise ChannelImportError(str(error)) from error
    if product:
        return [(line, product, variant)]
    try:
        found = _resolve_sku(channel.store, line.sku)
    except ChannelImportError:
        if not soft:
            note_unmapped(channel, line)
            raise
        found = _resolve_sku_soft(channel.store, line)
        note_unmapped(channel, line, placeholder=found[0])
    return [(line, *found)]


def resolve_lines(channel, lines, *, soft=False):
    return [row for line in lines for row in resolve_line(channel, line, soft=soft)]


def _resolve_sku_soft(store, line: "OrderLine"):
    """Resolve SKU softly: return existing product/variant or create a placeholder product.
    Never raises — always returns something so historical imports always succeed."""
    # Try strict match first
    try:
        return _resolve_sku(store, line.sku)
    except ChannelImportError:
        pass

    # Auto-create a placeholder product so the OrderItem FK constraint is satisfied
    sku = (line.sku or "").strip()
    base_name = (line.name or sku or "Produk Impor")[:140]
    # Slug: use SKU (guaranteed unique per store) or fallback to slugify(name)
    candidate_slug = (slugify(sku) if sku else slugify(base_name))[:44]  # slug is 50 characters: room for "-12"
    # Ensure slug uniqueness by appending a suffix when collisions exist
    slug = candidate_slug
    suffix = 1
    while Product.objects.filter(store=store, slug=slug).exists():
        slug = f"{candidate_slug}-{suffix}"
        suffix += 1

    name = (f"{base_name} [{sku}]" if sku else base_name)[:160]

    if sku:
        product, _ = Product.objects.get_or_create(
            store=store,
            sku=sku,
            defaults={
                "name": name,
                "slug": slug,
                "is_active": True,
                "price": line.unit_price,
                "description": "Dibuat otomatis dari impor marketplace. Perlu review SKU.",
            },
        )
    else:
        product, _ = Product.objects.get_or_create(
            store=store,
            name=name,
            defaults={
                "slug": slug,
                "is_active": True,
                "price": line.unit_price,
                "description": "Dibuat otomatis dari impor marketplace. Perlu review SKU.",
            },
        )
    return product, None


def _upsert_buyer(channel: "SalesChannel", data: MarketplaceOrder, order):
    """Create or update the ChannelBuyer record for this marketplace order."""
    raw = data.raw or {}
    if raw.get("typed"):
        _typed_customer(channel, data, order)
        return
    external_id = (raw.get("buyer_username") or raw.get("shopee_username")
                   or raw.get("tokopedia_username")
                   or data.phone or data.external_id)
    if not external_id or external_id == "-":
        return
    city = raw.get("city", "")
    province = raw.get("province", "")
    name = data.buyer_name or ""
    # Strip masked-name marker (@username) to store clean name
    if name.startswith("@"):
        name = ""
    buyer, created = ChannelBuyer.objects.get_or_create(
        store=channel.store,
        platform=channel.platform,
        external_id=external_id[:160],
        defaults={"name": name[:160], "phone": data.phone[:40],
                  "city": city[:100], "province": province[:100],
                  "last_address": data.address or ""},
    )
    if not created:
        # Update with latest info (Shopee may unmask more data later)
        update_fields = []
        if name and not buyer.name:
            buyer.name = name[:160]; update_fields.append("name")
        if city and not buyer.city:
            buyer.city = city[:100]; update_fields.append("city")
        if province and not buyer.province:
            buyer.province = province[:100]; update_fields.append("province")
        if data.address and data.address != "-":
            buyer.last_address = data.address; update_fields.append("last_address")
        buyer.order_count = ChannelBuyer.objects.filter(
            store=channel.store, platform=channel.platform, external_id=external_id
        ).values_list("order_count", flat=True).first() or 0
        buyer.order_count += 1
        update_fields.append("order_count")
        from decimal import Decimal
        buyer.total_spent = (buyer.total_spent or Decimal(0)) + order.total
        update_fields.append("total_spent")
        if update_fields:
            buyer.save(update_fields=update_fields + ["last_seen"])
    else:
        buyer.order_count = 1
        buyer.total_spent = order.total
        buyer.save(update_fields=["order_count", "total_spent"])

    # Link the ChannelOrder to this buyer for direct order lookups
    ChannelOrder.objects.filter(channel=channel, order=order).update(buyer=buyer)

    # Auto-create a pending Customer for merchant review (skipped if one already linked)
    _ensure_pending_customer(channel.store, buyer)


def _typed_customer(channel, data, order):
    """The buyer of an order typed into our template (``order_template``): their real name, phone and address, so they
    are a customer at once, matched like every other import (``customer_match``: phone in any spelling, else name and
    address together). An existing customer keeps what is already filled; only empty boxes are completed. The buyer
    profile's key is a digest, so no phone number sits in a code."""
    import hashlib

    from apps.shops.customer_match import Matcher, by_phone, phone_key, text_key
    from apps.shops.models import Customer
    if not data.buyer_name and not phone_key(data.phone):
        return
    store = channel.store
    seed = phone_key(data.phone) or f"{text_key(data.buyer_name)}|{text_key(data.address)}"
    buyer, _made = ChannelBuyer.objects.get_or_create(store=store, platform=channel.platform,
        external_id="t-" + hashlib.sha256(seed.encode()).hexdigest()[:20], defaults={"name": data.buyer_name[:160],
            "phone": data.phone[:40], "city": data.raw.get("city", "")[:100], "province": data.raw.get("province", "")[:100],
            "last_address": data.address})
    buyer.order_count += 1
    buyer.total_spent = (buyer.total_spent or 0) + order.total
    buyer.save(update_fields=["order_count", "total_spent", "last_seen"])
    ChannelOrder.objects.filter(channel=channel, order=order).update(buyer=buyer)
    customer = Customer.objects.filter(channel_buyer=buyer).first() or by_phone(store, data.phone)
    if customer is None and data.buyer_name and data.address:
        customer = Matcher(store).find(data.buyer_name, "", data.address, by_name=False)
    phone = data.phone if phone_key(data.phone) else ""
    if customer is None:
        customer = Customer.objects.create(store=store, name=(data.buyer_name or phone)[:120], phone=phone, address=data.address,
            channel_buyer=buyer, status=Customer.STATUS_ACTIVE, tags=channel.platform,
            source=Customer.SOURCE_MARKETPLACE, source_note=str(channel.name)[:160])
    else:
        filled = {name: value for name, value in (("phone", phone), ("address", data.address)) if value and not getattr(customer, name)}
        if filled:
            Customer.objects.filter(pk=customer.pk).update(**filled)
    Order.objects.filter(pk=order.pk).update(customer=customer)
    order.customer = customer


def _ensure_pending_customer(store, buyer):
    """Create a pending Customer linked to this ChannelBuyer if none exists yet."""
    if hasattr(buyer, "customer"):
        return  # already linked
    from apps.shops.models import Customer
    # A buyer profile that was cleared and rebuilt finds the customer it had before: the code is unique.
    code = f"{buyer.platform.upper()}-{buyer.external_id[:40]}"
    orphan = Customer.objects.filter(store=store, customer_code=code, channel_buyer__isnull=True).first()
    if orphan:
        orphan.channel_buyer = buyer
        orphan.save(update_fields=["channel_buyer"])
        return
    display_name = buyer.name or buyer.external_id
    # Truncate display name for Customer.name (max 120)
    Customer.objects.get_or_create(
        channel_buyer=buyer,
        defaults={
            "store": store,
            "name": display_name[:120],
            "phone": "",
            "status": Customer.STATUS_PENDING,
            "tags": buyer.platform,
            "source": Customer.SOURCE_MARKETPLACE,
        },
    )


def _reserve(item, product, variant, quantity):
    if variant:
        variant = ProductVariant.objects.select_for_update().get(id=variant.id)
        if variant.available_stock < quantity:
            # As for a product: the marketplace already sold it, so a store allowing stok minus records it.
            cost_known = variant.cost_price is not None or product.cost_price is not None
            if not (product.store.allow_negative_stock and cost_known):
                raise StockShortage(_shortage(item.sku, quantity, variant.available_stock))
            from apps.orders.deficits import take_variant_short
            take_variant_short(item, variant, quantity)
            return
        reserve_variant(item, variant, quantity)
        return
    levels = list(InventoryLevel.objects.select_for_update().filter(product=product,
        warehouse__store=product.store, warehouse__is_active=True)
        .order_by("warehouse__priority", "warehouse_id"))
    available = sum(level.available for level in levels)
    if available < quantity:
        # The marketplace already sold it. A store that allows stok minus records the shortfall
        # instead of refusing the import; the next goods receipt covers it and corrects the cost.
        if not (levels and product.store.allow_negative_stock and product.cost_price is not None):
            raise StockShortage(_shortage(item.sku, quantity, available))
        from apps.orders.deficits import sell_short
        if available > 0:
            reserve_from_levels(item, levels, available, reason="marketplace_order")
        sell_short(item, levels[0], quantity - available)
        return
    reserve_from_levels(item, levels, quantity, reason="marketplace_order")


def _shortage(sku, wanted, available):
    return (f"Stok SKU {sku} kurang: marketplace menjual {wanted}, tersedia {available}.")


# The states a file import records when it takes finished orders only: the sale is done, or it was
# called off. Anything in between (packing, shipped, in transit) waits for a later file.
IMPORT_FINISHED = {STATE_COMPLETED} | REVERSING


def import_rule(states, finished_only=False, include_cancelled=True):
    """``(finished_only, include_cancelled, wanted states)`` for the person's choice of statuses."""
    if states is not None:
        states = set(states)
        return True, bool(states & REVERSING), states
    return finished_only, include_cancelled, IMPORT_FINISHED


def decide(data, known, *, wanted, finished_only, include_cancelled, status_map=None):
    """What an import does with one order of the file: ``(order, None)`` to import it (with the status the
    person chose applied), or ``(order, summary key)`` naming why it is left out. ``known`` holds the order IDs
    already imported for the shop: those are always brought up to date. Shared by ``import_orders`` and the
    check before import (``import_check``), so both apply one rule."""
    from dataclasses import replace

    from .status_choice import SKIP
    from .status_choice import key as status_key
    chosen = (status_map or {}).get(status_key(data.status_text))
    if chosen == SKIP:
        return data, "status_skipped"
    if chosen:
        data = replace(data, state_override=chosen)
    if (data.state in REVERSING and data.external_id not in known
            and (not include_cancelled or data.state not in wanted)):
        return data, "cancelled_skipped"
    if finished_only and data.state not in wanted and data.external_id not in known:
        return data, "not_finished"
    return data, None


def known_orders(channel, ids):
    """The order IDs among ``ids`` already imported for ``channel``."""
    known = set()
    ids = list(ids)
    for start in range(0, len(ids), 500):
        known.update(ChannelOrder.objects.filter(channel=channel,
            external_order_id__in=ids[start:start + 500]).values_list("external_order_id", flat=True))
    return known


def import_orders(channel, orders, soft: bool = False,
                  file_name: str = "", imported_by=None, skipped: int = 0,
                  category: str = "regular", finished_only: bool = False, include_cancelled: bool = True,
                  states=None, show_in_orders: bool = True, status_map=None, batch=None, summary=None,
                  replace_sheet: bool = False):
    """Import each order, create an ImportBatch record, return summary.

    ``finished_only``: a marketplace file lists orders at every stage. An order the marketplace calls
    finished (Selesai, Berhasil) becomes a sale, and a cancelled or returned one is recorded with its
    status but is never a sale. One still being packed or shipped is left for a later file. An order
    imported earlier is always brought up to date, so a return after completion takes the sale back.

    ``include_cancelled=False``: a cancelled or returned order that was never imported is skipped (counted in
    ``cancelled_skipped``) instead of being recorded. One already imported is still updated, whatever the
    option says, because a cancellation after the sale must take the sale back.

    ``states``: the person's own choice of which marketplace statuses to import (a set of ``STATE_*``
    values, e.g. completed, shipped, active, cancelled, returned). It replaces ``finished_only`` and
    ``include_cancelled``. An order of any other status that was never imported is left for a later file;
    one already imported is still brought up to date. Dibatalkan (cancelled) and Retur (returned) are chosen
    separately.

    ``batch`` / ``summary``: carry on an import made in parts (``order_jobs``): the orders join that batch and
    the counts add to that summary.

    ``status_map``: ``{status text (lower-cased): category}`` the person chose on the import page
    (``status_choice.MARKETPLACE``). It overrides the guess from the words; "skip" leaves the order out entirely,
    even one imported before (counted in ``status_skipped``)."""
    from decimal import Decimal

    finished_only, include_cancelled, wanted = import_rule(states, finished_only, include_cancelled)
    if batch is None:
        batch = ImportBatch.objects.create(
            store=channel.store, channel=channel, imported_by=imported_by,
            file_name=file_name[:255], is_soft=soft,
            category=category if category in {c for c, _ in ImportBatch.CAT_CHOICES} else "regular",
            show_in_orders=show_in_orders,
        )
    if summary is None:
        summary = {}
    for key in ("created", "duplicates", "updated", "cancelled", "not_finished", "no_stock", "new_products",
            "cancelled_skipped", "status_skipped", "partial_returns", "replaced_sheet"):
        summary.setdefault(key, 0)
    summary.setdefault("errors", [])
    summary["soft"], summary["batch_id"] = soft, str(batch.id)
    total_amount = Decimal(str(summary.get("amount") or 0))
    known = set()
    if finished_only or not include_cancelled:
        known = known_orders(channel, (data.external_id for data in orders))

    for data in orders:
        data, skip = decide(data, known, wanted=wanted, finished_only=finished_only,
            include_cancelled=include_cancelled, status_map=status_map)
        if skip:
            summary[skip] += 1
            continue
        had_sheet = replace_sheet and sheet_invoice(channel.store, data.external_id) is not None
        try:
            order, outcome = import_order_outcome(channel, data, soft=soft, batch=batch,
                replace_sheet=replace_sheet, actor=imported_by)
        except (StockShortage, UnknownSku) as error:
            # A finished order is a sale that already happened: refusing it only hides it. Record it
            # without taking stock (as in historical mode) and flag it, so someone corrects the stock
            # or maps the SKU (Pemetaan SKU).
            if not (finished_only and data.state in wanted and data.state not in REVERSING):
                again = " Tambah stok lalu impor ulang." if isinstance(error, StockShortage) else ""
                summary["errors"].append(f"{data.external_id}: {error}{again}")
                continue
            try:
                order, outcome = import_order_outcome(channel, data, soft=True, batch=batch,
                    replace_sheet=replace_sheet, actor=imported_by)
            except ChannelImportError as again:
                summary["errors"].append(f"{data.external_id}: {again}")
                continue
            if isinstance(error, UnknownSku):
                note = f"{error} Produk dibuat otomatis: cocokkan di Pemetaan SKU. Stok belum dikurangi."
                summary["new_products"] += 1
            else:
                note = f"{error} Penjualan dicatat, stok belum dikurangi: tambah stoknya, lalu kurangi di sini."
                summary["no_stock"] += 1
            ChannelOrder.objects.filter(order=order).update(attention=note[:300])
        except ChannelImportError as error:
            summary["errors"].append(f"{data.external_id}: {error}")
            continue
        if had_sheet and outcome == "created":
            summary["replaced_sheet"] += 1
        if outcome == "created" and order.order_type == "opening":
            summary["before_books"] = summary.get("before_books", 0) + 1
        if outcome == "created" and data.state in REVERSING:
            summary["cancelled"] += 1  # recorded, but not a sale
        elif outcome == "created":
            summary["created"] += 1
            total_amount += order.total
        elif outcome == "updated":
            summary["updated"] += 1
        else:
            summary["duplicates"] += 1
        if data.state in REVERSING and outcome == "updated":
            summary["cancelled"] += 1
        if data.state not in REVERSING and any(line.returned for line in data.lines):
            summary["partial_returns"] += 1

    # Update batch totals now that we know them
    batch.order_count = summary["created"]
    batch.duplicate_count = summary["duplicates"]
    batch.updated_count = summary["updated"]
    batch.cancelled_count = summary["cancelled"]
    batch.skipped_count = (skipped + summary["not_finished"] + summary["cancelled_skipped"]
        + summary["status_skipped"])
    batch.error_count = len(summary["errors"])
    batch.total_amount = total_amount
    summary["amount"] = str(total_amount)
    batch.save(update_fields=["order_count", "duplicate_count", "updated_count", "cancelled_count",
                               "skipped_count",
                               "error_count", "total_amount"])

    return summary


class ShopNotChosen(ValueError):
    """The company has several shops on this marketplace and the upload does not say which."""


def shops_on(store, platform):
    """The company's shops whose files are ``platform``'s. Tokopedia and TikTok Shop share one Seller Center and one
    file, so a shop added (or connected) as either receives it: an order never lands in a second shop."""
    platforms = ("tokopedia", "tiktok_shop") if platform in ("tokopedia", "tiktok_shop") else (platform,)
    return list(SalesChannel.objects.filter(store=store, platform__in=platforms, is_active=True).order_by("pk"))


def channel_for_import(store, platform, chosen=""):
    """The shop an order file belongs to: the one chosen, else the only one there is, or None when there is none yet
    (``get_or_create_channel`` makes it once the file is read). With several shops and none chosen it is refused, so a
    file never lands in the wrong shop."""
    shops = shops_on(store, platform)
    if chosen:
        found = next((shop for shop in shops if str(shop.pk) == str(chosen)), None)
        if found is None:
            raise ShopNotChosen("Toko yang dipilih tidak ditemukan. Pilih lagi.")
        return found
    if len(shops) > 1:
        raise ShopNotChosen("Pilih toko marketplace pemilik file ini.")
    return shops[0] if shops else None


def get_or_create_channel(store, platform: str, name: str = "") -> "SalesChannel":
    """Return the first active channel for this platform, or create one automatically."""
    channel = SalesChannel.objects.filter(store=store, platform=platform, is_active=True).first()
    if not channel:
        channel = SalesChannel.objects.create(
            store=store, platform=platform,
            name=name or f"Toko {platform.capitalize()}",
            connection="csv",
        )
        match_listings(channel)
    return channel


def match_listings(channel):
    """List every active SKU of the store on this channel. Returns how many were added."""
    store, existing = channel.store, set(channel.listings.values_list("sku", flat=True))
    new = [ChannelListing(channel=channel, product=variant.product, variant=variant, sku=variant.sku)
        for variant in ProductVariant.objects.filter(product__store=store, is_active=True,
            product__is_active=True).exclude(sku="").select_related("product")
        if variant.sku not in existing]
    new += [ChannelListing(channel=channel, product=product, sku=product.sku)
        for product in Product.objects.filter(store=store, is_active=True).exclude(sku="")
            .exclude(variants__is_active=True) if product.sku not in existing]
    ChannelListing.objects.bulk_create(new, ignore_conflicts=True)
    return len(new)


def push_stock_updates(limit=200):
    """Tell API-connected channels about stock that changed since it was last pushed. Units promised to a flash
    sale running on another of the company's shops (``flash_sales.held_for_campaigns``) are kept off."""
    listings = ChannelListing.objects.filter(channel__is_active=True,
        channel__connection="api").select_related("channel", "product", "variant").order_by(
        F("last_pushed_at").asc(nulls_first=True))[:limit]
    return push_listings(listings)


def push_listings(listings):
    """Push each listing's stock when it differs from what the channel was last told; a refusal is kept on the
    listing (``sync_error``) and the rest go on. Returns how many were pushed."""
    from .flash_sales import held_for_campaigns, pushed_stock
    pushed, campaigns = 0, {}
    for listing in listings:
        if listing.channel_id not in campaigns:
            campaigns[listing.channel_id] = held_for_campaigns(listing.channel)
        quantity = pushed_stock(listing, campaigns[listing.channel_id])
        if quantity == listing.last_pushed_stock:
            continue
        try:
            adapter_for(listing.channel).push_stock(listing, quantity)
        except (ChannelNotReady, ProviderError) as error:
            listing.sync_error = str(error)[:300]
            listing.save(update_fields=["sync_error"])
            continue
        listing.last_pushed_stock, listing.last_pushed_at = quantity, timezone.now()
        listing.sync_error = ""
        listing.save(update_fields=["last_pushed_stock", "last_pushed_at", "sync_error"])
        pushed += 1
    return pushed


def pull_channel_orders():
    """Import new paid orders from API-connected channels. The cursor advances only when the
    whole batch imported, so a short-stock order is retried after the seller restocks."""
    imported = 0
    for channel in SalesChannel.objects.filter(is_active=True, connection="api"):
        imported += pull_one_channel(channel)["created"]
    return imported


def pull_one_channel(channel, *, imported_by=None):
    """One API pull for one shop (the worker, or "Sinkron sekarang"). Same rule as a marketplace file: an
    order becomes a sale when the marketplace calls it finished, a cancelled or returned one takes it back, and
    one still in progress waits for a later pull (it comes again when its status changes)."""
    started = timezone.now()
    try:
        orders = adapter_for(channel).fetch_orders(since=channel.last_order_sync_at)
    except (ChannelNotReady, ProviderError) as error:
        channel.last_error = str(error)[:300]
        channel.save(update_fields=["last_error"])
        return {"created": 0, "errors": [channel.last_error], "duplicates": 0}
    from . import holds
    summary_holds = holds.follow(channel, orders)   # in progress: hold the stock; finished or gone: give it back
    summary = import_orders(channel, orders, states=IMPORT_FINISHED, imported_by=imported_by,
        file_name="API Shopee" if channel.platform == "shopee" else "API TikTok Shop")
    channel.last_error = "; ".join(summary["errors"])[:300]
    if not summary["errors"]:
        channel.last_order_sync_at = started
    channel.save(update_fields=["last_error", "last_order_sync_at"])
    summary["held"], summary["released"] = summary_holds
    summary["income"] = pull_income(channel, actor=imported_by, force=imported_by is not None)
    summary["returns"] = pull_returns(channel, force=imported_by is not None)
    return summary


RETURNS_BACK = timedelta(days=30)   # a return is looked for this long after it was opened


def pull_returns(channel, *, force=False):
    """Returns the marketplace accepted, read from its API: each order's returned units credited through the same
    ``lifecycle.apply_partial_returns`` as a file's returned quantity (one credit note at what the buyer paid,
    restocked when the sale took stock, never credited twice). Hourly from the worker, at once on "Sinkron
    sekarang". Returns ``{"orders": n, "credited": n, "errors": [...]}`` or None when not due."""
    adapter = adapter_for(channel)
    if not hasattr(adapter, "fetch_returns"):
        return None
    if not force and channel.last_return_sync_at and timezone.now() - channel.last_return_sync_at < INCOME_EVERY:
        return None
    end = timezone.now()
    try:
        found = adapter.fetch_returns(end - RETURNS_BACK, end)
    except (ChannelNotReady, ProviderError) as error:
        return {"orders": 0, "credited": 0, "errors": [str(error)[:300]]}
    summary = {"orders": len(found), "credited": 0, "errors": []}
    known = {co.external_order_id: co for co in ChannelOrder.objects.filter(channel=channel,
        external_order_id__in=list(found)).select_related("order")}
    for order_id, units in found.items():
        channel_order = known.get(order_id)
        if channel_order is None:
            continue      # not imported yet: its next import reads the return from the file or the next pull
        data = MarketplaceOrder(external_id=order_id, buyer_name="", phone="", address="",
            lines=[OrderLine(sku=sku, quantity=0, unit_price=Decimal(0), returned=count)
                for sku, count in units.items()], state_override="completed")
        try:
            with transaction.atomic():
                note = apply_partial_returns(channel, channel_order.order, data)
        except Exception as error:   # one order's refusal must not stop the others; it is reported
            logger.exception("return of %s could not be credited", order_id)
            summary["errors"].append(f"{order_id}: {error}"[:300])
            continue
        summary["credited"] += note is not None
    channel.last_return_sync_at = end
    channel.save(update_fields=["last_return_sync_at"])
    return summary


INCOME_EVERY = timedelta(hours=1)   # the worker reads released money at most hourly; "Sinkron sekarang" at once


def pull_income(channel, *, actor=None, force=False):
    """What the marketplace released since the last pull: fees, PPh 22 and the payout, booked through the same
    income import as the Penghasilan file, into the shop's chosen payout account. Without that account it
    waits (and says so). Released money is idempotent per order, so the window overlaps safely."""
    from .income import import_income
    adapter = adapter_for(channel)
    if not hasattr(adapter, "fetch_income"):
        return None
    if channel.payout_bank_account_id is None:
        return {"waiting": "Pilih rekening tujuan pencairan agar biaya dan dana cair tercatat otomatis."}
    if not force and channel.last_income_sync_at and timezone.now() - channel.last_income_sync_at < INCOME_EVERY:
        return None
    started = timezone.now()
    try:
        rows = adapter.fetch_income(since=channel.last_income_sync_at)
    except (ChannelNotReady, ProviderError) as error:
        return {"errors": [str(error)[:300]]}
    summary = import_income(channel, rows, actor=actor, bank_account=channel.payout_bank_account)
    channel.last_income_sync_at = started   # orders not imported yet are listed, and come again in the overlap
    channel.save(update_fields=["last_income_sync_at"])
    return summary
