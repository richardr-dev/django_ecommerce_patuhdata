"""Kalender kewajiban: the duties a person adds to a company beside the tax ones (a licence to renew, RUPS, LKPM, a
lease), and email reminders for both kinds.

A ``ComplianceDuty`` has a first date and repeats from it; each date is one occurrence, done when a ``TaxFiling`` with
code ``duty:<id>:<due date>`` exists. The dates are the person's: the system knows no licence rules and suggests none.

Reminders (``ComplianceReminder``, off until switched on) go out from ``run_books``. With days ``7,3,1`` a duty is
mailed 7, 3 and 1 days before, on the day (step 0) and once when it is late (step -1). A missed run catches up with the
step it is in, and ``ComplianceReminderLog`` keeps every step to one mail.

Worked example (pinned by ``tests/test_compliance.py``): a licence due 31 January repeating monthly falls on 31 January,
28 February, 31 March. With ``7,3,1`` a duty due on the 20th is mailed on the 13th, 17th, 19th, 20th and 21st."""
import calendar
from datetime import date, timedelta

from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from apps.shops.audit import log
from apps.shops.dates import tgl

from . import tax_calendar
from .models import ComplianceDuty, ComplianceReminder, ComplianceReminderLog, TaxFiling

MONTHS = {"monthly": 1, "quarterly": 3, "halfyear": 6, "yearly": 12}
LATE, TODAY = -1, 0
MAX_DAYS, MAX_RECIPIENTS = 60, 10


class ComplianceError(ValueError):
    pass


def _nth(duty, n):
    """The n-th date, always counted from the first one so the 31st comes back after February."""
    index = duty.due_on.month - 1 + n * MONTHS[duty.repeat]
    year, month = duty.due_on.year + index // 12, index % 12 + 1
    return date(year, month, min(duty.due_on.day, calendar.monthrange(year, month)[1]))


def dates(duty, start, end):
    """The duty's dates in ``start``..``end``."""
    if duty.ended_on:
        end = min(end, duty.ended_on)
    if duty.repeat == "once":
        return [duty.due_on] if start <= duty.due_on <= end else []
    every = MONTHS[duty.repeat]
    n = max(((start.year - duty.due_on.year) * 12 + start.month - duty.due_on.month) // every - 1, 0)
    found = []
    while (day := _nth(duty, n)) <= end:
        if day >= start:
            found.append(day)
        n += 1
    return found


def code_of(duty, day):
    return f"duty:{duty.pk}:{day.isoformat()}"


def _rows(store, pairs, today):
    """The same row as ``tax_calendar.obligations`` gives, so both print in one table."""
    done = {f.code: f for f in TaxFiling.objects.filter(store=store, code__in=[code_of(d, day) for d, day in pairs])}
    out = []
    for duty, day in pairs:
        filing = done.get(code_of(duty, day))
        status = ("done" if filing else "overdue" if day < today
            else "soon" if day <= today + timedelta(days=tax_calendar.SOON) else "upcoming")
        out.append({"code": code_of(duty, day), "title": duty.title, "due": day, "amount": None, "url": "",
            "note": duty.notes, "status": status, "filing": filing, "duty": duty,
            "category": duty.get_category_display()})
    return sorted(out, key=lambda r: (r["due"], r["title"]))


def occurrences(store, start, end, today):
    return _rows(store, [(duty, day) for duty in ComplianceDuty.objects.filter(store=store)
        for day in dates(duty, start, end)], today)


def month_rows(store, year, month, today):
    return occurrences(store, date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1]), today)


def attention(store, today):
    """Own duties that are late or due within a week. Of a repeating duty only its latest passed date counts as late."""
    pairs = []
    for duty in ComplianceDuty.objects.filter(store=store, ended_on__isnull=True):
        passed = dates(duty, duty.due_on, today - timedelta(days=1))
        pairs += [(duty, day) for day in passed[-1:] + dates(duty, today, today + timedelta(days=tax_calendar.SOON))]
    return [r for r in _rows(store, pairs, today) if r["status"] in ("overdue", "soon")]


def add_duty(store, *, title, category, due_on, repeat, notes="", actor=None):
    title = (title or "").strip()[:120]
    if not title:
        raise ComplianceError("Isi nama kewajibannya.")
    if category not in dict(ComplianceDuty.CATEGORIES):
        raise ComplianceError("Pilih jenis kewajibannya.")
    if repeat not in dict(ComplianceDuty.REPEATS):
        raise ComplianceError("Pilih seberapa sering kewajiban ini berulang.")
    if due_on is None:
        raise ComplianceError("Isi tanggal jatuh temponya.")
    duty = ComplianceDuty.objects.create(store=store, title=title, category=category, due_on=due_on, repeat=repeat,
        notes=(notes or "").strip()[:300], created_by=actor)
    log(store, actor, "compliance.duty_added", duty, label=duty.title, due=due_on.isoformat())
    return duty


def end_duty(duty, *, today, actor=None):
    """Stop it: dates after today disappear, what was done or missed stays."""
    if duty.ended_on is None:
        duty.ended_on = today
        duty.save(update_fields=["ended_on"])
        log(duty.store, actor, "compliance.duty_ended", duty, label=duty.title)
    return duty


# --- reminders ---

def settings_for(store):
    """The company's setting, or an unsaved one (off) addressed to the owner."""
    return ComplianceReminder.objects.filter(store=store).first() or ComplianceReminder(store=store,
        recipients=store.owner.email or "")


