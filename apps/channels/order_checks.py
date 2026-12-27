"""Hasil pemeriksaan: what the marketplaces paid in one month on one page, and what to do about each order that does
not add up.

Built on Rekonsiliasi per pesanan (``order_recon.build``), never a second calculation. A finding ("perlu dicek") is one
order with one ``KINDS`` reason; what a person did about it is an ``OrderCheck`` (claimed, money back, explained,
ignored) that keeps the amount found at that moment. Rupiah found and rupiah recovered are counted apart. Nothing here
books anything: money that comes back is booked by the income report or balance history it arrives in.

Two kinds come from other documents of the order (``_beside``): a charge typed in Selisih & klaim with the order's number
(where a second settlement nobody can explain ends up, such as a return taken back twice), and a return credited to the
buyer whose goods never came back to the shelf. Withdrawals to the bank belong to a shop, not an order, so they are a list
of their own (``_transfers``). The limits are the company's (``recon.limits``).

The money adds up on the page: sold − returned − not released yet − deductions − released = ``rest``, which is shown.
"""
from collections import defaultdict
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from apps.shops.currency import angka
from apps.shops.dates import local_day

from . import order_recon, recon, settlement_lines
from .models import ChannelOrder, CheckLimits, ImportedFile, ImportedRow, OrderCheck

ZERO = Decimal(0)
SHORT, LATE, CANCELLED, UNKNOWN, EXTRA, NO_GOODS = "kurang", "telat", "batal", "unknown", "tambahan", "barang"
KINDS = {SHORT: "Potongan lebih besar dari tarif", LATE: "Belum cair, lewat waktu",
    CANCELLED: "Dana cair untuk pesanan batal", UNKNOWN: "Potongan belum dikenal",
    EXTRA: "Potongan tambahan setelah cair", NO_GOODS: "Retur, barang belum kembali"}
STATUSES = dict(OrderCheck.STATUSES)
DONE = (OrderCheck.EXPLAINED, OrderCheck.IGNORED)       # no longer a difference
NEEDS_NOTE = DONE
TOP = 10
CHUNK = 2000


class CheckError(ValueError):
    """A decision that cannot be saved, in words for the person."""


@dataclass
class Finding:
    row: order_recon.Row
    channel: object
    kind: str
    amount: Decimal                  # found: today's, or the amount kept when somebody acted on it
    expected: Decimal | None
    actual: Decimal | None
    reason: str
    detected: bool = True            # False: acted on earlier, and the figures add up by now
    saved: OrderCheck | None = None

    @property
    def status(self):
        return self.saved.status if self.saved else OrderCheck.OPEN

    @property
    def status_label(self):
        return STATUSES[self.status]

    @property
    def label(self):
        return KINDS[self.kind]

    @property
    def recovered(self):
        return self.saved.recovered if self.saved else ZERO

    @property
    def note(self):
        return self.saved.note if self.saved else ""

    @property
    def can_recover(self):
        """Money for a cancelled order is not ours to get back: the marketplace may still take it."""
        return self.kind != CANCELLED


def _unknown(row):
    return sum((line.amount for line in row.lines if line.kind == settlement_lines.UNKNOWN), ZERO)


def _reason(row, kind, rates):
    if kind == SHORT:
        table = {"own": "tarif Anda", "partner": "tarif acuan"}.get(rates.source, "tarif")
        return (f"Potongan menurut {table} di Kalkulator harga {angka(row.expected_cut + row.expected_pph)}, "
            f"yang dipotong {angka(row.paid - row.returns - row.released)}")
    if kind == LATE:
        return f"{row.days} hari sejak terjual, belum ada di laporan penghasilan"
    if kind == CANCELLED:
        return "Pesanan batal atau diretur penuh, tetapi dananya cair; bisa ditarik kembali"
    names = [line.name for line in row.lines if line.kind == settlement_lines.UNKNOWN]
    return "Nama di laporan: " + ", ".join(names) if names else "Nama potongan belum dikenal"


