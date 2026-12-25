"""Shopee Open Platform (API v2) connector.

One partner app serves every company (its keys are typed on Platform › Integrasi, else the server's
``SHOPEE_PARTNER_ID`` / ``SHOPEE_PARTNER_KEY``: ``partner_keys.shopee``); each company
authorizes its own shop once ("Hubungkan Shopee"), and the shop's tokens are kept encrypted on its
``SalesChannel`` (``credentials``: access_token, refresh_token, expires_at). Orders come in through the same
``MarketplaceOrder`` shape as the file import, so dates, fees, stock, invoices and the books do not change.

Built from Shopee's published API v2 conventions; **not yet run against Shopee** (needs the partner app's
sandbox keys). The field names Shopee returns are read in ``order_from_detail`` only, so a difference found in
the sandbox is fixed in one place.

Signing: HMAC-SHA256 with the partner key over ``partner_id + path + timestamp`` (public calls) or
``partner_id + path + timestamp + access_token + shop_id`` (shop calls), sent as ``sign`` in the query."""
import hashlib
import hmac
import time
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
    STATE_UNPAID,
    ChannelAdapter,
    ChannelNotReady,
    MarketplaceOrder,
    OrderLine,
)

AUTH_PATH = "/api/v2/shop/auth_partner"
TOKEN_PATH = "/api/v2/auth/token/get"
REFRESH_PATH = "/api/v2/auth/access_token/get"
ORDER_LIST_PATH = "/api/v2/order/get_order_list"
ORDER_DETAIL_PATH = "/api/v2/order/get_order_detail"
ITEM_LIST_PATH = "/api/v2/product/get_item_list"
ITEM_INFO_PATH = "/api/v2/product/get_item_base_info"
MODEL_LIST_PATH = "/api/v2/product/get_model_list"
SHOPS_BY_PARTNER_PATH = "/api/v2/public/get_shops_by_partner"
UPDATE_STOCK_PATH = "/api/v2/product/update_stock"
ESCROW_LIST_PATH = "/api/v2/payment/get_escrow_list"
ESCROW_DETAIL_PATH = "/api/v2/payment/get_escrow_detail"
WALLET_PATH = "/api/v2/payment/get_wallet_transaction_list"
RETURN_LIST_PATH = "/api/v2/returns/get_return_list"
# Return statuses whose units really came back and were refunded (others are still argued or were refused).
RETURNED = {"ACCEPTED", "COMPLETED", "REFUND_PAID"}
# Words for Shopee's wallet transaction types, so ``wallet.classify`` reads them like a downloaded history.
WALLET_TYPES = (("WITHDRAWAL", "Penarikan dana"), ("ADS", "Iklan"), ("ESCROW", "Penghasilan pesanan"),
    ("ADJUSTMENT", "Penyesuaian"), ("FINE", "Denda"), ("PENALTY", "Denda"), ("COMPENSATION", "Kompensasi"),
    ("REFUND", "Pengembalian dana"))

# What Shopee kept from an order (get_escrow_detail → order_income), by our fee field. Whatever is not named here
# lands in "other_fee" (payment total less what was released), so nothing goes missing if a name differs.
ESCROW_FEES = {
    "commission": ("commission_fee",),
    "service_fee": ("service_fee",),
    "admin_fee": ("seller_transaction_fee", "credit_card_transaction_fee"),
    "affiliate": ("order_ams_commission_fee", "ams_commission_fee"),
    "voucher": ("voucher_from_seller", "seller_coin_cash_back"),
    "pph22": ("withholding_tax", "seller_withholding_tax"),
}

WINDOW = timedelta(days=15)          # Shopee allows at most 15 days per order list call
FIRST_SYNC = timedelta(days=30)      # how far back the first pull of a newly connected shop looks
DETAIL_FIELDS = ("buyer_username,recipient_address,item_list,total_amount,shipping_carrier,pay_time,"
    "package_list,estimated_shipping_fee")

