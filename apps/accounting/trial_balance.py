"""Migration from Accurate (or any old system) on a cut-off date: its trial balance becomes the Saldo awal entry.

1. ``upload``: Accurate's Neraca Saldo (or its account list with balances) on the cut-off date. Parent and total
   rows are left out, and the file must balance (debits = credits), else nothing is kept.
2. Each old account gets a target (``suggest`` fills one in by name and type, the person may change it):
   an existing account, a new Kas & bank account, or a new ledger account named like the old one.
3. ``post``: one Saldo awal entry (``opening.post_opening``). Three balances are carried by their own documents
   so nothing is booked twice: Piutang usaha 1250 (open invoices entered on Saldo awal › Piutang per invoice, the
   rest as a total), Utang usaha 2300 (the same with bills), and Persediaan 1400 / 1450, which is the value of the
   stock per item (imported with the products), not the old system's figure. Any difference between those and the
   old figures stays visible in ``compare`` and in Modal pemilik 3100.
4. ``compare``: per account, the old balance against the books on the cut-off date.

Written from Accurate's published report and account-list layouts; **not yet checked against a real Accurate
export**, so the reader takes headers loosely (``HEADERS``) and refuses a file that does not balance."""
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.shops.tabular import read_rows

from .ledger import (
    CONSIGNED,
    EQUITY,
    INVENTORY,
    PAYABLE,
    RECEIVABLE,
    LedgerError,
    chart_of_accounts,
)
from .models import Account, BankAccount, JournalLine, TrialBalanceImport, TrialBalanceRow

ZERO = Decimal(0)
TOLERANCE = Decimal(1)
HEADERS = {
    "code": ("no. akun", "no akun", "nomor akun", "kode akun", "no. perkiraan", "kode perkiraan", "account no",
             "account no.", "account number", "account code", "kode", "no."),
    "name": ("nama akun", "nama perkiraan", "account name", "nama", "keterangan", "description"),
    "kind": ("tipe akun", "tipe", "jenis akun", "jenis", "account type", "type", "kategori"),
    "parent": ("akun induk", "induk", "parent", "parent account", "sub akun dari", "sub account of"),
    "balance": ("saldo akhir", "saldo", "ending balance", "balance", "saldo per tanggal", "saldo akhir (rp)"),
    "debit": ("debit akhir", "saldo debit", "debit", "debet"),
    "credit": ("kredit akhir", "saldo kredit", "kredit", "credit"),
}
# The account's normal side by the first digit of an Accurate code (1-1100 ...): 1 asset ... 9 tax expense.
CREDIT_NORMAL_DIGITS = {"2", "3", "4", "7"}
CREDIT_NORMAL_WORDS = ("utang", "hutang", "kewajiban", "liabil", "ekuitas", "modal", "laba", "pendapatan",
                       "penjualan", "akumulasi")
DOCUMENT_ACCOUNTS = {RECEIVABLE: "piutang", PAYABLE: "utang", INVENTORY: "stok", CONSIGNED: "stok"}


class TrialBalanceError(LedgerError):
    pass


@dataclass
class Row:
    code: str
    name: str
    kind: str
    balance: Decimal


def _find(headers, field):
    names = HEADERS[field]
    return next((name for name in names if name in headers), None)


def _amount(text):
    text = (text or "").strip()
    if not text:
        return None
    negative = text.startswith("(") and text.endswith(")") or text.startswith("-")
    digits = re.sub(r"[^\d,.]", "", text)
    if not digits:
        return None
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", digits):
        digits = re.sub(r"[.,]", "", digits)
    elif digits.count(",") == 1 and "." not in digits:
        digits = digits.replace(",", ".")
    else:
        digits = digits.replace(",", "")
    try:
        value = Decimal(digits)
    except InvalidOperation:
        return None
    return -value if negative else value


def _credit_normal(code, name, kind):
    digit = next((ch for ch in code if ch.isdigit()), "")
    if digit:
        return digit in CREDIT_NORMAL_DIGITS
    text = f"{kind} {name}".lower()
    return any(word in text for word in CREDIT_NORMAL_WORDS)


