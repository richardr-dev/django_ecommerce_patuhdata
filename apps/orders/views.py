import csv
import hashlib
import logging
import re
import uuid
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import quote as url_quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.core.validators import validate_email
from django.db import models, transaction
from django.db.models import Count, F, Max, Min, Sum
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.safestring import mark_safe
from django.views.decorators.http import require_POST

from apps.accounting.ledger import (
    COGS,
    GATEWAY,
    MARKETPLACE,
    UNIDENTIFIED,
    VAT,
    account_balances,
)
from apps.accounting.models import JournalLine
from apps.billing.plans import subscription_status
from apps.catalog.models import (
    Category,
    FlashSaleProduct,
    InventoryLevel,
    Product,
    ProductImage,
    ProductReview,
    ProductVariant,
    Warehouse,
    annotate_available_stock,
)
from apps.catalog.reviews import REVIEWABLE_STATUSES, order_review_items, save_order_review
from apps.catalog.views import paginate
from apps.integrations.forms import PaymentSettingsForm
from apps.integrations.http import ProviderError
from apps.integrations.models import OutboxEvent, PlatformPayout, StorePaymentSettings
from apps.integrations.payments import (
    DokuPaymentProvider,
    doku_environment,
    order_payment_provider,
    payment_options,
    platform_doku_available,
    reserved_reference,
)
from apps.integrations.platform_balance import balance as platform_balance
from apps.integrations.platform_balance import platform_orders
from apps.integrations.reconciliation import confirm_payment
from apps.integrations.shipping import BiteshipProvider, RajaOngkirProvider, shipping_origin
from apps.shops import sites
from apps.shops.availability import preview_url, store_state
from apps.shops.dates import local_day, parse_date
from apps.shops.models import (
    AuditLog,
    Customer,
    MarketingCampaign,
    NewsletterSubscriber,
    Store,
    StorefrontSlide,
    StorePage,
)
from apps.shops.permissions import roles
from apps.shops.shortlinks import attributed_campaign_id
from apps.shops.storefront_templates import STOREFRONT_TEMPLATES, apply_storefront_template
from apps.shops.tenancy import store_url
from apps.shops.trust import store_trust

from . import setup_labels
from .access import (
    find_guest_order,
    get_customer_order_or_404,
    order_code,
    remember_customer_order,
)
from .addresses import checkout_prefill, save_checkout_address, saved_addresses
from .buyer import BUYER_TABS, buyer_orders, estimated_arrival, tracker_steps
from .cart import get_cart
from .couriers import courier_name, courier_tracking, present_quotes
from .engagement import commerce_session, engagement_summary, record_event, update_cart_snapshot
from .forms import (
    CategoryForm,
    CouponForm,
    CustomerAddressForm,
    CustomerRegistrationForm,
    FlashSaleProductForm,
    InventoryForm,
    MarketingCampaignForm,
    MerchantReviewForm,
    OrderReviewForm,
    ProductForm,
    ProductImageForm,
    ProductVariantFormSet,
    ShippingMethodForm,
    StorefrontSlideForm,
    StorePageForm,
    StoreSettingsForm,
    WarehouseForm,
)
from .gift_cards import find as find_gift_card
from .gift_cards import redeem as redeem_gift_card
from .gift_cards import usable_amount as gift_card_usable
from .inventory import reserve_from_levels, reserve_variant
from .loyalty import loyalty_account, redeem_for_order, redemption_quote
from .models import (
    CommerceSession,
    Coupon,
    CustomerAddress,
    LoyaltyAccount,
    Order,
    OrderItem,
    OrderStatusEvent,
    PaymentTransaction,
    Refund,
    ReturnRequest,
    ShippingMethod,
)
from .onboarding import books_setup_steps, setup_steps
from .pricing import calculate_price
from .refunds import RefundError, create_refund_request, execute_refund, record_manual_refund
from .sales import active_sale_offers, offer_sold_quantity
from .scheduling import (
    ScheduleError,
    available_dates,
    needs_schedule,
    orderable_quantity,
    preorder_remaining,
    slot_options,
    validate_schedule,
)
from .services import (
    FULFILMENT_PATH,
    ORDER_GROUPS,
    InvalidOrderTransition,
    advance_order,
    allowed_order_transitions,
    coupon_uses_by_customer,
    get_coupon,
    normalize_indonesian_phone,
    transition_order,
)
from .shipments import (
    ShipmentBookingError,
    book_shipment,
    can_book_shipment,
    courier_label_url,
    has_courier_label,
    is_booking_pending,
    merged_courier_labels,
)
from .tracking import sync_order_tracking

# How long a new order may hold stock while its gateway session is being created.
PAYMENT_SESSION_CREATION_WINDOW = timedelta(minutes=15)

logger = logging.getLogger(__name__)


def _abandon_unpaid_order(order, coupon):
    """Undo a reservation whose payment session could not be created."""
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(id=order.id)
        if locked.status != "pending":
            return
        transition_order(locked, "cancelled", note="Sesi pembayaran gagal dibuat")
        if coupon:
            Coupon.objects.filter(id=coupon.id, used_count__gt=0).update(used_count=F("used_count") - 1)


def _cart_signature(lines):
    value = "|".join(
        f'{line["key"]}:{line["quantity"]}:{line["variant"].weight_grams if line["variant"] and line["variant"].weight_grams is not None else line["product"].weight_grams}'
        for line in lines
    )
    return hashlib.sha256(value.encode()).hexdigest()


# Shoppers see the courier names, never which rate provider the platform uses behind them.
SHIPPING_UNAVAILABLE = "Layanan kurir sedang tidak dapat dihubungi. Coba lagi sebentar lagi."


def _shopper_shipping_error(error):
    """Our own Indonesian messages pass through; a provider's raw reply does not."""
    text = str(error)
    if text.startswith(("Provider returned", "Provider is")) or "API key" in text or "origin" in text:
        return SHIPPING_UNAVAILABLE
    return text


def _shipping_provider():
    if settings.SHIPPING_RATE_PROVIDER == "rajaongkir": return RajaOngkirProvider()
    return BiteshipProvider()


def _shipping_provider_enabled(store):
    """Live courier rates at checkout: the provider is configured and, for Biteship, the store
    has said where it ships from. Otherwise checkout offers the store's own shipping methods."""
    if settings.SHIPPING_RATE_PROVIDER == "rajaongkir":
        return bool(settings.RAJAONGKIR_API_KEY and
            (settings.RAJAONGKIR_ORIGIN_ID or settings.RAJAONGKIR_ORIGIN_POSTAL_CODE))
    key = settings.BITESHIP_API_KEY
    return bool(key and (not key.startswith("biteship_live.") or settings.BITESHIP_ALLOW_LIVE)
        and shipping_origin(store))


def _shipping_provider_name():
    return "RajaOngkir" if settings.SHIPPING_RATE_PROVIDER == "rajaongkir" else "Biteship"


def shipping_areas(request):
    if not request.store: raise Http404
    query = request.GET.get("q", "").strip()
    if len(query) < 3: return JsonResponse({"areas": []})
    try: areas = _shipping_provider().search_areas(query)
    except ProviderError as error:
        logger.warning("shipping area search failed: %s", error)
        return JsonResponse({"error": SHIPPING_UNAVAILABLE}, status=502)
    return JsonResponse({"areas": areas})


@login_required(login_url="/login/")
def merchant_shipping_areas(request):
    """Area search for the warehouse form: the courier provider's own list of kecamatan and
    postal codes, so a warehouse's place matches what rates and pickups use."""
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "manager", "ops", "warehouse"})
    query = request.GET.get("q", "").strip()
    if len(query) < 3:
        return JsonResponse({"areas": []})
    try:
        areas = _shipping_provider().search_areas(query)
    except ProviderError as error:
        logger.warning("merchant area search failed: %s", error)
        return JsonResponse({"error": SHIPPING_UNAVAILABLE}, status=502)
    return JsonResponse({"areas": areas[:10]})


def shipping_rates(request):
    if request.method != "POST" or not request.store: raise Http404
    lines, subtotal = get_cart(request)
    postal_code = request.POST.get("postal_code", "").strip()
    area_id = request.POST.get("destination_area_id", "").strip()
    if not lines:
        return JsonResponse({"error": "Keranjang kosong. Tambahkan produk sebelum mengecek ongkir.",
            "code": "empty_cart"}, status=422)
    if not area_id and (not postal_code.isdigit() or len(postal_code) != 5):
        return JsonResponse({"error": "Pilih alamat dari hasil pencarian kurir atau masukkan kode pos 5 digit.",
            "code": "invalid_destination"}, status=422)
    try:
        if settings.SHIPPING_RATE_PROVIDER == "rajaongkir":
            provider = _shipping_provider()
            if not area_id:
                destination = provider.resolve_postal_code(postal_code)
                area_id = destination["id"]
            quotes = provider.rates(area_id, lines)
        else:
            origin = shipping_origin(request.store)
            if not origin:
                return JsonResponse({"error": "Toko belum mengisi kode pos gudang untuk ongkir "
                    "otomatis.", "code": "no_origin"}, status=422)
            quotes = _shipping_provider().rates(postal_code, lines, area_id,
                origin_postal_code=origin["postal_code"], origin_area_id=origin.get("area_id", ""))
    except ProviderError as error:
        if "sufficient balance" not in str(error).lower():
            logger.warning("shipping rates failed for %s: %s", request.store.slug, error)
            return JsonResponse({"error": _shopper_shipping_error(error)}, status=502)
        logger.warning("Biteship balance is empty; store %s falls back to its own rates", request.store.slug)
        methods = ShippingMethod.objects.filter(store=request.store, is_active=True)
        stored, response_quotes = {}, []
        for method in methods:
            token = uuid.uuid4().hex
            price = int(method.quote(subtotal))
            stored[token] = {"provider": "demo", "courier_code": method.code,
                "service_code": method.code, "name": method.name, "price": price,
                "eta": method.eta, "postal_code": postal_code, "destination_area_id": area_id,
                "cart_signature": _cart_signature(lines)}
            response_quotes.append({"token": token, "name": method.name,
                "price": price, "eta": method.eta})
        if not response_quotes: return JsonResponse({"error": str(error)}, status=402)
        request.session["shipping_quotes"] = stored
        return JsonResponse({"quotes": response_quotes, "fallback": True,
            "provider_name": _shipping_provider_name(),
            "warning": f"Ongkir ditetapkan oleh {request.store.name}."})
    stored = {}
    response_quotes = []
    for quote in quotes:
        token = uuid.uuid4().hex
        stored[token] = {"provider": quote.provider, "courier_code": quote.courier_code,
            "service_code": quote.service_code, "name": quote.name, "price": quote.price, "eta": quote.eta,
            "postal_code": postal_code, "destination_area_id": area_id,
            "cart_signature": _cart_signature(lines)}
        response_quotes.append({"token": token, "name": quote.name, "price": quote.price,
            "eta": quote.eta, "courier_code": quote.courier_code,
            "service_code": quote.service_code})
    request.session["shipping_quotes"] = stored
    response_quotes = present_quotes(response_quotes)
    return JsonResponse({"quotes": response_quotes, "provider_name": _shipping_provider_name(),
        "destination_area_id": area_id, "postal_code": postal_code})


def _cart_reply(request, ok, message, fallback):
    """Quick add from the storefront answers the page's script with JSON; a plain form post
    is redirected as before."""
    if request.headers.get("X-Requested-With") == "fetch":
        lines, subtotal = get_cart(request)
        return JsonResponse({"ok": ok, "message": message,
            "count": sum(line["quantity"] for line in lines), "total": int(subtotal)},
            status=200 if ok else 400)
    (messages.success if ok else messages.error)(request, message)
    return fallback


def cart_add(request, product_id):
    if request.method != "POST" or not request.store: raise Http404
    product = get_object_or_404(Product, id=product_id, store=request.store, is_active=True)
    cart = request.session.get("cart", {})
    product = Product.objects.prefetch_related("inventory_levels").get(id=product.id)
    variant = None
    variant_id = request.POST.get("variant_id", "").strip()
    if product.variants.filter(is_active=True).exists():
        variant = (ProductVariant.objects.filter(id=variant_id, product=product, is_active=True).first()
            if variant_id.isdigit() else None)
        if not variant:
            return _cart_reply(request, False, "Pilih varian produk terlebih dahulu.",
                redirect("product-detail", slug=product.slug))
    key = f"v:{variant.id}" if variant else f"p:{product.id}"
    available = orderable_quantity(product, variant)
    if available <= 0:
        return _cart_reply(request, False, f"Stok {product.name} sedang habis.",
            redirect("product-detail", slug=product.slug))
    try: requested = max(1, int(request.POST.get("quantity", 1)))
    except ValueError: requested = 1
    try: in_cart = max(0, int(cart.get(key, 0)))
    except (TypeError, ValueError): in_cart = 0
    cart[key] = min(in_cart + requested, available)
    request.session["cart"] = cart
    _save_note(request, key)
    lines, subtotal = get_cart(request)
    update_cart_snapshot(request, lines, subtotal)
    record_event(request, "cart_add", product=product, metadata={"quantity": requested}, always=True)
    return _cart_reply(request, True, f"{product.name} ditambahkan ke keranjang.",
        redirect("checkout" if request.POST.get("next") == "checkout" else "cart"))

def _save_note(request, key):
    if "note" not in request.POST:
        return
    notes = dict(request.session.get("cart_notes", {}))
    note = request.POST.get("note", "").strip()[:200]
    if note:
        notes[key] = note
    else:
        notes.pop(key, None)
    request.session["cart_notes"] = notes


def cart_update(request, item_key):
    if request.method != "POST" or not request.store: raise Http404
    kind, _, raw_id = item_key.partition(":")
    if not raw_id: kind, raw_id = "p", kind
    if kind == "v":
        variant = get_object_or_404(ProductVariant.objects.select_related("product"), id=raw_id,
            product__store=request.store, product__is_active=True, is_active=True)
        product = variant.product
        available = orderable_quantity(product, variant)
    else:
        product = get_object_or_404(Product.objects.prefetch_related("inventory_levels"), id=raw_id, store=request.store)
        available = orderable_quantity(product)
    try: quantity = max(0, min(int(request.POST.get("quantity", 1)), available))
    except ValueError: quantity = 1
    cart = request.session.get("cart", {})
    if quantity: cart[item_key] = quantity
    else: cart.pop(item_key, None)
    request.session["cart"] = cart
    _save_note(request, item_key)
    lines, subtotal = get_cart(request)
    update_cart_snapshot(request, lines, subtotal)
    record_event(request, "cart_update", product=product, metadata={"quantity": quantity}, always=True)
    return redirect("cart")

def cart_recovery_opt_in(request):
    if request.method != "POST" or not request.store:
        raise Http404
    session = commerce_session(request)
    if request.POST.get("recovery_consent") != "on":
        CommerceSession.objects.filter(id=session.id).update(recovery_email="",
            recovery_consent_at=None, recovery_sent_at=None)
        messages.success(request, "Pengingat keranjang dinonaktifkan.")
        return redirect("cart")
    email = request.POST.get("recovery_email", "").strip().lower()
    try:
        validate_email(email)
    except ValidationError:
        messages.error(request, "Masukkan email yang valid untuk pengingat keranjang.")
        return redirect("cart")
    CommerceSession.objects.filter(id=session.id).update(recovery_email=email,
        recovery_consent_at=timezone.now(), recovery_sent_at=None)
    messages.success(request, "Pengingat satu kali akan dikirim jika keranjang ditinggalkan.")
    return redirect("cart")


def cart_recover(request, token):
    session = get_object_or_404(CommerceSession, recovery_token=token,
        converted_at__isnull=True, cart_item_count__gt=0)
    cart = {}
    for item in session.cart_snapshot:
        key = str(item.get("key", ""))
        try:
            quantity = max(1, int(item.get("quantity", 1)))
        except (TypeError, ValueError):
            continue
        if key.startswith(("p:", "v:")):
            cart[key] = quantity
    request.session["cart"] = cart
    request.session["store_slug"] = session.store.slug
    request.session["commerce_visitor_id"] = str(session.visitor_id)
    messages.success(request, "Keranjang Anda dipulihkan. Harga dan stok telah diperiksa kembali.")
    return redirect(f"/cart/?store={session.store.slug}")


def cart_view(request):
    if not request.store: raise Http404
    lines, subtotal = get_cart(request)
    update_cart_snapshot(request, lines, subtotal)
    context = {"lines": lines, "subtotal": subtotal, "recovery_session": commerce_session(request)}
    if lines and needs_schedule(request.store, lines):
        # Offer every date with at least one left, and say when the cart wants more than that,
        # rather than hiding a date the shopper may prefer.
        dates = available_dates(request.store, [{**line, "quantity": 1} for line in lines])
        chosen = request.GET.get("date") or request.session.get("delivery_date", "")
        day = next((d for d in dates if d.isoformat() == chosen), dates[0] if dates else None)
        if day:
            request.session["delivery_date"] = day.isoformat()
        for line in lines:
            if line["product"].is_preorder and day:
                line["remaining"] = preorder_remaining(line["product"], day)
                line["over_quota"] = (line["remaining"] is not None and
                    line["quantity"] > line["remaining"])
        context.update(delivery_dates=dates, delivery_day=day,
            schedule_blocked=any(line.get("over_quota") for line in lines))
    return render(request, "storefront/cart.html", context)

