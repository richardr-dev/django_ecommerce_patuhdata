"""Rekonsiliasi marketplace: one shop's money from the sale to the bank, with what is stuck at each step.

    Penjualan (invoices)  →  Dana dilepas (income, fees, PPh 22)  →  Saldo penjual  →  Ditarik ke bank  →  Cocok
                                                                                                       di mutasi bank

Per shop and period: the figures of each step (from ``marketplace_tax.build``, the wallet account's ledger, its
transfers and the bank reconciliation), then the lists a person acts on:

* **Dana belum cair**: sold orders (invoice standing, not cancelled or returned) with no release yet, oldest
  first, with the days since the order; ``late_days`` (``limits``, 14 by default) and over is late (a marketplace releases a few days after the
  buyer confirms, so a late one is worth a claim);
* **Biaya tidak wajar**: releases whose fees are above ``HIGH_FEE`` of what the buyer paid;
* **Penarikan belum ada di mutasi bank**: withdrawals from the wallet whose line in the receiving bank account no
  statement line has matched yet (``transfer_days`` and over);
* the wallet's ledger balance at the period end;
* **Iklan** (``ads``): what the shop spent on ads in the period, by where it was paid: taken out of a release
  (income report ``ads``), paid from the seller wallet (wallet history), or paid otherwise (bank, card: whatever
  else is on the marketplace's Iklan account 6410–6440, given to the shop when it is the marketplace's only shop,
  else shown once for all its shops), with ads as a share of sales, ROAS and the money left after ads.

Reads only. ``late_releases`` is also the ``controls.marketplace_unreleased`` check."""
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from apps.accounting import bank
from apps.accounting.bank import is_matched
from apps.accounting.models import CashTransaction, JournalLine

from . import later_settlements, marketplace_tax
from .models import ChannelOrder, ChannelOrderIncome, CheckLimits, SalesChannel
from .reporting import ADS_ACCOUNTS, ad_spend
from .wallet import wallet_of

ZERO = Decimal(0)
LATE_DAYS = CheckLimits.LATE_DAYS            # defaults; a company's own are in ``limits``
LATE_TRANSFER = CheckLimits.TRANSFER_DAYS
HIGH_FEE = Decimal("0.30")
NOT_SALES = marketplace_tax.NOT_WAITING
MARKETPLACES = ("shopee", "tokopedia", "tiktok_shop", "lazada")


def limits(store):
    """The company's own limits, else an unsaved row with the defaults."""
    return CheckLimits.objects.filter(store=store).first() or CheckLimits(store=store)


def shops(store):
    return list(SalesChannel.objects.filter(store=store, is_active=True, platform__in=MARKETPLACES)
        .select_related("payout_bank_account").order_by("platform", "name"))


def unreleased(channel, *, end=None):
    """Sold orders of the shop with no release yet, oldest first: ``[{"order", "number", "placed", "days",
    "amount", "late"}]``."""
    today = timezone.localdate()
    end = end or today
    late_days = limits(channel.store).late_days
    found = (ChannelOrder.objects.filter(channel=channel, income__isnull=True, order__invoice__isnull=False,
        order__created_at__date__lte=end).exclude(order__status__in=NOT_SALES)
        .exclude(order__invoice__status="void").select_related("order").order_by("order__created_at"))
    rows = []
    for co in found:         # every one: the total and the count are read from this list
        placed = timezone.localdate(co.order.created_at)
        days = max((today - placed).days, 0)      # still waiting today, whatever month is shown
        rows.append({"channel_order": co, "order": co.order, "number": co.external_order_id, "placed": placed,
            "days": days, "amount": co.order.total, "late": days >= late_days})
    return rows


def late_releases(store, today=None):
    """``(count, total)`` of marketplace orders sold ``late_days`` or more days ago and never released."""
    today = today or timezone.localdate()
    found = ChannelOrder.objects.filter(channel__store=store, channel__platform__in=MARKETPLACES,
        income__isnull=True, order__invoice__isnull=False,
        order__created_at__date__lte=today - timedelta(days=limits(store).late_days)).exclude(
        order__status__in=NOT_SALES).exclude(order__invoice__status="void")
    total = found.aggregate(total=Sum("order__total"))["total"] or ZERO
    return found.count(), total