def parse(upload):
    """``[Row]`` from the file, balance signed debit positive. Raises TrialBalanceError with what is wrong."""
    try:
        headers, rows = read_rows(upload)
    except ValueError as exc:
        raise TrialBalanceError(str(exc)) from exc
    code_col, name_col = _find(headers, "code"), _find(headers, "name")
    balance_col, debit_col, credit_col = _find(headers, "balance"), _find(headers, "debit"), _find(headers, "credit")
    kind_col, parent_col = _find(headers, "kind"), _find(headers, "parent")
    if not code_col or not name_col or not (balance_col or (debit_col and credit_col)):
        raise TrialBalanceError("Kolom wajib: No. Akun, Nama Akun, dan Saldo (atau Debit dan Kredit). "
            "Gunakan template Excel yang bisa diunduh di halaman ini.")
    parents = {(row.get(parent_col) or "").strip() for row in rows} if parent_col else set()
    found, signed = [], []
    for row in rows:
        code, name = (row.get(code_col) or "").strip(), (row.get(name_col) or "").strip()
        if not code or not name or code in parents or re.match(r"^(total|jumlah|grand total)\b", name.lower()) \
                or re.match(r"^(total|jumlah)\b", code.lower()):
            continue
        kind = (row.get(kind_col) or "").strip() if kind_col else ""
        if balance_col and (row.get(balance_col) or "").strip():
            value = _amount(row.get(balance_col))
            signed.append((row.get(balance_col) or "").strip().startswith(("-", "(")))
        else:
            debit, credit = _amount(row.get(debit_col)) or ZERO, _amount(row.get(credit_col)) or ZERO
            value = debit - credit
            signed.append(True)
        if value is None:
            raise TrialBalanceError(f"Saldo akun {code} {name} tidak terbaca.")
        found.append(Row(code[:60], name[:200], kind[:80], value))
    if not found:
        raise TrialBalanceError("Tidak ada akun dengan saldo di file ini.")
    total = sum((row.balance for row in found), ZERO)
    if abs(total) > TOLERANCE and not any(signed):
        # A single "Saldo" column written on each account's normal side: credit-normal accounts are credits.
        for row in found:
            if _credit_normal(row.code, row.name, row.kind):
                row.balance = -row.balance
        total = sum((row.balance for row in found), ZERO)
    if abs(total) > TOLERANCE:
        gap = f"{abs(total):,.0f}".replace(",", ".")
        raise TrialBalanceError(f"Neraca saldo tidak seimbang: debit dan kredit berselisih {gap}. Biasanya karena "
            "baris akun induk atau total ikut terbaca, atau laporan belum per tanggal yang sama.")
    return [row for row in found if row.balance]


# ── Suggesting where each old account goes ──

KEYWORDS = [   # (words in the old name or type, target code); first match wins
    (("ppn masukan", "pajak masukan"), "1500"),
    (("pph 22 dipungut", "pph22 marketplace"), "1525"),
    (("pph dibayar", "pph 23 dibayar", "pajak dibayar di muka", "pph pasal 23 dibayar"), "1520"),
    (("uang muka pembelian", "uang muka ke supplier", "uang muka supplier", "uang muka vendor"), "1350"),
    (("dibayar di muka", "dibayar dimuka", "sewa dibayar"), "1550"),
    (("cadangan kerugian piutang", "penyisihan piutang"), "1255"),
    (("piutang usaha", "piutang dagang", "akun piutang"), RECEIVABLE),
    (("piutang",), "1290"),
    (("persediaan di mitra", "konsinyasi"), CONSIGNED),
    (("persediaan",), INVENTORY),
    (("ppn keluaran", "pajak keluaran", "utang ppn", "hutang ppn"), "2100"),
    (("bpjs",), "2160"),
    (("utang gaji", "hutang gaji"), "2170"),
    (("utang pph", "hutang pph", "utang pajak", "hutang pajak"), "2150"),
    (("uang muka penjualan", "uang muka pelanggan", "uang muka dari pelanggan"), "2400"),
    (("utang usaha", "hutang usaha", "utang dagang", "hutang dagang", "akun hutang", "akun utang"), PAYABLE),
    (("utang bank", "hutang bank", "pinjaman", "jangka panjang", "leasing"), "2500"),
    (("akrual", "biaya yang masih harus"), "2310"),
    (("prive", "pengambilan pemilik"), "3200"),
    (("laba ditahan", "saldo laba", "laba tahun berjalan", "laba periode berjalan", "historical balancing",
      "opening balance equity"), "3300"),
    (("modal", "ekuitas saldo awal"), EQUITY),
    (("retur penjualan",), "4800"),
    (("potongan penjualan", "diskon penjualan"), "4900"),
    (("pendapatan ongkos kirim", "pendapatan pengiriman"), "4200"),
    (("harga pokok", "hpp", "beban pokok"), "5100"),
    (("pendapatan lain", "pendapatan bunga", "pendapatan non"), "7100"),
    (("beban bunga", "bunga pinjaman"), "8200"),
    (("administrasi bank", "biaya bank"), "8100"),
    (("penyusutan", "depresiasi"), "6950"),
    (("penjualan", "pendapatan usaha", "pendapatan"), "4100"),
]
FIXED_ASSET_WORDS = ("aktiva tetap", "aset tetap", "tanah", "bangunan", "gedung", "kendaraan", "peralatan", "mesin",
                     "inventaris", "furnitur", "komputer")
