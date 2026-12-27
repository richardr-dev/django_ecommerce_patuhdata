"""Architecture discipline, pinned (2026-12-07). Each test names a rule from CLAUDE.md and fails when new code breaks
it, so the rule does not depend on someone remembering it:

1. **Parsers are pure**: a marketplace file parser reads a file into dataclasses and never touches the database.
2. **Money forms are idempotent**: a view that creates money (payment, receipt, note, cash) claims the form's
   ``idem`` key, so a resubmit never books twice.
3. **Logs are append-only**: ``AuditLog`` and ``PlatformLog`` rows are never edited or deleted.
4. **History is never destroyed**: migrations do not drop or rename columns or tables, and data migrations can be
   reversed, so an existing company's records survive every deploy.
"""
import ast
import pathlib
from decimal import Decimal

from django.contrib.auth.models import User
from django.db.migrations import operations as ops
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from test_sales_docs import Base

from apps.channels.parsing import ChannelImportError, parse_amount
from apps.shops.models import AuditImmutable, AuditLog, PlatformLog, Store

ROOT = pathlib.Path(__file__).resolve().parent.parent
D = Decimal


# 1. Parsers ------------------------------------------------------------------------------------------------------

PARSER_FILES = sorted((ROOT / "apps/channels/parsers").glob("*.py")) + [ROOT / "apps/channels/parsing.py",
    ROOT / "apps/channels/adapters.py"]
PARSER_MAY_IMPORT = ("apps.channels.parsing", "apps.channels.adapters", "apps.channels.parsers")


def _imports(path):
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield ("." * node.level) + (node.module or "")


class ParserPurityTests(SimpleTestCase):
    def test_parsers_import_no_models_services_or_database(self):
        wrong = []
        for path in PARSER_FILES:
            for name in _imports(path):
                if name.startswith("."):
                    if "models" in name or "services" in name:
                        wrong.append(f"{path.name}: {name}")
                elif (name.startswith("apps.") and not name.startswith(PARSER_MAY_IMPORT)) \
                        or name.startswith("django.db"):
                    wrong.append(f"{path.name}: {name}")
        self.assertEqual(wrong, [], "A parser reads a file into dataclasses only; move database work to services.")

    def test_amounts_are_read_in_either_locale(self):
        cases = {"15000": 15000, "15.000": 15000, "Rp 15.000": 15000, "15000,50": D("15000.50"), "15,000": 15000,
            "1,250,000.50": D("1250000.50"), "1.250.000,50": D("1250000.50"), "-2.500": -2500, "60000.00": 60000,
            "12.5": D("12.5"), "": 0, None: 0, 7: 7}
        for text, expected in cases.items():
            self.assertEqual(parse_amount(text), D(expected), text)
        with self.assertRaises(ChannelImportError):
            parse_amount("lima ribu")

    def test_the_old_import_path_still_works(self):
        from apps.channels import services
        self.assertIs(services.parse_amount, parse_amount)
        self.assertIs(services.ChannelImportError, ChannelImportError)


# 2. Idempotent money forms ---------------------------------------------------------------------------------------

MONEY_CALLS = ("create_sales_invoice", "record_payment", "receive_payment", "pay_bill", "record_cash_transaction",
    "create_bill", "create_credit_note", "refund_credit", "buy_for_cash", "create_po", "record_paid_out",
    "record_paid_in", "create_debit_note", "exchange_line")
# Safe without a key, and why: the service itself refuses a second run.
NATURALLY_ONCE = {
    "merchant_loan": "pay_installment locks the installment and refuses one already paid",
    "create_from_post": "a helper; its callers (the invoice form, Banyak invoice, drafts) claim the key",
}


class IdempotentMoneyFormTests(SimpleTestCase):
    def test_every_view_that_creates_money_claims_its_key(self):
        missing = []
        for path in sorted((ROOT / "apps").rglob("*view*.py")):
            source = path.read_text()
            for node in ast.walk(ast.parse(source)):
                if not isinstance(node, ast.FunctionDef) or node.name in NATURALLY_ONCE:
                    continue
                body = ast.get_source_segment(source, node) or ""
                if "POST" not in body:
                    continue
                calls = {name for name in MONEY_CALLS if f"{name}(" in body}
                if calls and "idempotency" not in body and "claim(" not in body:
                    missing.append(f"{path.relative_to(ROOT)}:{node.lineno} {node.name} {sorted(calls)}")
        self.assertEqual(missing, [], "Wrap the call in `with idempotency.once(store, scope, request.POST.get('idem'))` "
            "and put <input name=idem value={{ idem_key }}> in its form.")


