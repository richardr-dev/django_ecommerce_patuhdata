"""Kalkulator harga marketplace: keep each product's margin after what Shopee, TikTok Shop, Tokopedia, Lazada and
Blibli take, so a seller never sells below cost without knowing.

Three sources of a marketplace's cut, in this order of trust:
1. **Tarif nyata** (``real_rates``): what the seller's own released orders of the last ``LOOKBACK`` days actually
   lost to the marketplace (``ChannelOrderIncome`` from the Penghasilan file or the API), as a share of the goods value.
   It follows every fee change by itself, from the next import on.
2. **The company's own table** (``MarketplaceFeeProfile``): typed or copied from the real rates.
3. ``DEFAULTS``: a rough start, shown as "perkiraan" until the seller checks it against Seller Center.

Worked example (pinned in ``tests/test_margin_guard.py``), non-PKP: HPP Rp60.000, fixed fee Rp1.250, fees 10%,
ads 5%, PPh 0,5%, target margin 20% → price (60.000 + 1.250) ÷ (1 − 0,20 − 0,005 − 0,10 − 0,05) = Rp94.961, rounded
up to Rp95.000; the seller then keeps Rp95.000 − 9.500 − 4.750 − 475 − 1.250 − 60.000 = Rp19.025 (20,0%).

PKP: the marketplace price includes PPN. Fees and ads are taken on the price the buyer pays; PPN (price − DPP) is owed
to the state; PPh and the margin are measured on the DPP."""
import math
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from django.db.models import F, Sum

ZERO = Decimal(0)
HUNDRED = Decimal(100)
LOOKBACK = 90
ROUND_TO = 100   # suggested prices round up to the next Rp100

PLATFORMS = ("shopee", "tiktok_shop", "tokopedia", "lazada", "blibli")
LABELS = {"shopee": "Shopee", "tiktok_shop": "TikTok Shop", "tokopedia": "Tokopedia", "lazada": "Lazada",
    "blibli": "Blibli"}
PARTS = (
    ("admin_pct", "Biaya admin / komisi"),
    ("service_pct", "Program & layanan (gratis ongkir, cashback, voucher toko)"),
    ("payment_pct", "Biaya transaksi & lain-lain"),
    ("affiliate_pct", "Komisi afiliasi"),
    ("ads_pct", "Iklan"),
)
FEE_PARTS = ("admin_pct", "service_pct", "payment_pct", "affiliate_pct")
# Rough starting points only (fees differ by category, seller type and programme, and change often): the page says
# "perkiraan" and asks the seller to check them, or to use the real rate once orders are imported.
DEFAULTS = {
    "shopee": {"admin_pct": 8, "service_pct": 4, "payment_pct": 0, "affiliate_pct": 0, "ads_pct": 0, "fixed_fee": 0},
    "tiktok_shop": {"admin_pct": 6, "service_pct": 4, "payment_pct": 0, "affiliate_pct": 0, "ads_pct": 0, "fixed_fee": 0},
    "tokopedia": {"admin_pct": 6, "service_pct": 4, "payment_pct": 0, "affiliate_pct": 0, "ads_pct": 0, "fixed_fee": 0},
    "lazada": {"admin_pct": 7, "service_pct": 3, "payment_pct": 0, "affiliate_pct": 0, "ads_pct": 0, "fixed_fee": 0},
    "blibli": {"admin_pct": 5, "service_pct": 2, "payment_pct": 0, "affiliate_pct": 0, "ads_pct": 0, "fixed_fee": 0},
}
DEFAULT_TARGET = Decimal(20)
DEFAULT_PPH = Decimal("0.5")


class MarginError(ValueError):
    pass


@dataclass
class Rates:
    admin_pct: Decimal = ZERO
    service_pct: Decimal = ZERO
    payment_pct: Decimal = ZERO
    affiliate_pct: Decimal = ZERO
    ads_pct: Decimal = ZERO
    fixed_fee: Decimal = ZERO
    pph_pct: Decimal = DEFAULT_PPH
    target_pct: Decimal = DEFAULT_TARGET
    source: str = "default"   # default | own | real

    @property
    def fee_pct(self):
        return sum((getattr(self, name) for name in FEE_PARTS), ZERO)

    @property
    def cut_pct(self):
        """Everything the marketplace takes as a share of the price: fees and ads."""
        return self.fee_pct + self.ads_pct


def _d(value):
    return Decimal(str(value or 0))


def rates_for(store, platform):
    """The company's table for ``platform``, else the rough defaults."""
    from .models import MarketplaceFeeProfile
    row = MarketplaceFeeProfile.objects.filter(store=store, platform=platform).first()
    if row:
        return Rates(**{name: _d(getattr(row, name)) for name, _ in PARTS}, fixed_fee=_d(row.fixed_fee),
            pph_pct=_d(row.pph_pct), target_pct=_d(row.target_pct), source="own")
    start = DEFAULTS.get(platform, DEFAULTS["shopee"])
    return Rates(**{name: _d(start[name]) for name, _ in PARTS}, fixed_fee=_d(start["fixed_fee"]), source="default")