# Code ranges for a new account of each kind: (first, last, ledger type)
NEW_RANGES = {"fixed": (1610, 1689, "asset"), "accumulated": (1691, 1699, "asset"), "asset": (1560, 1599, "asset"),
              "liability": (2410, 2499, "liability"), "long_term": (2510, 2599, "liability"),
              "equity": (3400, 3999, "equity"), "revenue": (4300, 4799, "revenue"), "cogs": (5200, 5999, "expense"),
              "expense": (6301, 6949, "expense"), "other_income": (7300, 7999, "revenue"),
              "other_expense": (8300, 8999, "expense")}


def _is_bank(row):
    text = f"{row.kind} {row.name}".lower()
    return "kas & bank" in text or "kas dan bank" in text or bool(re.search(r"\b(kas|bank|rekening|giro)\b",
        row.name.lower())) and not any(w in text for w in ("utang", "hutang", "pinjaman", "biaya", "beban",
                                                              "pendapatan", "administrasi"))


def new_kind(row):
    """Which range a new account for ``row`` is made in."""
    text = f"{row.kind} {row.name}".lower()
    digit = next((ch for ch in row.code if ch.isdigit()), "")
    if "akumulasi" in text:
        return "accumulated"
    if any(word in text for word in FIXED_ASSET_WORDS):
        return "fixed"
    if digit == "1":
        return "asset"
    if digit == "2":
        return "long_term" if "jangka panjang" in text else "liability"
    if digit == "3":
        return "equity"
    if digit == "4":
        return "revenue"
    if digit == "5":
        return "cogs"
    if digit == "7":
        return "other_income"
    if digit in {"8", "9"}:
        return "other_expense"
    return "expense"


def suggest(row, accounts):
    """A target for ``row``: ``bank`` / ``cash``, ``a<id>`` of an existing account, or ``new``."""
    by_name = {account.name.lower(): account for account in accounts.values()}
    if _is_bank(row):
        return "cash" if re.search(r"\bkas\b", row.name.lower()) and "bank" not in row.name.lower() else "bank"
    same = by_name.get(row.name.lower())
    if same is not None:
        return f"a{same.pk}"
    text = f"{row.name} {row.kind}".lower()
    if new_kind(row) in {"fixed", "accumulated"}:   # the fixed-asset register books to 1600 / 1690
        account = accounts.get("1690" if new_kind(row) == "accumulated" else "1600")
        return f"a{account.pk}" if account else "new"
    for words, code in KEYWORDS:
        if any(word in text for word in words):
            if code == "new":
                return "new"
            account = accounts.get(code)
            return f"a{account.pk}" if account else "new"
    return "new"


# ── Upload, map, post ──

