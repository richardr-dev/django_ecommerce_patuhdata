"""/books/api/v1/: read-only endpoints for a company's integrations. Every query is scoped to the key's company."""
import datetime

from django.db.models import Prefetch, Q
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema,
    extend_schema_view,
    inline_serializer,
)
from rest_framework import exceptions, serializers, viewsets
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.reverse import reverse
from rest_framework.views import APIView

from apps.accounting.ledger import account_balances
from apps.accounting.models import Bill, JournalEntry, JournalLine, Supplier
from apps.catalog.models import (
    Category,
    InventoryLevel,
    Product,
    ProductVariant,
    VariantStock,
    Warehouse,
)
from apps.shops.models import Customer
from apps.tax.models import CreditNote, Invoice

from . import serializers as s
from . import serializers as s_
from .auth import ApiKeyAuthentication, HasCompanyKey, KeyRateThrottle


def P(name, text, kind=str):
    """A query parameter for the Swagger page."""
    types = {str: OpenApiTypes.STR, int: OpenApiTypes.INT, "date": OpenApiTypes.DATE}
    return OpenApiParameter(name, types[kind], OpenApiParameter.QUERY, required=False, description=text)


FROM = P("from", "Dari tanggal (YYYY-MM-DD)", "date")
TO = P("to", "Sampai tanggal (YYYY-MM-DD)", "date")


def listing(tag, summary, *params):
    return extend_schema_view(list=extend_schema(tags=[tag], summary=summary, parameters=list(params)),
        retrieve=extend_schema(tags=[tag], summary=f"{summary} (satu)"))


REPORT = OpenApiTypes.OBJECT


class Pages(PageNumberPagination):
    page_size = 100
    page_size_query_param = "page_size"
    max_page_size = 500


def day(request, name, default=None):
    value = request.query_params.get(name, "").strip()
    if not value:
        return default
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        raise exceptions.ValidationError({name: "Tanggal harus YYYY-MM-DD."}) from None


class Scoped:
    """Mixin: key auth, the company's rows only."""
    authentication_classes = [ApiKeyAuthentication]
    permission_classes = [HasCompanyKey]
    throttle_classes = [KeyRateThrottle]
    pagination_class = Pages
    needs_full_books = False
    lookup_value_converter = "int"

    @property
    def store(self):
        return self.request.user.store

    def param(self, name):
        return self.request.query_params.get(name, "").strip()


@listing("Perusahaan", "Gudang & outlet")
class WarehouseViewSet(Scoped, viewsets.ReadOnlyModelViewSet):
    scope = "katalog"
    serializer_class = s.WarehouseSerializer

    def get_queryset(self):
        return Warehouse.objects.filter(store=self.store).order_by("priority", "id")


@listing("Produk & stok", "Kategori produk")
class CategoryViewSet(Scoped, viewsets.ReadOnlyModelViewSet):
    scope = "katalog"
    serializer_class = s.CategorySerializer

    def get_queryset(self):
        return Category.objects.filter(store=self.store).select_related("parent__parent").order_by("id")


@listing("Produk & stok", "Produk dan variannya", P("q", "Cari nama, SKU atau barcode"), P("sku", "SKU produk atau varian"), P("active", "1 aktif, 0 nonaktif"), P("category", "ID kategori", int))
class ProductViewSet(Scoped, viewsets.ReadOnlyModelViewSet):
    """?q= name/SKU/barcode, ?sku=, ?active=1|0, ?category=<id>"""
    scope = "katalog"
    serializer_class = s.ProductSerializer

    def get_queryset(self):
        qs = Product.objects.filter(store=self.store, merged_into__isnull=True).select_related(
            "category__parent__parent").prefetch_related(Prefetch("variants",
                queryset=ProductVariant.objects.order_by("id"))).order_by("id")
        if self.param("q"):
            q = self.param("q")
            qs = qs.filter(Q(name__icontains=q) | Q(sku__icontains=q) | Q(barcode=q) | Q(variants__sku__iexact=q)
                | Q(variants__barcode=q)).distinct()
        if self.param("sku"):
            qs = qs.filter(Q(sku__iexact=self.param("sku")) | Q(variants__sku__iexact=self.param("sku"))).distinct()
        if self.param("active") in ("0", "1"):
            qs = qs.filter(is_active=self.param("active") == "1")
        if self.param("category").isdigit():
            qs = qs.filter(category_id=int(self.param("category")))
        return qs


