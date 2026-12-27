"""Pengaturan › Label & struk: the company's print designs, their editors and the printer on this device."""
import json
from types import SimpleNamespace

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import print_layouts
from apps.shops.models import PrintLayout
from apps.shops.permissions import roles

LOGIN = "/login/"
ROLES = roles("print.layouts")
ABOUT = {"label": ("tag", "Ditempel di barang atau rak: nama, ukuran, barcode, harga."),
    "shipping": ("truck", "Ditempel di paket: penerima, kurir, resi, isi paket."),
    "receipt": ("receipt", "Dicetak kasir setelah penjualan.")}


def _summary(row):
    options = row.options
    if row.kind == "label":
        size = f"{options.get('w', 50):g} × {options.get('h', 30):g} mm".replace(".", ",")
        cols = options.get("cols", 1)
        return size + (f", {cols} berjajar" if cols > 1 else "") + (" di A4" if options.get("sheet") == "a4" else "")
    if row.kind == "shipping":
        return print_layouts.PAPERS.get(options.get("paper"), "")
    return f"Kertas {options.get('width', '80')} mm"


@login_required(login_url=LOGIN)
def merchant_print_layouts(request):
    store = _staff_store(request)
    _require_roles(request, store, ROLES)
    rows = list(PrintLayout.objects.filter(store=store))
    groups = []
    for kind, label in PrintLayout.KINDS:
        mine = [row for row in rows if row.kind == kind]
        for row in mine:
            row.summary = _summary(row)
        icon, about = ABOUT[kind]
        groups.append({"kind": kind, "label": label, "icon": icon, "about": about, "rows": mine})
    from apps.catalog.models import Product
    first = Product.objects.filter(store=store, is_active=True).order_by("name").values_list("pk", flat=True).first()
    return render(request, "merchant/print_layouts.html", _merchant_context(request, store, groups=groups,
        test_label=f"{reverse('merchant-product-labels')}?ids={first}" if first else ""))


def _label_samples(store):
    """The company's own longest name, so the design is judged on the hardest label and not on a pretty one."""
    from django.db.models.functions import Length

    from apps.catalog.models import Product
    from apps.catalog.product_labels import Label, build
    ids = list(Product.objects.filter(store=store, is_active=True).order_by(Length("name").desc())
        .values_list("pk", flat=True)[:1]) + list(Product.objects.filter(store=store, is_active=True).order_by("name")
        .values_list("pk", flat=True)[:4])
    labels = build(store, list(dict.fromkeys(ids)))[0][:12]
    return labels or [Label("Sepatu Lari Contoh", "Hitam / 42", "CONTOH-HIT-42", "CONTOH-HIT-42", 459000, 1)]


def _editor(request, store, kind, layout):
    options = print_layouts.clean(kind, layout.options) if layout else print_layouts.default_options(kind)
    start = request.GET.get("ukuran")
    if kind == "label" and layout is None and start in print_layouts.PRESETS:
        options = print_layouts.preset(start)
    context = {"kind": kind, "kind_label": print_layouts.KINDS[kind], "layout": layout, "options": options,
        "is_first": not PrintLayout.objects.filter(store=store, kind=kind).exists()}
    if kind == "label":
        from apps.orders.barcodes import code128_svg, module_count, qr_svg
        from apps.shops.currency import current
        samples = [{"title": f"{s.name} {s.detail}".strip(), "name": s.name, "detail": s.detail, "sku": s.sku,
            "code": s.code, "price": current().format(s.price), "store": store.name, "barcode": str(code128_svg(s.code)),
            "qr": str(qr_svg(s.code)), "modules": module_count(s.code)} for s in _label_samples(store)]
        context["setup"] = {"options": options, "samples": samples, "names": print_layouts.ELEMENTS,
            "presets": {key: print_layouts.preset(key) | {"title": row[0]} for key, row in print_layouts.PRESETS.items()}}
        context |= {"presets": print_layouts.PRESETS, "elements": print_layouts.ELEMENTS}
        return render(request, "merchant/print_label_editor.html", _merchant_context(request, store, **context))
    shows = print_layouts.SHIPPING_SHOWS if kind == "shipping" else print_layouts.RECEIPT_SHOWS
    context |= {"shows": [(key, label, options["show"][key]) for key, label in shows.items()],
        "papers": print_layouts.PAPERS, "widths": print_layouts.RECEIPT_WIDTHS, "sizes": print_layouts.SIZES}
    return render(request, "merchant/print_form_editor.html", _merchant_context(request, store, **context))