@transaction.atomic
def upload(store, upload_file, *, date, actor=None):
    if TrialBalanceImport.objects.filter(store=store, posted_at__isnull=False).exists():
        raise TrialBalanceError("Neraca saldo sudah diposting sebagai saldo awal. Batalkan saldo awal dulu untuk "
            "mengunggah ulang.")
    rows = parse(upload_file)
    accounts = chart_of_accounts(store)
    imported, _ = TrialBalanceImport.objects.update_or_create(store=store, defaults={"date": date,
        "file_name": getattr(upload_file, "name", "")[:200], "uploaded_by": actor, "posted_at": None})
    remembered = {row.code: row.target for row in imported.rows.all()}
    imported.rows.all().delete()
    TrialBalanceRow.objects.bulk_create(TrialBalanceRow(trial_balance=imported, position=n, code=row.code,
        name=row.name, kind=row.kind, balance=row.balance, target=remembered.get(row.code) or suggest(row, accounts))
        for n, row in enumerate(rows))
    return imported


def set_targets(imported, targets):
    """``targets`` maps a row id to its chosen target. Unknown or foreign accounts are refused."""
    if imported.posted_at:
        raise TrialBalanceError("Neraca saldo ini sudah diposting.")
    valid = {f"a{pk}" for pk in Account.objects.filter(store=imported.store).values_list("pk", flat=True)}
    valid |= {"bank", "cash", "new"}
    for row in imported.rows.all():
        value = targets.get(row.pk)
        if value is None:
            continue
        if value not in valid:
            raise TrialBalanceError(f"Pilih akun tujuan untuk {row.code} {row.name}.")
        if value != row.target:
            row.target = value
            row.save(update_fields=["target"])


def _opening_documents(store):
    """Open amounts already entered per document on Saldo awal: (receivable, payable)."""
    from apps.tax.models import Invoice

    from .models import Bill
    receivable = sum((invoice.amount_due for invoice in Invoice.objects.filter(store=store,
        order__order_type="opening").exclude(status=Invoice.STATUS_VOID)), ZERO)
    payable = sum((bill.amount_due for bill in Bill.objects.filter(store=store, is_opening=True).exclude(
        status="void")), ZERO)
    return receivable, payable


def _target_code(row, accounts_by_id):
    if row.target.startswith("a"):
        account = accounts_by_id.get(int(row.target[1:]))
        return account.code if account else None
    return None


def check(imported):
    """What posting would do and what is still wrong: totals, unmapped rows, and the three balances carried by
    documents (old figure, what the documents hold, what is booked as a total)."""
    from .inventory import opening_stock
    store = imported.store
    rows = list(imported.rows.all())
    accounts_by_id = {a.pk: a for a in Account.objects.filter(store=store)}
    debit = sum((r.balance for r in rows if r.balance > 0), ZERO)
    credit = -sum((r.balance for r in rows if r.balance < 0), ZERO)
    by_code = {}
    for row in rows:
        code = _target_code(row, accounts_by_id)
        if code:
            by_code[code] = by_code.get(code, ZERO) + row.balance
    receivable_docs, payable_docs = _opening_documents(store)
    stock = opening_stock(store)
    old_ar, old_ap = by_code.get(RECEIVABLE, ZERO), -by_code.get(PAYABLE, ZERO)
    old_stock = by_code.get(INVENTORY, ZERO) + by_code.get(CONSIGNED, ZERO)
    system_stock = stock["shelf_value"] + stock["mitra_value"] + stock["booked"]
    problems = []
    unmapped = [r for r in rows if not r.target]
    if unmapped:
        problems.append(f"{len(unmapped)} akun belum punya tujuan.")
    if abs(debit - credit) > TOLERANCE:
        problems.append("Debit dan kredit tidak seimbang.")
    if receivable_docs - old_ar > TOLERANCE:
        problems.append("Piutang per invoice yang sudah dimasukkan lebih besar dari piutang di neraca saldo.")
    if payable_docs - old_ap > TOLERANCE:
        problems.append("Utang per tagihan yang sudah dimasukkan lebih besar dari utang di neraca saldo.")
    from .opening import existing
    if existing(store) and not imported.posted_at:
        problems.append("Saldo awal sudah pernah dicatat. Batalkan dulu di halaman Saldo awal.")
    warnings = []
    if abs(old_stock - system_stock) > TOLERANCE:
        old_text, system_text = (f"{value:,.0f}".replace(",", ".") for value in (old_stock, system_stock))
        warnings.append(f"Persediaan di neraca saldo {old_text}, nilai stok per barang {system_text}. Persediaan "
            "dicatat sebesar nilai stok per barang; selisihnya masuk Modal pemilik. Impor produk dengan stok dan "
            "harga pokok per tanggal mulai agar sama.")
    return {"rows": rows, "debit": debit, "credit": credit, "problems": problems, "warnings": warnings,
        "receivable": {"old": old_ar, "documents": receivable_docs, "total": max(old_ar - receivable_docs, ZERO)},
        "payable": {"old": old_ap, "documents": payable_docs, "total": max(old_ap - payable_docs, ZERO)},
        "stock": {"old": old_stock, "system": system_stock, "shelf": stock["shelf_value"],
                  "mitra": stock["mitra_value"]},
        "ready": not problems}


