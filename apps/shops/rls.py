"""Row-level security: PostgreSQL itself keeps one company's rows from another (the second lock behind every
``filter(store=...)``).

How it works. The app's normal login owns the tables and, like every owner or superuser, is not held by policies: the
Konsol, the workers, public links and migrations run as it. A back-office, kasir or books API request instead switches
to ``ROLE`` (no login, no superuser, no BYPASSRLS) for as long as it lasts, and names the companies it may touch in
the setting ``app.companies``. The policies on ``TABLES`` then hide, and refuse to write, every other company's row,
so a query that forgot its company filter returns nothing foreign.

* ``RowSecurityMiddleware`` starts a request with the companies the signed-in person belongs to (none for a visitor).
* ``narrow(store)`` (called by ``_staff_store`` / ``_setup_store`` and the API key check) reduces it to one company.
* ``companies(ids)`` widens it for a page that means to read several (Semua perusahaan, transfers between brands).
* ``system()`` lifts it for work that is not one company's: installing a company, posting every company's backlog.

Outside a guarded request every one of these does nothing. Rows of tables without a policy are not protected.

Switching on: ``RLS_ENABLED=1`` and restart. The web container's start runs ``manage.py rls ensure`` (role, grants,
policies; deletes and changes no row) after the migrations; elsewhere run ``manage.py rls enable`` first.
Switching off: ``RLS_ENABLED=0``; ``manage.py rls disable`` also drops the policies."""
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass

from django.conf import settings
from django.db import connection, transaction
from django.db.backends.signals import connection_created

ROLE = "patuhdata_tenant"
POLICY = "company_isolation"
SETTING = "app.companies"
# (app label, model): each has its own ``store`` column.
TABLES = [("tax", "Invoice"), ("shops", "Customer"), ("accounting", "JournalEntry"), ("accounting", "Bill"),
    ("accounting", "BankAccount"), ("orders", "Order"), ("tax", "CreditNote"), ("tax", "Quote"),
    ("tax", "CustomerReceipt"), ("tax", "CustomerCredit"), ("accounting", "Supplier"), ("accounting", "Expense"),
    ("accounting", "CashTransaction"), ("accounting", "BankStatementLine"), ("accounting", "Employee"),
    ("accounting", "PayrollRun"), ("settlements", "ConsignmentPartner"), ("settlements", "Settlement")]
LABELS = {"Invoice": "Invoice penjualan", "Customer": "Pelanggan", "JournalEntry": "Jurnal", "Bill": "Tagihan pembelian",
    "BankAccount": "Rekening kas & bank", "Order": "Pesanan", "CreditNote": "Nota kredit", "Quote": "Penawaran",
    "CustomerReceipt": "Penerimaan pelanggan", "CustomerCredit": "Kredit pelanggan", "Supplier": "Supplier",
    "Expense": "Biaya operasional", "CashTransaction": "Transaksi kas & bank", "BankStatementLine": "Mutasi bank",
    "Employee": "Karyawan", "PayrollRun": "Penggajian", "ConsignmentPartner": "Mitra",
    "Settlement": "Settlement mitra"}