# Shopee's order status → our state and the label people read. TO_RETURN waits (a return request can still be
# refused); a return that goes through is recorded with Retur / tukar on the invoice.
STATUSES = {
    "UNPAID": (STATE_UNPAID, "Belum bayar"),
    "READY_TO_SHIP": (STATE_ACTIVE, "Perlu dikirim"),
    "PROCESSED": (STATE_ACTIVE, "Diproses"),
    "RETRY_SHIP": (STATE_ACTIVE, "Perlu dikirim ulang"),
    "IN_CANCEL": (STATE_ACTIVE, "Pembatalan diajukan"),
    "SHIPPED": (STATE_SHIPPED, "Dikirim"),
    "TO_CONFIRM_RECEIVE": (STATE_SHIPPED, "Dikirim"),
    "TO_RETURN": (STATE_SHIPPED, "Pengembalian diajukan"),
    "COMPLETED": (STATE_COMPLETED, "Selesai"),
    "CANCELLED": (STATE_CANCELLED, "Batal"),
}


def configured():
    return partner_keys.shopee().ready


def _require_config():
    if not configured():
        raise ChannelNotReady("Kunci partner Shopee belum dipasang (Platform › Integrasi).")


def sign(path, timestamp, access_token="", shop_id="", keys=None):
    keys = keys or partner_keys.shopee()
    base = f"{keys.partner_id}{path}{timestamp}{access_token}{shop_id}"
    return hmac.new(keys.partner_key.encode(), base.encode(), hashlib.sha256).hexdigest()


def _url(path, *, access_token="", shop_id="", extra=None, now=None, keys=None):
    keys = keys or partner_keys.shopee()
    timestamp = int(now or time.time())
    query = {"partner_id": keys.partner_id, "timestamp": timestamp,
        "sign": sign(path, timestamp, access_token, shop_id, keys=keys)}
    if access_token:
        query.update(access_token=access_token, shop_id=shop_id)
    query.update(extra or {})
    return f"{keys.host}{path}?{urlencode(query, doseq=True)}"


def _checked(body):
    """Shopee answers HTTP 200 with ``error`` filled when a call is refused."""
    if body.get("error"):
        raise ProviderError(f"Shopee: {body.get('error')} {body.get('message', '')}".strip())
    return body


def auth_url(redirect):
    """Where the seller signs in to Shopee and approves this app; Shopee comes back to ``redirect`` with
    ``code`` and ``shop_id``."""
    _require_config()
    return _url(AUTH_PATH, extra={"redirect": redirect})


def _store_tokens(channel, body, shop_id):
    expires = timezone.now() + timedelta(seconds=int(body.get("expire_in") or 0))
    channel.credentials = {"access_token": body["access_token"], "refresh_token": body["refresh_token"],
        "expires_at": expires.isoformat()}
    channel.external_shop_id = str(shop_id)
    channel.connection = "api"
    channel.last_error = ""
    channel.save(update_fields=["encrypted_credentials", "external_shop_id", "connection", "last_error"])


def connect(channel, code, shop_id):
    """The seller came back from Shopee: trade the one-time code for the shop's tokens."""
    _require_config()
    body = _checked(request_json(_url(TOKEN_PATH), method="POST", attempts=1, payload={
        "code": code, "shop_id": int(shop_id), "partner_id": int(partner_keys.shopee().partner_id)}))
    _store_tokens(channel, body, shop_id)


def check_keys(keys):
    """Ask Shopee whether these partner keys are accepted (a signed public call that changes nothing).
    Returns the number of shops that authorized the app; raises ProviderError when Shopee refuses."""
    if not keys.ready:
        raise ChannelNotReady("Isi Partner ID dan Partner key dulu.")
    body = _checked(request_json(_url(SHOPS_BY_PARTNER_PATH, keys=keys, extra={"page_size": 1, "page_no": 1}),
        attempts=1))
    return len(body.get("authed_shop_list") or [])


def disconnect(channel):
    channel.credentials = {}
    channel.connection = "csv"
    channel.save(update_fields=["encrypted_credentials", "connection"])