def real_rates(store, platform, today):
    """What the seller's released orders of the last ``LOOKBACK`` days actually lost, as a share of the goods value
    the buyers paid (order total less shipping). None without released orders."""
    from .models import ChannelOrderIncome
    incomes = ChannelOrderIncome.objects.filter(channel_order__channel__store=store,
        channel_order__channel__platform=platform, released_on__gte=today - timedelta(days=LOOKBACK))
    totals = incomes.aggregate(base=Sum(F("channel_order__order__total") - F("channel_order__order__shipping_cost")),
        commission=Sum("commission"), admin=Sum("admin_fee"), service=Sum("service_fee"), shipping=Sum("shipping_fee"),
        voucher=Sum("voucher"), other=Sum("other_fee"), affiliate=Sum("affiliate"), ads=Sum("ads"), pph=Sum("pph22"))
    base = totals["base"] or ZERO
    if base <= 0:
        return None

    def pct(*names):
        return (sum((totals[name] or ZERO for name in names), ZERO) * HUNDRED / base).quantize(Decimal("0.01"))
    found = {"orders": incomes.count(), "base": base, "admin_pct": pct("commission", "admin"),
        "service_pct": pct("service", "shipping", "voucher"), "payment_pct": pct("other"),
        "affiliate_pct": pct("affiliate"), "ads_pct": pct("ads"), "pph_pct": pct("pph"), "days": LOOKBACK}
    found["cut_pct"] = sum((found[name] for name, _ in PARTS), ZERO)
    return found


def _vat(store, is_pkp):
    return (_d(store.tax_rate) if is_pkp and store.tax_rate else ZERO) / HUNDRED


def quote(price, cost, rates, *, vat=ZERO):
    """What one unit sold at ``price`` leaves the seller: the marketplace's cut, PPN, PPh, profit and margin."""
    price, cost = _d(price), _d(cost)
    dpp = price / (1 + vat) if vat else price
    fees = price * rates.fee_pct / HUNDRED + rates.fixed_fee
    ads = price * rates.ads_pct / HUNDRED
    pph = dpp * rates.pph_pct / HUNDRED
    ppn = price - dpp
    profit = dpp - fees - ads - pph - cost
    q = Decimal(1)
    return {"price": price, "dpp": dpp.quantize(q), "ppn": ppn.quantize(q), "fees": fees.quantize(q),
        "ads": ads.quantize(q), "pph": pph.quantize(q), "cost": cost, "received": (price - fees - ads - pph).quantize(q),
        "profit": profit.quantize(q), "margin": (profit * HUNDRED / dpp).quantize(Decimal("0.1")) if dpp else ZERO}


def price_for(cost, rates, *, margin=None, vat=ZERO):
    """The lowest price (rounded up to Rp100) that keeps ``margin`` % of the DPP after the marketplace's cut and PPh.
    ``margin=0`` is the break-even price. None when no price can (the cut and margin reach 100%)."""
    margin = rates.target_pct if margin is None else _d(margin)
    denominator = (1 - (rates.pph_pct + margin) / HUNDRED) / (1 + vat) - rates.cut_pct / HUNDRED
    if denominator <= 0:
        return None
    raw = (_d(cost) + rates.fixed_fee) / denominator
    return Decimal(math.ceil((raw / ROUND_TO).to_integral_value(ROUND_CEILING))) * ROUND_TO


def _sold_prices(store, platform, today):
    """Average price each product / size actually sold at on ``platform`` in the last ``LOOKBACK`` days."""
    from apps.orders.models import OrderItem
    rows = (OrderItem.objects.filter(order__store=store, order__channel_order__channel__platform=platform,
        order__created_at__date__gte=today - timedelta(days=LOOKBACK)).exclude(order__status__in=("cancelled", "refunded"))
        .values("product_id", "variant_id").annotate(value=Sum("line_total"), units=Sum("quantity")))
    return {(row["product_id"], row["variant_id"]): (row["value"] / row["units"], row["units"])
        for row in rows if row["units"]}


