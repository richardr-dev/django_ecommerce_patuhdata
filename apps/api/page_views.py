"""Pengaturan › API: the company's API keys (make, revoke) and how to call the API."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.permissions import roles

from . import keys
from .models import ApiKey

ENDPOINTS = [
    ("company/", "Data perusahaan", ""),
    ("warehouses/", "Gudang & outlet", ""),
    ("categories/", "Kategori produk", ""),
    ("products/", "Produk dan variannya", "?q= ?sku= ?active=1 ?category="),
    ("stock/", "Stok per gudang (produk dan varian)", "?warehouse=<kode> ?sku="),
    ("customers/", "Pelanggan", "?q="),
    ("invoices/", "Invoice penjualan dengan baris dan pembayaran", "?from= ?to= ?status= ?number= ?customer="),
    ("credit-notes/", "Nota kredit", "?from= ?to="),
    ("suppliers/", "Supplier (akuntansi lengkap)", "?q="),
    ("bills/", "Tagihan pembelian (akuntansi lengkap)", "?from= ?to= ?status= ?supplier="),
    ("journal-entries/", "Jurnal dan barisnya (akuntansi lengkap)", "?from= ?to= ?source_type= ?account="),
    ("accounts/", "Bagan akun dengan saldo (akuntansi lengkap)", "?from= ?to= ?exclude_closing=1"),
    ("reports/profit-loss/", "Laba rugi (akuntansi lengkap)", "?from= ?to="),
    ("reports/balance-sheet/", "Neraca (akuntansi lengkap)", "?as_of= ?compare_to="),
]


@login_required(login_url="/login/")
def merchant_api_keys(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("api.manage"))
    new_key = ""
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action == "create":
            try:
                key, new_key = keys.create_key(store, request.POST.get("name", ""), request.user)
            except keys.ApiKeyError as error:
                messages.error(request, str(error))
                return redirect("merchant-api-keys")
            messages.success(request, f"Kunci “{key.name}” dibuat. Salin sekarang: kunci ini tidak ditampilkan lagi.")
        elif action == "revoke":
            key = ApiKey.objects.filter(store=store, pk=request.POST.get("key") or 0).first()
            if key is not None:
                keys.revoke(key, request.user)
                messages.success(request, f"Kunci “{key.name}” dicabut. Sistem yang memakainya tidak bisa membaca lagi.")
            return redirect("merchant-api-keys")
    base = request.build_absolute_uri("/books/api/v1/")
    return render(request, "merchant/api_keys.html", _merchant_context(request, store, title="API",
        api_keys=ApiKey.objects.filter(store=store).select_related("created_by"), new_key=new_key, base=base,
        endpoints=ENDPOINTS))
