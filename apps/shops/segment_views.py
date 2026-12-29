"""Back office: customer segments, tags and email broadcasts; storefront: unsubscribe."""
import datetime
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from apps.shops.permissions import can, roles

from . import customer_source, import_templates
from .buyer_privacy import is_erased, mask_address, mask_email, mask_phone
from .dates import local_day
from .models import AuditLog, Customer, EmailBroadcast
from .segments import (
    add_tag,
    broadcast_audience,
    customers_in,
    describe,
    parse,
    queue_broadcast,
    read_unsubscribe,
)

VIEW_ROLES = roles("customers.view")
EDIT_ROLES = roles("customers.edit")
BROADCAST_ROLES = roles("customers.broadcast")


@login_required(login_url="/login/")
def merchant_customers(request):
    from apps.catalog.views import paginate
    from apps.orders.views import _merchant_context, _require_roles, _staff_store

    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)

    # Approval queue actions
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action in ("approve", "approve_all", "block") and request.POST.get("customer_id") or action == "approve_all":
            _require_roles(request, store, EDIT_ROLES)
            if action == "approve_all":
                updated = Customer.objects.filter(store=store, status=Customer.STATUS_PENDING).update(
                    status=Customer.STATUS_ACTIVE)
                messages.success(request, f"{updated} pelanggan disetujui.")
            else:
                customer = get_object_or_404(Customer, id=request.POST["customer_id"], store=store)
                customer.status = Customer.STATUS_ACTIVE if action == "approve" else Customer.STATUS_BLOCKED
                customer.save(update_fields=["status"])
                label = "disetujui" if action == "approve" else "diblokir"
                messages.success(request, f"Pelanggan {customer.name} {label}.")
            return redirect("merchant-customers")

        if action == "sync_customers":
            _require_roles(request, store, EDIT_ROLES)
            from apps.shops.crm import backfill_customers
            count = backfill_customers(store)
            messages.success(request, f"{count} pesanan berhasil dihubungkan ke profil pelanggan.")
            return redirect("merchant-customers")

        if request.POST.get("add_tag"):
            _require_roles(request, store, EDIT_ROLES)
            segment = parse(request.POST)
            changed = add_tag(customers_in(store, segment).order_by("-created_at"), request.POST["add_tag"])
            messages.success(request, f"Tag ditambahkan ke {changed} pelanggan.")
            return redirect(f"{request.path}?{urlencode(segment)}")

    segment = parse(request.GET)
    # Active / blocked customers only in the main list
    # Marketplace buyers wait in the approval queue above; looking for people by where they buy or
    # live must still find them, so those filters (or the switch) include the waiting ones.
    pending_param = request.GET.get("pending")
    include_pending = pending_param == "1" or (pending_param is None and bool(
        segment.get("channel") or segment.get("location")))
    statuses = [Customer.STATUS_ACTIVE, Customer.STATUS_BLOCKED]
    if include_pending:
        statuses.append(Customer.STATUS_PENDING)
    customers = customers_in(store, segment).filter(status__in=statuses).order_by("-created_at")
    pending = Customer.objects.filter(store=store, status=Customer.STATUS_PENDING).select_related(
        "channel_buyer").order_by("-created_at")

    from apps.accounting.views import render_partial
    from apps.orders.models import Order

    from .segments import location_facets, places
    page, page_range, page_query = paginate(request, customers.select_related("channel_buyer", "price_list", "salesperson"), 50)
    where = places(store, list(page.object_list), contacts=can(request.user, store, "customers.contacts"))
    for customer in page.object_list:
        customer.place = where.get(customer.pk, {"where": "", "channels": []})
        customer.origin = customer_source.origin(customer)
        customer.erased = is_erased(customer)
    used = set(Order.objects.filter(store=store, customer__isnull=False).values_list("channel", flat=True))
    used |= set(Customer.objects.filter(store=store, channel_buyer__isnull=False).values_list(
        "channel_buyer__platform", flat=True))
    names = dict(Order.CHANNELS)
    channel_choices = [(c, names.get(c, c)) for c, _ in Order.CHANNELS if c in used]
    tags = sorted({tag for value in Customer.objects.filter(store=store).exclude(tags="")
        .values_list("tags", flat=True) for tag in (t.strip() for t in value.split(",")) if tag})
    return render_partial(request, "merchant/customers.html", "merchant/_customers_list.html",
        _merchant_context(request, store, price_lists=__import__("apps.catalog.models", fromlist=["PriceList"]).PriceList.objects.filter(store=store, is_active=True), channel_choices=channel_choices,
        segment_channels=segment.get("channel", "").split(","), provinces=location_facets(store),
        include_pending=include_pending, sources=customer_source.CHOICES, may_edit=can(request.user, store, "customers.edit"),
        customers=page.object_list, page_obj=page, page_range=page_range, page_query=page_query,
        pending=pending, pending_count=pending.count(),
        segment=segment, segment_label=describe(segment), segment_query=urlencode(segment),
        tags=tags, audience=broadcast_audience(store, segment).count()))


