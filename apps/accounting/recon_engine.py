"""Mesin rekonsiliasi bank: everything a statement line can be, ranked, and the one-step actions behind it.

``bank.suggestions`` finds one ledger line of the same amount. A bank line is often more than that:

* **several ledger lines** (``ledger_groups``): one deposit of two receipts, one transfer out for three bill
  payments already recorded;
* **open invoices or bills not paid in the books yet** (``invoice_candidates`` / ``bill_candidates``): the buyer's
  transfer quoting INV/2026/0012, or two invoices of one customer adding up to it. ``receive`` records the payment
  through ``tax.receipts.receive_payment`` (one receipt, any rest as customer credit) and matches it; ``pay`` pays
  the bills through ``payables.pay_bill`` and matches them;
* **a rule** (``BankRule``): "biaya admin" → 8100, booked through ``bank.create_and_match``.

``auto_reconcile`` does only what needs no choice: the unique ledger pairs (``bank.auto_match``), an invoice or bill
whose number the bank line quotes for exactly what is owed, and the rules marked ``auto``. Nothing here writes a
journal line of its own: payments, receipts and cash transactions post as they always do.
"""
import re
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q

from apps.shops.currency import angka

from .bank import BankError, create_and_match, is_matched, match_group, open_ledger_lines
from .ledger import CONTROL_ACCOUNTS, LedgerError, chart_of_accounts, is_cash_code
from .models import Account, BankRule, BankStatementLine, JournalLine

GROUP_DAYS = 7      # ledger lines this many days around the bank line may be grouped
GROUP_POOL = 18     # the nearest this many lines are searched (subset sum stays small)
GROUP_MAX = 4       # at most this many lines in one group
PARTY_MAX = 12      # a customer or supplier with more open documents than this is not searched for sums
MIN_NUMBER = 4      # a document number shorter than this is never "quoted"
FEE_MAX = Decimal(30_000)  # a gap up to this (and under a quarter of what is owed) may be a transfer fee
# PPh a buyer may hold back, on the invoice before PPN: (percent, label).
PPH_RATES = [(Decimal(2), "PPh 23 2%"), (Decimal("1.5"), "PPh 22 1,5%"), (Decimal(10), "PPh 4(2) 10%"),
    (Decimal("0.5"), "PPh final 0,5%"), (Decimal(4), "PPh 23 4% (tanpa NPWP)")]


def squash(text):
    """Letters and digits only, lower case: "INV/2026/0012" and "inv 2026 0012" read the same."""
    return re.sub(r"[^0-9a-z]", "", (text or "").lower())


def line_text(line):
    return f"{line.description} {line.reference}"


def quotes(line, number):
    key = squash(number)
    return len(key) >= MIN_NUMBER and key in squash(line_text(line))


def _subsets(items, target, value, *, max_size=GROUP_MAX, limit=2):
    """Up to ``limit`` combinations of 2..max_size items whose values add up to ``target`` (all values positive)."""
    found = []
    items = sorted(items, key=value, reverse=True)

    def walk(start, chosen, total):
        if len(found) >= limit:
            return
        if total == target and len(chosen) >= 2:
            found.append(list(chosen))
            return
        if len(chosen) == max_size:
            return
        for index in range(start, len(items)):
            amount = value(items[index])
            if total + amount > target:
                continue
            chosen.append(items[index])
            walk(index + 1, chosen, total + amount)
            chosen.pop()
            if len(found) >= limit:
                return
    walk(0, [], Decimal(0))
    return found


# --- ledger lines -------------------------------------------------------------------------------------------------

def ledger_groups(line, *, days=GROUP_DAYS, limit=2):
    """Groups of open ledger lines on this account (same direction, close in date) that add up to the bank line."""
    target = abs(line.amount)
    side = {"debit__gt": 0} if line.amount > 0 else {"credit__gt": 0}
    pool = list(open_ledger_lines(line.bank_account).filter(entry__date__gte=line.date - timedelta(days=days),
        entry__date__lte=line.date + timedelta(days=days), **side))
    pool = [j for j in pool if abs(j.debit - j.credit) < target]
    pool.sort(key=lambda j: abs((j.entry.date - line.date).days))
    return _subsets(pool[:GROUP_POOL], target, lambda j: abs(j.debit - j.credit), limit=limit)