def check_catalog(store, platform, rates, today, *, is_pkp=None):
    """Every active product (each size for products with sizes) priced against ``platform``: Rugi (a loss per unit),
    Tipis (below the target margin), Aman, or Tanpa HPP (no cost price: the margin cannot be known)."""
    from apps.catalog.models import Product
    from apps.tax.services import tax_profile
    if is_pkp is None:
        is_pkp = tax_profile(store).is_pkp
    vat = _vat(store, is_pkp)
    sold = _sold_prices(store, platform, today)
    rows = []
    products = Product.objects.filter(store=store, is_active=True, is_digital=False, merged_into__isnull=True
        ).prefetch_related("variants").order_by("name")
    for product in products:
        variants = [v for v in product.variants.all() if v.is_active]
        items = [(v, v.effective_price, v.cost_price if v.cost_price is not None else product.cost_price,
            f"{product.name} · {v.name}", v.sku) for v in variants] or [
            (None, product.price, product.cost_price, product.name, product.sku)]
        for variant, price, cost, name, sku in items:
            avg, units = sold.get((product.id, variant.id if variant else None), (None, 0))
            basis = avg or price
            row = {"product": product, "variant": variant, "name": name, "sku": sku, "price": _d(price),
                "sold_avg": avg.quantize(Decimal(1)) if avg else None, "sold_units": units, "basis": _d(basis),
                "cost": cost}
            if cost is None or not cost:
                row.update(status="nocost", label="Tanpa HPP")
            else:
                row["quote"] = quote(basis, cost, rates, vat=vat)
                row["suggested"] = price_for(cost, rates, vat=vat)
                row["break_even"] = price_for(cost, rates, margin=0, vat=vat)
                profit, margin = row["quote"]["profit"], row["quote"]["margin"]
                if profit < 0:
                    row.update(status="loss", label="Rugi")
                elif margin < rates.target_pct:
                    row.update(status="thin", label="Tipis")
                else:
                    row.update(status="ok", label="Aman")
            rows.append(row)
    order = {"loss": 0, "thin": 1, "nocost": 2, "ok": 3}
    rows.sort(key=lambda row: (order[row["status"]], row["quote"]["margin"] if "quote" in row else 0))
    counts = {key: sum(1 for row in rows if row["status"] == key) for key in order}
    return {"rows": rows, "counts": counts, "vat": vat, "is_pkp": is_pkp}


def losing_sales(store, today):
    """Products and sizes that sold at a loss per unit in the last ``LOOKBACK`` days, on each marketplace the company
    sells on (Beranda's warning). Only what actually sold is checked, so it stays quick on a large catalog."""
    from apps.catalog.models import Product, ProductVariant
    from apps.tax.services import tax_profile

    from .models import SalesChannel
    vat = _vat(store, tax_profile(store).is_pkp)
    found = []
    for platform in [code for code in PLATFORMS if SalesChannel.objects.filter(store=store, platform=code).exists()]:
        sold = _sold_prices(store, platform, today)
        if not sold:
            continue
        rates = rates_for(store, platform)
        products = Product.objects.in_bulk({key[0] for key in sold})
        variants = ProductVariant.objects.in_bulk({key[1] for key in sold if key[1]})
        for (product_id, variant_id), (avg, units) in sold.items():
            product, variant = products.get(product_id), variants.get(variant_id)
            if product is None:
                continue
            cost = variant.cost_price if variant and variant.cost_price is not None else product.cost_price
            if not cost:
                continue
            q = quote(avg, cost, rates, vat=vat)
            if q["profit"] < 0:
                found.append({"platform": platform, "sku": variant.sku if variant else product.sku,
                    "name": product.name, "units": units, "loss": -q["profit"] * units})
    return found


def save_rates(store, platform, values, actor=None):
    """Store the company's table for ``platform`` from typed percentages (0–100) and a fixed fee per order."""
    from .models import MarketplaceFeeProfile
    if platform not in PLATFORMS:
        raise MarginError("Marketplace tidak dikenal.")
    clean = {}
    for name in [name for name, _ in PARTS] + ["pph_pct", "target_pct"]:
        try:
            value = _d(str(values.get(name, "") or "0").replace(",", "."))
        except InvalidOperation:
            raise MarginError("Isi persen dengan angka, mis. 8 atau 2,5.") from None
        if value < 0 or value >= 100:
            raise MarginError("Persen harus antara 0 dan kurang dari 100.")
        clean[name] = value
    try:
        fixed = _d(str(values.get("fixed_fee", "") or "0").replace(".", "").replace(",", ""))
    except InvalidOperation:
        raise MarginError("Biaya tetap per pesanan harus angka rupiah.") from None
    if fixed < 0:
        raise MarginError("Biaya tetap tidak boleh minus.")
    if sum(clean[name] for name, _ in PARTS) + clean["pph_pct"] + clean["target_pct"] >= 100:
        raise MarginError("Potongan marketplace, PPh dan target margin bersama-sama harus di bawah 100%.")
    row, _ = MarketplaceFeeProfile.objects.update_or_create(store=store, platform=platform,
        defaults={**clean, "fixed_fee": fixed, "updated_by": actor})
    return row
