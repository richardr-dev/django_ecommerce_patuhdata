from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import models
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from apps.accounting import idempotency
from apps.catalog.views import paginate
from apps.orders.models import Order
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import listing
from apps.shops.dates import local_day, parse_date
from apps.shops.permissions import roles

from .models import ConsignmentPartner, PartnerProductPrice, Settlement, SettlementPayment


def bank_accounts_for(store):
    from apps.accounting.bank import bank_accounts
    return bank_accounts(store)

from .services import (
    SettlementError,
    add_sell_through_orders,
    create_settlement,
    needs_payment,
    record_payment,
    transition,
    void_payment,
)

SETTLEMENT_ROLES = roles("settlement.manage")
PRICE_ROLES = roles("settlement.prices")
VIEW_ROLES = roles("settlement.view")
PAGE_SIZE = 20


# ── Partner management ────────────────────────────────────────────────────────



def _term_days(raw):
    """Termin pembayaran typed on the Tambah mitra form: whole days, 30 when empty or unreadable ("30 hari" reads 30)."""
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())[:4]
    return int(digits) if digits else 30


def _kind(raw):
    """Jenis mitra from a form: a known kind, or empty ("belum ditentukan")."""
    return raw if raw in dict(ConsignmentPartner.KINDS) else ""


@login_required(login_url="/login/")
def settlement_partners(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)

    if request.method == "POST" and request.POST.get("action") == "add_partner":
        _require_roles(request, store, SETTLEMENT_ROLES)
        name = request.POST.get("name", "").strip()
        if not name:
            messages.error(request, "Nama mitra wajib diisi.")
        else:
            partner, created = ConsignmentPartner.objects.get_or_create(
                store=store, name=name,
                defaults={
                    "kind": _kind(request.POST.get("kind")),
                    "contact_name": request.POST.get("contact_name", ""),
                    "contact_phone": request.POST.get("contact_phone", ""),
                    "payment_term_days": _term_days(request.POST.get("payment_term_days")),
                },
            )
            if created:
                messages.success(request, f"Mitra '{name}' ditambahkan.")
                return redirect("settlement-partner-detail", pk=partner.pk)
            else:
                messages.error(request, f"Mitra '{name}' sudah ada, datanya tidak diubah.")
            return redirect("settlement-partners")

    everyone = ConsignmentPartner.objects.filter(store=store)
    counts = dict(everyone.order_by().values_list("kind").annotate(n=models.Count("id")))
    chosen = request.GET.get("jenis", "")
    # "belum" lists the ones nobody has described yet; an unknown value shows everyone.
    wanted = {"belum": ""}.get(chosen, chosen)
    shown = everyone.filter(kind=wanted) if chosen == "belum" or _kind(chosen) else everyone
    kind_tabs = [("", "Semua", sum(counts.values()))] + [
        (key, label, counts[key]) for key, label in ConsignmentPartner.KINDS if counts.get(key)]
    if counts.get(""):
        kind_tabs.append(("belum", "Belum ditentukan", counts[""]))
    partners = shown.annotate(
        total_settlements=models.Count("settlements"),
        open_total_due=models.Sum(
            "settlements__total_due",
            filter=models.Q(settlements__status__in=[
                Settlement.STATUS_INVOICED, Settlement.STATUS_PARTIAL,
            ]),
        ),
        open_amount_paid=models.Sum(
            "settlements__amount_paid",
            filter=models.Q(settlements__status__in=[
                Settlement.STATUS_INVOICED, Settlement.STATUS_PARTIAL,
            ]),
        ),
    )
    return render(request, "merchant/settlement_partners.html", _merchant_context(
        request, store, partners=partners, kinds=ConsignmentPartner.KINDS, kind_tabs=kind_tabs, chosen=chosen,
        may_add=merchant_role_from_request(request, store) in SETTLEMENT_ROLES,
    ))


# ── Settlement list ───────────────────────────────────────────────────────────

