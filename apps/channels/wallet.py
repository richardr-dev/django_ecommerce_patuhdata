"""Saldo penjual: the marketplace wallet between a released order and the company's bank.

Shopee and TikTok Shop do not pay each order into the bank. A finished order's money is released into the seller's
wallet (Saldo Penjual / Saldo Toko); the seller withdraws to the bank later, in lumps, and pays ads and penalties
from the same wallet. Booked that way, the bank statement matches the books:

* each marketplace shop has its own e-wallet money account (``ensure_wallet``) and released income lands there
  (``SalesChannel.payout_bank_account``: income file, wallet file and the Shopee API all use it);
* the wallet's transaction history (``parse``) is read and every row planned (``plan``, writes nothing) and booked
  (``apply``), each once:
  - order income → the order's release through ``income.import_income`` (fees = what was paid − what was released),
    or "sudah tercatat" when the income report already booked it (a different amount is shown);
  - withdrawal → a Kas & bank transfer wallet → the chosen bank account, which bank reconciliation then matches with
    the bank's own line;
  - ads, fees and penalties paid from the wallet → Kirim uang to the expense account (``KINDS``);
  - compensation or another credit → Terima uang to 7200 Pendapatan lain;
  - anything not recognised waits until the person picks an account for it.
* the file's last balance is compared with the wallet account's balance on that day.

Booked rows carry ``CashTransaction.reference`` ``mw-<hash>`` (date, amount, text of the row), so the same file, or
two overlapping ones, books nothing twice. Headers are read by keywords, Indonesian or English; **not yet checked
against a real Shopee or TikTok wallet export.**"""
import hashlib
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from django.db import transaction

from apps.accounting import bank
from apps.accounting.models import BankAccount, CashTransaction
from apps.shops.currency import angka

from . import later_settlements
from .adapters import PLATFORMS
from .models import ChannelOrder, ChannelOrderIncome
from .reporting import ADS_ACCOUNTS as AD_ACCOUNTS

ZERO = Decimal(0)
OTHER_INCOME = "7200"
FEE_ACCOUNT = "6130"   # potongan marketplace / selisih ongkir (Biaya marketplace lainnya)

DATE_WORDS = ("tanggal", "waktu", "date", "time")
TYPE_WORDS = ("jenis transaksi", "tipe transaksi", "jenis", "tipe", "type", "kategori", "transaction type")
DESC_WORDS = ("deskripsi", "keterangan", "description", "detail", "catatan", "remark")
ORDER_WORDS = ("no. pesanan", "nomor pesanan", "id pesanan", "order id", "order no", "order sn", "no pesanan")
AMOUNT_WORDS = ("jumlah", "nominal", "amount", "nilai", "total")
IN_WORDS = ("uang masuk", "masuk", "kredit", "credit", "income", "pemasukan")
OUT_WORDS = ("uang keluar", "keluar", "debit", "debet", "pengeluaran", "expense")
FLOW_WORDS = ("arus dana", "arus", "aliran dana", "direction", "flow", "mutasi")
BALANCE_WORDS = ("saldo akhir", "saldo setelah", "saldo", "balance")
STATUS_WORDS = ("status",)
NOT_DONE = ("gagal", "failed", "batal", "cancel", "ditolak", "rejected", "menunggu", "pending", "diproses",
    "processing", "reversed")

KINDS = {
    "income": "Penghasilan pesanan",
    "withdrawal": "Penarikan ke bank",
    "ads": "Iklan",
    "fee": "Biaya / denda marketplace",
    "credit": "Kompensasi / dana masuk lain",
    "other": "Perlu dipilih",
}
_WORDS = [
    ("ads", ("iklan", "ads", "advert", "promosi berbayar", "topads", "top up saldo iklan", "isi saldo iklan")),
    ("fee", ("denda", "penalti", "penalty", "potongan", "biaya", "fee", "charge", "tagihan")),
    ("withdrawal", ("penarikan", "tarik dana", "withdraw", "pencairan ke rekening", "transfer ke rekening",
        "transfer ke bank", "payout to bank")),
    ("credit", ("kompensasi", "klaim", "penggantian", "compensation", "claim", "reimburse", "bonus", "cashback",
        "rebate")),
    ("income", ("penghasilan", "pendapatan pesanan", "dana pesanan", "dana dilepaskan", "settlement", "income",
        "order income", "pesanan selesai")),
]