def _detected(row):
    """``{kind: (amount, expected, actual)}`` the figures show today."""
    found = {}
    if row.status == SHORT:
        found[SHORT] = (-row.gap, row.expected, row.released)
    elif row.status == LATE:
        found[LATE] = (row.paid - row.returns, row.paid - row.returns, ZERO)
    elif row.status == CANCELLED:
        found[CANCELLED] = (row.released, ZERO, row.released)
    unknown = _unknown(row)
    if unknown:
        found[UNKNOWN] = (unknown, None, unknown)
    return found


def _beside(channel, rows):
    """``{channel order id: {kind: (amount, expected, actual, reason)}}`` from the order's other documents."""
    from apps.accounting.models import MarketplaceAdjustment
    from apps.orders.models import InventoryMovement, ReturnRequest
    from apps.tax.models import CreditNote
    found = defaultdict(dict)
    by_number = {row.number: row for row in rows}
    charged = defaultdict(lambda: ZERO)
    for number, amount in MarketplaceAdjustment.objects.filter(store=channel.store, provider=channel.platform,
            kind=MarketplaceAdjustment.CHARGE, voided=False).exclude(reference="").values_list("reference", "amount"):
        charged[number.strip()] += amount
    for number, amount in charged.items():
        row = by_number.get(number)
        if row is None:
            continue
        reason = f"Dicatat di Selisih & klaim: {angka(amount)}"
        if row.returns and row.released is not None and row.pending >= 0:
            reason = (f"Retur {angka(row.returns)} sudah dipotong, lalu ada potongan lagi {angka(amount)}: cek apakah "
                "returnya dipotong dua kali")
        found[row.channel_order.pk][EXTRA] = (amount, ZERO, amount, reason)
    returned = {row.order.pk: row for row in rows if row.returns and not row.cancelled}
    ids = list(returned)
    for at in range(0, len(ids), CHUNK):
        some = ids[at:at + CHUNK]
        # A sale that never took stock (sold before the books, untracked goods) has no goods to get back.
        took = set(InventoryMovement.objects.filter(order_item__order_id__in=some, kind__in=["commit", "deficit"]
            ).values_list("order_item__order_id", flat=True))
        for note in CreditNote.objects.filter(invoice__order_id__in=some, reason="return",
                excess_action=CreditNote.EXCESS_PLATFORM).exclude(status=CreditNote.STATUS_VOID).exclude(
                pk__in=ReturnRequest.objects.filter(order_id__in=some, credit_note__isnull=False).values("credit_note_id")
                ).select_related("invoice").prefetch_related("items"):
            items = [item for item in note.items.all() if item.product_id]
            missing = sum((item.line_total for item in items if not item.restock), ZERO)
            if not missing or not note.subtotal or note.invoice.order_id not in took:
                continue
            amount = (note.total * missing / note.subtotal).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            pk = returned[note.invoice.order_id].channel_order.pk
            before = found[pk].get(NO_GOODS, (ZERO,))[0]
            found[pk][NO_GOODS] = (before + amount, None, None, ("Uang pembeli sudah dikembalikan, tetapi barangnya tidak "
                "tercatat masuk stok. Bila sudah diterima dalam keadaan rusak, pilih Sudah jelas"))
    return found


def findings(channel, rows, rates):
    """Every finding of these orders, the biggest amount first."""
    saved = defaultdict(dict)
    for check in OrderCheck.objects.filter(channel_order__channel=channel,
            channel_order_id__in=[r.channel_order.pk for r in rows]).select_related("updated_by"):
        saved[check.channel_order_id][check.kind] = check
    beside, result = _beside(channel, rows), []
    for row in rows:
        others = beside.get(row.channel_order.pk, {})
        detected, acted = _detected(row) | {kind: item[:3] for kind, item in others.items()}, saved.get(row.channel_order.pk, {})
        for kind in KINDS:
            check = acted.get(kind)
            if check is not None and check.status == OrderCheck.OPEN:
                check = None if kind not in detected else check
            if kind not in detected and check is None:
                continue
            amount, expected, actual = detected.get(kind, (ZERO, row.expected, row.released))
            if check is not None and check.status != OrderCheck.OPEN:
                amount = check.found
            result.append(Finding(row, channel, kind, amount, expected, actual,
                (others[kind][3] if kind in others else _reason(row, kind, rates)) if kind in detected else "Angkanya sekarang sudah cocok", kind in detected, check))
    result.sort(key=lambda f: (-abs(f.amount), f.row.placed, f.row.number))
    return result