# Second group (2026-12-23): catalog, stock, purchasing documents, assets, sales documents, marketplace, stored keys.
MORE_TABLES = [
    ("catalog", "Category", "Kategori"), ("catalog", "Product", "Produk"), ("catalog", "Warehouse", "Gudang & outlet"),
    ("catalog", "PriceList", "Daftar harga"), ("catalog", "SkuAlias", "Nama lain SKU"), ("catalog", "Bundle", "Paket produk"),
    ("orders", "InventoryMovement", "Mutasi stok"), ("orders", "StockDeficit", "Stok minus"),
    ("orders", "StockRequest", "Permintaan stok"), ("orders", "StockLot", "Lot & kedaluwarsa"),
    ("accounting", "PurchaseOrder", "Pesanan pembelian"), ("accounting", "GoodsReceipt", "Penerimaan barang"),
    ("accounting", "DebitNote", "Nota debit"), ("accounting", "SupplierAdvance", "Uang muka pembelian"),
    ("accounting", "LandedCost", "Biaya perolehan"), ("accounting", "StockCount", "Stok opname"),
    ("kitchen", "Recipe", "Resep"), ("kitchen", "Cooking", "Catatan masak"),
    ("accounting", "StockAdjustment", "Penyesuaian stok"), ("accounting", "FixedAsset", "Aset tetap"),
    ("accounting", "Loan", "Pinjaman"), ("accounting", "Payout", "Pencairan dana"),
    ("accounting", "Withholding", "PPh dipotong"), ("accounting", "Attachment", "Lampiran"),
    ("accounting", "DocumentScan", "Tagihan yang dibaca"),
    ("tax", "SalesOrder", "Pesanan penjualan"), ("tax", "Delivery", "Surat jalan"),
    ("tax", "RecurringInvoice", "Invoice berulang"), ("tax", "InvoiceDraft", "Draft invoice"),
    ("tax", "SalesCommission", "Komisi penjual"), ("tax", "Giro", "Giro & cek"),
    ("tax", "InvoiceHandover", "Tukar faktur"), ("tax", "ComplianceDuty", "Kewajiban perusahaan"),
    ("tax", "ComplianceReminder", "Pengingat kewajiban"), ("tax", "ComplianceReminderLog", "Pengingat kewajiban terkirim"),
    ("accounting", "GroupMember", "Kepemilikan grup"),
    ("settlements", "ConsignmentStock", "Stok di mitra"), ("shops", "PrintLayout", "Desain label & struk"),
    ("channels", "SalesChannel", "Toko marketplace"), ("channels", "ImportBatch", "Impor pesanan"), ("channels", "ImportedFile", "File impor"),
    ("channels", "ChannelBuyer", "Pembeli marketplace"),
    ("channels", "OrderImportJob", "Antrean impor pesanan"), ("channels", "UnmappedSku", "SKU belum dikenal"),
    ("channels", "MarketplaceFeeProfile", "Tarif marketplace perusahaan"),
    ("channels", "MarketplaceCategoryFee", "Tarif marketplace per kategori"),
    ("channels", "MarketplaceFlashSale", "Kampanye marketplace"), ("channels", "CheckLimits", "Batas pemeriksaan marketplace"),
    ("accounting", "MarketplaceAdjustment", "Selisih & klaim marketplace"),
    ("tax", "InvoiceBatchJob", "Antrean impor penjualan"),
    ("integrations", "IntegrationCredential", "Kunci integrasi"),
    ("integrations", "StorePaymentSettings", "Kunci pembayaran"),
    ("integrations", "StoreWhatsAppSettings", "Kunci WhatsApp")]
TABLES += [row[:2] for row in MORE_TABLES]
LABELS |= {name: label for _app, name, label in MORE_TABLES}
# (app label, model, its document): no ``store`` of their own, so a row is reachable exactly when its document is.
CHILDREN = [("tax", "InvoiceItem", "invoice"), ("tax", "InvoicePayment", "invoice"),
    ("accounting", "JournalLine", "entry"), ("accounting", "BillItem", "bill"), ("accounting", "BillPayment", "bill"),
    ("orders", "OrderItem", "order"), ("orders", "PaymentTransaction", "order"), ("orders", "Refund", "order"),
    ("tax", "CreditNoteItem", "note"), ("tax", "QuoteItem", "quote"),
    ("accounting", "CashTransactionLine", "transaction"), ("accounting", "PayrollLine", "run"),
    ("settlements", "PartnerProductPrice", "partner"), ("settlements", "SettlementPayment", "settlement")]