@login_required(login_url="/login/")
def settlement_list(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)

    qs = Settlement.objects.filter(store=store).select_related("partner")

    partner_id = request.GET.get("partner", "")
    if partner_id.isdigit():
        qs = qs.filter(partner_id=int(partner_id))

    status_filter = request.GET.get("status", "")
    if status_filter:
        qs = qs.filter(status=status_filter)
    partners = ConsignmentPartner.objects.filter(store=store)
    qs, lf = listing.narrow(request, qs, day="period_end", search=("invoice_number", "partner__name"),
        picks=[("partner", "Mitra", partners.values_list("pk", "name")), ("status", "Status", Settlement.STATUS_CHOICES)])
    page = listing.page(request, qs, PAGE_SIZE)

    # Summary for open settlements
    open_qs = Settlement.objects.filter(
        store=store,
        status__in=[Settlement.STATUS_INVOICED, Settlement.STATUS_PARTIAL],
    )
    open_total = open_qs.aggregate(s=models.Sum("total_due"))["s"] or Decimal(0)
    open_paid = open_qs.aggregate(s=models.Sum("amount_paid"))["s"] or Decimal(0)

    return render(request, "merchant/settlements.html", _merchant_context(
        request, store,
        page=page, lf=lf,
        open_receivable=open_total - open_paid,
        open_total=open_total,
    ))


# ── New settlement ─────────────────────────────────────────────────────────────

@login_required(login_url="/login/")
def settlement_new(request):
    store = _staff_store(request)
    _require_roles(request, store, SETTLEMENT_ROLES)

    partners = ConsignmentPartner.objects.filter(store=store, is_active=True)

    if request.method == "POST":
        try:
            partner_id = int(request.POST.get("partner_id") or 0)
            partner = get_object_or_404(ConsignmentPartner, pk=partner_id, store=store)
            period_start = parse_date(request.POST.get("period_start", ""))
            period_end = parse_date(request.POST.get("period_end", ""))
            if not period_start or not period_end:
                raise SettlementError("Tanggal periode wajib diisi.")
            notes = request.POST.get("notes", "").strip()
            settlement = create_settlement(store, partner, period_start, period_end,
                                           created_by=request.user, notes=notes)

            # Auto-add sell-through orders in that period
            # Only this mitra's orders (or ones with no mitra recorded) that were not billed yet.
            order_ids = list(Order.objects.filter(
                store=store,
                order_type__in=["reseller_sell_in", "reseller_sell_through"],
                created_at__date__gte=period_start,
                created_at__date__lte=period_end,
            ).filter(models.Q(consignment_partner=partner) | models.Q(consignment_partner__isnull=True),
                abshop_billing_status="unbilled").values_list("id", flat=True))
            added = add_sell_through_orders(settlement, order_ids)
            messages.success(request, f"Settlement dibuat dengan {added} pesanan.")
            return redirect("settlement-detail", pk=settlement.pk)
        except (SettlementError, ValueError) as exc:
            messages.error(request, str(exc))

    chosen = request.POST.get("partner_id") or request.GET.get("partner", "")
    partner = partners.filter(pk=chosen).first() if chosen.isdigit() else None
    # What waits to be billed: of the chosen mitra (plus orders with no mitra recorded, as the POST takes them).
    unbilled_orders = Order.objects.filter(
        store=store,
        order_type__in=["reseller_sell_in", "reseller_sell_through"],
        abshop_billing_status="unbilled",
    ).select_related("consignment_partner").order_by("created_at")
    if partner:
        unbilled_orders = unbilled_orders.filter(
            models.Q(consignment_partner=partner) | models.Q(consignment_partner__isnull=True))
    today = timezone.localdate()
    waiting = list(unbilled_orders[:200])
    # The period starts at the oldest sale still waiting, never before the end of this mitra's last bill.
    first = min([local_day(order.created_at) for order in waiting], default=today) if partner else today
    last_bill = Settlement.objects.filter(store=store, partner=partner).exclude(
        status=Settlement.STATUS_CLOSED).order_by("-period_end").first() if partner else None
    if last_bill and first <= last_bill.period_end:
        first = min(last_bill.period_end + timedelta(days=1), today)

    return render(request, "merchant/settlement_new.html", _merchant_context(
        request, store, partners=partners, unbilled_orders=waiting, partner=partner,
        start=request.POST.get("period_start") or first.isoformat(),
        end=request.POST.get("period_end") or today.isoformat(), notes=request.POST.get("notes", ""),
    ))


# ── Settlement detail ─────────────────────────────────────────────────────────

