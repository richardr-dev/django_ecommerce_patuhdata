"""TikTok Shop Partner API (version 202309) connector, for TikTok Shop and Tokopedia shops.

Tokopedia sellers have been served by the TikTok Shop Partner API since the merger, so both platforms use this
module. One partner app serves every company (App key, App secret and Service ID typed on Platform › Integrasi,
``partner_keys.tiktok``); each company authorizes its shop once ("Hubungkan TikTok Shop"). The shop's tokens and
its ``shop_cipher`` are kept encrypted on its ``SalesChannel`` (``credentials``). Orders come in as the same
``MarketplaceOrder`` as the file import, priced by the same rule (original price per unit, the seller's discount
as the order discount, the buyer's shipping after discounts), so dates, stock, invoices and the books do not change.

Built from TikTok Shop's published Partner API 202309 conventions; **not yet run against TikTok Shop** (needs the
partner app's keys). The fields TikTok returns are read only in ``order_from_api``, ``income_from_statement`` and
``match_items``, so a difference found in testing is fixed in one place.

Signing: parameters other than ``sign`` and ``access_token``, sorted by name and joined as name+value, after the
path, then the JSON body; the whole wrapped in the app secret on both sides and signed with HMAC-SHA256 by the app
secret. The shop's token travels in the ``x-tts-access-token`` header."""
import hashlib
import hmac
import json
import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.utils import timezone

from apps.integrations.http import ProviderError, request_json

from . import partner_keys
from .adapters import (
    STATE_ACTIVE,
    STATE_CANCELLED,
    STATE_COMPLETED,
    STATE_SHIPPED,
    ChannelAdapter,
    ChannelNotReady,
    MarketplaceOrder,
    OrderLine,
)

AUTH_HOST = "https://auth.tiktok-shops.com"
API_HOST = "https://open-api.tiktokglobalshop.com"
AUTHORIZE_URL = "https://services.tiktokshop.com/open/authorize"
TOKEN_PATH = "/api/v2/token/get"
REFRESH_PATH = "/api/v2/token/refresh"
SHOPS_PATH = "/authorization/202309/shops"
ORDER_SEARCH_PATH = "/order/202309/orders/search"
PRODUCT_SEARCH_PATH = "/product/202309/products/search"
INVENTORY_PATH = "/product/202309/products/{product_id}/inventory/update"
STATEMENTS_PATH = "/finance/202309/statements"
STATEMENT_ORDERS_PATH = "/finance/202309/statements/{statement_id}/statement_transactions"
WITHDRAWALS_PATH = "/finance/202309/withdrawals"
RETURNS_SEARCH_PATH = "/return_refund/202309/returns/search"
# Return statuses whose units really came back and were refunded.
RETURNED = {"RETURN_OR_REFUND_REQUEST_COMPLETE", "REFUND_COMPLETED", "COMPLETED"}

WINDOW = timedelta(days=15)
FIRST_SYNC = timedelta(days=30)
PAGE = 100
# TikTok's order status → our state and the label people read (same words as the file import).
STATUSES = {
    "UNPAID": (STATE_ACTIVE, "Belum dibayar"),
    "ON_HOLD": (STATE_ACTIVE, "Ditahan"),
    "AWAITING_SHIPMENT": (STATE_ACTIVE, "Perlu dikirim"),
    "PARTIALLY_SHIPPING": (STATE_ACTIVE, "Dikirim sebagian"),
    "AWAITING_COLLECTION": (STATE_ACTIVE, "Menunggu dijemput"),
    "IN_TRANSIT": (STATE_SHIPPED, "Dalam pengiriman"),
    "DELIVERED": (STATE_SHIPPED, "Terkirim"),
    "COMPLETED": (STATE_COMPLETED, "Selesai"),
    "CANCELLED": (STATE_CANCELLED, "Dibatalkan"),
}
# What a settled order's statement transaction kept, by our income field (first names TikTok has used).
STATEMENT_FEES = {
    "commission": ("platform_commission_amount", "referral_fee_amount"),
    "admin_fee": ("transaction_fee_amount", "payment_fee_amount"),
    "service_fee": ("sfp_service_fee_amount", "service_fee_amount", "dynamic_commission_amount"),
    "affiliate": ("affiliate_commission_amount", "affiliate_partner_commission_amount",
        "affiliate_ads_commission_amount"),
    "shipping_fee": ("shipping_cost_amount", "actual_shipping_fee_amount"),
    "voucher": ("voucher_xtra_service_fee_amount", "cofunded_promotion_amount"),
    "ads": ("gmv_max_ads_amount", "ads_fee_amount"),
    "pph22": ("withholding_tax_amount", "tax_withheld_amount"),
}