def checkout(request):
    """Guests can check out with a name and WhatsApp number; an account is optional."""
    if not request.store: raise Http404
    checkout_key = request.POST.get("idempotency_key") or request.session.get("checkout_key")
    if not checkout_key:
        checkout_key = uuid.uuid4().hex
        request.session["checkout_key"] = checkout_key
    if request.method == "POST":
        existing = Order.objects.filter(store=request.store, idempotency_key=checkout_key).first()
        if existing:
            if existing.payment_checkout_url:
                return redirect(existing.payment_checkout_url)
            return redirect("order-detail", order_id=existing.id)
    lines, subtotal = get_cart(request)
    if not lines: return redirect("cart")
    record_event(request, "checkout_started", metadata={"cart_value": str(subtotal)}, always=True)
    # A cart of only digital products needs no address and no courier.
    digital_only = all(line["product"].is_digital for line in lines)
    biteship_enabled = _shipping_provider_enabled(request.store) and not digital_only
    shipping_methods = [] if biteship_enabled else list(ShippingMethod.objects.filter(store=request.store, is_active=True))
    if digital_only:
        shipping_methods = [ShippingMethod(store=request.store, code="digital",
            name="Produk digital (diunduh)", provider="digital", flat_rate=0)]
    requested_shipping = request.POST.get("shipping_method", "")
    selected_shipping = next((method for method in shipping_methods if method.code == requested_shipping), None)
    live_quote = request.session.get("shipping_quotes", {}).get(requested_shipping) if biteship_enabled else None
    if not selected_shipping and shipping_methods and (not requested_shipping or request.method != "POST"):
        selected_shipping = shipping_methods[0]
    if not shipping_methods and not biteship_enabled:
        selected_shipping = ShippingMethod(store=request.store, code="pickup", name="Ambil di toko", flat_rate=0)
        shipping_methods = [selected_shipping]
    pickup_outlets = [] if digital_only else list(Warehouse.objects.filter(store=request.store,
        is_outlet=True, is_active=True, pickup_enabled=True))
    pickup_outlet = next((outlet for outlet in pickup_outlets
        if requested_shipping == f"outlet-{outlet.id}"), None)
    if pickup_outlet:
        # Collected by the shopper: free, and stock comes from that outlet.
        selected_shipping = ShippingMethod(store=request.store, code=f"outlet-{pickup_outlet.id}",
            name=f"Ambil di {pickup_outlet.name}", provider="pickup", flat_rate=0,
            eta=pickup_outlet.opening_hours)
        live_quote = None
    shipping_cost = Decimal(live_quote["price"]) if live_quote else (selected_shipping.quote(subtotal) if selected_shipping else Decimal(0))
    coupon = get_coupon(request.store, request.POST.get("coupon_code", ""), subtotal) if request.method == "POST" else None
    base_price = calculate_price(store=request.store, lines=lines, shipping_cost=shipping_cost, coupon=coupon)
    loyalty_points, loyalty_discount = redemption_quote(request.store, request.user,
        request.POST.get("loyalty_points", ""), base_price.subtotal - base_price.discount)
    price = calculate_price(store=request.store, lines=lines, shipping_cost=shipping_cost, coupon=coupon,
        additional_discount=loyalty_discount)
    gift_code = request.POST.get("gift_card_code", "").strip() if request.method == "POST" else ""
    gift_amount = gift_card_usable(find_gift_card(request.store, gift_code),
        price.subtotal - price.discount, price.shipping) if gift_code else Decimal(0)
    if gift_amount:
        price = calculate_price(store=request.store, lines=lines, shipping_cost=shipping_cost,
            coupon=coupon, additional_discount=loyalty_discount + gift_amount)
    discount, shipping_cost = price.discount, price.shipping
    payment_choices = payment_options(request.store)
    payment_choice = next((option for option in payment_choices
        if option.code == request.POST.get("payment_method")), payment_choices[0] if payment_choices else None)
    schedule_needed = needs_schedule(request.store, lines)
    schedule_error = ""
    if request.method == "POST":
        try:
            validate_schedule(request.store, lines, request.POST.get("delivery_date"),
                request.POST.get("delivery_slot"))
        except ScheduleError as error:
            schedule_error = str(error)
        required = ["customer_name", "phone"] + ([] if pickup_outlet or digital_only else ["shipping_address"])
        if any(not request.POST.get(field, "").strip() for field in required):
            messages.error(request, "Semua data pelanggan wajib diisi.")
        elif not selected_shipping and not live_quote:
            messages.error(request, "Pilih layanan pengiriman.")
        elif live_quote and live_quote["postal_code"] != request.POST.get("postal_code", "").strip():
            messages.error(request, "Kode pos berubah. Silakan cek ulang ongkir.")
        elif (live_quote and request.POST.get("destination_area_id", "").strip() and
                live_quote["destination_area_id"] != request.POST.get("destination_area_id", "").strip()):
            messages.error(request, "Alamat tujuan berubah. Silakan cek ulang ongkir.")
        elif live_quote and live_quote["cart_signature"] != _cart_signature(lines):
            messages.error(request, "Keranjang berubah. Silakan cek ulang ongkir.")
        elif not payment_choices:
            messages.error(request, "Toko ini belum mengaktifkan metode pembayaran.")
        elif schedule_error:
            messages.error(request, schedule_error)
        else:
            try: phone = normalize_indonesian_phone(request.POST["phone"])
            except ValueError as error:
                messages.error(request, str(error))
                return render(request, "storefront/checkout.html", {"lines": lines, "subtotal": subtotal, "shipping_methods": shipping_methods})
            with transaction.atomic():
                offer_lines = [line for line in lines if line["sale_offer"]]
                locked_offers = active_sale_offers(store=request.store,
                    product_ids=[line["product"].id for line in offer_lines], lock=True)
                for offer in {line["sale_offer"].id: line["sale_offer"] for line in offer_lines}.values():
                    locked = locked_offers.get(offer.product_id)
                    requested_units = sum(line["quantity"] for line in offer_lines
                        if line["sale_offer"].id == offer.id)
                    if not locked or locked.id != offer.id or locked.sale_price != offer.sale_price:
                        messages.error(request, "Flash sale telah berubah atau berakhir. Harga keranjang diperbarui.")
                        return redirect("checkout")
                    if locked.stock_limit is not None and (
                            offer_sold_quantity(locked) + requested_units > locked.stock_limit):
                        messages.error(request, "Kuota stok flash sale tidak mencukupi.")
                        return redirect("cart")
                    if locked.per_customer_limit is not None and (offer_sold_quantity(
                            locked, phone=phone) + requested_units > locked.per_customer_limit):
                        messages.error(request, "Batas pembelian flash sale per pelanggan telah tercapai.")
                        return redirect("cart")
                    for line in offer_lines:
                        if line["sale_offer"].id == locked.id:
                            line["sale_offer"] = locked
                            line["unit_price"] = locked.sale_price
                            line["total"] = locked.sale_price * line["quantity"]
                if coupon:
                    coupon = Coupon.objects.select_for_update().get(id=coupon.id, store=request.store)
                    if (not coupon.is_active or (coupon.usage_limit is not None and
                            coupon.used_count >= coupon.usage_limit)):
                        messages.error(request, "Voucher sudah tidak tersedia.")
                        return redirect("checkout")
                    # The coupon row lock serializes this count against concurrent checkouts.
                    if coupon.per_customer_limit is not None and coupon_uses_by_customer(
                            coupon, user=request.user, phone=phone) >= coupon.per_customer_limit:
                        messages.error(request, "Voucher ini sudah mencapai batas pemakaian untuk akun Anda.")
                        return redirect("checkout")
                base_price = calculate_price(store=request.store, lines=lines,
                    shipping_cost=shipping_cost, coupon=coupon)
                locked_loyalty = (loyalty_account(request.store, request.user, lock=True)
                    if request.user.is_authenticated else None)
                loyalty_points, loyalty_discount = redemption_quote(request.store, request.user,
                    request.POST.get("loyalty_points", ""), base_price.subtotal - base_price.discount,
                    account=locked_loyalty)
                price = calculate_price(store=request.store, lines=lines,
                    shipping_cost=shipping_cost, coupon=coupon, additional_discount=loyalty_discount)
                locked_card = find_gift_card(request.store, gift_code, lock=True) if gift_code else None
                if gift_code and locked_card is None:
                    messages.error(request, "Kode gift card tidak berlaku atau saldonya habis.")
                    return redirect("checkout")
                gift_amount = gift_card_usable(locked_card, price.subtotal - price.discount,
                    price.shipping)
                if gift_amount:
                    price = calculate_price(store=request.store, lines=lines,
                        shipping_cost=shipping_cost, coupon=coupon,
                        additional_discount=loyalty_discount + gift_amount)
                product_ids = [x["product"].id for x in lines if not x["variant"]]
                variant_ids = [x["variant"].id for x in lines if x["variant"]]
                locked = {p.id: p for p in Product.objects.select_for_update().filter(id__in=product_ids)}
                locked_variants = {v.id: v for v in ProductVariant.objects.select_for_update().filter(
                    id__in=variant_ids, product__store=request.store, is_active=True,
                ).select_related("product")}
                levels = list(InventoryLevel.objects.select_for_update().filter(
                    product_id__in=product_ids, warehouse__store=request.store, warehouse__is_active=True,
                ).select_related("warehouse").order_by("warehouse__priority", "warehouse_id"))
                if pickup_outlet:
                    levels = [level for level in levels if level.warehouse_id == pickup_outlet.id]
                by_product = {product_id: [] for product_id in product_ids}
                for level in levels: by_product[level.product_id].append(level)
                insufficient = any(
                    (locked_variants.get(x["variant"].id).available_stock if locked_variants.get(x["variant"].id) else 0) < x["quantity"]
                    if x["variant"] else sum(level.available for level in by_product[x["product"].id]) < x["quantity"]
                    for x in lines if not x["product"].is_preorder and not x["product"].is_digital
                )
                if insufficient:
                    messages.error(request, f"Stok di {pickup_outlet.name} tidak mencukupi. Pilih "
                        "outlet lain atau pengiriman." if pickup_outlet else
                        "Stok berubah. Silakan periksa keranjang.")
                    return redirect("checkout" if pickup_outlet else "cart")
                try:
                    delivery_date, delivery_slot = validate_schedule(request.store, lines,
                        request.POST.get("delivery_date"), request.POST.get("delivery_slot"),
                        lock=True)
                except ScheduleError as error:
                    messages.error(request, str(error))
                    return redirect("checkout")
                order = Order.objects.create(store=request.store,
                    customer_user=request.user if request.user.is_authenticated else None,
                    subtotal=price.subtotal, tax=price.tax,
                    shipping_cost=price.shipping, discount=price.discount, total=price.total,
                    loyalty_discount=loyalty_discount, loyalty_points_redeemed=loyalty_points,
                    gift_card=locked_card if gift_amount else None, gift_card_amount=gift_amount,
                    customer_name=request.POST["customer_name"].strip(), email=request.POST.get("email", "").strip(),
                    phone=phone, shipping_address=(request.POST.get("shipping_address", "").strip()
                        or ("Produk digital" if digital_only else
                            f"Ambil di {pickup_outlet.name}: {pickup_outlet.address}".strip(": "))),
                    pickup_outlet=pickup_outlet,
                    campaign_link_id=attributed_campaign_id(request),
                    province=request.POST.get("province", "").strip(), city=request.POST.get("city", "").strip(),
                    district=request.POST.get("district", "").strip(), village=request.POST.get("village", "").strip(),
                    postal_code=request.POST.get("postal_code", "").strip(), delivery_notes=request.POST.get("delivery_notes", "").strip(),
                    destination_area_id=(live_quote["destination_area_id"] if live_quote else
                        request.POST.get("destination_area_id", "").strip()),
                    payment_provider=payment_choice.provider, payment_method=payment_choice.code,
                    paid_to_store_account=payment_choice.store_account,
                    shipping_provider=live_quote["provider"] if live_quote else selected_shipping.provider,
                    courier_code=live_quote["courier_code"] if live_quote else selected_shipping.code,
                    courier_service_code=live_quote["service_code"] if live_quote else "",
                    payment_expires_at=timezone.now() + PAYMENT_SESSION_CREATION_WINDOW,
                    shipping_service=live_quote["name"] if live_quote else selected_shipping.name,
                    shipping_eta=live_quote["eta"] if live_quote else selected_shipping.eta,
                    coupon_code=coupon.code if coupon else "", idempotency_key=checkout_key,
                    delivery_date=delivery_date, delivery_slot=delivery_slot,
                    delivery_slot_label=delivery_slot.label if delivery_slot else "")
                redeem_for_order(order, loyalty_points)
                redeem_gift_card(locked_card, order, gift_amount)
                for line in lines:
                    variant = locked_variants.get(line["variant"].id) if line["variant"] else None
                    product = variant.product if variant else locked[line["product"].id]
                    item = OrderItem.objects.create(order=order, product=product, variant=variant,
                        name=product.name, sku=variant.sku if variant else product.sku,
                        variant_name=variant.name if variant else "", flash_sale_offer=line["sale_offer"],
                        unit_price=line["unit_price"],
                        quantity=line["quantity"], line_total=line["total"],
                        is_preorder=product.is_preorder, note=line.get("note", ""))
                    if product.is_preorder or product.is_digital:
                        continue  # made to order (quota checked with the date) or downloaded
                    if variant:
                        reserve_variant(item, variant, line["quantity"])
                        continue
                    reserve_from_levels(item, by_product[product.id], line["quantity"])
                provider = order_payment_provider(order)
                order.payment_reference = reserved_reference(provider, order)
                order.save(update_fields=["payment_reference"])
                Customer.objects.update_or_create(store=request.store, phone=phone, defaults={"name": order.customer_name,
                    "email": order.email, "accepts_marketing": request.POST.get("accepts_marketing") == "on"})
                OrderStatusEvent.objects.create(order=order, status="pending", note="Pesanan dibuat")
                if request.POST.get("save_address") == "on" and request.user.is_authenticated:
                    save_checkout_address(request.store, request.user, request.POST, phone)
                if coupon:
                    coupon.used_count += 1
                    coupon.save(update_fields=["used_count"])
            # Stock, coupon and loyalty locks are released before the gateway call. If the process
            # dies here, the creation window above lets the expiry worker release the reservation.
            remember_customer_order(request, order)
            try:
                payment = provider.create_payment(order)
            except ProviderError as error:
                _abandon_unpaid_order(order, coupon)
                request.session["checkout_key"] = uuid.uuid4().hex
                if (order.payment_provider == "doku" and
                        "PLEASE USE ANOTHER PAYMENT METHOD" in str(error)):
                    messages.error(request,
                        "Metode pembayaran online belum tersedia. Silakan coba kembali atau "
                        "hubungi toko untuk pilihan pembayaran lain.")
                else:
                    messages.error(request,
                        "Pembayaran belum dapat dibuat. Silakan coba beberapa saat lagi.")
                return redirect("checkout")
            with transaction.atomic():
                order = Order.objects.select_for_update().get(id=order.id)
                order.payment_reference = payment.reference
                order.payment_checkout_url = payment.checkout_url
                if payment.expires_at:
                    order.payment_expires_at = parse_datetime(payment.expires_at)
                order.save(update_fields=["payment_reference", "payment_checkout_url", "payment_expires_at"])
                PaymentTransaction.objects.create(order=order, provider=order.payment_provider,
                    external_id=payment.reference, status="pending", amount=order.total, currency="IDR")
                OutboxEvent.objects.create(store=request.store, topic="order.created", aggregate_id=str(order.id),
                    payload={"order_id": str(order.id), "phone": order.phone, "email": order.email,
                        "total": str(order.total), "payment_method": order.payment_method})
            request.session["cart"] = {}
            request.session.pop("cart_notes", None)
            request.session.pop("delivery_date", None)
            request.session.pop("checkout_draft", None)
            request.session["checkout_key"] = uuid.uuid4().hex
            record_event(request, "converted", metadata={"order_id": str(order.id),
                "total": str(order.total)}, always=True)
            update_cart_snapshot(request, [], 0)
            return redirect(payment.checkout_url)
    loyalty = (loyalty_account(request.store, request.user)
        if request.store.loyalty_enabled and request.user.is_authenticated else None)
    account_name = request.user.get_full_name() if request.user.is_authenticated else ""
    account_email = request.user.email if request.user.is_authenticated else ""
    addresses = saved_addresses(request.store, request.user)
    saved = {"email": "", "coupon_code": ""} | checkout_prefill(addresses,
        posted=request.method == "POST")
    draft = request.session.get("checkout_draft", {})
    if request.method != "POST":
        saved |= {name: value for name, value in draft.items()
            if name in CHECKOUT_DRAFT_FIELDS and value}
    initial_step = 3 if request.method == "POST" else draft.get("step", 1)
    return render(request, "storefront/checkout.html", {"lines": lines, "subtotal": subtotal, "digital_only": digital_only,
        "shipping_methods": shipping_methods, "shipping_cost": shipping_cost, "discount": discount,
        "idempotency_key": checkout_key,
        "biteship_enabled": biteship_enabled,
        "biteship_configured": biteship_enabled,
        "shipping_provider_name": _shipping_provider_name(), "account_name": account_name,
        "account_email": account_email, "loyalty_account": loyalty,
        "loyalty_discount": loyalty_discount, "loyalty_points": loyalty_points,
        "addresses": addresses, "saved": saved, "initial_step": initial_step,
        "payment_choices": payment_choices, "payment_choice": payment_choice,
        "schedule_needed": schedule_needed, "pickup_outlets": pickup_outlets,
        "pickup_outlet": pickup_outlet,
        "delivery_dates": available_dates(request.store, lines) if schedule_needed else [],
        "chosen_date": request.POST.get("delivery_date") or request.session.get("delivery_date", ""),
        "delivery_slots": slot_options(request.store, None) if schedule_needed else [],
        "has_preorder": any(line["product"].is_preorder for line in lines),
        "trust": store_trust(request.store)})


# What the stepped checkout remembers between steps and visits (personal details stay in the
# server-side session, never in the browser's storage).
CHECKOUT_DRAFT_FIELDS = CustomerAddress.CHECKOUT_FIELDS + ("email", "coupon_code")


@require_POST
def checkout_draft(request):
    """Save the checkout form as the shopper moves between steps, so a reload or a later visit
    picks up where they left off."""
    if not request.store:
        raise Http404
    draft = {name: request.POST.get(name, "").strip()[:500] for name in CHECKOUT_DRAFT_FIELDS
        if name in request.POST}
    try:
        draft["step"] = min(3, max(1, int(request.POST.get("step", 1))))
    except ValueError:
        draft["step"] = 1
    request.session["checkout_draft"] = {**request.session.get("checkout_draft", {}), **draft}
    return JsonResponse({"saved": True})


def delivery_slots(request):
    """Slots and their remaining places for a date, for the checkout date picker."""
    if not request.store:
        raise Http404
    try:
        day = date.fromisoformat(request.GET.get("date", ""))
    except ValueError:
        return JsonResponse({"slots": []})
    return JsonResponse({"slots": [{"id": option["slot"].id, "label": option["slot"].label,
        "remaining": option["remaining"], "full": option["full"]}
        for option in slot_options(request.store, day)]})


def customer_register(request):
    if not request.store or not settings.STOREFRONT_ENABLED:
        # The platform host is the back office: accounts there are set up by the sales team,
        # so there is no self sign-up. Shopper accounts only exist on a store's own address.
        if request.user.is_authenticated:
            return redirect("merchant-dashboard")
        return render(request, "registration/platform_register.html", {
            "sales_url": settings.PLATFORM_COMPANY_URL.rstrip("/") + "/contact"})
    next_url = request.POST.get("next") or request.GET.get("next") or ""
    if not url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        next_url = ""
    if request.user.is_authenticated:
        return redirect(next_url or "account-orders")
    form = CustomerRegistrationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        messages.success(request, "Akun berhasil dibuat. Selamat berbelanja!")
        return redirect(next_url or "account-orders")
    return render(request, "registration/register.html", {"form": form, "next": next_url})


def account_orders(request):
    """Pesanan Saya: status tabs, estimated arrival and next step for every order. Guests see
    the orders this browser placed."""
    if not request.store:
        raise Http404
    orders = buyer_orders(request)
    counts = dict(orders.values_list("status").annotate(total=Count("id")))
    tabs = [{"key": key, "label": label, "count": sum(counts.get(status, 0) for status in statuses)}
        for key, label, statuses in BUYER_TABS]
    tab = request.GET.get("tab", "")
    groups = {key: statuses for key, _, statuses in BUYER_TABS}
    if tab in groups:
        orders = orders.filter(status__in=groups[tab])
    page, page_range, page_query = paginate(request, orders.prefetch_related(
        "items__product", "status_events").order_by("-created_at"), 20)
    reviewed = set(ProductReview.objects.filter(order__in=[order.id for order in page.object_list])
        .values_list("order_id", "product_id"))
    for order in page.object_list:
        order.needs_review = order.status in REVIEWABLE_STATUSES and any(
            (order.id, item.product_id) not in reviewed for item in order.items.all())
        order.eta = estimated_arrival(order)
        order.first_item = next(iter(order.items.all()), None)
        order.more_items = max(0, len(order.items.all()) - 1)
        order.parcel = courier_tracking(order)
    loyalty = (LoyaltyAccount.objects.filter(store=request.store, user=request.user)
        .prefetch_related("transactions").first() if request.user.is_authenticated else None)
    return render(request, "storefront/account_orders.html", {"orders": page.object_list,
        "page_obj": page, "page_range": page_range, "page_query": page_query, "tabs": tabs,
        "tab": tab, "total": sum(counts.values()), "loyalty_account": loyalty})


def order_received(request, order_id):
    """The shopper confirms the parcel arrived, which completes the order."""
    if request.method != "POST" or not request.store:
        raise Http404
    order = get_customer_order_or_404(request, order_id)
    if order.status not in {"shipped", "delivered"}:
        messages.error(request, "Pesanan ini belum dikirim.")
        return redirect("order-detail", order_id=order.id)
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(id=order.id)
        advance_order(locked, "completed", note="Dikonfirmasi diterima oleh pembeli")
    messages.success(request, "Terima kasih! Pesanan selesai.")
    return redirect("order-detail", order_id=order.id)


def order_buy_again(request, order_id):
    """Put the items of a past order back in the cart, as far as stock allows."""
    if request.method != "POST" or not request.store:
        raise Http404
    order = get_customer_order_or_404(request, order_id, queryset=Order.objects.prefetch_related(
        "items__product", "items__variant"))
    cart, added = request.session.get("cart", {}), 0
    for item in order.items.all():
        if not item.product.is_active:
            continue
        variant = item.variant if item.variant and item.variant.is_active else None
        if item.variant_id and variant is None:
            continue
        key = f"v:{variant.id}" if variant else f"p:{item.product_id}"
        available = variant.available_stock if variant else item.product.available_stock
        quantity = min(int(cart.get(key, 0)) + item.quantity, available)
        if quantity > 0:
            cart[key] = quantity
            added += 1
    request.session["cart"] = cart
    if added:
        messages.success(request, f"{added} produk dimasukkan lagi ke keranjang.")
    else:
        messages.error(request, "Produk dari pesanan ini sedang tidak tersedia.")
    return redirect("cart")

@login_required(login_url="/account/login/")
def account_addresses(request, address_id=None):
    if not request.store:
        raise Http404
    addresses = CustomerAddress.objects.filter(store=request.store, user=request.user)
    instance = get_object_or_404(addresses, id=address_id) if address_id else None
    form = CustomerAddressForm(request.POST or None, instance=instance)
    if request.method == "POST" and form.is_valid():
        address = form.save(commit=False)
        address.store, address.user = request.store, request.user
        make_default = address.is_default or not addresses.exclude(id=address.id).exists()
        address.is_default = False
        address.save()
        if make_default:
            address.make_default()
        messages.success(request, "Alamat tersimpan.")
        return redirect("account-addresses")
    return render(request, "storefront/addresses.html", {"addresses": addresses, "form": form,
        "editing": instance})


@login_required(login_url="/account/login/")
def account_address_action(request, address_id, action):
    if request.method != "POST" or not request.store or action not in {"delete", "default"}:
        raise Http404
    address = get_object_or_404(CustomerAddress, id=address_id, store=request.store, user=request.user)
    if action == "default":
        address.make_default()
    else:
        was_default = address.is_default
        address.delete()
        replacement = CustomerAddress.objects.filter(store=request.store, user=request.user).first()
        if was_default and replacement:
            replacement.make_default()
    return redirect("account-addresses")


