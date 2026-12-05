"""What the API shows of each record. Read-only; money is a decimal string ("1250000.00")."""
from rest_framework import serializers

from apps.accounting.models import (
    Account,
    Bill,
    BillItem,
    BillPayment,
    JournalEntry,
    JournalLine,
    Supplier,
)
from apps.catalog.models import (
    Category,
    InventoryLevel,
    Product,
    ProductVariant,
    VariantStock,
    Warehouse,
)
from apps.shops.models import Customer
from apps.tax.models import CreditNote, Invoice, InvoiceItem, InvoicePayment


class WarehouseSerializer(serializers.ModelSerializer):
    class Meta:
        model = Warehouse
        fields = ["id", "code", "name", "address", "is_outlet", "is_active", "priority"]


class CategorySerializer(serializers.ModelSerializer):
    path = serializers.CharField(source="__str__")

    class Meta:
        model = Category
        fields = ["id", "name", "slug", "parent", "path"]


class VariantSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductVariant
        fields = ["id", "sku", "name", "barcode", "attributes", "price", "cost_price", "stock", "reserved", "is_active"]


class ProductSerializer(serializers.ModelSerializer):
    category = serializers.CharField(source="category.__str__", default=None)
    variants = VariantSerializer(many=True, read_only=True)

    class Meta:
        model = Product
        fields = ["id", "sku", "name", "slug", "category", "brand", "barcode", "base_unit", "price",
            "compare_at_price", "cost_price", "weight_grams", "length_cm", "width_cm", "height_cm", "color", "size",
            "material", "attributes", "is_active", "created_at", "variants"]


class StockLevelSerializer(serializers.ModelSerializer):
    warehouse = serializers.CharField(source="warehouse.code")
    sku = serializers.CharField(source="product.sku")
    product_id = serializers.IntegerField(source="product.id")
    available = serializers.SerializerMethodField()

    class Meta:
        model = InventoryLevel
        fields = ["product_id", "sku", "warehouse", "on_hand", "reserved", "available", "updated_at"]

    def get_available(self, level) -> int:
        return level.on_hand - level.reserved


class VariantStockSerializer(serializers.ModelSerializer):
    warehouse = serializers.CharField(source="warehouse.code")
    sku = serializers.CharField(source="variant.sku")
    variant_id = serializers.IntegerField(source="variant.id")
    product_id = serializers.IntegerField(source="variant.product_id")

    class Meta:
        model = VariantStock
        fields = ["product_id", "variant_id", "sku", "warehouse", "on_hand", "updated_at"]


class CustomerSerializer(serializers.ModelSerializer):
    class Meta:
        model = Customer
        fields = ["id", "customer_code", "name", "company_name", "email", "phone", "address", "npwp",
            "payment_terms_days", "credit_limit", "status", "created_at"]


class SupplierSerializer(serializers.ModelSerializer):
    class Meta:
        model = Supplier
        fields = ["id", "code", "name", "contact", "phone", "email", "address", "npwp", "payment_terms_days",
            "is_active", "created_at"]


class InvoiceItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = InvoiceItem
        fields = ["id", "product", "variant", "sku", "description", "unit", "unit_factor", "quantity", "unit_price",
            "discount", "line_total"]


class InvoicePaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = InvoicePayment
        fields = ["id", "paid_on", "amount", "withheld", "method", "reference"]


class InvoiceSerializer(serializers.ModelSerializer):
    items = InvoiceItemSerializer(many=True, read_only=True)
    payments = InvoicePaymentSerializer(many=True, read_only=True)
    amount_paid = serializers.DecimalField(max_digits=16, decimal_places=2, read_only=True)
    amount_due = serializers.DecimalField(max_digits=16, decimal_places=2, read_only=True)
    order_number = serializers.SerializerMethodField()
    channel = serializers.CharField(source="order.channel", default=None)
    warehouse = serializers.CharField(source="warehouse.code", default=None)

    class Meta:
        model = Invoice
        fields = ["id", "number", "status", "issued_on", "due_date", "buyer_name", "buyer_address", "buyer_npwp",
            "channel", "order_number", "warehouse", "prices_include_tax", "subtotal", "discount", "tax_base",
            "tax_rate", "tax", "shipping", "other_charges", "rounding", "total", "amount_paid", "amount_due",
            "notes", "created_at", "items", "payments"]

    def get_order_number(self, invoice) -> str | None:
        return invoice.order_number or None


class CreditNoteSerializer(serializers.ModelSerializer):
    invoice = serializers.CharField(source="invoice.number")

    class Meta:
        model = CreditNote
        fields = ["id", "number", "status", "issued_on", "invoice", "reason", "buyer_name", "subtotal", "tax_rate",
            "tax", "total", "applied", "paid_out", "created_at"]


class BillItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = BillItem
        fields = ["id", "product", "variant", "description", "quantity", "unit_price", "line_total",
            "received_quantity"]


class BillPaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = BillPayment
        fields = ["id", "paid_on", "amount", "withheld", "method", "reference"]


class BillSerializer(serializers.ModelSerializer):
    supplier = serializers.CharField(source="supplier.name", default=None)
    supplier_id = serializers.IntegerField()
    items = BillItemSerializer(many=True, read_only=True)
    payments = BillPaymentSerializer(many=True, read_only=True)
    amount_paid = serializers.DecimalField(max_digits=16, decimal_places=2, read_only=True)
    amount_due = serializers.DecimalField(max_digits=16, decimal_places=2, read_only=True)

    class Meta:
        model = Bill
        fields = ["id", "number", "status", "supplier_id", "supplier", "category", "bill_date", "due_date",
            "subtotal", "tax", "total", "amount_paid", "amount_due", "is_opening", "notes", "created_at", "items",
            "payments"]


class AccountSerializer(serializers.ModelSerializer):
    debit = serializers.DecimalField(source="total_debit", max_digits=18, decimal_places=2, read_only=True)
    credit = serializers.DecimalField(source="total_credit", max_digits=18, decimal_places=2, read_only=True)
    balance = serializers.DecimalField(max_digits=18, decimal_places=2, read_only=True)

    class Meta:
        model = Account
        fields = ["code", "name", "type", "debit", "credit", "balance"]


class JournalLineSerializer(serializers.ModelSerializer):
    account = serializers.CharField(source="account.code")
    account_name = serializers.CharField(source="account.name")

    class Meta:
        model = JournalLine
        fields = ["account", "account_name", "debit", "credit"]


class JournalEntrySerializer(serializers.ModelSerializer):
    lines = JournalLineSerializer(many=True, read_only=True)
    reverses = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = JournalEntry
        fields = ["id", "date", "memo", "source_type", "source_id", "reverses", "superseded", "created_at", "lines"]
