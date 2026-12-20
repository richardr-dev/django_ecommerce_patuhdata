"""Konsol partner › Partner (the platform owner manages reseller partners) and › Komisi saya (a partner's own
clients and commission). Service: ``resellers.py``."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from . import resellers
from .models import ResellerPartner

FIELDS = ("name", "code", "commission_pct", "contact_name", "email", "phone", "bank_account", "notes")


def _save(request, partner=None):
    post = request.POST
    return resellers.save_partner(partner=partner, **{name: post.get(name, "") for name in FIELDS},
        is_active=post.get("is_active", "1" if partner is None else "") == "1", actor=request.user)


@login_required(login_url="/login/")
def platform_resellers(request):
    """/platform/partner/: every reseller partner with its clients and commission; add one."""
    if resellers.partner_of(request.user) is not None:
        return redirect("platform-commission")
    if not request.user.is_superuser:
        messages.error(request, "Halaman partner hanya untuk pemilik platform.")
        return redirect("merchant-dashboard")
    error = ""
    if request.method == "POST":
        try:
            partner = _save(request)
        except resellers.ResellerError as problem:
            error = str(problem)
        else:
            messages.success(request, f"Partner {partner.name} dibuat. Tambahkan orangnya agar bisa masuk Konsol.")
            return redirect("platform-reseller", partner_id=partner.pk)
    partners = list(ResellerPartner.objects.annotate(n_clients=Count("clients"),
        n_active=Count("clients", filter=Q(clients__is_active=True)), n_members=Count("members", distinct=True)))
    for partner in partners:
        partner.sum = resellers.summary(partner)
    return render(request, "platform/resellers.html", {"active": "resellers", "partners": partners, "error": error,
        "post": request.POST if error else None})


@login_required(login_url="/login/")
def platform_reseller(request, partner_id):
    """/platform/partner/<id>/: edit, people with a Konsol login, clients, commission per month and payouts."""
    if not request.user.is_superuser:
        messages.error(request, "Halaman partner hanya untuk pemilik platform.")
        return redirect("platform-commission" if resellers.partner_of(request.user) else "merchant-dashboard")
    partner = get_object_or_404(ResellerPartner, pk=partner_id)
    error, invite = "", None
    action = request.POST.get("action", "") if request.method == "POST" else ""
    back = reverse("platform-reseller", args=[partner.pk])
    try:
        if action == "save":
            _save(request, partner)
            messages.success(request, "Data partner disimpan.")
            return redirect(back)
        if action == "member_add":
            user, created, link = resellers.add_member(partner, name=request.POST.get("name", ""),
                contact=request.POST.get("contact", ""), actor=request.user)
            from .install_views import _email_invite
            invite = {"user": user, "created": created, "link": link,
                "emailed": _email_invite(user, link) if link else False}
        elif action == "member_remove":
            resellers.remove_member(partner, request.POST.get("user") or 0, actor=request.user)
            messages.success(request, "Akses Konsol orang itu dicabut.")
            return redirect(f"{back}#orang")
        elif action == "payout":
            payout = resellers.record_payout(partner, month=request.POST.get("month", ""),
                amount=request.POST.get("amount", ""), reference=request.POST.get("reference", ""),
                actor=request.user)
            messages.success(request, f"Komisi {payout.month:%m/%Y} dicatat dibayar.")
            return redirect(f"{back}#komisi")
    except resellers.ResellerError as problem:
        error = str(problem)
    return render(request, "platform/reseller.html", _context(partner, request, error=error, invite=invite,
        can_edit=True))


@login_required(login_url="/login/")
def platform_commission(request):
    """/platform/komisi/: a reseller partner's own clients, paid bills and commission (reads only)."""
    partner = resellers.partner_of(request.user)
    if partner is None:
        return redirect("platform-resellers" if request.user.is_superuser else "merchant-dashboard")
    return render(request, "platform/reseller.html", _context(partner, request, can_edit=False))


def _context(partner, request, **extra):
    from . import platform_companies, trial
    clients = list(partner.clients.select_related("owner", "subscription__plan").order_by("name"))
    for company in clients:
        company.trial = trial.trial_state(company)
        company.status_key, company.status_label = platform_companies.status(company, company.trial)
    month = request.GET.get("bulan", "")
    summary = resellers.summary(partner)
    picked = next((row for row in summary["months"] if row["month"].strftime("%Y-%m") == month), summary["months"][0])
    bills = list(resellers.paid_bills(partner, picked["month"]))
    for bill in bills:
        bill.commission = resellers.commission_of(partner, bill.amount)
    return {"active": "resellers" if extra.get("can_edit") else "commission", "partner": partner, "clients": clients,
        "sum": summary, "picked": picked, "bills": bills,
        "members": partner.members.select_related("user").order_by("user__first_name"), **extra}