def high_fees(channel, start, end):
    rows = []
    for income in ChannelOrderIncome.objects.filter(channel_order__channel=channel,
            released_on__range=(start, end)).select_related("channel_order__order"):
        paid = income.channel_order.order.total
        fees = income.fees_without_ads
        if paid and fees / paid > HIGH_FEE:
            rows.append({"number": income.channel_order.external_order_id, "order": income.channel_order.order,
                "paid": paid, "fees": fees, "net": income.net_released, "pct": round(fees * 100 / paid, 1),
                "released_on": income.released_on})
    return sorted(rows, key=lambda row: -row["pct"])


def withdrawals(wallet, start, end, today=None):
    """Transfers out of the wallet in the period, each with whether the bank's statement already matched it."""
    today = today or timezone.localdate()
    transfer_days = limits(wallet.store).transfer_days
    rows = []
    for txn in CashTransaction.objects.filter(store=wallet.store, bank_account=wallet, kind=CashTransaction.TRANSFER,
            voided=False, date__range=(start, end)).select_related("to_bank_account__account").order_by("date"):
        line = JournalLine.objects.filter(entry__source_type="cash", entry__source_id=str(txn.pk),
            entry__superseded=False, account=txn.to_bank_account.account).first()
        matched = bool(line and is_matched(pk=line.pk))
        rows.append({"txn": txn, "date": txn.date, "amount": txn.total, "to": txn.to_bank_account,
            "matched": matched, "late": not matched and (today - txn.date).days >= transfer_days})
    return rows


def shop_ads(channel, start, end, wallet=None):
    """``{"income", "wallet"}``: ads of this shop taken out of releases and paid from its wallet."""
    from_income = ChannelOrderIncome.objects.filter(channel_order__channel=channel,
        released_on__range=(start, end)).aggregate(total=Sum("ads"))["total"] or ZERO
    from_income += sum((sign * later.fee("ads") for sign, later in later_settlements.moved(start, end, __pk=channel.pk)), ZERO)
    from_wallet = ZERO
    code = ADS_ACCOUNTS.get(channel.platform)
    if wallet is not None and code:
        ids = [str(pk) for pk in CashTransaction.objects.filter(store=channel.store, bank_account=wallet,
            voided=False, date__range=(start, end)).values_list("pk", flat=True)]
        if ids:
            lines = JournalLine.objects.filter(entry__store=channel.store, entry__source_type="cash",
                entry__source_id__in=ids, account__code=code).aggregate(d=Sum("debit"), c=Sum("credit"))
            from_wallet = (lines["d"] or ZERO) - (lines["c"] or ZERO)
    return {"income": from_income, "wallet": from_wallet}


def _ads_panel(out, other, shared, platform_label):
    row = out["row"]
    sold = row.get("net_sales", ZERO)
    total = out["ads_income"] + out["ads_wallet"] + other
    out["ads"] = {"income": out["ads_income"], "wallet": out["ads_wallet"], "other": other, "total": total,
        "shared": shared, "platform": platform_label,
        "pct": (total * 100 / sold).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if sold and total else None,
        "roas": (sold / total).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if total else None,
        # The release already has the ads it carried taken off; take off what was paid separately too.
        "after": row["net"] - out["ads_wallet"] - other}