def save(channel, channel_order_id, kind, status, *, recovered=None, note="", actor=None, today=None):
    """Keep what a person did about one finding. The finding must exist today or have been acted on before."""
    if kind not in KINDS or status not in STATUSES:
        raise CheckError("Pilih tindak lanjutnya dulu.")
    channel_order = ChannelOrder.objects.select_related("order").filter(channel=channel, pk=channel_order_id).first()
    if channel_order is None:
        raise CheckError("Pesanan ini tidak ditemukan di toko ini.")
    note = " ".join((note or "").split())
    if len(note) > 300:
        raise CheckError("Catatan paling panjang 300 huruf.")
    if status in NEEDS_NOTE and len(note) < 5:
        raise CheckError("Tulis alasannya di catatan (minimal 5 huruf), supaya nanti masih bisa dibaca orang lain.")
    from django.db import transaction
    from django.utils import timezone
    day = timezone.localdate(channel_order.order.created_at)
    data = order_recon.build(channel, day, day, today=today)
    with transaction.atomic():
        ChannelOrder.objects.select_for_update().get(pk=channel_order.pk)
        finding = next((f for f in findings(channel, [r for r in data["rows"] if r.channel_order.pk == channel_order.pk],
            data["rates"]) if f.kind == kind), None)
        if finding is None:
            raise CheckError("Pesanan ini sudah cocok, tidak ada yang perlu ditindaklanjuti. Muat ulang halamannya.")
        amount = ZERO
        if status == OrderCheck.RECOVERED:
            if not finding.can_recover:
                raise CheckError("Dana untuk pesanan batal bukan uang yang ditagih kembali. Pilih Sudah jelas atau Diabaikan.")
            if recovered is None or recovered <= 0:
                raise CheckError("Isi jumlah uang yang sudah kembali.")
            if recovered > finding.amount:
                raise CheckError("Uang yang kembali tidak bisa lebih besar dari selisih yang ditemukan.")
            amount = recovered
        check, _made = OrderCheck.objects.update_or_create(channel_order=channel_order, kind=kind, defaults={
            "status": status, "found": finding.amount, "recovered": amount, "note": note, "updated_by": actor})
    return check


def _files(channels, numbers):
    """The kept files these orders were read from, and how many orders have none of each kind."""
    seen, files = defaultdict(set), {}
    for channel in channels:
        wanted = numbers[channel.pk]
        for at in range(0, len(wanted), CHUNK):
            for file_id, kind, reference in ImportedRow.objects.filter(file__channel=channel,
                    reference__in=wanted[at:at + CHUNK]).values_list("file_id", "file__kind", "reference").distinct():
                files.setdefault(file_id, set()).add(reference)
                seen[kind].add((channel.pk, reference))
    kept = list(ImportedFile.objects.filter(pk__in=files).select_related("channel").order_by("kind", "first_date", "pk"))
    for item in kept:
        item.used_orders = len(files[item.pk])
    return kept, {kind: len(found) for kind, found in seen.items()}


