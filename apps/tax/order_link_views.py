"""The customer's own order page (public, the token is the key) and the switch for it on the customer's page."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.accounting import idempotency
from apps.orders.views import _require_roles, _staff_store
from apps.shops.audit import log as audit_log
from apps.shops.dates import parse_date
from apps.shops.models import Customer
from apps.shops.permissions import roles

from . import order_link
from .models import SalesOrder
from .share_views import _no_store


def public_order(request, token):
    """Choose → check → send. Every price is worked out here, never taken from the page."""
    customer = order_link.customer_for(token)
    if customer is None:
        raise Http404
    store = customer.store
    context = {"customer": customer, "store": store, "open": order_link.takes_orders(store), "error": "",
        "today": timezone.localdate()}
    if request.method == "POST" and context["open"]:
        typed = {key[2:]: value for key, value in request.POST.items() if key.startswith("q_")}
        context |= {"typed": typed, "notes": request.POST.get("notes", "")[:500],
            "expected_on": request.POST.get("expected_on", "")}
        step = request.POST.get("step")
        if step == "send":
            with idempotency.once(store, "order_link", request.POST.get("idem")) as run:
                if run.repeat:
                    return redirect(f"{request.path}?ok=1")
                try:
                    order = order_link.place(customer, typed, seen_total=request.POST.get("seen", ""),
                        notes=context["notes"], expected_on=parse_date(context["expected_on"]) or None)
                except order_link.OrderLinkError as error:
                    context["error"] = str(error)
                else:
                    run.finish(order.pk)
                    audit_log(store, None, "sales_order.placed", order, number=order.number, total=order.total,
                        by="pelanggan (tautan)")
                    return redirect(f"{request.path}?ok=1")
        if step != "back":
            try:
                lines = order_link.basket(customer, typed)
            except order_link.OrderLinkError as error:
                context["error"] = context["error"] or str(error)
            else:
                return _no_store(render(request, "tax/order_link_check.html", {**context, "lines": lines,
                    "sum": order_link.totals(store, lines), "idem_key": idempotency.new_key()}))
    typed = context.get("typed", {})
    context["items"] = [{**item, "typed": typed.get(item["key"], "")} for item in order_link.items(customer)] \
        if context["open"] else []
    context["orders"] = SalesOrder.objects.filter(customer=customer, store=store, via_link=True).prefetch_related(
        "lines").order_by("-created_at")[:10]
    context["done"] = request.GET.get("ok") == "1" and request.method == "GET"
    return _no_store(render(request, "tax/order_link.html", context))


@login_required(login_url="/login/")
@require_POST
def merchant_order_link(request, customer_id):
    store = _staff_store(request)
    _require_roles(request, store, roles("sales.edit"))
    if not order_link.offered(store):
        raise Http404
    customer = get_object_or_404(Customer, pk=customer_id, store=store)
    if request.POST.get("action") == "close":
        order_link.close_link(customer)
        audit_log(store, request.user, "customer.order_link_closed", customer, label=customer.name)
        messages.success(request, "Tautan pesan ditutup; tautan lama tidak bisa dibuka lagi.")
    else:
        try:
            order_link.open_link(customer)
        except order_link.OrderLinkError as error:
            messages.error(request, str(error))
        else:
            audit_log(store, request.user, "customer.order_link_opened", customer, label=customer.name)
            messages.success(request, "Tautan pesan siap. Kirim hanya ke pelanggan ini.")
    return redirect("merchant-customer-detail", customer_id=customer.pk)
