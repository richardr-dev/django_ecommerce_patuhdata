"""A demo company for a sales call: installed like a client and filled through the ordinary services.

Toko sepatu & kaos "Demo Sport" (UMKM, not PKP): products with sizes, a mitra with its own price, a B2B customer on
30 days, about two months of Shopee / TikTok Shop / WhatsApp / mitra / B2B sales from the standard sales sheet,
two purchase bills (one paid, one open), rent, salaries and ads, part of the marketplace money received, and the
BCA statement of those months waiting in Kas & bank, with a bank fee and a customer's transfer quoting its invoice,
so "Cocokkan otomatis" on Pusat rekonsiliasi has something to show. Every figure goes through the same services a
person's work goes through (imports, batch invoices, bills, cash transactions), so the demo's books tie exactly as a
real company's do; nothing writes journal lines directly. Dates follow today, so a demo built any day looks current.
"""
import datetime
import random
import secrets
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from .models import AuditLog

D = Decimal
SEED = 2612                      # the same company every time
DAYS = 75                        # trading history
SHOP_FEE = D("0.12")             # what the marketplace keeps of the goods
MITRA = "Toko Sahabat Sport"
B2B = "CV Berkah Olahraga"
SUPPLIER_SHOES = "PT Sepatu Nusantara"
SUPPLIER_TEES = "CV Konveksi Maju"

PRODUCTS = [  # (parent sku, name, category, colours, sizes, price, cost, stock per size, mitra price)
    ("AERO", "Sepatu Lari Aero", "Sepatu", ["Hitam", "Putih"], ["39", "40", "41", "42", "43"], 459000, 245000, 12,
        365000),
    ("TRAIL", "Sepatu Trail Rimba", "Sepatu", ["Hijau"], ["40", "41", "42", "43"], 629000, 340000, 8, 499000),
    ("KAOS", "Kaos Dry-Fit Basic", "Pakaian", ["Hitam", "Putih", "Navy"], ["S", "M", "L", "XL"], 99000, 42000, 25,
        75000),
]
PLAIN = [  # (sku, name, category, price, cost, stock, mitra price)
    ("KK-01", "Kaos Kaki Sport (3 pasang)", "Aksesoris", 59000, 21000, 150, 45000),
    ("TOPI-01", "Topi Lari Ringan", "Aksesoris", 89000, 33000, 60, 69000),
    ("BTL-01", "Botol Minum 750 ml", "Aksesoris", 75000, 28000, 80, 57000),
]
BUYERS = ["Budi Santoso", "Sari Wulandari", "Rudi Hartono", "Dewi Lestari", "Agus Pratama", "Rina Marlina",
    "Joko Susilo", "Fitri Handayani", "Andi Wijaya", "Maya Putri", "Hendra Gunawan", "Lina Kartika", "Yoga Saputra",
    "Nina Amelia", "Doni Kurniawan", "Tika Rahayu"]
CITIES = ["Jakarta Selatan, DKI Jakarta", "Bandung, Jawa Barat", "Surabaya, Jawa Timur", "Medan, Sumatera Utara",
    "Semarang, Jawa Tengah", "Denpasar, Bali", "Makassar, Sulawesi Selatan", "Yogyakarta, DI Yogyakarta"]


class DemoError(Exception):
    pass


def _date(day):
    return day.strftime("%d/%m/%Y")


def _slug():
    from .models import Store
    while True:
        slug = f"demo-{secrets.token_hex(3)}"
        if not Store.objects.filter(slug=slug).exists():
            return slug


def _skus():
    """``[(sku, price, mitra price)]`` of everything sold."""
    items = []
    for parent, _name, _cat, colours, sizes, price, _cost, _stock, mitra in PRODUCTS:
        for colour in colours:
            for size in sizes:
                items.append((f"{parent}-{colour[:3].upper()}-{size}", price, mitra))
    items += [(sku, price, mitra) for sku, _n, _c, price, _cost, _s, mitra in PLAIN]
    return items


def _product_rows():
    rows = []
    for parent, name, category, colours, sizes, price, cost, stock, _mitra in PRODUCTS:
        for colour in colours:
            for size in sizes:
                rows.append({"name": name, "parent_sku": parent, "sku": f"{parent}-{colour[:3].upper()}-{size}",
                    "color": colour, "size": size, "price": str(price), "cost_price": str(cost),
                    "stock": str(stock), "category": category, "weight_grams": "800" if parent != "KAOS" else "200"})
    for sku, name, category, price, cost, stock, _mitra in PLAIN:
        rows.append({"name": name, "sku": sku, "price": str(price), "cost_price": str(cost), "stock": str(stock),
            "category": category, "weight_grams": "150"})
    return rows