def _transfers(channels, start, end, today, unchecked):
    """Withdrawals from the shops' balances in the period: did each one arrive on a bank statement? None when the
    company's package has no bank reconciliation."""
    from apps.billing.modules import full_books

    from .wallet import wallet_of
    if not channels or not full_books(channels[0].store):
        unchecked.append("Masuknya uang ke rekening bank: pencocokan mutasi bank ada di paket Akuntansi lengkap.")
        return None
    rows, seen = [], set()
    for channel in channels:
        wallet = wallet_of(channel)
        if wallet is None:
            unchecked.append(f"{channel.name}: penarikan ke bank, karena akun saldo penjualnya belum dibuat.")
        elif wallet.pk not in seen:           # two shops may share one balance account
            seen.add(wallet.pk)
            rows += [{**item, "channel": channel} for item in recon.withdrawals(wallet, start, end, today)]
    open_rows = [item for item in rows if not item["matched"]]
    if len(open_rows) > sum(item["late"] for item in open_rows):
        unchecked.append(f"{sum(not item['late'] for item in open_rows)} penarikan belum ada di mutasi bank dan masih "
            "dalam waktu tunggu biasa.")
    return {"rows": rows, "total": sum((item["amount"] for item in rows), ZERO),
        "matched": sum((item["amount"] for item in rows if item["matched"]), ZERO),
        "late": [item for item in rows if item["late"]],
        "late_total": sum((item["amount"] for item in rows if item["late"]), ZERO)}


def save_limits(store, *, late_days, min_gap, gap_pct, transfer_days):
    """Keep the company's limits; returns ``(limits, "old → new" text)``."""
    for value, low, high, name in ((late_days, 1, 90, "Hari menunggu dana cair"), (min_gap, 0, 1000000, "Selisih terkecil"),
            (gap_pct, 0, 50, "Persen selisih"), (transfer_days, 1, 30, "Hari menunggu masuk bank")):
        if value is None or not low <= value <= high:
            raise CheckError(f"{name} harus antara {angka(low)} dan {angka(high)}.")
    for value in (late_days, transfer_days):
        if value != int(value):
            raise CheckError("Jumlah hari harus bilangan bulat.")
    before = limits_text(recon.limits(store))
    saved, _made = CheckLimits.objects.update_or_create(store=store, defaults={"late_days": int(late_days), "min_gap": min_gap,
        "gap_pct": gap_pct, "transfer_days": int(transfer_days)})
    return saved, f"{before} → {limits_text(saved)}"


def limits_text(limit):
    return (f"belum cair {limit.late_days} hari, selisih {angka(limit.min_gap)} atau {limit.pct_text}%, "
        f"masuk bank {limit.transfer_days} hari")


