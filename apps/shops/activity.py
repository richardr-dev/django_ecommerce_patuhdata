"""Log aktivitas: who did what in this store, from the audit log every change already writes.
Owners and store admins only; read-only."""
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import render

from .audit import LABELS
from .models import AuditLog

GROUPS = {"order": "Pesanan", "refund": "Refund", "payment": "Pembayaran", "products": "Produk", "product": "Produk",
    "variants": "Produk", "sku_alias": "Produk", "recipe": "Produk", "cooking": "Stok", "inventory": "Stok", "stock_adjustment": "Stok", "opening": "Saldo awal",
    "staff": "Staf", "user": "Staf", "security": "Keamanan", "store": "Perusahaan", "company": "Perusahaan",
    "settings": "Perusahaan", "delivery": "Perusahaan", "tax_profile": "Pajak", "tax": "Pajak", "partner": "Akses partner",
    "billing": "Langganan", "subscription": "Langganan", "plan": "Langganan", "renewals": "Langganan",
    "credits": "Kredit baca dokumen", "channel": "Marketplace", "order_check": "Marketplace", "marketplace": "Marketplace",
    "marketplace_adjustment": "Marketplace", "flash_sale": "Marketplace", "import_file": "Marketplace",
    "payouts": "Marketplace", "campaign_link": "Promosi", "coupons": "Promosi", "gift_card": "Promosi",
    "campaigns": "Promosi", "flash-sales": "Promosi", "broadcast": "Promosi", "whatsapp": "WhatsApp",
    "expense": "Keuangan", "cash": "Keuangan", "giro": "Keuangan", "bank_statement": "Keuangan", "payment_settings": "Keuangan",
    "budget": "Keuangan", "approval": "Persetujuan", "journal": "Pembukuan", "year": "Pembukuan", "report": "Laporan",
    "export": "Laporan", "analysis": "Laporan", "data": "Laporan", "intercompany": "Pembukuan", "group": "Pembukuan",
    "compliance": "Pajak", "invoice": "Penjualan", "invoice_rules": "Penjualan",
    "credit_note": "Penjualan", "sales_order": "Penjualan", "quote": "Penjualan", "return": "Penjualan", "receipts": "Penjualan", "handover": "Penjualan",
    "price_list": "Penjualan", "salesperson": "Penjualan", "credit_hold": "Penjualan", "customer": "Pelanggan",
    "customers": "Pelanggan", "privacy": "Pelanggan", "bill": "Pembelian", "bills": "Pembelian", "suppliers": "Pembelian",
    "supplier_advance": "Pembelian", "debit_note": "Pembelian", "document": "Pembelian", "payroll": "Penggajian",
    "employee": "Penggajian", "pos": "Kasir", "settlement": "Mitra", "api_key": "API", "api_access": "API",
    "integration": "Integrasi", "print_layout": "Label & struk", "platform_payout": "Pencairan dana", "reseller": "Partner", "system": "Sistem"}
