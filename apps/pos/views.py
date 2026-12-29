"""Kasir (POS) pages. Logic lives in pos/services.py.

Two front doors reach the same registers and shifts. ``/books/pos/`` is the owner's control panel
(inside the back office: create registers, outlet settings, see every shift) and stays restricted to
roles that manage the store. ``/kasir/`` is the outlet's own app: its own sign-in, no back-office
chrome at any step, so a tablet left open at the counter never shows the books. Both post to the same
endpoints (``merchant_pos_open``, ``merchant_pos_sell``, ``merchant_pos_shift``), which is what keeps
them one system rather than two."""
import csv
import json
from datetime import timedelta
from decimal import Decimal
from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.accounting import bank, idempotency
from apps.accounting import reports as period_tools
from apps.catalog.models import Product, ProductVariant, Warehouse
from apps.integrations.whatsapp import msisdn
from apps.orders.forms import MerchantLoginForm
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import permissions, sites
from apps.shops.audit import log as audit_log
from apps.shops.audit import trail as audit_trail
from apps.shops.auth import sign_out
from apps.shops.currency import angka
from apps.shops.dates import parse_date
from apps.shops.models import Customer
from apps.shops.permissions import roles
from apps.tax.pricing import list_prices
from apps.tax.services import tax_profile

from . import services as pos
from .hosts import pos_url
from .models import PosRegister, PosSale, PosShift, PosTender

LOGIN = "/login/"
SELL_ROLES = roles("pos.sell")
SHIFT_ROLES = roles("pos.shift")
SETTINGS_ROLES = roles("pos.settings")
APPROVE_ROLES = roles("pos.shift_approve")
VIEW_ROLES = SELL_ROLES | SHIFT_ROLES | SETTINGS_ROLES | APPROVE_ROLES
# Who may open the admin control panel (/books/pos/): the roles that manage registers, not a plain
# cashier or ops hand whose job is only to sell. They reach everything through /kasir/ instead.
ADMIN_ROLES = SETTINGS_ROLES | APPROVE_ROLES


def _register(request, store, register_id):
    """The register, only when this person may serve it (a cashier is pinned to one outlet)."""
    register = pos.registers_for(store, request.user).filter(pk=register_id).first()
    if register is None:
        raise Http404
    return register


def _account(store, value):
    return bank.BankAccount.objects.filter(store=store, pk=value, is_active=True).first() if value else None


@login_required(login_url=LOGIN)
def merchant_pos(request):
    store = _staff_store(request)
    _require_roles(request, store, ADMIN_ROLES)
    registers = list(pos.registers_for(store, request.user))
    open_shifts = {shift.register_id: shift for shift in PosShift.objects.filter(register__in=registers,
        status=PosShift.OPEN).select_related("opened_by")}
    rows = []
    for register in registers:
        shift = open_shifts.get(register.id)
        rows.append({"register": register, "shift": shift, "balance": pos.drawer_balance(register),
            "summary": pos.shift_summary(shift) if shift else None})
    drawers = {register.cash_account_id for register in registers}
    shifts = PosShift.objects.filter(register__in=registers, status=PosShift.CLOSED).select_related(
        "register__outlet", "closed_by")[:30]
    return render(request, "merchant/pos.html", _merchant_context(request, store, rows=rows, shifts=shifts,
        outlets=sites.warehouses(request.user, store).filter(is_active=True, is_outlet=True),
        receipt_layouts=store.print_layouts.filter(kind="receipt"), can_design=permissions.can(request.user, store, "print.layouts"),
        outlet_settings=[pos.settings_for(outlet) for outlet in {row["register"].outlet for row in rows}],
        rounding_choices=pos.PosOutletSettings.ROUNDING,
        accounts=[a for a in bank.bank_accounts(store) if a.id not in drawers],
        **_cashier_context(request, store),
        can_settings=permissions.can(request.user, store, "pos.settings"),
        can_shift=permissions.can(request.user, store, "pos.shift"),
        can_sell=permissions.can(request.user, store, "pos.sell")))


REPORT_PRESETS = [("today", "Hari ini"), ("this_month", "Bulan ini"), ("last_month", "Bulan lalu"),
    ("this_quarter", "Kuartal ini"), ("this_year", "Tahun ini"), ("last_year", "Tahun lalu")]


