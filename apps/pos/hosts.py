"""The cashier app at its own address (``settings.POS_HOST``, e.g. pos.patuhdata.id; 2026-12-18).

That host serves only what an outlet's tablet needs: the cashier sign-in and register picker (``/kasir/``), the
selling screen, the shift report, receipts with refund / void / tukar barang, the buyer's e-receipt, and static
files. Anything else there is sent to the back office (a person typing a back-office address on the tablet lands
on the books' own sign-in, never in them from the cashier's session). The back office in turn sends the selling
pages (``/kasir/``, a register's open and sell) to the cashier host. The shift report and receipts open on both:
a manager reviews them from the back office. Without ``POS_HOST`` nothing changes."""
import re

from django.conf import settings
from django.http import HttpResponseNotFound, HttpResponseRedirect

from apps.shops.tenancy import _base, platform_url

# Selling: lives only on the cashier host once it is set.
SELLING = re.compile(r"^/(kasir/.*|books/pos/\d+/(open|sell)/)$")
# Also served there: what a register's pages link to, and what every page needs.
ALSO = re.compile(r"^/(struk/.+|books/pos/\d+/pelanggan/|books/pos/shift/\d+/.*|books/pos/receipt/[0-9a-f-]+/.*|static/.*|media/.*|"
    r"favicon\.ico|robots\.txt|healthz/|internal/tls-ask/|login/verifikasi/)$")


def pos_host():
    return settings.POS_HOST


def is_pos_host(request):
    return bool(settings.POS_HOST) and request.get_host().split(":")[0].lower() == settings.POS_HOST


def pos_url(path="/kasir/"):
    """An absolute address on the cashier host, or the path as it is when the cashier app has no host of its own."""
    if not settings.POS_HOST:
        return platform_url(path)
    scheme, port = _base()
    return f"{scheme}://{settings.POS_HOST}{port}{path}"


def books_url(path="/"):
    """An absolute address on the back office."""
    return platform_url(path)


def context(request):
    """``books_base`` / ``pos_base``: the other host's address to put before a path, empty without POS_HOST."""
    if not settings.POS_HOST:
        return {"books_base": "", "pos_base": ""}
    return {"books_base": books_url("").rstrip("/"), "pos_base": pos_url("").rstrip("/")}


class PosHostMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not settings.POS_HOST:
            return self.get_response(request)
        path = request.path
        if is_pos_host(request):
            if path in ("/", "/login/"):
                return HttpResponseRedirect("/kasir/" if path == "/" else "/kasir/login/")
            if path == "/logout/":
                return HttpResponseRedirect("/kasir/keluar/")
            if SELLING.match(path) or ALSO.match(path):
                return self.get_response(request)
            if request.method in ("GET", "HEAD"):
                return HttpResponseRedirect(books_url(request.get_full_path()))
            return HttpResponseNotFound("Halaman ini ada di pembukuan, bukan di kasir.")
        if SELLING.match(path) and request.method in ("GET", "HEAD"):
            return HttpResponseRedirect(pos_url(request.get_full_path()))
        return self.get_response(request)
