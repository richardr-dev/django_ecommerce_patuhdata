"""Ringkasan analisis by email: the Analisis overview of the seven days before (weekly, on the weekday chosen) or
of the month before (monthly, on the 1st), to the addresses the company sets on Ringkasan analisis, with the
Paket analisis (Excel workbook and / or PDF report of the same period) attached when chosen. The daily books worker (`run_books`) calls `run_all`;
"Kirim contoh sekarang" calls `send`. Each company is sent once a day at most; a failure is kept on the settings
(`last_error`) and never stops the worker. The same text is offered as a WhatsApp share link."""
import datetime
import re
from urllib.parse import quote

from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.template.loader import render_to_string
from django.utils import timezone

from apps.shops import currency
from apps.shops.audit import log
from apps.shops.dates import tgl

from . import insights
from .models import AnalysisDigest

MAX_RECIPIENTS = 10


class DigestError(Exception):
    pass


def settings_for(store):
    """The saved settings, else a starting point: monthly, to the owner's email (nothing is sent until saved)."""
    saved = AnalysisDigest.objects.filter(store=store).first()
    if saved:
        return saved
    owner = getattr(store, "owner", None)
    return AnalysisDigest(store=store, frequency="monthly", recipients=getattr(owner, "email", "") or "",
        whatsapp=store.support_phone or "")


def whatsapp_numbers(digest):
    from apps.integrations.whatsapp import msisdn
    return [msisdn(n) for n in re.split(r"[\s,;]+", digest.whatsapp or "") if n and msisdn(n)]


def whatsapp_account(store):
    """The company's own WhatsApp sender when it is connected (Pengaturan › WhatsApp), else None."""
    from apps.integrations.models import StoreWhatsAppSettings
    account = StoreWhatsAppSettings.objects.filter(store=store).first()
    return account if account and account.ready else None


def save_settings(store, *, enabled, recipients, weekday, frequency="weekly", attach_xlsx=False, attach_pdf=False,
        whatsapp=None, actor=None):
    digest = settings_for(store)
    digest.recipients = "\n".join(dict.fromkeys(e.strip().lower() for e in
        AnalysisDigest(recipients=recipients).emails()))
    emails = digest.emails()
    for email in emails:
        try:
            validate_email(email)
        except ValidationError:
            raise DigestError(f"Alamat email tidak valid: {email}") from None
    if len(emails) > MAX_RECIPIENTS:
        raise DigestError(f"Paling banyak {MAX_RECIPIENTS} penerima.")
    if whatsapp is not None:
        from apps.integrations.whatsapp import msisdn
        typed = [n for n in re.split(r"[\s,;]+", whatsapp) if n]
        wrong = [n for n in typed if not msisdn(n)]
        if wrong:
            raise DigestError(f"Nomor WhatsApp tidak valid: {wrong[0]}")
        if len(typed) > MAX_RECIPIENTS:
            raise DigestError(f"Paling banyak {MAX_RECIPIENTS} nomor WhatsApp.")
        digest.whatsapp = ", ".join(dict.fromkeys(typed))
    if enabled and not emails and not whatsapp_numbers(digest):
        raise DigestError("Isi minimal satu alamat email atau nomor WhatsApp penerima.")
    try:
        weekday = int(weekday)
    except (TypeError, ValueError):
        weekday = 0
    digest.enabled, digest.weekday = bool(enabled), weekday if 0 <= weekday <= 6 else 0
    digest.frequency = frequency if frequency in dict(AnalysisDigest.FREQUENCIES) else "weekly"
    digest.attach_xlsx, digest.attach_pdf = bool(attach_xlsx), bool(attach_pdf)
    digest.save()
    log(store, actor, "analysis.digest_set", digest, enabled=digest.enabled, recipients=", ".join(emails),
        whatsapp=digest.whatsapp or "-",
        weekday=dict(AnalysisDigest.WEEKDAYS)[digest.weekday], frequency=digest.get_frequency_display(),
        attachments=", ".join(n for n, on in (("Excel", digest.attach_xlsx), ("PDF", digest.attach_pdf)) if on) or "-")
    return digest


def week(today):
    """The seven days before ``today``."""
    return today - datetime.timedelta(days=7), today - datetime.timedelta(days=1)


def month_before(today):
    """The whole calendar month before ``today``'s month."""
    end = today.replace(day=1) - datetime.timedelta(days=1)
    return end.replace(day=1), end


def span(digest, today):
    return month_before(today) if digest.frequency == "monthly" else week(today)


def is_due(digest, today):
    return today.day == 1 if digest.frequency == "monthly" else today.weekday() == digest.weekday


def build(store, today=None, digest=None):
    today = today or timezone.localdate()
    start, end = span(digest, today) if digest else week(today)
    data = insights.overview(store, {"date_from": start.isoformat(), "date_to": end.isoformat()}, today)
    data["sales"] = sales(store, start, end, today)
    return data


