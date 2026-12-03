"""Kas & bank › Impor buku kas (/books/accounting/bank/impor/): a simple app's or Excel cash book as Terima uang /
Kirim uang. Upload or paste → Periksa (rows and one account per category) → Buat."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.models import AuditLog
from apps.shops.permissions import can, roles

from . import cash_import as service
from . import idempotency
from .bank import bank_accounts

SCOPE = "cash_import"


@login_required(login_url="/login/")
def merchant_cash_import(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("books.view"))
    banks = bank_accounts(store)
    post = request.POST if request.method == "POST" else {}
    text, rows, cats = post.get("rows", ""), None, []
    default = next((b for b in banks if str(b.pk) == post.get("bank", "")), banks[0] if banks else None)
    if request.method == "POST":
        _require_roles(request, store, roles("books.edit"))
        action = post.get("action", "check")
        try:
            upload = request.FILES.get("file")
            raw = service.rows_from_file(upload) if upload else service.rows_from_text(text)
            if upload:   # keep the file's rows in the box so the next step does not need the file again
                text = "\n".join(";".join(str(c) for c in row[1:]) for row in raw)
            if action in {"categories", "create"}:
                service.save_categories(store, {key[4:]: value for key, value in post.items()
                    if key.startswith("cat_")})
            rows = service.plan(store, raw, default_account=default)
            cats = service.categories(store, rows)
            if action == "create":
                idem = post.get("idem", "")
                if idempotency.claim(store, SCOPE, idem) is not None:
                    messages.info(request, "Buku kas ini sudah diimpor.")
                    return redirect("merchant-bank-accounts")
                try:
                    made = service.create_all(store, rows, actor=request.user)
                except service.CashImportError:
                    idempotency.release(store, SCOPE, idem)
                    raise
                idempotency.finish(store, SCOPE, idem, made[-1].pk if made else 0)
                AuditLog.objects.create(store=store, actor=request.user, action="cash.imported",
                    object_type="CashTransaction", object_id="", details={"count": len(made)})
                skipped = sum(1 for r in rows if r.duplicate and not r.other_side)
                messages.success(request, f"{len(made)} transaksi kas dicatat" + (f"; {skipped} baris sudah pernah "
                    "diimpor dan dilewati" if skipped else "") + ".")
                return redirect("merchant-bank-accounts")
        except service.CashImportError as error:
            messages.error(request, str(error))
        except ValueError as error:
            messages.error(request, str(error))
    stop = service.problems(rows) if rows else []
    new = [r for r in rows or [] if not r.duplicate]
    return render(request, "merchant/cash_import.html", _merchant_context(request, store, rows=rows, text=text,
        categories=cats, choices=service.account_choices(store), banks=banks, default=default, stop=stop,
        new_count=len(new), duplicates=sum(1 for r in rows or [] if r.duplicate and not r.other_side),
        total_in=sum((r.amount for r in new if r.direction == "in" and r.amount and not r.transfer_with), 0),
        total_out=sum((r.amount for r in new if r.direction == "out" and r.amount and not r.transfer_with), 0),
        sales=service.sales_warning(rows) if rows else 0, idem_key=idempotency.new_key(),
        can_edit=can(request.user, store, "books.edit")))