def configured():
    return partner_keys.tiktok().ready


def _require_config():
    if not configured():
        raise ChannelNotReady("Kunci aplikasi TikTok Shop belum dipasang (Platform › Integrasi).")


def sign(path, params, body, secret):
    """TikTok Shop's request signature (hex HMAC-SHA256)."""
    base = path + "".join(f"{key}{params[key]}" for key in sorted(params) if key not in {"sign", "access_token"})
    if body:
        base += body
    wrapped = f"{secret}{base}{secret}"
    return hmac.new(secret.encode(), wrapped.encode(), hashlib.sha256).hexdigest()


def _checked(body):
    """TikTok answers HTTP 200 with a non-zero ``code`` when a call is refused."""
    if str(body.get("code", 0)) != "0":
        raise ProviderError(f"TikTok Shop: {body.get('code')} {body.get('message', '')}".strip())
    return body.get("data") or {}


def authorize_url(state):
    """Where the seller signs in to TikTok Shop and approves this app. TikTok returns to the redirect URL set on
    the app in Partner Center (``merchant-tiktok-callback``) with ``code`` and our ``state``."""
    _require_config()
    keys = partner_keys.tiktok()
    if not keys.service_id:
        raise ChannelNotReady("Service ID aplikasi TikTok Shop belum diisi (Platform › Integrasi).")
    return f"{AUTHORIZE_URL}?{urlencode({'service_id': keys.service_id, 'state': state})}"


def _token_call(path, params):
    keys = partner_keys.tiktok()
    query = {"app_key": keys.app_key, "app_secret": keys.app_secret, **params}
    return _checked(request_json(f"{AUTH_HOST}{path}?{urlencode(query)}", attempts=1))


def _store_tokens(channel, data, *, shop=None):
    creds = dict(channel.credentials)
    creds.update(access_token=data["access_token"], refresh_token=data["refresh_token"],
        expires_at=_moment(data.get("access_token_expire_in")).isoformat()
            if data.get("access_token_expire_in") else "")
    if shop:
        creds["shop_cipher"] = shop.get("cipher") or ""
        channel.external_shop_id = str(shop.get("id") or "")
    channel.credentials = creds
    channel.connection = "api"
    channel.last_error = ""
    channel.save(update_fields=["encrypted_credentials", "external_shop_id", "connection", "last_error"])


def connect(channel, code):
    """The seller came back from TikTok Shop: trade the one-time code for tokens and find the shop (its cipher is
    needed on every shop call). With several authorized shops, the Indonesian one is taken."""
    _require_config()
    data = _token_call(TOKEN_PATH, {"auth_code": code, "grant_type": "authorized_code"})
    channel.credentials = {"access_token": data["access_token"]}
    shops = call(channel, SHOPS_PATH, with_shop=False).get("shops") or []
    if not shops:
        raise ProviderError("TikTok Shop tidak mengirim toko yang diizinkan.")
    shop = next((s for s in shops if str(s.get("region", "")).upper() == "ID"), shops[0])
    _store_tokens(channel, data, shop=shop)


def disconnect(channel):
    channel.credentials = {}
    channel.connection = "csv"
    channel.save(update_fields=["encrypted_credentials", "connection"])


