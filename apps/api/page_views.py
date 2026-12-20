"""Pengaturan › API: the company's API keys (make, revoke) and how to call the API."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.permissions import roles

from . import keys
from .models import ApiKey

ENDPOINTS = [
    ("company/", "Data perusahaan", "", ""),
    ("warehouses/", "Gudang & outlet", "", "katalog"),
    ("categories/", "Kategori produk", "", "katalog"),
    ("products/", "Produk dan variannya", "?q= ?sku= ?active=1 ?category=", "katalog"),
    ("stock/", "Stok per gudang (produk dan varian)", "?warehouse=<kode> ?sku=", "katalog"),
    ("customers/", "Pelanggan", "?q=", "penjualan"),
    ("invoices/", "Invoice penjualan dengan baris dan pembayaran", "?from= ?to= ?status= ?number= ?customer=",
        "penjualan"),
    ("credit-notes/", "Nota kredit", "?from= ?to=", "penjualan"),
    ("suppliers/", "Supplier (akuntansi lengkap)", "?q=", "pembelian"),
    ("bills/", "Tagihan pembelian (akuntansi lengkap)", "?from= ?to= ?status= ?supplier=", "pembelian"),
    ("journal-entries/", "Jurnal dan barisnya (akuntansi lengkap)", "?from= ?to= ?source_type= ?account=",
        "akuntansi"),
    ("accounts/", "Bagan akun dengan saldo (akuntansi lengkap)", "?from= ?to= ?exclude_closing=1", "akuntansi"),
    ("reports/profit-loss/", "Laba rugi (akuntansi lengkap)", "?from= ?to=", "akuntansi"),
    ("reports/balance-sheet/", "Neraca (akuntansi lengkap)", "?as_of= ?compare_to=", "akuntansi"),
    ("documents/read/", "POST file: baca tagihan/nota otomatis (memakai kredit)", "multipart file=", "dokumen"),
    ("documents/", "Dokumen yang sudah dibaca", "?status=", "dokumen"),
    ("credits/", "Sisa kredit baca dokumen", "", "dokumen"),
]


@login_required(login_url="/login/")
def merchant_api_keys(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("api.manage"))
    new_key, error, posted = "", "", None
    if request.method == "POST":
        action, post = request.POST.get("action", ""), request.POST
        if action == "create":
            try:
                key, new_key = keys.create_key(store, post.get("name", ""), request.user,
                    scopes=post.getlist("scopes"), days=post.get("days", ""), allowed_ips=post.get("allowed_ips", ""))
            except keys.ApiKeyError as problem:
                error, posted = str(problem), post
            else:
                messages.success(request, f"Kunci “{key.name}” dibuat. Salin sekarang: kunci ini tidak ditampilkan lagi.")
        elif action == "update":
            key = ApiKey.objects.filter(store=store, pk=post.get("key") or 0).first()
            if key is not None:
                try:
                    keys.update_key(key, request.user, name=post.get("name", ""), scopes=post.getlist("scopes"),
                        allowed_ips=post.get("allowed_ips", ""),
                        days=post.get("days") if post.get("renew") == "1" else None)
                except keys.ApiKeyError as problem:
                    messages.error(request, str(problem))
                else:
                    messages.success(request, f"Kunci “{key.name}” disimpan.")
            return redirect("merchant-api-keys")
        elif action == "revoke":
            key = ApiKey.objects.filter(store=store, pk=post.get("key") or 0).first()
            if key is not None:
                keys.revoke(key, request.user)
                messages.success(request, f"Kunci “{key.name}” dicabut. Sistem yang memakainya tidak bisa membaca lagi.")
            return redirect("merchant-api-keys")
    base = request.build_absolute_uri("/books/api/v1/")
    rows = []
    for key in ApiKey.objects.filter(store=store).select_related("created_by"):
        code, label = keys.state(key)
        rows.append({"key": key, "state": code, "state_label": label,
            "scopes": [keys.SCOPE_SHORT[s] for s in key.scopes if s in keys.SCOPE_SHORT]})
    from apps.billing.modules import full_books
    return render(request, "merchant/api_keys.html", _merchant_context(request, store, title="API",
        rows=rows, new_key=new_key, base=base, error=error, posted=posted,
        posted_scopes=posted.getlist("scopes") if posted else list(keys.SCOPES),
        endpoints=[(path, label, filters, keys.SCOPE_SHORT.get(scope, "Semua kunci"))
            for path, label, filters, scope in ENDPOINTS],
        access=keys.access_enabled(store), scopes=keys.SCOPES, lifetimes=keys.LIFETIMES,
        default_lifetime=keys.DEFAULT_LIFETIME, full_books=full_books(store)))