@login_required(login_url=LOGIN)
def merchant_pos_outlet_report(request):
    """Penjualan per outlet: all outlets together, side by side, per cashier (``outlet_report.build``)."""
    from . import outlet_report
    store = _staff_store(request)
    _require_roles(request, store, ADMIN_ROLES)
    today = timezone.localdate()
    preset = request.GET.get("period", "this_month")
    start, end = parse_date(request.GET.get("start", "")), parse_date(request.GET.get("end", ""))
    if start and end:
        start, end, preset = min(start, end), max(start, end), "custom"
        start = max(start, end - timedelta(days=366))
    elif preset == "today":
        start = end = today
    else:
        start, end, _label = period_tools.period(preset, today)
        end = min(end, today)                    # a month still running is compared with as many days before it
    report = outlet_report.build(store, request.user, start, end)
    if request.GET.get("format") == "csv":
        return _outlet_report_csv(report)
    return render(request, "merchant/pos_outlet_report.html", _merchant_context(request, store, report=report,
        presets=REPORT_PRESETS, preset=preset, start=start, end=end,
        # The dashboard adds up every site, so a person limited to some of them gets no link to it.
        can_analyse=sites.allowed(request.user, store) is None and permissions.can(request.user, store, "reports.view")))


def _outlet_report_csv(report):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="penjualan-per-outlet-{report["start"]}-{report["end"]}.csv"')
    writer = csv.writer(response)
    writer.writerow(["Kelompok", "Nama", "Struk", "Tukar", "Penjualan", "Retur", "Bersih", "Rata-rata per struk", "Diskon",
        "Struk harga khusus", "Nilai harga khusus", "Struk dibatalkan", "Nilai dibatalkan", "Kas kurang", "Kas lebih"])
    for group, rows in (("Outlet", report["outlets"]), ("Kasir", report["cashiers"]), ("Jumlah", [report["total"]])):
        for r in rows:
            writer.writerow([group, r["name"], r["count"], r["swaps"], r["sold"], r["returned"], r["net"], r["average"],
                r["discount"], r["special_count"], r["special"], r["voids"], r["voided"], r["short"], r["over"]])
    return response


def _cashier_context(request, store):
    """Kasir per outlet, for the owner or an every-site admin (the people who manage staff)."""
    from apps.shops.staff_views import _can_manage
    from apps.shops.tenancy import platform_url

    from . import cashiers
    if not _can_manage(request, store):
        return {"can_staff": False}
    rows, loose = cashiers.by_outlet(store)
    return {"can_staff": True, "cashier_rows": rows, "loose_cashiers": loose, "kasir_url": platform_url("/kasir/"),
        "cashier_invite": request.session.pop("pos_cashier_invite", None)}


@login_required(login_url=LOGIN)
@require_POST
def merchant_pos_cashier_new(request):
    """+ Kasir on an outlet: the account and its outlet in one step (the Staf page does the same)."""
    from apps.shops.staff_views import _can_manage, invite_link, sign_in_url

    from . import cashiers
    store = _staff_store(request)
    if not _can_manage(request, store):
        raise Http404
    try:
        member, _created = cashiers.add_cashier(store, name=request.POST.get("name", ""),
            contact=request.POST.get("contact", ""), outlet=request.POST.get("outlet"),
            password=request.POST.get("password", ""), actor=request.user)
    except cashiers.CashierError as error:
        messages.error(request, str(error))
        return redirect(reverse("merchant-pos") + "#kasir")
    name, login_name = member.user.get_full_name() or member.user.username, member.user.username
    if member.user.has_usable_password():
        messages.success(request, f"{name} kasir di {member.outlet.name}. Ia masuk di {sign_in_url('cashier')} "
            f"dengan {login_name}" + (" dan kata sandi yang Anda buat." if request.POST.get("password") else
            " dan kata sandinya sendiri."))
    else:
        request.session["pos_cashier_invite"] = {"name": name, "outlet": member.outlet.name,
            "link": invite_link(member.user), "contact": login_name, "email": "@" in login_name}
        messages.success(request, f"{name} kasir di {member.outlet.name}. Kirim link undangannya.")
    return redirect(reverse("merchant-pos") + "#kasir")


@login_required(login_url=LOGIN)
@require_POST
def merchant_pos_register_new(request):
    store = _staff_store(request)
    _require_roles(request, store, SETTINGS_ROLES)
    outlet = sites.warehouses(request.user, store).filter(pk=request.POST.get("outlet") or 0).first()
    try:
        register = pos.create_register(store, outlet=outlet, code=request.POST.get("code"),
            name=request.POST.get("name", ""), actor=request.user)
    except pos.PosError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"Register {register.code} dibuat dengan akun kas {register.cash_account.name}.")
    return redirect("merchant-pos")


