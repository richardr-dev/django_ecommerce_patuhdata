"""Ringkasan platform (/platform/): what the partner looks at first. Reads only."""
import datetime
from decimal import ROUND_HALF_UP, Decimal

from django.contrib.auth import get_user_model
from django.db import models
from django.utils import timezone

from . import platform_companies
from .models import PlatformLog, Store
from .trial import trial_state


def build(partner=None, *, reseller=None):
    """``partner`` is the person looking (their open access is marked); ``reseller`` narrows everything to that
    reseller partner's clients."""
    from apps.billing.models import Plan, Subscription
    from apps.billing.plans import plan_amount

    now = timezone.now()
    scope = (Store.objects.filter(reseller=reseller) if reseller is not None else Store.objects.all()).exclude(
        is_demo=True)   # a demo is no client
    stores = list(scope.select_related("owner", "subscription__plan").order_by("-created_at"))
    counts = {key: 0 for key, _ in platform_companies.STATUSES}
    ending = []
    for store in stores:
        trial = trial_state(store)
        store.status_key, store.status_label = platform_companies.status(store, trial)
        counts[store.status_key] += 1
        if store.status_key in ("trial", "paid") and trial and trial["ends_at"] <= now + datetime.timedelta(days=7):
            store.ends_at = trial["ends_at"]
            ending.append(store)
    ending.sort(key=lambda s: s.ends_at)

    mrr = Decimal(0)
    for sub in Subscription.objects.select_related("plan", "store").filter(store__is_active=True,
            store__in=scope):
        if sub.plan.is_paid and not sub.plan.contact_sales and sub.current_period_end and sub.current_period_end > now:
            mrr += plan_amount(sub.plan, sub.renew_months, sub.extra_outlets) / sub.renew_months
    per_plan = {}
    for store in stores:
        sub = getattr(store, "subscription", None)
        per_plan[sub.plan_id if sub else None] = per_plan.get(sub.plan_id if sub else None, 0) + 1
    plans = [{"plan": plan, "count": per_plan.get(plan.id, 0)} for plan in Plan.objects.order_by("sort_order",
        "price_monthly")]
    plans.append({"plan": None, "count": per_plan.get(None, 0)})
    top = max([row["count"] for row in plans] + [1])
    for row in plans:
        row["pct"] = round(row["count"] * 100 / top)
    from . import client_health
    from .models import StoreStaff
    live = [s for s in stores if s.is_active][:40]
    health = client_health.overview(live, partner)
    onboarding = []
    for store in live:
        row = health[store.pk]
        store.health = row
        onboarding.append(store)
    # Least ready first, then the ones with something to fix, then the newest.
    onboarding.sort(key=lambda s: (s.health["done"] == s.health["steps"] and not s.health["issues"],
        s.health["done"], -s.health["issues"], -s.pk))
    if reseller is not None:
        access = list(StoreStaff.objects.filter(store__in=scope, user__reseller_member__partner=reseller)
            .exclude(store__owner=models.F("user")).select_related("store", "user").order_by("store__name"))
    else:
        access = list(StoreStaff.objects.filter(user__is_superuser=True).select_related("store", "user").order_by(
            "store__name"))
    from . import renewal_watch
    watch = renewal_watch.rows(now, days=renewal_watch.SOON_DAYS)
    if reseller is not None:
        mine = {s.pk for s in stores}
        watch = [row for row in watch if row["store"].pk in mine]
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return {"total": len(stores), "counts": counts, "statuses": [(k, label, counts[k]) for k, label in platform_companies.STATUSES],
        "new_this_month": sum(1 for s in stores if s.created_at >= month_start),
        "users": get_user_model().objects.filter(is_active=True).count() if reseller is None else None,
        "mrr": mrr.quantize(Decimal(1), rounding=ROUND_HALF_UP), "plans": plans, "ending": ending[:8], "recent": stores[:6],
        "log": list(PlatformLog.objects.select_related("store").filter(**({"store__in": scope} if reseller
            else {}))[:10]), "onboarding": onboarding[:12],
        "ready": sum(1 for s in live if s.health["done"] == s.health["steps"]),
        "need_help": sum(1 for s in live if s.health["done"] < s.health["steps"] or s.health["issues"]),
        "access": access, "watch": watch[:8], "watch_total": len(watch)}
