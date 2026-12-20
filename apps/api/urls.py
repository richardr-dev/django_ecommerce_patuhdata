from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework.routers import SimpleRouter

from . import document_views, views

router = SimpleRouter(use_regex_path=False)   # <int:pk> paths, like every other route
router.register("warehouses", views.WarehouseViewSet, basename="api-books-warehouse")
router.register("categories", views.CategoryViewSet, basename="api-books-category")
router.register("products", views.ProductViewSet, basename="api-books-product")
router.register("customers", views.CustomerViewSet, basename="api-books-customer")
router.register("invoices", views.InvoiceViewSet, basename="api-books-invoice")
router.register("credit-notes", views.CreditNoteViewSet, basename="api-books-credit-note")
router.register("suppliers", views.SupplierViewSet, basename="api-books-supplier")
router.register("bills", views.BillViewSet, basename="api-books-bill")
router.register("documents", document_views.DocumentViewSet, basename="api-books-document")
router.register("journal-entries", views.JournalEntryViewSet, basename="api-books-journal")

urlpatterns = [
    path("", views.root, name="api-books-root"),
    path("schema/", SpectacularAPIView.as_view(), name="api-books-schema"),
    path("docs/", SpectacularSwaggerView.as_view(url_name="api-books-schema"), name="api-books-docs"),
    path("company/", views.company, name="api-books-company"),
    path("stock/", views.StockView.as_view(), name="api-books-stock"),
    path("accounts/", views.AccountsView.as_view(), name="api-books-accounts"),
    path("reports/profit-loss/", views.ProfitLossView.as_view(), name="api-books-profit-loss"),
    path("reports/balance-sheet/", views.BalanceSheetView.as_view(), name="api-books-balance-sheet"),
    path("documents/read/", document_views.ReadDocumentView.as_view(), name="api-books-document-read"),
    path("credits/", document_views.CreditsView.as_view(), name="api-books-credits"),
    path("", include(router.urls)),
]