@dataclass
class WalletRow:
    line: int
    on: date
    text: str                 # type and description together, as shown
    amount: Decimal           # signed: + into the wallet, − out of it
    order_id: str = ""
    balance: Decimal | None = None
    kind: str = "other"
    status: str = ""          # plan: new / done / skip / wait
    note: str = ""
    account: str = ""         # plan: the account it is booked against (fees, ads, credit, other)
    key: str = ""
    extra: dict = field(default_factory=dict)


class WalletError(ValueError):
    pass


# ── The wallet account ──

def wallet_of(channel):
    """The shop's wallet account, when its released money already goes to an e-wallet account."""
    account = channel.payout_bank_account
    return account if account is not None and account.kind == "ewallet" and account.is_active else None


@transaction.atomic
def ensure_wallet(channel):
    """The shop's own "Saldo <marketplace> · <shop>" e-wallet account, made when missing, and set as where its
    released money goes."""
    found = wallet_of(channel)
    if found:
        return found
    label = PLATFORMS[channel.platform].label if channel.platform in PLATFORMS else channel.platform
    name = f"Saldo {label} · {channel.name}"[:120]
    found = BankAccount.objects.filter(store=channel.store, name__iexact=name).first() or bank.add_bank_account(
        channel.store, name=name, kind="ewallet", bank_name=label)
    channel.payout_bank_account = found
    channel.save(update_fields=["payout_bank_account"])
    return found


# ── Reading the file ──

def _norm(text):
    return " ".join(str(text or "").lower().split())


def _find(headers, words, taken=()):
    for word in words:
        for index, header in enumerate(headers):
            if index not in taken and word in header:
                return index
    return None


def _amount(text):
    text = re.sub(r"(?i)rp|idr|\s", "", str(text or ""))
    if not text:
        return None
    negative = text.startswith("-") or (text.startswith("(") and text.endswith(")"))
    text = text.strip("-()+")
    if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d+)?", text):
        text = text.replace(".", "")
    elif re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", text):
        text = text.replace(",", "")
    try:
        value = Decimal(text.replace(",", "."))
    except ArithmeticError:
        return None
    return -value if negative else value


def _date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    for layout in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M",
            "%d/%m/%Y", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d-%m-%Y", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:19], layout).date()
        except ValueError:
            continue
    return None


def classify(text, amount, order_id):
    """The kind of a wallet row from its words, its direction and whether it names an order."""
    low = _norm(text)
    if order_id and amount > 0:
        return "income"     # money in for a named order is its release, whatever else the text says
    for kind, words in _WORDS:
        if any(word in low for word in words):
            if kind == "income" and amount < 0:
                break
            if kind == "fee" and amount > 0:
                return "credit"
            return kind
    return "other"


def header_at(rows):
    """The row holding a balance history's titles among the first ones (a date, and an amount or money in + out),
    or None."""
    for position, row in enumerate(rows[:15]):
        headers = [_norm(cell) for cell in row]
        if _find(headers, DATE_WORDS) is not None and (_find(headers, AMOUNT_WORDS) is not None or (
                _find(headers, IN_WORDS) is not None and _find(headers, OUT_WORDS) is not None)):
            return position
    return None