def _free_code(store, first, last):
    used = set(Account.objects.filter(store=store).values_list("code", flat=True))
    for number in range(first, last + 1):
        if str(number) not in used:
            return str(number)
    raise TrialBalanceError("Tidak ada nomor akun kosong untuk akun baru.")


@transaction.atomic
def post(imported, *, actor=None):
    """Create the new accounts and Kas & bank accounts, then post the Saldo awal entry. All or nothing."""
    from . import bank
    from .opening import post_opening
    imported = TrialBalanceImport.objects.select_for_update().get(pk=imported.pk)
    if imported.posted_at:
        raise TrialBalanceError("Neraca saldo ini sudah diposting.")
    result = check(imported)
    if not result["ready"]:
        raise TrialBalanceError(" ".join(result["problems"]))
    store = imported.store
    accounts_by_id = {a.pk: a for a in Account.objects.filter(store=store)}
    lines = {}
    for row in result["rows"]:
        if row.target in {"bank", "cash"}:
            name = row.name
            existing_bank = BankAccount.objects.filter(store=store, name__iexact=name).first()
            account = (existing_bank or bank.add_bank_account(store, name=name, kind=row.target)).account
        elif row.target == "new":
            first, last, kind = NEW_RANGES[new_kind(row)]
            account = Account.objects.create(store=store, code=_free_code(store, first, last), name=row.name[:120],
                type=kind)
        else:
            account = accounts_by_id[int(row.target[1:])]
        row.account = account
        row.save(update_fields=["account"])
        if account.code in DOCUMENT_ACCOUNTS:
            continue    # carried by its documents / the stock per item, below
        lines[account.code] = lines.get(account.code, ZERO) + row.balance
    stock = result["stock"]
    entry = post_opening(store, date=imported.date, receivable=result["receivable"]["total"],
        payable=result["payable"]["total"], stock=(stock["shelf"], stock["mitra"]), lines=lines,
        memo="Saldo awal dari neraca saldo lama",
        actor=actor)
    imported.posted_at = timezone.now()
    imported.save(update_fields=["posted_at"])
    return entry


def compare(imported):
    """``[(account, old balance, books balance on the cut-off date, difference)]`` per account the old rows went
    to, debit positive, plus the total difference."""
    rows = list(imported.rows.select_related("account"))
    old = {}
    for row in rows:
        if row.account_id:
            old[row.account_id] = old.get(row.account_id, ZERO) + row.balance
    books = {item["account"]: item["d"] - item["c"] for item in JournalLine.objects.filter(
        entry__store=imported.store, entry__date__lte=imported.date, account__in=old.keys()).values("account")
        .annotate(d=Sum("debit", default=0), c=Sum("credit", default=0))}
    accounts = {a.pk: a for a in Account.objects.filter(pk__in=old.keys())}
    out = [(accounts[pk], value, books.get(pk, ZERO), books.get(pk, ZERO) - value)
           for pk, value in sorted(old.items(), key=lambda item: accounts[item[0]].code)]
    return out, sum((abs(diff) for *_rest, diff in out), ZERO)


# ── Details behind three migrated balances: customer deposits (2400), PPh not yet deposited (2150) and down
# payments to suppliers (1350) ──

CUSTOMER_CREDIT, PPH_PAYABLE, SUPPLIER_ADVANCES = "2400", "2150", "1350"
PPH_WORDS = [("4(2)", "pph4_2_sewa"), ("42", "pph4_2_sewa"), ("sewa", "pph4_2_sewa"), ("konstruksi", "pph4_2_konstruksi"),
             ("23", "pph23_jasa"), ("21", "pph21")]


