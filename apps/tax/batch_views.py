"""Buat banyak invoice (``tax/invoice_batch.py``): paste rows from Excel, or bill the same lines to many
customers. "Periksa" shows what will be made; "Buat" plans again from what was typed (the server decides,
never the preview) and makes every invoice or none."""
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils import timezone

from apps.accounting import idempotency
from apps.accounting.models import BankAccount
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.dates import parse_date
from apps.shops.models import AuditLog, Customer
from apps.shops.permissions import can, roles

from . import invoice_batch as batch
from . import sheet_import
from .invoice_form_views import _warehouse, _warehouses
from .services import InvoiceError, vat_for

SCOPE = "invoice_batch"
MODES = (("tempel", "Tempel dari Excel"), ("pelanggan", "Ke banyak pelanggan"))


def _skipped(post):
    """The channels left out of this paste: those the page listed (``channel_key``) but not ticked
    (``channel_on``), else the first check's default (``channel_off``: marketplaces with order files, or without a price in the sheet)."""
    if post.getlist("channel_key"):
        return tuple(sorted(set(post.getlist("channel_key")) - set(post.getlist("channel_on"))))
    return tuple(post.getlist("channel_off"))


def _dates(post):
    """The "Tanggal yang diimpor" range (either end may be empty)."""
    return parse_date(post.get("date_from", "")), parse_date(post.get("date_to", ""))


def _plan(store, post, mode, status_map=None):
    inclusive = post.get("prices_include_tax") == "1"
    if mode == "tempel":
        return batch.parse_paste(store, post.get("rows", ""), inclusive=inclusive, status_map=status_map,
            skip_channels=_skipped(post), dates=_dates(post))
    ids = [value for value in post.getlist("customer[]") if value]
    customers = list(Customer.objects.filter(store=store, pk__in=ids).order_by("name")) if ids else []
    if not customers:
        raise InvoiceError("Centang minimal satu pelanggan.")
    count = len(post.getlist("item[]"))

    def column(name):
        values = post.getlist(name)
        return values + [""] * (count - len(values))
    items = list(zip(column("item[]"), column("qty[]"), column("price[]"), column("line_discount[]"), strict=False))
    if not any((text or "").strip() for text, *_rest in items):
        raise InvoiceError("Isi minimal satu baris barang atau jasa.")
    issued_on = parse_date(post.get("issued_on", "")) or timezone.localdate()
    return batch.for_customers(store, customers, items=items, issued_on=issued_on,
        due_date=parse_date(post.get("due_date", "")), reference=post.get("reference", "").strip(),
        inclusive=inclusive)