def _set_mitra_prices(store):
    from apps.catalog.models import Product, ProductVariant
    for parent, *_rest, mitra in PRODUCTS:
        Product.objects.filter(store=store, sku=parent).update(ab_shop_price=mitra)
        ProductVariant.objects.filter(product__store=store, product__sku=parent).update(ab_shop_price=mitra)
    for sku, *_rest, mitra in PLAIN:
        Product.objects.filter(store=store, sku=sku).update(ab_shop_price=mitra)


def _sales(start, today, rng):
    """Paste rows (15 columns) for the sales sheet: ``(paid in BCA, on credit or through the marketplace)``."""
    items = _skus()
    paid, other = [], []
    day, n = start, 0
    while day < today:
        for _ in range(rng.choice((0, 1, 1, 2, 2, 3))):
            n += 1
            channel = rng.choices(["Shopee", "TikTok Shop", "WhatsApp", MITRA, B2B], weights=[38, 24, 18, 12, 8])[0]
            lines = rng.sample(items, rng.choice((1, 1, 1, 2)))
            buyer, phone = rng.choice(BUYERS), f"0812{rng.randrange(10**7, 10**8)}"
            city = rng.choice(CITIES)
            prefix = {"Shopee": "SHP", "TikTok Shop": "TTS", "WhatsApp": "WA", MITRA: "MTR", B2B: "B2B"}[channel]
            ref = f"{prefix}-{day:%y%m%d}-{n:03d}"
            for sku, price, _mitra in lines:
                qty = rng.choice((1, 1, 1, 2)) if channel not in (MITRA, B2B) else rng.choice((3, 4, 6))
                name = {MITRA: MITRA, B2B: B2B}.get(channel, buyer)
                due = _date(day + datetime.timedelta(days=30)) if channel in (MITRA, B2B) else ""
                unit = "" if channel == MITRA else str(price if channel != B2B else int(price * D("0.85")))
                total = qty * (int(unit) if unit else 0)
                net = str(int(total * (1 - SHOP_FEE))) if channel in ("Shopee", "TikTok Shop") else ""
                ongkir = str(rng.choice((8000, 10000, 12000))) if channel in ("Shopee", "TikTok Shop") else ""
                row = ";".join([ref, name, _date(day), due, sku, str(qty), unit, "", phone, city, channel, "", ongkir,
                    "Penjualan", net])
                (paid if channel == "WhatsApp" else other).append(row)
        day += datetime.timedelta(days=1)
    return paid, other


def _statement(bank, start, today, extras):
    """The bank's own statement of what the books show moving through the account, plus ``extras``
    ``[(date, amount, description)]``, with a running balance like an internet-banking export."""
    from apps.accounting.models import JournalLine
    moves = [(line.entry.date, line.debit - line.credit, line.entry.memo or "Transaksi")
        for line in JournalLine.objects.filter(account=bank.account, entry__date__gte=start)
            .select_related("entry").order_by("entry__date", "id")
        if line.entry.source_type != "opening"]
    moves += extras
    moves.sort(key=lambda move: move[0])
    balance = sum((line.debit - line.credit for line in JournalLine.objects.filter(account=bank.account,
        entry__date__lt=start)), D(0))
    rows = []
    for date, amount, description in moves:
        balance += amount
        rows.append({"date": date, "amount": amount, "description": description[:200].upper(), "reference": "",
            "balance": balance})
    return rows