@login_required(login_url=LOGIN)
@require_POST
def merchant_pos_settings(request, outlet_id):
    store = _staff_store(request)
    _require_roles(request, store, SETTINGS_ROLES)
    outlet = get_object_or_404(Warehouse, store=store, pk=outlet_id, is_outlet=True)
    try:
        pos.update_settings(outlet, prices_include_tax=request.POST.get("prices_include_tax") == "1",
            rounding_step=request.POST.get("rounding_step"), max_discount_pct=request.POST.get("max_discount_pct"),
            receipt_header=request.POST.get("receipt_header", ""), receipt_footer=request.POST.get("receipt_footer", ""),
            customer_prices=request.POST.get("customer_prices") == "1",
            receipt_layout=request.POST.get("receipt_layout"), actor=request.user)
    except pos.PosError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"Pengaturan kasir {outlet.name} disimpan.")
    return redirect("merchant-pos")


@login_required(login_url=LOGIN)
@require_POST
def merchant_pos_open(request, register_id):
    store = _staff_store(request)
    _require_roles(request, store, SHIFT_ROLES)
    register = _register(request, store, register_id)
    try:
        pos.open_shift(register, opening_float=bank.parse_amount(request.POST.get("opening_float") or "0") or 0,
            actor=request.user, fund_from=_account(store, request.POST.get("fund_from")))
    except pos.PosError as error:
        messages.error(request, str(error))
        return redirect("merchant-pos")
    return redirect("merchant-pos-sell", register.pk)


@login_required(login_url=LOGIN)
def merchant_pos_sell(request, register_id):
    """The register screen (GET) and ringing up one receipt (POST, JSON in and out)."""
    store = _staff_store(request)
    _require_roles(request, store, SELL_ROLES)
    register = _register(request, store, register_id)
    if request.method == "POST":
        return _ring_up(request, store, register)
    shift = pos.open_shift_of(register)
    if shift is None:
        messages.error(request, "Buka shift kasir lebih dulu.")
        return redirect("merchant-pos")
    config, drawers = pos.settings_for(register.outlet), set(PosRegister.objects.filter(store=store).values_list(
        "cash_account_id", flat=True))
    profile = tax_profile(store)
    summary = pos.shift_summary(shift)
    setup = {"at": timezone.now().timestamp(), "register": register.pk, "shift": shift.pk, "count": summary["count"], "total": float(summary["total"]), "cashier": request.user.get_full_name() or request.user.username,
        "canDrop": permissions.can(request.user, store, "pos.refund"),
        "products": pos.catalog(store, register.outlet), "rounding": config.rounding_step,
        "inclusive": bool(config.prices_include_tax), "taxRate": float(store.tax_rate if profile.is_pkp else 0),
        "maxDiscount": float(config.max_discount_pct), "print": _print_setup(store, config),
        "override": permissions.can(request.user, store, "pos.discount_override"),
        "accounts": [{"id": a.id, "name": a.name} for a in bank.bank_accounts(store) if a.id not in drawers]}
    return render(request, "merchant/pos_sell.html", {"merchant_store": store, "register": register, "shift": shift,
        "setup": setup, "summary": summary})


def _print_setup(store, config):
    """What the selling screen needs to print by itself, with or without a connection."""
    from apps.shops import print_layouts
    options = print_layouts.for_print(store, "receipt", config.receipt_layout_id).options
    return {key: options[key] for key in ("width", "copies", "cut", "drawer")} | {"auto": options["auto_print"]}


def _cart_lines(store, posted):
    """The screen's cart as service lines: ``id`` is a product pk, or ``"v<pk>"`` for one size."""
    ids = [str(line["id"]) for line in posted]
    products = Product.objects.filter(store=store).in_bulk([int(i) for i in ids if not i.startswith("v")])
    variants = ProductVariant.objects.filter(product__store=store).select_related("product").in_bulk(
        [int(i[1:]) for i in ids if i.startswith("v")])
    lines = []
    for raw, key in zip(posted, ids):
        sized = key.startswith("v")
        lines.append({"product": None if sized else products.get(int(key)),
            "variant": variants.get(int(key[1:])) if sized else None, "qty": raw.get("qty"),
            "unit_price": raw.get("price"), "discount": raw.get("discount")})
        if sized and lines[-1]["variant"] is None:
            raise ValueError("unknown variant")
    return lines