@login_required(login_url="/login/")
def settlement_detail(request, pk):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    settlement = get_object_or_404(Settlement, pk=pk, store=store)

    if request.method == "POST":
        _require_roles(request, store, SETTLEMENT_ROLES)
        action = request.POST.get("action", "")

        if action == "transition":
            new_status = request.POST.get("new_status", "")
            notes = request.POST.get("notes", "").strip()
            dispute_reason = request.POST.get("dispute_reason", "").strip()
            try:
                transition(settlement, new_status, actor=request.user,
                           notes=notes, dispute_reason=dispute_reason)
                # Mark included sell-in orders as billed when invoiced
                if new_status == Settlement.STATUS_INVOICED:
                    _mark_orders_billed(settlement)
                messages.success(request,
                    f"Status diubah ke '{settlement.get_status_display()}'.")
            except SettlementError as exc:
                messages.error(request, str(exc))

        elif action == "record_payment":
            with idempotency.once(store, "settlement_payment", request.POST.get("idem")) as run:
                if run.repeat:
                    messages.info(request, "Pembayaran ini sudah dicatat.")
                    return redirect("settlement-detail", pk=settlement.pk)
                try:
                    from apps.accounting.bank import parse_amount
                    amount = parse_amount(request.POST.get("amount"))   # 1.250.000 / 1250000.00 / 1.250.000,50
                    if amount is None:
                        raise InvalidOperation("Isi jumlah pembayaran.")
                    payment_date = parse_date(request.POST.get("payment_date", "")) or date.today()
                    method = request.POST.get("method", "bank_transfer")
                    reference = request.POST.get("reference", "").strip()
                    pay_notes = request.POST.get("pay_notes", "").strip()
                    from apps.accounting.bank import bank_accounts
                    bank = next((b for b in bank_accounts(store)
                        if str(b.pk) == request.POST.get("bank_account")), None)
                    payment = record_payment(settlement, amount, payment_date, method=method,
                                   reference=reference, notes=pay_notes,
                                   recorded_by=request.user, bank_account=bank)
                    run.finish(getattr(payment, "pk", "paid"))
                    from apps.shops.audit import log
                    log(store, request.user, "settlement.payment_recorded", settlement, amount=amount,
                        reference=reference)
                    messages.success(request, "Pembayaran dicatat.")
                except (SettlementError, InvalidOperation) as exc:
                    messages.error(request, f"Gagal mencatat pembayaran: {exc}")

        elif action == "void_payment":
            payment = get_object_or_404(SettlementPayment, pk=request.POST.get("payment_id"), settlement=settlement)
            if payment.receipt_id:
                messages.error(request, f"Pembayaran ini bagian dari penerimaan {payment.receipt.number}. "
                    "Batalkan penerimaan itu; pembayaran settlement ikut dibatalkan.")
            else:
                from apps.shops.audit import log
                try:
                    void_payment(payment, actor=request.user, reason=request.POST.get("reason", "").strip())
                except SettlementError as exc:
                    messages.error(request, str(exc))
                else:
                    log(store, request.user, "settlement.payment_voided", settlement, amount=payment.amount,
                        payment=payment.pk)
                    messages.success(request, "Pembayaran dibatalkan dan jurnalnya dibalik.")

        elif action == "add_orders" and not settlement.is_locked:
                raw_ids = request.POST.getlist("order_ids")
                try:
                    added = add_sell_through_orders(settlement, raw_ids)
                    messages.success(request, f"{added} pesanan ditambahkan.")
                except SettlementError as exc:
                    messages.error(request, str(exc))

        return redirect("settlement-detail", pk=pk)

    lines = settlement.lines.select_related("order").order_by("sale_date")
    payments = settlement.payments.select_related("receipt").order_by("payment_date", "created_at")

    # Candidate orders to add (unlocked settlements only)
    candidate_orders = []
    if not settlement.is_locked:
        candidate_orders = Order.objects.filter(
            store=store,
            order_type__in=["reseller_sell_in", "reseller_sell_through"],
            created_at__date__gte=settlement.period_start,
            created_at__date__lte=settlement.period_end,
        ).exclude(settlement_line__settlement=settlement).prefetch_related("items")

    return render(request, "merchant/settlement_detail.html", _merchant_context(
        request, store,
        settlement=settlement,
        idem_key=idempotency.new_key(),
        lines=lines,
        payments=payments,
        candidate_orders=candidate_orders,
        allowed_transitions=[
            (s, label) for s, label in Settlement.STATUS_CHOICES
            if settlement.can_transition_to(s) and not needs_payment(settlement, s)
        ],
        payment_methods=SettlementPayment.METHODS, banks=bank_accounts_for(store),
        today=timezone.localdate().isoformat(), may_void=merchant_role_from_request(request, store) in SETTLEMENT_ROLES
            and settlement.status != Settlement.STATUS_CLOSED,
    ))


# ── Partner detail ───────────────────────────────────────────────────────────