class StockView(Scoped, APIView):
    """Units per product and per variant in each warehouse. ?warehouse=<code>, ?sku="""
    scope = "katalog"
    @extend_schema(tags=["Produk & stok"], summary="Stok per gudang (produk dan varian)",
        parameters=[P("warehouse", "Kode gudang"), P("sku", "SKU produk atau varian")],
        responses=inline_serializer("Stok", {"products": s_.StockLevelSerializer(many=True),
            "variants": s_.VariantStockSerializer(many=True)}))
    def get(self, request):
        levels = InventoryLevel.objects.filter(warehouse__store=self.store).select_related("warehouse", "product")
        sizes = VariantStock.objects.filter(warehouse__store=self.store).select_related("warehouse", "variant")
        if self.param("warehouse"):
            levels = levels.filter(warehouse__code=self.param("warehouse"))
            sizes = sizes.filter(warehouse__code=self.param("warehouse"))
        if self.param("sku"):
            levels = levels.filter(product__sku__iexact=self.param("sku"))
            sizes = sizes.filter(variant__sku__iexact=self.param("sku"))
        return Response({"products": s.StockLevelSerializer(levels.order_by("product_id", "warehouse_id"),
                many=True).data,
            "variants": s.VariantStockSerializer(sizes.order_by("variant_id", "warehouse_id"), many=True).data})


@listing("Penjualan", "Pelanggan", P("q", "Cari nama, email, telepon atau kode"))
class CustomerViewSet(Scoped, viewsets.ReadOnlyModelViewSet):
    """?q= name, email, phone or code"""
    scope = "penjualan"
    serializer_class = s.CustomerSerializer

    def get_queryset(self):
        qs = Customer.objects.filter(store=self.store).order_by("id")
        if self.param("q"):
            q = self.param("q")
            qs = qs.filter(Q(name__icontains=q) | Q(email__icontains=q) | Q(phone__icontains=q)
                | Q(customer_code__iexact=q) | Q(company_name__icontains=q))
        return qs


@listing("Penjualan", "Invoice penjualan dengan baris dan pembayaran", FROM, TO, P("status", "draft, issued, partially_paid, paid, overdue, void"), P("number", "Nomor invoice"), P("customer", "Bagian nama pembeli"))
class InvoiceViewSet(Scoped, viewsets.ReadOnlyModelViewSet):
    scope = "penjualan"
    """?from= ?to= (issued_on), ?status=, ?number=, ?customer=<name part>. Opening invoices are included
    (their channel is the old system's)."""
    serializer_class = s.InvoiceSerializer

    def get_queryset(self):
        qs = Invoice.objects.filter(store=self.store).select_related("order", "warehouse").prefetch_related(
            "items", "payments", "credit_notes", "exchanges_out").order_by("-issued_on", "-id")
        start, end = day(self.request, "from"), day(self.request, "to")
        if start:
            qs = qs.filter(issued_on__gte=start)
        if end:
            qs = qs.filter(issued_on__lte=end)
        if self.param("status"):
            qs = qs.filter(status=self.param("status"))
        if self.param("number"):
            qs = qs.filter(number__iexact=self.param("number"))
        if self.param("customer"):
            qs = qs.filter(buyer_name__icontains=self.param("customer"))
        return qs