LABELS |= {"InvoiceItem": "Baris invoice", "InvoicePayment": "Pembayaran invoice", "JournalLine": "Baris jurnal",
    "BillItem": "Baris tagihan", "BillPayment": "Pembayaran tagihan", "OrderItem": "Baris pesanan",
    "PaymentTransaction": "Pembayaran pesanan", "Refund": "Pengembalian dana", "CreditNoteItem": "Baris nota kredit",
    "QuoteItem": "Baris penawaran", "CashTransactionLine": "Baris transaksi kas & bank",
    "PayrollLine": "Gaji per karyawan", "PartnerProductPrice": "Harga mitra", "SettlementPayment": "Pembayaran mitra"}
MORE_CHILDREN = [
    ("catalog", "ProductVariant", "product", "Varian produk"), ("catalog", "VariantGroup", "product", "Warna / model"),
    ("catalog", "ProductImage", "product", "Foto produk"), ("catalog", "ProductUnit", "product", "Satuan barang"),
    ("catalog", "WholesalePrice", "product", "Harga grosir"),
    ("catalog", "InventoryLevel", "warehouse", "Stok per gudang"),
    ("catalog", "VariantStock", "warehouse", "Stok varian per gudang"),
    ("catalog", "PriceListItem", "price_list", "Baris daftar harga"), ("catalog", "BundleItem", "bundle", "Isi paket produk"),
    ("orders", "StockDeficitCover", "deficit", "Penutup stok minus"),
    ("orders", "ReturnRequest", "order", "Permintaan retur"),
    ("orders", "StockRequestLine", "request", "Baris permintaan stok"), ("orders", "StockLotMove", "lot", "Mutasi lot"),
    ("accounting", "PurchaseOrderLine", "po", "Baris pesanan pembelian"),
    ("accounting", "GoodsReceiptLine", "receipt", "Baris penerimaan barang"),
    ("accounting", "DebitNoteItem", "note", "Baris nota debit"),
    ("accounting", "SupplierAdvanceRefund", "advance", "Pengembalian uang muka"),
    ("accounting", "LandedCostLine", "landed_cost", "Baris biaya perolehan"),
    ("accounting", "StockCountLine", "count", "Baris stok opname"),
    ("accounting", "StockAdjustmentLine", "adjustment", "Baris penyesuaian stok"),
    ("kitchen", "RecipeLine", "recipe", "Bahan resep"), ("kitchen", "CookingLine", "cooking", "Bahan yang dimasak"),
    ("accounting", "LoanInstallment", "loan", "Angsuran pinjaman"), ("accounting", "PayoutLine", "payout", "Baris pencairan"),
    ("tax", "SalesOrderLine", "order", "Baris pesanan penjualan"), ("tax", "DeliveryLine", "delivery", "Baris surat jalan"),
    ("tax", "RecurringInvoiceItem", "recurring", "Baris invoice berulang"), ("tax", "GiroLine", "giro", "Pembagian giro"),
    ("tax", "InvoiceHandoverLine", "handover", "Baris tukar faktur"),
    ("tax", "MarketplaceSaleCost", "invoice", "Potongan marketplace"),
    ("settlements", "SettlementLine", "settlement", "Baris settlement"),
    ("channels", "ChannelOrder", "channel", "Pesanan marketplace"),
    ("channels", "ChannelOrderIncome", "channel_order", "Penghasilan per pesanan"),
    ("channels", "LaterSettlement", "income", "Penyelesaian lanjutan marketplace"),
    ("channels", "OrderCheck", "channel_order", "Tindak lanjut pesanan marketplace"),
    ("channels", "ChannelListing", "channel", "Produk di marketplace"),
    ("channels", "ShopTerm", "channel", "Jenis toko & program marketplace"),
    ("channels", "MarketplaceFlashSaleItem", "flash_sale", "Produk kampanye marketplace"),
    ("channels", "ChannelSku", "channel", "Pemetaan SKU"), ("channels", "ImportedRow", "file", "Baris file impor"), ("channels", "MarketplaceHold", "channel", "Stok ditahan marketplace")]
