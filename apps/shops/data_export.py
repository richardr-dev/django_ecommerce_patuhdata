"""Ekspor semua data perusahaan (2026-12-19, user chose "client data export" for the Konsol partner): one ZIP with a
CSV per table of the company's books, sales, purchases, stock and contacts, for a client who leaves, an auditor, or
a backup the client keeps. Every row is filtered on the company. Secrets (encrypted tokens, keys, passwords) are
never written. ``README.txt`` lists every file with its row count.

Built from the model list ``TABLES``; each model's path to the company is found from its fields (``store`` itself,
else one foreign key whose model has ``store``), so a new column is exported without a change here."""
import csv
import io
import zipfile
from datetime import date, datetime
from decimal import Decimal

from django.apps import apps
from django.conf import settings
from django.utils import timezone

# (file name, app label.Model). Order = the order a reader goes through the books.
TABLES = [
    ("akun", "accounting.Account"),
    ("jurnal", "accounting.JournalEntry"),
    ("jurnal_baris", "accounting.JournalLine"),
    ("rekening_kas_bank", "accounting.BankAccount"),
    ("kas_bank_transaksi", "accounting.CashTransaction"),
    ("kas_bank_transaksi_baris", "accounting.CashTransactionLine"),
    ("pelanggan", "shops.Customer"),
    ("invoice", "tax.Invoice"),
    ("invoice_baris", "tax.InvoiceItem"),
    ("invoice_pembayaran", "tax.InvoicePayment"),
    ("nota_kredit", "tax.CreditNote"),
    ("nota_kredit_baris", "tax.CreditNoteItem"),
    ("penerimaan_pelanggan", "tax.CustomerReceipt"),
    ("kredit_pelanggan", "tax.CustomerCredit"),
    ("giro", "tax.Giro"),
    ("giro_pembagian", "tax.GiroLine"),
    ("tukar_faktur", "tax.InvoiceHandover"),
    ("tukar_faktur_baris", "tax.InvoiceHandoverLine"),
    ("pesanan", "orders.Order"),
    ("pesanan_baris", "orders.OrderItem"),
    ("supplier", "accounting.Supplier"),
    ("tagihan", "accounting.Bill"),
    ("tagihan_baris", "accounting.BillItem"),
    ("tagihan_pembayaran", "accounting.BillPayment"),
    ("biaya", "accounting.Expense"),
    ("aset_tetap", "accounting.FixedAsset"),
    ("kategori", "catalog.Category"),
    ("produk", "catalog.Product"),
    ("produk_varian", "catalog.ProductVariant"),
    ("gudang", "catalog.Warehouse"),
    ("stok_per_gudang", "catalog.InventoryLevel"),
    ("stok_varian_per_gudang", "catalog.VariantStock"),
    ("mutasi_stok", "orders.InventoryMovement"),
    ("penyesuaian_stok", "accounting.StockAdjustment"),
    ("penyesuaian_stok_baris", "accounting.StockAdjustmentLine"),
    ("resep", "kitchen.Recipe"), ("resep_bahan", "kitchen.RecipeLine"), ("masakan", "kitchen.Cooking"),
    ("masakan_bahan", "kitchen.CookingLine"),
    ("toko_marketplace", "channels.SalesChannel"),
    ("toko_marketplace_profil", "channels.ShopTerm"),
    ("penghasilan_marketplace", "channels.ChannelOrderIncome"),
    ("penyelesaian_lanjutan_marketplace", "channels.LaterSettlement"),
    ("tindak_lanjut_pesanan_marketplace", "channels.OrderCheck"),
    ("batas_pemeriksaan_marketplace", "channels.CheckLimits"),
    ("file_impor", "channels.ImportedFile"),
    ("file_impor_baris", "channels.ImportedRow"),
    ("kewajiban_perusahaan", "tax.ComplianceDuty"),
    ("kewajiban_selesai", "tax.TaxFiling"),
    ("mitra", "settlements.ConsignmentPartner"),
    ("harga_mitra", "settlements.PartnerProductPrice"),
    ("riwayat_aktivitas", "shops.AuditLog"),
    ("desain_cetak", "shops.PrintLayout"),
]
SECRET_WORDS = ("encrypted", "secret", "password", "token", "credential", "api_key", "key_hash")