def access_token(channel):
    """The shop's access token, refreshed when it is about to expire (Shopee's last a few hours)."""
    _require_config()
    creds = channel.credentials
    if not creds.get("access_token") or not channel.external_shop_id:
        raise ChannelNotReady("Toko Shopee ini belum dihubungkan. Tekan Hubungkan Shopee.")
    expires = datetime.fromisoformat(creds["expires_at"]) if creds.get("expires_at") else None
    if expires and expires > timezone.now() + timedelta(minutes=5):
        return creds["access_token"]
    body = _checked(request_json(_url(REFRESH_PATH), method="POST", attempts=1, payload={
        "refresh_token": creds["refresh_token"], "shop_id": int(channel.external_shop_id),
        "partner_id": int(partner_keys.shopee().partner_id)}))
    _store_tokens(channel, body, channel.external_shop_id)
    return body["access_token"]


def call(channel, path, *, method="GET", params=None, payload=None):
    token = access_token(channel)
    url = _url(path, access_token=token, shop_id=channel.external_shop_id, extra=params if method == "GET" else None)
    return _checked(request_json(url, method=method, payload=payload,
        attempts=2 if method == "GET" else 1)).get("response") or {}


def _money(value):
    return Decimal(str(value or 0))


def _moment(value):
    return datetime.fromtimestamp(int(value), tz=UTC) if value else None


def order_from_detail(order):
    """One order of ``get_order_detail`` as a ``MarketplaceOrder``."""
    lines = []
    for item in order.get("item_list") or []:
        name = item.get("item_name") or ""
        if item.get("model_name"):
            name = f"{name} · {item['model_name']}"
        quantity = int(item.get("model_quantity_purchased") or 0)
        price = _money(item.get("model_discounted_price") or item.get("model_original_price"))
        if quantity > 0:
            lines.append(OrderLine(sku=(item.get("model_sku") or item.get("item_sku") or "").strip(),
                quantity=quantity, unit_price=price, name=name[:160]))
    subtotal = sum((line.unit_price * line.quantity for line in lines), Decimal(0))
    total = _money(order.get("total_amount"))
    # What the buyer paid against the lines: more is ongkir the buyer paid, less is a discount (voucher, koin).
    shipping, discount = (total - subtotal, Decimal(0)) if total >= subtotal else (Decimal(0), subtotal - total)
    address = order.get("recipient_address") or {}
    packages = order.get("package_list") or []
    state, label = STATUSES.get(order.get("order_status", ""), (STATE_ACTIVE, order.get("order_status", "")))
    return MarketplaceOrder(
        external_id=str(order["order_sn"]),
        buyer_name=(address.get("name") or order.get("buyer_username") or "")[:120],
        phone=(address.get("phone") or "")[:30],
        address=address.get("full_address") or ", ".join(filter(None, (address.get("city"), address.get("state")))),
        lines=lines, shipping_cost=shipping, discount=discount,
        placed_at=_moment(order.get("create_time")), paid_at=_moment(order.get("pay_time")),
        courier=(order.get("shipping_carrier") or "")[:80],
        tracking_number=(packages[0].get("tracking_number") or "") if packages else "",
        status_text=label, state_override=state, raw={"order_sn": order["order_sn"],
            "order_status": order.get("order_status", "")})


def income_from_escrow(order_sn, released_at, payout_amount, detail):
    """One released order as the income import's row: what reached the seller and what Shopee kept."""
    from .parsers.income import IncomeRow
    income = (detail or {}).get("order_income") or {}
    fees, lines = {}, []
    for field, names in ESCROW_FEES.items():
        parts = [(name, field, abs(_money(income.get(name)))) for name in names]
        value = sum((amount for *_, amount in parts), Decimal(0))
        if value:
            fees[field] = value
            lines += [part for part in parts if part[2]]
    net = _money(payout_amount if payout_amount is not None else income.get("escrow_amount"))
    return IncomeRow(order_id=str(order_sn), net=net, fees=fees, line=0, lines=lines,
        released_on=timezone.localdate(released_at) if released_at else None)