CHILDREN += [row[:3] for row in MORE_CHILDREN]
LABELS |= {name: label for _app, name, _parent, label in MORE_CHILDREN}
# Left out on purpose: books_api.ApiKey (read to find out which company calls), staff, subscriptions and the logs
# (read across companies by sign-in, the Konsol and the workers' own pages).
PARENT = {name: parent for _label, name, parent in CHILDREN}
# Reports add these up by the ten thousand: list the company's documents once instead of looking one up per row. That
# costs a few milliseconds on a query for one document, so tables read document by document do not use it.
SUMMED = {"JournalLine"}
GUARDED_PATHS = ("/books/", "/kasir/")

# None: not guarded (the normal login). A tuple of company ids: guarded, only these.
_allowed = ContextVar("rls_allowed", default=None)


class RowSecurityError(RuntimeError):
    pass


def active():
    return bool(getattr(settings, "RLS_ENABLED", False)) and connection.vendor == "postgresql"


def models():
    from django.apps import apps
    return [apps.get_model(label, name) for label, name in [*TABLES, *(c[:2] for c in CHILDREN)]]


def company_path(model):
    """The lookup from a protected row to its company."""
    parent = PARENT.get(model.__name__)
    if parent is None:
        return "store_id"
    return f"{parent}__{company_path(model._meta.get_field(parent).related_model)}"      # a line of a line: further up


def _rule(model):
    quote = connection.ops.quote_name
    table, parent = quote(model._meta.db_table), PARENT.get(model.__name__)
    if parent is None:
        column = quote(model._meta.get_field("store").column)
        # As a scalar subquery the setting is read once per query, not once per row.
        return f"{column} = ANY ((SELECT string_to_array(current_setting('{SETTING}', true), ','))::bigint[])"
    # The document's own policy decides inside this subquery: a hidden document hides its rows.
    field = model._meta.get_field(parent)
    documents = quote(field.related_model._meta.db_table)
    if model.__name__ in SUMMED:
        return f"{quote(field.column)} IN (SELECT id FROM {documents})"
    return (f"EXISTS (SELECT 1 FROM {documents} document "
        f"WHERE document.id = {table}.{quote(field.column)})")


def _execute(conn, sql, params=None):
    # The driver's own cursor: these are not the page's queries, so they stay out of query counts and logs.
    with conn.connection.cursor() as cursor:
        cursor.execute(sql, params)


def _write(conn, ids):
    if ids is None:
        _execute(conn, "RESET ROLE")
        _execute(conn, "SELECT set_config(%s, '', false)", [SETTING])
    else:
        _execute(conn, "SELECT set_config(%s, %s, false)", [SETTING, ",".join(str(int(i)) for i in ids)])
        _execute(conn, f"SET ROLE {ROLE}")


def _apply(ids):
    """Tell the database who may be seen from here on. Never leaves a connection wider than asked."""
    connection.ensure_connection()
    from psycopg.pq import TransactionStatus
    if connection.connection.info.transaction_status == TransactionStatus.INERROR:
        # An aborted transaction takes no command; its rollback puts back the role and setting it started with.
        return
    _write(connection, ids)


def _connected(sender, connection, **kwargs):   # a connection reopened in the middle of a request keeps the guard
    ids = _allowed.get()
    if ids is not None and connection.alias == "default" and connection.vendor == "postgresql":
        _write(connection, ids)


connection_created.connect(_connected, dispatch_uid="rls_connected")


@contextlib.contextmanager
def _scope(ids):
    token = _allowed.set(ids)
    try:
        _apply(ids)
        yield
    finally:
        _allowed.reset(token)
        _apply(_allowed.get())


@contextlib.contextmanager
def guard(ids=()):
    """Hold everything inside to these companies, starting from the normal login (a request, a test)."""
    if not active():
        yield
        return
    with _scope(tuple(ids)):
        yield


@contextlib.contextmanager
def companies(ids):
    """Several companies for one deliberate piece of work. The caller has checked that the person may."""
    if _allowed.get() is None:
        yield
        return
    with _scope(tuple(ids)):
        yield