def _form_options(kind, post):
    """The options of the shipping and receipt forms, as their fields are named."""
    known = print_layouts.SHIPPING_SHOWS if kind == "shipping" else print_layouts.RECEIPT_SHOWS
    ticked = post.getlist("show")
    options = {key: post.get(key) for key in ("paper", "to_size", "footer", "width", "size", "header") if key in post}
    options |= {key: post.get(key) == "1" for key in ("mask_phone", "auto_print", "drawer", "cut")}
    return options | {"copies": post.get("copies") or 1, "show": {key: key in ticked for key in known}}


def _read_options(kind, post):
    if kind != "label":
        return _form_options(kind, post)
    try:
        return json.loads(post.get("options") or "{}")
    except ValueError as exc:
        raise print_layouts.LayoutError("Desain tidak terbaca. Muat ulang halaman lalu coba lagi.") from exc


def _edit(request, kind, layout=None):
    store = _staff_store(request)
    if request.method == "POST":
        try:
            options = _read_options(kind, request.POST)
            saved = print_layouts.save(store, kind, name=request.POST.get("name"), options=options, layout=layout,
                default=request.POST.get("is_default") == "1", actor=request.user)
        except print_layouts.LayoutError as error:
            messages.error(request, str(error))
            # What was typed comes back, so a refused name does not cost the design.
            try:
                kept = print_layouts.clean(kind, options)
            except (print_layouts.LayoutError, UnboundLocalError):
                kept = layout.options if layout else print_layouts.default_options(kind)
            draft = layout or PrintLayout(store=store, kind=kind)
            draft.name, draft.options = request.POST.get("name", "")[:60], kept
            return _editor(request, store, kind, draft)
        messages.success(request, f"Desain {saved.name} disimpan.")
        return redirect("merchant-print-layouts")
    return _editor(request, store, kind, layout)


@login_required(login_url=LOGIN)
def merchant_print_layout_new(request, kind):
    _require_roles(request, _staff_store(request), ROLES)
    if kind not in print_layouts.KINDS:
        raise Http404
    return _edit(request, kind)


@login_required(login_url=LOGIN)
def merchant_print_layout(request, layout_id):
    store = _staff_store(request)
    _require_roles(request, store, ROLES)
    layout = get_object_or_404(PrintLayout, store=store, pk=layout_id)
    return _edit(request, layout.kind, layout)


@login_required(login_url=LOGIN)
@require_POST
def merchant_print_layout_action(request, layout_id):
    """Jadikan utama, salin, hapus."""
    store = _staff_store(request)
    _require_roles(request, store, ROLES)
    layout = get_object_or_404(PrintLayout, store=store, pk=layout_id)
    action = request.POST.get("action")
    try:
        if action == "delete":
            name = layout.name
            print_layouts.remove(layout, actor=request.user)
            messages.success(request, f"Desain {name} dihapus.")
        elif action == "default":
            print_layouts.save(store, layout.kind, name=layout.name, options=layout.options, layout=layout, default=True,
                actor=request.user)
            messages.success(request, f"{layout.name} sekarang dipakai untuk {layout.get_kind_display().lower()}.")
        elif action == "copy":
            taken = set(PrintLayout.objects.filter(store=store, kind=layout.kind).values_list("name", flat=True))
            name = next(n for n in (f"{layout.name[:46]} (salinan{f' {i}' if i else ''})" for i in range(99)) if n not in taken)
            copied = print_layouts.save(store, layout.kind, name=name, options=layout.options, actor=request.user)
            return redirect("merchant-print-layout", copied.pk)
    except print_layouts.LayoutError as error:
        messages.error(request, str(error))
    return redirect("merchant-print-layouts")