def _offline_note(data):
    """``offline``: ``{"at", "by"}`` of a receipt rung up while the connection was down and sent afterwards. It is
    booked when it arrives, in the shift that is open then; the note keeps when and by whom it was sold."""
    offline = data.get("offline")
    if not isinstance(offline, dict):
        return ""
    sold = parse_datetime(str(offline.get("at") or ""))
    when = f" {timezone.localtime(sold):%d/%m/%Y %H.%M}" if sold and timezone.is_aware(sold) else ""
    by = str(offline.get("by") or "").strip()[:80]
    return f"Dijual saat offline{when}" + (f" oleh {by}" if by else "")


def _drop_offline(request, store, register, data):
    """A manager gives up on a receipt kept on the tablet that cannot be booked (goods never handed over, money
    given back). Nothing was booked, so nothing is reversed: the log keeps what it was."""
    if not permissions.can(request.user, store, "pos.refund"):
        return JsonResponse({"error": "Hanya manajer yang bisa menghapus struk tertunda."}, status=403)
    reason = str(data.get("reason") or "").strip()
    if len(reason) < 5:
        return JsonResponse({"error": "Tulis alasannya (minimal 5 huruf)."}, status=400)
    key = str(data.get("drop") or "")[:64]
    if PosSale.objects.filter(store=store, idem_key=key).exists():
        return JsonResponse({"dropped": False})        # it did arrive: the sale stands, the tablet may forget its copy
    audit_log(store, request.user, "pos.offline_dropped", register, key=key, total=str(data.get("total") or "")[:20],
        items=str(data.get("items") or "")[:500], reason=reason[:300], note=_offline_note(data))
    return JsonResponse({"dropped": True})


def _ring_up(request, store, register):
    try:
        data = json.loads(request.body or b"{}")
        if data.get("drop"):
            return _drop_offline(request, store, register, data)
        lines = _cart_lines(store, data.get("lines", []))
        tenders = [{"method": t.get("method"), "amount": t.get("amount"), "reference": t.get("reference", ""),
            "bank_account": _account(store, t.get("account"))} for t in data.get("tenders", [])]
        customer = Customer.objects.filter(store=store, pk=data["customer"]).first() if data.get("customer") else None
    except (ValueError, TypeError, KeyError, AttributeError, ValidationError):
        return JsonResponse({"error": "Data transaksi tidak terbaca."}, status=400)
    try:
        sale = pos.sell(register, cashier=request.user, lines=lines, tenders=tenders, customer=customer,
            buyer_name=str(data.get("buyer") or ""), ticket_discount=data.get("discount") or 0,
            note=_offline_note(data) or str(data.get("note") or ""), idem_key=str(data.get("idem") or ""),
            phone=str(data.get("phone") or ""))
    except pos.PosError as error:
        return JsonResponse({"error": str(error)}, status=400)
    return JsonResponse({"at": timezone.now().timestamp(), "number": sale.number, "total": float(sale.total), "change": float(sale.change),
        "receipt": reverse("merchant-pos-receipt", args=[sale.pk]), "whatsapp": _whatsapp_link(request, sale),
        "products": pos.catalog(store, register.outlet)})


def _whatsapp_link(request, sale):
    """Opens WhatsApp with the buyer's e-receipt ready to send; empty when the buyer has no usable number."""
    number = msisdn(sale.customer.phone) if sale.customer else ""
    if not number:
        return ""
    link = request.build_absolute_uri(reverse("pos-receipt-public", args=[sale.token]))
    text = f"Halo {sale.customer.name}, terima kasih sudah berbelanja di {sale.store.name}. " \
        f"Struk {sale.number} sebesar {pos.rp(sale.total)}: {link}"
    return f"https://wa.me/{number}?text={quote(text)}"


@login_required(login_url=LOGIN)
def merchant_pos_customers(request, register_id):
    """JSON for the payment sheet: customers matching what the cashier typed, or with ``?harga=<customer>`` what that
    customer pays per item when the outlet uses customer price lists."""
    store = _staff_store(request)
    _require_roles(request, store, SELL_ROLES)
    outlet = _register(request, store, register_id).outlet
    if request.GET.get("harga"):
        try:
            customer = Customer.objects.filter(store=store, pk=request.GET["harga"]).first()
        except ValidationError:
            raise Http404 from None
        price_list = pos.price_list_for(outlet, customer)
        return JsonResponse({"prices": {k: float(v) for k, v in list_prices(price_list).items()} if price_list else {}})
    return JsonResponse({"customers": pos.find_customers(store, request.GET.get("q", ""), outlet=outlet)})


