"""Ringkasan analisis by email: the Analisis overview of the seven days before (weekly, on the weekday chosen) or
of the month before (monthly, on the 1st), to the addresses the company sets on Ringkasan analisis, with the
Paket analisis (Excel workbook and / or PDF report of the same period) attached when chosen. The daily books worker (`run_books`) calls `run_all`;
"Kirim contoh sekarang" calls `send`. Each company is sent once a day at most; a failure is kept on the settings
(`last_error`) and never stops the worker. The same text is offered as a WhatsApp share link."""
import datetime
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
    return AnalysisDigest.objects.filter(store=store).first() or AnalysisDigest(store=store)


def save_settings(store, *, enabled, recipients, weekday, frequency="weekly", attach_xlsx=False, attach_pdf=False,
        actor=None):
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
    if enabled and not emails:
        raise DigestError("Isi minimal satu alamat email penerima.")
    try:
        weekday = int(weekday)
    except (TypeError, ValueError):
        weekday = 0
    digest.enabled, digest.weekday = bool(enabled), weekday if 0 <= weekday <= 6 else 0
    digest.frequency = frequency if frequency in dict(AnalysisDigest.FREQUENCIES) else "weekly"
    digest.attach_xlsx, digest.attach_pdf = bool(attach_xlsx), bool(attach_pdf)
    digest.save()
    log(store, actor, "analysis.digest_set", digest, enabled=digest.enabled, recipients=", ".join(emails),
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
    return data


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


def text(store, data):
    money = currency.for_store(store).format
    lines = [f"Ringkasan analisis {store.name}", f"{tgl(data['start'])} - {tgl(data['end'])}", "",
        f"Penjualan bersih: {money(data['net'])} ({data['invoices']} invoice)",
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
    if not emails:
        raise DigestError("Belum ada alamat email penerima.")
    today = today or timezone.localdate()
    data = build(store, today, digest)
    body = text(store, data)
    money = currency.for_store(store).format
    shown = {k: money(data[k]) for k in ("net", "profit", "basket", "next4", "order_value")}
    html = render_to_string("emails/analysis_digest.html", {"store": store, "a": data, "m": shown,
        "base_url": base_url, "digest": digest})
    kind = "bulanan" if digest.frequency == "monthly" else "mingguan"
    message = EmailMultiAlternatives(subject=f"Ringkasan analisis {kind} · {store.name}", body=body, to=emails)
    message.attach_alternative(html, "text/html")
    try:
        for filename, content, mimetype in attachments(store, digest, data, today, base_url):
            message.attach(filename, content, mimetype)
        message.send(fail_silently=False)
    except Exception as error:
        if digest.pk:
            AnalysisDigest.objects.filter(pk=digest.pk).update(last_error=str(error)[:300])
        raise DigestError(f"Email gagal dikirim: {error}") from error
    if digest.pk:
        AnalysisDigest.objects.filter(pk=digest.pk).update(last_sent_on=today, last_error="")
    log(store, actor, "analysis.digest_sent", digest if digest.pk else store, recipients=", ".join(emails))
    return len(emails)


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
