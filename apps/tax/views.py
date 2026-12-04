import csv
from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q, Sum
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from apps.orders.access import get_customer_order_or_404
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops import permissions
from apps.shops.models import AuditLog
from apps.shops.permissions import roles

from .forms import BuyerNpwpForm, TaxProfileForm
from .models import Invoice
from .services import money, month_bounds, monthly_tax, tax_profile

VIEW_ROLES = roles("tax.view")
EDIT_ROLES = roles("tax.edit")


def _month(request):
    """(year, month) from ?month=YYYY-MM, defaulting to the current month."""
    today = timezone.localdate()
    try:
        year, month = (int(part) for part in request.GET.get("month", "").split("-"))
        if 2000 <= year <= today.year and 1 <= month <= 12:
            return year, month
    except ValueError:
        pass
    return today.year, today.month


def _warnings(store, profile):
    if profile.is_pkp and not store.tax_rate:
        return [("Anda PKP tetapi tarif PPN toko 0%. Atur tarif PPN di Brand & konten "
            "(11% untuk barang umum: 12% × DPP nilai lain 11/12).")]
    if not profile.is_pkp and store.tax_rate:
        return [(f"Toko memungut PPN {store.tax_rate}% padahal belum PKP. Non-PKP tidak boleh "
            "memungut PPN: ubah tarif menjadi 0% atau tandai PKP setelah dikukuhkan.")]
    return []


@login_required(login_url="/login/")
def merchant_tax(request):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    profile = tax_profile(store)
    form = TaxProfileForm(request.POST or None, instance=profile)
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        if form.is_valid():
            form.instance.store = store
            form.save()
            from .services import ensure_vat_rate
            if ensure_vat_rate(store, form.instance.is_pkp):
                messages.info(request, "Tarif PPN diatur ke 11% karena perusahaan PKP. Ubah di Brand & konten bila perlu.")
            AuditLog.objects.create(store=store, actor=request.user, action="tax_profile.updated",
                object_type="TaxProfile", object_id=str(form.instance.id),
                details={"is_pkp": form.instance.is_pkp, "regime": form.instance.pph_regime})
            messages.success(request, "Profil pajak disimpan. Berlaku untuk invoice berikutnya.")
            return redirect("merchant-tax")
    year, month = _month(request)
    report = monthly_tax(store, year, month, profile)
    invoices = Invoice.objects.filter(store=store, issued_on__range=(report.start, report.end))
    return render(request, "merchant/tax.html", _merchant_context(request, store, form=form,
        profile=profile, report=report, invoices=invoices[:100], month=f"{year}-{month:02d}",
        warnings=_warnings(store, profile)))


@login_required(login_url="/login/")
def merchant_invoice_register(request):
    """Invoices of one month as CSV, laid out for preparing Faktur Pajak in Coretax."""
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    year, month = _month(request)
    invoices = Invoice.objects.filter(store=store, issued_on__range=month_bounds(year, month)
        ).annotate(refunded=Sum("order__refunds__amount", default=0,
        filter=Q(order__refunds__status="succeeded"))).order_by("issued_on", "number")
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="invoice-{store.slug}-{year}-{month:02d}.csv"')
    writer = csv.writer(response)
    writer.writerow(["Nomor invoice", "Tanggal", "No. pesanan", "Nama pembeli",
        "NPWP/NIK pembeli", "Alamat pembeli", "DPP", "DPP nilai lain (11/12)", "Tarif PPN (%)",
        "PPN", "Ongkir", "Total", "Refund"])
    for invoice in invoices.iterator():
        # PKP selling ordinary goods at the 12% rate use 11/12 of the price as the tax base.
        other_base = money(invoice.tax_base * 11 / 12) if invoice.seller_is_pkp else ""
        writer.writerow([invoice.number, invoice.issued_on.isoformat(), invoice.order_id,
            invoice.buyer_name, invoice.buyer_npwp, invoice.buyer_address, money(invoice.tax_base),
            other_base, invoice.tax_rate, money(invoice.tax), money(invoice.shipping),
            money(invoice.total), money(invoice.refunded or 0)])
    return response