def order_detail(request, order_id):
    if not request.store: raise Http404
    order = get_customer_order_or_404(
        request, order_id, queryset=Order.objects.prefetch_related(
            "items", "status_events", "tracking_events")
    )
    if request.GET.get("token"):
        remember_customer_order(request, order)  # a payment link: keep it on this device
    from .manual_views import DOWNLOADABLE
    downloads = [item for item in order.items.all() if item.product.is_digital]
    from . import return_requests
    returnable = order.status in return_requests.RETURNABLE_STATUSES
    return_items = [{"item": item, "sizes": return_requests.available_sizes(item),
        "open": return_requests.open_request(item)} for item in order.items.all()] if returnable else []
    return render(request, "storefront/order.html", {"order": order,
        "returnable": returnable, "return_items": return_items,
        "return_sizes": {str(row["item"].id): [{"id": v.id, "name": v.name, "left": v.stock - v.reserved}
            for v in row["sizes"]] for row in return_items},
        "return_requests": order.return_requests.select_related("order_item", "replacement_variant"),
        "return_types": ReturnRequest.TYPES, "return_reasons": ReturnRequest.REASONS,
        "downloads": downloads, "can_download": order.status in DOWNLOADABLE,
        "eta": estimated_arrival(order), "steps": tracker_steps(order),
        "order_code": order_code(order), "parcel": courier_tracking(order),
        "review_items": order_review_items(order), "review_form": OrderReviewForm()})

def track_order(request):
    """Lacak pesanan: a guest finds an order by its number and WhatsApp number, on any device."""
    if not request.store:
        raise Http404
    error = ""
    if request.method == "POST":
        try:
            phone = normalize_indonesian_phone(request.POST.get("phone", ""))
        except ValueError:
            phone = ""
        order = phone and find_guest_order(request.store, request.POST.get("code", ""), phone)
        if order:
            remember_customer_order(request, order)
            return redirect("order-detail", order_id=order.id)
        error = "Pesanan tidak ditemukan. Cek lagi nomor pesanan dan nomor WhatsApp-nya."
    return render(request, "storefront/track_order.html", {"error": error,
        "code": request.POST.get("code", ""), "phone": request.POST.get("phone", "")})


def order_review(request, order_id):
    """Penilaian produk from the order page, for guests and account holders alike: the order
    itself proves the purchase."""
    if request.method != "POST" or not request.store:
        raise Http404
    order = get_customer_order_or_404(request, order_id)
    entry = next((entry for entry in order_review_items(order)
        if str(entry["product"].id) == request.POST.get("product")), None)
    if entry is None:
        messages.error(request, "Penilaian dapat diberikan setelah pesanan diterima.")
        return redirect("order-detail", order_id=order.id)
    form = OrderReviewForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, " ".join(error for errors in form.errors.values()
            for error in errors))
        return redirect(reverse("order-detail", args=[order.id]) + f"#ulasan-{entry['product'].id}")
    save_order_review(order, entry["item"], rating=form.cleaned_data["rating"],
        title=form.cleaned_data["title"].strip(), body=form.cleaned_data["body"].strip(),
        photos=form.cleaned_data["photos"], user=request.user)
    messages.success(request, f"Terima kasih! Penilaian untuk {entry['product'].name} sudah tampil "
        "di halaman produk.")
    return redirect(reverse("order-detail", args=[order.id]) + "#ulasan")


def request_return(request, order_id):
    """The buyer's return or exchange request: item, type, reason, photo, and a size for exchanges."""
    from . import return_requests
    if request.method != "POST" or not request.store: raise Http404
    order = get_customer_order_or_404(request, order_id)
    try:
        ret = return_requests.create_request(order, order_item_id=request.POST.get("order_item"),
            request_type=request.POST.get("request_type", "return_refund"),
            reason=request.POST.get("reason", ""), reason_detail=request.POST.get("reason_detail", ""),
            quantity=request.POST.get("quantity", 1), photo=request.FILES.get("photo"),
            replacement_variant_id=request.POST.get("replacement_variant"))
    except return_requests.ReturnRequestError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Pengajuan " + ("tukar ukuran" if ret.request_type == "exchange"
            else "retur") + " terkirim. Penjual akan memeriksa foto Anda dan memberi kabar.")
    return redirect(reverse("order-detail", args=[order.id]) + "#pengembalian")

def _staff_store(request):
    stores = Store.objects.filter(owner=request.user) | Store.objects.filter(staff_members__user=request.user)
    stores = stores.distinct().order_by("name")
    requested = str(request.GET.get("store") or request.POST.get("store") or "").strip()
    if requested.isdigit() and stores.filter(id=requested).exists():   # junk (a slug, text) is ignored
        request.session["merchant_store_id"] = int(requested)
    store = stores.filter(id=request.session.get("merchant_store_id")).first() or stores.first()
    if store:
        request.session["merchant_store_id"] = store.id
        from apps.shops import currency
        currency.activate(store.currency)  # every amount on this page in the company's book currency
        from apps.shops import rls
        rls.narrow(store)
        return store
    raise Http404


def _approvals_pending(store, user):
    from apps.accounting.approvals import pending_count
    return pending_count(store, user) or None


def _merchant_context(request, store, **context):
    from apps.shops.models import Customer as _Customer
    stores = (Store.objects.filter(owner=request.user) |
        Store.objects.filter(staff_members__user=request.user)).distinct().order_by("name")
    role = "admin" if store.owner_id == request.user.id else store.staff_members.get(user=request.user).role
    # The accounting roles look like an older role on screen (see permissions.SCREEN_ROLE) and are named
    # for what they are; the auditor is read-only like a viewer.
    from apps.shops import permissions as _permissions
    real_role = "owner" if store.owner_id == request.user.id else role
    is_auditor = role == "accountant"
    role_label = _permissions.ROLE_LABELS[role] if role in _permissions.SCREEN_ROLE else ""
    role = _permissions.screen_role(role)
    pending_count = _Customer.objects.filter(store=store, status=_Customer.STATUS_PENDING).count()
    from apps.shops import currency as _currency
    from apps.shops.trial import sales_contact, trial_state
    return {"merchant_store": store, "merchant_stores": stores, "merchant_role": role,
        "trial": trial_state(store), "sales_contact": sales_contact(),
        "book_currency": _currency.for_store(store),
        "merchant_role_label": role_label, "merchant_is_accountant": is_auditor, "merchant_real_role": real_role,
        "approvals_pending": _approvals_pending(store, request.user),
        "merchant_is_owner": store.owner_id == request.user.id,
        "merchant_store_url": store_url(store), "merchant_preview_url": preview_url(store),
        "pending_customers_count": pending_count,
        "partner_visit": _partner_visit(request.user, store),
        "plan_term": _plan_term(store) if real_role in ("owner", "admin", "manager", "finance") else None,
        **_onboarding(request, store, real_role), **context}


def _onboarding(request, store, real_role):
    """Tours and the setup checklist only for new people and new companies (``start_guide.setup_widget``)."""
    from . import start_guide
    return {"tour_new": start_guide.is_new_user(request.user),
            "setup_widget_due": start_guide.setup_widget_due(request, store, real_role)}


def _partner_visit(user, store):
    from apps.shops.partner_access import is_partner_visit
    return is_partner_visit(user, store)


def _plan_term(store):
    """The account menu's "Pro · aktif s.d. 25 Des 2026": the paid plan's end, else the trial's."""
    from django.utils import timezone as _tz
    subscription = getattr(store, "subscription", None)
    if subscription is not None and subscription.plan.is_paid and subscription.current_period_end:
        name, end = subscription.plan.name, subscription.current_period_end
    elif store.trial_ends_at:
        name, end = "Masa coba", store.trial_ends_at
    else:
        return None
    left = (end - _tz.now()).total_seconds()
    return {"name": name, "ends_at": end, "ended": left <= 0,
        "days_left": max(0, -(-int(left) // 86400)), "soon": 0 < left <= 14 * 86400}


def _require_editor(request, store):
    if store.owner_id == request.user.id:
        return
    from apps.shops.permissions import roles
    membership = store.staff_members.filter(user=request.user).first()
    if not membership or membership.role not in roles("catalog.edit"):
        raise Http404


READ_ONLY_PAGES = {"viewer", "finance"}


def _require_roles(request, store, roles):
    if store.owner_id == request.user.id:
        return
    member = store.staff_members.filter(user=request.user).first()
    if member and member.role == "accountant":
        # An accountant or auditor reads everything financial and downloads it, and changes nothing.
        if request.method in {"GET", "HEAD"} and set(roles) & READ_ONLY_PAGES:
            return
        raise Http404
    if not store.staff_members.filter(user=request.user, role__in=roles).exists():
        raise Http404


MERCHANT_PAGE_SIZE = 50
# Smallest DOKU Lakuin balance a seller can ask to have transferred.
MIN_PLATFORM_PAYOUT = Decimal(10000)


@login_required(login_url="/login/")
def merchant_dashboard(request):
    if request.user.is_superuser and not (Store.objects.filter(owner=request.user).exists()
            or Store.objects.filter(staff_members__user=request.user).exists()):
        return redirect("partner-install")  # the platform partner has no store of their own: install one
    store = _staff_store(request)
    if store.owner_id != request.user.id and store.staff_members.filter(user=request.user, role="cashier").exists():
        return redirect("pos-app")  # a cashier's home is the kiosk, not the back office
    board = _owner_board(request, store)
    if request.GET.get("papan"):
        if not board:
            raise Http404
        return render(request, "merchant/_owner_board_body.html", board["read"]())
    revenue_statuses = {"paid", "confirmed", "allocated", "picking", "packed", "shipped",
        "delivered", "completed", "refund_requested", "partially_refunded", "refunded"}
    realized = Order.objects.filter(store=store, status__in=revenue_statuses)
    totals = realized.aggregate(revenue=Sum("total"), orders=Count("id"))
    order_count = totals["orders"] or 0
    revenue = totals["revenue"] or Decimal(0)
    low_stock_products = annotate_available_stock(Product.objects.filter(store=store, is_active=True)
        ).filter(stock_available__lte=5)
    low_stock_count = low_stock_products.count()
    low_stock = list(low_stock_products.order_by("stock_available", "name")[:8])
    recent = Order.objects.filter(store=store).order_by("-created_at")[:8]
    from .scope import kept_out
    queue = store.orders.exclude(pk__in=kept_out(store.orders.all()).values("pk"))
    fulfillment = {status: queue.filter(status=status).count() for status in
        ("paid", "confirmed", "allocated", "picking", "packed", "shipped")}
    now = timezone.now()
    today = timezone.localdate()
    today_orders = realized.filter(created_at__date=today)
    today_totals = today_orders.aggregate(gross=Sum("total"), orders=Count("id"))
    today_gross = today_totals["gross"] or Decimal(0)
    today_refunds = (Refund.objects.filter(order__store=store, status="succeeded",
        updated_at__date=today).aggregate(total=Sum("amount"))["total"] or Decimal(0))
    today_paid = today_orders.count()
    today_aov = today_gross / today_paid if today_paid else Decimal(0)
    customer_first_orders = (realized.values("phone").annotate(first_order=Min("created_at")))
    new_customers = sum(1 for row in customer_first_orders
        if timezone.localtime(row["first_order"]).date() == today)
    today_customer_phones = set(today_orders.values_list("phone", flat=True))
    repeat_customers = max(0, len(today_customer_phones) - new_customers)
    failed_integrations = OutboxEvent.objects.filter(store=store, status="failed").count()
    pending_events = OutboxEvent.objects.filter(store=store, status__in={"pending", "processing"})
    oldest_pending = pending_events.order_by("created_at").values_list("created_at", flat=True).first()
    queue_backlogged = pending_events.count() >= 100 or bool(
        oldest_pending and oldest_pending < now - timedelta(minutes=5))
    notification_failures = OutboxEvent.objects.filter(store=store, status="failed",
        topic__in={"order.created", "payment.received", "order.status_changed", "order.refunded"}).count()
    payment_errors = PaymentTransaction.objects.filter(order__store=store, status="failed").count()
    reconciliation_mismatches = PaymentTransaction.objects.filter(order__store=store,
        reconciled=False).exclude(status="pending").count()
    shipping_problems = store.orders.filter(status="packed", tracking_number="",
        created_at__lt=now - timedelta(hours=24)).count()
    operational_health = [
        {"name": "Aplikasi", "state": "healthy", "label": "Normal"},
        {"name": "Database", "state": "healthy", "label": "Normal"},
        {"name": "Pembayaran", "state": "issue" if payment_errors or reconciliation_mismatches else "healthy",
            "label": "Ada kendala" if payment_errors or reconciliation_mismatches else "Normal"},
        {"name": "Pengiriman", "state": "issue" if shipping_problems else "healthy",
            "label": "Ada kendala" if shipping_problems else "Normal"},
        {"name": "Email", "state": "issue" if notification_failures else "healthy",
            "label": "Ada kendala" if notification_failures else "Normal"},
        {"name": "Antrean", "state": "issue" if queue_backlogged else "healthy",
            "label": "Menumpuk" if queue_backlogged else "Normal"},
    ]
    engagement = engagement_summary(store)
    setup = setup_steps(store)
    setup_done = sum(step.done for step in setup)
    live_state = store_state(store)
    loyalty = LoyaltyAccount.objects.filter(store=store).aggregate(
        members=Count("id"), outstanding=Sum("balance"), earned=Sum("lifetime_earned"))
    from apps.accounting.todo import todo_items
    from apps.billing.modules import full_books
    from apps.channels.recon import todo_items as marketplace_todo
    from apps.shops import permissions
    everything = full_books(store)   # Starter (marketplace package): no books tiles, setup or finance rows
    books_setup = books_setup_steps(store) if everything else []
    return render(request, "merchant/dashboard.html", _merchant_context(request, store,
        books=_books_summary(request, store, today) if everything else None,
        books_setup=books_setup if not all(step.done for step in books_setup) else [],
        books_setup_done=sum(step.done for step in books_setup),
        finance_todo=(todo_items(store, today, request.user) if everything else []) + (
            marketplace_todo(store, today, full_books=everything)
            if permissions.can(request.user, store, "channels.income") else []), live_state=live_state, revenue=revenue, order_count=order_count, average_order=(revenue / order_count if order_count else 0),
        customer_count=store.customers.count(), pending_count=queue.filter(status="pending").count(),
        low_stock=low_stock, **(board["controls"] if board else {}),
        low_stock_count=low_stock_count, recent_orders=recent,
        fulfillment=fulfillment, failed_integrations=failed_integrations,
        reconciliation_mismatches=reconciliation_mismatches, today_gross=today_gross,
        today_net=today_gross - today_refunds, today_orders=today_totals["orders"] or 0,
        today_paid=today_paid, today_aov=today_aov, today_new_customers=new_customers,
        today_repeat_customers=repeat_customers, today_refunds=today_refunds,
        payment_errors=payment_errors, shipping_problems=shipping_problems,
        notification_failures=notification_failures, queue_pending=pending_events.count(),
        queue_backlogged=queue_backlogged, operational_health=operational_health,
        engagement=engagement, loyalty=loyalty, setup=setup, setup_done=setup_done,
        subscription_status=subscription_status(store),
        to_ship=sum(fulfillment.values()), problem_count=payment_errors + reconciliation_mismatches
            + failed_integrations + shipping_problems,
        transfers_to_confirm=queue.filter(status="pending",
            payment_provider="bank_transfer").count(),
        month_revenue=realized.filter(created_at__gte=now - timedelta(days=30)).aggregate(t=Sum("total"))["t"]
            or Decimal(0)))


def _owner_board(request, store):
    """Beranda's sales board (sizes, regions, products that filter each other): the Dasbor analisis's figures, for
    whoever may open that page. ``None`` hides it; ``read`` does the reading only when the board asks for it."""
    from apps.channels import insights
    from apps.shops import permissions, sites, staff_menus
    menu = staff_menus.allowed(request.user, store)
    if (not permissions.can(request.user, store, "reports.view") or sites.limited(request.user, store)
            or (menu is not None and not staff_menus.page_open(menu, reverse("merchant-analysis-dashboard"),
                "merchant-analysis-dashboard"))):
        return None
    sold_in = set(store.orders.order_by().values_list("channel", flat=True).distinct())
    keys = ("range", "ukur", "channel", "ukuran", "provinsi", "kota", "produk")

    def read():
        params = {k: request.GET[k] for k in keys if request.GET.get(k)}
        region = "kota" if params.get("provinsi") else "provinsi"
        return {"a": insights.variant_dashboard(store, {"range": "30d", "ukur": "omzet", **params, "baris": region,
            "kolom": "ukuran"})}
    return {"read": read, "controls": {
        "board_periods": [("7d", "7 hari"), ("30d", "30 hari"), ("90d", "90 hari"), ("12m", "12 bulan")],
        "board_measures": [("omzet", "Omzet"), ("unit", "Unit")],
        "board_channels": [(code, label) for code, label in Order.CHANNELS if code in sold_in]}}


def _books_summary(request, store, today):
    """Beranda's first row: where the company's money stands, read from the ledger. Only for people
    who may read the books; everyone else keeps the sales tiles."""
    from apps.shops import permissions
    role = "admin" if store.owner_id == request.user.id else (
        store.staff_members.filter(user=request.user).values_list("role", flat=True).first() or "")
    if role != "accountant" and not permissions.holds(role, "books.view"):
        return None
    from apps.accounting import bank, reports
    from apps.accounting.payables import aging as payables_aging
    from apps.tax.receivables import aging as receivables_aging
    profit = reports.profit_and_loss(store, today.replace(day=1), today)
    return {"cash": sum(bank.balances(store).values(), Decimal(0)),
        "ar": receivables_aging(store, today)[1]["total"], "ap": payables_aging(store, today)[1]["total"],
        "net": profit["totals"]["net"]["amount"], "revenue": profit["totals"]["revenue"]["amount"]}


def _order_kpis(orders, own=None):
    """The numbers the page opens with: today's sales and orders (of the orders on screen) and what waits
    for the seller. ``own`` is what the store packs and ships itself: a marketplace moves its own parcels."""
    from django.utils import timezone as tz
    today = tz.localdate()
    paid = {"paid", "confirmed", "allocated", "picking", "packed", "shipped", "delivered", "completed"}
    todays = orders.filter(created_at__date=today)
    return {
        "revenue": todays.filter(status__in=paid).aggregate(t=Sum("total"))["t"] or 0,
        "orders": todays.exclude(status__in={"cancelled", "payment_failed"}).count(),
        "to_check": (orders if own is None else own).filter(status="pending").count(),
        "to_ship": (orders if own is None else own).filter(
            status__in={"paid", "confirmed", "allocated", "picking", "packed"}).count(),
    }


@login_required(login_url="/login/")
def merchant_orders_view(request):
    """Save what Pesanan shows this person when opened: every order, or without marketplace orders."""
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    from apps.channels import import_prefs
    pref = import_prefs.save_orders_view(request.user, store, request.POST.get("view", "all"))
    messages.success(request, "Tampilan bawaan Pesanan disimpan: " + pref.get_orders_view_display().lower() + ".")
    return redirect(reverse("merchant-orders") + "?tab=all")


@login_required(login_url="/login/")
def merchant_orders(request):
    from .scope import MARKETPLACE_CHANNELS, marketplace_orders, website_orders
    store = _staff_store(request)
    # What is shown: "?sumber=web" website, manual and cash-register orders only; "?sumber=all" everything
    # except imports the importer chose to keep out of Pesanan; "?sumber=semua" those too. Without the parameter
    # the person's saved view applies (Impor pesanan / Pesanan "Jadikan tampilan bawaan"), else "all". Picking a
    # marketplace channel always shows marketplace orders.
    from apps.channels import import_prefs
    pref = import_prefs.get(request.user, store)
    chosen = set(request.GET.getlist("channel")) | {c for v in request.GET.getlist("channel") for c in v.split(",")}
    sumber = request.GET.get("sumber") or pref.orders_view
    if sumber not in {"web", "all", "semua"}:
        sumber = "all"
    web_only = sumber == "web" and not (chosen & MARKETPLACE_CHANNELS)
    with_marketplace = not web_only
    hidden_marketplace = marketplace_orders(store).count() if web_only else 0
    all_orders = website_orders(store) if web_only else Order.objects.filter(store=store).exclude(order_type="opening")
    hidden_imports = 0
    if not web_only and sumber != "semua":
        from .scope import kept_out as kept_out_of
        kept_out = kept_out_of(all_orders)
        hidden_imports = kept_out.count()
        all_orders = all_orders.exclude(pk__in=kept_out.values("pk"))
    # Old clean-ups renamed superseded copies of an order to "<id>~dibersihkan": cancelled leftovers that were
    # never sales. They stay in the data but are hidden here unless asked for (?arsip=1).
    show_archive = request.GET.get("arsip") == "1"
    archived_count = all_orders.filter(external_order_id__endswith="~dibersihkan").count()
    if not show_archive:
        all_orders = all_orders.exclude(external_order_id__endswith="~dibersihkan")
    orders = all_orders.select_related("pickup_outlet", "channel_order").prefetch_related("items",
        "tracking_events").order_by("-created_at")
    try:
        orders = orders.filter(delivery_date=date.fromisoformat(request.GET.get("date", "")))
    except ValueError:
        pass
    outlet = request.GET.get("outlet", "")
    if outlet.isdigit():
        orders = orders.filter(pickup_outlet_id=int(outlet))
    order_type_filter = request.GET.get("order_type", "")
    if order_type_filter:
        orders = orders.filter(order_type=order_type_filter)
    # Search, channels (several), period, amount: the same filter as the invoice list. The order
    # page also finds a parcel by its tracking number, payment reference or short #id.
    from apps.accounting.views import render_partial
    from apps.channels.invoice_filters import (
        KEYS,
        PRESETS,
        SORTS,
        apply_filters,
        apply_sort,
        date_range,
        values,
    )
    query = request.GET.get("q", "").strip()
    shared = request.GET.copy()
    shared.pop("q", None)
    shared.pop("status", None)  # the order page already applied status above
    base = orders
    orders, active_filters = apply_filters(orders, shared, date.today())
    if query:
        from apps.channels.invoice_filters import search
        matches = models.Q(pk__in=search(base, query).values("pk")) | models.Q(
            tracking_number__icontains=query) | models.Q(payment_reference__icontains=query)
        if re.fullmatch(r"[0-9a-fA-F]{4,8}", query):  # the short #id shown on each order
            matches |= models.Q(id__startswith=query.lower())
        orders = orders.filter(matches)
        active_filters.insert(0, {"label": f"Cari “{query}”", "keys": ["q"]})
    # Tab counts follow every filter above (channel, period, search), so the numbers on the tabs and the
    # list below always agree. The three work-queue tabs count only what the store packs and ships itself:
    # a marketplace moves its own parcels.
    scoped = orders
    counts = dict(scoped.order_by().values_list("status").annotate(total=Count("id")))
    queue_counts = dict(scoped.exclude(pk__in=marketplace_orders(store).values("pk")).order_by()
        .values_list("status").annotate(total=Count("id")))
    tabs = [{"key": key, "label": label,
        "count": sum((queue_counts if index < 3 else counts).get(status, 0) for status in statuses)}
        for index, (key, label, statuses) in enumerate(ORDER_GROUPS)]
    group = request.GET.get("tab")
    if group not in {tab["key"] for tab in tabs} | {"all"}:
        # Open where the work is: payments to check, then orders to pack, then to ship.
        group = next((tab["key"] for tab in tabs[:3] if tab["count"]), "all")
    if group != "all":
        orders = orders.filter(status__in={key: statuses for key, _, statuses in ORDER_GROUPS}[group])
        if group in {key for key, _, _ in ORDER_GROUPS[:3]}:
            orders = orders.exclude(pk__in=marketplace_orders(store).values("pk"))
    status = request.GET.get("status")
    if status:
        orders = orders.filter(status=status)
    sort = request.GET.get("sort", "")
    if sort and group not in {"pack", "ship"}:
        orders = apply_sort(orders, sort)
    elif group in {"pack", "ship"}:
        # Scheduled orders first, by the day they must leave.
        orders = orders.order_by(F("delivery_date").asc(nulls_last=True), "created_at")
    channel_filter = values(request.GET, "channel")
    start, end, _label = date_range(request.GET, date.today())
    date_from = request.GET.get("date_from") or (start.isoformat() if start and not request.GET.get("range") else "")
    date_to = request.GET.get("date_to") or (end.isoformat() if end and not request.GET.get("range") else "")
    page, page_range, page_query = paginate(request, orders, MERCHANT_PAGE_SIZE)
    for order in page.object_list:
        order.available_statuses = allowed_order_transitions(order)
        order.can_book_shipment = can_book_shipment(order)
        order.courier_label = has_courier_label(order)
        order.courier_name = courier_name(order.courier_code)
        order.booking_pending = is_booking_pending(order)
        parcel = courier_tracking(order)
        order.whatsapp_url = _whatsapp_link(order.phone,
            f"Halo {order.customer_name}, terima kasih sudah berbelanja di {store.name}. "
            f"Pesanan #{str(order.id)[:8]}" + (f" sudah dikirim dengan {parcel['name']}, "
                f"nomor resi {parcel['number']}." + (f" Lacak di {parcel['url']}" if parcel["url"]
                else "") if parcel else ""))
    from urllib.parse import urlencode
    return render_partial(request, "merchant/orders.html", "merchant/_orders_list.html",
        _merchant_context(request, store,
        orders=page.object_list, page_obj=page, page_range=page_range, page_query=page_query,
        active_filters=active_filters, presets=PRESETS, sorts=SORTS, sort=sort or "newest",
        with_marketplace=with_marketplace, hidden_marketplace=hidden_marketplace, hidden_imports=hidden_imports,
        sumber=sumber, saved_view=pref.orders_view,
        archived_count=archived_count, show_archive=show_archive,
        marketplace_chosen=bool(chosen & MARKETPLACE_CHANNELS),
        has_printable=any(order.can_print_label for order in page.object_list),
        can_set_resi=store.owner_id == request.user.id or store.staff_members.filter(user=request.user,
            role__in=FULFILMENT_ROLES).exists(),
        kpi=_order_kpis(all_orders, own=website_orders(store)),
        range_preset=request.GET.get("range", ""), channel_selected=channel_filter,
        filter_query=urlencode([(k, v) for k in (*KEYS, "sumber", "arsip") if k not in {"inv", "status", "crm"}
            for v in (values(request.GET, k) if k == "channel" else [request.GET.get(k, "")]) if v]),
        filter_query_all=urlencode([(k, v) for k in KEYS if k not in {"inv", "status", "crm"}
            for v in (values(request.GET, k) if k == "channel" else [request.GET.get(k, "")]) if v]),
        tabs=tabs, tab=group, query=query, total=scoped.count(),
        outlets=Warehouse.objects.filter(store=store, is_outlet=True),
        statuses=Order.STATUS, fulfillment_methods=Order.FULFILLMENT_METHODS,
        tracking_sync=bool(settings.BITESHIP_API_KEY or settings.RAJAONGKIR_API_KEY),
        channel_filter=channel_filter, order_type_filter=order_type_filter,
        date_from=date_from, date_to=date_to,
        channels=Order.CHANNELS, order_types=Order.ORDER_TYPES))


@login_required(login_url="/login/")
def merchant_abshop(request):
    """Mitra & Reseller order management: sell-in, sell-through, billing queue."""
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "manager", "finance", "viewer"})

    base_qs = Order.objects.filter(store=store).filter(
        models.Q(channel="abshop") |
        models.Q(order_type__in=["reseller_sell_in", "reseller_sell_through"])
    )
    orders = base_qs.select_related("pickup_outlet", "consignment_partner").prefetch_related("items__product",
        "items__variant").order_by("-created_at")

    source_filter = request.GET.get("source", "")
    if source_filter:
        orders = orders.filter(ab_shop_source=source_filter)
    billing_filter = request.GET.get("billing", "")
    if billing_filter:
        orders = orders.filter(abshop_billing_status=billing_filter)
    order_type_filter = request.GET.get("order_type", "")
    if order_type_filter:
        orders = orders.filter(order_type=order_type_filter)
    date_from = request.GET.get("date_from", "")
    date_to = request.GET.get("date_to", "")
    try:
        if date_from:
            orders = orders.filter(created_at__date__gte=date.fromisoformat(date_from))
    except ValueError:
        date_from = ""
    try:
        if date_to:
            orders = orders.filter(created_at__date__lte=date.fromisoformat(date_to))
    except ValueError:
        date_to = ""
    query = request.GET.get("q", "").strip()
    if query:
        orders = orders.filter(
            models.Q(customer_name__icontains=query) | models.Q(phone__icontains=query)
        )

    sell_in_qs = base_qs.filter(order_type="reseller_sell_in")
    summary = {
        "total": base_qs.count(),
        "unbilled": sell_in_qs.filter(abshop_billing_status="unbilled").count(),
        "total_amount": sell_in_qs.aggregate(s=Sum("total"))["s"] or 0,
    }

    page, page_range, page_query = paginate(request, orders, MERCHANT_PAGE_SIZE)
    for order in page.object_list:
        order.abshop_total = sum(
            (item.effective_ab_shop_price or item.unit_price) * item.quantity
            for item in order.items.all()
        )

    return render(request, "merchant/abshop.html", _merchant_context(request, store,
        orders=page.object_list, page_obj=page, page_range=page_range, page_query=page_query,
        summary=summary, query=query,
        source_filter=source_filter, billing_filter=billing_filter,
        order_type_filter=order_type_filter, date_from=date_from, date_to=date_to,
        ab_shop_sources=Order.AB_SHOP_SOURCES,
        billing_statuses=Order.ABSHOP_BILLING_STATUSES,
        order_types=Order.ORDER_TYPES))


RETURN_ROLES = roles("returns.manage")
# The list's tabs: what still needs work, what is done (refunds and exchanges), what was refused.
RETURN_TABS = {"open": ("requested", "approved", "item_received", "inspected", "replacement_sent"),
    "done": ("refunded", "completed"), "rejected": ("rejected",)}
RETURN_TAB_LABELS = [("open", "Perlu diproses"), ("done", "Selesai"), ("rejected", "Ditolak")]
SWAP_TYPE = "invoice_exchange"   # the type filter's value for exchanges made with "Tukar barang" on an invoice


@login_required(login_url="/login/")
def merchant_returns(request):
    """Merchant-side return & exchange request list."""
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "manager", "ops", "viewer"})

    from apps.accounting.views import render_partial
    from apps.channels.invoice_filters import PRESETS, date_range, values

    base = ReturnRequest.objects.filter(order__store=store)
    returns = base.select_related("order", "order__invoice", "order_item__product", "replacement_variant",
        "credit_note").order_by("-created_at")

    status_filter = request.GET.get("status", "")
    if status_filter in RETURN_TABS:
        returns = returns.filter(status__in=RETURN_TABS[status_filter])
    elif status_filter:
        returns = returns.filter(status=status_filter)
    type_filter = request.GET.get("type", "")
    if type_filter:
        returns = returns.filter(request_type=type_filter)
    channels = values(request.GET, "channel")
    if channels:
        returns = returns.filter(order__channel__in=channels)
    start, end, _label = date_range(request.GET, date.today())
    if start:
        returns = returns.filter(created_at__date__gte=start)
    if end:
        returns = returns.filter(created_at__date__lte=end)
    query = request.GET.get("q", "").strip()
    if query:
        returns = returns.filter(
            models.Q(order__customer_name__icontains=query) | models.Q(order__phone__icontains=query)
            | models.Q(order__invoice_number__icontains=query)
            | models.Q(order__external_order_id__icontains=query)
            | models.Q(order_item__name__icontains=query) | models.Q(order_item__sku__icontains=query)
        )
    names = dict(Order.CHANNELS)
    channel_counts = [{"code": row["order__channel"], "label": names.get(row["order__channel"], row["order__channel"]),
        "count": row["n"]} for row in base.values("order__channel").annotate(n=Count("id")).order_by("-n")]

    counts = {}
    for status_key, _ in ReturnRequest.STATUS:
        counts[status_key] = ReturnRequest.objects.filter(order__store=store, status=status_key).count()

    # Exchanges made with "Tukar barang" on an invoice live on this page too: one list, newest first. An invoice
    # exchange is done at once (credit note + replacement invoice), so it counts as "Selesai".
    from apps.tax.models import InvoiceExchange
    swaps_all = InvoiceExchange.objects.filter(store=store)
    counts["completed"] = counts.get("completed", 0) + swaps_all.count()
    swaps = swaps_all.select_related("original_invoice__order", "original_item", "credit_note", "replacement_invoice")
    if type_filter and type_filter != SWAP_TYPE or status_filter and status_filter not in {"completed", "done"}:
        swaps = swaps.none()
    if type_filter == SWAP_TYPE:
        returns = returns.none()
    if channels:
        swaps = swaps.filter(original_invoice__order__channel__in=channels)
    if start:
        swaps = swaps.filter(created_at__date__gte=start)
    if end:
        swaps = swaps.filter(created_at__date__lte=end)
    if query:
        swaps = swaps.filter(models.Q(original_invoice__buyer_name__icontains=query)
            | models.Q(original_invoice__number__icontains=query) | models.Q(original_item__sku__icontains=query)
            | models.Q(original_item__description__icontains=query) | models.Q(replacement_sku__icontains=query)
            | models.Q(original_invoice__order__external_order_id__icontains=query))
    for row in swaps_all.values("original_invoice__order__channel").annotate(n=Count("id")):
        code = row["original_invoice__order__channel"]
        found = next((c for c in channel_counts if c["code"] == code), None)
        if found:
            found["count"] += row["n"]
        else:
            channel_counts.append({"code": code, "label": names.get(code, code), "count": row["n"]})
    entries = sorted([*({"kind": "return", "obj": r, "at": r.created_at} for r in returns),
        *({"kind": "swap", "obj": x, "at": x.created_at} for x in swaps)], key=lambda e: e["at"], reverse=True)

    page, page_range, page_query = paginate(request, entries, MERCHANT_PAGE_SIZE)
    return render_partial(request, "merchant/returns.html", "merchant/_returns_list.html", _merchant_context(request, store,
        channel_counts=channel_counts, channel_selected=channels, presets=PRESETS,
        range_preset=request.GET.get("range", ""),
        date_from=request.GET.get("date_from") or (start.isoformat() if start and not request.GET.get("range") else ""),
        date_to=request.GET.get("date_to") or (end.isoformat() if end and not request.GET.get("range") else ""),
        returns=page.object_list, page_obj=page, page_range=page_range, page_query=page_query,
        query=query, status_filter=status_filter, type_filter=type_filter,
        statuses=[(key, label, sum(counts.get(s, 0) for s in RETURN_TABS[key])) for key, label in RETURN_TAB_LABELS],
        types=[*ReturnRequest.TYPES, (SWAP_TYPE, "Tukar barang (invoice)")], counts=counts,
        may_return=store.owner_id == request.user.id or store.staff_members.filter(
            user=request.user, role__in=RETURN_ROLES).exists()))