def build(channels, start, end, *, basis="jual", today=None):
    """The one page for these shops and period: ``money``, ``deductions``, ``findings``, ``top``, ``by_kind``,
    ``files``, ``unchecked`` (sentences) and ``shops``."""
    found, shops, unchecked = [], [], []
    money = dict.fromkeys(("sold", "returns", "unreleased", "deducted", "net", "rest", "on_cancelled", "settled"), ZERO)
    count = dict.fromkeys(("orders", "released", "waiting", "no_rate", "no_lines", "not_itemised", "cancelled"), 0)
    deductions, numbers, not_itemised = {}, {}, ZERO
    for channel in channels:
        data = order_recon.build(channel, start, end, basis=basis, today=today)
        basis, rates, rows = data["basis"], data["rates"], data["rows"]
        numbers[channel.pk] = [r.number for r in rows]
        shops.append({"channel": channel, "orders": len(rows), "rates": rates})
        found += findings(channel, rows, rates)
        no_rate = 0
        for row in rows:
            count["orders"] += 1
            if row.cancelled:
                count["cancelled"] += 1
                money["on_cancelled"] += (row.released or ZERO) - row.ads
                continue
            money["sold"] += row.paid
            money["returns"] += row.returns
            if row.released is None:
                money["unreleased"] += row.paid - row.returns
                count["waiting"] += row.status != LATE
                continue
            count["released"] += 1
            no_rate += not row.checkable
            money["settled"] += row.paid - row.returns
            money["net"] += row.released - row.ads
            count["no_lines"] += row.channel_order.income.lines is None
            lines = [(line.kind, line.name if line.kind == settlement_lines.UNKNOWN else
                settlement_lines.KINDS.get(line.kind, line.kind), line.amount) for line in row.lines]
            if row.remainder:
                lines.append(("", settlement_lines.NOT_ITEMISED, row.remainder))
                count["not_itemised"] += 1
                not_itemised += row.remainder
            for kind, name, amount in lines:
                item = deductions.setdefault((kind, name), {"kind": kind, "name": name, "total": ZERO, "orders": 0})
                item["total"] += amount
                item["orders"] += 1
                money["deducted"] += amount
        if no_rate:
            unchecked.append(f"{channel.name}: besar potongan {no_rate} pesanan, karena tarif "
                f"{channel.get_platform_display()} belum diisi di Kalkulator harga.")
        if not rows:
            unchecked.append(f"{channel.name}: belum ada pesanan di periode ini.")
    money["rest"] = money["sold"] - money["returns"] - money["unreleased"] - money["deducted"] - money["net"]
    if count["cancelled"]:
        unchecked.append(f"{count['cancelled']} pesanan batal atau diretur penuh tidak ikut dihitung dalam penjualan dan potongan.")
    if count["waiting"]:
        unchecked.append(f"{count['waiting']} pesanan belum cair dan masih dalam waktu tunggu biasa.")
    if count["no_lines"]:
        unchecked.append(f"{count['no_lines']} pesanan diimpor sebelum nama potongan disimpan; hanya jenis biayanya yang terlihat.")
    if count["not_itemised"]:
        unchecked.append(f"{count['not_itemised']} pesanan punya potongan yang tidak dirinci di laporannya.")
    if any(shop["rates"].source != "default" for shop in shops):
        unchecked.append("Tarif pembanding adalah tarif di Kalkulator harga hari ini, bukan tarif resmi pada tanggal pesanan.")
    files, by_file = _files(channels, numbers)
    for kind, text, total in ((ImportedFile.ORDERS, "file pesanan", count["orders"]),
            (ImportedFile.INCOME, "file penghasilan", count["released"])):
        missing = total - by_file.get(kind, 0)
        if missing > 0:
            unchecked.append(f"{missing} pesanan tidak punya {text} yang tersimpan (diimpor lebih dulu, dari API, atau "
                "isinya dari sumber lain).")
    transfers = _transfers(channels, start, end, today, unchecked)
    pph22 = sum((d["total"] for d in deductions.values() if d["kind"] == "pph22"), ZERO)
    if pph22:
        unchecked.append(f"PPh 22 {angka(pph22)} dicatat menurut laporan; dasar pengenaan dan bukti pungutnya belum dicocokkan.")
    found.sort(key=lambda f: (-abs(f.amount), f.row.placed, f.row.number))
    live = [f for f in found if f.status not in DONE]
    by_kind = {kind: {"label": label, "count": sum(1 for f in live if f.kind == kind),
        "total": sum((f.amount for f in live if f.kind == kind), ZERO)} for kind, label in KINDS.items()}
    return {"start": start, "end": end, "basis": basis, "shops": shops, "money": money, "count": count,
        "deductions": sorted(deductions.values(), key=lambda d: (-abs(d["total"]), d["name"])),
        "deducted_pct": money["deducted"] * 100 / money["settled"] if money["settled"] > 0 else None,
        "findings": found, "top": [f for f in live if f.status != OrderCheck.RECOVERED][:TOP], "by_kind": by_kind,
        "difference": by_kind[SHORT]["total"], "recovered": sum((f.recovered for f in found), ZERO),
        "by_status": {key: sum(1 for f in found if f.status == key) for key in STATUSES},
        "files": files, "transfers": transfers, "unchecked": unchecked, "not_itemised": not_itemised}


def search(found, *, status="", kind="", q=""):
    q = (q or "").strip().lower()
    return [f for f in found if (not status or f.status == status) and (not kind or f.kind == kind)
        and (not q or q in f.row.number.lower() or q in f.note.lower())]