VERBS = {"created": "membuat", "updated": "mengubah", "invited": "mengundang", "removed": "menghapus",
    "deleted": "menghapus", "changed": "mengubah", "price_changed": "mengubah harga khusus", "saved": "menyimpan", "voided": "membatalkan", "promised": "mencatat janji bayar", "posted": "membukukan",
    "paid": "mencatat pembayaran", "sent": "mengirim", "settled": "menyelesaikan", "unsettled": "membatalkan penyelesaian",
    "opened": "membuka", "closed": "menutup", "reopened": "membuka kembali", "revoked": "mencabut", "merged": "menggabungkan",
    "enabled": "mengaktifkan", "disabled": "menonaktifkan", "activated": "mengaktifkan", "deactivated": "menonaktifkan",
    "tested": "menguji", "added": "menambah", "exported": "mengunduh data", "downloaded": "mengunduh",
    "role_changed": "mengubah peran", "sites_changed": "mengubah lokasi", "menu_changed": "mengatur menu",
    "password_set": "mengatur kata sandi", "password_link": "membuat tautan kata sandi",
    "password_changed": "mengganti kata sandinya sendiri", "profile_changed": "mengubah profilnya sendiri",
    "two_factor_reset": "mereset verifikasi dua langkah", "two_factor_required": "mewajibkan verifikasi dua langkah",
    "erased": "menghapus data pribadi", "period_changed": "mengubah jangka simpan kontak pembeli",
    "cleared": "menghapus kontak pembeli lama", "two_factor_optional": "melepas kewajiban verifikasi dua langkah", "added_to_company": "menambahkan ke perusahaan",
    "removed_from_company": "mengeluarkan dari perusahaan", "status_updated": "mengubah status", "shipped": "mengirim",
    "shipment_booked": "memesan kurir", "tracking_updated": "mengisi resi", "adjusted": "menyesuaikan",
    "moved": "memindahkan antar gudang", "manual_created": "membuat pesanan manual", "requested": "mengajukan",
    "imported": "mengimpor", "transfer_confirmed": "mengonfirmasi transfer", "settings_updated": "mengubah pengaturan",
    "terms_updated": "mengubah ketentuan penjualan", "buyer_npwp_updated": "mengubah NPWP pembeli",
    "template_applied": "menerapkan template", "tracking_updated_store": "mengubah pelacakan",
    "currency_changed": "mengubah mata uang", "installed": "memasang perusahaan", "demo_built": "membuat perusahaan demo",
    "practice_opened": "membuka perusahaan latihan", "selling_ways_set": "memilih cara berjualan",
    "order_link_opened": "membuka tautan pesan", "order_link_closed": "menutup tautan pesan",
    "quick_defaults_created": "membuat pengaturan awal", "edited_by_partner": "diubah oleh partner",
    "stock_taken": "mengurangi stok pesanan marketplace", "stock_dismissed": "menandai stok pesanan beres",
    "access_opened": "membuka akses", "access_closed": "menutup akses", "reseller_set": "mengatur partner",
    "credits_added": "menambah kredit baca dokumen", "low_notice": "memberi tahu kredit hampir habis",
    "data_exported": "mengekspor semua data", "subscription_paid": "membayar langganan",
    "subscription_cancelled": "menghentikan perpanjangan", "subscription_resumed": "melanjutkan langganan",
    "checkout_started": "membuka pembayaran langganan", "payment_page_opened": "membuka halaman pembayaran",
    "virtual_account_opened": "membuka virtual account", "autorenew_updated": "mengubah perpanjangan otomatis",
    "end_notice": "memberi tahu masa aktif segera berakhir", "invoice_cancelled": "membatalkan tagihan langganan",
    "outlets_added": "menambah outlet", "outlets_ordered": "memesan tambahan outlet", "billed": "menagih",
    "paid_by_transfer": "mencatat pembayaran transfer", "period_recorded": "mencatat masa langganan",
    "referral_rewarded": "memberi potongan rujukan", "referral_signup": "mendaftar lewat rujukan",
    "renewal_billed": "membuat tagihan perpanjangan", "digest_set": "mengatur ringkasan email",
    "digest_sent": "mengirim ringkasan email", "pack_exported": "mengunduh paket analisis",
    "audit_pack": "mengunduh paket audit", "full_statements_exported": "mengunduh laporan keuangan lengkap",
    "policy_saved": "mengubah aturan persetujuan", "opening_created": "mencatat dari saldo awal",
    "stock_imported": "mengimpor stok awal", "trial_balance_posted": "membukukan neraca saldo awal",
    "api_connected": "menghubungkan API toko", "api_disconnected": "memutus API toko",
    "income_imported": "mengimpor penghasilan", "orders_imported": "mengimpor pesanan", "csv_imported": "mengimpor CSV",
    "marketplace_imported": "mengimpor dari marketplace", "batch_done": "menyelesaikan impor invoice",
    "exchanged": "menukar barang", "written_off": "menghapus piutang", "payment_recorded": "mencatat pembayaran",
    "payment_voided": "membatalkan pembayaran", "settled_at_once": "mencatat dan menyelesaikan",
    "merged_into_variant": "menggabungkan jadi varian", "variants_merged": "menggabungkan jadi varian",
    "ppn_settled": "mencatat setor PPN", "ppn_unsettled": "membatalkan setor PPN", "retry_requested": "mengirim ulang",
    "commission_paid": "membayar komisi", "member_added": "menambah anggota", "member_removed": "mengeluarkan anggota",
    "errors_resolved": "menandai galat selesai", "worker_stopped": "melaporkan proses otomatis berhenti",
    "marketplace_fees": "mengubah tarif marketplace", "pack_checked": "mengecek kemasan",
    "limits_set": "mengubah batas pemeriksaan", "status_changed": "mengubah status", "seller_type_set": "mengisi jenis toko", "program_added": "mencatat program toko",
    "program_ended": "mengakhiri program toko", "profile_row_removed": "menghapus baris profil toko",
    "tax_id_set": "mengubah NPWP / NIK toko", "ownership_set": "mengatur kepemilikan grup",
    "account_shared": "menyamakan akun grup", "duty_added": "menambah kewajiban", "duty_ended": "menghentikan kewajiban",
    "reminder_set": "mengatur pengingat kewajiban", "reminded": "mengirim pengingat kewajiban",
    "entry_created": "mencatat transaksi antar perusahaan", "entry_voided": "membatalkan transaksi antar perusahaan"}


def describe(entry):
    group, _, verb = entry.action.partition(".")
    label = entry.details.get("label") if isinstance(entry.details, dict) else ""
    if entry.action in LABELS and verb not in VERBS:  # the wording the document's own history uses
        return {"group": GROUPS.get(group, "Lainnya"), "verb": LABELS[entry.action], "label": label or ""}
    return {"group": GROUPS.get(group, group.replace("_", " ").replace("-", " ").title()),
        "verb": VERBS.get(verb, verb.replace("_", " ")), "label": label or ""}


@login_required(login_url="/login/")
def merchant_activity(request):
    from apps.catalog.views import paginate
    from apps.orders.views import _merchant_context, _staff_store

    store = _staff_store(request)
    if store.owner_id != request.user.id and not store.staff_members.filter(user=request.user,
            role="admin").exists():
        raise Http404
    entries = AuditLog.objects.filter(store=store).select_related("actor").order_by("-created_at", "-id")
    group = request.GET.get("group", "")
    prefixes = [key for key, value in GROUPS.items() if value == group]
    if prefixes:
        from django.db.models import Q
        query = Q()
        for prefix in prefixes:
            query |= Q(action__startswith=f"{prefix}.")
        entries = entries.filter(query)
    actor = request.GET.get("actor", "")
    if actor.isdigit():
        entries = entries.filter(actor_id=int(actor))
    page, page_range, page_query = paginate(request, entries, 50)
    rows = [{"entry": entry, **describe(entry)} for entry in page.object_list]
    people = {entry.actor_id: entry.actor for entry in
        AuditLog.objects.filter(store=store, actor__isnull=False).select_related("actor")
        .order_by("-id")[:500]}
    return render(request, "merchant/activity.html", _merchant_context(request, store,
        title="Log aktivitas", section="activity", rows=rows, page_obj=page, page_range=page_range,
        page_query=page_query, groups=sorted(set(GROUPS.values())), group=group,
        people=list(people.values()), actor=actor))