@login_required(login_url="/login/")
def merchant_customer_new(request):
    """Add a customer by hand from the Pelanggan page (a dialog on that page). The same rule as the
    invoice form's quick add: a phone number already on file is that customer, never a duplicate."""
    from apps.orders.views import _require_roles, _staff_store
    from apps.tax.services import normalize_npwp

    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    name = request.POST.get("name", "").strip()[:120]
    if not name:
        messages.error(request, "Nama pelanggan wajib diisi.")
        return redirect("merchant-customers")
    try:
        npwp = normalize_npwp(request.POST.get("npwp", ""))
    except ValueError as error:
        messages.error(request, str(error))
        return redirect("merchant-customers")
    phone = request.POST.get("phone", "").strip()[:30]
    existing = Customer.objects.filter(store=store, phone=phone).first() if phone else None
    if existing:
        messages.info(request, f"Nomor {phone} sudah terdaftar atas nama {existing.name}; profil itu yang dibuka.")
        return redirect("merchant-customer-detail", customer_id=existing.id)
    from apps.catalog.models import PriceList
    days = request.POST.get("payment_terms_days", "").strip()
    list_id = request.POST.get("price_list", "").strip()
    customer = Customer.objects.create(store=store, name=name, phone=phone,
        payment_terms_days=int(days) if days.isdigit() else None,
        price_list=PriceList.objects.filter(store=store, pk=list_id).first() if list_id.isdigit() else None,
        email=request.POST.get("email", "").strip()[:254],
        company_name=request.POST.get("company_name", "").strip()[:160], npwp=npwp,
        address=request.POST.get("address", "").strip(), tags=request.POST.get("tags", "").strip()[:300],
        accepts_marketing=bool(request.POST.get("accepts_marketing")), status=Customer.STATUS_ACTIVE,
        source=Customer.SOURCE_MANUAL)
    AuditLog.objects.create(store=store, actor=request.user, action="customer.created",
        object_type="Customer", object_id=str(customer.pk), details={"name": name, "from": "pelanggan page"})
    messages.success(request, f"Pelanggan {customer.name} ditambahkan.")
    return redirect("merchant-customer-detail", customer_id=customer.id)


@login_required(login_url="/login/")
def merchant_customer_terms(request, customer_id):
    """Selling terms on a customer: payment terms (days) and the price list the invoice form applies."""
    from apps.catalog.models import PriceList
    from apps.orders.views import _require_roles, _staff_store

    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    customer = get_object_or_404(Customer, id=customer_id, store=store)
    before = _terms_snapshot(customer)
    days = request.POST.get("payment_terms_days", "").strip()
    customer.payment_terms_days = int(days) if days.isdigit() else None
    list_id = request.POST.get("price_list", "").strip()
    customer.price_list = PriceList.objects.filter(store=store, pk=list_id).first() if list_id.isdigit() else None
    fields = ["payment_terms_days", "price_list"]
    if "early_pay_percent" in request.POST:
        from apps.tax import early_pay
        from apps.tax.invoice_form_views import _number
        try:
            percent, days = early_pay.clean_terms(_number(request.POST.get("early_pay_percent")),
                int(request.POST["early_pay_days"]) if request.POST.get("early_pay_days", "").strip().isdigit() else None)
        except (early_pay.EarlyPayError, ValueError) as error:
            messages.error(request, str(error) or "Diskon bayar cepat harus berupa angka.")
            return redirect("merchant-customer-detail", customer_id=customer.id)
        customer.early_pay_percent, customer.early_pay_days = percent, days
        fields += ["early_pay_percent", "early_pay_days"]
    if "salesperson" in request.POST:
        from apps.tax.salespeople import find
        customer.salesperson = find(store, request.POST.get("salesperson"))
        fields.append("salesperson")
    if "credit_limit" in request.POST and can(request.user, store, "sales.credit"):
        raw = request.POST.get("credit_limit", "").strip().replace(".", "").replace(",", "")
        if raw and not raw.isdigit():
            messages.error(request, "Batas kredit harus berupa angka.")
            return redirect("merchant-customer-detail", customer_id=customer.id)
        new_limit = Decimal(raw) if raw else None
        from apps.tax import credit_limit as limits
        if limits.needs_approval(store, customer.credit_limit, new_limit, request.user):   # a second person decides
            limits.submit_raise(store, customer, new_limit, request.user)
            messages.info(request, "Kenaikan batas kredit perlu persetujuan orang lain; sudah diajukan di menu "
                "Persetujuan. Ketentuan lainnya disimpan.")
        else:
            customer.credit_limit = new_limit
            fields.append("credit_limit")
    customer.save(update_fields=fields)
    from apps.tax.invoice_rules import describe_changes
    AuditLog.objects.create(store=store, actor=request.user, action="customer.terms_updated",
        object_type="Customer", object_id=str(customer.pk), details={
            "changes": describe_changes(before, _terms_snapshot(customer)),
            "payment_terms_days": customer.payment_terms_days,
            "early_pay": f"{customer.early_pay_percent}/{customer.early_pay_days}" if customer.early_pay_days else "",
            "price_list": customer.price_list.name if customer.price_list else "",
            "salesperson": customer.salesperson.name if customer.salesperson_id else "",
            "credit_limit": str(customer.credit_limit) if customer.credit_limit is not None else ""})
    messages.success(request, "Ketentuan penjualan disimpan.")
    return redirect("merchant-customer-detail", customer_id=customer.id)