@login_required(login_url="/login/")
def merchant_return_photo(request, return_id):
    """The photo of a returned item, for the company's own team only."""
    import mimetypes

    from django.core.files.storage import default_storage
    from django.http import FileResponse
    store = _staff_store(request)
    _require_roles(request, store, RETURN_ROLES)
    ret = get_object_or_404(ReturnRequest, pk=return_id, order__store=store)
    if not ret.photo:
        raise Http404
    try:
        file = ret.photo.open("rb")
    except FileNotFoundError:      # uploaded before photos were private: still in the old folder
        if not default_storage.exists(ret.photo.name):
            raise Http404 from None
        file = default_storage.open(ret.photo.name, "rb")
    kind = mimetypes.guess_type(ret.photo.name)[0]
    reply = FileResponse(file, content_type=kind if kind in {"image/png", "image/jpeg", "image/webp"}
        else "application/octet-stream")
    reply["Cache-Control"] = "private, no-store"
    reply["X-Content-Type-Options"] = "nosniff"
    return reply


@login_required(login_url="/login/")
def merchant_return_detail(request, return_id):
    """Merchant-side return/exchange detail with status transition actions."""
    store = _staff_store(request)
    _require_roles(request, store, RETURN_ROLES)
    ret = get_object_or_404(ReturnRequest, pk=return_id, order__store=store)

    from apps.accounting.bank import bank_accounts
    from apps.shops.audit import trail as audit_trail
    from apps.tax import returns as return_service

    if request.method == "POST":
        action = request.POST.get("action")
        STATUS_TRANSITIONS = {
            "approve": ("requested", "approved"),
            "reject": ("requested", "rejected"),
            "mark_received": ("approved", "item_received"),
            "mark_inspected": ("item_received", "inspected"),
            "complete": ("replacement_sent", "completed"),
        }
        if action == "upload_photo":
            from . import return_requests
            try:
                return_requests.validate_photo(request.FILES.get("photo"))
            except return_requests.ReturnRequestError as error:
                messages.error(request, str(error))
            else:
                ret.photo = request.FILES["photo"]
                ret.save(update_fields=["photo", "updated_at"])
                messages.success(request, "Foto bukti disimpan.")
            return redirect("merchant-return-detail", return_id=return_id)
        if action == "settle_now":   # goods already here: settle without approve / receive / inspect
            bank = next((b for b in bank_accounts(store) if str(b.pk) == request.POST.get("bank_account")), None)
            try:
                issued_on = date.fromisoformat(request.POST.get("issued_on", ""))
            except ValueError:
                issued_on = timezone.localdate()
            method = request.POST.get("refund_method")
            if method == "platform" and ret.order.channel not in return_service.CreditNote.MARKETPLACE_CHANNELS:
                method = "credit"
            try:
                note = return_service.settle_received(ret, condition=request.POST.get("condition", ""),
                    issued_on=issued_on, bank_account=bank, actor=request.user,
                    excess_action=method if method in {"refund", "platform"} else "credit")
            except return_service.ReturnError as error:
                messages.error(request, f"Retur belum diselesaikan: {error}")
            else:
                AuditLog.objects.create(store=store, actor=request.user, action="return.settled_at_once",
                    object_type="ReturnRequest", object_id=str(ret.pk), details={"credit_note": note.number})
                messages.success(request, f"Retur selesai: nota kredit {note.number}"
                    f"{' dan barang kembali ke stok' if ret.condition == 'good' else ''}"
                    f"{'; barang dipakai untuk promosi (biaya 6250)' if ret.condition == 'promo' else ''}.")
            return redirect("merchant-return-detail", return_id=return_id)
        if action == "approve" and not ret.photo:
            messages.error(request, "Foto barang belum ada. Minta pembeli mengirim foto, atau unggah "
                "foto yang Anda terima, lalu setujui.")
            return redirect("merchant-return-detail", return_id=return_id)
        if action in STATUS_TRANSITIONS:
            from_status, to_status = STATUS_TRANSITIONS[action]
            if ret.status == from_status:
                if action == "mark_inspected":
                    condition = request.POST.get("condition", "")
                    if condition not in dict(ReturnRequest.CONDITIONS) or (
                            condition == "promo" and ret.request_type != "return_refund"):
                        messages.error(request, "Pilih kondisi barang: layak jual atau rusak.")
                        return redirect("merchant-return-detail", return_id=return_id)
                    ret.condition = condition
                ret.status = to_status
                admin_notes = request.POST.get("admin_notes", "").strip()
                if admin_notes:
                    ret.admin_notes = admin_notes
                if action == "mark_received":
                    ret.return_tracking_number = request.POST.get("return_tracking_number",
                        ret.return_tracking_number)
                    ret.return_courier = request.POST.get("return_courier", ret.return_courier)
                ret.save()
                messages.success(request, f"Status retur diperbarui: {ret.get_status_display()}")
                AuditLog.objects.create(store=store, actor=request.user,
                    action="return.status_updated", object_type="ReturnRequest",
                    object_id=str(ret.pk), details={"from": from_status, "to": to_status})
        elif action in {"settle_refund", "settle_exchange"}:
            try:
                if action == "settle_refund":
                    quantities = {}
                    for line in ret.order.items.all():
                        try:
                            quantities[line.pk] = int(request.POST.get(f"qty_{line.pk}") or 0)
                        except ValueError:
                            quantities[line.pk] = 0
                    bank = next((b for b in bank_accounts(store)
                        if str(b.pk) == request.POST.get("bank_account")), None)
                    try:
                        issued_on = date.fromisoformat(request.POST.get("issued_on", ""))
                    except ValueError:
                        issued_on = timezone.localdate()
                    note = return_service.settle_refund(ret, quantities=quantities,
                        issued_on=issued_on, bank_account=bank, actor=request.user,
                        excess_action=request.POST.get("refund_method")
                        if request.POST.get("refund_method") in {"refund", "platform"} else "credit")
                    messages.success(request, f"Retur diselesaikan: nota kredit {note.number}"
                        f"{' dan stok kembali ke gudang' if ret.condition == 'good' else ''}.")
                else:
                    variant = ProductVariant.objects.filter(
                        pk=request.POST.get("replacement_variant_id") or 0,
                        product__store=store).first()
                    ret.replacement_courier = request.POST.get("replacement_courier", "")[:60]
                    ret.replacement_tracking_number = request.POST.get("replacement_tracking_number", "")[:100]
                    ret.save(update_fields=["replacement_courier", "replacement_tracking_number"])
                    return_service.settle_exchange(ret, replacement_variant=variant,
                        quantity=request.POST.get("quantity") or ret.quantity or None,
                        actor=request.user)
                    messages.success(request, "Barang pengganti dicatat keluar dari stok.")
                AuditLog.objects.create(store=store, actor=request.user, action=f"return.{action}",
                    object_type="ReturnRequest", object_id=str(ret.pk), details={})
            except return_service.ReturnError as error:
                messages.error(request, str(error))
        return redirect("merchant-return-detail", return_id=return_id)

    available_variants = []
    if ret.request_type == "exchange" and ret.order_item:
        available_variants = list(ret.order_item.product.variants.filter(is_active=True).select_related("group")
            .order_by("group__position", "group_id", "name"))
    ret = ReturnRequest.objects.select_related("credit_note", "order", "order_item",
        "replacement_variant", "original_variant").get(pk=ret.pk)
    labels = dict(ReturnRequest.STATUS)
    keys = (["requested", "rejected"] if ret.status == "rejected" else
        ["requested", "approved", "item_received", "inspected"] +
        (["replacement_sent", "completed"] if ret.request_type == "exchange" else ["refunded"]))
    position = keys.index(ret.status) if ret.status in keys else len(keys)
    final = ret.status in {"refunded", "completed", "rejected"}
    done = keys[:position + 1] if final else keys[:position]
    return render(request, "merchant/return_detail.html", _merchant_context(request, store,
        ret=ret, available_variants=available_variants, steps=[(k, labels[k]) for k in keys],
        finished=ret.status in {"refunded", "completed"},
        returned_units=return_service.units_returned(ret),
        same_note=list(ReturnRequest.objects.filter(credit_note=ret.credit_note).exclude(pk=ret.pk)
            .select_related("order_item")) if ret.credit_note_id else [],
        promo_cost=return_service.promo_cost(ret.credit_note) if ret.credit_note and ret.condition == "promo" else 0,
        audit=audit_trail(store, ret),
        done=done,
        lines=return_service.returnable_lines(ret) if ret.request_type == "return_refund" else [],
        banks=list(bank_accounts(store)), today=timezone.localdate(),
        marketplace_channels=return_service.CreditNote.MARKETPLACE_CHANNELS,
        movements=return_service.movements(ret)))