def access_token(channel):
    """The shop's access token, refreshed when it is about to expire."""
    _require_config()
    creds = channel.credentials
    if not creds.get("access_token"):
        raise ChannelNotReady("Toko ini belum dihubungkan ke TikTok Shop. Tekan Hubungkan TikTok Shop.")
    expires = datetime.fromisoformat(creds["expires_at"]) if creds.get("expires_at") else None
    if expires is None or expires > timezone.now() + timedelta(minutes=10):
        return creds["access_token"]
    data = _token_call(REFRESH_PATH, {"refresh_token": creds["refresh_token"], "grant_type": "refresh_token"})
    _store_tokens(channel, data)
    return data["access_token"]


def call(channel, path, *, method="GET", params=None, payload=None, with_shop=True, now=None):
    keys = partner_keys.tiktok()
    token = access_token(channel)
    query = OrderedDict(app_key=keys.app_key, timestamp=int(now or time.time()))
    if with_shop:
        cipher = channel.credentials.get("shop_cipher", "")
        if not cipher:
            raise ChannelNotReady("Toko TikTok Shop ini belum lengkap terhubung. Tekan Hubungkan TikTok Shop lagi.")
        query["shop_cipher"] = cipher
    query.update({key: value for key, value in (params or {}).items() if value not in (None, "")})
    body = json.dumps(payload, separators=(",", ":")) if payload is not None else ""
    query["sign"] = sign(path, query, body, keys.app_secret)
    url = f"{API_HOST}{path}?{urlencode(query)}"
    # The body sent must be the exact bytes signed.
    return _checked(request_json(url, method=method, encoded_payload=body.encode() if body else None,
        attempts=2 if method == "GET" else 1, headers={"x-tts-access-token": token}))


def _money(value):
    return Decimal(str(value or 0))


def _moment(value):
    return datetime.fromtimestamp(int(value), tz=UTC) if value else None


def order_from_api(order):
    """One order of ``orders/search`` as a ``MarketplaceOrder``. TikTok lists one line item per unit; units of the
    same SKU become one line."""
    grouped = OrderedDict()
    seller_discount = Decimal(0)
    tracking, courier = "", ""
    for item in order.get("line_items") or []:
        if item.get("is_gift"):
            continue
        sku = (item.get("seller_sku") or "").strip() or f"[Tanpa SKU: {item.get('product_name', '')[:60]}]"
        price = _money(item.get("original_price") or item.get("sale_price"))
        key = (sku, price)
        name = item.get("product_name") or ""
        if item.get("sku_name"):
            name = f"{name} · {item['sku_name']}"
        line = grouped.setdefault(key, {"sku": sku, "price": price, "quantity": 0, "name": name[:160]})
        line["quantity"] += int(item.get("quantity") or 1)
        seller_discount += abs(_money(item.get("seller_discount")))
        tracking = tracking or (item.get("tracking_number") or "")
        courier = courier or (item.get("shipping_provider_name") or "")
    lines = [OrderLine(sku=line["sku"], quantity=line["quantity"], unit_price=line["price"], name=line["name"])
        for line in grouped.values()]
    payment = order.get("payment") or {}
    address = order.get("recipient_address") or {}
    places = {d.get("address_level_name", "").lower(): d.get("address_name", "")
        for d in address.get("district_info") or []}
    state, label = STATUSES.get(order.get("status", ""), (STATE_ACTIVE, order.get("status", "")))
    return MarketplaceOrder(
        external_id=str(order["id"]),
        buyer_name=(address.get("name") or "")[:120],
        phone=(address.get("phone_number") or "")[:30],
        address=address.get("full_address") or ", ".join(filter(None, (places.get("city"),
            places.get("province")))),
        lines=lines, shipping_cost=_money(payment.get("shipping_fee")), discount=seller_discount,
        placed_at=_moment(order.get("create_time")), paid_at=_moment(order.get("paid_time")),
        courier=courier[:80] or (order.get("shipping_provider") or "")[:80],
        tracking_number=tracking or (order.get("tracking_number") or ""),
        status_text=label, state_override=state, raw={"order_id": str(order["id"]), "status": order.get("status", "")})


