from django import template
from django.urls import reverse

register = template.Library()


@register.simple_tag
def analysis_tabs(request):
    """The Analisis page's subjects (Ringkasan, Penjualan, Produk, Pelanggan, Stok) and, for the chosen one, its
    analyses; the period and channel chosen travel to the next tab."""
    from apps.channels.report_views import ANALYSIS_TABS
    keep = "&".join(f"{k}={request.GET[k]}" for k in ("range", "date_from", "date_to", "channel")
        if request.GET.get(k))
    tabs = []
    for label, pages in ANALYSIS_TABS:
        subs = []
        for name, sub_label in pages:
            url = reverse(name)
            subs.append({"href": url + (f"?{keep}" if keep else ""), "label": sub_label, "active": request.path == url})
        tabs.append({"href": subs[0]["href"], "label": label, "active": any(x["active"] for x in subs),
            "subs": subs if len(subs) > 1 else [], "sub_label": subs[0]["label"]})
    return tabs
