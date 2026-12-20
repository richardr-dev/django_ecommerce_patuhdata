"""Masa aktif: which companies end soon or have ended, and what renewing them waits on (Konsol partner page
/platform/masa-aktif/, Ringkasan, and a daily email to the partner). Reads only, except the email's log row.

The end is the paid plan's own ``current_period_end`` (a plan the partner set has no paid invoice yet, so the trial
state alone would call it a trial), else the trial's ``trial_ends_at``. ``locks`` says whether the system will close
the books at that moment: a company with a plan but no lock date keeps working past its end.
"""
import datetime

from django.conf import settings
from django.utils import timezone

WINDOW_DAYS = 30        # the page lists what ends within this many days
SOON_DAYS = 7           # "segera" and the email
ENDED_SHOWN_DAYS = 60   # ended companies stay on the page this long
EMAIL_ENDED_DAYS = 3    # the email repeats a lock for this many days

STATES = [("ended", "Sudah berakhir"), ("soon", f"≤ {SOON_DAYS} hari"), ("month", f"≤ {WINDOW_DAYS} hari")]


def _row(store, now):
    from apps.billing.renewals import pending_renewal
    sub = getattr(store, "subscription", None)
    paid_plan = sub is not None and sub.plan.is_paid and not sub.plan.contact_sales and sub.current_period_end
    end = sub.current_period_end if paid_plan else store.trial_ends_at
    if end is None:
        return None
    seconds = (end - now).total_seconds()
    days_left = -(-int(seconds) // 86400) if seconds > 0 else -int(-seconds // 86400)
    state = "ended" if seconds <= 0 else "soon" if days_left <= SOON_DAYS else "month"
    bill = pending_renewal(store) if paid_plan else None
    price = None
    if paid_plan:
        from apps.billing.plans import plan_amount
        price = plan_amount(sub.plan, sub.renew_months, sub.extra_outlets)
    local = timezone.localtime(end).date()
    if not paid_plan:
        step = "Uji coba: pasang paket berbayar, atau tambah hari uji coba."
    elif bill is not None:
        step = f"Tagihan perpanjangan menunggu pembayaran (jatuh tempo {local:%d/%m/%Y})."
    elif sub.auto_renew:
        billed_on = local - datetime.timedelta(days=settings.RENEWAL_NOTICE_DAYS)
        step = (f"Tagihan dibuat otomatis {billed_on:%d/%m/%Y} dan dikirim ke pemilik." if state != "ended"
            else "Belum ada tagihan terbuka: buat tagihan berikutnya.")
    else:
        step = "Tidak diperpanjang otomatis: buat tagihan, atau nyalakan perpanjangan otomatis."
        if state != "ended":
            step += " Klien diberi tahu lewat email 7 hari dan 1 hari sebelum berakhir."
    locks = store.trial_ends_at is not None
    if state == "ended":
        step = ("Terkunci: " if locks else "Masa aktif lewat, tetapi tidak dikunci (tanggal kunci kosong). ") + step
    return {"store": store, "end": end, "days_left": days_left, "state": state, "kind": "paid" if paid_plan else "trial",
        "plan": sub.plan if sub else None, "months": sub.renew_months if sub else None, "price": price,
        "auto_renew": bool(sub and sub.auto_renew), "bill": bill, "locks": locks, "step": step}


def rows(now=None, *, days=WINDOW_DAYS, state=""):
    """``[{"store", "end", "days_left", "state", "kind", "plan", "months", "price", "auto_renew", "bill", "locks",
    "step"}]`` for active companies ending within ``days`` or ended in the last ``ENDED_SHOWN_DAYS``, soonest first."""
    from .models import Store
    now = now or timezone.now()
    found = []
    for store in Store.objects.filter(is_active=True, is_demo=False).select_related("owner", "subscription__plan"):
        row = _row(store, now)
        if row is None or row["days_left"] > days or row["days_left"] < -ENDED_SHOWN_DAYS:
            continue
        if state and row["state"] != state:
            continue
        found.append(row)
    return sorted(found, key=lambda row: row["end"])


def counts(found):
    return {key: sum(1 for row in found if row["state"] == key) for key, _ in STATES}


def due_for_email(now=None):
    """What the partner is told about: ending within ``SOON_DAYS``, or ended in the last ``EMAIL_ENDED_DAYS``."""
    return [row for row in rows(now, days=SOON_DAYS) if row["days_left"] >= -EMAIL_ENDED_DAYS]


def send_digest(now=None):
    """Email the partner (every active superuser with an address) once a day when something is due. Returns 1 when
    sent, else 0."""
    from django.contrib.auth import get_user_model
    from django.core.mail import send_mail
    from django.urls import reverse

    from . import platform_log
    from .models import PlatformLog
    now = now or timezone.now()
    today = timezone.localtime(now).date()
    label = f"masa-aktif {today.isoformat()}"
    if PlatformLog.objects.filter(action="renewals.digest_sent", target_label=label).exists():
        return 0
    due = due_for_email(now)
    if not due:
        return 0
    recipients = list(get_user_model().objects.filter(is_superuser=True, is_active=True).exclude(email="")
        .values_list("email", flat=True))
    if not recipients:
        return 0
    lines = []
    for row in due:
        when = timezone.localtime(row["end"]).strftime("%d/%m/%Y")
        left = ("berakhir " + when + f" ({-row['days_left']} hari lalu)" if row["state"] == "ended"
            else f"berakhir {when} ({row['days_left']} hari lagi)")
        plan = f"{row['plan'].name}" if row["kind"] == "paid" else "Uji coba"
        lines.append(f"- {row['store'].name}: {plan}, {left}. {row['step']}")
    url = settings.PUBLIC_BASE_URL.rstrip("/") + reverse("platform-renewals")
    name = getattr(settings, "PLATFORM_NAME", "Patuhdata")
    body = (f"Masa aktif perusahaan yang perlu diperhatikan hari ini ({today:%d/%m/%Y}):\n\n" + "\n".join(lines)
        + f"\n\nLihat dan perpanjang di Konsol partner › Masa aktif:\n{url}\n\n{name}")
    send_mail(f"{name}: {len(due)} perusahaan segera berakhir atau terkunci", body, settings.DEFAULT_FROM_EMAIL,
        recipients)
    platform_log.log(None, "renewals.digest_sent", "Masa aktif", label,
        {"perusahaan": [None, ", ".join(row["store"].name for row in due)[:500]]})
    return 1