# --- invoices and bills -------------------------------------------------------------------------------------------

def open_invoices(store):
    from apps.tax.receivables import open_invoices as invoices
    return [invoice for invoice in invoices(store) if not invoice.currency]


def open_bills(store):
    from .payables import open_bills as bills
    return [bill for bill in bills(store) if not bill.currency]


def _party(invoice):
    return ("c", invoice.order.customer_id) if invoice.order.customer_id else ("n", invoice.buyer_name.strip().lower())


def fee_cap(owed):
    return min(FEE_MAX, owed / 4)


def _gaps(line, docs, quoted, *, money_in):
    """A document the bank line pays less (money in) or more (money out) than owed, explained by PPh the buyer held
    back (exact to the rupiah, any document) or a transfer fee (quoted documents, or the only one that close)."""
    target = abs(line.amount)
    found = []
    close = [doc for doc in docs if 0 < (doc.amount_due - target if money_in else target - doc.amount_due)
        <= fee_cap(doc.amount_due)]
    for doc in docs:
        gap = doc.amount_due - target if money_in else target - doc.amount_due
        if gap <= 0:
            continue
        if money_in:
            base = doc.subtotal - doc.discount
            for rate, name in PPH_RATES:
                if abs((base * rate / 100).quantize(Decimal(1), rounding="ROUND_HALF_UP") - gap) <= 1:
                    found.append((doc, {"withheld": gap}, f"{name} dipotong pembeli ({angka(gap)})"))
                    break
        if gap <= fee_cap(doc.amount_due) and (doc in quoted or close == [doc]):
            found.append((doc, {"fee": gap}, f"Selisih {angka(gap)} sebagai biaya transfer"))
    return [(doc, extra, why.replace(",", ".")) for doc, extra, why in found]


def _candidates(line, docs, *, party, label, money_in=True):
    """What open ``docs`` (invoices or bills) this bank line may pay, best first: the documents it quotes, one
    document owing exactly the amount, then two to four documents of one party adding up to it."""
    target = abs(line.amount)
    out, seen = [], set()

    def add(chosen, why, quoted=False, withheld=Decimal(0), fee=Decimal(0)):
        key = (tuple(sorted(str(doc.pk) for doc in chosen)), withheld, fee)
        if key in seen:
            return
        seen.add(key)
        total = sum((doc.amount_due for doc in chosen), Decimal(0))
        net = total - withheld - fee if money_in else total + fee
        out.append({"docs": chosen, "total": total, "why": why, "quoted": quoted,
            "rest": target - total if not (withheld or fee) else Decimal(0),
            "exact": net == target, "withheld": withheld, "fee": fee})

    quoted = [doc for doc in docs if doc.number and quotes(line, doc.number)]
    if quoted:
        total = sum((doc.amount_due for doc in quoted), Decimal(0))
        if total == target:
            add(quoted, f"{label} disebut di mutasi, jumlahnya pas", True)
        else:
            for doc in quoted:
                if doc.amount_due == target:
                    add([doc], f"{label} disebut di mutasi, jumlahnya pas", True)
            if total > target or (len(quoted) == 1 and money_in):
                add(quoted, f"{label} disebut di mutasi, " + ("bayar sebagian" if total > target else
                    "sisanya jadi kredit"), True)
    for doc in docs:
        if doc.amount_due == target:
            add([doc], "Sisa tagihan sama dengan mutasi")
    for doc, extra, why in _gaps(line, docs, quoted, money_in=money_in):
        add([doc], why, doc in quoted, **extra)
    by_party = {}
    for doc in docs:
        if doc.amount_due < target:
            by_party.setdefault(party(doc), []).append(doc)
    for group in by_party.values():
        if 2 <= len(group) <= PARTY_MAX:
            for chosen in _subsets(group, target, lambda d: d.amount_due, limit=1):
                add(chosen, f"{len(chosen)} {label.lower()} dari satu pihak, jumlahnya pas")
    return out[:5]


def invoice_candidates(line, invoices):
    if line.amount <= 0:
        return []
    return _candidates(line, invoices, party=_party, label="Invoice")


def bill_candidates(line, bills):
    if line.amount >= 0:
        return []
    return _candidates(line, bills, party=lambda bill: bill.supplier_id, label="Tagihan", money_in=False)