def pos_worker(request):
    """The service worker that keeps the selling screen on the tablet, so it still opens without a connection.
    Served from ``/kasir/`` (the cashier host has it) and allowed to cover the selling pages."""
    from django.contrib.staticfiles import finders
    from django.contrib.staticfiles.storage import staticfiles_storage
    try:
        with staticfiles_storage.open("js/pos-sw.js") as script:
            body = script.read()
    except (OSError, NotImplementedError):              # before collectstatic (development, tests)
        with open(finders.find("js/pos-sw.js"), "rb") as script:
            body = script.read()
    return HttpResponse(body, content_type="text/javascript; charset=utf-8",
        headers={"Service-Worker-Allowed": "/books/pos/", "Cache-Control": "no-cache"})


@login_required(login_url=LOGIN)
def merchant_pos_shift(request, shift_id):
    """One shift: its sales, tenders and cash (the Z report), and the close form while it is open."""
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    shift = get_object_or_404(PosShift.objects.select_related("register__outlet", "register__cash_account",
        "opened_by", "closed_by"), pk=shift_id, register__store=store)
    register = _register(request, store, shift.register_id)
    if request.method == "POST":
        _require_roles(request, store, SHIFT_ROLES)
        try:
            pos.close_shift(shift, counted_cash=bank.parse_amount(request.POST.get("counted_cash") or "") or 0,
                keep_float=bank.parse_amount(request.POST.get("keep_float") or "0") or 0,
                deposit_to=_account(store, request.POST.get("deposit_to")), note=request.POST.get("note", ""),
                actor=request.user)
        except pos.PosError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, "Shift ditutup.")
        return redirect("merchant-pos-shift", shift.pk)
    drawers = set(PosRegister.objects.filter(store=store).values_list("cash_account_id", flat=True))
    return render(request, "merchant/pos_shift.html", _merchant_context(request, store, shift=shift, register=register,
        summary=pos.shift_summary(shift), sales=shift.sales.select_related("cashier", "invoice").prefetch_related("tenders"),
        accounts=[a for a in bank.bank_accounts(store) if a.id not in drawers],
        can_shift=permissions.can(request.user, store, "pos.shift"),
        can_void=permissions.can(request.user, store, "pos.void"),
        can_refund=permissions.can(request.user, store, "pos.refund"),
        history=audit_trail(store, shift), idem_key=idempotency.new_key()))


@login_required(login_url=LOGIN)
@require_POST
def merchant_pos_paid_out(request, shift_id):
    store = _staff_store(request)
    _require_roles(request, store, SHIFT_ROLES)
    shift = get_object_or_404(PosShift, pk=shift_id, register__store=store)
    with idempotency.once(store, "pos_paid_out", request.POST.get("idem")) as run:
        if run.repeat:
            return redirect("merchant-pos-shift", shift.pk)
        try:
            pos.record_paid_out(shift, amount=bank.parse_amount(request.POST.get("amount") or "0") or 0,
                reason=request.POST.get("reason", ""), category=request.POST.get("category", "6900"),
                actor=request.user)
        except pos.PosError as error:
            messages.error(request, str(error))
        else:
            run.finish("out")
            messages.success(request, "Kas keluar dicatat.")
    return redirect("merchant-pos-shift", shift.pk)


@login_required(login_url=LOGIN)
@require_POST
def merchant_pos_paid_in(request, shift_id):
    store = _staff_store(request)
    _require_roles(request, store, roles("pos.refund"))
    shift = get_object_or_404(PosShift, pk=shift_id, register__store=store)
    with idempotency.once(store, "pos_paid_in", request.POST.get("idem")) as run:
        if run.repeat:
            return redirect("merchant-pos-shift", shift.pk)
        try:
            pos.record_paid_in(shift, amount=bank.parse_amount(request.POST.get("amount") or "0") or 0,
                fund_from=_account(store, request.POST.get("fund_from")), reason=request.POST.get("reason", ""),
                actor=request.user)
        except pos.PosError as error:
            messages.error(request, str(error))
        else:
            run.finish("in")
            messages.success(request, "Kas masuk dicatat.")
    return redirect("merchant-pos-shift", shift.pk)