def _cells(raw):
    return [c.strip() for c in (raw.split("\t") if "\t" in raw else raw.split(";"))]


def _opening_date(store):
    from .opening import existing
    entry = existing(store)
    if entry is None:
        raise TrialBalanceError("Posting saldo awal dulu; rinciannya dicatat per tanggal saldo awal.")
    return entry.date


@transaction.atomic
def add_opening_credits(store, text, *, actor=None):
    """Customer deposits (Uang muka pelanggan) the old books held: ``pelanggan; jumlah`` per row. Each becomes the
    customer's credit, usable on their next invoice or refundable; the money is already in the Saldo awal (2400),
    so nothing is booked. Every row or none; an unknown customer is added by name."""
    from apps.shops.models import Customer
    from apps.tax.invoice_batch import find_customer
    from apps.tax.models import CustomerCredit

    from .opening_paste import parse_amount
    day = _opening_date(store)
    rows = []
    for number, raw in enumerate((text or "").splitlines(), start=1):
        if not raw.strip():
            continue
        cells = _cells(raw) + [""] * 2
        name, amount = cells[0], parse_amount(cells[1])
        if number == 1 and name.lower() in {"pelanggan", "nama pelanggan", "customer"}:
            continue
        if not name or amount is None or amount <= 0:
            raise TrialBalanceError(f"Baris {number}: isi nama pelanggan dan jumlah uang muka.")
        rows.append((name, amount))
    if not rows:
        raise TrialBalanceError("Tempel minimal satu baris: pelanggan; jumlah.")
    made = []
    for name, amount in rows:
        customer = find_customer(store, name) or Customer.objects.create(store=store, name=name[:120], source=Customer.SOURCE_OPENING,
            status=Customer.STATUS_ACTIVE)
        made.append(CustomerCredit.objects.create(store=store, customer=customer, buyer_name=customer.name,
            kind="deposit", date=day, amount=amount, note="Saldo awal uang muka"))
    return made