def parse(rows):
    """Rows of the file (lists of cells, ``parsers._sheet.rows_of``) → ``[WalletRow]`` of the completed
    transactions, oldest first. Raises WalletError when the columns are not found."""
    head_at = header_at(rows)
    if head_at is None:
        raise WalletError("Kolom Tanggal dan Jumlah tidak ditemukan. Unggah riwayat transaksi Saldo Penjual "
            "(Shopee) atau laporan saldo / penarikan TikTok Shop.")
    headers = [_norm(cell) for cell in rows[head_at]]
    balance = _find(headers, BALANCE_WORDS)
    taken = {balance} if balance is not None else set()
    when = _find(headers, DATE_WORDS)
    taken.add(when)
    order = _find(headers, ORDER_WORDS, taken)
    taken.add(order)
    money_in = _find(headers, ("uang masuk", "dana masuk", "masuk", "kredit", "credit", "pemasukan"), taken)
    money_out = _find(headers, ("uang keluar", "dana keluar", "keluar", "debit", "debet", "pengeluaran"), taken)
    if money_in is not None and money_out is not None:
        taken |= {money_in, money_out}
        amount = None
    else:
        money_in = money_out = None
        amount = _find(headers, AMOUNT_WORDS, taken)
        taken.add(amount)
    flow = _find(headers, FLOW_WORDS, taken)
    taken.add(flow)
    status = _find(headers, STATUS_WORDS, taken)
    taken.add(status)
    kind = _find(headers, TYPE_WORDS, taken)
    taken.add(kind)
    desc = _find(headers, DESC_WORDS, taken)

    def cell(row, index):
        return row[index] if index is not None and index < len(row) and row[index] is not None else ""

    out = []
    for number, row in enumerate(rows[head_at + 1:], start=head_at + 2):
        if not any(str(value or "").strip() for value in row):
            continue
        on = _date(cell(row, when))
        if on is None:
            if any(char.isdigit() for char in str(cell(row, when))) and any(
                    _amount(cell(row, index)) for index in (amount, money_in, money_out) if index is not None):
                raise WalletError(f"Baris {number}: tanggal “{str(cell(row, when))[:30]}” tidak terbaca. Tulis seperti 31/12/2026.")
            continue
        if amount is not None:
            value = _amount(cell(row, amount))
            if value is None:
                continue
            direction = _norm(cell(row, flow))
            if value > 0 and any(word in direction for word in OUT_WORDS):
                value = -value
        else:
            got_in, got_out = _amount(cell(row, money_in)) or ZERO, _amount(cell(row, money_out)) or ZERO
            value = abs(got_in) - abs(got_out)
        if not value:
            continue
        if any(word in _norm(cell(row, status)) for word in NOT_DONE):
            continue
        text = " · ".join(part for part in (str(cell(row, kind)).strip(), str(cell(row, desc)).strip()) if part)
        order_id = str(cell(row, order)).strip()
        order_id = order_id.removesuffix(".0")
        found_balance = _amount(cell(row, balance)) if balance is not None else None
        out.append(WalletRow(line=number, on=on, text=text[:300], amount=value, order_id=order_id[:80],
            balance=found_balance))
    if not out:
        raise WalletError("Tidak ada transaksi selesai di file ini.")
    out.sort(key=lambda r: (r.on, r.line))
    return out


def api_ready(channel):
    """True when the shop's wallet can be read from the marketplace API (Shopee or TikTok Shop, connected)."""
    from .connectors import for_channel
    connector = for_channel(channel)
    return bool(connector and channel.connection == "api" and channel.encrypted_credentials and connector.ready)


def api_label(channel):
    from .connectors import for_channel
    connector = for_channel(channel)
    return connector.label if connector else ""


def from_api(channel, start, end):
    """The wallet's completed transactions from the marketplace API, as ``[WalletRow]`` oldest first; then
    ``plan`` / ``apply`` as for a file. Raises WalletError when nothing came back."""
    from apps.integrations.http import ProviderError

    from .adapters import ChannelNotReady, adapter_for
    try:
        found = adapter_for(channel).fetch_wallet(start, end)
    except (ChannelNotReady, ProviderError) as error:
        raise WalletError(f"{api_label(channel)}: {error}"[:300]) from error
    rows = [WalletRow(line=number, on=on, text=text[:300], amount=amount, order_id=order[:80], balance=balance,
        extra={"txid": txid} if txid else {}) for number, (on, text, amount, order, balance, txid)
        in enumerate(found, start=1)]
    if not rows:
        raise WalletError(f"Tidak ada transaksi saldo selesai di {api_label(channel)} pada periode ini.")
    rows.sort(key=lambda r: (r.on, r.line))
    return rows


# ── Planning and booking ──

def _key(channel, row):
    if row.extra.get("txid"):     # from the Shopee API: its own transaction id
        return f"mw-{hashlib.sha1(f'{channel.pk}|tx|{row.extra["txid"]}'.encode()).hexdigest()[:20]}"
    digest = hashlib.sha1(f"{channel.pk}|{row.on:%Y%m%d}|{row.amount}|{_norm(row.text)}|{row.order_id}".encode())
    return f"mw-{digest.hexdigest()[:20]}"


