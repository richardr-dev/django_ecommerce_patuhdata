"""Saldo awal › Piutang per invoice: the old system's unpaid invoices, one by one or pasted from Excel."""
import datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.models import Customer
from apps.shops.permissions import can, roles
from apps.tax import opening_invoices as service
from apps.tax.models import Invoice

from . import idempotency

SCOPE = "opening_invoice"


def _date(text):
    try:
        return datetime.date.fromisoformat(text) if text else None
    except ValueError:
        raise service.OpeningInvoiceError("Tanggal tidak terbaca.") from None


def _amount(text):
    try:
        return Decimal(str(text or "0").replace(".", "").replace(",", "") or "0")
    except InvalidOperation:
        raise service.OpeningInvoiceError("Sisa tagihan tidak terbaca.") from None


def _one(store, post, actor):
    name = post.get("customer", "").strip()
    if not name:
        raise service.OpeningInvoiceError("Isi nama pelanggan.")
    customer = service.find_customer(store, name) or Customer.objects.create(store=store, name=name[:120],
        source=Customer.SOURCE_OPENING)
    return [service.create_opening_invoice(store, customer=customer, number=post.get("number", ""),
        issued_on=_date(post.get("issued_on")), due_date=_date(post.get("due_date")),
        amount=_amount(post.get("amount")), actor=actor)]


@login_required(login_url="/login/")
def merchant_opening_invoices(request):
    store = _staff_store(request)
    _require_roles(request, store, roles("books.view"))
    post = request.POST if request.method == "POST" else {}
    if request.method == "POST":
        _require_roles(request, store, roles("books.edit"))
        idem = post.get("idem", "")
        if idempotency.claim(store, SCOPE, idem) is not None:
            messages.info(request, "Sudah dicatat.")
            return redirect("merchant-opening-invoices")
        try:
            if post.get("action") == "paste":
                created = service.import_rows(store, service.parse(post.get("rows", "")), actor=request.user)
            else:
                created = _one(store, post, request.user)
        except service.InvoiceError as error:
            idempotency.release(store, SCOPE, idem)
            messages.error(request, str(error))
        else:
            idempotency.finish(store, SCOPE, idem, created[-1].pk)
            messages.success(request, f"{len(created)} invoice saldo awal dicatat." if len(created) > 1
                else f"Invoice {created[0].number} dicatat sebagai saldo awal.")
            return redirect("merchant-opening-invoices")
    invoices = list(service.opening_invoices(store))
    count, original, owed = service.totals(store)
    return render(request, "merchant/opening_invoices.html", _merchant_context(request, store,
        invoices=invoices, count=count, original=original, owed=owed,
        lump=service.receivable_in_opening_entry(store), start=service.books_start(store),
        customers=Customer.objects.filter(store=store).order_by("name").values_list("name", flat=True)[:2000],
        can_edit=can(request.user, store, "books.edit"), post=post, idem_key=idempotency.new_key(),
        void=Invoice.STATUS_VOID))


# ── Saldo awal › Utang per tagihan ──────────────────────────────────────────

BILL_SCOPE = "opening_bill"


def _one_bill(store, post, actor):
    from . import opening_bills
    from .models import Supplier
    name = post.get("supplier", "").strip()
    if not name:
        raise opening_bills.OpeningBillError("Isi nama supplier.")
    supplier = opening_bills.find_supplier(store, name) or Supplier.objects.create(store=store, name=name[:160])
    return [opening_bills.create_opening_bill(store, supplier=supplier, number=post.get("number", ""),
        bill_date=_date(post.get("bill_date")), due_date=_date(post.get("due_date")),
        amount=_amount(post.get("amount")), actor=actor)]