def _before(start, end):
    """The span of the same length right before: the month before for a whole month, else as many days."""
    if start.day == 1 and (end + datetime.timedelta(days=1)).day == 1:
        return month_before(start)
    days = (end - start).days + 1
    return start - datetime.timedelta(days=days), start - datetime.timedelta(days=1)


def sales(store, start, end, today):
    """The sales part of the email, from Rekonsiliasi penjualan (invoice values after returns): each source's net,
    the change against the span before, and where the money is now."""
    from . import sales_recon
    now = sales_recon.build(store, start, end, today=today, full_books=False)
    prev_start, prev_end = _before(start, end)
    prev = sales_recon.build(store, prev_start, prev_end, today=today, full_books=False)["totals"]["net"]
    net = now["totals"]["net"]
    groups = [{"label": g["label"], "net": g["total"]["net"], "count": g["total"]["count"],
        "rows": [(r["label"], r["net"]) for r in g["rows"][:5]], "more": max(len(g["rows"]) - 5, 0)}
        for g in now["groups"]]
    marketplace = next((g["total"] for g in now["groups"] if g["key"] == "marketplace"), None)
    mitra = next((g for g in now["groups"] if g["key"] == "mitra"), None)
    return {"net": net, "prev": prev, "prev_start": prev_start, "prev_end": prev_end,
        "change": ((net - prev) / prev * 100) if prev else None, "count": now["totals"]["count"],
        "groups": groups,
        # Money in hand: what buyers paid, and of a marketplace only what it released (the rest it holds or kept).
        "received": sum((g["total"]["released"] if g["key"] == "marketplace" else g["total"]["received"]
            for g in now["groups"]), sales_recon.ZERO),
        "kept": marketplace["kept"] if marketplace else sales_recon.ZERO,
        "outstanding": now["totals"]["outstanding"], "overdue": now["totals"]["overdue"],
        "at_marketplace": marketplace["at_marketplace"] if marketplace else sales_recon.ZERO,
        "mitra_open": sum((r["account_open"] or sales_recon.ZERO for r in mitra["rows"]), sales_recon.ZERO)
            if mitra else sales_recon.ZERO,
        "issues": [text for _tone, text, _g, _r in now["issues"][:5]], "issue_count": len(now["issues"])}


