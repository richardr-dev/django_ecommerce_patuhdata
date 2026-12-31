"""Rekonsiliasi penjualan (2026-12-19, user: "how do I reconcile all these financial data from the marketplace and
also the pure sales from mitra and also the manual sales. The mitra have special price"): one month, every sale in
three groups, each followed to where its money is.

- **Marketplace** (Shopee, Tokopedia, TikTok Shop, Lazada; no mitra): sold, returned, what the marketplace kept
  (income report fees or the sheet's ``MarketplaceSaleCost``), released, and orders still waiting for their income
  report. Money at the marketplace is Piutang marketplace 1300, not the customer's debt.
- **Mitra** (``Order.consignment_partner``): sold at the mitra's price, worth at the catalog price, so the special
  price given away is visible; lines sold above the mitra price or for a product without one are named; received
  and still owed, and the mitra's whole open account (Laporan tagihan mitra).
- **Langsung** (manual invoices, kasir, toko online, WhatsApp, the company's own channels): sold, returned,
  received, still owed, overdue.

Invoices by their issue date, void and opening invoices out, the same rule as Rekap invoice per channel. The books
section runs the ledger checks that tie these to Piutang usaha 1250 and Piutang marketplace 1300 (today's books).
Reads only."""
from decimal import Decimal

from django.db.models import Sum

from apps.orders.models import Order
from apps.tax.models import CreditNote, Invoice

ZERO = Decimal(0)
MARKETPLACES = ("shopee", "tokopedia", "tiktok_shop", "lazada")
LIVE = [Invoice.STATUS_ISSUED, Invoice.STATUS_PARTIAL, Invoice.STATUS_OVERDUE, Invoice.STATUS_PAID]
OPEN = [Invoice.STATUS_ISSUED, Invoice.STATUS_PARTIAL, Invoice.STATUS_OVERDUE]
GROUPS = [("marketplace", "Marketplace"), ("mitra", "Mitra"), ("langsung", "Penjualan langsung")]
BOOK_CHECKS = ("invoice_vs_journal", "unposted_documents", "receivable", "invoice_open_balance",
    "held_by_providers", "marketplace_income", "marketplace_unreleased", "marketplace_double")


def source_of(invoice):
    """``(group, key, label)`` of one invoice."""
    order = invoice.order
    partner = order.consignment_partner if order is not None else None
    if partner is not None:
        return "mitra", f"mitra:{partner.pk}", partner.name
    channel = order.channel if order is not None else "manual"
    label = dict(Order.CHANNELS).get(channel, channel)
    return ("marketplace" if channel in MARKETPLACES else "langsung"), channel, label


def _row(group, key, label):
    return {"group": group, "key": key, "label": label, "count": 0, "sold": ZERO, "returned": ZERO, "net": ZERO,
        "kept": ZERO, "released": ZERO, "awaiting_count": 0, "awaiting_value": ZERO, "received": ZERO,
        "outstanding": ZERO, "overdue": ZERO, "overdue_count": 0, "retail": ZERO, "given": ZERO,
        "above_price": [], "no_price": [], "account_open": None, "partner": None, "channel": "", "from_files": 0}


def build(store, start, end, *, today, full_books=True):
    invoices = list(Invoice.objects.filter(store=store, issued_on__range=(start, end), status__in=LIVE)
        .exclude(order__order_type="opening").select_related("order", "order__consignment_partner")
        .prefetch_related("payments", "credit_notes"))
    rows, by_invoice = {}, {}
    for invoice in invoices:
        group, key, label = source_of(invoice)
        row = rows.get(key) or rows.setdefault(key, _row(group, key, label))
        if group == "mitra":
            row["partner"] = invoice.order.consignment_partner
        else:
            row["channel"] = key
        by_invoice[invoice.pk] = row
        row["count"] += 1
        row["sold"] += invoice.total
        due = invoice.amount_due if invoice.status in OPEN else ZERO
        if due > 0:
            row["outstanding"] += due
            if invoice.due_date and invoice.due_date < today:
                row["overdue"] += due
                row["overdue_count"] += 1
    ids = list(by_invoice)
    for invoice_id, total in CreditNote.objects.filter(invoice_id__in=ids).exclude(
            status=CreditNote.STATUS_VOID).values_list("invoice_id").annotate(total=Sum("total")):
        by_invoice[invoice_id]["returned"] += total or ZERO
    _marketplace(ids, by_invoice)
    _mitra_prices(ids, by_invoice)
    for row in rows.values():
        row["net"] = row["sold"] - row["returned"]
        # Settled = no longer owed (payments, the marketplace's own payment, credit notes) less what came back.
        row["received"] = row["net"] - row["outstanding"]
        if row["group"] == "marketplace":
            # An invoice still open is owed on the invoice, not held by the marketplace.
            row["at_marketplace"] = max(row["net"] - row["kept"] - row["released"] - row["outstanding"], ZERO)
    _accounts(store, rows)
    groups = []
    for key, label in GROUPS:
        mine = sorted((r for r in rows.values() if r["group"] == key), key=lambda r: -r["net"])
        if not mine:
            continue
        total = {name: sum((r[name] for r in mine), ZERO) for name in ("count", "sold", "returned", "net", "kept",
            "released", "received", "outstanding", "overdue", "retail", "given", "awaiting_value")}
        total["at_marketplace"] = sum((r.get("at_marketplace", ZERO) for r in mine), ZERO)
        groups.append({"key": key, "label": label, "rows": mine, "total": total})
    totals = {name: sum((g["total"][name] for g in groups), ZERO)
        for name in ("count", "sold", "returned", "net", "outstanding", "overdue")}
    issues = _issues(groups)
    return {"groups": groups, "totals": totals, "issues": issues, "start": start, "end": end,
        "sheet_owed": _sheet_owed(store), "books": _books(store, today) if full_books else []}