def wallet_transactions(rows):
    """``get_wallet_transaction_list`` rows → ``[(day, text, amount, order_sn, balance, transaction id)]`` of the
    completed transactions. A withdrawal that was created and then cancelled leaves out both rows."""
    cancelled = {str(row.get("withdrawal_id")) for row in rows
        if "WITHDRAWAL" in str(row.get("transaction_type", "")).upper()
        and "CANCEL" in str(row.get("transaction_type", "")).upper() and row.get("withdrawal_id")}
    out = []
    for row in rows:
        kind = str(row.get("transaction_type") or "").upper()
        if str(row.get("status") or "COMPLETED").upper() not in {"COMPLETED", "SUCCESS", "SUCCEEDED"}:
            continue
        if "WITHDRAWAL" in kind and str(row.get("withdrawal_id") or "") in cancelled:
            continue
        amount = _money(row.get("amount"))
        when = _moment(row.get("create_time"))
        if not amount or when is None:
            continue
        word = next((text for key, text in WALLET_TYPES if key in kind), kind.replace("_", " ").title())
        text = " · ".join(part for part in (word, str(row.get("description") or "").strip()) if part)
        balance = row.get("current_balance")
        out.append((timezone.localdate(when), text, amount, str(row.get("order_sn") or ""),
            _money(balance) if balance is not None else None, str(row.get("transaction_id") or "")))
    return out


def returned_units(returns):
    """``get_return_list`` rows → ``{order_sn: {sku: units}}`` of the returns Shopee accepted."""
    out = {}
    for row in returns:
        if str(row.get("status", "")).upper() not in RETURNED or not row.get("order_sn"):
            continue
        units = out.setdefault(str(row["order_sn"]), {})
        for item in row.get("item") or []:
            sku = (item.get("variation_sku") or item.get("model_sku") or item.get("item_sku") or "").strip()
            count = int(item.get("amount") or item.get("quantity") or 0)
            if sku and count > 0:
                units[sku] = units.get(sku, 0) + count
    return {order: units for order, units in out.items() if units}