@login_required(login_url="/login/")
def merchant_opening_bills(request):
    from . import opening_bills
    from .models import Bill, Supplier
    from .payables import PayableError
    store = _staff_store(request)
    _require_roles(request, store, roles("books.view"))
    post = request.POST if request.method == "POST" else {}
    if request.method == "POST":
        _require_roles(request, store, roles("books.edit"))
        idem = post.get("idem", "")
        if idempotency.claim(store, BILL_SCOPE, idem) is not None:
            messages.info(request, "Sudah dicatat.")
            return redirect("merchant-opening-bills")
        try:
            if post.get("action") == "paste":
                created = opening_bills.import_rows(store, opening_bills.parse(post.get("rows", "")), actor=request.user)
            else:
                created = _one_bill(store, post, request.user)
        except (PayableError, service.InvoiceError) as error:
            idempotency.release(store, BILL_SCOPE, idem)
            messages.error(request, str(error))
        else:
            idempotency.finish(store, BILL_SCOPE, idem, str(created[-1].pk))
            messages.success(request, f"{len(created)} tagihan saldo awal dicatat." if len(created) > 1
                else f"Tagihan {created[0].number} dicatat sebagai saldo awal.")
            return redirect("merchant-opening-bills")
    count, original, owed = opening_bills.totals(store)
    return render(request, "merchant/opening_bills.html", _merchant_context(request, store,
        bills=list(opening_bills.opening_bills(store)), count=count, original=original, owed=owed,
        lump=opening_bills.payable_in_opening_entry(store), start=opening_bills.books_start(store),
        suppliers=Supplier.objects.filter(store=store).order_by("name").values_list("name", flat=True)[:2000],
        can_edit=can(request.user, store, "books.edit"), post=post, idem_key=idempotency.new_key(),
        void=Bill.STATUS_VOID))


# ── Saldo awal › Neraca saldo Accurate (migration on a cut-off date) ────────

def _migration_steps(store, imported):
    """The migration in the order it must be done: master data and stock before the Saldo awal is posted."""
    from django.urls import reverse

    from apps.catalog.models import Product

    from .models import Bill, Supplier
    customers = Customer.objects.filter(store=store).count()
    suppliers = Supplier.objects.filter(store=store).count()
    products = Product.objects.filter(store=store).count()
    with_cost = Product.objects.filter(store=store, cost_price__gt=0).count()
    opening_ar = Invoice.objects.filter(store=store, order__order_type="opening").exclude(
        status=Invoice.STATUS_VOID).count()
    opening_ap = Bill.objects.filter(store=store, is_opening=True).exclude(status="void").count()
    posted = bool(imported and imported.posted_at)
    return [
        ("Pelanggan", f"{customers} pelanggan", customers > 0, reverse("merchant-customer-import")),
        ("Supplier", f"{suppliers} supplier", suppliers > 0, reverse("merchant-supplier-import")),
        ("Produk dan harga pokok", f"{products} produk, {with_cost} dengan harga pokok",
         products > 0 and with_cost == products, reverse("merchant-product-import")),
        ("Stok per gudang per tanggal mulai", f"nilai stok {_stock_value(store)}", _stock_value(store) != "Rp0",
         reverse("merchant-opening-stock")),
        ("Piutang per invoice yang belum lunas", f"{opening_ar} invoice", opening_ar > 0,
         reverse("merchant-opening-invoices")),
        ("Utang per tagihan yang belum lunas", f"{opening_ap} tagihan", opening_ap > 0,
         reverse("merchant-opening-bills")),
        ("Neraca saldo lama → Saldo awal", "sudah diposting" if posted else (
            "diunggah, belum diposting" if imported else "belum diunggah"), posted, ""),
        ("Aset tetap lama didaftarkan (penyusutan berlanjut)", _assets_detail(store), posted and not _assets_left(store),
         reverse("merchant-assets")),
    ]


def _stock_value(store):
    from .inventory import stock_valuation
    value = stock_valuation(store)
    return f"Rp{value['shelf_value'] + value['mitra_value']:,.0f}".replace(",", ".")


def _assets_left(store):
    from .ledger import account_balances
    from .models import FixedAsset
    book = sum((a.balance for a in account_balances(store) if a.code == "1600"), Decimal(0))
    registered = sum((a.cost for a in FixedAsset.objects.filter(store=store, status=FixedAsset.ACTIVE)), Decimal(0))
    return max(book - registered, Decimal(0))


def _assets_detail(store):
    left = _assets_left(store)
    return f"aset tetap Rp{left:,.0f} belum terdaftar".replace(",", ".") if left else "semua terdaftar"


