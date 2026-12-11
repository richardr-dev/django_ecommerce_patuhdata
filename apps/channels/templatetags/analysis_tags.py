from django import template
from django.urls import reverse

register = template.Library()


@register.simple_tag
def analysis_tabs(request):
    """The Analisis tab strip; the period and channel chosen travel to the next tab."""
    from apps.channels.report_views import ANALYSIS_TABS
    keep = "&".join(f"{k}={request.GET[k]}" for k in ("range", "date_from", "date_to", "channel")
        if request.GET.get(k))
    tabs = []
    for name, label in ANALYSIS_TABS:
        url = reverse(name)
        tabs.append({"href": url + (f"?{keep}" if keep else ""), "label": label, "active": request.path == url})
    return tabs