def shop(channel, start, end, row=None):
    """The steps and lists of one shop for the period."""
    store = channel.store
    row = row or marketplace_tax._blank(channel)
    wallet = wallet_of(channel)
    pending = unreleased(channel, end=end)
    late = [item for item in pending if item["late"]]
    out = {"channel": channel, "row": row, "wallet": wallet, "unreleased": pending, "late": late,
        "unreleased_total": sum((item["amount"] for item in pending), ZERO),
        "late_total": sum((item["amount"] for item in late), ZERO),
        "high_fees": high_fees(channel, start, end), "withdrawals": [], "wallet_balance": None,
        "withdrawn": ZERO, "matched": ZERO, "other_payouts": 0}
    if wallet is not None:
        out["wallet_balance"] = bank.balances(store, [wallet], end=end)[wallet.id]
        out["withdrawals"] = withdrawals(wallet, start, end)
        out["withdrawn"] = sum((w["amount"] for w in out["withdrawals"]), ZERO)
        out["matched"] = sum((w["amount"] for w in out["withdrawals"] if w["matched"]), ZERO)
        spent = CashTransaction.objects.filter(store=store, bank_account=wallet, voided=False,
            kind=CashTransaction.SPEND, date__range=(start, end)).aggregate(total=Sum("total"))["total"]
        out["spent_from_wallet"] = spent or ZERO
        # Releases of the shop in the period that went somewhere else than the wallet (set up later, or a file
        # imported with another account): their withdrawals must not be booked again.
        from apps.accounting.models import Payout
        out["other_payouts"] = Payout.objects.filter(store=store, provider=channel.platform,
            paid_on__range=(start, end)).filter(~Q(bank_account=wallet) | Q(bank_account__isnull=True)).count()
    steps = [
        {"key": "sold", "title": "Terjual", "value": row.get("net_sales", ZERO), "text": f"{row['invoices']} invoice"},
        {"key": "released", "title": "Dana dilepas", "value": row["net"],
            "text": f"{row['released_count']} pesanan · biaya {_rp(row['fees_total'])} · PPh 22 {_rp(row['pph22'])}"},
        {"key": "unreleased", "title": "Belum cair", "value": out["unreleased_total"],
            "text": f"{len(pending)} pesanan" + (f", {len(late)} lewat {limits(store).late_days} hari" if late else ""),
            "state": "warn" if late else ("info" if pending else "ok")},
        {"key": "wallet", "title": "Saldo penjual", "value": out["wallet_balance"],
            "text": wallet.name if wallet else "Belum ada akun saldo", "state": "ok" if wallet else "todo"},
        {"key": "withdrawn", "title": "Ditarik ke bank", "value": out["withdrawn"],
            "text": f"{len(out['withdrawals'])} penarikan · {_rp(out['matched'])} cocok di mutasi bank",
            "state": "warn" if any(w["late"] for w in out["withdrawals"]) else "ok"},
    ]
    out["steps"] = steps
    spent = shop_ads(channel, start, end, wallet)
    out["ads_income"], out["ads_wallet"] = spent["income"], spent["wallet"]
    return out


def _rp(value):
    return f"Rp{value:,.0f}".replace(",", ".")


def ads_trend(channel, end, months=6):
    """Sales, ads, ads % and ROAS of one shop for the last ``months`` months up to the month of ``end``, oldest
    first, from the same figures as the Iklan panel."""
    from apps.tax.services import month_bounds
    year, month = end.year, end.month
    periods = []
    for _ in range(months):
        periods.append((year, month))
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    out = []
    for year, month in reversed(periods):
        start, last = month_bounds(year, month)
        item = build(channel.store, start, last, channel=channel)["shops"][0]
        ads = item.get("ads") or {}
        out.append({"start": start, "sales": item["row"].get("net_sales", ZERO), "ads": ads.get("total", ZERO),
            "pct": ads.get("pct"), "roas": ads.get("roas"), "after": ads.get("after", item["row"]["net"])})
    peak = max((row["ads"] for row in out), default=ZERO) or Decimal(1)
    for row in out:
        row["bar"] = int(row["ads"] * 100 / peak)
    return out


def guide(store, *, full_books=False):
    """The steps a seller takes once, ticked from their own data: ``[{"key", "title", "text", "done"}]``. With the
    full books the start date comes first: orders placed before it are opening Piutang marketplace, not sales."""
    from apps.accounting import opening
    from apps.accounting.models import CashTransaction as Txn

    from .models import UnmappedSku
    channels = shops(store)
    imported = ChannelOrder.objects.filter(channel__in=channels).exists()
    released = ChannelOrderIncome.objects.filter(channel_order__channel__in=channels).exists()
    wallets = [wallet_of(c) for c in channels]
    has_wallet = any(wallets)
    history = Txn.objects.filter(store=store, reference__startswith="mw-").exists()
    steps = []
    if full_books:
        steps.append({"key": "start", "title": "Tentukan tanggal mulai", "done": opening.existing(store) is not None,
            "text": "Saldo awal pembukuan. Pesanan sebelum tanggal itu masuk sebagai piutang marketplace awal, "
                    "bukan penjualan baru."})
    return steps + [
        {"key": "orders", "title": "Impor pesanan", "done": imported,
            "text": "File pesanan dari Seller Center: pesanan selesai menjadi penjualan."},
        {"key": "sku", "title": "Cocokkan SKU", "done": imported and not UnmappedSku.objects.filter(
            channel__in=channels, resolved=False).exists(),
            "text": "SKU di marketplace yang belum dikenal katalog: cocokkan sekali, dipakai untuk impor berikutnya."},
        {"key": "income", "title": "Impor penghasilan", "done": released,
            "text": "Laporan penghasilan: berapa yang cair per pesanan dan potongannya."},
        {"key": "wallet", "title": "Buat akun saldo penjual", "done": has_wallet,
            "text": "Satu klik per toko: dana cair dicatat ke saldo, bukan langsung ke bank."},
        {"key": "history", "title": "Impor riwayat saldo", "done": history,
            "text": "Penarikan ke bank, iklan, dan denda yang dipotong dari saldo ikut tercatat."},
    ]