@login_required(login_url="/login/")
def settlement_partner_detail(request, pk):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    partner = get_object_or_404(ConsignmentPartner, pk=pk, store=store)

    if request.method == "POST" and merchant_role_from_request(request, store) in SETTLEMENT_ROLES:
        action = request.POST.get("action", "")
        if action == "edit_partner":
            partner.contact_name = request.POST.get("contact_name", partner.contact_name).strip()
            partner.contact_phone = request.POST.get("contact_phone", partner.contact_phone).strip()
            partner.contact_email = request.POST.get("contact_email", partner.contact_email).strip()
            if request.POST.get("payment_term_days"):
                partner.payment_term_days = _term_days(request.POST["payment_term_days"])
            if "kind" in request.POST:
                partner.kind = _kind(request.POST["kind"])
            partner.notes = request.POST.get("notes", partner.notes).strip()
            partner.is_active = request.POST.get("is_active") == "1"
            partner.save()
            messages.success(request, "Data mitra diperbarui.")
            return redirect("settlement-partner-detail", pk=pk)

    settlements = Settlement.objects.filter(store=store, partner=partner).order_by("-period_end")
    orders = Order.objects.filter(
        store=store, consignment_partner=partner,
        order_type__in=["reseller_sell_in", "reseller_sell_through"],
    ).order_by("-created_at")

    # Summary
    total_invoiced = settlements.filter(status__in=[
        Settlement.STATUS_INVOICED, Settlement.STATUS_PARTIAL,
        Settlement.STATUS_PAID, Settlement.STATUS_CLOSED,
    ]).aggregate(s=models.Sum("total_due"))["s"] or Decimal(0)
    total_paid = settlements.aggregate(s=models.Sum("amount_paid"))["s"] or Decimal(0)

    page, page_range, page_query = paginate(request, settlements, PAGE_SIZE)
    from . import partner_account

    return render(request, "merchant/settlement_partner_detail.html", _merchant_context(
        request, store,
        partner=partner, account=partner_account.summary(store, partner),
        may_receive=merchant_role_from_request(request, store) in SETTLEMENT_ROLES,
        settlements=page.object_list,
        page_obj=page, page_range=page_range, page_query=page_query,
        recent_orders=orders[:20],
        total_invoiced=total_invoiced,
        total_paid=total_paid,
        balance_due=total_invoiced - total_paid,
        status_choices=Settlement.STATUS_CHOICES, kinds=ConsignmentPartner.KINDS,
        on_consignment=partner.kind == ConsignmentPartner.KIND_CONSIGNMENT,
    ))


def merchant_role_from_request(request, store):
    from apps.shops.permissions import role_of
    role = role_of(request.user, store)
    return "admin" if role == "owner" else role


@login_required(login_url="/login/")
def product_partner_prices(request, product_id):
    """htmx endpoint: the price of one product for every mitra."""
    from apps.catalog.models import Product
    store = _staff_store(request)
    _require_roles(request, store, PRICE_ROLES)
    product = get_object_or_404(Product, pk=product_id, store=store)
    partners = ConsignmentPartner.objects.filter(store=store, is_active=True)
    saved, refused = None, []
    if request.method == "POST":
        saved, refused = _save_prices(request, [(partner, product, f"price_{partner.pk}",
            request.POST.get(f"notes_{partner.pk}", "")) for partner in partners])
    prices = {pp.partner_id: pp for pp in
              PartnerProductPrice.objects.filter(product=product, partner__store=store)}
    return render(request, "merchant/product_partner_prices_partial.html", {
        "product": product, "partner_rows": [(p, prices.get(p.pk)) for p in partners], "saved": saved,
        "refused": refused,
    })


def _save_prices(request, rows):
    """``rows`` is ``[(partner, product, field name, notes)]``: an empty box removes the price, a missing box leaves it.
    Returns ``(how many changed, [what could not be read])``."""
    from apps.accounting.bank import parse_amount

    from .pricing import PriceError, set_price
    changed, refused = 0, []
    for partner, product, field, notes in rows:
        if field not in request.POST:
            continue
        raw = request.POST[field].strip()
        price = parse_amount(raw) if raw else None
        if raw and price is None:
            refused.append(f"{product.name}: “{raw[:20]}” bukan harga")
            continue
        try:
            changed += set_price(partner, product, price, actor=request.user, notes=notes)
        except PriceError as error:
            refused.append(str(error))
    return changed, refused