# Preview of the shipping label and the receipt: the real print page, filled with invented data

class _Items(list):
    def all(self):
        return self


def _sample_order():
    items = _Items([SimpleNamespace(name="Sepatu Lari Contoh", variant_name="Hitam / 42", note="", sku="CONTOH-HIT-42", quantity=1),
        SimpleNamespace(name="Kaos Kaki Contoh (3 pasang)", variant_name="", note="Warna campur", sku="CONTOH-KK", quantity=2)])
    return SimpleNamespace(id="c0n70h12-0000", tracking_number="JX1234567890", courier_code="JNE", courier_service_code="REG",
        shipping_service="", pickup_outlet=None, delivery_date=None, delivery_slot_label="", is_cod=True, total=577000,
        weight_grams=1200, weight_kg=1.2, shipping_cost=18000, customer_name="Nama Pembeli Contoh", phone="081234567890",
        full_address="Jl. Contoh Raya No. 12, RT 01/RW 02, Kelurahan Contoh, Kota Bandung, Jawa Barat 40123",
        delivery_notes="Titip di pos satpam", items=items, created_at=timezone.now())


def _sample_sale(store):
    register = SimpleNamespace(code="K1", outlet=SimpleNamespace(name="Outlet Contoh", address="Jl. Contoh Raya No. 12, Bandung",
        phone="022-1234567"))
    invoice = SimpleNamespace(number="INV/CONTOH/0001", seller_is_pkp=True, seller_npwp="0012 3456 7890 1234", seller_name=store.name,
        rounding=0, tax=57180, tax_base=519820, tax_rate=11, store=store)
    sale = SimpleNamespace(number="K1-CONTOH-001", sold_at=timezone.now(), customer=SimpleNamespace(name="Pelanggan Contoh"),
        cashier=SimpleNamespace(get_full_name="Kasir Contoh", username="kasir"), exchanged_from=None, status="paid",
        cart=[{"name": "Sepatu Lari Contoh Hitam / 42", "sku": "CONTOH-HIT-42", "qty": 1, "price": "459000.00", "discount": "0.00", "total": "459000.00"},
            {"name": "Kaos Kaki Contoh (3 pasang)", "sku": "CONTOH-KK", "qty": 2, "price": "59000.00", "discount": "0.00", "total": "118000.00"}],
        discount=0, total=577000, change=23000, token="contoh")
    return {"sale": sale, "invoice": invoice, "register": register, "config": SimpleNamespace(receipt_header="", receipt_footer=""),
        "tenders": [("Tunai", SimpleNamespace(tendered=600000, reference="", method="cash"))]}


@login_required(login_url=LOGIN)
@require_POST
def merchant_print_preview(request, kind):
    store = _staff_store(request)
    _require_roles(request, store, ROLES)
    if kind not in ("shipping", "receipt"):
        raise Http404
    try:
        options = print_layouts.clean(kind, _form_options(kind, request.POST))
    except print_layouts.LayoutError as error:
        return JsonResponse({"error": str(error)}, status=400)
    if kind == "shipping":
        page = render_to_string("merchant/order_labels.html", {"store": store, "orders": [_sample_order()],
            "store_phone": store.support_phone or "081200000000", "paper": options["paper"], "o": options, "embed": True}, request)
    else:
        from apps.orders.barcodes import qr_svg
        page = render_to_string("pos/receipt.html", {"merchant_store": store, "o": options, "embed": True,
            "qr": qr_svg("https://contoh/struk") if options["show"]["qr"] else "", **_sample_sale(store)}, request)
    return HttpResponse(page)