def record_ads(channel, *, on, amount, paid_from, note="", actor=None):
    """Ads of the shop paid outside the marketplace's own deductions (bank transfer, card, QRIS, or the wallet):
    a Kirim uang from ``paid_from`` to the marketplace's Iklan account, with the shop's name, so the Iklan panel
    and Laporan semua channel count it."""
    from apps.accounting.models import CashTransaction as Txn
    if amount is None or amount <= 0:
        raise bank.BankError("Isi jumlah iklan.")
    if paid_from is None or paid_from.store_id != channel.store_id:
        raise bank.BankError("Pilih dibayar dari rekening mana.")
    code = ADS_ACCOUNTS.get(channel.platform, "6400")
    text = (note or f"Iklan {channel.get_platform_display()}")[:200]
    return bank.record_cash_transaction(channel.store, kind=Txn.SPEND, bank_account=paid_from, date=on,
        lines=[(code, text, amount)], contact=channel.get_platform_display(),
        description=f"{text} · {channel.name}"[:300], actor=actor)


def todo_items(store, today=None, *, full_books=True):
    """Beranda's "Perlu tindakan" rows for marketplace money (both packages): sales not released after
    ``LATE_DAYS``, and (with the books) withdrawals the bank statement has not shown after ``LATE_TRANSFER`` days."""
    from django.urls import reverse
    today = today or timezone.localdate()
    url = reverse("merchant-marketplace-recon")
    items = []
    count, total = late_releases(store, today)
    if count:
        items.append({"count": count, "label": f"pesanan marketplace belum cair lewat {limits(store).late_days} hari "
            f"({_rp(total)})", "url": url, "action": "Periksa", "icon": "alert", "tone": "warn"})
    from .margin_guard import LABELS, losing_sales
    losing = losing_sales(store, today)
    if losing:
        where = ", ".join(sorted({LABELS[row["platform"]] for row in losing}))
        items.append({"count": len(losing), "label": f"produk terjual rugi di {where} 90 hari terakhir "
            f"(rugi {_rp(sum(row['loss'] for row in losing))})",
            "url": reverse("merchant-margin-calculator") + f"?mp={losing[0]['platform']}&status=loss",
            "action": "Atur harga", "icon": "alert", "tone": "bad"})
    from .flash_sales import todo_items as campaign_items
    items += campaign_items(store)
    if full_books:
        late = 0
        for channel in shops(store):
            account = wallet_of(channel)
            if account is not None:
                late += sum(1 for w in withdrawals(account, today - timedelta(days=60), today, today) if w["late"])
        if late:
            items.append({"count": late, "label": "penarikan saldo marketplace belum ada di mutasi bank",
                "url": url, "action": "Cocokkan", "icon": "cash", "tone": "warn"})
    return items


def build(store, start, end, channel=None):
    pack = marketplace_tax.build(store, start, end)
    rows = {row["channel"].pk: row for row in pack["shops"]}
    every = shops(store)
    # A shop switched off since still sold in this period: leaving it out would leave its money out of the total.
    known = {c.pk for c in every}
    every += [row["channel"] for row in pack["shops"] if row["channel"].pk not in known
        and row["channel"].platform in MARKETPLACES]
    chosen = [channel] if channel is not None else every
    result = [shop(c, start, end, rows.get(c.pk)) for c in chosen]
    # Ads on the marketplace's Iklan account not explained by any of its shops' releases or wallets (paid from the
    # bank or a card): the shop's own when it is the only shop of that marketplace, else shared.
    on_ledger, _general = ad_spend(store, start, end)
    for platform in {c.platform for c in chosen}:
        siblings = [c for c in every if c.platform == platform]
        explained = ZERO
        for sibling in siblings:
            spent = shop_ads(sibling, start, end, wallet_of(sibling))
            explained += spent["income"] + spent["wallet"]
        other = max(ZERO, on_ledger.get(platform, ZERO) - explained)
        label = next((s["channel"].get_platform_display() for s in result if s["channel"].platform == platform), "")
        for item in result:
            if item["channel"].platform == platform:
                sole = len(siblings) == 1
                _ads_panel(item, other if sole else ZERO, ZERO if sole else other, label)
    return {"shops": result, "start": start, "end": end}