@listing("Penjualan", "Nota kredit", FROM, TO)
class CreditNoteViewSet(Scoped, viewsets.ReadOnlyModelViewSet):
    scope = "penjualan"
    serializer_class = s.CreditNoteSerializer

    def get_queryset(self):
        qs = CreditNote.objects.filter(store=self.store).select_related("invoice").order_by("-issued_on", "-id")
        start, end = day(self.request, "from"), day(self.request, "to")
        if start:
            qs = qs.filter(issued_on__gte=start)
        if end:
            qs = qs.filter(issued_on__lte=end)
        return qs


@listing("Pembelian", "Supplier (akuntansi lengkap)", P("q", "Cari nama atau kode"))
class SupplierViewSet(Scoped, viewsets.ReadOnlyModelViewSet):
    scope = "pembelian"
    serializer_class = s.SupplierSerializer
    needs_full_books = True

    def get_queryset(self):
        qs = Supplier.objects.filter(store=self.store).order_by("id")
        if self.param("q"):
            qs = qs.filter(Q(name__icontains=self.param("q")) | Q(code__iexact=self.param("q")))
        return qs


@listing("Pembelian", "Tagihan pembelian (akuntansi lengkap)", FROM, TO, P("status", "Status tagihan"), P("supplier", "ID supplier", int))
class BillViewSet(Scoped, viewsets.ReadOnlyModelViewSet):
    """?from= ?to= (bill_date), ?status=, ?supplier=<id>"""
    scope = "pembelian"
    serializer_class = s.BillSerializer
    needs_full_books = True

    def get_queryset(self):
        qs = Bill.objects.filter(store=self.store).select_related("supplier").prefetch_related(
            "items", "payments", "debit_notes").order_by("-bill_date", "-id")
        start, end = day(self.request, "from"), day(self.request, "to")
        if start:
            qs = qs.filter(bill_date__gte=start)
        if end:
            qs = qs.filter(bill_date__lte=end)
        if self.param("status"):
            qs = qs.filter(status=self.param("status"))
        if self.param("supplier").isdigit():
            qs = qs.filter(supplier_id=int(self.param("supplier")))
        return qs


@listing("Akuntansi", "Jurnal dan barisnya (akuntansi lengkap)", FROM, TO, P("source_type", "Jenis dokumen sumber, mis. invoice, bill"), P("account", "Kode akun"))
class JournalEntryViewSet(Scoped, viewsets.ReadOnlyModelViewSet):
    """?from= ?to= (date), ?source_type=, ?account=<code>"""
    scope = "akuntansi"
    serializer_class = s.JournalEntrySerializer
    needs_full_books = True

    def get_queryset(self):
        qs = JournalEntry.objects.filter(store=self.store).prefetch_related(Prefetch("lines",
            queryset=JournalLine.objects.select_related("account").order_by("id"))).order_by("date", "id")
        start, end = day(self.request, "from"), day(self.request, "to")
        if start:
            qs = qs.filter(date__gte=start)
        if end:
            qs = qs.filter(date__lte=end)
        if self.param("source_type"):
            qs = qs.filter(source_type=self.param("source_type"))
        if self.param("account"):
            qs = qs.filter(lines__account__code=self.param("account")).distinct()
        return qs


class AccountsView(Scoped, APIView):
    scope = "akuntansi"
    """Chart of accounts with debit, credit and balance (normal side). ?from= ?to= (default: all up to today).
    Year-end closing entries count, as in the trial balance; pass ?exclude_closing=1 to leave them out."""
    needs_full_books = True

    @extend_schema(tags=["Akuntansi"], summary="Bagan akun dengan debit, kredit dan saldo",
        parameters=[FROM, P("to", "Sampai tanggal (bawaan: hari ini)", "date"),
            P("exclude_closing", "1 = tanpa jurnal tutup tahun")], responses=s_.AccountSerializer(many=True))
    def get(self, request):
        from apps.accounting.ledger import chart_of_accounts
        chart_of_accounts(self.store)
        rows = account_balances(self.store, start=day(request, "from"), end=day(request, "to", timezone.localdate()),
            exclude_closing=self.param("exclude_closing") == "1")
        return Response(s.AccountSerializer(sorted(rows, key=lambda a: a.code), many=True).data)


