from django import template
from django.urls import reverse

register = template.Library()

# One menu entry (merchant_nav, ``Link.inside``), these pages: upload, the money, what is wrong, every source of sales.
TABS = [("file", "Unggah file", "merchant-marketplace-month", "month"),
    ("uang", "Uang per toko", "merchant-marketplace-recon", "month"),
    ("cek", "Hasil pemeriksaan", "merchant-order-checks", "month"),
    ("semua", "Semua penjualan", "merchant-sales-recon", "bulan")]


@register.inclusion_tag("merchant/_marketplace_tabs.html", takes_context=True)
def marketplace_tabs(context, here):
    """The tabs of Impor & rekonsiliasi this person may open; the month chosen travels to the next tab."""
    from apps.billing.modules import allows
    from apps.shops.staff_menus import page_visible
    request, store = context["request"], context["merchant_store"]
    month = request.GET.get("month") or request.GET.get("bulan") or ""
    tabs = []
    for key, label, name, param in TABS:
        url = reverse(name)
        if key == here or (allows(store, url) and page_visible(request, store, url)):
            tabs.append({"label": label, "active": key == here, "href": url + (f"?{param}={month}" if month else "")})
    return {"tabs": tabs}