@login_required(login_url="/login/")
def partner_prices(request, pk):
    """Harga khusus satu mitra: its prices, the invoices they were used on, and who changed them."""
    from . import price_tracking as tracking
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    partner = get_object_or_404(ConsignmentPartner, pk=pk, store=store)
    query = request.GET.get("q", "").strip()[:80]
    if request.method == "POST":
        _require_roles(request, store, PRICE_ROLES)
        from apps.catalog.models import Product
        ids = [name[6:] for name in request.POST if name.startswith("price_") and name[6:].isdigit()][:200]
        changed, refused = _save_prices(request, [(partner, product, f"price_{product.pk}", None)
            for product in Product.objects.filter(store=store, pk__in=ids)])
        if refused:
            messages.error(request, "Belum disimpan: " + "; ".join(refused[:5]))
        if changed or not refused:
            messages.success(request, f"{changed} harga khusus diubah. Invoice yang sudah ada tetap memakai harganya sendiri."
                if changed else "Tidak ada harga yang berubah.")
        return redirect(request.get_full_path())
    page, page_range, page_query = paginate(request, tracking.products(store, partner, query), 50)
    chosen = request.GET.get("produk", "")
    lines, lines_range, lines_query = paginate(request,
        tracking.used(store, partner, int(chosen) if chosen.isdigit() else None), 25, param="hal")
    return render(request, "merchant/partner_prices.html", _merchant_context(request, store, partner=partner, q=query,
        products=tracking.fill(store, partner, list(page.object_list)), page_obj=page, page_range=page_range,
        page_query=page_query, lines=tracking.explain(list(lines.object_list)), lines_page=lines,
        lines_range=lines_range, lines_query=lines_query, chosen=chosen,
        chosen_product=store.products.filter(pk=chosen).first() if chosen.isdigit() else None,
        changes=tracking.changes(store, partner),
        can_edit=merchant_role_from_request(request, store) in PRICE_ROLES))


def _mark_orders_billed(settlement: Settlement):
    order_ids = settlement.lines.exclude(order=None).values_list("order_id", flat=True)
    Order.objects.filter(pk__in=order_ids, store=settlement.store).update(
        abshop_billing_status="billed"
    )


# ── Mitra Invoice (manual sell-through entry) ─────────────────────────────────

@login_required(login_url="/login/")
def mitra_invoice_list(request, partner_id):
    """All sell-through invoices for a specific Mitra partner."""
    from django.db.models import Count, Sum
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    partner = get_object_or_404(ConsignmentPartner, id=partner_id, store=store)

    orders = (Order.objects
              .filter(store=store, consignment_partner=partner, channel="abshop")
              .order_by("-created_at"))

    totals = orders.aggregate(revenue=Sum("total"), count=Count("id"))

    page, page_range, page_query = paginate(request, orders, 25)
    return render(request, "merchant/mitra_invoice_list.html",
        _merchant_context(request, store,
            partner=partner,
            orders=page.object_list, page_obj=page, page_range=page_range,
            page_query=page_query,
            revenue=totals["revenue"] or 0,
            order_count=totals["count"] or 0,
        ))


def _mitra_catalog(store, partner):
    """``[{"sku", "name", "price"}]`` of every sold item (each size on its own) at this mitra's price."""
    from apps.catalog.models import Product

    from .pricing import price_list
    own, found = price_list(store, partner), []
    for product in Product.objects.filter(store=store, is_active=True).order_by("name").prefetch_related("variants"):
        sizes = [v for v in product.variants.all() if v.is_active]
        for v in sizes or [None]:
            if v is not None:
                v.product = product
            general = v.ab_shop_price if v is not None and v.ab_shop_price is not None else product.ab_shop_price
            price = own.get(product.pk, general)
            if price is None:
                price = v.effective_price if v is not None else product.price
            found.append({"sku": (v or product).sku, "name": f"{product.name} / {v.name}" if v else product.name,
                "price": price})
    return [row for row in found if row["sku"]]