@transaction.atomic
def build(*, name="Demo Sport", actor=None, reseller=None, today=None):
    """Install and fill one demo company. Returns the store."""
    from apps.accounting import bank as banking
    from apps.accounting import bill_import, opening
    from apps.accounting.inventory import opening_stock
    from apps.accounting.models import Bill, CashTransaction
    from apps.accounting.payables import pay_bill
    from apps.billing.models import Plan
    from apps.channels.models import AnalysisDigest
    from apps.orders.setup_views import import_products, parse_import_rows
    from apps.settlements.models import ConsignmentPartner
    from apps.shops.models import Customer
    from apps.tax import invoice_batch, marketplace_costs

    from .provisioning import install

    today = today or timezone.localdate()
    rng = random.Random(SEED)
    start = today - datetime.timedelta(days=DAYS)
    slug = _slug()
    plan = Plan.objects.filter(code="pro").first()
    done = install(store_name=name, slug=slug, owner_name="Pemilik Demo", owner_email=f"{slug}@demo.patuhdata.invalid",
        legal_name=f"{name} (contoh)", address="Jl. Contoh No. 1, Jakarta Selatan", plan=plan, installed_by=actor)
    store, owner = done["store"], done["owner"]
    store.is_demo, store.reseller = True, reseller
    store.invoice_backdate_days = None
    store.save(update_fields=["is_demo", "reseller", "invoice_backdate_days"])
    AnalysisDigest.objects.filter(store=store).update(enabled=False)   # never email a demo's made-up owner

    import_products(store, parse_import_rows(_product_rows()), actor=owner)
    _set_mitra_prices(store)
    ConsignmentPartner.objects.create(store=store, name=MITRA, contact_name="Pak Hadi", contact_phone="081311112222",
        payment_term_days=30)
    Customer.objects.get_or_create(store=store, name=B2B, defaults={"phone": "0215550123", "payment_terms_days": 30})

    bca = banking.add_bank_account(store, name="Bank BCA", bank_name="BCA", account_number="5270001234")
    cash = banking.bank_accounts(store)[0]
    stock = opening_stock(store)
    opening.post_opening(store, date=start - datetime.timedelta(days=1), banks={bca: D(85000000), cash: D(3000000)},
        stock=(stock["shelf_value"], stock["mitra_value"]), actor=owner)

    paid_rows, other_rows = _sales(start, today, rng)
    for rows, account in ((paid_rows, bca), (other_rows, None)):
        plans = invoice_batch.parse_paste(store, "\n".join(rows))
        bad = [(p.key, p.errors) for p in plans if p.errors]
        if bad:
            raise DemoError(f"Penjualan demo ditolak: {bad[:3]}")
        invoice_batch.create_all(store, plans, actor=owner, paid_account=account, credit_check=False,
            show_in_orders=False)

    restock = start + datetime.timedelta(days=20)
    for number, supplier, day, sku, qty, cost in (
            ("PB-0101", SUPPLIER_TEES, restock, "KK-01", 100, 21000),
            ("PB-0102", SUPPLIER_TEES, restock, "TOPI-01", 40, 33000),
            ("PB-0215", SUPPLIER_TEES, today - datetime.timedelta(days=12), "BTL-01", 60, 28000)):
        plans = bill_import.plan(store, f"{number};{supplier};{_date(day)};{_date(day + datetime.timedelta(days=30))};"
            f"{sku};{qty};{cost}")
        if any(p.errors for p in plans):
            raise DemoError(f"Tagihan demo ditolak: {[p.errors for p in plans]}")
        bill_import.create_all(store, plans, actor=owner, receive=True)
    for bill in Bill.objects.filter(store=store, number__in=("PB-0101", "PB-0102")):
        pay_bill(bill, amount=bill.amount_due, paid_on=restock + datetime.timedelta(days=14), bank_account=bca,
            actor=owner)

    month = start.replace(day=1)
    while month <= today:
        for day_no, code, text, amount in ((1, "6300", "Sewa toko", 4500000), (25, "6200", "Gaji karyawan", 9000000),
                (10, "6410", "Iklan Shopee", 750000)):
            day = month.replace(day=day_no)
            if start <= day < today:
                banking.record_cash_transaction(store, kind=CashTransaction.SPEND, bank_account=bca, date=day,
                    lines=[(code, f"{text} {day:%m/%Y}", D(amount))], description=text, actor=owner)
        month = (month + datetime.timedelta(days=32)).replace(day=1)

    # The marketplaces have released most of what is owed; the last weeks are still with them.
    for row in marketplace_costs.owed_by_marketplace(store):
        amount = (row["owed"] * D("0.7")).quantize(D(1), rounding=ROUND_HALF_UP)
        if amount > 0:
            marketplace_costs.receive(store, marketplace=row["code"], amount=amount,
                date=today - datetime.timedelta(days=3), bank_account=bca, actor=owner)

    extras = []
    month = start.replace(day=1)
    while month <= today:
        last = (month + datetime.timedelta(days=32)).replace(day=1) - datetime.timedelta(days=1)
        if start <= last < today:
            extras.append((last, D(-15000), "Biaya administrasi bulanan"))
        month = last + datetime.timedelta(days=1)
    from apps.tax.models import Invoice
    open_b2b = Invoice.objects.filter(store=store, buyer_name=B2B).exclude(status__in=(Invoice.STATUS_PAID,
        Invoice.STATUS_VOID)).order_by("issued_on").first()
    if open_b2b is not None:
        extras.append((today - datetime.timedelta(days=1), open_b2b.amount_due,
            f"TRF {B2B} PEMBAYARAN {open_b2b.number}"))
    banking.import_statement(bca, _statement(bca, start, today, extras))
    from apps.tax.posting import mark_overdue
    mark_overdue(store, today=today)

    AuditLog.objects.create(store=store, actor=actor, action="store.demo_built", object_type="Store",
        object_id=str(store.id), details={"days": DAYS})
    return store