# --- rules ----------------------------------------------------------------------------------------------------------

def rules_for(bank_account):
    return list(BankRule.objects.filter(Q(bank_account__isnull=True) | Q(bank_account=bank_account),
        store_id=bank_account.store_id))


def rule_for(line, rules):
    text = line_text(line).lower()
    for rule in rules:
        if rule.direction == BankRule.IN and line.amount < 0 or rule.direction == BankRule.OUT and line.amount > 0:
            continue
        words = rule.words.lower().split()
        if words and all(word in text for word in words):
            return rule
    return None


def save_rule(store, *, words, account_code, direction=BankRule.ANY, bank_account=None, description="", auto=True,
        actor=None):
    words = " ".join((words or "").split())
    if len(words) < 3:
        raise BankError("Tulis kata yang selalu ada di keterangan mutasi (minimal 3 huruf).")
    if direction not in dict(BankRule.DIRECTIONS):
        raise BankError("Arah mutasi tidak dikenal.")
    if account_code in CONTROL_ACCOUNTS:
        raise BankError(CONTROL_ACCOUNTS[account_code])
    known = account_code in chart_of_accounts(store) or Account.objects.filter(store=store, code=account_code).exists()
    if not known or is_cash_code(account_code):
        raise BankError("Pilih akun lawan (bukan rekening kas/bank).")
    if bank_account is not None and bank_account.store_id != store.id:
        raise BankError("Rekening tidak ditemukan.")
    rule, _created = BankRule.objects.update_or_create(store=store, bank_account=bank_account, words=words,
        direction=direction, defaults={"account_code": account_code, "description": description[:200],
            "auto": auto, "created_by": actor})
    return rule


# --- one-step actions -----------------------------------------------------------------------------------------------

def _fresh(line):
    line = BankStatementLine.objects.select_for_update().select_related("bank_account__account").get(pk=line.pk)
    if line.status != BankStatementLine.UNMATCHED:
        raise BankError("Mutasi ini sudah diproses.")
    return line


def _gap_amount(value, name):
    value = Decimal(str(value or 0))
    if value < 0:
        raise BankError(f"{name} tidak boleh negatif.")
    return value


def _fee_entry(line, fee, memo):
    """The transfer fee the bank took, as Kirim uang to Biaya administrasi bank from the same account."""
    from .bank import record_cash_transaction
    from .ledger import BANK_CHARGES
    from .models import CashTransaction
    txn = record_cash_transaction(line.store, kind=CashTransaction.SPEND, bank_account=line.bank_account,
        date=line.date, lines=[(BANK_CHARGES, memo, fee)], reference=line.reference[:120], description=memo)
    return ("cash", str(txn.pk))


@transaction.atomic
def receive(statement_line, invoices, *, withheld=0, fee=0, actor=None):
    """Record the buyer's transfer against ``invoices`` (oldest first, up to the amount; any rest is customer
    credit) and match it to the bank line in the same transaction.

    One invoice may be paid short by PPh the buyer held back (``withheld``: settles the invoice, booked to PPh
    dibayar di muka with a bukti potong) and / or a transfer fee (``fee``: the receipt is for the whole, the fee is a
    Kirim uang to Biaya administrasi bank); then the bank line must be exactly what is owed less both."""
    from apps.tax.receipts import ReceiptError, receive_payment
    line = _fresh(statement_line)
    invoices = list(invoices)
    withheld, fee = _gap_amount(withheld, "PPh dipotong"), _gap_amount(fee, "Biaya transfer")
    if line.amount <= 0:
        raise BankError("Hanya uang masuk yang bisa menjadi pembayaran invoice.")
    if not invoices:
        raise BankError("Pilih invoice yang dibayar.")
    if len({_party(invoice) for invoice in invoices}) > 1:
        raise BankError("Invoice yang dipilih milik pembeli yang berbeda. Satu transfer untuk satu pembeli.")
    if any(invoice.store_id != line.store_id or invoice.currency for invoice in invoices):
        raise BankError("Invoice valas diterima dari halaman invoicenya.")
    first = invoices[0]
    if withheld or fee:
        if len(invoices) > 1:
            raise BankError("PPh dipotong dan biaya transfer dicatat untuk satu invoice saja.")
        if fee > fee_cap(first.amount_due):
            raise BankError("Selisih itu terlalu besar untuk biaya transfer.")
        if first.amount_due - withheld - fee != line.amount:
            raise BankError("Sisa tagihan dikurangi PPh dan biaya transfer harus sama dengan mutasi bank.")
        money, allocations = first.amount_due - withheld, [(first, first.amount_due - withheld, withheld)]
    else:
        money, left, allocations = line.amount, line.amount, []
        for invoice in sorted(invoices, key=lambda i: (i.due_date or i.issued_on, i.issued_on)):
            part = min(invoice.amount_due, left)
            if part > 0:
                allocations.append((invoice, part))
                left -= part
    try:
        receipt = receive_payment(line.store, customer=first.order.customer, buyer_name=first.buyer_name,
            date=line.date, amount=money, method="transfer", allocations=allocations,
            reference=(line.reference or line.description)[:120], bank_account=line.bank_account,
            note="Dari mutasi bank", keep_rest=True, actor=actor)
    except (ReceiptError, LedgerError) as error:
        raise BankError(str(error)) from error
    sources = [("invoice_payment", str(payment.pk)) for payment in receipt.allocations.all()]
    if receipt.deposit:
        sources.append(("receipt_deposit", str(receipt.pk)))
    if fee:
        sources.append(_fee_entry(line, fee, f"Biaya transfer {first.number}"))
    match_group(line, _lines_of(line, sources), actor=actor)
    return receipt