def _orders_named(channel, rows):
    """Order IDs of the shop mentioned in rows without an order column (a number inside the description)."""
    words = set()
    for row in rows:
        if not row.order_id:
            words.update(re.findall(r"[0-9A-Z]{10,24}", row.text.upper()))
    if not words:
        return set()
    return set(ChannelOrder.objects.filter(channel=channel, external_order_id__in=words)
        .values_list("external_order_id", flat=True))


def default_account(channel, kind):
    return {"ads": AD_ACCOUNTS.get(channel.platform, "6400"), "fee": FEE_ACCOUNT, "credit": OTHER_INCOME}.get(kind, "")


def plan(channel, rows, *, choices=None):
    """Mark what booking each row would do (``status``: new / done / skip / wait) without writing. ``choices`` maps
    a row's ``key`` to an account code the person picked (for "other" rows, or to change a suggestion)."""
    choices = choices or {}
    named = _orders_named(channel, rows)
    for row in rows:
        if not row.order_id:
            row.order_id = next((word for word in re.findall(r"[0-9A-Z]{10,24}", row.text.upper()) if word in named),
                "")
        row.kind = classify(row.text, row.amount, row.order_id)
        row.key = _key(channel, row)
    # Two transactions of one day may look exactly alike (same amount and text): the n-th one in the file is booked
    # already only when n of them are in the books.
    booked = Counter(CashTransaction.objects.filter(store=channel.store, voided=False,
        reference__in=[row.key for row in rows]).values_list("reference", flat=True))
    met = Counter()
    ids = [row.order_id for row in rows if row.order_id and row.kind != "withdrawal"]
    orders = {co.external_order_id: co for co in ChannelOrder.objects.filter(channel=channel,
        external_order_id__in=ids).select_related("order")}
    incomes = {i.channel_order.external_order_id: i for i in ChannelOrderIncome.objects.filter(
        channel_order__channel=channel, channel_order__external_order_id__in=ids).select_related("channel_order")
        .prefetch_related("settlements")}
    seen_orders = set()
    for row in rows:
        if row.order_id in incomes and any(s.net_released == row.amount and s.released_on == row.on
                for s in incomes[row.order_id].settlements.all()):       # a later settlement of the income report
            row.account, row.status, row.note = "", "done", "Sudah tercatat dari laporan penghasilan."
            continue
        if row.kind == "income" and row.order_id in seen_orders:
            # One release settles an order; a later one (an adjustment) is real money too: a person says what it is.
            row.kind = "other"
        if row.kind == "income":
            row.account = ""
            if not row.order_id:
                row.status, row.note = "wait", "Nomor pesanan tidak terbaca. Pilih akun bila ini bukan penghasilan pesanan."
                row.kind = "other"
            elif row.order_id not in orders:
                row.status, row.note = "wait", "Pesanan belum diimpor. Impor pesanannya dulu, lalu periksa lagi."
            elif row.order_id in incomes and incomes[row.order_id].payout_reference:
                income = incomes[row.order_id]
                first = later_settlements.first_net(income)
                if first == row.amount:
                    row.status, row.note = "done", "Sudah tercatat dari laporan penghasilan."
                else:
                    sign = "-" if first < 0 else ""
                    row.status, row.note = "wait", (f"Pesanan ini tercatat cair {sign}{angka(abs(first))}. Bila baris ini "
                        "penyelesaian tambahan, unggah laporan penghasilan yang memuatnya: rinciannya ada di sana.")
            elif orders[row.order_id].order.status in {"cancelled", "returned", "refunded"}:
                row.status, row.note = "wait", "Pesanan dibatalkan/diretur di buku. Periksa pesanannya."
            else:
                row.status, row.note = "new", "Dicatat sebagai dana cair pesanan (biaya = dibayar pembeli − dana cair)."
            seen_orders.add(row.order_id)
            continue
        met[row.key] += 1
        if booked[row.key] >= met[row.key]:
            row.status, row.note = "done", "Sudah dicatat dari file sebelumnya."
            row.account = choices.get(row.key, "") or default_account(channel, row.kind)
            continue
        if row.kind == "withdrawal":
            if row.amount > 0:
                row.kind = "other"
            else:
                row.status, row.note = "new", "Transfer dari saldo ke rekening bank yang dipilih."
                continue
        row.account = choices.get(row.key, "") or default_account(channel, row.kind)
        if row.account:
            row.status = "new"
        else:
            row.status, row.note = "wait", ("Penyelesaian lain untuk pesanan di baris sebelumnya. Pilih akunnya."
                if row.order_id in seen_orders else "Pilih akun untuk baris ini.")
    return rows


