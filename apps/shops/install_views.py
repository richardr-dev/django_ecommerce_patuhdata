"""/registration/: the partner's page for installing a client's store. Platform superusers only; a store
account is sent back to its dashboard with a message."""
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import models
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from .dates import tgl
from .models import Organization, Store
from .provisioning import InstallError, install
from .tenancy import platform_url

FIELDS = ("store_name", "slug", "owner_name", "owner_email", "owner_phone", "legal_name", "npwp", "address",
    "taxpayer_type", "organization", "trial_days")


def _email_owner(result):
    """Send the new owner the one-time password link. Returns True only when a real mail backend took it;
    the link is always shown on screen too, so a failed send never blocks the partner."""
    owner, link = result["owner"], result["invite_link"]
    if not (link and owner.email) or "console" in settings.EMAIL_BACKEND:
        return False
    store = result["store"]
    try:
        send_mail(f"Akun {store.name} di {settings.PLATFORM_NAME}",
            f"Halo {owner.first_name or owner.get_full_name() or ''},\n\nToko {store.name} sudah siap di "
            f"{settings.PLATFORM_NAME}. Buat kata sandi Anda lewat link ini (sekali pakai):\n{link}\n\n"
            f"Setelah itu masuk di {platform_url('/login/')} dengan email ini.\n\n{settings.PLATFORM_NAME}",
            settings.DEFAULT_FROM_EMAIL, [owner.email])
    except Exception:
        import logging
        logging.getLogger(__name__).exception("owner invite email failed")
        return False
    return True


def _trial_action(request):
    """One trial button from a company row: extend, set an exact date, full access, or end now."""
    import datetime

    from django.utils import timezone

    from . import trial
    company = Store.objects.filter(pk=request.POST.get("store") or 0).first()
    action = request.POST.get("trial_action", "")
    if company is None:
        messages.error(request, "Perusahaan tidak ditemukan.")
    elif action == "extend":
        trial.extend_trial(company, int(request.POST.get("days") or 14), request.user)
        messages.success(request, f"Uji coba {company.name} diperpanjang.")
    elif action == "activate":
        trial.activate_full_access(company, request.user)
        messages.success(request, f"{company.name} sekarang punya akses penuh.")
    elif action == "end":
        trial.end_trial_now(company, request.user)
        messages.success(request, f"Uji coba {company.name} diakhiri.")
    elif action == "set":
        try:
            day = datetime.date.fromisoformat(request.POST.get("date", ""))
        except ValueError:
            messages.error(request, "Pilih tanggal akhir uji coba.")
        else:
            trial.set_trial_end(company, timezone.make_aware(datetime.datetime.combine(
                day, datetime.time(23, 59, 59))), request.user)
            messages.success(request, f"Uji coba {company.name} berakhir {day:%d-%m-%Y}.")


@login_required(login_url="/login/")
def partner_install(request):
    from . import resellers
    if not resellers.is_console(request.user):
        messages.error(request, "Instalasi perusahaan hanya bisa dilakukan oleh akun partner platform. "
            "Anda masuk sebagai akun toko.")
        return redirect("merchant-dashboard")
    result, error = None, ""
    from . import trial
    partner = resellers.partner_of(request.user)
    if request.method == "POST" and request.POST.get("trial_action") and request.user.is_superuser:
        _trial_action(request)
        return redirect("partner-install")
    values = {name: request.POST.get(name, "") for name in FIELDS}
    from .models import PlatformSettings
    default_days = PlatformSettings.get().default_trial_days
    if request.method != "POST" or partner is not None:
        # A reseller installs with the platform's own trial length; only the platform owner sets another.
        values["trial_days"] = str(default_days) if default_days else ""
    values["is_pkp"] = request.POST.get("is_pkp") == "1"
    if request.method == "POST":
        organizations = Organization.objects.all() if partner is None else Organization.objects.filter(
            stores__reseller=partner).distinct()
        organization = (organizations.filter(pk=values["organization"]).first() if values["organization"].isdigit() else None)
        try:
            result = install(store_name=values["store_name"], slug=values["slug"], owner_name=values["owner_name"],
                owner_email=values["owner_email"], owner_phone=values["owner_phone"],
                legal_name=values["legal_name"], npwp=values["npwp"], address=values["address"],
                is_pkp=values["is_pkp"], taxpayer_type=values["taxpayer_type"] or "company",
                organization=organization, installed_by=request.user,
                trial_days=int(values["trial_days"]) if values["trial_days"].isdigit() else None)
        except InstallError as problem:
            error = str(problem)
        else:
            from . import platform_log
            if partner is not None:
                Store.objects.filter(pk=result["store"].pk).update(reseller=partner)
            platform_log.log(request.user, "store.installed", "Store", result["store"].name,
                {"pemilik": ["", result["owner"].username], "uji_coba_hari": ["", values["trial_days"]]},
                store=result["store"])
            result["emailed"] = _email_owner(result)
            values = dict.fromkeys(FIELDS, "") | {"is_pkp": False}
    stores = list(resellers.companies(request.user).select_related("owner", "organization").order_by("-id")[:100])
    for company in stores:
        company.trial = trial.trial_state(company)
    organizations = Organization.objects.select_related("owner").order_by("name")
    if partner is not None:
        organizations = organizations.filter(stores__reseller=partner).distinct()
    return render(request, "platform/install.html", {"v": values, "result": result, "error": error,
        "stores": stores, "organizations": organizations, "reseller": partner})