def _receipt_context(store, sale):
    from apps.orders.barcodes import qr_svg
    from apps.shops import print_layouts
    config = pos.settings_for(sale.register.outlet)
    options = print_layouts.for_print(store, "receipt", config.receipt_layout_id).options
    tenders = list(sale.tenders.all())
    return {"merchant_store": store, "o": options,
        "qr": qr_svg(pos_url(reverse("pos-receipt-public", args=[sale.token]))) if options["show"]["qr"] and sale.token else "",
        # The drawer opens for cash only: a card or QRIS sale leaves it shut.
        "open_drawer": options["drawer"] and sale.status == PosSale.PAID and any(t.method == PosTender.CASH for t in tenders), "sale": sale, "invoice": sale.invoice, "register": sale.register,
        "config": config, "profile": tax_profile(store),
        "tenders": [(dict(PosTender.METHODS)[t.method], t) for t in tenders]}


@login_required(login_url=LOGIN)
def merchant_pos_receipt(request, sale_id):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    sale = get_object_or_404(PosSale.objects.select_related("invoice", "register__outlet", "cashier"), pk=sale_id,
        store=store)
    _register(request, store, sale.register_id)
    return render(request, "pos/receipt.html", {**_receipt_context(store, sale),
        "auto_print": "print" in request.GET, "whatsapp": _whatsapp_link(request, sale),
        "can_void": permissions.can(request.user, store, "pos.void"),
        "can_refund": permissions.can(request.user, store, "pos.refund")})


@login_required(login_url=LOGIN)
@require_POST
def merchant_pos_void(request, sale_id):
    store = _staff_store(request)
    _require_roles(request, store, roles("pos.void"))
    sale = get_object_or_404(PosSale, pk=sale_id, store=store)
    _register(request, store, sale.register_id)
    try:
        pos.void_sale(sale, actor=request.user, reason=request.POST.get("reason", ""))
    except pos.PosError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"Struk {sale.number} dibatalkan.")
    return redirect("merchant-pos-shift", sale.shift_id)


@login_required(login_url=LOGIN)
def merchant_pos_refund(request, sale_id):
    """Retur/refund of a paid receipt: pick quantities off its invoice lines, refunded from the
    register's own drawer."""
    from apps.tax.credit_notes import creditable

    store = _staff_store(request)
    _require_roles(request, store, roles("pos.refund"))
    sale = get_object_or_404(PosSale.objects.select_related("invoice", "register__outlet", "register__cash_account"),
        pk=sale_id, store=store)
    _register(request, store, sale.register_id)
    if request.method == "POST":
        lines = []
        for row in creditable(sale.invoice):
            item = row["item"]
            try:
                quantity = Decimal(request.POST.get(f"qty_{item.pk}") or "0")
            except ArithmeticError:
                quantity = Decimal(0)
            if quantity > 0:
                lines.append({"item": item, "quantity": quantity,
                    "restock": request.POST.get(f"restock_{item.pk}") == "1"})
        try:
            note = pos.refund_sale(sale, actor=request.user, lines=lines, reason=request.POST.get("reason", ""))
        except pos.PosError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, f"Nota kredit {note.number} dibuat, Rp{angka(note.total)} dikembalikan dari laci.")
            return redirect("merchant-pos-shift", sale.shift_id)
    from apps.kitchen.services import cooked_on_sale
    rows, dishes = creditable(sale.invoice), cooked_on_sale(store)
    for row in rows:
        row["cooked"] = (row["item"].product_id, row["item"].variant_id) in dishes
    return render(request, "merchant/pos_refund.html", _merchant_context(request, store, sale=sale, rows=rows))