@login_required(login_url="/login/")
def merchant_opening_trial_balance(request):
    from . import trial_balance as tb
    from .models import Account, TrialBalanceImport

    store = _staff_store(request)
    _require_roles(request, store, roles("books.view"))
    imported = TrialBalanceImport.objects.filter(store=store).first()
    if request.method == "POST":
        _require_roles(request, store, roles("books.edit"))
        action = request.POST.get("action")
        try:
            if action == "upload":
                day = _date(request.POST.get("date", ""))
                upload = request.FILES.get("file")
                if not day:
                    raise tb.TrialBalanceError("Isi tanggal mulai (tanggal neraca saldo).")
                if not upload:
                    raise tb.TrialBalanceError("Pilih file neraca saldo (.xlsx atau .csv).")
                imported = tb.upload(store, upload, date=day, actor=request.user)
                messages.success(request, f"{imported.rows.count()} akun dibaca. Periksa tujuan tiap akun, lalu posting.")
            elif action == "credits":
                made = tb.add_opening_credits(store, request.POST.get("rows", ""), actor=request.user)
                messages.success(request, f"{len(made)} uang muka pelanggan dicatat sebagai kredit pelanggan.")
            elif action == "withholdings":
                made = tb.add_opening_withholdings(store, request.POST.get("rows", ""), actor=request.user)
                messages.success(request, f"{len(made)} PPh belum disetor dicatat; setor lewat PPh dipotong.")
            elif action == "supplier_advances":
                made = tb.add_opening_supplier_advances(store, request.POST.get("rows", ""), actor=request.user)
                messages.success(request, f"{len(made)} uang muka pembelian dicatat; pakai di tagihan supplier "
                    "berikutnya.")
            elif action in {"map", "post"} and imported:
                tb.set_targets(imported, {int(key[2:]): value for key, value in request.POST.items()
                    if key.startswith("t_") and key[2:].isdigit()})
                if action == "post":
                    tb.post(imported, actor=request.user)
                    from apps.shops import audit
                    audit.log(store, request.user, "opening.trial_balance_posted", imported,
                        date=str(imported.date), rows=imported.rows.count())
                    messages.success(request, "Saldo awal dari neraca saldo diposting. Cocokkan tiap akun di bawah.")
                else:
                    messages.success(request, "Tujuan akun disimpan.")
        except (tb.TrialBalanceError, service.OpeningInvoiceError) as error:
            messages.error(request, str(error))
        return redirect("merchant-opening-trial-balance")
    result = tb.check(imported) if imported and not imported.posted_at else None
    comparison = tb.compare(imported) if imported and imported.posted_at else None
    accounts = [(f"a{a.pk}", f"{a.code} {a.name}") for a in Account.objects.filter(store=store).order_by("code")]
    return render(request, "merchant/opening_trial_balance.html", _merchant_context(request, store,
        imported=imported, result=result, comparison=comparison, accounts=accounts,
        steps=_migration_steps(store, imported), can_edit=can(request.user, store, "books.edit"),
        details=tb.details(store) if imported and imported.posted_at else [],
        documents=tb.DOCUMENT_ACCOUNTS))


@login_required(login_url="/login/")
def merchant_opening_stock(request):
    """Saldo awal › Stok per gudang: paste or upload ``SKU; gudang; jumlah; harga pokok``; Periksa, then Simpan."""
    from . import opening_stock as service
    from .stock_adjustments import books_started

    store = _staff_store(request)
    _require_roles(request, store, roles("books.view"))
    rows, text = None, request.POST.get("rows", "")
    if request.method == "POST":
        _require_roles(request, store, roles("books.edit"))
        try:
            upload = request.FILES.get("file")
            raw = service.rows_from_file(upload) if upload else service.rows_from_text(text)
            if upload:
                text = "\n".join(";".join(str(c) for c in row[1:]) for row in raw)
            rows = service.plan(store, raw)
            if request.POST.get("action") == "save":
                changed, made = service.apply(store, rows, actor=request.user)
                from apps.shops.models import AuditLog
                AuditLog.objects.create(store=store, actor=request.user, action="opening.stock_imported",
                    object_type="Store", object_id=str(store.pk), details={"rows": len(rows), "changed": changed})
                messages.success(request, f"Stok {changed} baris disimpan" + ("; gudang baru: "
                    + ", ".join(w.name for w in made) if made else "") + ".")
                return redirect("merchant-opening-stock")
        except (service.OpeningStockError, ValueError) as error:
            messages.error(request, str(error))
    return render(request, "merchant/opening_stock.html", _merchant_context(request, store, rows=rows, text=text,
        bad=sum(1 for r in rows or [] if r.error), value=service.total_value(rows) if rows else 0,
        started=books_started(store), can_edit=can(request.user, store, "books.edit")))
