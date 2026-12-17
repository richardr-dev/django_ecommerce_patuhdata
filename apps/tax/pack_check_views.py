"""Cek kemas pages (``tax/pack_check.py``): find the order by a scanned or typed number, then scan its pieces."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import sites
from apps.shops.permissions import roles

from . import pack_check
from .models import Invoice


@login_required(login_url="/login/")
def merchant_pack_check(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("sales.pack_check"))
    query = request.GET.get("q", "").strip()
    found = pack_check.find(store, query, request.user) if query else []
    if len(found) == 1:
        return redirect("merchant-pack-check-invoice", found[0].pk)
    return render(request, "merchant/pack_check.html", _merchant_context(request, store, query=query, found=found))


@login_required(login_url="/login/")
def merchant_pack_check_invoice(request, invoice_id):
    store = _staff_store(request)
    _require_roles(request, store, roles("sales.pack_check"))
    invoice = sites.scope(Invoice.objects.filter(store=store), request.user, store, "warehouse").filter(
        pk=invoice_id).select_related("order").first()
    if invoice is None:
        raise Http404
    if request.method == "POST":
        counted = {}
        for key, value in request.POST.items():
            if key.startswith("count_") and key[6:].isdigit():
                counted[int(key[6:])] = int(value) if value.isdigit() else 0
        try:
            pieces = pack_check.record(invoice, counted, actor=request.user)
        except pack_check.PackError as error:
            messages.error(request, str(error))
            return redirect("merchant-pack-check-invoice", invoice.pk)
        messages.success(request, f"Kemasan {invoice.number} cocok: {pieces} barang. Siap dikirim.")
        return redirect("merchant-pack-check")
    return render(request, "merchant/pack_check_invoice.html", _merchant_context(request, store, invoice=invoice,
        rows=pack_check.lines(invoice), last=pack_check.last_check(invoice), void=invoice.status == Invoice.STATUS_VOID))