@login_required(login_url="/login/")
def mitra_invoice_new(request, partner_id):
    """Record what a mitra reports it sold (a sell-through order). Nothing is booked here: the settlement
    that bills these orders books the revenue, HPP and Persediaan di mitra (``consignment.record_settlement_sales``)."""
    from decimal import Decimal, InvalidOperation

    from django.db import transaction as db_transaction

    from apps.accounting import idempotency
    from apps.orders.models import OrderItem, OrderStatusEvent

    from .pricing import on_the_day
    from .services import MITRA_REPORT

    store = _staff_store(request)
    _require_roles(request, store, SETTLEMENT_ROLES)
    partner = get_object_or_404(ConsignmentPartner, id=partner_id, store=store)
    products = _mitra_catalog(store, partner)

    def page(post=None, lines=()):
        return render(request, "merchant/mitra_invoice_new.html", _merchant_context(request, store,
            partner=partner, products=products, today=date.today().isoformat(), post=post or {},
            post_lines=list(lines), idem_key=(post or {}).get("idem") or idempotency.new_key()))

    if request.method != "POST":
        return page()
    post = request.POST
    typed = [{"sku": sku.strip(), "qty": qty, "price": price} for sku, qty, price in zip(
        post.getlist("sku[]"), post.getlist("qty[]"), post.getlist("unit_price[]")) if sku.strip()]

    def number(text):
        return Decimal((text or "0").replace(".", "").replace(",", ".").strip() or "0")

    lines, subtotal = [], Decimal(0)
    try:
        for row in typed:
            qty, unit_price = _whole(row["qty"]), number(row["price"])
            if qty <= 0 or unit_price < 0:
                raise ValueError
            product, variant = _find_item(store, row["sku"])
            if product is None:
                same = {p["sku"] for p in products if p["name"].lower() == row["sku"].lower()}
                product, variant = _find_item(store, same.pop()) if len(same) == 1 else (None, None)
            if product is None:
                messages.error(request, f"Produk dengan SKU '{row['sku']}' tidak ditemukan.")
                return page(post, typed)
            if variant is None and product.variants.filter(is_active=True).exists():
                messages.error(request, f"{product.name} punya ukuran atau varian: pilih SKU ukurannya.")
                return page(post, typed)
            lines.append({"product": product, "variant": variant, "qty": qty, "unit_price": unit_price, "line_total": unit_price * qty})
            subtotal += unit_price * qty
        discount = number(post.get("discount"))
        raw_date = (post.get("invoice_date") or "").strip()
        invoice_date = parse_date(raw_date) or date.today()
        if raw_date and parse_date(raw_date) is None:
            raise ValueError
    except (ValueError, InvalidOperation):
        messages.error(request, "Periksa jumlah, harga, diskon, dan tanggal: ada yang tidak valid.")
        return page(post, typed)
    if not lines:
        messages.error(request, "Tambahkan minimal satu produk.")
        return page(post, typed)
    if discount < 0 or discount > subtotal:
        messages.error(request, "Diskon tidak boleh negatif atau melebihi subtotal.")
        return page(post, typed)

    key = post.get("idem", "")
    if idempotency.claim(store, "mitra_sale", key) is not None:
        messages.info(request, "Penjualan mitra ini sudah dicatat.")
        return redirect("mitra-invoice-list", partner_id=partner.id)
    with db_transaction.atomic():
        order = Order.objects.create(store=store, channel="abshop", order_type="reseller_sell_through",
            consignment_partner=partner, customer_name=(post.get("buyer_name") or partner.name)[:120],
            phone=partner.contact_phone or "-", shipping_address="-", subtotal=subtotal, discount=discount,
            shipping_cost=Decimal(0), total=subtotal - discount, payment_method=MITRA_REPORT,
            delivery_notes=post.get("notes", "")[:300], paid_to_store_account=False)
        Order.objects.filter(pk=order.pk).update(created_at=invoice_date)  # dated by the mitra's report
        order.refresh_from_db()
        order.save()  # assigns the invoice number
        for line in lines:
            product, variant = line["product"], line["variant"]
            OrderItem.objects.create(order=order, product=product, variant=variant, sku=(variant or product).sku,
                name=f"{product.name} / {variant.name}" if variant else product.name, unit_price=line["unit_price"],
                ab_shop_price=line["unit_price"], quantity=line["qty"], line_total=line["line_total"],
                **on_the_day(partner, product, variant))
        OrderStatusEvent.objects.create(order=order, status="paid", note=f"Penjualan mitra dicatat untuk {partner.name}")
        order.status = "paid"
        order.save(update_fields=["status"])
    idempotency.finish(store, "mitra_sale", key, order.pk)
    from apps.shops.audit import log as audit_log
    audit_log(store, request.user, "mitra_sale.created", order, total=str(order.total), partner=partner.name)
    messages.success(request, f"Penjualan mitra {order.invoice_number} dicatat. Tagihkan lewat settlement.")
    return redirect("mitra-invoice-list", partner_id=partner.id)


# ── Stok di mitra (konsinyasi) ───────────────────────────────────────────────

def _find_item(store, text):
    """``(product, variant)`` for a SKU, barcode or SKU alias typed or scanned (any case), else ``(None, None)``."""
    from apps.catalog.models import Product, ProductVariant, SkuAlias
    from apps.tax.invoice_form_views import _by_code
    product, variant = _by_code(store, text)
    if product is None and " " in (text or "").strip():   # a SKU written with a space, which a barcode never has
        variant = ProductVariant.objects.select_related("product").filter(product__store=store, sku__iexact=text.strip()).first()
        product = variant.product if variant else Product.objects.filter(store=store, sku__iexact=text.strip()).first()
    if product is None and (text or "").strip():
        alias = SkuAlias.objects.filter(store=store, alias__iexact=text.strip()).select_related("product", "variant").first()
        if alias is not None and (alias.variant_id or alias.product_id):
            return (alias.product or alias.variant.product), alias.variant
    return product, variant