@login_required(login_url="/login/")
def merchant_invoice(request, invoice_id):
    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    invoice = get_object_or_404(Invoice.objects.select_related("order"), id=invoice_id,
        store=store)
    form = BuyerNpwpForm(request.POST or None, initial={"buyer_npwp": invoice.buyer_npwp})
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        if form.is_valid():
            invoice.buyer_npwp = form.cleaned_data["buyer_npwp"]
            invoice.save(update_fields=["buyer_npwp"])
            AuditLog.objects.create(store=store, actor=request.user,
                action="invoice.buyer_npwp_updated", object_type="Invoice",
                object_id=str(invoice.id), details={"number": invoice.number})
            messages.success(request, "NPWP pembeli disimpan.")
            return redirect("merchant-invoice", invoice.id)
    role_context = _merchant_context(request, store)
    return render(request, "tax/invoice.html", {"invoice": invoice, "form": form,
        "can_edit": role_context["merchant_role"] in EDIT_ROLES})


def order_invoice(request, order_id):
    """The buyer's copy, opened from the order page."""
    if not request.store:
        raise Http404
    order = get_customer_order_or_404(request, order_id)
    invoice = get_object_or_404(Invoice, order=order)
    return render(request, "tax/invoice.html", {"invoice": invoice})


@login_required(login_url="/login/")
def merchant_marketplace_tax(request):
    """Paket pajak marketplace: a month of marketplace sales, fees and PPh 22 for the accountant, with Excel."""
    from apps.accounting import exports
    from apps.channels import marketplace_tax

    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    year, month = _month(request)
    if request.GET.get("format") == "xlsx":
        return exports.response(exports.marketplace_tax_workbook(store, year, month),
            f"pajak-marketplace-{year}-{month:02d}.xlsx")
    start, end = month_bounds(year, month)
    return render(request, "merchant/marketplace_tax.html", _merchant_context(request, store,
        pack=marketplace_tax.build(store, start, end), report=monthly_tax(store, year, month),
        profile=tax_profile(store), month=f"{year}-{month:02d}"))


@login_required(login_url="/login/")
def merchant_spt_ppn(request):
    """Lembar kerja SPT Masa PPN: keluaran, masukan, kompensasi, dan yang harus disetor."""
    from . import spt

    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    year, month = _month(request)
    if request.method == "POST":
        _require_roles(request, store, EDIT_ROLES)
        _spt_settle_action(request, store, year, month)
        return redirect(f"{reverse('merchant-spt-ppn')}?month={year}-{month:02d}")
    data = spt.worksheet(store, year, month)
    profile = tax_profile(store)
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="spt-masa-ppn-{year}-{month:02d}.csv"'
        response.write("\ufeff")
        writer = csv.writer(response)
        writer.writerow(["Lembar kerja SPT Masa PPN", f"{month:02d}/{year}", profile.legal_name or store.name,
            profile.npwp])
        for label, value in (("DPP penyerahan", data["dpp_out"]), ("DPP retur", data["dpp_returns"]),
                ("PPN keluaran", data["out"]), ("PPN masukan", data["in"]), ("PPN keluaran dikurangi masukan", data["net"]),
                ("Kompensasi dari masa sebelumnya", data["carry_in"]), ("PPN kurang bayar (disetor)", data["to_pay"]),
                ("PPN lebih bayar (dikompensasikan)", data["overpaid"])):
            writer.writerow([label, value])
        writer.writerow([])
        writer.writerow(["PPN KELUARAN", "Nomor invoice", "Tanggal", "Pembeli", "NPWP", "DPP", "PPN"])
        if data["digunggung"]["count"]:
            writer.writerow(["", f"{data['digunggung']['count']} struk kasir (digunggung)", "", "", "",
                data["digunggung"]["dpp"], data["digunggung"]["tax"]])
        for invoice in data["sales"]:
            writer.writerow(["", invoice.number, invoice.issued_on.isoformat(), invoice.buyer_name,
                invoice.buyer_npwp, invoice.tax_base, invoice.tax])
        writer.writerow([])
        writer.writerow(["PPN MASUKAN", "Nomor faktur", "Tanggal", "Penjual", "NPWP", "DPP", "PPN"])
        for bill in data["purchases"]:
            writer.writerow(["", bill.number, bill.bill_date.isoformat(), bill.supplier.name, bill.supplier.npwp,
                bill.subtotal, bill.tax])
        for expense in data["expenses"]:
            writer.writerow(["", "", expense.date.isoformat(), expense.vendor or expense.description, "",
                expense.amount - expense.input_vat, expense.input_vat])
        return response
    from apps.accounting.bank import bank_accounts
    from apps.accounting.models import JournalEntry
    settled = spt.settlement(store, year, month)
    if settled is not None:
        settled = JournalEntry.objects.prefetch_related("lines__account").get(pk=settled.pk)
    return render(request, "merchant/spt_ppn.html", _merchant_context(request, store, w=data, profile=profile,
        month=f"{year}-{month:02d}", month_label=data["start"], settled=settled, banks=bank_accounts(store),
        can_settle=permissions.can(request.user, store, "tax.edit"),
        settle_default=min(data["deadline"], max(timezone.localdate(), data["end"] + timedelta(days=1)))))