def attachments(store, digest, data, today, base_url=""):
    """The Paket analisis of the same period as the email: ``[(filename, bytes, mimetype)]``."""
    from io import BytesIO

    from . import analysis_export
    if not (digest.attach_xlsx or digest.attach_pdf):
        return []
    pack = analysis_export.collect(store, {"date_from": data["start"].isoformat(),
        "date_to": data["end"].isoformat()}, today)
    name = f"paket-analisis-{store.slug}-{data['start']:%Y%m%d}-{data['end']:%Y%m%d}"
    out = []
    if digest.attach_xlsx:
        buffer = BytesIO()
        analysis_export.workbook(store, pack).save(buffer)
        out.append((f"{name}.xlsx", buffer.getvalue(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))
    if digest.attach_pdf:
        out.append((f"{name}.pdf", analysis_export.pdf(store, pack, today=today, base_url=(base_url or "") + "/"),
            "application/pdf"))
    return out


def _sales_lines(money, sold):
    lines = [f"Penjualan (nilai invoice setelah retur): {money(sold['net'])} ({sold['count']} invoice)"]
    if sold["change"] is not None:
        lines[0] += f", {sold['change']:+.0f}% dari periode sebelumnya ({money(sold['prev'])})"
    for group in sold["groups"]:
        lines.append(f"- {group['label']}: {money(group['net'])} · " + ", ".join(
            f"{label} {money(net)}" for label, net in group["rows"]))
    lines.append(f"Uang: diterima {money(sold['received'])}, belum dibayar {money(sold['outstanding'])}"
        + (f" (lewat jatuh tempo {money(sold['overdue'])})" if sold["overdue"] else "")
        + (f", masih di marketplace {money(sold['at_marketplace'])}" if sold["at_marketplace"] else "")
        + (f", dipotong marketplace {money(sold['kept'])}" if sold["kept"] else "")
        + (f", rekening mitra terbuka {money(sold['mitra_open'])}" if sold["mitra_open"] else ""))
    lines += [f"Perlu dicek: {issue}" for issue in sold["issues"]]
    return lines


def text(store, data):
    money = currency.for_store(store).format
    lines = [f"Ringkasan penjualan {store.name}", f"{tgl(data['start'])} - {tgl(data['end'])}", ""]
    if data.get("sales"):
        lines += _sales_lines(money, data["sales"]) + [""]
    lines += [
        f"Penjualan bersih sebelum PPN: {money(data['net'])} ({data['invoices']} invoice)",
        f"Laba kotor: {money(data['profit'])}" + (f" · margin {data['margin']:.1f}%" if data["margin"] is not None
            else ""),
        f"Pembeli aktif: {data['active']} ({data['new']} baru, {data['repeat_pct']:.0f}% kembali membeli)"]
    if data["top_product"]:
        lines.append(f"Produk terlaris: {data['top_product']['label']}")
    if data["top_size"]:
        lines.append(f"Ukuran terlaris: {data['top_size']['key']} ({data['top_size']['share']:.0f}% unit)")
    if data["out"] or data["soon"]:
        lines.append(f"Stok: {data['out']} habis, {data['soon']} segera habis; {data['to_order']} barang perlu "
            f"dipesan (± {money(data['order_value'])})")
    if data["risk"]:
        lines.append(f"Pelanggan mulai pergi: {data['risk']} orang, layak dihubungi")
    if data["best_day"]:
        lines.append(f"Hari teramai: {data['best_day']['day']}")
    lines.append(f"Perkiraan 4 minggu ke depan: {money(data['next4'])}")
    return "\n".join(lines)


def whatsapp_link(store, data):
    return "https://wa.me/?text=" + quote(text(store, data))


def send(store, digest=None, *, today=None, actor=None, base_url=""):
    """Email the summary to the company's recipients now. Raises DigestError when nobody is set or sending fails."""
    digest = digest or settings_for(store)
    emails = digest.emails()
    numbers = whatsapp_numbers(digest)
    account = whatsapp_account(store) if numbers else None
    if not emails and not numbers:
        raise DigestError("Belum ada alamat email atau nomor WhatsApp penerima.")
    if not emails and account is None:
        if digest.pk:
            AnalysisDigest.objects.filter(pk=digest.pk).update(last_error="WhatsApp perusahaan belum terhubung.")
        raise DigestError("Ringkasan lewat WhatsApp dikirim dari nomor WhatsApp perusahaan: hubungkan dulu di "
            "Pengaturan › WhatsApp, atau isi alamat email.")
    today = today or timezone.localdate()
    data = build(store, today, digest)
    body = text(store, data)
    money = currency.for_store(store).format
    shown = {k: money(data[k]) for k in ("net", "profit", "basket", "next4", "order_value")}
    sold = data["sales"]
    shown.update({f"s_{k}": money(sold[k]) for k in ("net", "prev", "received", "outstanding", "overdue",
        "at_marketplace", "kept", "mitra_open")})
    groups = [{"label": g["label"], "net": money(g["net"]), "count": g["count"], "more": g["more"],
        "rows": [(label, money(net)) for label, net in g["rows"]]} for g in sold["groups"]]
    html = render_to_string("emails/analysis_digest.html", {"store": store, "a": data, "m": shown, "s": sold,
        "groups": groups,
        "base_url": base_url, "digest": digest})
    kind = "bulanan" if digest.frequency == "monthly" else "mingguan"
    problems, sent = [], 0
    if emails:
        message = EmailMultiAlternatives(subject=f"Ringkasan penjualan {kind} · {store.name}", body=body, to=emails)
        message.attach_alternative(html, "text/html")
        try:
            for filename, content, mimetype in attachments(store, digest, data, today, base_url):
                message.attach(filename, content, mimetype)
            message.send(fail_silently=False)
            sent += len(emails)
        except Exception as error:   # noqa: BLE001 - any mail failure is kept on the settings, never raised raw
            problems.append(f"Email gagal dikirim: {error}")
    if numbers:
        if account is None:
            problems.append("WhatsApp belum terhubung (Pengaturan › WhatsApp), jadi hanya email yang dikirim.")
        else:
            from apps.integrations.whatsapp import ProviderError
            from apps.integrations.whatsapp import send as wa_send
            link = f"\n\nRincian: {base_url}/books/sales/rekonsiliasi/?bulan={data['start']:%Y-%m}" if base_url else ""
            for number in numbers:
                try:
                    if wa_send(account, kind="sales_summary", to=number, text=body + link).status == "sent":
                        sent += 1
                    else:
                        problems.append(f"WhatsApp ke {number} ditolak.")
                except ProviderError as error:
                    problems.append(f"WhatsApp ke {number} gagal: {error}")
    if problems and digest.pk:
        AnalysisDigest.objects.filter(pk=digest.pk).update(last_error=" ".join(problems)[:300])
    if not sent:
        raise DigestError(" ".join(problems) or "Tidak ada yang terkirim.")
    if digest.pk:
        AnalysisDigest.objects.filter(pk=digest.pk).update(last_sent_on=today,
            **({} if problems else {"last_error": ""}))
    log(store, actor, "analysis.digest_sent", digest if digest.pk else store,
        recipients=", ".join(emails + numbers))
    return sent


def run_all(today=None, base_url=""):
    """Called by the daily worker: send to every company due today (weekly on its weekday, monthly on the 1st) that
    was not sent today."""
    today = today or timezone.localdate()
    sent = 0
    for digest in AnalysisDigest.objects.filter(enabled=True).exclude(last_sent_on=today).select_related("store"):
        if not is_due(digest, today):
            continue
        try:
            sent += bool(send(digest.store, digest, today=today, base_url=base_url))
        except DigestError:
            continue   # kept on last_error, shown on the page
    return sent