def money_rows(data):
    """``(label, amount)`` of the page's sum, top to bottom; shared by screen, PDF and Excel."""
    m = data["money"]
    rows = [("Penjualan (dibayar pembeli)", m["sold"]), ("Retur", -m["returns"]), ("Belum cair", -m["unreleased"]),
        ("Potongan marketplace", -m["deducted"])]
    if m["rest"]:
        rows.append(("Belum dipotong atau belum dilepas (beda waktu)", -m["rest"]))
    return rows


def workbook(store, data):
    from openpyxl import Workbook

    from apps.accounting.exports import Sheet
    wb = Workbook()
    span = f"{data['start']:%d/%m/%Y} s.d. {data['end']:%d/%m/%Y}"
    s = Sheet(wb, "Hasil pemeriksaan", store, span, first=True)
    s.add("Toko", ", ".join(shop["channel"].name for shop in data["shops"]))
    s.add("Dasar periode", dict(order_recon.BASES)[data["basis"]])
    s.blank()
    s.header("Uang", "Jumlah")
    for label, amount in money_rows(data):
        s.add(label, amount)
    s.add("Dana cair bersih", data["money"]["net"], total=True)
    if data["money"]["on_cancelled"]:
        s.add("Di luar itu: dana cair untuk pesanan batal", data["money"]["on_cancelled"])
    s.blank()
    s.header("Potongan menurut laporan", "Jumlah", "Pesanan")
    for item in data["deductions"]:
        s.add(_text(item["name"]), item["total"], item["orders"])
    s.add("Total potongan", data["money"]["deducted"], total=True)
    s.blank()
    s.header("Perlu dicek", "Jumlah", "Pesanan")
    for item in data["by_kind"].values():
        s.add(item["label"], item["total"], item["count"])
    s.add("Uang yang sudah kembali", data["recovered"], bold=True)
    s.blank()
    if data["transfers"]:
        s.header("Penarikan ke bank", "Jumlah", "Penarikan")
        rows = data["transfers"]["rows"]
        s.add("Ditarik dari saldo penjual", data["transfers"]["total"], len(rows))
        s.add("Sudah ada di mutasi bank", data["transfers"]["matched"], sum(1 for item in rows if item["matched"]))
        s.add("Belum ada, lewat waktu", data["transfers"]["late_total"], len(data["transfers"]["late"]))
        s.blank()
    s.section("Yang tidak bisa dicek")
    for text in data["unchecked"]:
        s.line(text)
    s.finish()
    s = Sheet(wb, "Daftar perlu dicek", store, span)
    s.header("No. pesanan", "Toko", "Tanggal pesanan", "Alasan", "Seharusnya", "Kenyataan", "Selisih", "Tindak lanjut",
        "Uang kembali", "Catatan", "Keterangan")
    for f in data["findings"]:
        s.add(_text(f.row.number), _text(f.channel.name), f.row.placed, f.label, f.expected, f.actual, f.amount,
            f.status_label, f.recovered or None, _text(f.note), _text(f.reason))
    s.finish()
    s = Sheet(wb, "File yang dipakai", store, span)
    s.header("File", "Toko", "Jenis", "Pesanan terpakai", "Diunggah")
    for item in data["files"]:
        s.add(_text(item.name), _text(item.channel.name), item.get_kind_display(), item.used_orders, local_day(item.uploaded_at))
    s.finish()
    return wb


def _text(value):
    """Typed text in a cell is never read as a formula."""
    value = str(value or "")
    return f"'{value}" if value[:1] in ("=", "+", "-", "@") else value


def pdf(store, data, *, today):
    from django.template.loader import render_to_string
    from weasyprint import HTML
    profile = getattr(store, "tax_profile", None)
    return HTML(string=render_to_string("merchant/order_checks_pdf.html", {**data, "today": today,
        "money_rows": money_rows(data), "basis_label": dict(order_recon.BASES)[data["basis"]],
        "company": profile.legal_name if profile and profile.legal_name else store.name})).write_pdf()