class ShopeeAdapter(ChannelAdapter):
    def fetch_returns(self, start, end):
        """Accepted returns created between two moments, as ``{order_sn: {sku: units}}``."""
        rows = []
        while start < end:
            stop = min(start + WINDOW, end)
            page_no = 0
            while True:
                page = call(self.channel, RETURN_LIST_PATH, params={"create_time_from": int(start.timestamp()),
                    "create_time_to": int(stop.timestamp()), "page_size": 100, "page_no": page_no})
                rows += page.get("return") or []
                if not page.get("more"):
                    break
                page_no += 1
            start = stop
        seen, unique = set(), []
        for row in rows:
            if row.get("return_sn") not in seen:
                seen.add(row.get("return_sn"))
                unique.append(row)
        return returned_units(unique)

    def fetch_wallet(self, start, end):
        """The shop's wallet (Saldo Penjual) transactions from ``start`` to ``end`` (dates), in 15-day windows."""
        begin = timezone.make_aware(datetime.combine(start, datetime.min.time()))
        finish = timezone.make_aware(datetime.combine(end, datetime.max.time()))
        rows = []
        while begin < finish:
            stop = min(begin + WINDOW, finish)
            page_no = 1
            while True:
                page = call(self.channel, WALLET_PATH, params={"create_time_from": int(begin.timestamp()),
                    "create_time_to": int(stop.timestamp()), "page_size": 100, "page_no": page_no})
                rows += page.get("transaction_list") or []
                if not page.get("more"):
                    break
                page_no += 1
            begin = stop
        seen, unique = set(), []
        for row in rows:      # a window edge can list a transaction twice
            key = row.get("transaction_id") or id(row)
            if key not in seen:
                seen.add(key)
                unique.append(row)
        return wallet_transactions(unique)

    def fetch_income(self, since):
        """Orders whose money Shopee released since ``since``, as income rows (fees, PPh 22, net)."""
        end = timezone.now()
        start = since - timedelta(days=2) if since else end - FIRST_SYNC
        released = []
        while start < end:
            stop = min(start + WINDOW, end)
            page_no = 1
            while True:
                page = call(self.channel, ESCROW_LIST_PATH, params={"release_time_from": int(start.timestamp()),
                    "release_time_to": int(stop.timestamp()), "page_size": 100, "page_no": page_no})
                released += page.get("escrow_list") or []
                if not page.get("more"):
                    break
                page_no += 1
            start = stop
        rows, seen = [], set()
        for row in released:
            if row["order_sn"] in seen:   # a window edge can list an order twice
                continue
            seen.add(row["order_sn"])
            detail = call(self.channel, ESCROW_DETAIL_PATH, params={"order_sn": row["order_sn"]})
            rows.append(income_from_escrow(row["order_sn"], _moment(row.get("escrow_release_time")),
                row.get("payout_amount"), detail))
        return rows

    def fetch_orders(self, since):
        """Orders changed since ``since`` (update time), as MarketplaceOrder objects. Unpaid ones are left out:
        the import decides what becomes a sale (finished, cancelled, returned)."""
        end = timezone.now()
        start = since - timedelta(minutes=10) if since else end - FIRST_SYNC
        numbers = []
        while start < end:
            stop = min(start + WINDOW, end)
            cursor = ""
            while True:
                page = call(self.channel, ORDER_LIST_PATH, params={"time_range_field": "update_time",
                    "time_from": int(start.timestamp()), "time_to": int(stop.timestamp()), "page_size": 100,
                    "cursor": cursor})
                numbers += [row["order_sn"] for row in page.get("order_list") or []]
                if not page.get("more"):
                    break
                cursor = page.get("next_cursor") or ""
            start = stop
        orders = []
        for at in range(0, len(numbers), 50):
            detail = call(self.channel, ORDER_DETAIL_PATH, params={
                "order_sn_list": ",".join(numbers[at:at + 50]), "response_optional_fields": DETAIL_FIELDS})
            orders += [order_from_detail(row) for row in detail.get("order_list") or []
                if row.get("order_status") != "UNPAID"]
        return orders

    def push_stock(self, listing, quantity):
        _require_config()
        if not listing.external_item_id:
            raise ChannelNotReady("SKU ini belum ditemukan di Shopee. Tekan Ambil produk Shopee.")
        model_id = int(listing.external_sku_id or 0)
        result = call(self.channel, UPDATE_STOCK_PATH, method="POST", payload={
            "item_id": int(listing.external_item_id),
            "stock_list": [{"model_id": model_id, "seller_stock": [{"stock": max(int(quantity), 0)}]}]})
        failed = result.get("failure_list") or []
        if failed:
            raise ProviderError(f"Shopee menolak stok: {failed[0].get('failed_reason', '')}"[:300])


def match_items(channel):
    """Read the shop's products from Shopee and give each listing (by SKU) its Shopee item / model id, so stock
    can be pushed. Returns (matched, unknown Shopee SKUs)."""
    item_ids, offset = [], 0
    while True:
        page = call(channel, ITEM_LIST_PATH, params={"offset": offset, "page_size": 100, "item_status": "NORMAL"})
        item_ids += [row["item_id"] for row in page.get("item") or []]
        if not page.get("has_next_page"):
            break
        offset = page.get("next_offset") or offset + 100
    ids = {}   # SKU → (item id, model id or "")
    for at in range(0, len(item_ids), 50):
        info = call(channel, ITEM_INFO_PATH, params={"item_id_list": ",".join(map(str, item_ids[at:at + 50]))})
        for item in info.get("item_list") or []:
            if item.get("has_model"):
                models = call(channel, MODEL_LIST_PATH, params={"item_id": item["item_id"]})
                for model in models.get("model") or []:
                    if model.get("model_sku"):
                        ids[model["model_sku"].strip()] = (str(item["item_id"]), str(model["model_id"]))
            elif item.get("item_sku"):
                ids[item["item_sku"].strip()] = (str(item["item_id"]), "")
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