@transaction.atomic
def add_opening_withholdings(store, text, *, actor=None):
    """PPh the old books still owed the tax office (Utang PPh): ``jenis; jumlah; pihak; NPWP`` per row (jenis 21, 23,
    4(2), or anything else). Each becomes a row of PPh dipotong not yet deposited, so it is paid through Setor PPh
    like any other; the debt is already in the Saldo awal (2150), so nothing is booked."""
    import uuid

    from .models import WITHHOLDING_KINDS, Withholding
    from .opening_paste import parse_amount
    day = _opening_date(store)
    rates = {code: rate for code, _l, _t, rate in WITHHOLDING_KINDS}
    rows = []
    for number, raw in enumerate((text or "").splitlines(), start=1):
        if not raw.strip():
            continue
        cells = _cells(raw) + [""] * 4
        kind_text, amount, party, npwp = cells[0].lower(), parse_amount(cells[1]), cells[2], cells[3]
        if number == 1 and kind_text in {"jenis", "jenis pph"}:
            continue
        if amount is None or amount <= 0:
            raise TrialBalanceError(f"Baris {number}: jumlah PPh tidak terbaca.")
        kind = next((code for word, code in PPH_WORDS if word in kind_text.replace(" ", "")), "lainnya")
        rows.append((kind, amount, party or "Saldo awal", npwp))
    if not rows:
        raise TrialBalanceError("Tempel minimal satu baris: jenis; jumlah; pihak; NPWP.")
    made = []
    for kind, amount, party, npwp in rows:
        rate = rates[kind]
        base = (amount * 100 / rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if rate else amount
        made.append(Withholding.objects.create(store=store, kind=kind, date=day, base=base, rate=rate, amount=amount,
            payee_name=party[:160], payee_npwp=npwp[:20], source_type="opening", source_id=uuid.uuid4().hex))
    return made


@transaction.atomic
def add_opening_supplier_advances(store, text, *, actor=None):
    """Down payments the old books had made to suppliers and not yet used (Uang muka pembelian):
    ``supplier; jumlah; keterangan`` per row. Each becomes an open advance of that supplier on the Saldo awal date,
    taken off its next bill with "Pakai uang muka" or paid back; the money is already in the Saldo awal (1350), so
    nothing is booked (``method="opening"``). Every row or none; an unknown supplier is added by name."""
    from .models import Supplier, SupplierAdvance
    from .opening_paste import parse_amount
    from .supplier_advances import next_number
    day = _opening_date(store)
    rows = []
    for number, raw in enumerate((text or "").splitlines(), start=1):
        if not raw.strip():
            continue
        cells = _cells(raw) + [""] * 3
        name, amount, note = cells[0], parse_amount(cells[1]), cells[2]
        if number == 1 and name.lower() in {"supplier", "nama supplier", "pemasok", "vendor"}:
            continue
        if not name or amount is None or amount <= 0:
            raise TrialBalanceError(f"Baris {number}: isi nama supplier dan jumlah uang muka.")
        rows.append((name, amount, note))
    if not rows:
        raise TrialBalanceError("Tempel minimal satu baris: supplier; jumlah; keterangan.")
    made = []
    for name, amount, note in rows:
        supplier = (Supplier.objects.filter(store=store, name__iexact=name.strip()).order_by("pk").first()
            or Supplier.objects.create(store=store, name=name.strip()[:200]))
        made.append(SupplierAdvance.objects.create(store=store, supplier=supplier, number=next_number(store, day),
            paid_on=day, amount=amount, method="opening", reference="Saldo awal",
            note=(note or "Saldo awal uang muka pembelian")[:200], created_by=actor))
    return made


DETAIL_FORMS = {   # wording and paste columns of each balance's form on the migration page
    CUSTOMER_CREDIT: {"label": "Uang muka pelanggan", "action": "credits", "unit": "pelanggan",
        "intro": "Uang muka per pelanggan, agar bisa dipakai di invoice berikutnya atau dikembalikan.",
        "columns": "pelanggan; jumlah", "example": "Toko Maju; 4.000.000"},
    PPH_PAYABLE: {"label": "Utang PPh", "action": "withholdings", "unit": "jenis",
        "intro": "PPh yang belum disetor per jenis, agar disetor lewat PPh dipotong.",
        "columns": "jenis (21 / 23 / 4(2) / lainnya); jumlah; pihak; NPWP", "example": "21; 1.000.000; Karyawan November; "},
    SUPPLIER_ADVANCES: {"label": "Uang muka pembelian", "action": "supplier_advances", "unit": "uang muka",
        "intro": "Uang muka yang sudah dibayar ke supplier dan belum dipakai, agar dipotong dari tagihan berikutnya "
            "(Pakai uang muka) atau dikembalikan supplier.",
        "columns": "supplier; jumlah; keterangan", "example": "PT Kain Nusantara; 15.000.000; DP PO-0912"},
}


def details(store):
    """The migrated balances that need their rows, as ``[{"code", "label", "book", "itemised", …form wording}]`` for
    each one the books hold: Uang muka pelanggan against the customers' credit, Utang PPh against PPh not yet
    deposited, Uang muka pembelian against the suppliers' open advances."""
    from apps.tax.models import CustomerCredit

    from .ledger import account_balances
    from .models import Withholding
    from .supplier_advances import open_total
    balances = {a.code: a.balance for a in account_balances(store)}
    out = []
    if balances.get(CUSTOMER_CREDIT):
        credit = CustomerCredit.objects.filter(store=store, voided=False).aggregate(t=Sum("amount", default=0),
            v=Sum("vat", default=0))
        out.append({"code": CUSTOMER_CREDIT, "book": balances[CUSTOMER_CREDIT], "itemised": credit["t"] - credit["v"]})
    if balances.get(PPH_PAYABLE):
        owed = Withholding.objects.filter(store=store, deposit__isnull=True).aggregate(t=Sum("amount", default=0))["t"]
        out.append({"code": PPH_PAYABLE, "book": balances[PPH_PAYABLE], "itemised": owed})
    if balances.get(SUPPLIER_ADVANCES):
        out.append({"code": SUPPLIER_ADVANCES, "book": balances[SUPPLIER_ADVANCES], "itemised": open_total(store)})
    return [{**row, **DETAIL_FORMS[row["code"]]} for row in out]