def _terms_snapshot(customer):
    """A customer's selling terms as text, compared before and after so the history says what changed."""
    from apps.tax.credit_limit import _shown
    return {"Termin (hari)": str(customer.payment_terms_days) if customer.payment_terms_days is not None else "-",
        "Daftar harga": customer.price_list.name if customer.price_list_id else "-",
        "Bayar cepat": f"{customer.early_pay_percent}%/{customer.early_pay_days} hari" if customer.early_pay_days else "-",
        "Penjual": customer.salesperson.name if customer.salesperson_id else "-",
        "Batas kredit": _shown(customer.credit_limit)}


@login_required(login_url="/login/")
def merchant_customer_tags(request, customer_id):
    from apps.orders.views import _require_roles, _staff_store

    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    customer = get_object_or_404(Customer, id=customer_id, store=store)
    tags = [tag.strip().replace(",", " ")[:40] for tag in request.POST.get("tags", "").split(",")]
    customer.tags = ", ".join(dict.fromkeys(tag for tag in tags if tag))[:300]
    customer.save(update_fields=["tags"])
    messages.success(request, "Tag disimpan.")
    return redirect("merchant-customer-detail", customer_id=customer.id)


@login_required(login_url="/login/")
def merchant_broadcasts(request):
    from apps.orders.views import _merchant_context, _require_roles, _staff_store

    store = _staff_store(request)
    _require_roles(request, store, BROADCAST_ROLES)
    source = request.POST if request.method == "POST" else request.GET
    segment = parse(source)
    audience = broadcast_audience(store, segment).count()
    errors = {}
    subject = (request.POST.get("subject") or "").strip()
    body = (request.POST.get("body") or "").strip()
    if request.method == "POST":
        if not subject:
            errors["subject"] = "Isi judul email."
        if len(body) < 10:
            errors["body"] = "Isi pesan minimal 10 karakter."
        if not audience:
            errors["audience"] = "Tidak ada penerima: segmen ini tidak punya pelanggan yang setuju promo dan punya email."
        if not errors:
            broadcast = queue_broadcast(store, request.user, subject[:150], body, segment)
            AuditLog.objects.create(store=store, actor=request.user, action="broadcast.created",
                object_type="EmailBroadcast", object_id=str(broadcast.id),
                details={"label": subject[:60], "recipients": broadcast.recipients})
            messages.success(request, f"Broadcast masuk antrean untuk {broadcast.recipients} pelanggan. "
                "Email dikirim bertahap dalam beberapa menit.")
            return redirect("merchant-broadcasts")
    return render(request, "merchant/broadcasts.html", _merchant_context(request, store,
        title="Broadcast email", section="broadcasts", segment=segment,
        segment_label=describe(segment), segment_query=urlencode(segment), audience=audience,
        subject=subject, body=body, errors=errors,
        broadcasts=EmailBroadcast.objects.filter(store=store)[:30]))