@login_required(login_url="/login/")
def merchant_return_start(request):
    """"Catat retur" on the returns list: find the invoice or order by its number and open its return form."""
    store = _staff_store(request)
    _require_roles(request, store, RETURN_ROLES)
    from apps.tax.models import Invoice
    query = request.GET.get("q", "").strip()
    if not query:
        messages.error(request, "Isi nomor invoice atau nomor pesanan.")
        return redirect("merchant-returns")
    invoices = Invoice.objects.filter(store=store).exclude(status=Invoice.STATUS_VOID).exclude(
        order__order_type="opening")
    found = list(invoices.filter(number__iexact=query)[:2])
    if not found:
        found = list(invoices.filter(models.Q(order__external_order_id__iexact=query)
            | models.Q(order__invoice_number__iexact=query)).order_by("-issued_on")[:2])
    swap = request.GET.get("jenis") == "tukar"   # "Tukar barang": the invoice's exchange dialog instead
    if len(found) == 1:
        return redirect(reverse("merchant-invoice-detail", args=[found[0].pk]) + ("?tukar=1" if swap else "?retur=1"))
    orders = list(Order.objects.filter(store=store).filter(models.Q(external_order_id__iexact=query)
        | models.Q(invoice_number__iexact=query)).exclude(status="cancelled")[:2])
    if swap and not found and orders:
        messages.error(request, f"Pesanan {query} belum punya invoice. Penukaran barang dicatat dari invoicenya.")
        return redirect("merchant-returns")
    if not found and len(orders) == 1:
        return redirect(reverse("merchant-order-detail", args=[orders[0].id]) + "?retur=1")
    if found or orders:
        messages.error(request, f"Ada lebih dari satu dokumen bernomor {query}. Buka invoicenya lalu "
            "tekan Retur barang.")
    else:
        messages.error(request, f"Invoice atau pesanan {query} tidak ditemukan.")
    return redirect(reverse("merchant-returns") + f"?q={url_quote(query)}")


@login_required(login_url="/login/")
def merchant_return_lookup(request):
    """Live search in the "Retur / tukar" start dialog: invoices by number, buyer, phone or marketplace
    order number (the latest ones while the box is empty). Each result opens that invoice's dialog."""
    store = _staff_store(request)
    _require_roles(request, store, RETURN_ROLES)
    from apps.tax.models import Invoice
    query = request.GET.get("q", "").strip()
    invoices = (Invoice.objects.filter(store=store).exclude(status=Invoice.STATUS_VOID)
        .exclude(order__order_type="opening").select_related("order"))
    if query:
        invoices = invoices.filter(models.Q(number__icontains=query) | models.Q(buyer_name__icontains=query)
            | models.Q(order__phone__icontains=query) | models.Q(order__external_order_id__icontains=query)
            | models.Q(order__customer_name__icontains=query))
    swap = request.GET.get("jenis") == "tukar"
    return render(request, "merchant/_return_lookup.html", {
        "invoices": list(invoices.order_by("-issued_on", "-created_at")[:8]), "query": query,
        "suffix": "?tukar=1" if swap else "?retur=1"})


@login_required(login_url="/login/")
def merchant_return_create(request, order_id):
    """Record a return the seller received outside the storefront (WhatsApp, marketplace, counter)."""
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, RETURN_ROLES)
    order = get_object_or_404(Order, id=order_id, store=store)
    back = request.POST.get("next", "")
    if not (back.startswith("/books/") and url_has_allowed_host_and_scheme(back,
            allowed_hosts={request.get_host()})):
        back = reverse("merchant-order-detail", args=[order.id])
    # The checklist posts pick=<line id> with qty_<line id>; the older single form posts order_item + quantity.
    lines = {str(line.pk): line for line in order.items.all()}
    rows = []
    for pk in request.POST.getlist("pick"):
        if pk in lines:
            try:
                qty = max(int(request.POST.get(f"qty_{pk}") or 0), 0)
            except ValueError:
                qty = 0
            rows.append((lines[pk], qty))
    if not rows and request.POST.get("order_item") in lines:
        try:
            qty = max(int(request.POST.get("quantity") or 0), 0)
        except ValueError:
            qty = 0
        rows.append((lines[request.POST["order_item"]], qty))
    if not rows:
        messages.error(request, "Pilih barang yang dikembalikan.")
        return redirect(back)
    kind = request.POST.get("request_type", "return_refund")
    if kind not in dict(ReturnRequest.TYPES):
        kind = "return_refund"
    reason = request.POST.get("reason", "other")
    from . import return_requests
    photo = request.FILES.get("photo")
    if photo:
        try:
            return_requests.validate_photo(photo)
        except return_requests.ReturnRequestError as error:
            messages.error(request, str(error))
            return redirect(back)
    if kind == "return_refund" and request.POST.get("received") == "1":
        return _record_received_return(request, store, order, rows, reason, photo, back)
    made = []
    for line, quantity in rows:
        ret = ReturnRequest.objects.create(order=order, order_item=line, request_type=kind,
            quantity=min(quantity, line.quantity),
            reason=reason if reason in dict(ReturnRequest.REASONS) else "other",
            reason_detail=request.POST.get("reason_detail", "")[:1000], status="requested",
            photo=photo if not made else None, original_variant=line.variant)
        AuditLog.objects.create(store=store, actor=request.user, action="return.created",
            object_type="ReturnRequest", object_id=str(ret.pk), details={"order": str(order.id)})
        made.append(ret)
    messages.success(request, ("Retur dicatat" if len(made) == 1 else f"{len(made)} retur dicatat")
        + ". Setujui setelah ada foto barang, lalu catat resi atau terima barangnya.")
    if len(made) == 1:
        return redirect("merchant-return-detail", return_id=made[0].pk)
    return redirect(reverse("merchant-returns") + "?status=open")


def _bank_accounts_for(store):
    from apps.accounting.bank import bank_accounts
    return list(bank_accounts(store))


def _record_received_return(request, store, order, rows, reason, photo, back):
    """The goods are already here: credit note and stock now (``tax.returns.record_received_return``)."""
    from apps.accounting.bank import bank_accounts
    from apps.tax import returns as return_service
    method = request.POST.get("refund_method")
    method = method if method in {"refund", "platform"} else "credit"
    if method == "platform" and order.channel not in return_service.CreditNote.MARKETPLACE_CHANNELS:
        method = "credit"
    bank = next((b for b in bank_accounts(store) if str(b.pk) == request.POST.get("bank_account")), None)
    try:
        issued_on = date.fromisoformat(request.POST.get("issued_on", ""))
    except ValueError:
        issued_on = timezone.localdate()
    try:
        rets = return_service.record_received_returns(order, rows=rows,
            reason=reason, reason_detail=request.POST.get("reason_detail", ""),
            condition=request.POST.get("condition", ""), issued_on=issued_on, excess_action=method,
            bank_account=bank, photo=photo, actor=request.user)
        ret = rets[0]
    except return_service.ReturnError as error:
        messages.error(request, f"Retur tidak dicatat: {error}")
        return redirect(back)
    for each in rets:
        AuditLog.objects.create(store=store, actor=request.user, action="return.settled_at_once",
            object_type="ReturnRequest", object_id=str(each.pk),
            details={"order": str(order.id), "credit_note": ret.credit_note.number, "condition": ret.condition})
    messages.success(request, f"Retur selesai{f' ({len(rets)} barang)' if len(rets) > 1 else ''}: "
        f"nota kredit {ret.credit_note.number}"
        + {"good": " dan barang kembali ke stok.", "promo": "; barang dipakai untuk promosi (biaya 6250)."}.get(
            ret.condition, "; barang rusak tidak masuk stok."))
    return redirect("merchant-return-detail", return_id=ret.pk)


def _whatsapp_link(phone, text):
    digits = "".join(character for character in phone if character.isdigit())
    if digits.startswith("0"):
        digits = "62" + digits[1:]
    return f"https://wa.me/{digits}?text={url_quote(text)}" if len(digits) >= 9 else ""


def _back_to_orders(request):
    """Return to the tab and page the seller acted from."""
    target = request.POST.get("next", "")
    if target.startswith("/books/orders/") and url_has_allowed_host_and_scheme(target,
            allowed_hosts={request.get_host()}):
        return redirect(target)
    return redirect("merchant-orders")


FULFILMENT_ROLES = roles("stock.fulfil")


@login_required(login_url="/login/")
def merchant_order_advance(request, order_id):
    """One-click steps: pack (through confirmed, allocated and picking), received, completed."""
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    target = request.POST.get("to", "")
    if target not in {"packed", "delivered", "completed"}:
        raise Http404
    _require_roles(request, store, FULFILMENT_ROLES if target == "packed" else
        FULFILMENT_ROLES | {"customer_service"})
    labels = {"packed": "dikemas dan siap dikirim", "delivered": "ditandai sudah diterima",
        "completed": "diselesaikan"}
    try:
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update(), id=order_id, store=store)
            old_status = order.status
            advance_order(order, target, note=request.POST.get("note", "").strip(),
                actor=request.user)
            AuditLog.objects.create(store=store, actor=request.user, action="order.status_updated",
                object_type="Order", object_id=str(order.id),
                details={"from": old_status, "to": target})
    except InvalidOrderTransition as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"Pesanan #{str(order.id)[:8]} {labels[target]}.")
    return _back_to_orders(request)


def _apply_tracking(order, data):
    """Copy a posted courier and tracking number onto the order. Returns an error, or ""."""
    tracking_number = data.get("tracking_number", "").strip()[:100]
    courier_code = data.get("courier_code", "").strip().lower()[:40]
    method = data.get("fulfillment_method", order.fulfillment_method or "merchant_pickup")
    if method not in dict(Order.FULFILLMENT_METHODS):
        return "Metode fulfillment tidak valid."
    if not tracking_number or not re.fullmatch(r"[A-Za-z0-9._/-]+", tracking_number):
        return "Masukkan nomor resi yang valid."
    if not courier_code or not re.fullmatch(r"[a-z0-9_-]+", courier_code):
        return "Masukkan kode kurir, misalnya jne, jnt, sicepat, atau anteraja."
    old_tracking = order.tracking_number
    order.tracking_number, order.courier_code, order.fulfillment_method = (tracking_number,
        courier_code, method)
    order.tracking_status = "ready_to_track"
    order.tracking_status_detail = "Nomor resi tersimpan."
    order.tracking_error = ""
    order.tracking_last_checked_at = None
    order.save(update_fields=["tracking_number", "courier_code", "fulfillment_method",
        "tracking_status", "tracking_status_detail", "tracking_error",
        "tracking_last_checked_at"])
    if old_tracking and old_tracking != tracking_number:
        order.tracking_events.all().delete()
    return ""


@login_required(login_url="/login/")
def merchant_order_ship(request, order_id):
    """The seller handed the parcel to a courier: save the tracking number and mark it shipped,
    packing it first if that was not done yet."""
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, FULFILMENT_ROLES)
    try:
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update(), id=order_id, store=store)
            old_status = order.status
            if order.status not in FULFILMENT_PATH[:FULFILMENT_PATH.index("shipped")]:
                raise InvalidOrderTransition("Pesanan ini tidak sedang menunggu dikirim.")
            error = _apply_tracking(order, request.POST)
            if error:
                raise InvalidOrderTransition(error)
            advance_order(order, "shipped", note=f"Dikirim · {order.courier_code.upper()} "
                f"{order.tracking_number}", actor=request.user)
            AuditLog.objects.create(store=store, actor=request.user, action="order.shipped",
                object_type="Order", object_id=str(order.id), details={"from": old_status,
                    "courier_code": order.courier_code, "tracking_number": order.tracking_number})
    except InvalidOrderTransition as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"Pesanan #{str(order.id)[:8]} dikirim dengan resi "
            f"{order.tracking_number}.")
    return _back_to_orders(request)


LABEL_LIMIT = 100
# Paper sizes for the label page; thermal 100 x 150 mm is the marketplace standard.
from apps.shops.print_layouts import PAPERS as LABEL_FORMATS


@login_required(login_url="/login/")
def merchant_order_courier_label(request, order_id):
    """Open the courier's official label (JNE, J&T, SiCepat, …) for an order booked through
    Biteship; print it at 100% on 10×15 cm thermal paper."""
    store = _staff_store(request)
    _require_roles(request, store, FULFILMENT_ROLES | {"customer_service"})
    order = get_object_or_404(Order, id=order_id, store=store)
    if not has_courier_label(order):
        return redirect(f"{reverse('merchant-order-labels')}?id={order.id}&print=1")
    try:
        url = courier_label_url(order)
    except ProviderError as error:
        logger.warning("courier label for %s failed: %s", order.id, error)
        messages.error(request, "Label resmi kurir belum tersedia. Coba lagi sebentar, atau cetak "
            "label Patuhdata.")
        return redirect("merchant-orders")
    Order.objects.filter(id=order.id, label_printed_at__isnull=True).update(
        label_printed_at=timezone.now())
    return redirect(url)


@login_required(login_url="/login/")
def merchant_order_courier_labels(request):
    """The official courier labels of the ticked orders (?id=…&id=…) as one PDF to print in one
    go. Orders without a booked courier keep the Lakuin label."""
    store = _staff_store(request)
    _require_roles(request, store, FULFILMENT_ROLES | {"customer_service"})
    try:
        ids = [uuid.UUID(value) for value in request.GET.getlist("id")[:LABEL_LIMIT]]
    except ValueError as error:
        raise Http404 from error
    orders = [order for order in Order.objects.filter(store=store, id__in=ids).order_by("created_at")
        if has_courier_label(order)]
    if not orders:
        messages.error(request, "Belum ada pesanan dengan kurir yang sudah dipesan.")
        return redirect("merchant-orders")
    pdf, missing = merged_courier_labels(orders)
    if pdf is None:
        messages.error(request, "Label resmi kurir belum tersedia. Coba lagi sebentar, atau cetak "
            "label Patuhdata.")
        return redirect("merchant-orders")
    Order.objects.filter(id__in=[order.id for order in orders if order not in missing],
        label_printed_at__isnull=True).update(label_printed_at=timezone.now())
    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = (
        f'inline; filename="label-kurir-{timezone.localdate():%Y%m%d}.pdf"')
    if missing:
        response["X-Labels-Missing"] = ",".join(str(order.id) for order in missing)
    return response


@login_required(login_url="/login/")
def merchant_order_labels(request):
    """Printable shipping labels like the marketplaces': ticked orders (?id=…&id=…), or a whole
    tab (?tab=). Opening the page marks the labels as printed."""
    store = _staff_store(request)
    _require_roles(request, store, FULFILMENT_ROLES | {"customer_service"})
    orders = Order.objects.filter(store=store).prefetch_related("items__product").order_by(
        "created_at")
    ids = request.GET.getlist("id")
    groups = {key: statuses for key, _, statuses in ORDER_GROUPS}
    if ids:
        try:
            orders = orders.filter(id__in=[uuid.UUID(value) for value in ids[:LABEL_LIMIT]])
        except ValueError as error:
            raise Http404 from error
    else:
        orders = orders.filter(status__in=groups.get(request.GET.get("tab"), groups["pack"]))
    orders = list(orders[:LABEL_LIMIT])
    if len(orders) == 1 and len(ids) == 1 and has_courier_label(orders[0]):
        # One order the courier was booked for: print the courier's own label.
        return redirect("merchant-order-courier-label", order_id=orders[0].id)
    if len(orders) > 1 and ids and all(has_courier_label(order) for order in orders):
        # Every ticked order was booked: one PDF of the couriers' own labels.
        return redirect(f"{reverse('merchant-order-courier-labels')}?"
            + "&".join(f"id={order.id}" for order in orders))
    for order in orders:
        order.courier_label = has_courier_label(order)
        order.weight_grams = sum((item.product.weight_grams or 0) * item.quantity
            for item in order.items.all())
        order.weight_kg = Decimal(order.weight_grams) / 1000
        order.is_cod = order.payment_method == "cod"
    Order.objects.filter(id__in=[order.id for order in orders],
        label_printed_at__isnull=True).update(label_printed_at=timezone.now())
    from apps.shops import permissions, print_layouts
    layout = print_layouts.for_print(store, "shipping", request.GET.get("desain"))
    # The paper picked on this page goes before the design's own; another design brings its own paper.
    paper = request.GET.get("format") if request.GET.get("format") in LABEL_FORMATS else layout.options["paper"]
    keep = [(key, value) for key, values in request.GET.lists() for value in values
        if key not in ("format", "print", "desain")]
    return render(request, "merchant/order_labels.html", {"store": store, "orders": orders,
        "store_phone": store.support_phone, "paper": paper, "formats": LABEL_FORMATS,
        "keep": keep, "o": layout.options, "layout": layout, "layouts": store.print_layouts.filter(kind="shipping"),
        "can_design": permissions.can(request.user, store, "print.layouts"), "auto_print": request.GET.get("print") == "1",
        "courier_labels": [order for order in orders if order.courier_label]})


@login_required(login_url="/login/")
def merchant_stock(request):
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "manager", "ops", "warehouse"})
    back = request.get_full_path()
    if request.method == "POST" and request.POST.get("action") == "move":
        return _move_stock(request, store, back)
    if request.method == "POST" and request.POST.get("action") == "varian_stock":
        return _save_varian_stock(request, store, back)
    if request.method == "POST":
        target_type = request.POST.get("target_type")
        try:
            new_stock = int(request.POST.get("stock", ""))
            safety_stock = int(request.POST.get("safety_stock", "0"))
            if new_stock < 0 or safety_stock < 0:
                raise ValueError
        except ValueError:
            messages.error(request, "Stok harus berupa angka nol atau lebih.")
            return redirect(back)
        from apps.accounting import stock_adjustments
        from apps.accounting.models import ApprovalRequest
        notes = request.POST.get("reason", "").strip()[:200]
        reason_code = request.POST.get("reason_code") or "correction"
        if reason_code not in stock_adjustments.REASONS:
            reason_code = "correction"
        level = None
        try:
            with transaction.atomic():
                if target_type == "product":
                    # A product that has no stock entry yet starts one in the main warehouse.
                    product = get_object_or_404(Product, id=request.POST.get("target_id"),
                        store=store, is_active=True)
                    allowed = sites.warehouses(request.user, store).filter(is_active=True).order_by("priority", "id")
                    warehouse = (allowed.filter(pk=request.POST.get("warehouse")).first()
                        if request.POST.get("warehouse", "").isdigit() else None) or allowed.first()
                    if warehouse is None:
                        messages.error(request, "Tambahkan gudang terlebih dahulu.")
                        return redirect(back)
                    stocked = InventoryLevel.objects.filter(product=product).exists()
                    level, _ = InventoryLevel.objects.select_for_update().get_or_create(
                        warehouse=warehouse, product=product)
                    target_type = "level"
                    if reason_code == "correction" and not stocked:
                        reason_code = "opening"  # first stock of a product: goods held but never recorded
                if target_type == "level":
                    level = get_object_or_404(InventoryLevel.objects.select_for_update().select_related(
                        "product", "warehouse"), id=level.id if level else request.POST.get("target_id"),
                        warehouse__store=store)
                    sites.require(request.user, store, level.warehouse)
                    if level.safety_stock != safety_stock:
                        level.safety_stock = safety_stock
                        level.save(update_fields=["safety_stock", "updated_at"])
                    result = stock_adjustments.set_quantity(store, level=level, new_quantity=new_stock,
                        reason=reason_code, notes=notes, actor=request.user)
                    label = f"{level.product.name} · {level.warehouse.name}"
                elif target_type == "variant":
                    variant = get_object_or_404(ProductVariant.objects.select_for_update().select_related("product"),
                        id=request.POST.get("target_id"), product__store=store)
                    location = sites.resolve_site(request.user, store, sites.warehouses(request.user, store).filter(
                        pk=request.POST.get("warehouse") or 0).first())
                    result = stock_adjustments.set_quantity(store, variant=variant, new_quantity=new_stock,
                        warehouse=location, reason=reason_code, notes=notes, actor=request.user)
                    label = f"{variant} · {location.name}" if location else str(variant)
                else:
                    raise Http404
                AuditLog.objects.create(store=store, actor=request.user, action="inventory.adjusted",
                    object_type=target_type, object_id=request.POST.get("target_id", ""),
                    details={"label": label, "new_stock": new_stock, "reason": notes or reason_code})
        except (stock_adjustments.AdjustmentError, sites.SiteError) as error:
            messages.error(request, str(error))
            return redirect(back)
        if isinstance(result, ApprovalRequest):
            messages.info(request, f"Perubahan stok {label} di atas batas persetujuan: diajukan dan dibukukan "
                "setelah disetujui orang lain.")
            return redirect(back)
        if result is not None:
            messages.success(request, f"Stok {label} diperbarui lewat penyesuaian {result.number} "
                f"({result.reason_label}), dibukukan ke Persediaan.")
            return redirect(back)
        messages.success(request, f"Stok {label} berhasil diperbarui.")
        return redirect(back)
    from apps.billing.modules import full_books
    from apps.shops import permissions as perms

    from . import stock_overview
    warehouses = list(sites.warehouses(request.user, store).filter(is_active=True).order_by("priority", "id"))
    names = {w.pk: w for w in warehouses}
    place = names.get(int(request.GET["gudang"])) if request.GET.get("gudang", "").isdigit() else None
    status = request.GET.get("status", "") if request.GET.get("status") in dict(stock_overview.STATUSES) else ""
    query = request.GET.get("q", "").strip()[:80]
    overview = stock_overview.build(store, warehouses, query=query, place=place, status=status,
        page=request.GET.get("page") or 1)
    keep = request.GET.copy()
    keep.pop("page", None)
    statuses = [(key, label, overview["counts"].get(key)) for key, label in stock_overview.STATUSES]
    return render(request, "merchant/stock.html", _merchant_context(request, store,
        can_receive=full_books(store) and perms.can(request.user, store, "stock.receive"),
        overview=overview, page_obj=overview["page_obj"], page_range=overview["page_range"],
        page_query=keep.urlencode(), place=place, status=status, statuses=statuses, query=query,
        books_started=_books_started(store), stock_reasons=_stock_reasons(), all_warehouses=warehouses,
        warehouses=warehouses if len(warehouses) > 1 else []))