def _marketplace(ids, by_invoice):
    """Fees and releases from the income report (order files and the API), and the sheet's own marketplace cut."""
    from django.db.models import F

    from apps.tax.models import MarketplaceSaleCost

    from .models import ChannelOrder, ChannelOrderIncome
    fees = sum((F(name) for name in ChannelOrderIncome.FEE_FIELDS[1:]), F("commission"))
    for invoice_id, fee, released in ChannelOrderIncome.objects.filter(
            channel_order__order__invoice__in=ids).values_list("channel_order__order__invoice").annotate(
            fee=Sum(fees), released=Sum("net_released")):
        row = by_invoice[invoice_id]
        row["kept"] += fee or ZERO
        row["released"] += released or ZERO
    for invoice_id in ChannelOrder.objects.filter(order__invoice__in=ids).values_list("order__invoice", flat=True):
        by_invoice[invoice_id]["from_files"] += 1
    for invoice_id, value in ChannelOrder.objects.filter(order__invoice__in=ids, income__isnull=True).values_list(
            "order__invoice", "order__total"):
        row = by_invoice[invoice_id]
        row["awaiting_count"] += 1
        row["awaiting_value"] += value or ZERO
    for cost in MarketplaceSaleCost.objects.filter(invoice_id__in=ids):
        by_invoice[cost.invoice_id]["kept"] += cost.total


def _mitra_prices(ids, by_invoice):
    """Each mitra line against the mitra's price and the selling price (per base unit): those kept with the sale, or
    today's for a sale from before prices were kept."""
    from apps.settlements.pricing import on_the_day
    from apps.tax.mitra_lines import kept_prices
    from apps.tax.models import InvoiceItem
    known, items = {}, list(InvoiceItem.objects.filter(product__isnull=False, invoice_id__in=[
        pk for pk in ids if by_invoice[pk]["group"] == "mitra"]).select_related("product", "variant", "invoice"))
    kept = kept_prices(items)
    for item in items:
        row = by_invoice[item.invoice_id]
        factor = Decimal(item.unit_factor or 1)
        units = item.quantity * factor
        key, sale = (row["partner"].pk, item.product_id, item.variant_id), kept.get(item.pk)
        if sale is None and key not in known:
            known[key] = on_the_day(row["partner"], item.product, item.variant)
        retail = sale.list_price if sale else known[key]["list_price"]
        row["retail"] += units * Decimal(retail or 0)
        row["at_mitra"] = row.get("at_mitra", ZERO) + item.line_total
        special = sale.agreed_price if sale else known[key]["agreed_price"]
        per_unit = item.unit_price / factor
        name = str(item.variant) if item.variant else item.product.name
        if special is None:
            row["no_price"].append(name)
        elif per_unit > Decimal(special) + Decimal("0.5"):
            row["above_price"].append((name, per_unit, Decimal(special), units))
    for row in by_invoice.values():
        if row["group"] == "mitra":
            # The special price given away: goods lines at the catalog price less what they were sold for.
            row["given"] = max(row["retail"] - row.get("at_mitra", ZERO), ZERO)
            row["no_price"] = sorted(set(row["no_price"]))


def _accounts(store, rows):
    from apps.settlements import partner_account
    for row in rows.values():
        if row["group"] == "mitra":
            row["account_open"] = partner_account.summary(store, row["partner"])["open"]


def _sheet_owed(store):
    from apps.tax.marketplace_costs import owed_by_marketplace
    return [r for r in owed_by_marketplace(store) if r["owed"]]


def _books(store, today):
    from apps.accounting import controls
    ledger = controls._balances(store)
    checks = []
    for check in controls.CHECKS:
        if check.__name__ not in BOOK_CHECKS:
            continue
        try:
            found = check(store, today, ledger)
        except Exception:  # noqa: BLE001 - one broken check must not break the page
            controls.logger.exception("books check %s failed", check.__name__)
            continue
        checks.extend(found if isinstance(found, list) else [found])
    return checks


def _issues(groups):
    """What to fix, worst first: ``[(tone, text, group key, row key)]``."""
    out = []
    for group in groups:
        for row in group["rows"]:
            if row["above_price"]:
                out.append(("bad", f"{row['label']}: {len(row['above_price'])} baris dijual di atas harga mitra",
                    group["key"], row["key"]))
            if row["no_price"]:
                out.append(("warn", (f"{row['label']}: {len(row['no_price'])} barang belum punya harga mitra "
                    "(terjual dengan harga jual)"), group["key"], row["key"]))
            if row["overdue"]:
                out.append(("warn", f"{row['label']}: {row['overdue_count']} invoice lewat jatuh tempo",
                    group["key"], row["key"]))
            if row["awaiting_count"]:
                out.append(("info", (f"{row['label']}: {row['awaiting_count']} pesanan belum ada laporan penghasilan "
                    "(biaya dan pencairan belum masuk)"), group["key"], row["key"]))
    order = {"bad": 0, "warn": 1, "info": 2}
    return sorted(out, key=lambda issue: order[issue[0]])


def card(store, today):
    """This month for the sales and finance dashboards: each group's net and where its money waits, and how many
    things to check. Without the books checks, so it stays light."""
    month = today.replace(day=1)
    data = build(store, month, today, today=today, full_books=False)
    if not data["groups"]:
        return None
    return {"month": month, "groups": data["groups"], "net": data["totals"]["net"],
        "issues": len(data["issues"]), "bad": sum(1 for issue in data["issues"] if issue[0] == "bad")}
