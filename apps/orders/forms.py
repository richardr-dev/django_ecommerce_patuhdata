import re
from decimal import Decimal

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm
from django.db import models

from apps.billing.plans import outlet_limit_error, product_limit_error
from apps.catalog.models import (
    Category,
    FlashSaleProduct,
    InventoryLevel,
    Product,
    ProductImage,
    ProductReview,
    ProductVariant,
    Warehouse,
    WholesalePrice,
)
from apps.catalog.reviews import MAX_REVIEW_PHOTOS, is_image
from apps.shops.forms import clean_instagram_handle
from apps.shops.models import MarketingCampaign, Store, StorefrontSlide, StorePage
from apps.shops.tenancy import custom_domain_allowed

from .models import Coupon, CustomerAddress, ShippingMethod
from .wholesale import MAX_TIERS

DOMAIN_PATTERN = re.compile(r"(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


IMAGE_CONTENT_TYPES = {"image/png", "image/jpeg", "image/webp"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024


class MultipleImageInput(forms.FileInput):
    allow_multiple_selected = True


class MultipleImageField(forms.FileField):
    """Several photos from one file picker, each checked like a single upload."""

    def __init__(self, *, max_files=10, **kwargs):
        self.max_files = max_files
        kwargs.setdefault("required", False)
        kwargs.setdefault("widget", MultipleImageInput(attrs={
            "accept": "image/png,image/jpeg,image/webp"}))
        super().__init__(**kwargs)

    def clean(self, data, initial=None):
        files = [upload for upload in (data if isinstance(data, list | tuple) else [data]) if upload]
        if len(files) > self.max_files:
            raise forms.ValidationError(f"Maksimal {self.max_files} foto sekaligus.")
        for upload in files:
            if getattr(upload, "content_type", "") not in IMAGE_CONTENT_TYPES:
                raise forms.ValidationError(f"{upload.name}: format harus PNG, JPG, atau WebP.")
            if upload.size > MAX_IMAGE_BYTES:
                raise forms.ValidationError(f"{upload.name}: ukuran maksimal 5 MB.")
        return files


class StyledModelForm(forms.ModelForm):
    def __init__(self, *args, store=None, **kwargs):
        self.store = store
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "control")

    def validate_unique(self):
        """Also check the model's per-company unique rules (store + code, store + sku...). Django skips a constraint
        whose fields include one the form leaves out, and ``store`` is never a form field, so without this a repeated
        code reached the database and ended in an error page instead of a message under the field."""
        super().validate_unique()
        if not hasattr(self.instance, "store_id"):
            return
        store = self.store or (self.instance.store if self.instance.store_id else None)
        if store is None:
            return
        from django.db.models import UniqueConstraint
        for constraint in self._meta.model._meta.constraints:
            if not isinstance(constraint, UniqueConstraint) or constraint.condition is not None:
                continue
            fields = list(constraint.fields)
            if len(fields) != 2 or "store" not in fields:
                continue
            name = next(field for field in fields if field != "store")
            if name not in self.fields or name in self.errors or name not in self.cleaned_data:
                continue
            value = self.cleaned_data.get(name)
            if value in (None, ""):
                continue
            taken = self._meta.model._default_manager.filter(store=store, **{name: value})
            if self.instance.pk:
                taken = taken.exclude(pk=self.instance.pk)
            if taken.exists():
                self.add_error(name, f"“{value}” sudah dipakai di perusahaan ini. Pakai {self.fields[name].label or name} lain.")


class ProductSkuField(forms.CharField):
    """Pick a product by typing its SKU. A <select> listing every product becomes unusable,
    and multi-megabyte, once a store carries thousands of SKUs."""

    def __init__(self, **kwargs):
        kwargs.setdefault("label", "SKU produk")
        kwargs.setdefault("help_text", "Ketik SKU produk induk, misalnya SKU-001.")
        super().__init__(max_length=80, **kwargs)
        self.store = None

    def prepare_value(self, value):
        if isinstance(value, Product):
            return value.sku
        if isinstance(value, int):
            return Product.objects.filter(id=value).values_list("sku", flat=True).first() or ""
        return value

    def clean(self, value):
        products = Product.objects.filter(store=self.store)
        if isinstance(value, Product):
            value = value.id
        if isinstance(value, int):
            # Disabled fields are cleaned from their initial value, which is the product id.
            product = products.filter(id=value).first()
        else:
            sku = super().clean(value).strip()
            product = products.filter(sku=sku).first() if sku else None
        if product is None:
            raise forms.ValidationError("Produk dengan SKU ini tidak ditemukan di perusahaan ini.")
        return product


class ProductSkuFormMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product"].store = self.store


def typed_amount(text):
    """An amount as people type it: "55.000", "Rp 89.000", "89.000,50", "89000.00" (a saved value shown again),
    "1,250,000". Returns plain digits with a dot decimal, or the text unchanged when it is not an amount."""
    raw = re.sub(r"(?i)^\s*rp\.?\s*", "", str(text or "")).replace(" ", "").replace("\u00a0", "")
    if not re.fullmatch(r"[0-9.,]+", raw or "x"):
        return text
    if "," in raw and "." in raw:   # the later sign is the decimal one
        decimal, thousands = (",", ".") if raw.rfind(",") > raw.rfind(".") else (".", ",")
        raw = raw.replace(thousands, "").replace(decimal, ".")
    elif raw.count(".") > 1 or re.search(r"\.\d{3}$", raw):   # 1.250.000 or 55.000: thousands
        raw = raw.replace(".", "")
    elif raw.count(",") > 1 or re.search(r",\d{3}$", raw):   # 1,250,000 or 55,000: thousands
        raw = raw.replace(",", "")
    else:
        raw = raw.replace(",", ".")   # 89000,5 or 89000.00
    return raw


def normalise_amounts(form, names):
    """Read the money boxes of a bound form with ``typed_amount`` (the page's formatter normally posts plain digits,
    but a pasted or unformatted "55.000" was refused as "lebih dari 2 angka desimal")."""
    if not form.is_bound:
        return
    keys = [form.add_prefix(name) for name in names if name in form.fields]
    if not any(form.data.get(key) for key in keys):
        return
    data = form.data.copy()
    for key in keys:
        if data.get(key):
            data[key] = typed_amount(data[key])
    form.data = data


def parse_attributes(text):
    """"Garansi: 1 tahun" lines → {"Garansi": "1 tahun"}; None when a line has no name or no colon."""
    found = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        name, sep, value = line.partition(":")
        if not sep or not name.strip():
            return None
        found[name.strip()[:60]] = value.strip()[:200]
    return found


class ProductForm(StyledModelForm):
    warehouse = forms.ModelChoiceField(queryset=Warehouse.objects.none(), required=False,
        label="Gudang awal", help_text="Lokasi stok awal produk ini.")
    initial_stock = forms.IntegerField(min_value=0, initial=0, required=False,
        label="Stok awal", help_text="Dapat diubah kemudian melalui menu Kelola stok.")
    photos = MultipleImageField(label="Tambah foto produk",
        help_text="Pilih beberapa foto sekaligus (maksimal 10, masing-masing 5 MB). Foto pertama "
            "menjadi foto utama bila produk belum punya foto.")

    class Meta:
        model = Product
        # merged_into is set only by "Gabung jadi varian" (catalog/variant_merge.py), never typed.
        # Colour and size belong to each varian now (Varian & ukuran); the product-level fields stay in the data
        # (Impor produk still fills them) but are not on the page, so saving the page never wipes them.
        # SEO and the slug are not on the product page (2026-11-30, 2026-12-06): the saved text stays, a new product's
        # slug is made from its name in ``clean`` (the storefront address only; nobody types it).
        exclude = ("store", "created_at", "merged_into", "color", "size", "seo_description", "slug")
        widgets = {"description": forms.Textarea(attrs={"rows": 4}), "seo_description": forms.Textarea(attrs={"rows": 3})}

    # Product fields the product page has no input for. A ModelForm treats a field missing from the
    # post as empty, so keeping them would wipe their saved value (or, for a required number, refuse
    # every save without showing why). They are left out and keep what is stored.
    NOT_ON_PAGE = ("ab_shop_price", "image_url", "photo", "seo_title", "is_preorder", "preorder_daily_quota",
        "base_unit", "tracks_lots", "attributes")
    DIMENSIONS = ("weight_grams", "length_cm", "width_cm", "height_cm")
    # Shown in the "Detail marketplace" card, in this order.
    MP_FIELDS = ("condition", "model_number", "min_order", "max_order", "country_of_origin", "warranty_type",
        "warranty_months", "shelf_life_days", "bpom_number", "halal_number", "sni_number", "dangerous_goods",
        "showcase", "insurance_required", "shopee_category", "tokopedia_category", "video_url", "size_chart_url")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.store and not self.instance.store_id:
            self.instance.store = self.store
        for name in self.NOT_ON_PAGE:
            self.fields.pop(name, None)
        for name in self.DIMENSIONS:
            # Left empty means 0 (not measured), never a refused save.
            self.fields[name].required = False
        self.fields["length_cm"].label = "Panjang (cm)"
        self.fields["width_cm"].label = "Lebar (cm)"
        self.fields["height_cm"].label = "Tinggi (cm)"
        self.fields["weight_grams"].label = "Berat (gram)"
        for name, label in (("name", "Nama produk"), ("description", "Deskripsi"), ("price", "Harga jual"),
                ("compare_at_price", "Harga coret"), ("cost_price", "Harga pokok"), ("sku", "SKU"),
                ("category", "Kategori"), ("is_active", "Aktif"), ("is_featured", "Produk unggulan"),
                ("seo_description", "Deskripsi SEO")):
            if name in self.fields:
                self.fields[name].label = label
        # Money typed as 1.250.000 (merchant-ui.js posts the plain digits; the server reads it too).
        normalise_amounts(self, ("price", "compare_at_price", "cost_price"))
        for name in ("price", "compare_at_price", "cost_price"):
            if name in self.fields:
                # A text box: a number box cannot hold "1.250.000" while typing (the browser empties it).
                self.fields[name].widget.input_type = "text"
                self.fields[name].widget.attrs.update({"data-rupiah": "", "inputmode": "numeric"})
        if "is_featured" in self.fields:
            self.fields["is_featured"].help_text = "Tampil di bagian produk unggulan toko online."
        placeholders = {"brand": "mis. Nike", "barcode": "EAN / UPC", "material": "mis. Kulit sintetis",
            "name": "mis. Kaos Polos Hitam", "sku": "mis. KAOS-HTM"}
        for name, text in placeholders.items():
            self.fields[name].widget.attrs.setdefault("placeholder", text)
        self.fields["min_order"].required = False
        self.fields["sku"].help_text = ("Kode barang Anda sendiri, sama dengan SKU di Shopee / TikTok Shop supaya pesanan "
            "cocok otomatis. Produk dengan varian tidak memakai SKU ini: setiap varian punya SKU sendiri.")
        self.has_variants = bool(self.instance.pk and self.instance.variants.filter(is_active=True).exists())
        # Needed only while the product has no variants; with variants each row has its own SKU and this one is
        # hidden (the view keeps or makes an internal code, ``views._parent_code``).
        self.fields["sku"].required = False
        # Same for the price: with variants each row has its own price and the product's is their lowest (views).
        self.fields["price"].required = False
        self.fields["condition"].required = False
        self.fields["warranty_type"].required = False
        self.fields["dangerous_goods"].required = False
        self.fields["attributes_text"] = forms.CharField(required=False, label="Atribut lain",
            widget=forms.Textarea(attrs={"rows": 3, "placeholder": "Satu per baris, mis.\nGaransi: 1 tahun\nNegara asal: Indonesia"}),
            help_text="Satu atribut per baris dengan format Nama: Nilai.",
            initial="\n".join(f"{key}: {value}" for key, value in (self.instance.attributes or {}).items()))
        self.fields["category"].queryset = Category.objects.filter(store=self.store).select_related("parent__parent")
        self.fields["category"].label_from_instance = lambda c: c.path
        self.fields["category"].empty_label = "Tanpa kategori"
        # a warehouse before a shop outlet: opening stock usually lands in the main warehouse
        warehouses = Warehouse.objects.filter(store=self.store, is_active=True).order_by("is_outlet", "priority", "id")
        self.fields["warehouse"].queryset = warehouses
        self.fields["warehouse"].empty_label = None   # empty meant the first warehouse anyway: show it chosen
        if len(warehouses) < 2:   # one location: nothing to choose
            self.fields["warehouse"].widget = forms.HiddenInput()
        self.stock_level = None
        if self.instance.pk:
            self.fields.pop("warehouse")
            self.fields.pop("initial_stock")
            self._add_stock_field()
        self.fields["preorder_days"].required = False
        self._add_wholesale_fields()

    def _add_wholesale_fields(self):
        """Harga grosir rows, shown in their own card (see merchant/product_wholesale.html)."""
        saved = list(self.instance.wholesale_prices.all()) if self.instance.pk else []
        for index in range(1, MAX_TIERS + 1):
            tier = saved[index - 1] if index <= len(saved) else None
            quantity = forms.IntegerField(min_value=2, required=False, label="Mulai beli",
                initial=tier.min_quantity if tier else None)
            price = forms.DecimalField(min_value=Decimal(1), max_digits=14, decimal_places=2,
                required=False, label="Harga per unit", initial=f"{tier.price:.0f}" if tier else None,
                widget=forms.TextInput(attrs={"data-rupiah": "", "inputmode": "numeric"}))
            quantity.wholesale = price.wholesale = True
            quantity.widget.attrs.update({"class": "control", "placeholder": "mis. 10"})
            price.widget.attrs.update({"class": "control", "placeholder": "mis. 45.000"})
            self.fields[f"wholesale_min_{index}"] = quantity
            self.fields[f"wholesale_price_{index}"] = price

    @property
    def wholesale_rows(self):
        return [(self[f"wholesale_min_{index}"], self[f"wholesale_price_{index}"])
            for index in range(1, MAX_TIERS + 1)]

    @property
    def wholesale_open(self):
        """The card is folded until it holds something (or an error)."""
        return any(box.value() or box.errors for row in self.wholesale_rows for box in row)

    def _clean_wholesale(self, cleaned):
        if self.is_bound and not any(str(key).startswith("wholesale_min_") for key in self.data):
            return   # the page no longer shows Harga grosir: leave saved tiers as they are
        tiers = []
        for index in range(1, MAX_TIERS + 1):
            quantity = cleaned.get(f"wholesale_min_{index}")
            price = cleaned.get(f"wholesale_price_{index}")
            if quantity is None and price is None:
                continue
            if quantity is None or price is None:
                self.add_error(f"wholesale_min_{index}" if quantity is None else
                    f"wholesale_price_{index}", "Isi jumlah minimal dan harganya.")
                continue
            tiers.append((quantity, price, index))
        tiers.sort()
        regular = cleaned.get("price")
        previous_price = regular
        seen = set()
        for quantity, price, index in tiers:
            if quantity in seen:
                self.add_error(f"wholesale_min_{index}", f"Jumlah {quantity} dipakai dua kali.")
            elif previous_price is not None and price >= previous_price:
                self.add_error(f"wholesale_price_{index}", "Harga grosir harus lebih murah dari "
                    "harga normal dan dari tingkat dengan jumlah lebih sedikit.")
            seen.add(quantity)
            previous_price = price
        self.wholesale_tiers = [(quantity, price) for quantity, price, _ in tiers]

    def save_wholesale(self, product):
        if not hasattr(self, "wholesale_tiers"):
            return
        current = {(tier.min_quantity, tier.price) for tier in product.wholesale_prices.all()}
        if current == set(self.wholesale_tiers):
            return
        product.wholesale_prices.all().delete()
        WholesalePrice.objects.bulk_create(WholesalePrice(product=product, min_quantity=quantity,
            price=price) for quantity, price in self.wholesale_tiers)

    def _add_stock_field(self):
        """Stock of a simple product in its main warehouse, editable right here. Products with
        variants keep stock per variant, and pre-orders have none (both in Kelola stok)."""
        product = self.instance
        if product.is_preorder or product.variants.filter(is_active=True).exists():
            return
        levels = product.inventory_levels.select_related("warehouse").filter(
            warehouse__is_active=True).order_by("warehouse__priority", "warehouse_id")
        self.stock_level = levels.first()
        warehouse = (self.stock_level.warehouse if self.stock_level else
            Warehouse.objects.filter(store=self.store, is_active=True).order_by("priority", "id").first())
        if warehouse is None:
            return
        self.stock_warehouse = warehouse
        reserved = self.stock_level.reserved if self.stock_level else 0
        others = levels.count() > 1
        self.fields["stock"] = forms.IntegerField(min_value=reserved, required=False,
            label=f"Stok di {warehouse.name}",
            initial=self.stock_level.on_hand if self.stock_level else 0,
            help_text=(f"{reserved} unit sedang dipesan dan tidak bisa dikurangi. " if reserved else "")
                + ("Stok gudang lain diatur di menu Kelola stok." if others else
                "Jumlah fisik barang yang siap dijual."))

    def save_stock(self, product, actor):
        """Apply the stock field, recording the change like Kelola stok does."""
        if "stock" not in self.fields or self.cleaned_data.get("stock") is None:
            return
        from django.db import transaction

        from apps.accounting import stock_adjustments

        new_stock = self.cleaned_data["stock"]
        with transaction.atomic():
            level, created = InventoryLevel.objects.select_for_update().get_or_create(
                warehouse=self.stock_warehouse, product=product)
            if level.on_hand == new_stock or new_stock < level.reserved:
                return
            # The first stock of a product is goods already held; a change later is a correction. Once the
            # books run, either one is a Penyesuaian stok booked to Persediaan (see stock_adjustments).
            try:
                stock_adjustments.set_quantity(product.store, level=level, new_quantity=new_stock,
                    reason="opening" if created or not level.movements.exists() else "correction",
                    notes="Ubah stok di halaman produk", actor=actor)
            except stock_adjustments.AdjustmentError as error:
                raise forms.ValidationError(str(error)) from error

    def clean_sku(self):
        """A SKU is unique in the company across products and sizes. The (store, sku) constraint is not checked by
        the form (store is not a field), so without this a repeat SKU ended in a database error page."""
        sku = " ".join((self.cleaned_data.get("sku") or "").split())
        if not sku or not self.store or (self.instance.pk and sku == self.instance.sku):
            return sku   # unchanged: never refuse saving a product over an older look-alike
        other = Product.objects.filter(store=self.store, sku__iexact=sku).exclude(pk=self.instance.pk).first()
        if other:
            raise forms.ValidationError(f"SKU {sku} sudah dipakai produk “{other.name}”.")
        size = ProductVariant.objects.filter(product__store=self.store, sku__iexact=sku).exclude(
            product_id=self.instance.pk).select_related("product").first()
        if size:
            raise forms.ValidationError(f"SKU {sku} sudah dipakai ukuran/varian “{size.name}” dari produk "
                f"“{size.product.name}”.")
        return sku

    def clean_digital_file(self):
        upload = self.cleaned_data.get("digital_file")
        if upload and hasattr(upload, "size") and upload.size > 50 * 1024 * 1024:
            raise forms.ValidationError("Ukuran file digital maksimal 50 MB.")
        return upload

    def clean_preorder_days(self):
        days = self.cleaned_data.get("preorder_days")
        return 1 if days is None else days

    def _new_slug(self, name):
        """A new product's storefront address from its name, unique in the company (kaos-polos, kaos-polos-2)."""
        from django.utils.text import slugify
        base = slugify(name or "")[:45] or "produk"
        slug, n = base, 2
        while Product.objects.filter(store=self.store, slug=slug).exclude(pk=self.instance.pk).exists():
            slug, n = f"{base}-{n}", n + 1
        return slug

    # Optional groups the page folds away; a group opens by itself when it holds data or an error.
    DETAIL_FIELDS = ("brand", "barcode", "material", "attributes_text")

    def _group_open(self, names, defaults=None):
        defaults = defaults or {}
        for name in names:
            if name not in self.fields:
                continue
            if self[name].errors:
                return True
            value = self[name].value()
            if value in (None, "", False, [], 0, "0", "0.00") or str(value) == str(defaults.get(name, "")):
                continue
            return True
        return False

    def details_open(self):
        return self._group_open(self.DIMENSIONS + self.DETAIL_FIELDS)

    def marketplace_open(self):
        return self._group_open(self.MP_FIELDS + ("preorder_days",), {"min_order": 1, "condition": "new",
            "preorder_days": 1})

    def clean(self):
        cleaned = super().clean()
        if not self.instance.slug:
            self.instance.slug = self._new_slug(cleaned.get("name"))
        for name in self.DIMENSIONS:
            if cleaned.get(name) is None and name not in self.errors:
                cleaned[name] = 0
        # self.instance still holds the saved values here; the form copies onto it afterwards.
        if cleaned.get("is_digital") and not (cleaned.get("digital_file") or cleaned.get("digital_url")):
            self.add_error("digital_file", "Unggah file atau isi link digital untuk produk digital.")
        if cleaned.get("is_digital") and self.instance.pk and not Product.objects.filter(pk=self.instance.pk,
                is_digital=True).exists():
            # A digital product has no stock: units still on a shelf (or a size's) would leave Persediaan orphaned.
            from apps.orders.stock import on_shelf, with_mitra
            held = on_shelf(self.instance) + with_mitra(self.instance) + sum(
                v.stock for v in self.instance.variants.filter(is_active=True))
            if held:
                self.add_error("is_digital", f"Produk ini masih punya stok {held} unit. Keluarkan stoknya dulu "
                    "(Penyesuaian stok) sebelum dijadikan produk digital.")
        self._clean_wholesale(cleaned)
        cleaned["min_order"] = cleaned.get("min_order") or 1
        cleaned["condition"] = cleaned.get("condition") or "new"
        if cleaned.get("max_order") and cleaned["max_order"] < cleaned["min_order"]:
            self.add_error("max_order", "Maksimal pembelian tidak boleh lebih kecil dari minimal pembelian.")
        attributes = parse_attributes(cleaned.get("attributes_text", ""))
        if attributes is None:
            self.add_error("attributes_text", "Tulis satu atribut per baris dengan format Nama: Nilai.")
        else:
            self.instance.attributes = attributes
        if self.store and cleaned.get("is_active") and not (self.instance.pk and self.instance.is_active):
            error = product_limit_error(self.store,
                Product.objects.filter(store=self.store, is_active=True).count() + 1)
            if error:
                raise forms.ValidationError(error)
        return cleaned

    def save_uploads(self, product):
        photos = self.cleaned_data.get("photos") or []
        if photos and not product.photo and not product.image_url:
            product.photo = photos.pop(0)
            product.save(update_fields=["photo"])
        position = (product.images.aggregate(top=models.Max("position"))["top"] or 0) + 1
        for offset, photo in enumerate(photos):
            ProductImage.objects.create(product=product, file=photo, alt_text=product.name[:180],
                position=position + offset)


class FlashSaleProductForm(ProductSkuFormMixin, StyledModelForm):
    product = ProductSkuField()

    class Meta:
        model = FlashSaleProduct
        fields = ("campaign", "product", "sale_price", "stock_limit", "per_customer_limit")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["campaign"].queryset = MarketingCampaign.objects.filter(store=self.store)

    def clean(self):
        cleaned = super().clean()
        product, sale_price = cleaned.get("product"), cleaned.get("sale_price")
        if product and sale_price:
            regular_prices = [product.price, *(variant.effective_price for variant in
                product.variants.filter(is_active=True))]
            if sale_price >= min(regular_prices):
                self.add_error("sale_price",
                    "Harga flash sale harus lebih rendah dari harga normal produk dan semua varian aktif.")
        return cleaned


class ProductImageForm(ProductSkuFormMixin, StyledModelForm):
    product = ProductSkuField()

    class Meta:
        model = ProductImage
        fields = ("product", "file", "url", "alt_text", "position")

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("file") and not cleaned.get("url"):
            raise forms.ValidationError("Unggah file foto atau masukkan URL gambar.")
        return cleaned


class MerchantLoginForm(AuthenticationForm):
    error_messages = {**AuthenticationForm.error_messages,
        "invalid_login": "Email/nomor WhatsApp atau kata sandi salah. Periksa lagi, lalu coba "
            "masuk kembali."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].label = "Email atau nomor WhatsApp"
        self.fields["username"].widget.attrs.update({"autocomplete": "username",
            "placeholder": "nama@email.com atau 0812…", "autocapitalize": "none"})
        self.fields["password"].label = "Kata sandi"


class CustomerLoginForm(AuthenticationForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].label = "Email"
        self.fields["username"].widget.attrs.update({"autocomplete": "email"})


class CustomerRegistrationForm(UserCreationForm):
    email = forms.EmailField(label="Email")
    first_name = forms.CharField(label="Nama lengkap", max_length=150)

    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("email", "first_name", "password1", "password2")

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if get_user_model().objects.filter(username__iexact=email).exists():
            raise forms.ValidationError("Email ini sudah terdaftar.")
        return email

    def save(self, commit=True):
        user = super().save(commit=False)
        user.email = self.cleaned_data["email"]
        user.username = self.cleaned_data["email"]
        if commit:
            user.save()
        return user


class CategoryForm(StyledModelForm):
    """A category and, optionally, the one above it (Sepatu › Sneakers). Its slug is made from the path."""
    class Meta:
        model = Category
        fields = ("name", "parent", "image")   # the slug is made from the path, never typed (2026-12-06)
        labels = {"name": "Nama kategori"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.store and not self.instance.store_id:
            self.instance.store = self.store
        below = set()
        if self.instance.pk:   # a category may not move under itself or one of its own children
            frontier = [self.instance.pk]
            while frontier:
                below.update(frontier)
                frontier = list(Category.objects.filter(parent_id__in=frontier).values_list("pk", flat=True))
        choices = [c for c in Category.objects.filter(store=self.store).select_related("parent__parent")
            if c.pk not in below and len(c.lineage) < Category.MAX_DEPTH]
        self.fields["parent"].queryset = Category.objects.filter(pk__in=[c.pk for c in choices])
        self.fields["parent"].label_from_instance = lambda c: c.path

    def clean(self):
        from django.utils.text import slugify
        cleaned = super().clean()
        if not self.instance.slug and cleaned.get("name"):
            parent = cleaned.get("parent")
            base = slugify(f"{parent.path if parent else ''} {cleaned['name']}".replace("›", " "))[:45] or "kategori"
            slug, n = base, 2
            while Category.objects.filter(store=self.store, slug=slug).exclude(pk=self.instance.pk).exists():
                slug, n = f"{base}-{n}", n + 1
            self.instance.slug = slug
        return cleaned


class WarehouseForm(StyledModelForm):
    """Gudang & outlet. Its place is picked from the courier provider's area list and a map pin
    (templates/merchant/warehouse_location.html), which fill the hidden location fields."""

    class Meta:
        model = Warehouse
        fields = ("name", "code", "area_id", "area_name", "postal_code", "latitude", "longitude",
            "address", "phone", "priority", "is_active", "is_outlet", "opening_hours",
            "pickup_enabled")
        labels = {"name": "Nama gudang / outlet", "code": "Kode", "address": "Alamat lengkap",
            "phone": "Telepon (dihubungi kurir)", "priority": "Prioritas stok",
            "is_active": "Aktif"}
        help_texts = {"address": "Jalan, nomor, gedung/unit, patokan. Kurir menjemput ke sini.",
            "priority": "Angka kecil dipakai lebih dulu untuk stok dan ongkir.",
            "code": "Singkatan unik, mis. JKT atau BDG."}
        widgets = {"area_id": forms.HiddenInput, "area_name": forms.HiddenInput,
            "latitude": forms.HiddenInput, "longitude": forms.HiddenInput,
            "address": forms.Textarea(attrs={"rows": 3})}

    def clean(self):
        cleaned = super().clean()
        was_counted = bool(self.instance.pk and self.instance.is_outlet and self.instance.is_active)
        if self.store and cleaned.get("is_outlet") and cleaned.get("is_active") and not was_counted:
            active = Warehouse.objects.filter(store=self.store, is_outlet=True, is_active=True)
            error = outlet_limit_error(self.store, active.exclude(pk=self.instance.pk).count() + 1)
            if error:
                raise forms.ValidationError(error)
        if cleaned.get("pickup_enabled") and not cleaned.get("is_outlet"):
            self.add_error("pickup_enabled", "Ambil di tempat hanya untuk outlet.")
        return cleaned


class InventoryForm(ProductSkuFormMixin, StyledModelForm):
    product = ProductSkuField()

    class Meta: model = InventoryLevel; fields = ("warehouse", "product", "on_hand", "safety_stock")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["warehouse"].queryset = Warehouse.objects.filter(store=self.store)
        self.fields["on_hand"].help_text = "Jumlah fisik di gudang. Stok yang sedang dipesan tetap terlindungi."
        self.fields["safety_stock"].help_text = "Jumlah minimum yang tidak ditawarkan ke pelanggan."
        if self.instance.pk:
            self.fields["warehouse"].disabled = True
            self.fields["product"].disabled = True


class ProductVariantRowForm(StyledModelForm):
    """One variant row inside the product page: Nama varian + its own SKU, barcode, price, cost and stock (the retail
    standard: one SKU per item sold). "Hitam / 41" puts the row under varian Hitam, size 41 (photo, Kelola stok)."""

    class Meta:
        model = ProductVariant
        fields = ("name", "sku", "attributes", "price", "cost_price", "stock", "barcode",
            "weight_grams", "is_active")
        labels = {"name": "Nama varian", "sku": "SKU", "price": "Harga jual", "cost_price": "Harga pokok",
            "stock": "Stok", "barcode": "Barcode", "weight_grams": "Berat (gram)",
            "is_active": "Aktif"}
        widgets = {"attributes": forms.HiddenInput}

    # The row's varian (colour/model) and size; the other attributes are the columns the person adds.
    variant_name = forms.CharField(required=False, max_length=80, label="Warna")
    size = forms.CharField(required=False, max_length=20, label="Ukuran")
    RESERVED = ("Varian", "Ukuran")

    def __init__(self, *args, groups=None, **kwargs):
        super().__init__(*args, **kwargs)
        attrs = (self.instance.attributes or {}) if self.instance.pk else {}
        if self.instance.pk:
            self.fields["variant_name"].initial = (self.instance.group.name if self.instance.group_id
                else attrs.get("Varian", ""))
            self.fields["size"].initial = attrs.get("Ukuran", "")
            if not self.fields["variant_name"].initial and not self.fields["size"].initial and "/" in self.instance.name:
                # An older row named "Hitam / 41" without its parts saved: show them in the Warna / Ukuran columns.
                parts = [part.strip() for part in self.instance.name.split("/") if part.strip()]
                self.fields["variant_name"].initial, self.fields["size"].initial = parts[0], " / ".join(parts[1:])
            # Varian and Ukuran have their own columns; the hidden JSON carries only the person's own attributes.
            self.initial["attributes"] = {k: v for k, v in attrs.items() if k not in self.RESERVED}
        self.fields["variant_name"].widget.attrs.update(placeholder="mis. Hitam", autocomplete="off")
        self.fields["size"].widget.attrs.update(placeholder="mis. L / 41", autocomplete="off")
        self.fields["name"].required = False
        self.fields["name"].widget.attrs.update(placeholder="mis. Hitam / 41", maxlength=160)
        self.fields["sku"].widget.attrs.update(placeholder="SKU varian", autocomplete="off")
        self.fields["sku"].error_messages["required"] = "Isi SKU varian (sama dengan SKU variasi di marketplace)."
        self.fields["barcode"].widget.attrs["placeholder"] = "opsional"
        self.fields["attributes"].required = False
        # Every variant has its own selling price (the product's price is only the lowest of them).
        self.fields["price"].required = True
        self.fields["price"].error_messages["required"] = "Isi harga jual varian."
        self.fields["price"].widget.attrs["placeholder"] = "wajib"
        self.fields["cost_price"].widget.attrs["placeholder"] = "opsional"
        if self.instance.pk and self.instance.price is None and self.instance.product_id:
            self.initial["price"] = self.instance.product.price   # it followed the product's price until now
        if self.instance.pk and self.instance.cost_price is None and self.instance.product_id:
            self.initial["cost_price"] = self.instance.product.cost_price
        normalise_amounts(self, ("price", "cost_price"))
        for name in ("price", "cost_price"):
            self.fields[name].widget.input_type = "text"   # rows are cloned after load: never a number box
            self.fields[name].widget.attrs.update({"data-rupiah": "", "inputmode": "numeric"})
        self.fields["weight_grams"].widget.attrs["placeholder"] = "Berat produk"
        self.fields["is_active"].initial = True
        reserved = self.instance.reserved if self.instance.pk else 0
        self.fields["stock"].min_value = reserved
        self.fields["stock"].widget.attrs["min"] = reserved
        if reserved:
            self.fields["stock"].help_text = f"{reserved} dipesan"

    def clean_attributes(self):
        value = self.cleaned_data.get("attributes")
        if value in (None, ""):
            return {}
        if not isinstance(value, dict):
            raise forms.ValidationError("Atribut varian tidak valid.")
        return {str(key)[:40]: str(item)[:80] for key, item in value.items()}

    def clean_sku(self):
        return (self.cleaned_data.get("sku") or "").strip()

    def clean(self):
        cleaned = super().clean()
        posted = cleaned.get("attributes") or {}
        typed = " ".join((cleaned.get("name") or "").split())
        if typed and not cleaned.get("variant_name") and not cleaned.get("size"):
            # The page has one "Nama varian" box: "Hitam / 41" is varian Hitam, size 41; "Merah" is varian Merah.
            parts = [part.strip() for part in typed.split("/") if part.strip()]
            cleaned["variant_name"] = parts[0] if parts else ""
            cleaned["size"] = " / ".join(parts[1:])
            posted = {k: v for k, v in posted.items() if k not in self.RESERVED}
        # A post without the columns (an older page or a script) may still carry them inside the attributes.
        varian = " ".join((cleaned.get("variant_name") or posted.get("Varian") or "").split())
        size = " ".join((cleaned.get("size") or posted.get("Ukuran") or "").split()).upper()
        cleaned["variant_name"], cleaned["size"] = varian, size
        custom = {k: v for k, v in (cleaned.get("attributes") or {}).items()
            if k not in self.RESERVED and str(v).strip()}
        cleaned["attributes"] = {**({"Varian": varian} if varian else {}), **custom,
            **({"Ukuran": size} if size else {})}
        # The name follows the columns: "Hitam / 41" (+ attribute values, e.g. "Hitam / 41 / Katun").
        made = " / ".join(part for part in (varian, size, *[str(v).strip() for v in custom.values()]) if part)
        cleaned["name"] = made[:160] or typed
        if not cleaned.get("name") and not self.cleaned_data.get("DELETE"):
            self.add_error("variant_name", "Isi warna atau ukuran varian ini.")
        if not cleaned.get("is_active") and (cleaned.get("stock") or 0) > 0 and not cleaned.get("DELETE"):
            # A switched-off size disappears from every list while its units would still be on the shelf.
            self.add_error("is_active", f"Varian ini masih punya stok {cleaned['stock']}. Ubah stoknya ke 0 dulu "
                "(dicatat sebagai koreksi), atau hapus barisnya.")
        return cleaned

    def clean_stock(self):
        stock = self.cleaned_data.get("stock")
        if stock is not None and self.instance.pk and stock < self.instance.reserved:
            raise forms.ValidationError(
                f"Tidak boleh kurang dari {self.instance.reserved} unit yang sedang dipesan.")
        return stock


class BaseProductVariantFormSet(forms.BaseInlineFormSet):
    """The variants of a product, edited together with the product itself. Stock changes are
    logged like Kelola stok, and variants with order history are deactivated, not deleted."""

    def __init__(self, *args, store=None, **kwargs):
        self.store = store
        self.product_sku = None
        super().__init__(*args, **kwargs)
        self.queryset = self.queryset.select_related("group").order_by("group__position", "group_id", "id")
        from apps.catalog.models import VariantGroup
        self.groups = (VariantGroup.objects.filter(product=self.instance) if self.instance and self.instance.pk
            else VariantGroup.objects.none())

    def get_form_kwargs(self, index):
        return {**super().get_form_kwargs(index), "store": self.store, "groups": self.groups}

    def validate_unique(self):
        """Duplicate SKUs get a clearer message, per row, in clean()."""

    def live_forms(self):
        return [form for form in self.forms if getattr(form, "cleaned_data", None)
            and (form.has_changed() or form.instance.pk) and not self._should_delete_form(form)]

    def parent_stock(self):
        """Units the product itself holds (stocked before it had variants). Once variant rows are added they are
        divided over the new rows, so it must reach 0: the product is then sold only through its variants."""
        product = self.instance
        if not product or not product.pk or product.variants.filter(is_active=True).exists():
            return 0
        from django.db.models import Sum
        return product.inventory_levels.aggregate(total=Sum("on_hand"))["total"] or 0

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        held = self.parent_stock()
        # The cost those units carry, read before the product form saves (its hidden price panel may post nothing).
        self.held_cost = (Product.objects.filter(pk=self.instance.pk).values_list("cost_price", flat=True).first()
            if held else None)
        rows = self.live_forms()
        if held and rows:
            typed = sum(form.cleaned_data.get("stock") or 0 for form in rows)
            if typed != held:
                raise forms.ValidationError(f"Produk ini sudah punya stok {held} sebelum ada varian. Bagi stok itu "
                    f"ke varian: jumlah stok semua varian harus {held} (sekarang {typed}). Stoknya dipindahkan "
                    "ke varian dengan harga pokok yang sama, tanpa jurnal.")
        from django.db.models import Q

        seen = {}
        product = self.instance
        combos = set()
        from apps.catalog import variant_dupes
        sizes = {}
        for form in self.live_forms():
            data = form.cleaned_data
            combo = (data.get("name", "").lower(),)
            same_name = any(combo) and combo in combos
            if same_name:
                form.add_error("size", f"{data.get('name')} sudah ada di baris lain.")
            combos.add(combo)
            # The same colour and size twice ("Black 36 / 36" beside "Black / 36") counts its units twice.
            size_key = variant_dupes.key(data.get("variant_name"), data.get("size"), data.get("attributes"))
            if size_key[1] and data.get("is_active", True):
                if size_key in sizes and not same_name:
                    form.add_error("size", f"Warna dan ukuran ini sudah ada di baris {sizes[size_key]} (SKU "
                        f"{data.get('sku') or '-'}). Satu warna dan ukuran hanya satu SKU: hapus atau nonaktifkan "
                        "salah satu (stoknya dijadikan 0 dulu).")
                sizes.setdefault(size_key, data.get("name") or " / ".join(filter(None, size_key[:2])))
            sku = form.cleaned_data.get("sku")
            if not sku:
                continue
            key = sku.upper()
            if key in seen:
                form.add_error("sku", "SKU ini dipakai dua kali di produk ini.")
            seen[key] = (sku, form)
        if not seen or not self.store:
            return
        sku_q = Q()
        for typed_sku, _ in seen.values():
            sku_q |= Q(sku__iexact=typed_sku)
        own_variants = ProductVariant.objects.filter(product=product) if product.pk else (
            ProductVariant.objects.none())
        owners = {}
        for other in Product.objects.filter(sku_q, store=self.store).exclude(pk=product.pk):
            status = "" if other.is_active else " [nonaktif]"
            owners.setdefault(other.sku.upper(), f"produk “{other.name}”{status}")
        for variant in (ProductVariant.objects.filter(sku_q, product__store=self.store)
                .exclude(pk__in=own_variants.values("pk")).select_related("product")):
            status = "" if (variant.is_active and variant.product.is_active) else " [nonaktif]"
            owners.setdefault(variant.sku.upper(),
                f"varian “{variant.name}” di produk “{variant.product.name}”{status}")
        for key, owner in owners.items():
            typed_sku, form = seen[key]
            form.add_error("sku",
                f"SKU {typed_sku} sudah dipakai produk atau varian lain di perusahaan ini ({owner}).")

    @staticmethod
    def _group(product, name):
        """The varian a row names ("Black"): the product's existing one, else a new one (a varian has no SKU)."""
        if not name:
            return None
        from apps.catalog.models import VariantGroup
        found = product.variant_groups.filter(name__iexact=name).first()
        if found:
            return found
        position = (product.variant_groups.order_by("-position").values_list("position", flat=True).first() or 0) + 1
        return VariantGroup.objects.create(product=product, name=name[:80], sku="",
            position=position)

    def save_all(self, product, actor):
        """Save every row. Returns how many variants were deactivated instead of deleted."""
        from django.db import transaction
        from django.db.models.deletion import ProtectedError

        from apps.accounting import stock_adjustments

        held = self.parent_stock()   # read before any row is saved
        held_cost = getattr(self, "held_cost", None)
        self.instance = product
        self.cleared = []   # (variant name, units) taken off the shelf because the row was deleted
        kept = 0
        with transaction.atomic():
            # Process deletions before additions/updates so replacing a variant with the same SKU works cleanly.
            for form in self.forms:
                if self._should_delete_form(form) and form.instance.pk:
                    held = ProductVariant.objects.select_for_update().get(pk=form.instance.pk)
                    from apps.orders.models import InventoryMovement
                    if held.stock and InventoryMovement.objects.filter(variant=held).exists():
                        # A deleted row's recorded units leave the shelf as a correction (a Penyesuaian once the
                        # books run), never hidden in a switched-off variant. A figure no movement ever recorded
                        # goes with the row.
                        try:
                            stock_adjustments.set_quantity(product.store, variant=held, new_quantity=0,
                                reason="correction", notes="Varian dihapus di halaman produk", actor=actor)
                        except stock_adjustments.AdjustmentError as error:
                            raise forms.ValidationError(f"{held.name}: {error}") from error
                        self.cleared.append((held.name, held.stock))
                    try:
                        with transaction.atomic():
                            form.instance.delete()
                    except ProtectedError:
                        ProductVariant.objects.filter(pk=form.instance.pk).update(is_active=False)
                        kept += 1
            for form in self.forms:
                variant = form.instance
                if self._should_delete_form(form):
                    continue
                if not form.has_changed() or not form.cleaned_data:
                    continue
                data = form.cleaned_data
                is_new = not variant.pk
                if not is_new:
                    locked = ProductVariant.objects.select_for_update().get(pk=variant.pk)
                    previous = locked.stock
                    for name in ("name", "sku", "attributes", "price", "cost_price", "barcode",
                            "weight_grams", "is_active"):
                        setattr(locked, name, data.get(name))
                    new_stock = max(data["stock"], locked.reserved)
                    locked.group = self._group(product, data.get("variant_name"))
                    locked.save()  # the stock itself changes below, as a movement
                    reason = "correction"
                else:
                    locked = form.save(commit=False)
                    locked.product = product
                    locked.name, locked.attributes = data["name"], data["attributes"]
                    locked.group = self._group(product, data.get("variant_name"))
                    previous, new_stock = 0, locked.stock
                    locked.stock = 0
                    locked.save()
                    reason = "opening"
                if held and is_new and new_stock:
                    # Units the product held before it had variants move to this row (transfer, no journal).
                    from apps.catalog.variant_merge import MergeError, move_units
                    if locked.cost_price is None and held_cost is not None:
                        locked.cost_price = held_cost
                        locked.save(update_fields=["cost_price"])
                    try:
                        move_units(product.store, product, locked, actor=actor, quantity=new_stock, cost=held_cost,
                            reason="Stok produk dibagi ke varian")
                    except MergeError as error:
                        raise forms.ValidationError(str(error)) from error
                    continue
                if new_stock != previous:
                    try:
                        stock_adjustments.set_quantity(product.store, variant=locked, new_quantity=new_stock,
                            reason=reason, notes="Ubah stok varian di halaman produk", actor=actor)
                    except stock_adjustments.AdjustmentError as error:
                        raise forms.ValidationError(f"{locked.name}: {error}") from error
        return kept


ProductVariantFormSet = forms.inlineformset_factory(Product, ProductVariant,
    form=ProductVariantRowForm, formset=BaseProductVariantFormSet, extra=0, can_delete=True)


class MarketingCampaignForm(StyledModelForm):
    class Meta:
        model = MarketingCampaign
        exclude = ("store",)
        widgets = {"starts_at": forms.DateTimeInput(attrs={"type": "datetime-local"}),
            "ends_at": forms.DateTimeInput(attrs={"type": "datetime-local"})}

    def clean(self):
        cleaned = super().clean()
        starts_at, ends_at = cleaned.get("starts_at"), cleaned.get("ends_at")
        if starts_at and ends_at and ends_at <= starts_at:
            self.add_error("ends_at", "Waktu selesai harus setelah waktu mulai.")
        link = cleaned.get("link_url", "").strip()
        if link and not link.startswith(("/", "#", "https://", "http://")):
            self.add_error("link_url", "Gunakan path /..., anchor #..., atau URL http(s) lengkap.")
        image = cleaned.get("popup_image")
        if image and hasattr(image, "size") and image.size > 5 * 1024 * 1024:
            self.add_error("popup_image", "Ukuran gambar maksimal 5 MB.")
        return cleaned


class StorefrontSlideForm(StyledModelForm):
    class Meta:
        model = StorefrontSlide
        exclude = ("store",)

    def clean(self):
        cleaned = super().clean()
        for name in ("image", "mobile_image"):
            image = cleaned.get(name)
            if image and hasattr(image, "size") and image.size > 5 * 1024 * 1024:
                self.add_error(name, "Ukuran gambar maksimal 5 MB.")
        link = cleaned.get("link_url", "").strip()
        if link and not (link.startswith(("/", "https://", "http://"))):
            self.add_error("link_url", "Gunakan path /... atau URL http(s) lengkap.")
        return cleaned


class ShippingMethodForm(StyledModelForm):
    class Meta: model = ShippingMethod; exclude = ("store",)


class CouponForm(StyledModelForm):
    class Meta: model = Coupon; exclude = ("store", "used_count")


class StoreSettingsForm(StyledModelForm):
    class Meta:
        model = Store
        fields = ("name", "logo", "logo_size", "show_store_name", "domain", "description", "theme",
            "primary_color", "background_color", "font_family", "catalog_title",
            "announcement_text", "announcement_link_label", "announcement_link_url",
            "tax_rate",
            "support_phone", "instagram", "support_email", "terms_url", "privacy_url", "return_policy",
            "listed_in_directory")
        fields = fields + ("loyalty_enabled", "loyalty_points_per_step", "loyalty_spend_step",
            "loyalty_point_value", "loyalty_min_redeem")
        widgets = {"description": forms.Textarea(attrs={"rows": 3}),
            "return_policy": forms.Textarea(attrs={"rows": 4}),
            "primary_color": forms.TextInput(attrs={"type": "color"}),
            "background_color": forms.TextInput(attrs={"type": "color"})}

    banners = MultipleImageField(label="Tambah banner",
        help_text="Foto landscape, disarankan 1920 × 640 px (rasio 3:1), maksimal 5 MB. Pilih "
            "beberapa sekaligus; semuanya tampil bergantian di bagian atas toko.")
    remove_banners = forms.ModelMultipleChoiceField(queryset=StorefrontSlide.objects.none(),
        required=False, widget=forms.CheckboxSelectMultiple, label="Hapus banner")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.is_bound:
            for name in ("loyalty_points_per_step", "loyalty_spend_step", "loyalty_point_value",
                    "loyalty_min_redeem", "logo_size", "background_color", "font_family"):
                if name not in self.data:
                    self.fields.pop(name)
        if "remove_banners" in self.fields:
            self.fields["remove_banners"].queryset = StorefrontSlide.objects.filter(
                store=self.instance)
        labels = {"catalog_title": "Judul katalog", "announcement_text": "Teks pengumuman",
            "announcement_link_label": "Teks tautan pengumuman",
            "announcement_link_url": "Tujuan pengumuman",
            "name": "Nama toko", "logo": "Logo", "logo_size": "Ukuran logo", "show_store_name": "Tampilkan nama toko di samping logo",
            "description": "Deskripsi toko", "theme": "Gaya tampilan", "primary_color": "Warna utama",
            "background_color": "Warna latar", "font_family": "Jenis huruf", "currency": "Mata uang", "tax_rate": "Tarif PPN (%)",
            "support_phone": "Nomor WhatsApp / telepon toko", "instagram": "Instagram", "support_email": "Email toko",
            "terms_url": "Tautan syarat & ketentuan", "privacy_url": "Tautan kebijakan privasi",
            "return_policy": "Kebijakan retur", "listed_in_directory": "Tampilkan toko di direktori"}
        for name, label in labels.items():
            if name in self.fields:
                self.fields[name].label = label
        if "domain" in self.fields:
            domain_field = self.fields["domain"]
            domain_field.label = "Domain sendiri"
            if custom_domain_allowed(self.instance):
                target = settings.PLATFORM_DOMAIN or "alamat IP server"
                domain_field.help_text = (f"Contoh: tokoanda.com. Arahkan DNS domain ke {target} "
                    "(CNAME untuk subdomain seperti www, A record untuk domain utama); "
                    "HTTPS aktif otomatis setelah DNS tersambung.")
            else:
                domain_field.disabled = True
                domain_field.help_text = "Domain sendiri tersedia di paket berbayar (menu Langganan)."

    def clean_instagram(self):
        return clean_instagram_handle(self.cleaned_data.get("instagram"))

    def clean_domain(self):
        domain = (self.cleaned_data.get("domain") or "").strip().lower().rstrip(".")
        if not domain:
            return None
        domain = domain.removeprefix("https://").removeprefix("http://").split("/")[0]
        platform = settings.PLATFORM_DOMAIN
        if platform and (domain == platform or domain.endswith(f".{platform}")):
            raise forms.ValidationError(f"Alamat {platform} sudah otomatis tersedia; isi domain milik Anda sendiri.")
        if not DOMAIN_PATTERN.fullmatch(domain):
            raise forms.ValidationError("Masukkan nama domain yang valid, misalnya tokoanda.com.")
        return domain
        self.fields["domain"].help_text = "Kosongkan saat lokal. Isi tanpa https://, misalnya tokoanda.id."
        self.fields["primary_color"].help_text = "Warna tombol, tautan, dan aksen toko."
        extra_labels = {"logo_size": "Ukuran logo", "show_store_name": "Tampilkan nama di samping logo",
            "theme": "Gaya tampilan", "background_color": "Warna latar halaman",
            "font_family": "Jenis huruf"}
        for name, label in extra_labels.items():
            if name in self.fields:
                self.fields[name].label = label

    def clean(self):
        cleaned = super().clean()
        for name in ("announcement_link_url",):
            link = cleaned.get(name, "").strip()
            if link and not link.startswith(("/", "https://", "http://", "#")):
                self.add_error(name, "Gunakan path /..., anchor #..., atau URL http(s) lengkap.")
        for name in ("loyalty_points_per_step", "loyalty_spend_step", "loyalty_point_value"):
            if cleaned.get(name) is not None and cleaned[name] <= 0:
                self.add_error(name, "Nilai harus lebih besar dari nol.")
        return cleaned

    def _clean_image(self, name, label):
        image = self.cleaned_data.get(name)
        if not image or not hasattr(image, "content_type"):
            return image
        if image.size > 5 * 1024 * 1024:
            raise forms.ValidationError(f"Ukuran {label} maksimal 5 MB.")
        if image.content_type not in {"image/png", "image/jpeg", "image/webp"}:
            raise forms.ValidationError(f"Format {label} harus PNG, JPG, atau WebP.")
        return image

    def clean_logo(self):
        return self._clean_image("logo", "logo")

    def save_uploads(self, store):
        """Add the uploaded banners after the existing ones and delete the ticked ones."""
        removed = self.cleaned_data.get("remove_banners")
        if removed:
            removed.delete()
        position = (store.storefront_slides.aggregate(top=models.Max("position"))["top"] or 0) + 1
        for offset, image in enumerate(self.cleaned_data.get("banners") or []):
            StorefrontSlide.objects.create(store=store, image=image, position=position + offset)


class ProductReviewForm(StyledModelForm):
    rating = forms.TypedChoiceField(choices=[(n, f"{n} bintang") for n in range(5, 0, -1)],
        coerce=int, label="Penilaian")

    class Meta:
        model = ProductReview
        fields = ("rating", "title", "body")
        labels = {"title": "Judul ulasan", "body": "Ulasan Anda"}
        widgets = {"body": forms.Textarea(attrs={"rows": 4, "maxlength": 2000})}


class OrderReviewForm(forms.Form):
    """Penilaian from the order page: stars, an optional title, the review and up to 3 photos."""
    rating = forms.TypedChoiceField(choices=[(n, f"{n} bintang") for n in range(5, 0, -1)],
        coerce=int, widget=forms.RadioSelect, label="Penilaian",
        error_messages={"required": "Pilih jumlah bintang."})
    title = forms.CharField(max_length=120, required=False, label="Judul (opsional)")
    body = forms.CharField(max_length=2000, min_length=10, label="Ulasan",
        widget=forms.Textarea(attrs={"rows": 4, "maxlength": 2000,
            "placeholder": "Bagaimana kualitas produk, kemasan, dan kesesuaiannya dengan foto?"}),
        error_messages={"min_length": "Tulis minimal 10 karakter.",
            "required": "Tulis ulasan singkat tentang produk ini."})
    photos = MultipleImageField(max_files=MAX_REVIEW_PHOTOS, label="Foto (maks. 3)")

    def clean_photos(self):
        photos = self.cleaned_data["photos"]
        for upload in photos:
            if not is_image(upload):
                raise forms.ValidationError(f"{upload.name}: bukan file gambar yang valid.")
        return photos


class MerchantReviewForm(StyledModelForm):
    class Meta:
        model = ProductReview
        fields = ("is_published", "merchant_reply")
        labels = {"is_published": "Tampilkan di toko", "merchant_reply": "Balasan toko"}
        widgets = {"merchant_reply": forms.Textarea(attrs={"rows": 4})}


class StorePageForm(StyledModelForm):
    class Meta:
        model = StorePage
        exclude = ("store", "updated_at")
        help_texts = {"slug": "Alamat halaman, misalnya tentang-kami → /pages/tentang-kami/.",
            "body": "Teks biasa; baris kosong menjadi paragraf baru."}
        widgets = {"body": forms.Textarea(attrs={"rows": 12}),
            "seo_description": forms.Textarea(attrs={"rows": 3})}

    def clean_slug(self):
        slug = self.cleaned_data["slug"]
        pages = StorePage.objects.filter(store=self.store, slug=slug).exclude(id=self.instance.id)
        if pages.exists():
            raise forms.ValidationError("Slug ini sudah dipakai halaman lain.")
        return slug


class NewsletterForm(forms.Form):
    email = forms.EmailField(max_length=254)
    consent = forms.BooleanField(error_messages={"required": "Centang persetujuan untuk berlangganan."})


class CustomerAddressForm(StyledModelForm):
    class Meta:
        model = CustomerAddress
        fields = ("label", "customer_name", "phone", "province", "city", "district", "village",
            "postal_code", "shipping_address", "delivery_notes", "is_default")
        labels = {"label": "Label (Rumah, Kantor…)", "customer_name": "Nama penerima",
            "phone": "Nomor WhatsApp", "province": "Provinsi", "city": "Kota/Kabupaten",
            "district": "Kecamatan", "village": "Kelurahan/Desa", "postal_code": "Kode pos",
            "shipping_address": "Alamat lengkap (gedung/jalan, nomor, tower & unit, RT/RW)", "delivery_notes": "Catatan kurir",
            "is_default": "Jadikan alamat utama"}
        widgets = {"shipping_address": forms.Textarea(attrs={"rows": 3})}

    def clean_phone(self):
        from .services import normalize_indonesian_phone
        try:
            return normalize_indonesian_phone(self.cleaned_data["phone"])
        except ValueError as error:
            raise forms.ValidationError(str(error)) from error

    def clean_postal_code(self):
        code = self.cleaned_data["postal_code"].strip()
        if not (len(code) == 5 and code.isdigit()):
            raise forms.ValidationError("Kode pos harus 5 digit.")
        return code