def _save_varian_stock(request, store, back):
    """"Stok per varian": the boxes of one varian at one warehouse. Every size whose count changed goes through
    Penyesuaian stok (``set_quantity``), all in one transaction."""
    from apps.accounting import stock_adjustments
    from apps.accounting.models import ApprovalRequest
    from apps.catalog.models import VariantGroup

    from .variant_stock import at
    # One varian's sizes ("group"), or every size of a product ("product", Stok gudang's "Hitung semua ukuran").
    if request.POST.get("product"):
        product = get_object_or_404(Product, pk=request.POST.get("product"), store=store)
        sizes, title, object_type, object_id = (ProductVariant.objects.filter(product=product), product.name, "Product",
            product.pk)
    else:
        group = get_object_or_404(VariantGroup, pk=request.POST.get("group") or 0, product__store=store)
        sizes, title, object_type, object_id = (group.sizes, f"{group.product.name} · {group.name}", "VariantGroup",
            group.pk)
    place = sites.warehouses(request.user, store).filter(is_active=True, pk=request.POST.get("warehouse") or 0).first()
    if place is None and sites.limited(request.user, store):   # never the company-wide count
        messages.error(request, "Pilih lokasi Anda.")
        return redirect(back)
    reason_code = request.POST.get("reason_code") or "correction"
    if reason_code not in stock_adjustments.REASONS:
        reason_code = "correction"
    notes = request.POST.get("reason", "").strip()[:200] or f"Stok varian {title}"
    changed, waiting, documents = 0, 0, []
    try:
        with transaction.atomic():
            for size in sizes.select_for_update().filter(is_active=True):
                raw = request.POST.get(f"qty_{size.pk}", "").strip()
                if raw == "":
                    continue
                try:
                    wanted = int(raw)
                except ValueError:
                    raise stock_adjustments.AdjustmentError(f"Stok {size.name} harus berupa angka.") from None
                if wanted < 0:
                    raise stock_adjustments.AdjustmentError(f"Stok {size.name} tidak boleh negatif; stok minus "
                        "terjadi sendiri saat terjual melebihi stok.")
                if wanted == (at(size, place) if place is not None else size.stock):
                    continue
                result = stock_adjustments.set_quantity(store, variant=size, new_quantity=wanted, warehouse=place,
                    reason=reason_code, notes=notes, actor=request.user)
                changed += 1
                if isinstance(result, ApprovalRequest):
                    waiting += 1
                elif result is not None:
                    documents.append(result.number)
            if changed:
                AuditLog.objects.create(store=store, actor=request.user, action="inventory.adjusted",
                    object_type=object_type, object_id=str(object_id),
                    details={"label": title, "sizes": changed})
    except stock_adjustments.AdjustmentError as error:
        messages.error(request, str(error))
        return redirect(back)
    if not changed:
        messages.info(request, f"Stok varian {title} tidak berubah.")
    elif waiting:
        messages.info(request, f"{waiting} perubahan stok varian {title} di atas batas persetujuan: diajukan dan "
            "dibukukan setelah disetujui orang lain.")
    else:
        messages.success(request, f"Stok {changed} ukuran {title} diperbarui"
            + (f" lewat penyesuaian {', '.join(documents)}." if documents else "."))
    return redirect(back)


def _move_stock(request, store, back):
    """Pindah gudang from Kelola stok: units of a product or variant from one warehouse to another. No journal:
    the goods stay the company's Persediaan at the same cost (``stock.transfer_stock``)."""
    from apps.shops import permissions

    from .stock import StockError, transfer_stock
    if not permissions.can(request.user, store, "stock.send"):
        raise Http404
    active = Warehouse.objects.filter(store=store, is_active=True)
    source = sites.warehouses(request.user, store, active).filter(pk=request.POST.get("source") or 0).first()   # out of theirs
    target = active.filter(pk=request.POST.get("target") or 0).first()
    try:
        quantity = int(request.POST.get("quantity", "0"))
        if not source or not target or quantity <= 0:
            raise StockError("Pilih gudang asal, gudang tujuan, dan jumlah lebih dari nol.")
        if request.POST.get("target_type") == "variant":
            variant = get_object_or_404(ProductVariant.objects.select_related("product"),
                id=request.POST.get("target_id"), product__store=store)
            product, label = variant.product, str(variant)
        else:
            product = get_object_or_404(Product, id=request.POST.get("target_id"), store=store)
            variant, label = None, product.name
        reason = (request.POST.get("reason", "").strip() or f"Pindah {source.name} → {target.name}")[:200]
        transfer_stock(store=store, product=product, variant=variant, quantity=quantity, source=source,
            target=target, reason=reason, actor=request.user)
    except (StockError, ValueError) as error:
        messages.error(request, str(error) or "Jumlah tidak valid.")
        return redirect(back)
    AuditLog.objects.create(store=store, actor=request.user, action="inventory.moved", object_type="stock",
        object_id=str(product.pk), details={"label": label, "from": source.name, "to": target.name,
        "quantity": quantity})
    messages.success(request, f"{quantity} unit {label} dipindah dari {source.name} ke {target.name}.")
    return redirect(back)


def _books_started(store):
    from apps.accounting.stock_adjustments import books_started
    return books_started(store)


def _stock_reasons():
    from apps.accounting.stock_adjustments import REASONS
    return REASONS

@login_required(login_url="/login/")
def merchant_order_detail(request, order_id):
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "manager", "ops", "customer_service", "viewer"} | roles("sales.view"))
    order = get_object_or_404(
        Order.objects.prefetch_related("items__product", "items__variant",
                                       "status_events").select_related("pickup_outlet"),
        id=order_id, store=store,
    )
    channel_order = getattr(order, "channel_order", None)  # missing reverse one-to-ones raise AttributeError
    invoice = getattr(order, "invoice", None)
    order.available_statuses = allowed_order_transitions(order)
    crm_customer = getattr(order, "customer", None)
    from .resi_labels import COURIERS
    return render(request, "merchant/order_detail.html", _merchant_context(request, store,
        order=order, channel_order=channel_order, invoice=invoice, crm_customer=crm_customer,
        banks=_bank_accounts_for(store), today=timezone.localdate(),
        courier_choices=sorted(COURIERS.items(), key=lambda item: item[1].lower()),
        can_set_resi=store.owner_id == request.user.id or store.staff_members.filter(user=request.user,
            role__in=FULFILMENT_ROLES).exists()))


@login_required(login_url="/login/")
def merchant_order_update(request, order_id):
    if request.method != "POST": raise Http404
    store = _staff_store(request)
    new_status = request.POST.get("status", "")
    if new_status in {"refund_requested", "partially_refunded", "refunded"}:
        messages.error(request, "Status refund hanya dapat diubah melalui proses refund terverifikasi.")
        return _back_to_orders(request)
    fulfilment_roles = {"admin", "manager", "ops", "warehouse"}
    service_roles = {"admin", "manager", "ops", "customer_service"}
    roles = fulfilment_roles if new_status in {"allocated", "picking", "packed", "shipped"} else service_roles
    _require_roles(request, store, roles)
    with transaction.atomic():
        order = get_object_or_404(Order.objects.select_for_update(), id=order_id, store=store)
        old_status = order.status
        posted_tracking = request.POST.get("tracking_number")
        tracking_number = (posted_tracking.strip() if posted_tracking is not None
            else order.tracking_number)
        if new_status == "shipped" and not tracking_number:
            messages.error(request, "Nomor resi wajib diisi sebelum pesanan dikirim.")
            return _back_to_orders(request)
        try:
            transition_order(order, new_status, note=request.POST.get("note", "").strip(),
                actor=request.user)
        except InvalidOrderTransition as error:
            messages.error(request, str(error))
            return _back_to_orders(request)
        if posted_tracking is not None and tracking_number != order.tracking_number:
            order.tracking_number = tracking_number
            order.tracking_status = "ready_to_track" if tracking_number else "not_ready"
            order.save(update_fields=["tracking_number", "tracking_status"])
        AuditLog.objects.create(store=store, actor=request.user, action="order.status_updated",
            object_type="Order", object_id=str(order.id), details={"from": old_status, "to": new_status})
    messages.success(request, "Pesanan diperbarui.")
    next_url = request.POST.get("next", "")
    if next_url and next_url.startswith("/books/"):
        return redirect(next_url)
    return _back_to_orders(request)


@login_required(login_url="/login/")
def merchant_order_tracking(request, order_id):
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "manager", "ops", "warehouse"})
    order = get_object_or_404(Order, id=order_id, store=store)
    if order.status in {"pending", "payment_failed", "cancelled", "refunded"}:
        messages.error(request, "Pengiriman belum dapat diatur untuk status pesanan ini.")
        return _back_to_orders(request)
    error = _apply_tracking(order, request.POST)
    if error:
        messages.error(request, error)
        return _back_to_orders(request)
    AuditLog.objects.create(store=store, actor=request.user, action="order.tracking_updated",
        object_type="Order", object_id=str(order.id), details={
            "tracking_number": order.tracking_number, "courier_code": order.courier_code,
            "fulfillment_method": order.fulfillment_method})
    if request.POST.get("sync_now"):
        try:
            sync_order_tracking(order)
        except ProviderError as error:
            order.tracking_error = str(error)[:300]
            order.tracking_last_checked_at = timezone.now()
            order.save(update_fields=["tracking_error", "tracking_last_checked_at"])
            messages.warning(request,
                "Resi tersimpan, tetapi status kurir belum dapat disinkronkan: " + str(error))
        else:
            messages.success(request, "Resi tersimpan dan status kurir berhasil disinkronkan.")
    else:
        messages.success(request, "Nomor resi dan metode fulfillment berhasil disimpan.")
    return _back_to_orders(request)


@login_required(login_url="/login/")
def merchant_order_book_shipment(request, order_id):
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "manager", "ops", "warehouse"})
    order = get_object_or_404(Order, id=order_id, store=store)
    try:
        result = book_shipment(order, actor=request.user)
    except (ShipmentBookingError, ProviderError) as error:
        messages.error(request, f"Kurir belum dapat dipesan: {error}")
    else:
        waybill = result["waybill_id"] or "menyusul setelah pickup"
        messages.success(request, f"Kurir dipesan. Nomor resi: {waybill}.")
    return _back_to_orders(request)


@login_required(login_url="/login/")
def merchant_order_refund(request, order_id):
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "finance"})
    order = get_object_or_404(Order, id=order_id, store=store)
    manual = request.POST.get("method") == "manual_transfer"
    transfer_reference = request.POST.get("transfer_reference", "").strip()
    if manual and not transfer_reference:
        messages.error(request, "Nomor referensi transfer wajib diisi untuk refund manual.")
        return _back_to_orders(request)
    try:
        refund = create_refund_request(order=order, amount=request.POST.get("amount", ""),
            reason=request.POST.get("reason", "OTHERS"), actor=request.user,
            note=request.POST.get("note", "").strip(),
            method="manual_transfer" if manual else "gateway")
        if manual:
            record_manual_refund(refund, transfer_reference=transfer_reference, actor=request.user)
        else:
            execute_refund(refund)
    except (RefundError, ProviderError, ValueError) as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Refund berhasil diproses dan dicatat.")
    return _back_to_orders(request)

@login_required(login_url="/login/")
def merchant_order_confirm_transfer(request, order_id):
    """The seller saw the buyer's bank transfer arrive in their own account."""
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "manager", "finance"})
    with transaction.atomic():
        order = get_object_or_404(Order.objects.select_for_update(), id=order_id, store=store,
            payment_provider="bank_transfer")
        if order.status != "pending":
            messages.error(request, "Pesanan ini tidak sedang menunggu pembayaran.")
            return _back_to_orders(request)
        confirm_payment(order, provider="bank_transfer", external_id=order.payment_reference,
            amount=order.total, currency="IDR", payload={"confirmed_by": request.user.get_username()},
            note=f"Transfer bank dikonfirmasi oleh {request.user.get_username()}")
        AuditLog.objects.create(store=store, actor=request.user, action="payment.transfer_confirmed",
            object_type="Order", object_id=str(order.id), details={"amount": str(order.total)})
    messages.success(request, "Transfer dikonfirmasi. Pesanan siap diproses.")
    return _back_to_orders(request)


@login_required(login_url="/login/")
def merchant_orders_csv(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("recap.view") | roles("books.view") | roles("sales.view"))
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="orders.csv"'
    writer = csv.writer(response)
    # The first eleven columns are the original ones; the rest are new, so an existing reader keeps working.
    writer.writerow(["order_id", "created_at", "customer", "phone", "status", "subtotal", "discount", "shipping", "tax", "total", "tracking",
        "channel", "marketplace_order_id", "marketplace_status", "courier"])
    for order in Order.objects.filter(store=store).order_by("-created_at"):
        writer.writerow([order.id, order.created_at.isoformat(), order.customer_name, order.phone, order.status,
            order.subtotal, order.discount, order.shipping_cost, order.tax, order.total, order.tracking_number,
            order.channel, order.external_order_id, order.marketplace_status, order.shipping_service])
    return response


@login_required(login_url="/login/")
def merchant_subscribers_csv(request):
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "manager", "ops"})
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="newsletter-subscribers.csv"'
    writer = csv.writer(response)
    writer.writerow(["email", "source", "subscribed_at"])
    for subscriber in store.newsletter_subscribers.filter(unsubscribed_at__isnull=True).order_by("id"):
        writer.writerow([subscriber.email, subscriber.source, subscriber.subscribed_at.isoformat()])
    return response


BACKOFFICE = {
    "flash-sales": (FlashSaleProduct, FlashSaleProductForm, "Produk flash sale", ("campaign", "product", "sale_price", "stock_limit", "per_customer_limit")),
    "campaigns": (MarketingCampaign, MarketingCampaignForm, "Flash sale & popup", ("name", "headline", "starts_at", "ends_at", "is_active")),
    "slides": (StorefrontSlide, StorefrontSlideForm, "Banner carousel", ("headline", "button_label", "position", "is_active")),
    "products": (Product, ProductForm, "Produk", ("sku", "id", "name", "price", "variant_count",
        "stock_shown", "is_active")),
    "images": (ProductImage, ProductImageForm, "Foto produk", ("product", "alt_text", "position")),
    "categories": (Category, CategoryForm, "Kategori", ("path", "product_count")),
    "warehouses": (Warehouse, WarehouseForm, "Gudang & outlet", ("name", "code", "is_outlet",
        "pickup_enabled", "is_active")),
    "inventory": (InventoryLevel, InventoryForm, "Persediaan", ("warehouse", "product", "on_hand", "reserved", "safety_stock", "available")),
    "shipping": (ShippingMethod, ShippingMethodForm, "Pengiriman", ("name", "provider", "flat_rate", "free_above", "is_active")),
    "coupons": (Coupon, CouponForm, "Voucher", ("code", "kind", "value", "minimum_spend", "used_count", "is_active")),
    "pages": (StorePage, StorePageForm, "Halaman brand", ("title", "slug", "show_in_header", "show_in_footer", "is_published")),
    "reviews": (ProductReview, MerchantReviewForm, "Ulasan produk", ("product", "rating", "display_name", "title", "is_published")),
    "subscribers": (NewsletterSubscriber, None, "Pelanggan newsletter", ("email", "source", "subscribed_at", "is_subscribed")),
}
# Reviews come only from verified buyers and subscribers only from their own consent, so the
# back office may moderate or export them but never create them.
NO_CREATE_SECTIONS = {"reviews", "subscribers"}
READ_ONLY_SECTIONS = {"subscribers"}


def _entity_queryset(entity, store):
    if entity in {Product, Category, Warehouse, ShippingMethod, Coupon, StorefrontSlide,
            MarketingCampaign, StorePage, NewsletterSubscriber}:
        return entity.objects.filter(store=store)
    if entity is ProductReview:
        return entity.objects.filter(store=store, product__store=store).select_related("product")
    if entity is FlashSaleProduct:
        return entity.objects.filter(product__store=store, campaign__store=store).select_related("product", "campaign")
    if entity is ProductImage:
        return entity.objects.filter(product__store=store).select_related("product")
    if entity is InventoryLevel:
        return entity.objects.filter(warehouse__store=store).select_related("warehouse", "product")
    raise Http404


@login_required(login_url="/login/")
def merchant_entity_list(request, section):
    store = _staff_store(request)
    if section == "variants":  # variants live on their product's page now
        return redirect("merchant-entity-list", section="products")
    if section not in BACKOFFICE:
        raise Http404
    entity, _, title, columns = BACKOFFICE[section]
    if entity is Product:
        return _product_list(request, store, section, title)
    rows = _entity_queryset(entity, store).order_by("-id")
    query = request.GET.get("q", "").strip()
    if query:
        if entity is Coupon: rows = rows.filter(code__icontains=query)
        elif entity is NewsletterSubscriber: rows = rows.filter(email__icontains=query)
        elif entity is StorePage: rows = rows.filter(title__icontains=query)
        elif entity is ProductReview: rows = rows.filter(models.Q(product__name__icontains=query) | models.Q(body__icontains=query))
        elif hasattr(entity, "name"): rows = rows.filter(name__icontains=query)
    page, page_range, page_query = paginate(request, rows, MERCHANT_PAGE_SIZE)
    table_rows = [{"object": row, "cells": [{"value": _list_cell(getattr(row, column), column),
            "num": column in NUMBER_COLUMNS, "status": column in STATUS_COLUMNS} for column in columns]}
        for row in page.object_list]
    return render(request, "merchant/entity_list.html", _merchant_context(request, store,
        section=section, title=title, columns=[{"label": _column_label(entity, column),
            "num": column in NUMBER_COLUMNS} for column in columns], wording=setup_labels.page(section, title),
        table_rows=table_rows, page_obj=page, query=query,
        page_range=page_range, page_query=page_query,
        can_create=section not in NO_CREATE_SECTIONS, can_edit=section not in READ_ONLY_SECTIONS))


@login_required(login_url="/login/")
@require_POST
def merchant_product_delete(request, product_id):
    """Hapus produk: only one without history (``catalog/product_delete.py``); otherwise it says why."""
    from apps.catalog import product_delete
    store = _staff_store(request)
    _require_roles(request, store, roles("catalog.edit"))
    product = get_object_or_404(Product, pk=product_id, store=store)
    try:
        label = product_delete.delete(store, product, actor=request.user)
    except product_delete.DeleteRefused as error:
        messages.error(request, str(error))
        return redirect("merchant-entity-edit", section="products", object_id=product_id)
    messages.success(request, f"Produk {label} dihapus. SKU-nya bisa dipakai lagi.")
    return redirect("merchant-entity-list", section="products")


