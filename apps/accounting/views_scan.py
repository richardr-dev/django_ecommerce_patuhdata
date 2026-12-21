"""Pembelian › Baca tagihan otomatis: upload a supplier invoice, check what was read, make the bill."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render

from apps.billing import credits
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import permissions
from apps.shops.audit import trail as audit_trail

from . import document_reader, idempotency
from .models import BILL_CATEGORIES, DocumentScan, GoodsReceipt

LOGIN = "/login/"
READ_ROLES = permissions.roles("documents.read")


@login_required(login_url=LOGIN)
def merchant_document_scans(request):
    store = _staff_store(request)
    _require_roles(request, store, READ_ROLES)
    if request.method == "POST":
        try:
            scan = document_reader.read(store, request.FILES.get("file"), actor=request.user,
                pick=request.POST.get("pages", ""))
        except (document_reader.ReaderError, credits.CreditError) as error:
            messages.error(request, str(error))
            return redirect("merchant-document-scans")
        if scan.bill_id:
            messages.info(request, "Dokumen ini sudah pernah dibaca dan sudah menjadi tagihan.")
        elif scan.created_by_id != request.user.pk or scan.credits == 0:
            messages.info(request, "Dokumen ini sudah pernah dibaca; tidak memakai kredit lagi.")
        else:
            blank = (scan.result.get("pages") or {}).get("blank") or []
            skipped = f" Halaman kosong dilewati: {', '.join(map(str, blank))}." if blank else ""
            messages.success(request, f"Terbaca ({scan.pages} halaman, {scan.credits} kredit).{skipped} Periksa lalu "
                "buat tagihannya.")
        return redirect("merchant-document-scan", scan_id=scan.pk)
    return render(request, "merchant/document_scans.html", _merchant_context(request, store,
        credit=credits.summary(store), scans=document_reader.recent(store), max_pages=document_reader.MAX_PAGES))


@login_required(login_url=LOGIN)
def merchant_document_scan(request, scan_id):
    store = _staff_store(request)
    _require_roles(request, store, READ_ROLES)
    scan = get_object_or_404(DocumentScan.objects.select_related("bill", "created_by"), store=store, pk=scan_id)
    if request.GET.get("file") == "1":
        reply = FileResponse(scan.file.open("rb"), filename=scan.name,
            content_type=document_reader.TYPES.get(scan.name.rsplit(".", 1)[-1].lower(), "application/octet-stream"))
        reply["Cache-Control"] = "private, no-store"
        reply["X-Content-Type-Options"] = "nosniff"
        return reply
    post, error = None, ""
    if request.method == "POST":
        _require_roles(request, store, permissions.roles("books.edit"))
        post = request.POST
        rows = [{"sku": sku, "description": desc, "qty": qty, "price": price} for sku, desc, qty, price in zip(
            post.getlist("sku"), post.getlist("description"), post.getlist("qty"), post.getlist("price"),
            strict=False)]
        with idempotency.once(store, "document_bill", post.get("idem")) as run:
            if run.repeat:
                return redirect("merchant-document-scan", scan_id=scan.pk)
            try:
                if post.get("receipt"):
                    receipt = get_object_or_404(GoodsReceipt, store=store, pk=post["receipt"])
                    bill = document_reader.make_bill_from_receipt(scan, receipt, number=post.get("number", ""),
                        bill_date=post.get("date", ""), due_date=post.get("due_date", ""), tax=post.get("tax", ""),
                        rows=rows, actor=request.user)
                else:
                    bill = document_reader.make_bill(scan, supplier_name=post.get("supplier", ""),
                        number=post.get("number", ""), bill_date=post.get("date", ""),
                        due_date=post.get("due_date", ""), tax=post.get("tax", ""), rows=rows, actor=request.user,
                        receive=post.get("receive") == "1", cost_category=post.get("category") or "6900")
            except document_reader.ReaderError as problem:
                error = str(problem)
            else:
                run.finish(bill.pk)
                messages.success(request, f"Tagihan {bill.number or ''} dibuat dari dokumen ini" + (
                    " untuk penerimaan barangnya (stok tidak bertambah lagi)." if post.get("receipt") else "."))
                return redirect("merchant-bill-detail", bill_id=bill.pk)
    start = document_reader.suggest(store, scan) if scan.status != "failed" else None
    if post is not None and start is not None:
        start.update({"supplier_name": post.get("supplier", ""), "number": post.get("number", ""),
            "date": post.get("date", ""), "due_date": post.get("due_date", ""), "tax": post.get("tax", ""),
            "rows": [dict(r, matched=bool(r["sku"])) for r in rows],
            "receipts": document_reader.open_receipts(store, start["supplier"], rows)})
    return render(request, "merchant/document_scan.html", _merchant_context(request, store, scan=scan,
        start=start, error=error, categories=[c for c in BILL_CATEGORIES if c[0] != "1400"],
        can_bill=permissions.can(request.user, store, "books.edit"), idem_key=idempotency.new_key(),
        history=audit_trail(store, scan)))