@login_required(login_url="/login/")
def merchant_store_toggle(request):
    """Toggle storefront open/closed state."""
    from apps.orders.views import _require_roles, _staff_store
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, {"admin", "manager"})
    store.is_open = not store.is_open
    store.save(update_fields=["is_open"])
    from apps.shops.audit import log
    log(store, request.user, "store.opened" if store.is_open else "store.closed", store)
    messages.success(request, "Toko online dibuka kembali. Pembeli bisa memesan." if store.is_open
        else "Toko online ditutup sementara. Pembeli masih bisa melihat katalog, tetapi tidak bisa memesan.")
    return redirect("merchant-online-store")


def customer_unsubscribe(request, token):
    """Storefront: stop promotional email for this customer (one click, then confirm)."""
    data = read_unsubscribe(token)
    if not data or not request.store or data.get("s") != request.store.id:
        raise Http404
    customer = get_object_or_404(Customer, id=data.get("c"), store=request.store)
    done = False
    if request.method == "POST":
        customer.accepts_marketing = False
        customer.save(update_fields=["accepts_marketing"])
        done = True
    return render(request, "storefront/customer_unsubscribe.html", {"customer": customer, "done": done})


@login_required(login_url="/login/")
def merchant_customer_search(request):
    """JSON autocomplete: returns up to 20 customers matching q (name/phone/code/company)."""
    from apps.orders.views import _staff_store
    store = _staff_store(request)
    q = request.GET.get("q", "").strip()
    if len(q) < 2:
        return JsonResponse({"results": []})
    qs = Customer.objects.filter(
        store=store, status__in=["active", "pending"]
    ).filter(
        Q(name__icontains=q) | Q(phone__icontains=q) |
        Q(customer_code__icontains=q) | Q(company_name__icontains=q) |
        Q(email__icontains=q)
    ).order_by("name")[:20]

    # Try to get last shipping address from most recent order
    from apps.orders.models import Order
    from apps.tax.credit_limit import hold_days, hold_text, overdue_hold
    from apps.tax.credit_limit import position as credit_position
    holding = hold_days(store) is not None
    full = can(request.user, store, "customers.contacts")
    phone, email, address = (str, str, str) if full else (mask_phone, mask_email, mask_address)
    results = []
    for c in qs:
        last_order = Order.objects.filter(
            store=store, customer=c
        ).exclude(shipping_address="").exclude(shipping_address="-").order_by("-created_at").first()
        # Only a customer with a limit costs the extra query for what they owe.
        credit = credit_position(c) if c.credit_limit is not None else None
        results.append({
            "id": str(c.id),
            "name": c.name,
            "credit_limit": str(credit.limit) if credit else None,
            "credit_owed": str(credit.owed) if credit else None,
            "credit_hold": hold_text(hold) if holding and (hold := overdue_hold(c)) else "",
            "price_list_id": str(c.price_list_id) if c.price_list_id else "",
            "salesperson_id": str(c.salesperson_id) if c.salesperson_id else "",
            "payment_terms_days": c.payment_terms_days,
            "company_name": c.company_name,
            "phone": phone(c.phone),
            "email": email(c.email),
            "npwp": c.npwp,
            "address": address(c.address or (last_order.shipping_address if last_order else "")),
            "label": f"{c.name}" + (f" ({c.company_name})" if c.company_name else "") +
                     (f" · {phone(c.phone)}" if c.phone else ""),
        })
    return JsonResponse({"results": results})


@login_required(login_url="/login/")
def merchant_customer_duplicates(request):
    """Customers that look like the same person, with one button to merge each group."""
    from apps.orders.views import _merchant_context, _require_roles, _staff_store

    from .customer_merge import MergeError, duplicate_groups, merge_customers

    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    if request.method == "POST":
        try:
            result = merge_customers(store, request.POST.get("primary"),
                request.POST.getlist("merge"), actor=request.user)
        except (MergeError, ValueError) as error:
            messages.error(request, str(error))
        else:
            moved = ", ".join(f"{count} {label.lower()}" for label, count in result["moved"].items())
            messages.success(request, f"{result['removed']} pelanggan digabung" + (f" ({moved} dipindahkan)." if moved else "."))
        return redirect("merchant-customer-duplicates")
    groups = duplicate_groups(store)
    for group in groups:
        for customer in group["customers"]:
            customer.origin = customer_source.origin(customer)
    return render(request, "merchant/customer_duplicates.html", _merchant_context(request, store, groups=groups))