def _spt_settle_action(request, store, year, month):
    """Setor PPN: record the masa in the books, or take a wrong record back."""
    from apps.accounting.models import BankAccount
    from apps.shops import audit

    from . import spt
    try:
        if request.POST.get("action") == "unsettle":
            reversal = spt.unsettle(store, year, month, actor=request.user)
            if reversal is not None:
                audit.log(store, request.user, "tax.ppn_unsettled", reversal, masa=f"{year}-{month:02d}")
            messages.success(request, f"Catatan setor PPN masa {month:02d}/{year} dibatalkan.")
            return
        try:
            paid_on = date.fromisoformat(request.POST.get("date", ""))
        except ValueError:
            messages.error(request, "Tanggal setor tidak valid.")
            return
        bank = BankAccount.objects.filter(store=store, pk=request.POST.get("bank") or 0).first()
        entry = spt.settle(store, year, month, date=paid_on, bank_account=bank,
            reference=request.POST.get("reference", "").strip()[:80], actor=request.user)
        audit.log(store, request.user, "tax.ppn_settled", entry, masa=f"{year}-{month:02d}")
        messages.success(request, f"Setor PPN masa {month:02d}/{year} dicatat di pembukuan.")
    except spt.SettlementError as error:
        messages.error(request, str(error))


@login_required(login_url="/login/")
def merchant_faktur_xml(request):
    """Faktur Pajak Keluaran as ImporFK.xml for the Coretax import screen (not import-tested; see faktur.XML_NOTE)."""
    from django.http import HttpResponse

    from . import faktur

    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    year, month = _month(request)
    xml, skipped, warnings, digunggung = faktur.xml_document(store, year, month)
    if xml is None:
        messages.error(request, "Tidak ada faktur yang bisa dibuat XML-nya bulan ini."
            + ("".join(f" {number}: {why}." for number, why in skipped[:5]) or " Tidak ada invoice ber-PPN."))
        return redirect(f"{reverse('merchant-spt-ppn')}?month={year}-{month:02d}")
    if skipped:
        messages.warning(request, f"{len(skipped)} faktur tidak dimasukkan ke XML: "
            + "; ".join(f"{number} ({why})" for number, why in skipped[:5]))
    if digunggung:
        messages.info(request, f"{digunggung} struk kasir tanpa NPWP/NIK dilaporkan sebagai digunggung, "
            "tidak dimasukkan ke XML ini.")
    for text in warnings[:3]:
        messages.warning(request, text)
    response = HttpResponse(xml, content_type="application/xml; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="ImporFK-{year}-{month:02d}.xml"'
    return response


@login_required(login_url="/login/")
def merchant_retur_masukan(request):
    """The month's purchase returns in DJP's Retur Faktur PM Excel template, for the Coretax converter."""
    from apps.accounting.exports import response as xlsx_response

    from . import faktur

    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    year, month = _month(request)
    wb, count = faktur.retur_masukan_workbook(store, year, month)
    if not count:
        messages.info(request, "Tidak ada retur pembelian (nota debit) ber-PPN bulan ini.")
        return redirect(f"{reverse('merchant-spt-ppn')}?month={year}-{month:02d}")
    return xlsx_response(wb, f"retur-faktur-masukan-{year}-{month:02d}.xlsx")


@login_required(login_url="/login/")
def merchant_faktur_export(request):
    """Faktur Pajak Keluaran worksheet for a month (one row per line, problems flagged)."""
    from apps.accounting.exports import response as xlsx_response

    from . import faktur

    store = _staff_store(request)
    _require_roles(request, store, VIEW_ROLES)
    year, month = _month(request)
    wb, _data = faktur.workbook(store, year, month)
    return xlsx_response(wb, f"faktur-keluaran-{year}-{month:02d}.xlsx")