class ExportError(ValueError):
    pass


def store_path(model):
    """The lookup from ``model`` to its company: ``"store"``, ``"invoice__store"``…, or None."""
    names = {field.name for field in model._meta.get_fields()}
    if "store" in names:
        return "store"
    for field in model._meta.get_fields():
        if field.many_to_one and field.related_model is not None and not field.auto_created:
            related = {f.name for f in field.related_model._meta.get_fields()}
            if "store" in related:
                return f"{field.name}__store"
    for field in model._meta.get_fields():      # one step further: a follow-up of an order of a shop
        if field.many_to_one and field.related_model is not None and not field.auto_created:
            for parent in field.related_model._meta.get_fields():
                if parent.many_to_one and parent.related_model is not None and any(
                        f.name == "store" for f in parent.related_model._meta.get_fields()):
                    return f"{field.name}__{parent.name}__store"
    return None


def _columns(model):
    return [field for field in model._meta.concrete_fields
        if not any(word in field.name.lower() for word in SECRET_WORDS)]


def _cell(value):
    if value is None:
        return ""
    if isinstance(value, datetime):
        return timezone.localtime(value).strftime("%Y-%m-%d %H:%M:%S") if timezone.is_aware(value) else str(value)
    if isinstance(value, (date, Decimal)):
        return str(value)
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (dict, list)):
        import json
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def tables(store):
    """``[(file name, model, queryset)]`` for every table that exists and belongs to a company."""
    out = []
    for name, label in TABLES:
        try:
            model = apps.get_model(label)
        except LookupError:
            continue
        path = store_path(model)
        if path is None:
            continue
        out.append((name, model, model.objects.filter(**{path: store}).order_by("pk")))
    return out


def build(store, target):
    """Write the ZIP into the file object ``target``; returns ``{file name: row count}``."""
    counts = {}
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, model, rows in tables(store):
            columns = _columns(model)
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            writer.writerow([field.attname for field in columns])
            count = 0
            for values in rows.values_list(*[field.attname for field in columns]).iterator(chunk_size=2000):
                writer.writerow([_cell(value) for value in values])
                count += 1
            archive.writestr(f"{name}.csv", "﻿" + buffer.getvalue())   # BOM: Excel reads it as UTF-8
            counts[name] = count
        platform = getattr(settings, "PLATFORM_NAME", "Patuhdata")
        lines = [f"{platform} · Ekspor data {store.name}", f"Dibuat {timezone.localtime():%d/%m/%Y %H:%M}", "",
            "Satu file CSV per tabel (UTF-8, koma). Kolom *_id menunjuk ke kolom id tabel lain.",
            "Kunci, token dan kata sandi tidak ikut diekspor.", "", "File dan jumlah baris:"]
        lines += [f"- {name}.csv: {count}" for name, count in counts.items()]
        archive.writestr("README.txt", "\n".join(lines) + "\n")
    return counts


def export(store, *, actor, reason):
    """The export as ``(file name, bytes)``, logged in the company's own history and the platform log."""
    from . import platform_log
    from .audit import log
    reason = (reason or "").strip()
    if len(reason) < 5:
        raise ExportError("Tulis alasan ekspor (paling sedikit 5 huruf), misalnya permintaan klien atau audit.")
    buffer = io.BytesIO()
    counts = build(store, buffer)
    total = sum(counts.values())
    log(store, actor, "data.exported", store, reason=reason, rows=total)
    platform_log.log(actor, "company.data_exported", "Perusahaan", store.name,
        {"alasan": [None, reason[:200]], "baris": [None, total]}, store=store)
    stamp = timezone.localtime().strftime("%Y%m%d-%H%M")
    return f"data-{store.slug}-{stamp}.zip", buffer.getvalue()
