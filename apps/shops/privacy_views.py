"""Privasi pembeli: how long buyers' contacts are kept, and erasing one buyer (``buyer_privacy.py``)."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render

from . import buyer_privacy
from .models import AuditLog
from .permissions import MATRIX, ROLE_LABELS, ROLE_ORDER, roles


@login_required(login_url="/login/")
def merchant_privacy(request):
    from apps.orders.views import _merchant_context, _require_roles, _staff_store
    store = _staff_store(request)
    _require_roles(request, store, roles("privacy.manage"))
    if request.method == "POST":
        raw = request.POST.get("months", "").strip()
        try:
            changed = buyer_privacy.set_retention(store, int(raw) if raw.isdigit() else None, actor=request.user)
        except buyer_privacy.PrivacyError as error:
            messages.error(request, str(error))
        else:
            if changed:
                messages.success(request, (f"Tersimpan. Kontak pembeli dihapus setelah {store.buyer_retention_months} "
                    "bulan, mulai proses harian berikutnya.") if store.buyer_retention_months
                    else "Tersimpan. Kontak pembeli tidak dihapus otomatis.")
        return redirect("merchant-privacy")
    allowed = MATRIX["customers.contacts"][2]
    choices = [{"months": m, "label": f"Setelah {m} bulan" if m < 12 else f"Setelah {m // 12} tahun",
        "orders": buyer_privacy.due_orders(store, m).count()} for m in buyer_privacy.PERIODS]
    return render(request, "merchant/privacy.html", _merchant_context(request, store, choices=choices,
        sees=[ROLE_LABELS[r] for r in ROLE_ORDER if r in allowed],
        hidden=[ROLE_LABELS[r] for r in ROLE_ORDER if r not in allowed],
        last=AuditLog.objects.filter(store=store, action="privacy.cleared").order_by("-created_at").first()))


@login_required(login_url="/login/")
def merchant_customer_erase(request, customer_id):
    from apps.orders.views import _require_roles, _staff_store
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, roles("privacy.manage"))
    try:
        result = buyer_privacy.erase_customer(store, customer_id, actor=request.user)
    except buyer_privacy.PrivacyError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"Data pribadi dihapus dari kartu pelanggan dan {result['orders']} pesanan. "
            "Invoice yang sudah terbit tidak berubah.")
        if result["files"]:
            messages.warning(request, f"{result['files']} file pesanan yang tersimpan masih memuat pembeli ini. "
                "Hapus isi filenya di File impor bila perlu.")
    return redirect("merchant-customer-detail", customer_id=customer_id)