@login_required(login_url="/login/")
def merchant_product_labels(request):
    """Label barcode for the ticked products (``catalog/product_labels.py``), a print page of its own, in one of the
    company's designs (``shops/print_layouts.py``) or a ready-made size."""
    from apps.catalog import product_labels
    from apps.shops import permissions, print_layouts
    store = _staff_store(request)
    asked = request.GET.get("desain") or request.GET.get("ukuran") or ""
    if asked in print_layouts.PRESETS:
        layout, options = None, print_layouts.preset(asked)
    else:
        layout = print_layouts.for_print(store, "label", asked)
        options = layout.options
    size = "" if layout and layout.pk else asked if asked in print_layouts.PRESETS else "50x30"
    count = request.GET.get("jumlah", "1")
    count = count if count in product_labels.COUNTS or (count.isdigit() and 0 < int(count)) else "1"
    receipt = None
    if request.GET.get("penerimaan"):
        receipt, items = product_labels.from_receipt(store, request.GET["penerimaan"])
        if receipt is None:
            raise Http404
        count = product_labels.RECEIPT_COUNT
    else:
        items = product_labels.items_of(store, request.GET.getlist("ids"))
    # n_v12=3: this one SKU gets three labels, whatever the count for the others.
    each = {key[2:]: int(value) for key, value in request.GET.items()
        if key.startswith("n_") and value.isdecimal() and len(value) < 6}
    labels, skipped, cut = product_labels.share(items, count, each)
    show_price = request.GET.get("harga") != "0"
    copies = [parts for label in labels
        for parts in [print_layouts.label_parts(options, label, store.name, show_price=show_price)] * label.copies]
    cols, (page_w, page_h, per_page) = options["cols"], print_layouts.sheet_size(options)
    a4, total = options["sheet"] == "a4", len(copies)
    # A used A4 sheet starts at its first free sticker; a roll starts at a later label (after a paper jam).
    start = request.GET.get("mulai", "")
    start = int(start) if start.isdecimal() and len(start) < 6 else 1
    start = min(max(start, 1), cols * per_page if a4 else max(total, 1))
    copies = [None] * (start - 1) + copies if a4 and total else copies[start - 1:]
    row_w = cols * options["w"] + (cols - 1) * options["gap"]
    sizes = {"page_w": row_w, "page_h": page_h, "label_w": options["w"], "label_h": options["h"], "gap_mm": options["gap"],
        "row_gap": round((page_w - row_w) / 2, 2)}
    return render(request, "merchant/product_labels.html", {"store": store, "labels": labels, "total": total if a4 else len(copies),
        "items": items, "start": start, "positions": cols * per_page, "every": total, "cols": cols, "rows": [copies[at:at + cols] for at in range(0, len(copies), cols)], "per_page": per_page,
        "a4": a4, "receipt": receipt, "layout": layout, "size": size,
        "layouts": store.print_layouts.filter(kind="label"), "presets": print_layouts.PRESETS,
        "dense": print_layouts.dense_barcodes(options, labels), "skipped": skipped, "cut": cut, "count": count,
        "show_price": show_price, "can_design": permissions.can(request.user, store, "print.layouts"),
        "ids": [pk for pk in request.GET.getlist("ids") if pk.isdigit()], "counts": product_labels.COUNTS,
        "max_labels": product_labels.MAX_LABELS, "max_each": product_labels.MAX_PER_SKU,
        "each": [item for item in items if item.wanted != item.usual]} | {key: f"{value:g}" for key, value in sizes.items()})


def _product_list(request, store, section, title):
    """Produk: search, filters, sort, tiles, bulk changes and CSV (``catalog/product_list.py``)."""
    from apps.catalog import product_list
    from apps.shops import permissions
    may_edit = permissions.can(request.user, store, "catalog.edit")
    if request.method == "POST":
        _require_roles(request, store, roles("catalog.edit"))
        try:
            changed = product_list.bulk(store, request.POST.getlist("ids"), request.POST.get("bulk", ""),
                category=request.POST.get("category", ""), price_mode=request.POST.get("price_mode", ""),
                price_amount=request.POST.get("price_amount", ""), price_round=request.POST.get("price_round", "1"),
                actor=request.user)
        except product_list.BulkError as error:
            messages.error(request, str(error))
        else:
            done = {"barcode": f"{changed} SKU mendapat barcode baru (EAN-13, awalan 20). Cetak labelnya dengan "
                "Cetak label barcode.", "harga": f"Harga jual {changed} SKU diubah."}.get(request.POST.get("bulk"),
                f"{changed} produk diubah.")
            messages.success(request, done if changed else "Tidak ada yang berubah.")
        back = request.POST.get("next", "")
        return redirect(back if back.startswith("/books/") else reverse("merchant-entity-list", args=[section]))
    rows = product_list.annotate(Product.objects.filter(store=store)).select_related(
        "category__parent__parent").prefetch_related("images", models.Prefetch("variants",
            queryset=ProductVariant.objects.select_related("group").order_by("-is_active", "group__position",
                "group_id", "id")))
    rows, chosen = product_list.apply(rows, store, request.GET)
    if request.GET.get("format") == "csv":
        return product_list.csv_response(rows, store)
    page, page_range, page_query = paginate(request, rows, MERCHANT_PAGE_SIZE)
    filtered = any(chosen[key] for key in ("q", "status", "kategori", "stok", "data"))
    return render(request, "merchant/product_list.html", _merchant_context(request, store,
        section=section, title=title, products=_product_rows(list(page.object_list), chosen["q"],
            show_off=request.GET.get("varian") == "semua"), show_off=request.GET.get("varian") == "semua",
        page_obj=page, page_range=page_range, page_query=page_query, query=chosen["q"], chosen=chosen,
        status=chosen["status"], filtered=filtered, counts=product_list.counts(store),
        categories=Category.objects.filter(store=store).select_related("parent__parent").order_by("name"),
        stock_filters=product_list.STOCK_FILTERS, data_filters=product_list.DATA_FILTERS,
        sorts=product_list.SORTS, bulk_actions=product_list.BULK_ACTIONS, can_edit=may_edit,
        price_modes=product_list.PRICE_MODES, roundings=product_list.ROUNDINGS,
        csv_query=request.GET.urlencode()))


def _product_rows(products, query="", show_off=False):
    """The product list made to read at a glance: one row per product (photo, name, category, price or price range,
    stock, status) and, for a product with variants, its sizes grouped by varian (warna) with SKU, price and stock,
    shown when the row is opened. Switched-off sizes stay out of the opened rows (``off`` counts them) unless
    ``show_off`` or the search names them. Stock is the back-office figure: free units less open stok minus, so a size owed
    two shows -2, as on Stok gudang. A search that matches a size opens its product with that size marked."""
    from apps.orders.models import StockDeficit
    owed = dict(StockDeficit.objects.filter(variant__product__in=[p.pk for p in products], released_at__isnull=True)
        .values("variant").annotate(n=Sum(F("quantity") - F("covered"))).values_list("variant", "n"))
    needle = query.lower()
    out = []
    for product in products:
        images = list(product.images.all())
        groups, sizes, prices, total, matched, off = {}, [], [], 0, False, 0
        for variant in product.variants.all():
            free = variant.stock - variant.reserved - (owed.get(variant.pk) or 0)
            hit = bool(needle) and (needle in variant.sku.lower() or needle == (variant.barcode or "").lower()
                or needle in variant.name.lower())
            if not variant.is_active and not hit and not show_off:
                off += 1
                continue
            matched = matched or hit
            attrs = variant.attributes or {}
            name = (variant.group.name if variant.group_id else "") or attrs.get("Varian", "")
            if not name and " / " in variant.name:
                name = variant.name.split(" / ")[0].strip()
            group = groups.setdefault(name.casefold(), {"name": name, "image": "", "sizes": [], "stock": 0,
                "value": Decimal(0), "extra": []})
            if variant.group_id and not group["image"]:
                group["image"] = variant.group.image_url
            extra = {k: v for k, v in attrs.items() if k not in ("Varian", "Ukuran") and v not in ("", None)}
            group["extra"] += [k for k in extra if k not in group["extra"]]
            size = variant.size or (variant.name.split(" / ", 1)[1] if " / " in variant.name else variant.name)
            cost = variant.cost_price if variant.cost_price is not None else product.cost_price
            value = cost * variant.stock if cost is not None and variant.is_active else None
            group["sizes"].append({"variant": variant, "size": size, "stock": free, "hit": hit, "cost": cost,
                "value": value, "attrs": extra})
            if variant.is_active:
                group["stock"] += free
                group["value"] += value or 0
                sizes.append(variant)
                prices.append(variant.effective_price)
                total += free
        low, high = (min(prices), max(prices)) if prices else (product.price, product.price)
        out.append({"product": product, "photo": images[0].image_url if images else "",
            "category": product.category.path if product.category_id else "",
            "groups": [{**g, "sizes": [{**x, "attr_values": [x["attrs"].get(k, "") for k in g["extra"]]}
                for x in g["sizes"]]} for g in groups.values()], "colours": len([g for g in groups.values() if g["name"] and any(x["variant"].is_active for x in g["sizes"])]),
            "sizes": len(sizes), "off": off, "low": low, "high": high,
            "stock": total if sizes else (product.stock_shown or 0), "open": matched})
    return out


# Column headers of the back-office lists, in Indonesian.
COLUMN_LABELS = {"id": "ID Produk", "path": "Kategori", "product_count": "Produk", "name": "Nama", "sku": "SKU", "price": "Harga", "stock_available": "Stok tersedia", "stock_shown": "Stok tersedia",
    "is_active": "Status", "code": "Kode", "is_outlet": "Outlet", "priority": "Prioritas",
    "headline": "Judul", "starts_at": "Mulai", "ends_at": "Berakhir", "button_label": "Tombol",
    "position": "Urutan", "product": "Produk", "alt_text": "Keterangan", "stock": "Stok",
    "slug": "Slug", "warehouse": "Gudang", "on_hand": "Stok fisik", "reserved": "Dipesan",
    "safety_stock": "Stok pengaman", "available": "Tersedia", "provider": "Penyedia",
    "flat_rate": "Tarif", "free_above": "Gratis di atas", "kind": "Jenis", "value": "Nilai",
    "minimum_spend": "Minimal belanja", "used_count": "Terpakai", "title": "Judul",
    "show_in_header": "Di menu atas", "show_in_footer": "Di footer", "is_published": "Tampil",
    "rating": "Rating", "display_name": "Nama pembeli", "email": "Email", "source": "Sumber",
    "subscribed_at": "Berlangganan sejak", "is_subscribed": "Aktif", "campaign": "Kampanye",
    "sale_price": "Harga promo", "stock_limit": "Kuota", "per_customer_limit": "Maks. per pembeli",
    "pickup_enabled": "Ambil di outlet", "variant_count": "Varian"}
MONEY_COLUMNS = {"price", "flat_rate", "free_above", "minimum_spend", "sale_price"}
NUMBER_COLUMNS = MONEY_COLUMNS | {"product_count", "on_hand", "reserved", "safety_stock", "available", "value",
    "used_count", "stock_limit", "per_customer_limit", "position", "rating"}
STATUS_COLUMNS = {"is_active", "is_subscribed"}   # Aktif / Nonaktif; any other yes-no column reads Ya / Tidak


def _column_label(entity, column):
    if column in COLUMN_LABELS:
        return COLUMN_LABELS[column]
    try:
        return str(entity._meta.get_field(column).verbose_name).capitalize()
    except FieldDoesNotExist:  # an annotation or property, e.g. "available"
        return column.replace("_", " ").capitalize()


def _list_cell(value, column):
    """Rupiah with thousand separators and readable dates, instead of 85000,00."""
    if value is None or isinstance(value, bool):
        return value
    if column in MONEY_COLUMNS:
        return "Rp" + f"{value:,.0f}".replace(",", ".")
    if column == "stock_shown" and isinstance(value, int) and value < 0:   # sold beyond the shelf: red, e.g. -10
        return mark_safe(f'<span class="stock-minus">-{abs(value)}</span>')
    if hasattr(value, "strftime"):
        from apps.shops.dates import tgl
        return tgl(value, time=hasattr(value, "hour"))
    return value


def _parent_code(store, name, skus, product_id=None):
    """An internal code for a product sold only through its variants (its SKU is hidden on the page): the part the
    variant SKUs share (M2601-BLK-41, M2601-WHT-42 → M2601), else the name's letters, made free in the company."""
    from apps.catalog.models import ensure_store_sku_available
    skus = [sku for sku in skus if sku]
    prefix = skus[0] if skus else ""
    for sku in skus[1:]:
        while prefix and not sku.upper().startswith(prefix.upper()):
            prefix = prefix[:-1]
    # Cut back to a whole part: "M2601-BLK-4" → "M2601-BLK", "M2601-BLK-41" (one variant) → "M2601-BLK".
    cut = re.match(r"^(.*?)[-_./ ]+[^-_./ ]*$", prefix)
    stem = (cut.group(1) if cut else "").rstrip("-_./ ")
    if len(stem) < 3:
        stem = re.sub(r"[^A-Z0-9]+", "-", (name or "").upper()).strip("-")[:24] or "PRODUK"
    taken = {sku.upper() for sku in skus}
    candidate, n = stem[:76], 2
    while True:
        if candidate.upper() not in taken:
            try:
                ensure_store_sku_available(store.id, candidate, product_id=product_id)
                return candidate
            except ValidationError:
                pass
        candidate, n = f"{stem[:72]}-{n}", n + 1


def _settle_product_sku(store, form, instance, variants):
    """The product's SKU and price are needed only without variants. With variant rows both are hidden: the SKU is
    kept (or the typed one) unless a variant now uses it, else made internally; the price is the lowest variant price.
    Returns whether the form may save."""
    rows = variants.live_forms() if variants is not None and variants.is_bound else []
    if variants is None or not variants.is_bound:
        has_rows = bool(instance and instance.variants.filter(is_active=True).exists())
    else:
        has_rows = bool(rows)
    typed = form.cleaned_data.get("sku") or (instance.sku if instance else "")
    if not has_rows:
        ok = True
        if not typed:
            form.add_error("sku", "Isi SKU produk, atau tambahkan varian (setiap varian punya SKU sendiri).")
            ok = False
        if form.cleaned_data.get("price") is None:
            form.add_error("price", "Isi harga jual, atau tambahkan varian (setiap varian punya harga sendiri).")
            ok = False
        form.instance.sku = typed
        return ok
    # With variants the product's price is the lowest variant price ("mulai dari"), kept for lists and the shop.
    prices = [row.cleaned_data.get("price") for row in rows if row.cleaned_data.get("price") is not None]
    if not prices and instance is not None:
        prices = [v.price for v in instance.variants.filter(is_active=True) if v.price is not None]
    form.instance.price = min(prices) if prices else (instance.price if instance else 0)
    skus = [row.cleaned_data.get("sku", "") for row in rows]
    if not typed or typed.upper() in {sku.upper() for sku in skus if sku}:
        typed = _parent_code(store, form.cleaned_data.get("name", ""), skus, product_id=instance.pk if instance else None)
    form.instance.sku = typed
    return True


@login_required(login_url="/login/")
def merchant_entity_edit(request, section, object_id=None):
    store = _staff_store(request)
    if section == "variants":  # old links: open the variant's product instead
        variant = get_object_or_404(ProductVariant, id=object_id, product__store=store) if (
            object_id) else None
        if variant is None:
            return redirect("merchant-entity-list", section="products")
        return redirect(reverse("merchant-entity-edit", args=["products", variant.product_id])
            + "#variants")
    if section not in BACKOFFICE:
        raise Http404
    if section in {"inventory", "warehouses"}:
        _require_roles(request, store, {"admin", "manager", "ops", "warehouse"})
    else:
        _require_editor(request, store)
    entity, form_class, title, _ = BACKOFFICE[section]
    if section in READ_ONLY_SECTIONS or (section in NO_CREATE_SECTIONS and not object_id):
        raise Http404
    instance = get_object_or_404(_entity_queryset(entity, store), id=object_id) if object_id else None
    initial = ({name: request.GET[name] for name in ("category", "warehouse") if request.GET.get(name, "").isdigit()}
        if entity is Product and not instance else None)
    copy_of = None
    if entity is Product and not instance and request.method != "POST" and request.GET.get("salin", "").isdigit():
        # "Salin produk": the new page starts filled from that product (SKU, barcode, photos and stock left out).
        from apps.catalog import product_copy
        copy_of = _entity_queryset(entity, store).filter(pk=int(request.GET["salin"])).first()
        if copy_of is not None:
            initial = {**product_copy.form_initial(copy_of, form_class), **(initial or {})}
    form = form_class(request.POST or None, request.FILES or None, instance=instance, store=store, initial=initial)
    if entity is not Product:
        setup_labels.word(form, section)
    # A post without the variant block (an older client or script) leaves the variants alone.
    variant_data = request.POST if "variants-TOTAL_FORMS" in request.POST else None
    variants = (ProductVariantFormSet(variant_data, instance=instance or Product(store=store),
        store=store, prefix="variants") if entity is Product else None)
    if copy_of is not None:
        rows = product_copy.variant_rows(copy_of)
        variants.initial_extra, variants.extra = rows, len(rows)
    form_ok = request.method == "POST" and form.is_valid()
    if variants is not None and variants.is_bound:
        variants.product_sku = form.cleaned_data.get("sku") if form_ok else None
        form_ok = variants.is_valid() and form_ok
    if form_ok and entity is Product:
        form_ok = _settle_product_sku(store, form, instance, variants)
    if form_ok:
        try:
            with transaction.atomic():
                saved_obj, kept = _save_entity(request, store, section, entity, form, instance, variants)
        except ValidationError as error:
            if not instance:
                form.instance.pk = None
            form.add_error(None, error.messages)
        else:
            if kept:
                messages.info(request, f"{kept} varian sudah punya riwayat (pesanan atau mutasi stok), jadi "
                    "dinonaktifkan dan tidak dihapus.")
            revalued = getattr(request, "revalued_costs", None) or []
            if revalued:
                messages.info(request, "Harga pokok barang yang masih ada stoknya dinilai ulang lewat Penyesuaian "
                    "stok " + ", ".join(a.number for a in revalued) + " (koreksi): selisihnya ke Selisih persediaan.")
            for name, units in getattr(variants, "cleared", None) or []:
                messages.info(request, f"Stok {units} varian {name} dikeluarkan sebagai koreksi stok karena "
                    "variannya dihapus.")
            messages.success(request, f"Produk “{saved_obj.name}” ({saved_obj.sku}) disimpan." if entity is Product
                else f"{title} berhasil disimpan.")
            if entity is Product and request.POST.get("then") == "varian":
                # "Simpan & tambah varian": back on the product with the varian dialog open.
                return redirect(reverse("merchant-entity-edit", args=["products", saved_obj.pk])
                    + "?buka=vg-add#variants")
            if entity is Product and not instance and request.POST.get("then") == "lagi":
                # "Simpan & tambah produk lain": a blank page for the next product, same category and warehouse.
                keep = {name: request.POST.get(name, "") for name in ("category", "warehouse")}
                query = "&".join(f"{name}={value}" for name, value in keep.items() if value.isdigit())
                return redirect(reverse("merchant-entity-new", args=["products"]) + (f"?{query}" if query else ""))
            return redirect("merchant-entity-list", section=section)
    extra = {}
    if section == "products" and instance is not None:
        extra["ungrouped_sizes"] = list(instance.variants.filter(group__isnull=True).order_by("name"))
        from .deficits import open_deficits
        extra["stock_owed"] = sum(d.open for d in open_deficits(store, instance))
        from apps.catalog.product_activity import summary as product_summary
        extra["activity"] = product_summary(instance)
        from apps.shops.audit import trail
        extra["audit"] = trail(store, instance)
        from apps.catalog.product_delete import blockers
        extra["delete_blockers"] = blockers(instance)
        from apps.shops import permissions as shop_permissions
        extra["can_delete_products"] = shop_permissions.can(request.user, store, "catalog.edit")
    if section == "products" and instance is None:
        extra["copy_of"] = copy_of
    if section == "products":
        # Channel platform list for the sidebar marketplace connections widget.
        from apps.channels.models import SalesChannel
        active_platforms = set(
            SalesChannel.objects.filter(store=store, is_active=True)
            .values_list("platform", flat=True)
        )
        linked_skus: set = set()
        if instance and instance.pk:
            linked_skus = set(
                instance.channel_listings.values_list("channel__platform", flat=True)
            )
        PLATFORM_META = [
            ("shopee",     "Shopee",      "#EE4D2D"),
            ("tokopedia",  "Tokopedia / TikTok Shop", "#42B549"),
            ("tiktok_shop","TikTok Shop", "#010101"),
            ("lazada",     "Lazada",      "#0F146D"),
        ]
        extra["channel_platform_list"] = [
            {"code": code, "label": label, "color": color,
             "linked": code in linked_skus, "active": code in active_platforms}
            for code, label, color in PLATFORM_META
        ]
        extra["channels_linked"] = sum(1 for row in extra["channel_platform_list"] if row["linked"])
        if instance and instance.pk:
            from apps.settlements.models import ConsignmentPartner, PartnerProductPrice
            mitra_partners = list(ConsignmentPartner.objects.filter(store=store, is_active=True))
            prices = {pp.partner_id: pp for pp in
                      PartnerProductPrice.objects.filter(product=instance, partner__store=store)}
            extra["mitra_partner_rows"] = [(p, prices.get(p.pk)) for p in mitra_partners]
            # A size SKU (M2601-41-Black) with siblings can be folded into one product with sizes.
            from apps.catalog.variant_merge import split_sku, suggest_groups
            key, _ = split_sku(instance.sku)
            if key and instance.is_active and not instance.merged_into_id and not instance.variants.exists():
                model = re.split(r"[-_/ ]", instance.sku)[0]
                if any(g.key == key.upper() for g in suggest_groups(store, model)):
                    extra["merge_hint"] = model
    template = "merchant/product_form.html" if section == "products" else "merchant/entity_form.html"
    return render(request, template, _merchant_context(request, store,
        section=section, title=title, form=form, editing=bool(instance), variants=variants,
        wording=setup_labels.page(section, title),
        **extra))


