"""File impor: the marketplace files a company uploaded, their rows, and the original to download."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.audit import log
from apps.shops.permissions import can, roles

from . import import_files
from .models import ImportedFile

# Who may import a kind of file may see it: orders and income reports are different people's work.
PERMISSION = {ImportedFile.ORDERS: "channels.manage", ImportedFile.INCOME: "channels.income"}
ROLES = roles("channels.manage") | roles("channels.income")


def visible_kinds(user, store):
    return [kind for kind, permission in PERMISSION.items() if can(user, store, permission)]


def _files(request, store):
    return ImportedFile.objects.filter(store=store, kind__in=visible_kinds(request.user, store)).select_related("channel", "uploaded_by")


@login_required(login_url="/login/")
def merchant_import_files(request):
    store = _staff_store(request)
    _require_roles(request, store, ROLES)
    files = _files(request, store)
    q = request.GET.get("q", "").strip()
    if q:
        files = files.filter(rows__reference__iexact=q).distinct()
    return render(request, "merchant/import_files.html", _merchant_context(request, store, q=q,
        page=Paginator(files, 50).get_page(request.GET.get("hal"))))


@login_required(login_url="/login/")
def merchant_import_file(request, file_id):
    store = _staff_store(request)
    _require_roles(request, store, ROLES)
    files = _files(request, store)
    kept = get_object_or_404(files, pk=file_id)
    if request.method == "POST":
        if request.POST.get("action") != "remove":
            raise Http404
        import_files.remove(kept)
        log(store, request.user, "import_file.removed", kept, file=kept.name)
        messages.success(request, "Isi file dihapus. Nomor baris dan pembukuannya tetap ada.")
        return redirect("merchant-import-file", file_id=kept.pk)
    q = request.GET.get("q", "").strip()
    rows = kept.rows.filter(reference__icontains=q) if q else kept.rows.all()
    return render(request, "merchant/import_file.html", _merchant_context(request, store, kept=kept, q=q,
        page=Paginator(rows, 100).get_page(request.GET.get("hal"))))


@login_required(login_url="/login/")
def merchant_import_file_download(request, file_id):
    store = _staff_store(request)
    _require_roles(request, store, ROLES)
    files = _files(request, store)
    kept = get_object_or_404(files, pk=file_id)
    if not kept.file:
        raise Http404
    try:
        content = kept.file.open("rb")
    except FileNotFoundError:
        raise Http404 from None
    log(store, request.user, "import_file.downloaded", kept, file=kept.name)
    reply = FileResponse(content, as_attachment=True, filename=kept.name, content_type="application/octet-stream")
    reply["Cache-Control"] = "private, no-store"
    reply["X-Content-Type-Options"] = "nosniff"
    return reply