def income_from_statement(row, released_on):
    """One settled order of a statement as the income import's row: what reached the seller and what was kept."""
    from .parsers.income import IncomeRow
    fees, lines = {}, []
    for field, names in STATEMENT_FEES.items():
        parts = [(name, field, abs(_money(row.get(name)))) for name in names]
        value = sum((amount for *_, amount in parts), Decimal(0))
        if value:
            fees[field] = value
            lines += [part for part in parts if part[2]]
    return IncomeRow(order_id=str(row.get("order_id") or ""), net=_money(row.get("settlement_amount")),
        released_on=released_on, fees=fees, line=0, lines=lines)


def returned_units(returns):
    """``returns/search`` rows → ``{order_id: {sku: units}}`` of the finished returns (one line item per unit)."""
    out = {}
    for row in returns:
        if str(row.get("return_status", "")).upper() not in RETURNED or not row.get("order_id"):
            continue
        units = out.setdefault(str(row["order_id"]), {})
        for item in row.get("return_line_items") or []:
            sku = (item.get("seller_sku") or "").strip()
            if sku:
                units[sku] = units.get(sku, 0) + int(item.get("quantity") or 1)
    return {order: units for order, units in out.items() if units}


def _windows(start, end):
    while start < end:
        stop = min(start + WINDOW, end)
        yield start, stop
        start = stop