class DoubleSubmitTests(Base):
    """The forms fixed on 2026-12-07: the same key twice books once."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def twice(self, url, data):
        first = self.client.post(url, {**data, "idem": "same-key"})
        second = self.client.post(url, {**data, "idem": "same-key"})
        return first, second

    def test_receipt(self):
        from apps.tax.models import CustomerReceipt
        invoice = self.invoice(kabel=1)
        self.twice(reverse("merchant-receive-payment"), {"customer": self.customer.pk, "amount": "50000",
            "date": self.today.isoformat(), "method": "transfer", f"alloc_{invoice.pk}": "50000"})
        self.assertEqual(CustomerReceipt.objects.filter(store=self.store).count(), 1)

    def test_cash_transaction(self):
        from apps.accounting.models import CashTransaction
        self.twice(reverse("merchant-cash-new"), {"kind": "spend", "bank_account": self.main.id,
            "date": self.today.isoformat(), "account[]": ["6900"], "line_description[]": ["Parkir"],
            "amount[]": ["25.000"], "tax": ""})
        self.assertEqual(CashTransaction.objects.filter(store=self.store).count(), 1)

    def test_credit_note(self):
        from apps.tax.models import CreditNote
        invoice = self.invoice(kabel=2)
        item = invoice.items.first()
        self.twice(reverse("merchant-credit-note-new"), {"invoice": invoice.id, "issued_on": self.today.isoformat(),
            "reason": "return", f"qty_{item.id}": "1", f"price_{item.id}": "100000", f"restock_{item.id}": "1",
            "excess_action": "credit"})
        self.assertEqual(CreditNote.objects.filter(invoice=invoice).count(), 1)

    def test_a_refused_form_frees_its_key_for_the_corrected_one(self):
        from apps.accounting.models import CashTransaction
        url, data = reverse("merchant-cash-new"), {"kind": "spend", "bank_account": self.main.id,
            "date": self.today.isoformat(), "account[]": ["6900"], "line_description[]": ["Parkir"], "tax": "",
            "idem": "k2"}
        self.client.post(url, {**data, "amount[]": ["0"]})                  # refused: nothing to book
        self.assertEqual(CashTransaction.objects.filter(store=self.store).count(), 0)
        self.client.post(url, {**data, "amount[]": ["25.000"]})             # corrected, same key
        self.assertEqual(CashTransaction.objects.filter(store=self.store).count(), 1)

    def test_the_forms_carry_a_key(self):
        invoice = self.invoice(kabel=1)
        for url in (reverse("merchant-cash-new"), reverse("merchant-credit-note-new") + f"?invoice={invoice.id}",
                reverse("merchant-receive-payment") + f"?customer={self.customer.pk}"):
            self.assertContains(self.client.get(url), 'name="idem"', msg_prefix=url)


# 3. Append-only logs ---------------------------------------------------------------------------------------------

class AppendOnlyLogTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("log-owner")
        self.store = Store.objects.create(owner=self.owner, name="Log", slug="log")
        self.entry = AuditLog.objects.create(store=self.store, actor=self.owner, action="invoice.created",
            object_type="invoice", object_id="1")

    def test_an_audit_entry_cannot_be_edited_or_deleted(self):
        self.entry.action = "invoice.voided"
        with self.assertRaises(AuditImmutable):
            self.entry.save()
        with self.assertRaises(AuditImmutable):
            self.entry.delete()
        with self.assertRaises(AuditImmutable):
            AuditLog.objects.filter(pk=self.entry.pk).update(action="x")
        with self.assertRaises(AuditImmutable):
            AuditLog.objects.filter(pk=self.entry.pk).delete()

    def test_deleting_a_user_keeps_the_entry_without_its_actor(self):
        clerk = User.objects.create_user("clerk")
        entry = AuditLog.objects.create(store=self.store, actor=clerk, action="cash.created", object_type="cash",
            object_id="2")
        clerk.delete()
        entry.refresh_from_db()
        self.assertIsNone(entry.actor_id)
        self.assertEqual(entry.action, "cash.created")

    def test_a_platform_entry_is_append_only_and_survives_its_company(self):
        log = PlatformLog.objects.create(actor=self.owner, action="store.installed", target_type="Store",
            target_label="Log", store=self.store)
        with self.assertRaises(AuditImmutable):
            PlatformLog.objects.filter(pk=log.pk).update(action="x")
        with self.assertRaises(AuditImmutable):
            log.delete()
        self.store.delete()                       # the company's own log goes with it; the platform's stays
        log.refresh_from_db()
        self.assertIsNone(log.store_id)
        self.assertFalse(AuditLog.objects.filter(pk=self.entry.pk).exists())


# 4. Historical data ----------------------------------------------------------------------------------------------

DESTRUCTIVE = (ops.RemoveField, ops.DeleteModel, ops.RenameField, ops.RenameModel)
# Reviewed exceptions, each with the reason the data was safe. Add one only with that reason.
ALLOWED_DESTRUCTIVE = {
    ("catalog", "0002_remove_product_stock_warehouse_inventorylevel_and_more"):
        "Product.stock moved into InventoryLevel in the same migration, before any client was installed",
}


class MigrationHistoryTests(SimpleTestCase):
    def test_no_migration_drops_or_renames_data_and_every_data_migration_reverses(self):
        loader = MigrationLoader(None, ignore_no_migrations=True)
        wrong = []
        for key, migration in sorted(loader.disk_migrations.items()):
            if not migration.__module__.startswith("apps."):
                continue
            for operation in migration.operations:
                if isinstance(operation, DESTRUCTIVE) and key not in ALLOWED_DESTRUCTIVE:
                    wrong.append(f"{key[0]}.{key[1]}: {type(operation).__name__} (keep the column, stop using it)")
                if isinstance(operation, ops.RunPython) and operation.reverse_code is None:
                    wrong.append(f"{key[0]}.{key[1]}: RunPython without reverse_code (use migrations.RunPython.noop)")
                if isinstance(operation, ops.RunSQL) and operation.reverse_sql is None:
                    wrong.append(f"{key[0]}.{key[1]}: RunSQL without reverse_sql")
        self.assertEqual(wrong, [])


class JakartaDayTests(SimpleTestCase):
    """A stored moment is read back in UTC: its own ``.date()`` / ``.year`` is the day before for anything done between
    00:00 and 07:00 in Jakarta. ``shops.dates.local_day`` gives the day the person saw on the clock."""

    PARTS = {"date", "year", "month", "day", "strftime"}

    def test_no_stored_moment_is_cut_to_a_utc_day(self):
        wrong = []
        for path in sorted((ROOT / "apps").rglob("*.py")):
            if "migrations" in path.parts:
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                cut = (isinstance(node, ast.Attribute) and node.attr in self.PARTS) or (
                    isinstance(node, ast.FormattedValue) and node.format_spec and "%" in ast.unparse(node.format_spec))
                moment = node.value if cut else None
                # ``placed_at`` comes from a marketplace file, already in Jakarta time.
                if isinstance(moment, ast.Attribute) and moment.attr.endswith("_at") and moment.attr != "placed_at":
                    wrong.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno}")
        self.assertEqual(wrong, [], "use apps.shops.dates.local_day")


class IndonesianNumbersTests(SimpleTestCase):
    """Text built in Python spells amounts "1.663.000" through ``shops.currency.angka``. ``{x:,.0f}`` alone prints
    "1,663,000"; with ``.replace(",", ".")`` over the sentence, the sentence's own commas become full stops too."""

    ALLOWED = {"apps/shops/currency.py", "apps/accounting/exports.py", "apps/catalog/product_history.py"}

    def test_no_message_prints_english_thousands(self):
        wrong = []
        for path in sorted((ROOT / "apps").rglob("*.py")):
            name = path.relative_to(ROOT).as_posix()
            tree = ast.parse(path.read_text())
            parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
            for node in ast.walk(tree):
                if name in self.ALLOWED or not isinstance(node, ast.JoinedStr) or isinstance(parent.get(node), ast.FormattedValue):
                    continue
                if not any(isinstance(v, ast.FormattedValue) and v.format_spec and "," in ast.unparse(v.format_spec)
                        for v in node.values):
                    continue
                above = parent[node]
                repaired = isinstance(above, ast.Attribute) and above.attr == "replace"
                if not repaired or any("," in v.value for v in node.values if isinstance(v, ast.Constant)):
                    wrong.append(f"{name}:{node.lineno}")
        self.assertEqual(wrong, [], "use apps.shops.currency.angka")