@contextlib.contextmanager
def system():
    """The normal login for work that belongs to no single company."""
    if _allowed.get() is None:
        yield
        return
    with _scope(None):
        yield


def narrow(store):
    """From here to the end of the request: this company only."""
    ids = (store.pk,)
    if _allowed.get() is None or _allowed.get() == ids:
        return
    _allowed.set(ids)
    _apply(ids)


class RowSecurityMiddleware:
    """Guards the back office, kasir and books API. After the login (and its second step), before any page."""
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not active() or not request.path.startswith(GUARDED_PATHS):
            return self.get_response(request)
        with guard(self._companies(request)):
            return self.get_response(request)

    @staticmethod
    def _companies(request):
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return ()
        from .models import StoreStaff
        store, staff = StoreStaff._meta.get_field("store").related_model._meta.db_table, StoreStaff._meta.db_table
        connection.ensure_connection()
        with connection.connection.cursor() as cursor:
            cursor.execute(f"SELECT id FROM {store} WHERE owner_id = %s "
                f"UNION SELECT store_id FROM {staff} WHERE user_id = %s", [user.pk, user.pk])
            return tuple(row[0] for row in cursor.fetchall())


# --- Installing, and what the Konsol shows ---------------------------------------------------------------------------

def _need_postgres():
    if connection.vendor != "postgresql":
        raise RowSecurityError("Row-level security needs PostgreSQL.")


