"""Impor supplier and Impor tagihan pembelian (``supplier_import.py``, ``bill_import.py``): a file is checked first and
shown; nothing is saved until every row is right, then everything is saved together."""
import csv

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import redirect, render

from apps.accounting import idempotency
from apps.catalog.models import Warehouse
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.models import AuditLog
from apps.shops.permissions import roles

from . import bill_import, supplier_import
from .models import EXPENSE_CATEGORIES

SCOPE = "bill_import"


def _csv(name, header, rows):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{name}"'
    response.write("﻿")
    writer = csv.writer(response)
    writer.writerow(header)
    writer.writerows(rows)
    return response


@login_required(login_url="/login/")
def merchant_supplier_import_template(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("books.edit"))
    return _csv("template-supplier.csv", supplier_import.COLUMNS, supplier_import.SAMPLE)


@login_required(login_url="/login/")
def merchant_supplier_import(request):
    from apps.shops.tabular import read_rows
    store = _staff_store(request)
    _require_roles(request, store, roles("books.edit"))
    if request.method == "POST":
        try:
            upload = request.FILES.get("file")
            if not upload:
                raise ValueError("Pilih file Excel atau CSV terlebih dahulu.")
            _headers, rows = read_rows(upload)
            created, updated = supplier_import.import_suppliers(store, supplier_import.parse(rows))
        except (ValueError, UnicodeDecodeError, csv.Error) as error:
            messages.error(request, str(error))
        else:
            AuditLog.objects.create(store=store, actor=request.user, action="suppliers.imported",
                object_type="Supplier", object_id="bulk", details={"created": created, "updated": updated})
            messages.success(request, f"Impor selesai: {created} supplier baru, {updated} diperbarui.")
            return redirect("merchant-suppliers")
    return render(request, "merchant/supplier_import.html", _merchant_context(request, store,
        columns=supplier_import.COLUMNS))


@login_required(login_url="/login/")
def merchant_bill_import_template(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("books.edit"))
    return _csv("template-tagihan-pembelian.csv", ["No. tagihan", "Supplier", "Tanggal", "Jatuh tempo", "SKU",
        "Jumlah", "Harga", "Diskon", "PPN", "Catatan"], [
        ["FB-2026-101", "V.00001", "02/06/2026", "02/07/2026", "M2601-41-Black", "10", "450000", "", "495000",
         "Restock sepatu"],
        ["FB-2026-101", "V.00001", "", "", "M2601-45-Black", "10", "450000", "50000", "", ""],
        ["KD-778", "CV Kardus Makmur", "03/06/2026", "", "Kardus sepatu 40x30x15", "200", "2500", "", "", "Kemasan"],
    ])


@login_required(login_url="/login/")
def merchant_bill_import(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("books.edit"))
    warehouses = list(Warehouse.objects.filter(store=store, is_active=True).order_by("priority", "name"))
    post = request.POST.copy() if request.method == "POST" else None
    plans, error = None, ""
    if post is not None and post.get("action") == "upload":
        try:
            upload = request.FILES.get("file")
            if not upload:
                raise ValueError("Pilih file Excel atau CSV terlebih dahulu.")
            post["rows"], notes = bill_import.rows_from_file(upload)
            post["action"] = "preview"
            for note in notes:
                messages.info(request, note)
        except ValueError as exc:
            messages.error(request, str(exc))
            post = None
    if post is not None:
        add_vat = post.get("add_vat") == "1"
        plans = bill_import.plan(store, post.get("rows", ""), add_vat=add_vat)
        if not plans:
            error = "Tidak ada baris untuk diperiksa."
        elif post.get("action") == "create":
            idem = post.get("idem", "")
            if idempotency.claim(store, SCOPE, idem) is not None:
                messages.info(request, "Tagihan ini sudah dibuat.")
                return redirect("merchant-bills")
            warehouse = next((w for w in warehouses if str(w.pk) == post.get("warehouse")), None)
            try:
                made = bill_import.create_all(store, plans, actor=request.user, receive=post.get("receive") == "1",
                    warehouse=warehouse, cost_category=post.get("cost_category") or "6900")
            except bill_import.BillImportError as exc:
                idempotency.release(store, SCOPE, idem)
                error = str(exc)
            else:
                idempotency.finish(store, SCOPE, idem, made[-1].pk)
                AuditLog.objects.create(store=store, actor=request.user, action="bills.imported",
                    object_type="Bill", object_id="bulk", details={"count": len(made)})
                messages.success(request, f"{len(made)} tagihan pembelian dibuat.")
                return redirect("merchant-bills")
        if error:
            messages.error(request, error)
    return render(request, "merchant/bill_import.html", _merchant_context(request, store,
        plans=plans, summary=bill_import.summary(plans) if plans else None, warehouses=warehouses,
        categories=EXPENSE_CATEGORIES, post=post or {"receive": "1"}, idem_key=idempotency.new_key(),
        columns=bill_import.COLUMNS))