def summary(rows, *, wallet=None, bank_account=None):
    """Totals for the page, and the balance check when the file carries balances."""
    totals = {kind: ZERO for kind in KINDS}
    counts = {"new": 0, "done": 0, "wait": 0, "skip": 0}
    for row in rows:
        totals[row.kind] += row.amount
        counts[row.status] = counts.get(row.status, 0) + 1
    last = next((row for row in reversed(rows) if row.balance is not None), None)
    result = {"totals": totals, "counts": counts, "first": rows[0].on, "last": rows[-1].on,
        "file_balance": last.balance if last else None, "balance_on": last.on if last else None}
    if wallet is not None and last is not None:
        book = bank.balances(wallet.store, [wallet], end=last.on)[wallet.id]
        result["book_balance"], result["balance_gap"] = book, last.balance - book
    return result


@transaction.atomic
def apply(channel, rows, *, bank_account, actor=None):
    """Book every row planned as new. Returns ``{"income": n, "withdrawals": n, "other": n, "errors": [...]}``."""
    from .income import import_income
    from .parsers.income import IncomeRow
    wallet = wallet_of(channel)
    if wallet is None:
        raise WalletError("Buat akun saldo toko ini dulu.")
    no_bank = bank_account is None or bank_account.pk == wallet.pk or bank_account.store_id != channel.store_id
    if no_bank and any(row.status == "new" and row.kind == "withdrawal" for row in rows):
        raise WalletError("Pilih rekening bank tujuan penarikan.")
    done = {"income": 0, "withdrawals": 0, "other": 0, "matched": 0, "errors": []}
    transfers = []
    income_rows = [IncomeRow(order_id=row.order_id, net=row.amount, released_on=row.on, fees={}, line=row.line)
        for row in rows if row.status == "new" and row.kind == "income"]
    if income_rows:
        result = import_income(channel, income_rows, actor=actor, bank_account=wallet)
        done["income"] = result["orders"]
        done["errors"] += result["errors"]
    label = PLATFORMS[channel.platform].label if channel.platform in PLATFORMS else channel.platform
    for row in rows:
        if row.status != "new" or row.kind == "income":
            continue
        if row.kind == "withdrawal":
            txn = bank.record_cash_transaction(channel.store, kind=CashTransaction.TRANSFER, bank_account=wallet,
                to_bank_account=bank_account, date=row.on, amount=-row.amount, reference=row.key,
                description=f"Penarikan saldo {label}: {row.text}"[:300], actor=actor)
            transfers.append(txn)
            done["withdrawals"] += 1
            continue
        kind = CashTransaction.RECEIVE if row.amount > 0 else CashTransaction.SPEND
        # The order number stays readable, so the income report never books the same money again.
        order = f" · {row.order_id}" if row.order_id and row.order_id not in row.text else ""
        bank.record_cash_transaction(channel.store, kind=kind, bank_account=wallet, date=row.on,
            lines=[(row.account, row.text[:200] or KINDS[row.kind], abs(row.amount))], contact=label,
            reference=row.key, description=f"Saldo {label}{order}: {row.text}"[:300], actor=actor)
        done["other"] += 1
    if transfers:
        # A withdrawal whose bank line is already imported pairs up at once (one candidate each way only).
        from apps.accounting.models import JournalLine
        lines = list(JournalLine.objects.filter(entry__source_type="cash", entry__superseded=False,
            entry__source_id__in=[str(t.pk) for t in transfers], account=bank_account.account))
        done["matched"] = bank.auto_match(bank_account, actor=actor, journal_lines=lines)
    return done
