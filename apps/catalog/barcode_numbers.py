"""Buat barcode otomatis (2026-12-12, user: "continue the implementation"): an EAN-13 for every ticked SKU that has
no barcode yet, so a shop without supplier barcodes can scan its own goods (Label barcode, the invoice form, Beli
tunai and the cashier all look a barcode up). Numbers come from GS1's restricted-circulation range (prefix 20-29,
for use inside one company), here ``20`` + a 10-digit counter + the check digit, the next after the highest such
number the company already uses; never one another product, size or unit already carries. A barcode already set
is never replaced."""
import re

PREFIX = "20"
OURS = re.compile(r"^20\d{11}$")


def check_digit(first12):
    """EAN-13 check digit: weights 1, 3 alternating from the left."""
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(first12))
    return str((10 - total % 10) % 10)


def is_valid_ean13(code):
    return bool(re.fullmatch(r"\d{13}", code or "")) and check_digit(code[:12]) == code[12]


def taken(store):
    from .models import Product, ProductUnit, ProductVariant
    codes = set(Product.objects.filter(store=store).exclude(barcode="").values_list("barcode", flat=True))
    codes |= set(ProductVariant.objects.filter(product__store=store).exclude(barcode="").values_list(
        "barcode", flat=True))
    codes |= set(ProductUnit.objects.filter(product__store=store).exclude(barcode="").values_list(
        "barcode", flat=True))
    return codes


def numbers(store):
    """An endless supply of fresh codes for ``store``."""
    used = taken(store)
    counter = max((int(code[2:12]) for code in used if OURS.match(code)), default=0)
    while True:
        counter += 1
        body = f"{PREFIX}{counter:010d}"
        code = body + check_digit(body)
        if code not in used:
            used.add(code)
            yield code


def assign(store, products):
    """Fill the empty barcodes of the ticked products: a product without sizes, or each active size. Returns how
    many SKUs got one."""
    supply, filled = numbers(store), 0
    for product in products.prefetch_related("variants"):
        sizes = [v for v in product.variants.all() if v.is_active]
        if sizes:
            for variant in sizes:
                if not variant.barcode:
                    variant.barcode = next(supply)
                    variant.save(update_fields=["barcode"])
                    filled += 1
        elif not product.barcode:
            product.barcode = next(supply)
            product.save(update_fields=["barcode"])
            filled += 1
    return filled