@login_required(login_url=LOGIN)
def merchant_pos_exchange(request, sale_id):
    """Tukar barang at the register: one line of a paid receipt for another size or item, in the register's
    open shift. The difference is paid (dearer) or handed back from the drawer (cheaper)."""
    from apps.tax.credit_notes import creditable

    store = _staff_store(request)
    _require_roles(request, store, roles("pos.refund"))
    sale = get_object_or_404(PosSale.objects.select_related("invoice", "register__outlet", "register__cash_account"),
        pk=sale_id, store=store)
    register = _register(request, store, sale.register_id)
    shift = pos.open_shift_of(register)
    posted = request.POST if request.method == "POST" else {}
    if request.method == "POST":
        method = request.POST.get("method") or PosTender.CASH
        tenders = [{"method": method, "amount": request.POST.get("amount") or "0",
            "reference": request.POST.get("reference", ""), "bank_account": _account(store, request.POST.get("account"))}]
        try:
            new = pos.exchange_sale(sale, actor=request.user, item=request.POST.get("item") or 0,
                quantity=request.POST.get("quantity") or "0", replacement_code=request.POST.get("replacement", ""),
                condition=request.POST.get("condition") or "good", tenders=tenders,
                reason=request.POST.get("reason", ""), idem_key=request.POST.get("idem", ""))
        except pos.PosError as error:
            messages.error(request, str(error))
        else:
            if new.change and not new.tenders.exclude(method=PosTender.EXCHANGE).exists():
                messages.success(request, f"Barang ditukar. Kembalikan {pos.rp(new.change)} dari laci ke pembeli.")
            else:
                messages.success(request, f"Barang ditukar: struk {new.number}.")
            return redirect(reverse("merchant-pos-receipt", args=[new.pk]) + "?print=1")
    rows = [row for row in creditable(sale.invoice) if row["item"].product_id and row["item"].unit_factor == 1]
    products, price_list = pos.catalog(store, register.outlet), pos.sale_price_list(sale)
    if price_list:
        prices = list_prices(price_list)
        for entry in products:
            entry["price"] = float(prices.get(str(entry["id"]), entry["price"]))
    for row in rows:
        same = [entry for entry in products if entry["name"] == row["item"].product.name
            and entry["sku"] != row["item"].sku and entry["variant"]]
        row["sizes"] = same
    config = pos.settings_for(register.outlet)
    drawers = set(PosRegister.objects.filter(store=store).values_list("cash_account_id", flat=True))
    return render(request, "merchant/pos_exchange.html", _merchant_context(request, store, sale=sale, rows=rows,
        shift=shift, products=products, posted=posted, rounding=config.rounding_step,
        methods=[m for m in PosTender.METHODS if m[0] != PosTender.EXCHANGE],
        accounts=[a for a in bank.bank_accounts(store) if a.id not in drawers],
        idem_key=idempotency.new_key()))


# ---------------------------------------------------------------------------
# /kasir/: the outlet's own app. Its own sign-in, its own look, no back-office chrome.
# ---------------------------------------------------------------------------

class PosLoginView(LoginView):
    """The kiosk's sign-in: the same email-or-WhatsApp-number account as the back office, a
    different page, and always landing in the kiosk, never wherever ``?next=`` points (a tablet
    bookmarked to this URL must never be walked into the back office by a stray link)."""
    template_name = "pos/login.html"
    authentication_form = MerchantLoginForm
    redirect_authenticated_user = True

    def get_success_url(self):
        return reverse("pos-app")

    def get_default_redirect_url(self):
        return reverse("pos-app")


@login_required(login_url="pos-login")
def kasir_home(request):
    """Pick a register, open or resume its shift, or go straight to selling if one is already open."""
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    registers = list(pos.registers_for(store, request.user))
    open_shifts = {shift.register_id: shift for shift in PosShift.objects.filter(register__in=registers,
        status=PosShift.OPEN)}
    rows = [{"register": register, "shift": open_shifts.get(register.id),
        "balance": pos.drawer_balance(register)} for register in registers]
    # Every outlet's drawer stays out of the list, not only this person's: a cashier of one outlet never sees another's.
    drawers = set(PosRegister.objects.filter(store=store).values_list("cash_account_id", flat=True))
    return render(request, "pos/home.html", {"merchant_store": store, "request": request, "rows": rows,
        "can_shift": permissions.can(request.user, store, "pos.shift"),
        "accounts": [a for a in bank.bank_accounts(store) if a.id not in drawers]})


@csrf_exempt   # same reason as merchant_logout: a second press from a stale page must not 403
@require_POST
def pos_logout(request):
    return sign_out(request, reverse("pos-login"), clear_site_cookies=False)   # see merchant_logout


def public_receipt(request, token):
    """The buyer's e-receipt (the QR on the printed one). The token is the only key."""
    sale = get_object_or_404(PosSale.objects.select_related("invoice", "register__outlet", "cashier", "store"),
        token=token) if token else None
    if sale is None:
        raise Http404
    return render(request, "pos/receipt.html", {**_receipt_context(sale.store, sale), "public": True})