def _whole(text):
    """A whole number of units as typed ("1.000" is a thousand); anything else raises ValueError."""
    digits = (text or "").strip().replace(".", "")
    if not digits.isdigit() or len(digits) > 7:
        raise ValueError
    return int(digits)


@login_required(login_url="/login/")
def partner_stock(request):
    """Barang konsinyasi yang sedang dipegang mitra, plus kirim dan retur (banyak barang sekali jalan)."""
    from apps.accounting import idempotency

    from .consignment import ConsignmentError, move_goods, stock_at_partners
    from .models import ConsignmentMovement

    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    partners = list(ConsignmentPartner.objects.filter(store=store, is_active=True))
    # Mitra titip jual first: they are who this page is for. The others stay in the list.
    partners.sort(key=lambda p: (p.kind != ConsignmentPartner.KIND_CONSIGNMENT, p.name.lower()))
    post = request.POST
    if request.method == "POST":
        _require_roles(request, store, SETTLEMENT_ROLES)
        with idempotency.once(store, "consignment_move", post.get("idem")) as run:
            if run.repeat:
                messages.info(request, "Pengiriman ini sudah dicatat.")
                return redirect("partner-stock")
            try:
                partner = next((p for p in partners if str(p.pk) == post.get("partner")), None)
                if partner is None:
                    raise ConsignmentError("Pilih mitranya.")
                raw_date = post.get("date", "").strip()
                try:
                    day = parse_date(raw_date)
                except ValueError:
                    day = None
                if raw_date and day is None:
                    raise ConsignmentError("Tanggal tidak terbaca.")
                lines = []
                for sku, qty in _typed_lines(post):
                    product, variant = _find_item(store, sku)
                    if product is None:
                        raise ConsignmentError(f"SKU {sku} tidak ada di katalog.")
                    try:
                        lines.append((product, variant, _whole(qty)))
                    except ValueError:
                        raise ConsignmentError(f"Jumlah {sku} harus angka bulat.") from None
                units = move_goods(partner, post.get("action"), lines, date=day, note=post.get("note", ""),
                    actor=request.user)
            except ConsignmentError as error:
                messages.error(request, f"Belum dicatat. {error}")
            else:
                run.finish(partner.pk)
                messages.success(request, f"{units} unit " + ("dikirim ke " if post.get("action") == "send"
                    else "kembali dari ") + partner.name + ".")
                return redirect(f"{reverse('partner-stock')}?mitra={partner.pk}")

    rows = stock_at_partners(store)
    recent = ConsignmentMovement.objects.filter(store=store).select_related(
        "stock__partner", "stock__product", "stock__variant")[:30]
    can_edit = _can_edit(request, store)
    return render(request, "merchant/partner_stock.html", _merchant_context(request, store,
        rows=rows, recent=recent, partners=partners, today=post.get("date") or timezone.localdate().isoformat(),
        chosen=post.get("partner") or request.GET.get("mitra", ""), action=post.get("action") or "send",
        note=post.get("note", ""), items=_stock_items(store, rows) if can_edit and partners else [],
        typed=[{"sku": sku, "qty": qty} for sku, qty in _typed_lines(post)][::-1],   # a refusal keeps what was typed
        idem_key=idempotency.new_key(), total_value=sum((row["value"] for row in rows), Decimal(0)), can_edit=can_edit))


def _typed_lines(post):
    return [(sku.strip(), qty) for sku, qty in zip(post.getlist("sku[]"), post.getlist("qty[]"), strict=False)
        if sku.strip()]


def _stock_items(store, rows):
    """Every sold item for the search box, with the units on the shelf ("rak") and at each mitra ("m<id>")."""
    from apps.accounting.views_receipts import _receipt_catalog
    held = {}
    for row in rows:
        held.setdefault(row["row"].sku, {})[f"m{row['row'].partner_id}"] = row["row"].quantity
    return [{"sku": item["sku"], "name": item["name"], "var": item["var"], "codes": item["codes"],
        "at": {"rak": item["stock"] or 0, **held.get(item["sku"], {})}} for item in _receipt_catalog(store)]


def _can_edit(request, store):
    return store.owner_id == request.user.id or store.staff_members.filter(
        user=request.user, role__in=SETTLEMENT_ROLES).exists()