@transaction.atomic
def enable():
    """Role, grants and policies. Safe to run again (after adding to ``TABLES``)."""
    _need_postgres()
    with connection.cursor() as cursor:
        cursor.execute("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = %s", [ROLE])
        found = cursor.fetchone()
        if found is None:
            # Two databases of one server may do this at once (parallel tests): the second finds it made.
            cursor.execute(f"DO $$ BEGIN CREATE ROLE {ROLE} NOLOGIN NOSUPERUSER NOBYPASSRLS; "
                "EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL; END $$")
        elif found[0]:
            raise RowSecurityError(f"Role {ROLE} may bypass policies; fix the role first.")
        cursor.execute("SELECT pg_has_role(current_user, %s, 'MEMBER')", [ROLE])
        if not cursor.fetchone()[0]:
            cursor.execute(f"GRANT {ROLE} TO CURRENT_USER")
        cursor.execute(f"GRANT USAGE ON SCHEMA public TO {ROLE}")
        cursor.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {ROLE}")
        cursor.execute(f"GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {ROLE}")
        # Tables made by later migrations are usable too.
        cursor.execute("ALTER DEFAULT PRIVILEGES IN SCHEMA public "
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {ROLE}")
        cursor.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {ROLE}")
        for model in models():
            table = connection.ops.quote_name(model._meta.db_table)
            rule = _rule(model)
            cursor.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            cursor.execute(f"DROP POLICY IF EXISTS {POLICY} ON {table}")
            cursor.execute(f"CREATE POLICY {POLICY} ON {table} TO {ROLE} USING ({rule}) WITH CHECK ({rule})")
            cursor.execute(f"COMMENT ON POLICY {POLICY} ON {table} IS {_literal(rule)}")    # what ensure() compares


def _literal(text):
    return "'" + text.replace("'", "''") + "'"


def ensure():
    """``enable()`` only when something is missing or a rule changed: run at every start of the web container, where
    locking the tables for nothing could collide with the worker. Returns whether it had to do anything."""
    _need_postgres()
    wanted = {model._meta.db_table: _rule(model) for model in models()}
    with connection.cursor() as cursor:
        cursor.execute("SELECT c.relname, obj_description(p.oid, 'pg_policy') FROM pg_policy p "
            "JOIN pg_class c ON c.oid = p.polrelid WHERE c.relrowsecurity AND p.polname = %s "
            "AND c.relnamespace = 'public'::regnamespace", [POLICY])
        installed = dict(cursor.fetchall())
    if installed == wanted and status()["role_ok"]:
        return False
    enable()
    return True


@transaction.atomic
def disable():
    _need_postgres()
    with connection.cursor() as cursor:
        for model in models():
            table = connection.ops.quote_name(model._meta.db_table)
            cursor.execute(f"DROP POLICY IF EXISTS {POLICY} ON {table}")
            cursor.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")


@dataclass
class TableStatus:
    label: str
    table: str
    protected: bool


def status():
    """``{"postgres", "switched_on", "role_ok", "tables", "protected", "unprotected", "ready"}`` from the catalog."""
    from django.apps import apps
    out = {"postgres": connection.vendor == "postgresql", "switched_on": bool(getattr(settings, "RLS_ENABLED", False)),
        "role_ok": False, "tables": [], "protected": 0, "unprotected": 0, "ready": False}
    mine = {model._meta.db_table for model in models()}
    out["unprotected"] = sum(1 for m in apps.get_models() if m.__module__.startswith("apps.")
        and m._meta.db_table not in mine and any(f.name == "store" for f in m._meta.fields))
    policies = set()
    if out["postgres"]:
        with connection.cursor() as cursor:
            cursor.execute("SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname = %s", [ROLE])
            found = cursor.fetchone()
            out["role_ok"] = bool(found and found[0])
            cursor.execute("SELECT c.relname FROM pg_class c JOIN pg_policy p ON p.polrelid = c.oid "
                "WHERE c.relrowsecurity AND p.polname = %s AND c.relnamespace = 'public'::regnamespace", [POLICY])
            policies = {row[0] for row in cursor.fetchall()}
    out["tables"] = [TableStatus(LABELS[m.__name__], m._meta.db_table,
        m._meta.db_table in policies) for m in models()]
    out["protected"] = sum(t.protected for t in out["tables"])
    out["ready"] = out["switched_on"] and out["role_ok"] and out["protected"] == len(out["tables"])
    return out


class _Undo(Exception):
    pass


def self_test():
    """Try to cross between companies as the restricted role, on every table: read with no company, read and update
    another company's row. Returns ``[{"table", "ok", "problem", "tried"}]``. Changes nothing (rolled back)."""
    state = status()
    if not state["role_ok"] or state["protected"] < len(state["tables"]):
        raise RowSecurityError("Aturan database belum lengkap terpasang, jadi uji pemisahan belum bisa dijalankan.")
    results = []
    for model in models():
        table = connection.ops.quote_name(model._meta.db_table)
        path = company_path(model)
        problems, victim = [], model.objects.order_by("pk").values_list("pk", path).first()
        stranger, foreign = None, []
        if victim:
            stranger = model.objects.exclude(**{path: victim[1]}).values_list(path, flat=True).first() or 0
            foreign = list(model.objects.exclude(**{path: stranger}).order_by("-pk").values_list("pk", flat=True)[:5000])
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(f"SET LOCAL ROLE {ROLE}")
                cursor.execute("SELECT set_config(%s, '', true)", [SETTING])
                cursor.execute(f"SELECT count(*) FROM {table}")
                if cursor.fetchone()[0]:
                    problems.append("terbaca tanpa perusahaan aktif")
                if victim:
                    cursor.execute("SELECT set_config(%s, %s, true)", [SETTING, str(stranger)])
                    cursor.execute(f"SELECT count(*) FROM {table} WHERE id = ANY(%s)", [foreign])
                    if cursor.fetchone()[0]:
                        problems.append("data perusahaan lain terbaca")
                    cursor.execute(f"UPDATE {table} SET id = id WHERE id = %s", [victim[0]])
                    if cursor.rowcount:
                        problems.append("data perusahaan lain bisa diubah")
                raise _Undo
        except _Undo:
            pass
        results.append({"table": model._meta.db_table, "ok": not problems, "problem": ", ".join(problems),
            "tried": bool(victim)})
    return results
