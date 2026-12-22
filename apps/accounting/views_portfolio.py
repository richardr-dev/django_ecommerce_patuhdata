"""Semua perusahaan: the bookkeeper's view over every company they keep the books of (``portfolio``)."""
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import render
from django.utils import timezone

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import rls
from apps.shops.permissions import roles

from . import portfolio


@login_required(login_url="/login/")
def merchant_portfolio(request):
    store = _staff_store(request)
    with rls.companies([s.pk for s in portfolio.companies(request.user)]):
        data = portfolio.build(request.user, timezone.localdate())
    if not data["rows"]:
        raise Http404
    return render(request, "merchant/portfolio.html", _merchant_context(request, store, p=data))


@login_required(login_url="/login/")
def merchant_portfolio_checks(request, store_id):
    """One company's check counts, loaded into its row after the page."""
    store = next((s for s in portfolio.companies(request.user) if s.id == store_id), None)
    if store is None:
        raise Http404
    _require_roles(request, store, roles("books.view"))      # the auditor passes on GET, like every viewer page
    rls.narrow(store)
    return render(request, "merchant/_portfolio_checks.html", {"c": portfolio.checks(store, timezone.localdate()),
        "company": store})