# ── Laporan tagihan mitra and one payment for many documents ────────────────────────

@login_required(login_url="/login/")
def partner_statement(request, pk):
    """Laporan tagihan mitra for a period: invoices and settlements with their payments, a branded page to print."""
    from django.utils import timezone

    from apps.accounting.models import BankAccount

    from . import partner_account
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    partner = get_object_or_404(ConsignmentPartner, pk=pk, store=store)
    today = timezone.localdate()
    end = parse_date(request.GET.get("sampai", "")) or today
    start = parse_date(request.GET.get("dari", "")) or end.replace(day=1)
    if start > end:
        start, end = end, start
    banks = BankAccount.objects.filter(store=store, is_active=True).exclude(account_number="").order_by("created_at")
    party = {"name": partner.name, "phone": partner.contact_phone,
        "address": partner.contact_name and f"u.p. {partner.contact_name}" or ""}
    return render(request, "tax/customer_statement.html", {"may_see_contacts": True, "store": store, "customer": party,
        "s": partner_account.statement(store, partner, start, end), "banks": banks, "today": today,
        "doc_title": "LAPORAN TAGIHAN MITRA"})


@login_required(login_url="/login/")
def partner_receive(request, pk):
    """Terima pembayaran mitra: one transfer spread over the mitra's open invoices and settlements."""
    from django.utils import timezone

    from apps.accounting import idempotency
    from apps.accounting.bank import parse_amount
    from apps.shops.audit import log as audit_log
    from apps.tax.models import InvoicePayment

    from . import partner_account
    store = _staff_store(request)
    _require_roles(request, store, SETTLEMENT_ROLES)
    partner = get_object_or_404(ConsignmentPartner, pk=pk, store=store)
    info = partner_account.summary(store, partner)
    banks = bank_accounts_for(store)
    labels = dict(InvoicePayment.METHOD_CHOICES)
    methods = [(k, labels[k]) for k in (InvoicePayment.METHOD_TRANSFER, InvoicePayment.METHOD_CASH,
        InvoicePayment.METHOD_OTHER)]

    def page(post=None):
        post = post or {}
        for item in info["items"]:
            item.typed = post.get(f"pay_{item.key}", "")
        return render(request, "merchant/partner_receive.html", _merchant_context(request, store, partner=partner,
            info=info, banks=banks, methods=methods, post=post,
            today=timezone.localdate().isoformat(), idem_key=post.get("idem") or idempotency.new_key()))

    if request.method != "POST":
        return page()
    post = request.POST

    def amount(text):
        text = (text or "").strip()
        if not text:
            return Decimal(0)
        value = parse_amount(text)
        if value is None:
            raise InvalidOperation(text)
        return value

    try:
        total = amount(post.get("amount"))
        allocations = {item.key: amount(post.get(f"pay_{item.key}")) for item in info["items"]}
    except InvalidOperation:
        messages.error(request, "Ada jumlah yang tidak bisa dibaca.")
        return page(post)
    paid_on = parse_date(post.get("date", "")) or timezone.localdate()
    bank = next((b for b in banks if str(b.pk) == post.get("bank_account")), None)
    method = post.get("method") if post.get("method") in dict(methods) else InvoicePayment.METHOD_TRANSFER
    key = post.get("idem", "")
    if idempotency.claim(store, "partner_payment", key) is not None:
        messages.info(request, "Pembayaran ini sudah dicatat.")
        return redirect("settlement-partner-detail", pk=partner.pk)
    try:
        receipt, payments = partner_account.receive(store, partner, date=paid_on, amount=total,
            allocations=allocations, method=method, bank_account=bank, reference=post.get("reference", "").strip(),
            note=post.get("note", "").strip(), actor=request.user)
    except partner_account.PartnerPaymentError as error:
        idempotency.release(store, "partner_payment", key)
        messages.error(request, str(error))
        return page(post)
    except Exception:
        idempotency.release(store, "partner_payment", key)
        raise
    idempotency.finish(store, "partner_payment", key, receipt.pk if receipt else payments[0].pk)
    audit_log(store, request.user, "partner.payment_received", partner, amount=str(total),
        receipt=receipt.number if receipt else "", settlements=len(payments))
    count = len([v for v in allocations.values() if v])
    messages.success(request, f"Pembayaran {partner.name} Rp{total:,.0f} dicatat untuk {count} dokumen."
        .replace(",", ".") + (f" Bukti penerimaan {receipt.number}." if receipt else ""))
    if receipt:
        return redirect("merchant-receipt-detail", receipt.pk)
    return redirect("settlement-partner-detail", pk=partner.pk)