class ProfitLossView(Scoped, APIView):
    """Laba rugi for ?from= ?to= (default: this year to today), with the period before for comparison."""
    scope = "akuntansi"
    needs_full_books = True

    @extend_schema(tags=["Laporan"], summary="Laba rugi dengan periode pembanding",
        parameters=[P("from", "Dari tanggal (bawaan: 1 Januari tahun ini)", "date"),
            P("to", "Sampai tanggal (bawaan: hari ini)", "date")], responses=REPORT)
    def get(self, request):
        from apps.accounting.reports import profit_and_loss
        today = timezone.localdate()
        start, end = day(request, "from", today.replace(month=1, day=1)), day(request, "to", today)
        if start > end:
            raise exceptions.ValidationError({"from": "Tanggal awal setelah tanggal akhir."})
        report = profit_and_loss(self.store, start, end)
        return Response({"from": start, "to": end, **report})


class BalanceSheetView(Scoped, APIView):
    """Neraca at ?as_of= (default today), optionally compared with ?compare_to=."""
    scope = "akuntansi"
    needs_full_books = True

    @extend_schema(tags=["Laporan"], summary="Neraca (posisi keuangan)",
        parameters=[P("as_of", "Per tanggal (bawaan: hari ini)", "date"),
            P("compare_to", "Tanggal pembanding", "date")], responses=REPORT)
    def get(self, request):
        from apps.accounting.reports import balance_sheet
        as_of = day(request, "as_of", timezone.localdate())
        return Response({"as_of": as_of, **balance_sheet(self.store, as_of, compare_to=day(request, "compare_to"))})


@extend_schema(tags=["Perusahaan"], summary="Apa yang bisa dibaca kunci ini", responses=REPORT)
@api_view(["GET"])
@authentication_classes([ApiKeyAuthentication])
@permission_classes([HasCompanyKey])
@throttle_classes([KeyRateThrottle])
def root(request, format=None):
    """What this key reaches."""
    store = request.user.store
    key = request.user.key
    groups = {"": ["company"], "katalog": ["warehouses", "categories", "products", "stock"],
        "penjualan": ["customers", "invoices", "credit-notes"], "pembelian": ["suppliers", "bills"],
        "akuntansi": ["journal-entries", "accounts", "reports/profit-loss", "reports/balance-sheet"],
        "dokumen": ["documents", "documents/read", "credits"]}
    names = [name for scope, group in groups.items() if not scope or scope in key.scopes for name in group]
    return Response({"company": {"name": store.name, "code": store.slug, "currency": store.currency},
        "key": key.name, "read_only": "dokumen" not in (key.scopes or []), "scopes": key.scopes,
        "expires_at": key.expires_at.isoformat() if key.expires_at else None,
        "endpoints": {name: reverse("api-books-root", request=request) + name + "/" for name in names}})


@extend_schema(tags=["Perusahaan"], summary="Data perusahaan", responses=inline_serializer("Perusahaan", {
    "name": serializers.CharField(), "code": serializers.CharField(), "currency": serializers.CharField(),
    "legal_name": serializers.CharField(), "npwp": serializers.CharField(), "address": serializers.CharField(),
    "is_pkp": serializers.BooleanField()}))
@api_view(["GET"])
@authentication_classes([ApiKeyAuthentication])
@permission_classes([HasCompanyKey])
@throttle_classes([KeyRateThrottle])
def company(request):
    from apps.tax.models import TaxProfile
    store = request.user.store
    profile = TaxProfile.objects.filter(store=store).first()
    return Response({"name": store.name, "code": store.slug, "currency": store.currency,
        "legal_name": profile.legal_name if profile else "", "npwp": profile.npwp if profile else "",
        "address": profile.address if profile else "", "is_pkp": bool(profile and profile.is_pkp)})