@login_required(login_url="/login/")
def merchant_invoice_batch_template(request):
    """The standard sales template (``sales_template.build``): lists from the company's catalog and mitra."""
    from django.http import HttpResponse

    from .sales_template import build
    store = _staff_store(request)
    _require_roles(request, store, roles("sales.edit"))
    response = HttpResponse(build(store),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = 'attachment; filename="template-penjualan.xlsx"'
    return response


@login_required(login_url="/login/")
def merchant_invoice_batch(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("sales.edit"))
    post = request.POST if request.method == "POST" else None
    mode = (post or request.GET).get("cara", "tempel")
    mode = mode if mode in dict(MODES) else "tempel"
    plans, error, file_notes, file_problems = None, "", [], []
    if post is not None and post.get("action") == "upload":
        # A file becomes the pasted rows and is checked like any paste: nothing is written yet.
        post = post.copy()
        upload = request.FILES.get("file")
        try:
            if not upload:
                raise ValueError("Pilih file Excel atau CSV terlebih dahulu.")
            post["rows"], file_notes = sheet_import.invoice_rows(store, upload)
            post["action"], mode = "preview", "tempel"
        except ValueError as exc:
            # Rows to fix are listed on the page, one per line (a toast cannot hold a hundred rows).
            file_problems = getattr(exc, "problems", None) or []
            if not file_problems:
                messages.error(request, str(exc))
            post = None
    may_override = can(request.user, store, "sales.credit")
    from apps.channels import status_choice
    status_map = status_choice.saved(request.user, store, status_choice.SHEET_KIND)
    if post is not None:
        posted = status_choice.from_post(post, status_choice.SHEET_KIND)
        status_choice.remember(request.user, store, status_choice.SHEET_KIND, posted)
        status_map.update(posted)
    if post is not None and post.get("action") == "aliases":
        # Unknown SKUs matched to catalog items (remembered for this and every later file) or added as new
        # products, then checked again. A row with a catalog SKU is matched; its new-product boxes are ignored.
        numbers = [n for n in range(500) if f"alias_from_{n}" in post]
        pairs = [(post.get(f"alias_from_{n}", ""), post.get(f"alias_to_{n}", "")) for n in numbers]
        matched = {code.lower() for code, target in pairs if target.strip()}
        # A model's sizes made as one product (M2602 with sizes 36-41): its codes are not added one by one too.
        groups, grouped = [], set()
        for n in range(200):
            if f"grp_codes_{n}" not in post or not post.get(f"grp_name_{n}", "").strip():
                continue
            codes = [c for c in post.get(f"grp_codes_{n}", "").split("|") if c and c.lower() not in matched]
            for found in batch.size_groups(codes):
                groups.append((found["parent"], found["sizes"], post.get(f"grp_name_{n}", ""),
                    post.get(f"grp_price_{n}", ""), post.get(f"grp_cost_{n}", "")))
                grouped |= {code.lower() for _size, code in found["sizes"]}
        new = [(post.get(f"alias_from_{n}", ""), post.get(f"new_name_{n}", ""), post.get(f"new_price_{n}", ""),
            post.get(f"new_cost_{n}", "")) for n in numbers if not post.get(f"alias_to_{n}", "").strip()
            and post.get(f"alias_from_{n}", "").lower() not in grouped]
        try:
            if (groups or any(name.strip() for _code, name, *_rest in new)) and not can(request.user, store,
                    "catalog.edit"):
                raise InvoiceError("Anda belum boleh menambah produk; minta admin menambahkannya di Produk.")
            with transaction.atomic():      # matches and new products are saved together, or none
                saved = batch.save_aliases(store, pairs, actor=request.user)
                made = batch.add_sized_products(store, groups, actor=request.user)
                made += batch.add_products(store, new, actor=request.user)
            if saved:
                messages.success(request, f"{saved} SKU dicocokkan dan diingat untuk file berikutnya.")
            if made:
                messages.success(request, f"{len(made)} produk baru ditambahkan: "
                    + ", ".join(p.sku for p in made[:8]) + (" dan lainnya." if len(made) > 8 else ".")
                    + " Stoknya 0: terima barang dulu, atau izinkan stok minus.")
        except InvoiceError as exc:
            messages.error(request, str(exc))
        post = post.copy()
        post["action"] = "preview"
    stock, unknown, channel_rows = None, [], []
    if post is not None and mode == "tempel" and "channels_seen" not in post and post.get("rows"):
        # First check of this paste: a marketplace whose order files the company imports, or whose rows carry no
        # price, starts unticked, so its sales come once, from those files (with their real price, fees and payout).
        try:
            first = batch.parse_paste(store, post.get("rows", ""), status_map=status_map)
            off = [row["key"] for row in batch.channels_in(store, first) if row["leave_out"]]
        except InvoiceError:
            off = []
        if off:
            post = post.copy()
            post.setlist("channel_off", off)
            post["channels_seen"] = "1"
            if post.get("action") in ("create", "create_ready"):
                post["action"] = "preview"     # show what was left out before anything is made
    if post is not None:
        try:
            plans = _plan(store, post, mode, status_map)
            if mode == "tempel":
                channel_rows = batch.channels_in(store, plans)
                off = set(_skipped(post))
                for row in channel_rows:
                    row["on"] = row["key"] not in off
            warehouse = _warehouse(store, post.get("warehouse"))
            stock = batch.stock_check(store, plans, actor=request.user, warehouse=warehouse)
            unknown = batch.unknown_rows(store, plans)
            if post.get("action") == "create_ready":
                batch.leave_bad(plans)      # "Buat yang siap": the orders to fix wait for the next upload
        except InvoiceError as exc:
            error = str(exc)
        if plans is not None and not error and post.get("action") in ("create", "create_ready"):
            idem = post.get("idem", "")
            earlier = idempotency.claim(store, SCOPE, idem)
            if earlier is not None:
                messages.info(request, "Invoice ini sudah dibuat.")
                return redirect("merchant-sales-invoices")
            override = post.get("credit_override") == "1" and may_override
            big = sum(1 for p in plans if not p.existing) > batch.DIRECT_LIMIT
            try:
                if big and mode != "tempel":
                    raise InvoiceError(f"Pilih paling banyak {batch.DIRECT_LIMIT} pelanggan sekali buat.")
                if big:
                    # Too many for one request (60 s): the worker makes them in chunks; the person watches progress.
                    job = batch.queue(store, post.get("rows", ""), plans, actor=request.user, options={
                        "inclusive": post.get("prices_include_tax") == "1", "status_map": status_map,
                        "credit_check": not override, "warehouse": post.get("warehouse") or None,
                        "skip_channels": list(_skipped(post)),
                        "dates": [d.isoformat() if d else None for d in _dates(post)],
                        "skip_bad": post.get("action") == "create_ready",
                        "cost_account": post.get("cost_account") or None,
                        "paid_account": post.get("paid_account") or None,
                        "show_in_orders": post.get("show_in_orders") == "1"})
                    idempotency.finish(store, SCOPE, idem, job.pk)
                    return redirect("merchant-invoice-batch-job", job.pk)
                samples = []
                created = batch.create_all(store, plans, actor=request.user, warehouse=warehouse,
                    credit_check=not override, cost_account=_cost_account(store, post.get("cost_account")),
                    paid_account=_cost_account(store, post.get("paid_account")), samples=samples,
                    show_in_orders=post.get("show_in_orders") == "1")
            except InvoiceError as exc:
                idempotency.release(store, SCOPE, idem)
                error = str(exc)
            else:
                idempotency.finish(store, SCOPE, idem, created[-1].pk if created else samples[-1].pk)
                AuditLog.objects.bulk_create(AuditLog(store=store, actor=request.user, action="invoice.created",
                    object_type="Invoice", object_id=str(invoice.pk), details={"number": invoice.number,
                        "total": str(invoice.total), "mode": "batch"}) for invoice in created)
                if created:
                    first, last = created[0].number, created[-1].number
                    messages.success(request, f"{len(created)} invoice dibuat: {first}" + (f" sampai {last}."
                        if len(created) > 1 else "."))
                if samples:
                    messages.success(request, f"{len(samples)} sampel dicatat sebagai Penyesuaian stok (stok keluar, "
                        f"biaya sampel & promosi): {', '.join(s.number for s in samples[:5])}"
                        + (" dan lainnya." if len(samples) > 5 else "."))
                return redirect("merchant-sales-invoices")
        if error:
            messages.error(request, error)
    customers = list(Customer.objects.filter(store=store).exclude(status="blocked").order_by("name")
        .values("id", "name", "company_name", "phone", "payment_terms_days")[:3000])
    from apps.catalog.models import Product
    products = Product.objects.filter(store=store, is_active=True).exclude(sku="").order_by("name").values_list(
        "sku", "name", "price")[:3000]
    chosen = set(post.getlist("customer[]")) if post is not None else set()
    lines = [{"item": i, "qty": q, "price": p, "discount": d} for i, q, p, d in zip(
        post.getlist("item[]"), post.getlist("qty[]"), post.getlist("price[]"), post.getlist("line_discount[]"),
        strict=False)] if post is not None and mode == "pelanggan" else []
    price_rows = batch.price_rows(plans or [])
    return render(request, "merchant/invoice_batch.html", _merchant_context(request, store,
        modes=MODES, mode=mode, plans=plans, file_notes=file_notes, file_problems=file_problems, summary=batch.summary(plans) if plans else None,
        channel_rows=channel_rows, skipped_channel=batch.SKIPPED_CHANNEL, from_order_file=batch.FROM_ORDER_FILE,
        stock=stock, unknown=unknown, catalog_codes=batch.catalog_codes(store) if unknown else [],
        may_add_products=can(request.user, store, "catalog.edit"), price_rows=price_rows, mitra_missing=sum(1 for r in price_rows if r["mitra_missing"]),
        size_groups=batch.size_groups([u["code"] for u in unknown]) if unknown else [],
        out_of_range=batch.OUT_OF_RANGE, left_to_fix=batch.LEFT_TO_FIX,
        status_rows=status_choice.table(status_choice.SHEET_KIND, batch.statuses_in((post or {}).get("rows", "")),
            status_map) if post is not None and mode == "tempel" else [],
        status_choices=status_choice.SHEET,
        columns=batch.COLUMNS, customers=customers, chosen=chosen, products=products,
        lines=lines or [{"item": "", "qty": "1", "price": "", "discount": ""}] * 2,
        post=post or {}, idem_key=idempotency.new_key(), warehouses=_warehouses(store),
        is_pkp=bool(vat_for(store, Decimal(100))[1]), may_override_credit=may_override,
        today=timezone.localdate().isoformat(), max_invoices=batch.MAX_JOB, direct_limit=batch.DIRECT_LIMIT,
        cost_accounts=BankAccount.objects.filter(store=store, is_active=True).order_by("account__code")))


def _cost_account(store, value):
    """The money account the courier was paid from; None (the main cash account) when not chosen."""
    if not (value or "").isdigit():
        return None
    return BankAccount.objects.filter(store=store, is_active=True, pk=value).first()


@login_required(login_url="/login/")
def merchant_invoice_batch_job(request, job_id):
    """Progress of a large run the worker makes in chunks; the page refreshes itself until it ends."""
    from django.shortcuts import get_object_or_404

    from .models import InvoiceBatchJob
    store = _staff_store(request)
    _require_roles(request, store, roles("sales.edit"))
    job = get_object_or_404(InvoiceBatchJob, pk=job_id, store=store)
    template = "merchant/_invoice_batch_job.html" if request.headers.get("HX-Request") else \
        "merchant/invoice_batch_job.html"
    return render(request, template, _merchant_context(request, store, job=job,
        running=job.status in (InvoiceBatchJob.QUEUED, InvoiceBatchJob.RUNNING)))