def _split(text):
    return [part for part in (text or "").replace(";", ",").replace("\n", ",").replace(" ", ",").split(",") if part]


def steps(setting):
    return sorted({int(p) for p in _split(setting.days_before) if p.isdigit() and 0 < int(p) <= MAX_DAYS})


def save_settings(store, *, enabled, recipients, days_before, actor=None):
    emails = list(dict.fromkeys(e.lower() for e in _split(recipients)))
    for email in emails:
        try:
            validate_email(email)
        except Exception as error:
            raise ComplianceError(f"Alamat email “{email}” tidak benar.") from error
    if len(emails) > MAX_RECIPIENTS:
        raise ComplianceError(f"Paling banyak {MAX_RECIPIENTS} alamat email.")
    if enabled and not emails:
        raise ComplianceError("Isi alamat email penerimanya.")
    parts = _split(days_before)
    if any(not p.isdigit() or not 0 < int(p) <= MAX_DAYS for p in parts):
        raise ComplianceError(f"Hari sebelum jatuh tempo berupa angka 1 sampai {MAX_DAYS}, mis. 7, 3, 1.")
    setting, _new = ComplianceReminder.objects.update_or_create(store=store, defaults={"enabled": enabled,
        "recipients": ", ".join(emails), "last_error": "",
        "days_before": ",".join(str(d) for d in sorted({int(p) for p in parts}, reverse=True))[:40]})
    log(store, actor, "compliance.reminder_set", setting, enabled=enabled, recipients=setting.recipients,
        days=setting.days_before)
    return setting


def _step(days_left, before):
    """Which mail a duty is at, ``days_left`` days before it is due (None: none yet)."""
    if days_left < 0:
        return LATE
    if days_left == 0:
        return TODAY
    return next((step for step in before if days_left <= step), None)


def _upcoming(store, today, last):
    """Every open duty that is late or falls due up to ``last``: the tax ones and the company's own."""
    rows = {}
    for r in tax_calendar.attention(store, today) + attention(store, today) + occurrences(store, today, last, today):
        rows[r["code"]] = r
    at = today.replace(day=1)
    while at <= last:
        for r in tax_calendar.obligations(store, at.year, at.month, today):
            if r["due"] >= today:
                rows[r["code"]] = r
        at = (at + timedelta(days=32)).replace(day=1)
    return sorted((r for r in rows.values() if r["status"] != "done" and r["due"] <= last),
        key=lambda r: (r["due"], r["title"]))


def due(store, today, setting=None):
    """``[(row, step)]`` to mail today: not mailed at that step before."""
    before = steps(setting or settings_for(store))
    sent = set(ComplianceReminderLog.objects.filter(store=store).values_list("code", "step"))
    found = []
    for row in _upcoming(store, today, today + timedelta(days=max(before, default=0))):
        step = _step((row["due"] - today).days, before)
        if step is not None and (row["code"], step) not in sent:
            found.append((row, step))
    return found


def _when(step, days_left):
    if step == LATE:
        return f"terlambat {-days_left} hari"
    return "jatuh tempo hari ini" if step == TODAY else f"{days_left} hari lagi"


def send(setting, today, base_url=""):
    """Mail what is due now. The log rows and the mail stand or fall together: a mail that fails is tried again on the
    next run, one that went out never is."""
    from apps.shops import currency
    store = setting.store
    found = due(store, today, setting)
    if not found:
        return 0
    money = currency.for_store(store).format
    lines = [{"title": r["title"], "due": tgl(r["due"]), "when": _when(step, (r["due"] - today).days),
        "late": step == LATE, "amount": money(r["amount"]) if r["amount"] else ""} for r, step in found]
    url = f"{base_url}{reverse('merchant-tax-calendar')}?store={store.pk}" if base_url else ""
    late = sum(1 for line in lines if line["late"])
    subject = f"{len(lines)} kewajiban perlu perhatian · {store.name}"
    body = "\n".join([f"Kewajiban {store.name}:", "", *[f"- {i['title']}: {i['due']} ({i['when']})"
        + (f", {i['amount']}" if i["amount"] else "") for i in lines], "", url]).strip()
    message = EmailMultiAlternatives(subject=subject, body=body, to=_split(setting.recipients))
    message.attach_alternative(render_to_string("emails/compliance_reminder.html",
        {"store": store, "lines": lines, "late": late, "url": url}), "text/html")
    with transaction.atomic():
        ComplianceReminderLog.objects.bulk_create([ComplianceReminderLog(store=store, code=r["code"], step=step)
            for r, step in found])
        message.send(fail_silently=False)
    log(store, None, "compliance.reminded", setting, count=len(found))
    return len(found)


def run_all(today=None, base_url=""):
    """The daily worker's step. Returns how many companies were mailed."""
    from apps.billing.modules import full_books
    today = today or timezone.localdate()
    mailed = 0
    for setting in ComplianceReminder.objects.filter(enabled=True, store__is_demo=False).select_related("store__owner"):
        if not full_books(setting.store):      # the calendar is a page of the full package
            continue
        try:
            sent, problem = send(setting, today, base_url), ""
        except Exception as error:   # noqa: BLE001 - one company's mail failure must not stop the books worker
            sent, problem = 0, f"Email gagal dikirim: {error}"[:300]
        mailed += bool(sent)
        if (sent or problem) and problem != setting.last_error:
            ComplianceReminder.objects.filter(pk=setting.pk).update(last_error=problem)
    return mailed