def _email_invite(user, link):
    """Mail the one-time password link; the link is also shown on screen, so a failed send blocks nothing."""
    if not (link and user.email) or "console" in settings.EMAIL_BACKEND:
        return False
    try:
        send_mail(f"Akun Anda di {settings.PLATFORM_NAME}",
            f"Halo {user.first_name or ''},\n\nAkun {settings.PLATFORM_NAME} Anda sudah dibuat. Buat kata sandi "
            f"lewat link ini (sekali pakai):\n{link}\n\nSetelah itu masuk di {platform_url('/login/')} "
            f"dengan email ini.\n\n{settings.PLATFORM_NAME}",
            settings.DEFAULT_FROM_EMAIL, [user.email])
    except Exception:
        import logging
        logging.getLogger(__name__).exception("platform user invite email failed")
        return False
    return True


@login_required(login_url="/login/")
def platform_users(request):
    """/platform/users/: the partner's list of accounts. Add, switch off or on, delete."""
    from django.contrib.auth import get_user_model

    from . import platform_users as service
    from .models import StoreStaff

    if not request.user.is_superuser:
        messages.error(request, "Halaman pengguna hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    invite, error = None, ""
    values = {"name": "", "contact": "", "store": "", "role": ""}
    if request.method == "POST":
        action = request.POST.get("action", "")
        try:
            if action == "create":
                values = {k: request.POST.get(k, "").strip() for k in values}
                store = Store.objects.filter(pk=values["store"]).first() if values["store"] else None
                if values["store"] and store is None:
                    raise service.PlatformUserError("Perusahaan tidak ditemukan.")
                user, created, link = service.create_user(name=values["name"], contact=values["contact"],
                    store=store, role=values["role"], actor=request.user)
                invite = {"user": user, "link": link, "created": created,
                    "emailed": _email_invite(user, link), "store": store}
                values = dict.fromkeys(values, "")
            else:
                target = get_user_model().objects.filter(pk=request.POST.get("user") or 0).first()
                if target is None:
                    raise service.PlatformUserError("Akun tidak ditemukan.")
                if action in ("deactivate", "activate"):
                    service.set_active(target, action == "activate", request.user)
                    messages.success(request, f"{target.get_full_name() or target.username} "
                        f"{'diaktifkan' if action == 'activate' else 'dimatikan; ia tidak bisa masuk lagi'}.")
                elif action == "delete":
                    label = service.delete_user(target, request.user)
                    messages.success(request, f"{label} dihapus.")
                else:
                    raise service.PlatformUserError("Tindakan tidak dikenal.")
                return redirect(request.get_full_path())
        except service.PlatformUserError as problem:
            error = str(problem)
    query = request.GET.get("q", "")
    return render(request, "platform/users.html", {"users": service.search(query), "q": query, "v": values,
        "invite": invite, "error": error, "stores": Store.objects.order_by("name")[:300],
        "roles": StoreStaff._meta.get_field("role").choices})


@login_required(login_url="/login/")
def platform_user_detail(request, user_id):
    """/platform/users/<id>/: edit one account: name and login, companies and roles, a new password link."""
    from django.contrib.auth import get_user_model
    from django.shortcuts import get_object_or_404

    from . import platform_users as service
    from .models import StoreStaff

    if not request.user.is_superuser:
        messages.error(request, "Halaman pengguna hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    person = get_object_or_404(get_user_model(), pk=user_id)
    link, error = None, ""
    if request.method == "POST":
        action = request.POST.get("action", "")
        try:
            if action == "save":
                service.update_user(person, name=request.POST.get("name", ""),
                    contact=request.POST.get("contact", ""), actor=request.user)
                messages.success(request, "Data pengguna disimpan.")
            elif action in ("role", "remove"):
                store = get_object_or_404(Store, pk=request.POST.get("store") or 0)
                if action == "role":
                    service.set_membership(person, store, request.POST.get("role", ""), request.user)
                    messages.success(request, f"Peran di {store.name} disimpan.")
                else:
                    service.remove_membership(person, store, request.user)
                    messages.success(request, f"Dikeluarkan dari {store.name}.")
            elif action == "link":
                link = service.password_link(person, request.user)
            else:
                raise service.PlatformUserError("Tindakan tidak dikenal.")
            if link is None:
                return redirect("platform-user", user_id=person.pk)
        except service.PlatformUserError as problem:
            error = str(problem)
    return render(request, "platform/user_detail.html", {"person": person, "link": link, "error": error,
        "owned": Store.objects.filter(owner=person), "memberships": StoreStaff.objects.filter(
            user=person).select_related("store").order_by("store__name"),
        "stores": Store.objects.order_by("name")[:300],
        "roles": StoreStaff._meta.get_field("role").choices,
        "locked": person.is_superuser or person.pk == request.user.pk})


@login_required(login_url="/login/")
def platform_company(request, store_id):
    """/platform/companies/<id>/: edit a company's details, tax identity and trial end."""
    from django.shortcuts import get_object_or_404

    from apps.tax.models import TaxProfile

    from . import platform_companies as service
    from . import resellers
    from .models import StoreStaff
    if not resellers.is_console(request.user):
        messages.error(request, "Halaman perusahaan hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    store = get_object_or_404(resellers.companies(request.user).select_related("owner", "organization"),
        pk=store_id)
    owner_only = request.user.is_superuser
    error, sub_error, user_error, invite = "", "", "", None
    section = request.POST.get("section", "") if request.method == "POST" else ""
    if section and not owner_only and section not in RESELLER_SECTIONS:
        messages.error(request, "Itu diatur oleh pemilik platform. Hubungi mereka untuk paket, tagihan atau "
            "uji coba klien Anda.")
        return redirect("platform-company", store_id=store.pk)
    if section == "reseller":
        partner = resellers.ResellerPartner.objects.filter(pk=request.POST.get("reseller") or 0).first()
        resellers.assign(store, partner, actor=request.user)
        messages.success(request, f"Partner {store.name}: {partner.name if partner else 'tanpa partner'}.")
        return redirect("platform-company", store_id=store.pk)
    if section == "change_plan":
        from apps.billing import platform_subscriptions as subscriptions
        try:
            way = subscriptions.change_plan(store, request.POST.get("plan", ""), actor=request.user)
        except subscriptions.SubscriptionError as problem:
            sub_error = str(problem)
        else:
            store.refresh_from_db()
            sub = getattr(store, "subscription", None)
            name = sub.plan.name if sub else "tanpa paket"
            messages.success(request, f"Paket {store.name} {'dinaikkan' if way == 'upgrade' else 'diturunkan'} ke {name}.")
            return redirect("platform-company", store_id=store.pk)
    elif section in ("activate", "deactivate"):
        service.set_active(store, section == "activate", request.user, request.POST.get("reason", "").strip())
        messages.success(request, f"{store.name} {'diaktifkan' if section == 'activate' else 'dinonaktifkan'}.")
        return redirect("platform-company", store_id=store.pk)
    elif section in ("api_on", "api_off"):
        from apps.api import keys as api_keys
        api_keys.set_access(store, section == "api_on", request.user, request.POST.get("note", "").strip())
        messages.success(request, f"API {store.name} {'diaktifkan' if section == 'api_on' else 'dimatikan'}.")
        return redirect("platform-company", store_id=store.pk)
    elif section in ("partner_open", "partner_close"):
        from . import partner_access
        if section == "partner_close":
            partner_access.close_access(store, request.user)
            messages.success(request, f"Akses Anda ke {store.name} ditutup.")
            if request.POST.get("next") == "home":
                return redirect("platform-home")
            return redirect("platform-company", store_id=store.pk)
        try:
            partner_access.open_access(store, request.user, request.POST.get("role", ""), request.POST.get("reason", ""))
        except partner_access.PartnerAccessError as problem:
            messages.error(request, str(problem))
            return redirect(f"{reverse('platform-company', args=[store.pk])}#akses")
        messages.success(request, f"Akses ke {store.name} dibuka. Anda sekarang bekerja di perusahaan ini.")
        return redirect(f"{reverse('merchant-dashboard')}?store={store.pk}")
    elif section == "credits":
        from apps.billing import credits as doc_credits
        try:
            entry = doc_credits.add(store, request.POST.get("amount", ""), kind=request.POST.get("kind", "purchase"),
                reference=request.POST.get("reference", ""), note=request.POST.get("note", ""), actor=request.user)
        except doc_credits.CreditError as problem:
            messages.error(request, str(problem))
        else:
            from . import platform_log
            platform_log.log(request.user, "company.credits_added", "Store", store.name,
                {"kredit": ["", f"+{entry.amount} ({entry.get_kind_display()}) {entry.reference}".strip()]})
            messages.success(request, f"{entry.amount} kredit baca dokumen ditambahkan untuk {store.name}.")
        return redirect(f"{reverse('platform-company', args=[store.pk])}#kredit")
    elif section == "export":
        from django.http import HttpResponse

        from . import data_export
        try:
            filename, content = data_export.export(store, actor=request.user, reason=request.POST.get("reason", ""))
        except data_export.ExportError as problem:
            messages.error(request, str(problem))
            return redirect(f"{reverse('platform-company', args=[store.pk])}#ekspor")
        response = HttpResponse(content, content_type="application/zip")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response
    elif section == "add_user":
        from . import platform_users
        try:
            person, created, link = platform_users.create_user(name=request.POST.get("name", ""),
                contact=request.POST.get("contact", ""), store=store, role=request.POST.get("role", ""),
                actor=request.user)
        except platform_users.PlatformUserError as problem:
            user_error = str(problem)
        else:
            invite = {"user": person, "link": link, "created": created, "emailed": _email_invite(person, link),
                "store": store}
    elif section == "delete":
        try:
            name = service.delete_company(store, confirm=request.POST.get("confirm", ""), actor=request.user)
        except service.CompanyError as problem:
            messages.error(request, str(problem))
            return redirect("platform-company", store_id=store.pk)
        messages.success(request, f"Perusahaan {name} dihapus.")
        return redirect("platform-companies")
    elif section == "paid_period":
        from apps.billing import platform_subscriptions as subscriptions
        post = request.POST
        try:
            bill = subscriptions.record_paid_period(store, plan_code=post.get("plan", ""), start=post.get("start", ""),
                months=12 if post.get("months") == "12" else 1, amount=post.get("amount", ""),
                reference=post.get("reference", ""), auto_renew=post.get("auto_renew") == "1", actor=request.user)
        except subscriptions.SubscriptionError as problem:
            messages.error(request, str(problem))
        else:
            messages.success(request, f"Pembayaran dicatat. {store.name} berlangganan {bill.plan.name} "
                f"{tgl(bill.period_start)} – {tgl(bill.period_end)}.")
        return redirect(f"{reverse('platform-company', args=[store.pk])}#tagihan")
    elif section in ("bill_next", "paid_transfer"):
        from apps.billing import platform_subscriptions as subscriptions
        try:
            if section == "bill_next":
                bill = subscriptions.bill_next(store, actor=request.user)
                messages.success(request, f"Tagihan Rp{bill.amount:,.0f} dibuat; jatuh tempo "
                    f"{tgl(bill.due_at)}.".replace(",", "."))
            else:
                bill = subscriptions.record_transfer(store, request.POST.get("invoice", ""),
                    reference=request.POST.get("reference", ""), actor=request.user)
                messages.success(request, f"Pembayaran transfer dicatat. {store.name} aktif sampai "
                    f"{tgl(bill.period_end)}.")
        except (subscriptions.SubscriptionError, ValueError, ValidationError) as problem:
            messages.error(request, "Tagihan tidak ditemukan." if isinstance(problem, ValidationError) else str(problem))
        return redirect(f"{reverse('platform-company', args=[store.pk])}#tagihan")
    elif request.method == "POST" and section == "subscription":
        from apps.billing import platform_subscriptions as subscriptions
        post = request.POST
        try:
            subscriptions.update_subscription(store, plan_code=post.get("plan", ""),
                period_end=post.get("period_end", ""), auto_renew=post.get("auto_renew") == "1",
                renew_months=12 if post.get("renew_months") == "12" else 1,
                extra_outlets=post.get("extra_outlets", "0"), actor=request.user)
        except subscriptions.SubscriptionError as problem:
            sub_error = str(problem)
        else:
            messages.success(request, "Langganan disimpan.")
            return redirect("platform-company", store_id=store.pk)
    elif request.method == "POST" and section in ("", "company"):
        post = request.POST
        try:
            service.update_company(store, name=post.get("name", ""), support_email=post.get("support_email", ""),
                support_phone=post.get("support_phone", ""), legal_name=post.get("legal_name", ""),
                npwp=post.get("npwp", ""), address=post.get("address", ""),
                taxpayer_type=post.get("taxpayer_type", "company"), is_pkp=post.get("is_pkp") == "1",
                trial_end=post.get("trial_end", "") if owner_only else (
                    timezone.localtime(store.trial_ends_at).date().isoformat() if store.trial_ends_at else ""),
                actor=request.user)
        except service.CompanyError as problem:
            error = str(problem)
        else:
            messages.success(request, "Data perusahaan disimpan.")
            return redirect("platform-company", store_id=store.pk)
    from apps.billing import platform_subscriptions as subscriptions
    from apps.billing.models import Plan

    from . import trial
    store = Store.objects.select_related("owner", "organization").get(pk=store.pk)
    subscription = getattr(store, "subscription", None)
    current = subscription.plan if subscription else None
    plans = list(Plan.objects.order_by("sort_order", "price_monthly"))
    used = subscriptions.usage(store)
    cards = [{"plan": plan, "way": subscriptions.direction(current, plan),
        "impacts": subscriptions.impacts(store, plan, used)} for plan in plans + [None]]
    from . import client_health, partner_access
    state = trial.trial_state(store)
    status_key, status_label = service.status(store, state)
    health = client_health.build(store)
    found = client_health.checks(store, timezone.localdate()) if request.GET.get("kontrol") == "1" else None
    return render(request, "platform/company.html", {"store": store, "error": error, "sub_error": sub_error,
        "active": "companies", "plan_cards": cards, "usage": used, "status_key": status_key,
        "status_label": status_label, "records": service.records(store),
        "subscription": subscription, "plans": plans, "sub_invoices": subscriptions.invoices(store),
        "renewal_days": settings.RENEWAL_NOTICE_DAYS,
        "logs": store.platform_logs.all()[:15],
        **_api_state(store),
        "profile": TaxProfile.objects.filter(store=store).first() or TaxProfile(store=store), "trial": state,
        "staff": StoreStaff.objects.filter(store=store).select_related("user").order_by("user__username"),
        "doc_credits": _doc_credits(store),
        "health": health, "checks_found": found, "user_error": user_error, "invite": invite,
        "staff_roles": StoreStaff._meta.get_field("role").choices,
        "partner_row": StoreStaff.objects.filter(store=store, user=request.user).first(),
        "partner_roles": partner_access.ACCESS_KINDS, "is_owner_self": store.owner_id == request.user.pk,
        "owner_only": owner_only, "resellers": resellers.ResellerPartner.objects.all() if owner_only else [],
        "post": request.POST if (error or sub_error) else None})


def _doc_credits(store):
    from apps.billing import credits as doc_credits
    return {"summary": doc_credits.summary(store), "history": doc_credits.history(store, 10)}


# What a reseller partner may do on its client's page; everything else (plans, bills, trials, switching off,
# deleting, the API, the data export, assigning a partner) is the platform owner's.
RESELLER_SECTIONS = ("", "company", "partner_open", "partner_close", "add_user")


def _api_state(store):
    from apps.api.models import ApiAccess, ApiKey
    row = ApiAccess.objects.filter(store=store).select_related("changed_by").first()
    live = [key for key in ApiKey.objects.filter(store=store, revoked_at__isnull=True) if not key.expired]
    return {"api_access": bool(row and row.enabled), "api_access_row": row, "api_live_keys": len(live)}


@login_required(login_url="/login/")
def platform_settings(request):
    """/platform/settings/: the sales contact shown when a trial ends, and the default trial length."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    from .models import PlatformSettings

    if not request.user.is_superuser:
        messages.error(request, "Pengaturan platform hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    conf, error = PlatformSettings.get(), ""
    if request.method == "POST":
        email, days = request.POST.get("sales_email", "").strip(), request.POST.get("default_trial_days", "").strip()
        try:
            if email:
                validate_email(email)
            if days and not days.isdigit():
                raise ValidationError("x")
        except ValidationError:
            error = "Periksa email sales dan lama uji coba (angka hari)."
        else:
            from . import platform_log
            old = {"whatsapp_sales": conf.sales_whatsapp, "email_sales": conf.sales_email,
                "uji_coba_bawaan": conf.default_trial_days or ""}
            conf.sales_whatsapp = request.POST.get("sales_whatsapp", "").strip()[:30]
            conf.sales_email = email
            conf.default_trial_days = int(days) if days else None
            conf.save()
            changes = platform_log.diff(old, {"whatsapp_sales": conf.sales_whatsapp, "email_sales": conf.sales_email,
                "uji_coba_bawaan": conf.default_trial_days or ""})
            if changes:
                platform_log.log(request.user, "settings.updated", "PlatformSettings", "Pengaturan platform", changes)
            messages.success(request, "Pengaturan platform disimpan.")
            return redirect("platform-settings")
    return render(request, "platform/settings.html", {"conf": conf, "error": error})


@login_required(login_url="/login/")
def platform_companies(request):
    """/platform/companies/: every company with its trial, and the trial buttons."""
    from . import resellers, trial
    if not resellers.is_console(request.user):
        messages.error(request, "Halaman perusahaan hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    from django.db.models import Q

    from apps.billing.models import Plan
    from apps.tax.models import TaxProfile

    from . import platform_companies as service

    if request.method == "POST" and not request.user.is_superuser:
        messages.error(request, "Uji coba dan status perusahaan diatur oleh pemilik platform.")
        return redirect("platform-companies")
    if request.method == "POST":
        action = request.POST.get("action", "")
        company = Store.objects.filter(pk=request.POST.get("store") or 0).first()
        if action in ("activate", "deactivate") and company is not None:
            service.set_active(company, action == "activate", request.user)
            messages.success(request, f"{company.name} {'diaktifkan' if action == 'activate' else 'dinonaktifkan'}.")
        else:
            _trial_action(request)
        back = request.POST.get("next", "")
        if back == "home":
            return redirect("platform-home")
        if back == "company" and company is not None:
            return redirect("platform-company", store_id=company.pk)
        return redirect("platform-companies")
    query = request.GET.get("q", "").strip()
    companies = resellers.companies(request.user).select_related("owner", "organization", "subscription__plan",
        "reseller").order_by("-id")
    if query:
        legal = TaxProfile.objects.filter(legal_name__icontains=query).values("store_id")
        companies = companies.filter(Q(name__icontains=query) | Q(slug__icontains=query)
            | Q(owner__username__icontains=query) | Q(owner__email__icontains=query) | Q(pk__in=legal))
    plan = request.GET.get("plan", "").strip()
    if plan == "-":
        companies = companies.filter(subscription__isnull=True)
    elif plan:
        companies = companies.filter(subscription__plan__code=plan)
    reseller_code = request.GET.get("partner", "").strip() if request.user.is_superuser else ""
    if reseller_code == "-":
        companies = companies.filter(reseller__isnull=True)
    elif reseller_code:
        companies = companies.filter(reseller__code=reseller_code)
    legal_names = dict(TaxProfile.objects.values_list("store_id", "legal_name"))
    rows = []
    for company in companies[:500]:
        company.trial = trial.trial_state(company)
        company.status_key, company.status_label = service.status(company, company.trial)
        company.legal = legal_names.get(company.pk, "")
        if company.legal == company.name:
            company.legal = ""
        rows.append(company)
    counts = {key: 0 for key, _ in service.STATUSES}
    for company in rows:
        counts[company.status_key] += 1
    status = request.GET.get("status", "").strip()
    if status:
        rows = [company for company in rows if company.status_key == status]
    plans = list(Plan.objects.order_by("sort_order", "price_monthly"))
    plan_name = "tanpa paket" if plan == "-" else next((p.name for p in plans if p.code == plan), plan)
    from . import client_health
    rows = rows[:200]
    health = client_health.overview(rows, request.user)
    for company in rows:
        company.health = health[company.pk]
    return render(request, "platform/companies.html", {"companies": rows, "q": query, "plan": plan,
        "plan_name": plan_name, "status": status, "plans": plans, "total": sum(counts.values()),
        "status_counts": [(key, label, counts[key]) for key, label in service.STATUSES], "active": "companies",
        "partner_code": reseller_code, "resellers": resellers.ResellerPartner.objects.all()
            if request.user.is_superuser else []})


@login_required(login_url="/login/")
def platform_home(request):
    """/platform/: the partner's overview of every company, plan and trial."""
    from . import platform_dashboard, resellers
    if not resellers.is_console(request.user):
        messages.error(request, "Konsol partner hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    partner = resellers.partner_of(request.user)
    demos = resellers.companies(request.user).filter(is_demo=True).order_by("-created_at")[:10]
    if partner is not None:
        return render(request, "platform/home.html", {"d": platform_dashboard.build(request.user, reseller=partner),
            "active": "home", "reseller": partner, "commission": resellers.summary(partner), "demos": demos})
    from apps.integrations import mail_health

    from . import error_watch
    return render(request, "platform/home.html", {"d": platform_dashboard.build(request.user), "active": "home",
        "errors_open": error_watch.open_count(), "loops_stopped": len(error_watch.stopped_loops()), "demos": demos,
        "mail": mail_health.state()})


@login_required(login_url="/login/")
def platform_demo(request):
    """POST /platform/demo/: make a demo company (``demo_company.build``) for a sales call and open it with the
    partner's logged Akses partner, as a reseller's own client when a reseller makes it."""
    from django.http import HttpResponseNotAllowed

    from . import demo_company, partner_access, platform_log, resellers
    if not resellers.is_console(request.user):
        messages.error(request, "Perusahaan demo hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    name = " ".join(request.POST.get("name", "").split())[:60] or "Demo Sport"
    try:
        store = demo_company.build(name=name, actor=request.user, reseller=resellers.partner_of(request.user))
    except demo_company.DemoError as problem:
        messages.error(request, str(problem))
        return redirect("platform-home")
    partner_access.open_access(store, request.user, "admin", "Perusahaan demo untuk calon klien")
    platform_log.log(request.user, "company.demo_built", "store", store.name, store=store)
    messages.success(request, f"Perusahaan demo {store.name} siap. Data contoh 75 hari terakhir sudah terisi.")
    return redirect(f"{reverse('merchant-dashboard')}?store={store.pk}")


@login_required(login_url="/login/")
def platform_renewals(request):
    """/platform/masa-aktif/: companies whose paid period or trial ends within 30 days or has ended, with what
    renewing each one waits on (``renewal_watch``)."""
    from . import renewal_watch, resellers
    if not resellers.is_console(request.user):
        messages.error(request, "Halaman masa aktif hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    state = request.GET.get("status", "")
    state = state if state in dict(renewal_watch.STATES) else ""
    found = renewal_watch.rows()
    if not request.user.is_superuser:
        mine = set(resellers.companies(request.user).values_list("pk", flat=True))
        found = [row for row in found if row["store"].pk in mine]
    return render(request, "platform/renewals.html", {"active": "renewals", "rows": [r for r in found if not state
        or r["state"] == state], "counts": renewal_watch.counts(found), "states": renewal_watch.STATES,
        "state": state, "total": len(found), "window": renewal_watch.WINDOW_DAYS})


def platform_plans(request):
    """/platform/plans/: every plan with its price; add, edit or delete one."""
    from django.db.models import Count

    from apps.billing.models import Plan, Subscription

    if not request.user.is_superuser:
        messages.error(request, "Halaman paket hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    if request.method == "POST" and request.POST.get("action") == "delete":
        from apps.billing import platform_plans as service
        plan = Plan.objects.filter(pk=request.POST.get("plan") or 0).first()
        try:
            if plan is None:
                raise service.PlanError("Paket tidak ditemukan.")
            messages.success(request, f"Paket {service.delete_plan(plan, request.user)} dihapus.")
        except service.PlanError as problem:
            messages.error(request, str(problem))
        return redirect("platform-plans")
    plans = list(Plan.objects.order_by("sort_order", "price_monthly"))
    counts = {row["plan_id"]: row["n"] for row in Subscription.objects.values("plan_id").annotate(
        n=Count("id"))}
    for plan in plans:
        plan.users = counts.get(plan.id, 0)
    return render(request, "platform/plans.html", {"plans": plans})


@login_required(login_url="/login/")
def platform_plan(request, plan_id=None):
    """/platform/plans/new/ and /platform/plans/<id>/: one plan's price, limits and features."""
    from django.shortcuts import get_object_or_404

    from apps.billing import platform_plans as service
    from apps.billing.models import Plan

    if not request.user.is_superuser:
        messages.error(request, "Halaman paket hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    plan = get_object_or_404(Plan, pk=plan_id) if plan_id else None
    error, post = "", None
    if request.method == "POST":
        post = request.POST
        try:
            saved = service.save_plan(plan, post, request.user)
        except service.PlanError as problem:
            error = str(problem)
        else:
            messages.success(request, f"Paket {saved.name} disimpan. Harga baru berlaku untuk tagihan berikutnya.")
            return redirect("platform-plans")
    return render(request, "platform/plan_form.html", {"plan": plan, "error": error, "post": post})


@login_required(login_url="/login/")
def platform_log_page(request):
    """/platform/log/: what the partner changed, from what to what."""
    from .models import PlatformLog

    if not request.user.is_superuser:
        messages.error(request, "Riwayat hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    query, kind = request.GET.get("q", "").strip(), request.GET.get("jenis", "").strip()
    entries = PlatformLog.objects.select_related("store")
    if kind:
        entries = entries.filter(action__startswith=kind + ".")
    if query:
        from django.db.models import Q
        entries = entries.filter(Q(target_label__icontains=query) | Q(actor_name__icontains=query)
            | Q(action__icontains=query))
    return render(request, "platform/log.html", {"entries": entries[:300], "q": query, "kind": kind,
        "kinds": [("plan", "Paket & harga"), ("subscription", "Langganan"), ("store", "Perusahaan"),
            ("company", "Data perusahaan"), ("trial", "Uji coba"), ("user", "Pengguna"), ("settings", "Pengaturan")]})


def _masked(secret):
    return f"tersimpan · …{secret[-4:]}" if len(secret) > 8 else ("tersimpan" if secret else "")


@login_required(login_url="/login/")
def platform_integrations(request):
    """/platform/integrasi/: the platform's own marketplace partner apps (Shopee Open Platform, TikTok Shop
    Partner Center), one per platform for every company. Secrets are stored encrypted and never shown again;
    an empty secret box keeps what is saved. Each company then connects its own shop on its channel page."""
    from django.urls import reverse

    from apps.channels import partner_keys, shopee_api
    from apps.integrations.http import ProviderError

    from . import platform_log
    from .models import PlatformSettings

    if not request.user.is_superuser:
        messages.error(request, "Integrasi platform hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    conf, error = PlatformSettings.get(), ""
    if request.method == "POST":
        section, post = request.POST.get("section", ""), request.POST
        if section == "shopee_test":
            try:
                shops = shopee_api.check_keys(partner_keys.shopee())
            except (ProviderError, shopee_api.ChannelNotReady) as exc:
                messages.error(request, f"Shopee menolak kunci ini: {exc}")
            else:
                messages.success(request, f"Kunci Shopee diterima. Toko yang sudah memberi izin: {shops}.")
            return redirect("platform-integrations")
        if section == "shopee":
            partner_id, key = post.get("shopee_partner_id", "").strip(), post.get("shopee_partner_key", "").strip()
            if post.get("clear"):
                conf.shopee_partner_id, conf.shopee_partner_key, conf.shopee_live = "", "", False
                change = "dihapus"
            elif partner_id and not partner_id.isdigit():
                error = "Partner ID Shopee berupa angka."
            elif partner_id and not (key or conf.encrypted_shopee_partner_key):
                error = "Isi juga Partner key Shopee."
            else:
                conf.shopee_partner_id, conf.shopee_live = partner_id, bool(post.get("shopee_live"))
                if key:
                    conf.shopee_partner_key = key
                change = "diubah"
            if not error:
                conf.save()
                platform_log.log(request.user, "integration.shopee", "PlatformSettings", "Kunci partner Shopee",
                    {"shopee": ["", f"{change} · {'live' if conf.shopee_live else 'sandbox'}"]})
                messages.success(request, "Kunci Shopee disimpan.")
                return redirect("platform-integrations")
        elif section == "tiktok":
            app_key, secret = post.get("tiktok_app_key", "").strip(), post.get("tiktok_app_secret", "").strip()
            if post.get("clear"):
                conf.tiktok_app_key, conf.tiktok_app_secret, conf.tiktok_service_id = "", "", ""
                change = "dihapus"
            elif app_key and not (secret or conf.encrypted_tiktok_app_secret):
                error = "Isi juga App secret TikTok Shop."
            else:
                conf.tiktok_app_key = app_key[:60]
                conf.tiktok_service_id = post.get("tiktok_service_id", "").strip()[:60]
                if secret:
                    conf.tiktok_app_secret = secret
                change = "diubah"
            if not error:
                conf.save()
                platform_log.log(request.user, "integration.tiktok", "PlatformSettings", "Kunci TikTok Shop",
                    {"tiktok": ["", change]})
                messages.success(request, "Kunci TikTok Shop disimpan.")
                return redirect("platform-integrations")
        elif section == "textract":
            access, secret = post.get("textract_access_key", "").strip(), post.get("textract_secret", "").strip()
            if post.get("clear"):
                conf.textract_access_key, conf.textract_secret, conf.textract_region = "", "", ""
                change = "dihapus"
            elif access and not (secret or conf.encrypted_textract_secret):
                error = "Isi juga Secret access key AWS."
            else:
                conf.textract_access_key = access[:40]
                conf.textract_region = post.get("textract_region", "").strip()[:30]
                if secret:
                    conf.textract_secret = secret
                change = "diubah"
            if not error:
                conf.save()
                platform_log.log(request.user, "integration.textract", "PlatformSettings", "AWS Textract",
                    {"textract": ["", change]})
                messages.success(request, "Pengaturan AWS Textract disimpan.")
                return redirect("platform-integrations")
        elif section == "brick":
            client_id, secret = post.get("brick_client_id", "").strip(), post.get("brick_client_secret", "").strip()
            if post.get("clear"):
                conf.brick_client_id, conf.brick_client_secret, conf.brick_live = "", "", False
                change = "dihapus"
            elif client_id and not (secret or conf.encrypted_brick_client_secret):
                error = "Isi juga Client secret Brick."
            else:
                conf.brick_client_id, conf.brick_live = client_id[:80], bool(post.get("brick_live"))
                if secret:
                    conf.brick_client_secret = secret
                change = "diubah"
            if not error:
                conf.save()
                platform_log.log(request.user, "integration.brick", "PlatformSettings", "Kunci Brick",
                    {"brick": ["", f"{change} · {'live' if conf.brick_live else 'sandbox'}"]})
                messages.success(request, "Kunci Brick disimpan.")
                return redirect("platform-integrations")
    from apps.channels.models import SalesChannel
    connected = {row["platform"]: row["n"] for row in SalesChannel.objects.filter(connection="api").values(
        "platform").annotate(n=models.Count("id"))}
    return render(request, "platform/integrations.html", {"conf": conf, "error": error,
        "shopee": partner_keys.shopee(), "tiktok": partner_keys.tiktok(), "brick": partner_keys.brick(),
        "brick_secret_shown": _masked(conf.brick_client_secret),
        "textract": partner_keys.textract(), "textract_secret_shown": _masked(conf.textract_secret),
        "brick_callback": settings.PUBLIC_BASE_URL + reverse("merchant-bank-feed-callback"),
        "shopee_key_shown": _masked(conf.shopee_partner_key),
        "tiktok_secret_shown": _masked(conf.tiktok_app_secret),
        "shopee_callback": settings.PUBLIC_BASE_URL + reverse("merchant-shopee-callback"),
        "tiktok_callback": settings.PUBLIC_BASE_URL + reverse("merchant-tiktok-callback"),
        "connected": connected, "post": request.POST if error else None})