@login_required(login_url="/login/")
def merchant_customers_export(request):
    """The customers on screen (same filters), as Excel or CSV, with where they live and buy."""
    import csv
    import io

    from django.http import HttpResponse

    from apps.orders.views import _require_roles, _staff_store

    from .segments import places

    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    segment = parse(request.GET)
    pending_param = request.GET.get("pending")
    include_pending = pending_param == "1" or (pending_param is None and bool(
        segment.get("channel") or segment.get("location")))
    statuses = [Customer.STATUS_ACTIVE, Customer.STATUS_BLOCKED] + (
        [Customer.STATUS_PENDING] if include_pending else [])
    customers = list(customers_in(store, segment).filter(status__in=statuses)
        .select_related("channel_buyer", "price_list").order_by("-created_at")[:20000])
    full = can(request.user, store, "customers.contacts")
    where = places(store, customers)
    header = ["Nama", "Perusahaan", "Telepon", "Email", "Alamat", "Kota", "Provinsi", "Beli di", "Pesanan",
        "Total belanja", "Terakhir belanja", "Tag", "Setuju promo", "Status",
        "Nomor pelanggan", "NPWP", "Termin (hari)", "Batas kredit", "Daftar harga", "Sumber", "Keterangan sumber",
        "Ditambahkan"]
    rows = []
    for c in customers:
        w = where.get(c.pk, {"city": "", "province": "", "channels": []})
        rows.append([c.name, c.company_name, *((c.phone, c.email, c.address.replace("\n", " ")) if full else
                (mask_phone(c.phone), mask_email(c.email), mask_address(c.address))), w["city"],
            w["province"], ", ".join(label for _, label in w["channels"]), c.order_count,
            float(c.total_spent), local_day(c.last_order_at).isoformat() if c.last_order_at else "", c.tags,
            "Ya" if c.accepts_marketing else "Tidak", c.get_status_display(), c.customer_code, c.npwp,
            c.payment_terms_days if c.payment_terms_days is not None else "",
            float(c.credit_limit) if c.credit_limit is not None else "", c.price_list.name if c.price_list else "",
            (came := customer_source.origin(c))["label"], came["note"], local_day(c.created_at).isoformat()])
    name = f"pelanggan-{store.slug}-{datetime.date.today():%Y%m%d}"
    if request.GET.get("format") == "csv":
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(header)
        writer.writerows(rows)
        response = HttpResponse("\ufeff" + out.getvalue(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{name}.csv"'
        return response
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Pelanggan"
    sheet.append(header)
    for cell in sheet[1]:
        cell.font, cell.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1A66D9")
    for row in rows:
        sheet.append(row)
    sheet.freeze_panes = "A2"
    for letter, width in zip("ABCDEFGHIJKLMNOPQRSTUV", (26, 22, 16, 26, 40, 24, 22, 24, 9, 16, 16, 20, 12, 14, 18, 22, 12, 16, 18,
            18, 28, 13), strict=True):
        sheet.column_dimensions[letter].width = width
    for cell in (*sheet["J"][1:], *sheet["R"][1:]):
        cell.number_format = '"Rp"#,##0'
    sheet.append([])
    sheet.append([f"Filter: {describe(segment)}"])
    out = io.BytesIO()
    book.save(out)
    response = HttpResponse(out.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="{name}.xlsx"'
    return response


@login_required(login_url="/login/")
def merchant_customer_import_template(request):
    """Our template for moving customers in (``import_templates.CUSTOMERS``)."""
    from apps.orders.views import _require_roles, _staff_store
    from apps.shops import import_templates
    from apps.shops.permissions import roles
    template = import_templates.TEMPLATES["customers"]
    _require_roles(request, _staff_store(request), roles(template.permission))
    return import_templates.download(template, as_csv=request.GET.get("format") == "csv")


@login_required(login_url="/login/")
def merchant_customer_import(request):
    """Impor pelanggan (CSV or Excel). The upload is checked and shown row by row, nothing saved; the check screen
    asks again (``action=check``) after each correction and saves everything together (``action=save``)."""
    from apps.accounting import idempotency
    from apps.orders.views import _merchant_context, _require_roles, _staff_store

    from . import customer_import
    from .tabular import read_rows
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    columns = import_templates.CUSTOMERS.columns
    page = {"columns": [(c.title, ("Wajib. " if c.required else "") + c.note) for c in columns]}
    upload = request.FILES.get("file")
    file_name = (request.POST.get("file_name") or (upload.name if upload else ""))[:160]
    options = {"actor": request.user, "may_credit": can(request.user, store, "sales.credit"), "file_name": file_name}
    if request.method == "POST" and request.POST.get("action") in ("check", "save"):
        try:
            rows = _posted_rows(request.FILES.get("rows"))
        except ValueError as error:
            return JsonResponse({"error": str(error)}, status=400)
        results = customer_import.check(store, rows, **options)
        if request.POST["action"] == "check":
            return JsonResponse({"results": results})
        if any(result["status"] == "salah" for result in results):
            return JsonResponse({"error": "Masih ada baris yang perlu diperbaiki. Belum ada yang disimpan.",
                "results": results}, status=400)
        with idempotency.once(store, "customer_import", request.POST.get("idem")) as run:
            if not run.repeat:
                created, updated = customer_import.import_customers(store, customer_import.parse(rows), **options)
                AuditLog.objects.create(store=store, actor=request.user, action="customers.imported",
                    object_type="Customer", object_id="bulk", details={"created": created, "updated": updated,
                        "file": file_name[:100]})
                run.finish("bulk")
                messages.success(request, f"Impor selesai: {created} pelanggan baru, {updated} diperbarui.")
        return JsonResponse({"url": reverse("merchant-customers")})
    if request.method == "POST":
        try:
            if not upload:
                raise ValueError("Pilih file terlebih dahulu.")
            numbers = []
            headers, raw = read_rows(upload, numbers=numbers)
            if "nama" not in headers:
                raise ValueError("Kolom wajib: nama. Gunakan template yang bisa diunduh di halaman ini.")
            rows = customer_import.clean_rows(raw, numbers)
            page.update(import_rows={"rows": rows, "results": customer_import.check(store, rows, **options),
                "columns": [{"key": c.title, "label": LABELS.get(c.title, c.title), "help": c.note,
                    "required": c.required} for c in columns], "file": file_name}, file_name=file_name,
                idem_key=idempotency.new_key())
        except (ValueError, UnicodeDecodeError) as error:
            messages.error(request, str(error))
    return render(request, "merchant/customer_import.html", _merchant_context(request, store, **page))


LABELS = {"nomor_pelanggan": "Nomor", "nama": "Nama", "perusahaan": "Perusahaan", "telepon": "Telepon", "email": "Email",
    "alamat": "Alamat", "npwp": "NPWP", "termin_hari": "Termin (hari)", "batas_kredit": "Batas kredit", "tag": "Tag"}


def _posted_rows(part):
    """The rows of the check screen, sent back as a small JSON file (a form field would stop at Django's 2.5 MB)."""
    import json

    from . import customer_import
    from .tabular import MAX_BYTES
    if part is None or part.size > MAX_BYTES:
        raise ValueError("Daftar pelanggan tidak terkirim. Unggah file sekali lagi.")
    try:
        rows = json.loads(part.read().decode())
        numbers = [int(row["baris"]) for row in rows]
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        raise ValueError("Daftar pelanggan tidak terbaca. Unggah file sekali lagi.") from None
    if not 0 < len(rows) <= 10000:
        raise ValueError("Tidak ada baris untuk disimpan." if not rows else "Maksimal 10.000 baris per impor.")
    return customer_import.clean_rows(rows, numbers)


@login_required(login_url="/login/")
def merchant_customer_update(request, customer_id):
    """Ubah data: name, contact, address, NPWP of one customer (``customer_edit.py``). The dialog asks with fetch, so
    a refusal is shown beside what was typed."""
    from apps.orders.views import _require_roles, _staff_store

    from .customer_edit import CustomerError, update_customer
    if request.method != "POST":
        raise Http404
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    get_object_or_404(Customer, id=customer_id, store=store)
    url = reverse("merchant-customer-detail", args=[customer_id])
    dialog = request.headers.get("X-Requested-With") == "fetch"
    try:
        customer, changed = update_customer(store, customer_id, request.POST, actor=request.user)
    except CustomerError as error:
        if dialog:
            return JsonResponse({"error": str(error)}, status=400)
        messages.error(request, str(error))
        return redirect(url)
    messages.success(request, f"Data {customer.name} disimpan: {', '.join(changed).lower()}." if changed
        else "Tidak ada yang diubah.")
    return JsonResponse({"url": url}) if dialog else redirect(url)
