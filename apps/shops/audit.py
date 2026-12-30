"""The history of one document: who did what, and when. Read from the audit log, so the page
shows exactly what was recorded and nothing is added by hand."""
from .models import AuditLog

LABELS = {
    "analysis.digest_set": "Ringkasan analisis mingguan diatur", "analysis.digest_sent": "Ringkasan analisis dikirim",
    "analysis.pack_exported": "Paket analisis diunduh",
    "stock_adjustment.posted": "Penyesuaian stok dibukukan", "stock_adjustment.voided": "Penyesuaian stok dibatalkan",
    "payroll.created": "Penggajian disusun", "payroll.updated": "Penggajian dihitung ulang",
    "payroll.posted": "Penggajian diposting", "payroll.paid": "Gaji dibayar", "payroll.bpjs_paid": "BPJS disetor",
    "payroll.voided": "Penggajian dibatalkan", "employee.created": "Karyawan ditambahkan",
    "employee.updated": "Data karyawan diubah", "bill.opening_created": "Tagihan saldo awal dicatat",
    "credit_hold.policy_updated": "Aturan tahan kredit diubah",
    "invoice.credit_hold_override": "Disetujui melewati tahan kredit",
    "invoice.created": "Invoice dibuat", "invoice.updated": "Invoice diubah",
    "invoice.paid": "Pembayaran dicatat", "invoice.voided": "Invoice dibatalkan",
    "invoice.payment_voided": "Pembayaran invoice dibatalkan", "invoice.reissued": "Diterbitkan ulang (pengganti)",
    "invoice.backdated": "Invoice bertanggal mundur (disetujui)",
    "invoice_rules.backdate_set": "Batas tanggal mundur invoice diubah",
    "invoice_rules.lock_on": "Kunci invoice setelah terbit dinyalakan",
    "invoice_rules.lock_off": "Kunci invoice setelah terbit dimatikan",
    "invoice.sent": "Invoice dikirim", "bill.created": "Tagihan dibuat", "bill.paid": "Pembayaran tagihan",
    "bill.voided": "Tagihan dibatalkan", "bill.payment_voided": "Pembayaran tagihan dibatalkan", "bill.advance_applied": "Dibayar dari uang muka",
    "bill.advance_unapplied": "Pemakaian uang muka dibatalkan", "supplier_advance.paid": "Uang muka dibayar",
    "supplier_advance.refunded": "Uang muka dikembalikan supplier", "supplier_advance.voided": "Uang muka dibatalkan", "bill.attachment": "Lampiran ditambahkan",
    "giro.created": "Giro dicatat", "giro.cleared": "Giro cair", "giro.bounced": "Giro ditolak bank",
    "giro.voided": "Giro dibatalkan", "giro.payment_voided": "Pencairan giro dibatalkan",
    "handover.created": "Tukar faktur dibuat", "handover.promised": "Janji bayar dicatat", "handover.voided": "Tukar faktur dibatalkan",
    "journal.created": "Jurnal dicatat", "journal.reversed": "Jurnal dibalik",
    "credit_note.created": "Nota kredit dibuat", "credit_note.voided": "Nota kredit dibatalkan",
    "quote.saved": "Penawaran disimpan", "quote.invoiced": "Penawaran dijadikan invoice",
    "sales_order.created": "Pesanan dibuat", "sales_order.reserved": "Stok dicadangkan", "sales_order.closed": "Pesanan ditutup",
    "sales_order.placed": "Dipesan pelanggan lewat tautan", "sales_order.accepted": "Pesanan diterima",
    "sales_order.rejected": "Pesanan ditolak", "expense.created": "Biaya dicatat", "expense.removed": "Biaya dihapus",
    "return.created": "Retur dicatat", "return.status_updated": "Status retur berubah",
    "return.settle_refund": "Retur diselesaikan (refund)", "return.settle_exchange": "Retur diselesaikan (tukar)",
    "return.settled_at_once": "Retur dicatat dan diselesaikan (barang sudah diterima)",
    "cash.created": "Transaksi kas dicatat", "cash.voided": "Transaksi kas dibatalkan",
    "approval.requested": "Diajukan untuk persetujuan", "approval.approved": "Disetujui",
    "approval.rejected": "Ditolak", "attachment.added": "Lampiran ditambahkan",
    "attachment.removed": "Lampiran dihapus",
    "pos.shift_opened": "Shift kasir dibuka", "pos.shift_closed": "Shift kasir ditutup",
    "pos.sale_voided": "Struk kasir dibatalkan", "pos.refund": "Retur/refund kasir",
    "pos.paid_out": "Kas keluar kasir", "pos.paid_in": "Kas masuk kasir",
    "pos.shift_variance_approved": "Selisih kas shift disetujui",
    "products.created": "Produk dibuat", "products.updated": "Produk diubah",
    "product.bulk_changed": "Diubah sekaligus dari daftar produk",
    "recipe.created": "Resep dibuat", "recipe.updated": "Resep diubah", "recipe.enabled": "Resep dipakai lagi",
    "recipe.disabled": "Resep tidak dipakai", "cooking.created": "Masakan dicatat", "cooking.voided": "Masakan dibatalkan",
    "settlement.price_changed": "Harga khusus mitra diubah",
    "flash_sale.created": "Kampanye dibuat", "flash_sale.changed": "Kampanye diubah",
    "flash_sale.items_set": "Barang kampanye disimpan", "flash_sale.cancelled": "Kampanye dibatalkan",
}


def trail(store, obj, limit=40):
    """Audit entries for ``obj`` (a model instance), newest first."""
    rows = AuditLog.objects.filter(store=store, object_type=type(obj).__name__, object_id=str(obj.pk)
        ).select_related("actor").order_by("-created_at")[:limit]
    return [{"when": row.created_at, "who": row.actor.get_username() if row.actor else "Sistem",
        "what": LABELS.get(row.action, row.action), "details": row.details} for row in rows]


def log(store, actor, action, obj, **details):
    AuditLog.objects.create(store=store, actor=actor, action=action, object_type=type(obj).__name__,
        object_id=str(obj.pk), details={k: str(v) for k, v in details.items()})