@transaction.atomic
def pay(statement_line, bills, *, fee=0, actor=None):
    """Pay ``bills`` (soonest due first) with the money that left the bank and match the payments to it. The whole
    amount must go to the bills: more than they owe is refused (record it as Uang muka pembelian instead), unless
    it is the bank's transfer fee on one bill (``fee``, a Kirim uang to Biaya administrasi bank)."""
    from apps.shops.permissions import maker_may_not_check

    from . import approvals
    from .payables import PayableError, pay_bill
    line = _fresh(statement_line)
    bills = list(bills)
    if line.amount >= 0:
        raise BankError("Hanya uang keluar yang bisa menjadi pembayaran tagihan.")
    if not bills:
        raise BankError("Pilih tagihan yang dibayar.")
    if any(bill.store_id != line.store_id or bill.currency for bill in bills):
        raise BankError("Tagihan valas dibayar dari halaman tagihannya.")
    fee = _gap_amount(fee, "Biaya transfer")
    owed = sum((bill.amount_due for bill in bills), Decimal(0))
    if fee and (len(bills) > 1 or owed + fee != -line.amount or fee > fee_cap(owed)):
        raise BankError("Biaya transfer dicatat untuk satu tagihan, dan tagihan + biaya harus sama dengan mutasi.")
    if owed < -line.amount - fee:
        raise BankError("Mutasi lebih besar dari sisa tagihan yang dipilih. Catat kelebihannya sebagai Uang muka "
            "pembelian, lalu cocokkan.")
    if approvals.required(line.store, "bill_payment", -line.amount, actor):
        raise BankError("Pembayaran sebesar ini perlu persetujuan. Bayar dari halaman tagihan, lalu cocokkan.")
    for bill in bills if actor is not None else []:
        if maker_may_not_check(line.store, actor, bill.created_by, "books.edit"):
            raise BankError("Orang yang membuat tagihan tidak boleh membayarnya sendiri.")
    left, sources = -line.amount - fee, []
    for bill in sorted(bills, key=lambda b: (b.due_date or b.bill_date, b.bill_date)):
        part = min(bill.amount_due, left)
        if part <= 0:
            continue
        try:
            payment = pay_bill(bill, amount=part, paid_on=line.date, method="transfer",
                reference=(line.reference or line.description)[:120], actor=actor, bank_account=line.bank_account)
        except (PayableError, LedgerError) as error:
            raise BankError(f"{bill.number or bill.supplier.name}: {error}") from error
        sources.append(("bill_payment", str(payment.pk)))
        left -= part
    if fee:
        sources.append(_fee_entry(line, fee, f"Biaya transfer {bills[0].number or bills[0].supplier.name}"))
    match_group(line, _lines_of(line, sources), actor=actor)
    return len(sources)