class TikTokAdapter(ChannelAdapter):
    def fetch_orders(self, since):
        """Orders changed since ``since`` (update time). Unpaid ones are left out: the import decides what becomes
        a sale (finished, cancelled, returned)."""
        end = timezone.now()
        start = since - timedelta(minutes=10) if since else end - FIRST_SYNC
        orders, seen = [], set()
        for begin, stop in _windows(start, end):
            token = ""
            while True:
                page = call(self.channel, ORDER_SEARCH_PATH, method="POST",
                    params={"page_size": PAGE, "page_token": token},
                    payload={"update_time_ge": int(begin.timestamp()), "update_time_lt": int(stop.timestamp())})
                for row in page.get("orders") or []:
                    if row.get("status") == "UNPAID" or str(row.get("id")) in seen:
                        continue
                    seen.add(str(row.get("id")))
                    orders.append(order_from_api(row))
                token = page.get("next_page_token") or ""
                if not token:
                    break
        return orders

    def fetch_income(self, since):
        """Orders settled since ``since``, from the shop's statements, as income rows."""
        end = timezone.now()
        start = since - timedelta(days=2) if since else end - FIRST_SYNC
        rows, seen = [], set()
        for begin, stop in _windows(start, end):
            token = ""
            while True:
                page = call(self.channel, STATEMENTS_PATH, params={"statement_time_ge": int(begin.timestamp()),
                    "statement_time_lt": int(stop.timestamp()), "page_size": PAGE, "page_token": token,
                    "sort_field": "statement_time"})
                for statement in page.get("statements") or []:
                    released = timezone.localdate(_moment(statement.get("statement_time")) or end)
                    rows += self._statement_orders(statement["id"], released, seen)
                token = page.get("next_page_token") or ""
                if not token:
                    break
        return rows

    def _statement_orders(self, statement_id, released, seen):
        rows, token = [], ""
        path = STATEMENT_ORDERS_PATH.format(statement_id=statement_id)
        while True:
            page = call(self.channel, path, params={"page_size": PAGE, "page_token": token})
            for row in page.get("statement_transactions") or []:
                order_id = str(row.get("order_id") or "")
                if not order_id or order_id in seen or str(row.get("type", "ORDER")).upper() != "ORDER":
                    continue
                seen.add(order_id)
                rows.append(income_from_statement(row, released))
            token = page.get("next_page_token") or ""
            if not token:
                return rows

    def fetch_returns(self, start, end):
        """Finished returns created between two moments, as ``{order_id: {sku: units}}``."""
        rows, seen = [], set()
        for begin, stop in _windows(start, end):
            token = ""
            while True:
                page = call(self.channel, RETURNS_SEARCH_PATH, method="POST",
                    params={"page_size": PAGE, "page_token": token},
                    payload={"create_time_ge": int(begin.timestamp()), "create_time_lt": int(stop.timestamp())})
                for row in page.get("return_orders") or page.get("returns") or []:
                    key = row.get("return_id")
                    if key not in seen:
                        seen.add(key)
                        rows.append(row)
                token = page.get("next_page_token") or ""
                if not token:
                    break
        return returned_units(rows)

    def fetch_wallet(self, start, end):
        """Withdrawals from the shop's TikTok balance to the bank between two dates, as wallet rows
        ``(day, text, amount, order, balance, transaction id)``. Settled orders reach the balance through
        ``fetch_income`` (the statements), so only what left it is read here."""
        begin = timezone.make_aware(datetime.combine(start, datetime.min.time()))
        finish = timezone.make_aware(datetime.combine(end, datetime.max.time()))
        rows, seen = [], set()
        for low, high in _windows(begin, finish):
            token = ""
            while True:
                page = call(self.channel, WITHDRAWALS_PATH, params={"create_time_ge": int(low.timestamp()),
                    "create_time_lt": int(high.timestamp()), "types": "WITHDRAW", "page_size": PAGE,
                    "page_token": token})
                for row in page.get("withdrawals") or []:
                    key = str(row.get("id") or "")
                    if key in seen or str(row.get("status", "")).upper() not in {"SUCCESS", "SUCCEEDED", "COMPLETED"}:
                        continue
                    if str(row.get("type", "WITHDRAW")).upper() != "WITHDRAW":
                        continue
                    seen.add(key)
                    amount = -abs(_money(row.get("amount")))
                    when = _moment(row.get("create_time"))
                    if amount and when:
                        rows.append((timezone.localdate(when), "Penarikan dana ke rekening", amount, "", None,
                            f"tw-{key}"))
                token = page.get("next_page_token") or ""
                if not token:
                    break
        return rows

    def push_stock(self, listing, quantity):
        _require_config()
        if not listing.external_item_id or not listing.external_sku_id:
            raise ChannelNotReady("SKU ini belum ditemukan di TikTok Shop. Tekan Ambil produk TikTok Shop.")
        call(self.channel, INVENTORY_PATH.format(product_id=listing.external_item_id), method="POST",
            payload={"skus": [{"id": listing.external_sku_id, "inventory": [{"quantity": max(int(quantity), 0)}]}]})


def match_items(channel):
    """Read the shop's products from TikTok Shop and give each listing (by seller SKU) its product / SKU id, so
    stock can be pushed. Returns (matched, unknown TikTok SKUs)."""
    ids, token = {}, ""
    while True:
        page = call(channel, PRODUCT_SEARCH_PATH, method="POST", params={"page_size": PAGE, "page_token": token},
            payload={"status": "ACTIVATE"})
        for product in page.get("products") or []:
            for sku in product.get("skus") or []:
                if sku.get("seller_sku"):
                    ids[sku["seller_sku"].strip()] = (str(product["id"]), str(sku["id"]))
        token = page.get("next_page_token") or ""
        if not token:
            break
    matched = 0
    for listing in channel.listings.all():
        found = ids.get(listing.sku)
        if found and (listing.external_item_id, listing.external_sku_id) != found:
            listing.external_item_id, listing.external_sku_id = found
            listing.sync_error = ""
            listing.save(update_fields=["external_item_id", "external_sku_id", "sync_error"])
        matched += bool(found)
    known = set(channel.listings.values_list("sku", flat=True))
    return matched, sorted(set(ids) - known)
