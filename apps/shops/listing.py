"""One filter and one pager for the document lists (tagihan, nota kredit, penawaran, penerimaan, surat jalan...).

``narrow`` applies the search words and the period; ``page`` cuts the result in pages that keep the filter. The screen
part is ``merchant/_list_filter.html`` (the form), ``_list_pager.html`` (the foot of the table). A list is never cut at
a fixed number of rows without a next page: with a year of documents the older ones could not be found any more."""
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.db.models import Q
from django.utils import timezone

PER_PAGE = 50


def narrow(request, rows, *, day, search, keep=(), picks=()):
    """``(rows, lf)``: ``rows`` within the asked period (``day`` is the date field) and holding the search words in one
    of the ``search`` fields; ``lf`` is what the filter form shows. ``keep`` names parameters set elsewhere on the page
    (the tab); ``picks`` are the page's own select boxes ``(name, label, choices)``, applied by the view itself."""
    from apps.channels.invoice_filters import PRESETS, date_range
    params = request.GET
    words = params.get("q", "").strip()
    if words:
        match = Q()
        for field in search:
            match |= Q(**{f"{field}__icontains": words})
        rows = rows.filter(match)
    start, end, label = date_range(params, timezone.localdate())
    if start:
        rows = rows.filter(**{f"{day}__gte": start})
    if end:
        rows = rows.filter(**{f"{day}__lte": end})
    typed = bool(params.get("date_from") or params.get("date_to")) and bool(start or end)
    chosen = [{"name": name, "label": title, "choices": [(str(code), text) for code, text in choices],
        "value": params.get(name, "")} for name, title, choices in picks]
    kept = [(name, params[name]) for name in keep if params.get(name)]
    query = params.copy()
    for name in [key for key, value in params.items() if key == "page" or not value]:
        del query[name]
    others = query.copy()
    for name in keep:
        others.pop(name, None)
    return rows, {"q": words, "range": "" if typed else params.get("range", ""), "presets": PRESETS, "label": label,
        "date_from": start.isoformat() if typed and start else "", "date_to": end.isoformat() if typed and end else "",
        "picks": chosen, "keep": kept, "active": bool(words or start or end or any(pick["value"] for pick in chosen)),
        "reset": "?" + urlencode(kept), "query": query.urlencode(), "others": others.urlencode()}


def page(request, rows, per_page=PER_PAGE):
    return Paginator(rows, per_page).get_page(request.GET.get("page"))
