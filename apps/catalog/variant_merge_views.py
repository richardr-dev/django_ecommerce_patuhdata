"""Gabung jadi varian: the page. Logic in catalog/variant_merge.py."""
import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import permissions

from . import variant_merge
from .models import Product

LOGIN = "/login/"
EDIT_ROLES = permissions.roles("catalog.edit")


def _ids(values):
    out = []
    for value in values:
        for part in str(value).split(","):
            if part.strip().isdigit() and int(part) not in out:
                out.append(int(part))
    return out[:60]


def _chosen(store, request, data):
    """The products being merged and their size names, from a suggested group (``key``) or a hand-picked list."""
    key = data.get("key", "").strip()
    if key:
        group = next((g for g in variant_merge.suggest_groups(store, re.split(r"[-_/ *]", key)[0])
            if g.key == key.upper()), None)
        if group is None:
            return None, [], "", ""
        return group, group.members, group.parent_name, group.parent_sku
    ids = _ids(data.getlist("ids") if hasattr(data, "getlist") else [])
    products = Product.objects.in_bulk(ids)
    members = []
    for pk in ids:
        product = products.get(pk)
        if product is None or product.store_id != store.id:
            continue
        _, size = variant_merge.split_sku(product.sku)
        members.append((product, product.size.strip() or size))
    if not members:
        return None, [], "", ""
    first, size = members[0]
    key, _ = variant_merge.split_sku(first.sku)
    return None, members, variant_merge.strip_size(first.name, size), variant_merge.parent_sku_for(key) if key else ""


@login_required(login_url=LOGIN)
def merchant_variant_merge(request):
    store = _staff_store(request)
    _require_roles(request, store, EDIT_ROLES)
    if request.method == "POST":
        return _post(request, store)
    query = request.GET.get("q", "").strip()
    group, members, parent_name, parent_sku = _chosen(store, request, request.GET)
    context = {"query": query, "leftovers": variant_merge.leftovers(store)}
    if members:
        context.update(_editor(store, members, parent_name=parent_name, parent_sku=parent_sku, mode="new"))
        context["key"] = group.key if group else ""
    else:
        context["groups"] = variant_merge.suggest_groups(store, query)[:40]
        if query:
            context["matches"] = variant_merge._candidates(store).filter(Q(sku__icontains=query) |
                Q(name__icontains=query))[:60]
    return render(request, "merchant/variant_merge.html", _merchant_context(request, store, **context))


def _editor(store, members, *, parent_name, parent_sku, mode, parent=None, used=None):
    """The editor's rows (every product on screen, ticked or not) and the plan for the ticked ones."""
    used = {product.pk for product, _ in members} if used is None else used
    checked = variant_merge.plan(store, [(p, n) for p, n in members if p.pk in used],
        parent=parent if mode == "existing" else None, parent_name=parent_name, parent_sku=parent_sku)
    planned = {row.product.pk: row for row in checked.rows}
    rows = [{"product": p, "name": n, "used": p.pk in used, "row": planned.get(p.pk)} for p, n in members]
    parents = Product.objects.filter(store=store, is_active=True, merged_into__isnull=True,
        variants__isnull=False).distinct().order_by("name")
    return {"plan": checked, "rows": rows, "parent_name": parent_name, "parent_sku": parent_sku, "mode": mode,
        "parent_choice": parent.pk if parent else "", "parents": parents,
        "ids": ",".join(str(p.pk) for p, _ in members)}


def _post(request, store):
    action = request.POST.get("action")
    if action == "sweep":
        product = Product.objects.filter(store=store, pk=request.POST.get("product") or 0,
            merged_into__isnull=False).first() if str(request.POST.get("product", "")).isdigit() else None
        if product is None:
            raise Http404
        try:
            moved = variant_merge.sweep(product, actor=request.user)
            messages.success(request, f"{moved} unit dari {product.sku} dipindah ke varian "
                f"{product.merged_into.sku}.")
        except variant_merge.MergeError as error:
            messages.error(request, f"Gagal: {error}")
        return redirect("merchant-variant-merge")
    if action not in ("check", "merge"):
        raise Http404
    products = Product.objects.filter(store=store).in_bulk(_ids([request.POST.get("ids", "")]))
    members = [(products[pk], request.POST.get(f"name_{pk}", "").strip()) for pk in
        _ids([request.POST.get("ids", "")]) if pk in products]
    if not members:
        raise Http404
    used = {p.pk for p, _ in members if request.POST.get(f"use_{p.pk}")}
    mode = "existing" if request.POST.get("mode") == "existing" else "new"
    choice = request.POST.get("parent", "")
    parent = Product.objects.filter(store=store, pk=choice).first() if mode == "existing" and choice.isdigit() else None
    parent_name, parent_sku = request.POST.get("parent_name", ""), request.POST.get("parent_sku", "")
    if action == "merge":
        items = [(p, n) for p, n in members if p.pk in used]
        if not items or (mode == "existing" and parent is None):
            messages.error(request, "Centang minimal satu produk" + (" dan pilih produk induknya." if mode == "existing"
                else "."))
        else:
            try:
                result = variant_merge.merge(store, items, parent=parent, parent_name=parent_name,
                    parent_sku=parent_sku, actor=request.user)
            except variant_merge.MergeError as error:
                messages.error(request, f"Gagal digabung: {error}")
            else:
                messages.success(request, f"{len(items)} SKU digabung jadi varian {result.sku} · {result.name}.")
                return redirect(reverse("merchant-entity-edit", args=("products", result.pk)))
    context = _editor(store, members, parent_name=parent_name, parent_sku=parent_sku, mode=mode, parent=parent,
        used=used)
    context.update(leftovers=variant_merge.leftovers(store), key=request.POST.get("key", ""))
    return render(request, "merchant/variant_merge.html", _merchant_context(request, store, **context))