def _lines_of(line, sources):
    query = Q()
    for kind, key in sources:
        query |= Q(entry__source_type=kind, entry__source_id=key)
    found = list(JournalLine.objects.filter(query, account=line.bank_account.account, entry__superseded=False)
        .select_related("entry"))
    if sum((j.debit - j.credit for j in found), Decimal(0)) != line.amount:
        raise BankError("Pembukuan pembayaran tidak sama dengan mutasi bank. Tidak ada yang disimpan.")
    return found


@transaction.atomic
def apply_rule(statement_line, rule, *, actor=None):
    matched = create_and_match(statement_line, account_code=rule.account_code,
        description=rule.description or statement_line.description, actor=actor)
    BankRule.objects.filter(pk=rule.pk).update(used=rule.used + 1)
    return matched


def auto_reconcile(bank_account, *, actor=None):
    """Everything that needs no choice, in order of certainty. Returns counts per kind. Without ``actor`` (the
    bank feed's worker) no bill is paid: only ledger pairs, quoted invoices and rules."""
    from .bank import auto_match
    done = {"ledger": auto_match(bank_account, actor=actor), "invoices": 0, "bills": 0, "rules": 0}
    lines = list(BankStatementLine.objects.filter(bank_account=bank_account, status=BankStatementLine.UNMATCHED))
    if not lines:
        return done
    invoices = open_invoices(bank_account.store) if any(line.amount > 0 for line in lines) else []
    bills = open_bills(bank_account.store) if any(line.amount < 0 for line in lines) else []
    rules = [rule for rule in rules_for(bank_account) if rule.auto]
    for line in lines:
        if _has_ledger_pair(line):
            continue  # a recorded payment may be this line: a person chooses
        # Money out is paid against bills only when a person pressed the button (approvals, maker-checker).
        docs = invoice_candidates(line, invoices) if line.amount > 0 else (
            bill_candidates(line, bills) if actor is not None else [])
        sure = [c for c in docs if c["quoted"] and c["exact"] and not c["withheld"] and not c["fee"]]
        try:
            if len(sure) == 1:
                if line.amount > 0:
                    receive(line, sure[0]["docs"], actor=actor)
                    invoices = [i for i in invoices if i not in sure[0]["docs"]]
                    done["invoices"] += 1
                else:
                    pay(line, sure[0]["docs"], actor=actor)
                    bills = [b for b in bills if b not in sure[0]["docs"]]
                    done["bills"] += 1
                continue
            rule = rule_for(line, rules)
            if rule:
                apply_rule(line, rule, actor=actor)
                done["rules"] += 1
        except (BankError, LedgerError):
            continue
    return done


def _has_ledger_pair(line):
    side = {"debit": line.amount} if line.amount > 0 else {"credit": -line.amount}
    return open_ledger_lines(line.bank_account).filter(entry__date__gte=line.date - timedelta(days=GROUP_DAYS),
        entry__date__lte=line.date + timedelta(days=GROUP_DAYS), **side).exists()


def annotate(lines, bank_account):
    """Attach ``groups``, ``invoices``, ``bills`` and ``rule`` to each unmatched line shown on the page."""
    store = bank_account.store
    invoices = open_invoices(store) if any(line.amount > 0 for line in lines) else []
    bills = open_bills(store) if any(line.amount < 0 for line in lines) else []
    rules = rules_for(bank_account)
    for line in lines:
        line.groups = [] if getattr(line, "suggestions", None) else ledger_groups(line)
        line.invoices = invoice_candidates(line, invoices)
        line.bills = bill_candidates(line, bills)
        line.rule = rule_for(line, rules)
        side = {"debit__gt": 0} if line.amount > 0 else {"credit__gt": 0}
        line.nearby = list(open_ledger_lines(bank_account).filter(
            entry__date__gte=line.date - timedelta(days=14), entry__date__lte=line.date + timedelta(days=14),
            **side)[:15])
    return lines


def unmatched_lines_total(store):
    """For Beranda / Pusat rekonsiliasi: unmatched statement lines of every account."""
    return BankStatementLine.objects.filter(store=store, status=BankStatementLine.UNMATCHED).count()


__all__ = ["annotate", "auto_reconcile", "bill_candidates", "invoice_candidates", "is_matched", "ledger_groups",
    "pay", "receive", "save_rule"]