def _revalue_changed_costs(request, store, instance, form, variants):
    """Before a product page saves a new harga pokok: an item that still holds stock once the books run is re-valued
    by a Penyesuaian stok (``stock_adjustments.revalue_cost``), never edited silently. Returns the adjustments."""
    from apps.accounting import stock_adjustments
    product = Product.objects.get(pk=instance.pk)
    new_product_cost = form.cleaned_data.get("cost_price", product.cost_price) if "cost_price" in form.cleaned_data \
        else product.cost_price
    posted = []
    try:
        live = {v.pk: v for v in product.variants.filter(is_active=True)}
        if not live:
            posted += stock_adjustments.revalue_cost(store, product=product, new_cost=new_product_cost,
                actor=request.user)
            return posted
        rows = {}
        if variants is not None and variants.is_bound:
            for row in variants.live_forms():
                if row.instance.pk in live:
                    rows[row.instance.pk] = row.cleaned_data.get("cost_price")
        for pk, variant in live.items():
            typed = rows.get(pk, variant.cost_price)
            new_cost = typed if typed is not None else new_product_cost
            posted += stock_adjustments.revalue_cost(store, product=product, variant=variant, new_cost=new_cost,
                actor=request.user)
    except stock_adjustments.AdjustmentError as error:
        raise ValidationError(str(error)) from error
    return posted


def _save_entity(request, store, section, entity, form, instance, variants):
    """Save a back-office form; for products, together with its variants."""
    saved = form.save(commit=False)
    if hasattr(saved, "store_id"):
        saved.store = store
    if entity is InventoryLevel:
        # Same rule as Kelola stok: a quantity change is a stock movement, never a silent edit.
        stored = InventoryLevel.objects.select_for_update().filter(pk=saved.pk).first() if saved.pk else None
        previous = stored.on_hand if stored else 0
        reserved = stored.reserved if stored else 0
        if saved.on_hand < reserved:
            raise ValidationError(f"Stok tidak boleh kurang dari {reserved} unit yang sedang direservasi.")
        from apps.accounting import stock_adjustments
        wanted = saved.on_hand
        saved.on_hand = previous  # the quantity itself changes below, as a movement (and a journal once books run)
        if stored:
            saved.reserved = reserved  # the locked row's figure, not the one read before the lock
            saved.save(update_fields=["safety_stock", "updated_at"])
        else:
            saved.save()
        if wanted != previous:
            try:
                stock_adjustments.set_quantity(store, level=saved, new_quantity=wanted,
                    reason="correction" if stored else "opening", notes="Ubah stok di Persediaan", actor=request.user)
            except stock_adjustments.AdjustmentError as error:
                raise ValidationError(str(error)) from error
            saved.refresh_from_db()
        form.save_m2m()
        AuditLog.objects.create(store=store, actor=request.user,
            action=f"{section}.{'updated' if instance else 'created'}", object_type=entity.__name__,
            object_id=str(saved.id), details={"label": str(saved), "new_stock": saved.on_hand})
        return saved, 0
    if entity is Product and instance is not None:
        from apps.catalog import product_history
        before = product_history.snapshot(instance.pk)   # from the database: the bound form already holds the post
        revalued = _revalue_changed_costs(request, store, instance, form, variants)
    else:
        revalued = []
    saved.save()
    form.save_m2m()
    request.revalued_costs = revalued   # told after the whole save succeeded
    if hasattr(form, "save_uploads"):
        form.save_uploads(saved)
    if hasattr(form, "save_wholesale"):
        form.save_wholesale(saved)
    kept = variants.save_all(saved, request.user) if variants is not None and variants.is_bound else 0
    has_variants = entity is Product and saved.variants.filter(is_active=True).exists()
    if hasattr(form, "save_stock") and not has_variants:
        form.save_stock(saved, request.user)
    if entity is Product and not instance and not has_variants:
        warehouse = (form.cleaned_data.get("warehouse") or
            Warehouse.objects.filter(store=store, is_active=True).order_by("is_outlet", "priority", "id").first())
        if warehouse:
            level, _ = InventoryLevel.objects.get_or_create(warehouse=warehouse, product=saved)
            opening = form.cleaned_data.get("initial_stock") or 0
            if opening:
                # Starting stock is a movement like any other (a Penyesuaian once the books run), never a bare figure.
                from apps.accounting import stock_adjustments
                try:
                    stock_adjustments.set_quantity(store, level=level, new_quantity=opening, reason="opening",
                        notes="Stok awal di halaman produk", actor=request.user)
                except stock_adjustments.AdjustmentError as error:
                    raise ValidationError(f"Stok awal: {error}") from error
    details = {"label": str(saved)}
    if entity is Product and instance is not None:
        details["changes"] = product_history.describe(before, product_history.snapshot(saved.pk))
    AuditLog.objects.create(store=store, actor=request.user,
        action=f"{section}.{'updated' if instance else 'created'}", object_type=entity.__name__,
        object_id=str(saved.id), details=details)
    return saved, kept


@login_required(login_url="/login/")
def merchant_settings(request):
    store = _staff_store(request)
    _require_editor(request, store)
    form = StoreSettingsForm(request.POST or None, request.FILES or None,
        instance=store, store=store)
    if request.method == "POST" and form.is_valid():
        form.save()
        form.save_uploads(store)
        AuditLog.objects.create(store=store, actor=request.user, action="store.settings_updated",
            object_type="Store", object_id=str(store.id), details={"fields": list(form.changed_data)})
        messages.success(request, "Tampilan toko online berhasil disimpan.")
        return redirect("merchant-settings")
    return render(request, "merchant/settings.html", _merchant_context(request, store,
        title="Tampilan toko online", form=form, editing=True, section="settings",
        storefront_templates={key: {**preset, "font_stack": Store.FONT_STACKS[
            preset["values"]["font_family"]]} for key, preset in STOREFRONT_TEMPLATES.items()}))


@login_required(login_url="/login/")
def merchant_online_store(request):
    """The online shop as one sales channel of the company: whether shoppers see it, its address,
    the open/close switch and what is left to set up. None of this belongs on Beranda."""
    store = _staff_store(request)
    setup = setup_steps(store)
    return render(request, "merchant/online_store.html", _merchant_context(request, store,
        title="Toko online", live_state=store_state(store), setup=setup,
        setup_done=sum(step.done for step in setup), online_orders=website_orders_count(store)))


def website_orders_count(store):
    from .scope import website_orders
    return website_orders(store).count()


@login_required(login_url="/login/")
def merchant_apply_template(request):
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_editor(request, store)
    key = request.POST.get("template", "")
    if key not in STOREFRONT_TEMPLATES:
        messages.error(request, "Template tidak dikenal.")
        return redirect("merchant-settings")
    preset = apply_storefront_template(store, key)
    AuditLog.objects.create(store=store, actor=request.user, action="store.template_applied",
        object_type="Store", object_id=str(store.id), details={"template": key})
    messages.success(request, f"Template {preset['label']} diterapkan. Logo, foto sampul, dan teks "
        "Anda tidak berubah.")
    return redirect("merchant-settings")


def _order_link(request, store, customer):
    """The "Tautan pesan" card: None when the plan or the person may not use it."""
    from apps.shops.permissions import can
    from apps.tax import order_link
    from apps.tax.sharing import whatsapp_link
    if not (can(request.user, store, "sales.edit") and order_link.offered(store)):
        return None
    if not customer.order_token:
        return {"url": ""}
    url = request.build_absolute_uri(reverse("order-link", args=[customer.order_token]))
    return {"url": url, "whatsapp": whatsapp_link(customer.phone,
        f"Halo {customer.name}, silakan pesan barang dari {store.name} lewat halaman ini: {url} . "
        "Tautan ini khusus untuk Anda, mohon tidak dibagikan.")}


@login_required(login_url="/login/")
def merchant_customer_detail(request, customer_id):
    store = _staff_store(request)
    _require_roles(request, store, roles("customers.view"))
    customer = get_object_or_404(Customer, id=customer_id, store=store)

    # FK-linked orders first; fall back to phone or channel_buyer matching
    from apps.channels.models import ChannelOrder
    orders = Order.objects.filter(store=store, customer=customer)
    if not orders.exists():
        if customer.phone:
            orders = Order.objects.filter(store=store, phone=customer.phone)
        elif customer.channel_buyer_id:
            order_ids = ChannelOrder.objects.filter(
                buyer_id=customer.channel_buyer_id
            ).values_list("order_id", flat=True)
            orders = Order.objects.filter(store=store, id__in=order_ids)
    orders = orders.select_related("invoice").prefetch_related("items__product").order_by("-created_at")

    UNSOLD_SET = {"pending", "payment_failed", "cancelled"}
    paid_orders = orders.exclude(status__in=UNSOLD_SET)

    stats = paid_orders.aggregate(lifetime_spend=Sum("total"), order_count=Count("id"))
    count = stats["order_count"] or 0
    lifetime_spend = stats["lifetime_spend"] or 0
    average_order = (lifetime_spend / count) if count else 0

    # Channel breakdown
    channel_label = dict(Order.CHANNELS)
    channel_breakdown = list(
        paid_orders.values("channel")
        .annotate(orders=Count("id"), revenue=Sum("total"))
        .order_by("-revenue")
    )
    for row in channel_breakdown:
        row["label"] = channel_label.get(row["channel"], row["channel"])

    # Top products this customer bought
    top_products = list(
        OrderItem.objects.filter(order__in=paid_orders)
        .values("name", "sku")
        .annotate(units=Sum("quantity"), revenue=Sum("line_total"))
        .order_by("-revenue")[:8]
    )

    # Days since last order
    last_order = paid_orders.order_by("-created_at").first()
    from django.utils import timezone as tz
    days_since = (tz.localdate() - local_day(last_order.created_at)).days if last_order else None

    from apps.accounting.views import render_partial
    from apps.channels.invoice_filters import PRESETS, apply_filters, date_range, values
    from apps.tax.receivables import statement
    open_lines, receivable = statement(store, customer.pk, tz.localdate())
    overdue_receivable = sum((line["due"] for line in open_lines if line["late_days"]), 0)

    # The purchase history: filter it, and show what was bought in what is left.
    history, active_filters = apply_filters(orders, request.GET, tz.localdate())
    history = history.order_by("-created_at")
    sold = history.exclude(status__in={"cancelled", "payment_failed"})  # bought, paid or not
    rows = list(OrderItem.objects.filter(order__in=sold).values("name", "sku").annotate(
        units=Sum("quantity"), orders=Count("order", distinct=True), revenue=Sum("line_total"),
        last=Max("order__created_at")).order_by("-units", "-revenue"))
    names = dict(Order.CHANNELS)
    hist_channels = [(code, names.get(code, code)) for code in
        orders.order_by().values_list("channel", flat=True).distinct()]
    start, end, _label = date_range(request.GET, tz.localdate())
    spend = sold.aggregate(total=Sum("total"))["total"] or 0
    return render_partial(request, "merchant/customer_detail.html", "merchant/_customer_history.html",
        _merchant_context(request, store, price_lists=__import__("apps.catalog.models", fromlist=["PriceList"]).PriceList.objects.filter(store=store, is_active=True),
            credit=__import__("apps.tax.credit_limit", fromlist=["position"]).position(customer),
            credit_hold=__import__("apps.tax.credit_limit", fromlist=["overdue_hold"]).overdue_hold(customer),
            may_set_credit=__import__("apps.shops.permissions", fromlist=["can"]).can(request.user, store, "sales.credit"),
            salespeople=list(__import__("apps.tax.salespeople", fromlist=["active"]).active(store)),
            order_link=_order_link(request, store, customer),
        history=history, history_count=history.count(), history_spend=spend,
        history_units=sum(row["units"] or 0 for row in rows), purchased=rows,
        active_filters=active_filters, presets=PRESETS, range_preset=request.GET.get("range", ""),
        date_from=request.GET.get("date_from") or (start.isoformat() if start and not request.GET.get("range") else ""),
        date_to=request.GET.get("date_to") or (end.isoformat() if end and not request.GET.get("range") else ""),
        hist_q=request.GET.get("q", ""), hist_channels=hist_channels,
        hist_selected=values(request.GET, "channel"),
        customer=customer, orders=orders, lifetime_spend=lifetime_spend,
        order_count=count, average_order=average_order,
        channel_breakdown=channel_breakdown, top_products=top_products,
        days_since=days_since, receivable=receivable, overdue_receivable=overdue_receivable,
        open_invoice_count=len(open_lines)))


@login_required(login_url="/login/")
def merchant_engagement(request):
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "manager", "ops", "customer_service", "viewer"})
    summary = engagement_summary(store)
    summary["abandoned_sessions"] = summary["abandoned_sessions"][:50]
    summary["engaged_sessions"] = summary["engaged_sessions"][:50]
    return render(request, "merchant/engagement.html",
        _merchant_context(request, store, **summary))


@login_required(login_url="/login/")
def merchant_integrations(request):
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "manager", "ops", "finance", "viewer"})
    events = OutboxEvent.objects.filter(store=store).order_by("-created_at")[:100]
    mismatches = PaymentTransaction.objects.filter(order__store=store, reconciled=False).exclude(
        status="pending").select_related("order").order_by("-updated_at")
    return render(request, "merchant/integrations.html", _merchant_context(request, store,
        integration_events=events, reconciliation_mismatches=mismatches,
        marketplace_rows=_marketplace_connections(store)))


def _marketplace_connections(store):
    """Each marketplace shop of the company and whether it runs on the API, can be connected now (the
    platform's partner keys are in), or still waits for the connector."""
    from apps.channels.connectors import for_platform
    from apps.channels.models import SalesChannel

    rows = []
    for channel in SalesChannel.objects.filter(store=store, is_active=True).order_by("platform", "name"):
        if channel.connection == "api":
            state, label = "ok", "Terhubung lewat API"
        elif (connector := for_platform(channel.platform)) and connector.ready:
            state, label = "ready", "Siap dihubungkan"
        elif connector:
            state, label = "wait", "Menunggu kunci partner platform"
        else:
            state, label = "file", "Impor file (API belum tersedia)"
        rows.append({"channel": channel, "state": state, "label": label})
    return rows


@login_required(login_url="/login/")
def merchant_finance(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("books.view"))
    start = parse_date(request.GET.get("start", "") or "")
    end = parse_date(request.GET.get("end", "") or "")
    lines = JournalLine.objects.filter(entry__store=store).select_related("entry", "account")
    if start:
        lines = lines.filter(entry__date__gte=start)
    if end:
        lines = lines.filter(entry__date__lte=end)
    lines = lines.order_by("-entry__date", "-entry_id", "-debit", "account__code")
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="jurnal-{store.slug}.csv"'
        writer = csv.writer(response)
        writer.writerow(["Tanggal", "No. jurnal", "Keterangan", "Kode akun", "Nama akun", "Debit", "Kredit"])
        for line in lines.iterator():
            writer.writerow([line.entry.date.isoformat(), line.entry_id, line.entry.memo,
                line.account.code, line.account.name, line.debit, line.credit])
        return response
    accounts = account_balances(store, start=start, end=end)
    by_code = {account.code: account for account in accounts}
    totals = {"debit": sum((a.total_debit for a in accounts), Decimal(0)),
        "credit": sum((a.total_credit for a in accounts), Decimal(0))}
    summary = {"net_revenue": sum((a.balance for a in accounts if a.type == "revenue"), Decimal(0)),
        "gateway": by_code[GATEWAY].balance if GATEWAY in by_code else Decimal(0),
        "vat": by_code[VAT].balance if VAT in by_code else Decimal(0),
        "marketplace": by_code[MARKETPLACE].balance if MARKETPLACE in by_code else Decimal(0),
        "unidentified": by_code[UNIDENTIFIED].balance if UNIDENTIFIED in by_code else Decimal(0)}
    cogs = by_code[COGS].balance if COGS in by_code else Decimal(0)
    expenses = sum((a.balance for a in accounts if a.type == "expense" and a.code != COGS),
        Decimal(0))
    profit = {"revenue": summary["net_revenue"], "cogs": cogs,
        "gross": summary["net_revenue"] - cogs, "expenses": expenses,
        "net": summary["net_revenue"] - cogs - expenses,
        "revenue_lines": [a for a in accounts if a.type == "revenue" and a.balance],
        "expense_lines": [a for a in accounts if a.type == "expense" and a.code != COGS
            and a.balance]}
    missing_cost = (Product.objects.filter(store=store, is_active=True, cost_price__isnull=True)
        .exclude(variants__is_active=True).count() + ProductVariant.objects.filter(
        product__store=store, is_active=True, cost_price__isnull=True,
        product__cost_price__isnull=True).count())
    return render(request, "merchant/finance.html", _merchant_context(request, store,
        accounts=accounts, totals=totals, summary=summary, profit=profit,
        missing_cost=missing_cost, journal_lines=lines[:200], start=start, end=end))


@login_required(login_url="/login/")
def merchant_payment_settings(request):
    store = _staff_store(request)
    _require_roles(request, store, {"admin"})
    account, _ = StorePaymentSettings.objects.get_or_create(store=store)
    form = PaymentSettingsForm(request.POST or None, instance=account)
    if request.method == "POST" and form.is_valid():
        form.save()
        AuditLog.objects.create(store=store, actor=request.user, action="payment_settings.updated",
            object_type="StorePaymentSettings", object_id=str(account.id),
            details={"gateway": account.gateway, "bank_transfer": account.bank_transfer_enabled})
        messages.success(request, "Pengaturan pembayaran disimpan.")
        return redirect("merchant-payment-settings")
    webhook_urls = {gateway: settings.PUBLIC_BASE_URL + reverse(f"store-{gateway}-webhook",
        args=[account.webhook_key]) for gateway in ("doku", "xendit")}
    return render(request, "merchant/payments.html", _merchant_context(request, store, form=form,
        account=account, webhook_urls=webhook_urls, options=payment_options(store),
        platform_doku=platform_doku_available(), platform_fee=settings.PLATFORM_DOKU_FEE_PERCENT,
        doku_environment=doku_environment(), doku_test_url=request.session.pop("doku_test_url", "")))


@login_required(login_url="/login/")
def merchant_platform_balance(request):
    """Saldo pembayaran Patuhdata: what buyers paid through the platform's DOKU account for this store,
    and the payouts Lakuin made or is making to the store's bank account."""
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "finance"})
    account = StorePaymentSettings.objects.filter(store=store).first()
    if request.method == "POST":
        _require_roles(request, store, {"admin"})
        with transaction.atomic():
            Store.objects.select_for_update().get(id=store.id)  # one request at a time
            amount = platform_balance(store)["available"]
            if not account or not account.bank_account_number:
                messages.error(request, "Isi rekening bank di menu Pembayaran terlebih dahulu.")
            elif amount < MIN_PLATFORM_PAYOUT:
                messages.error(request, f"Saldo yang bisa dicairkan minimal "
                    f"Rp{MIN_PLATFORM_PAYOUT:,.0f}.".replace(",", "."))
            else:
                payout = PlatformPayout.objects.create(store=store, amount=amount,
                    bank_name=account.bank_name, bank_account_number=account.bank_account_number,
                    bank_account_holder=account.bank_account_holder, requested_by=request.user)
                AuditLog.objects.create(store=store, actor=request.user,
                    action="platform_payout.requested", object_type="PlatformPayout",
                    object_id=str(payout.id), details={"amount": str(amount)})
                messages.success(request, f"Pencairan Rp{amount:,.0f} diajukan. Dana ditransfer ke "
                    f"{account.bank_name} a.n. {account.bank_account_holder} dalam 1–2 hari kerja."
                    .replace(",", "."))
        return redirect("merchant-platform-balance")
    orders = platform_orders(store).exclude(status__in={"pending", "payment_failed"}).order_by(
        "-created_at")[:50]
    return render(request, "merchant/platform_balance.html", _merchant_context(request, store,
        account=account, summary=platform_balance(store), orders=orders,
        payouts=store.platform_payouts.all()[:20], minimum=MIN_PLATFORM_PAYOUT))


@login_required(login_url="/login/")
def merchant_payment_test(request):
    """Tes koneksi: open a Rp10.000 DOKU test page with the seller's saved keys."""
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, {"admin"})
    account = StorePaymentSettings.objects.filter(store=store).first()
    if not account or account.gateway != "doku" or not account.gateway_ready:
        messages.error(request, "Simpan Client ID dan Secret Key DOKU terlebih dahulu.")
        return redirect("merchant-payment-settings")
    try:
        url = DokuPaymentProvider(client_id=account.doku_client_id,
            secret_key=account.secret_key).check_credentials()
    except ProviderError as error:
        messages.error(request, f"Koneksi DOKU gagal: {error}")
    else:
        request.session["doku_test_url"] = url
        messages.success(request, f"Koneksi DOKU berhasil ({doku_environment()}). Halaman "
            "pembayaran tes Rp10.000 berhasil dibuat; tidak perlu dibayar.")
    AuditLog.objects.create(store=store, actor=request.user, action="payment_settings.tested",
        object_type="StorePaymentSettings", object_id=str(account.id), details={"gateway": "doku"})
    return redirect("merchant-payment-settings")


@login_required(login_url="/login/")
def merchant_integration_retry(request, event_id):
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "manager", "ops", "finance"})
    event = get_object_or_404(OutboxEvent, id=event_id, store=store)
    event.requeue()
    AuditLog.objects.create(store=store, actor=request.user, action="integration.retry_requested",
        object_type="OutboxEvent", object_id=str(event.id), details={"topic": event.topic})
    messages.success(request, "Integrasi dijadwalkan untuk dicoba ulang.")
    return redirect("merchant-integrations")
