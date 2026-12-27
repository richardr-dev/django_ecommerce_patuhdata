from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count
from django.shortcuts import render

from apps.accounting.models import BankAccount
from apps.orders.views import _merchant_context, _require_roles, _staff_store
from apps.shops.models import AuditLog
from apps.shops.permissions import roles

from . import import_files
from .income import import_income
from .models import ChannelOrder, ChannelOrderIncome, SalesChannel
from .parsers.income import parse_income
from .services import ChannelImportError

INCOME_ROLES = roles("channels.income")
TIME_LIMIT = 40      # seconds of booking per upload: the server ends a request at 60


class IncomeUploadForm(forms.Form):
    channel = forms.ModelChoiceField(SalesChannel.objects.none(), label="Toko marketplace", empty_label="Pilih toko")
    file = forms.FileField(label="Laporan penghasilan (XLSX atau CSV)",
        help_text="Unduh dari menu Penghasilan / Settlement di Seller Center. Maks 10 MB.")
    release_date = forms.DateField(required=False, label="Tanggal pencairan (jika tidak ada di file)",
        widget=forms.DateInput(attrs={"type": "date"}))
    bank_account = forms.ModelChoiceField(BankAccount.objects.none(), required=False,
        empty_label="Rekening pencairan toko (bawaan)", label="Dana masuk ke rekening",
        help_text="Kosongkan: masuk ke saldo penjual toko itu bila sudah dibuat di Rekonsiliasi marketplace.")

    def __init__(self, *args, store, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["channel"].queryset = SalesChannel.objects.filter(store=store, is_active=True)
        shops = list(self.fields["channel"].queryset[:2])
        if len(shops) == 1:
            self.initial.setdefault("channel", shops[0].pk)
        from apps.accounting.bank import bank_accounts
        self.fields["bank_account"].queryset = BankAccount.objects.filter(
            pk__in=[a.pk for a in bank_accounts(store)])

    def clean_file(self):
        upload = self.cleaned_data["file"]
        if upload.size > 10 * 1024 * 1024:
            raise forms.ValidationError("File terlalu besar (maksimal 10 MB).")
        if not upload.name.lower().endswith((".csv", ".xlsx")):
            raise forms.ValidationError("Format tidak didukung. Gunakan .xlsx atau .csv.")
        return upload


def _missing(channel, numbers):
    """Orders of the report that were never imported, as one message; ``elsewhere``: the shops that do have them."""
    if not numbers:
        return None
    others = ChannelOrder.objects.filter(channel__store=channel.store, external_order_id__in=numbers).exclude(
        channel=channel).values("channel__name").annotate(n=Count("pk")).order_by("-n")
    return {"channel": channel, "count": len(numbers), "numbers": numbers[:30], "more": max(len(numbers) - 30, 0),
        "elsewhere": [{"name": row["channel__name"], "n": row["n"]} for row in others]}


@login_required(login_url="/login/")
def merchant_income_import(request):
    """Impor laporan penghasilan marketplace: biaya per pesanan dan pencairan dana."""
    store = _staff_store(request)
    _require_roles(request, store, INCOME_ROLES)
    form = IncomeUploadForm(request.POST or None, request.FILES or None, store=store,
        initial={"channel": request.GET["toko"]} if request.GET.get("toko", "").isdigit() else None)
    summary = None
    if request.method == "POST" and form.is_valid():
        channel, upload = form.cleaned_data["channel"], form.cleaned_data["file"]
        try:
            rows = parse_income(upload, upload.name)
            kept = import_files.keep_income(channel, upload, rows, actor=request.user)
            summary = import_income(channel, rows, actor=request.user, seconds=TIME_LIMIT,
                default_release=form.cleaned_data["release_date"],
                bank_account=form.cleaned_data["bank_account"] or channel.payout_bank_account)
            AuditLog.objects.create(store=store, actor=request.user, action="channel.income_imported",
                object_type="SalesChannel", object_id=str(channel.id),
                details={"file": upload.name[:200], "orders": summary["orders"], "payouts": summary["payouts"],
                    "errors": len(summary["errors"]), "imported_file": kept.pk})
            if summary["later"]:
                messages.success(request, f"{summary['later']} penyelesaian setelah pencairan (retur atau koreksi) dicatat.")
            if summary["orders"]:
                messages.success(request, f"{summary['orders']} pesanan dicocokkan dengan "
                    f"pencairan dana ({summary['payouts']} pencairan baru).")
        except (ChannelImportError, UnicodeDecodeError) as error:
            form.add_error("file", f"File tidak dapat dibaca: {error}")
    recent = ChannelOrderIncome.objects.filter(channel_order__channel__store=store).select_related(
        "channel_order__channel", "channel_order__order").order_by("-created_at")[:20]
    other_errors, missing = [], None
    if summary:
        missing = _missing(channel, summary["missing"])
        waiting = {f"{refund['order']}:" for refund in summary["refunds"]} | {f"{number}:" for number in summary["missing"]}
        other_errors = [e for e in summary["errors"] if not any(e.startswith(w) for w in waiting)]
    return render(request, "merchant/income_import.html", _merchant_context(request, store,
        form=form, summary=summary, recent=recent, other_errors=other_errors, missing=missing))
