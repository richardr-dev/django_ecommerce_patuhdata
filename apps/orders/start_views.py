"""Mulai di sini (``start_guide.py``): the step-by-step setup tutorial for a new company."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse

from apps.shops.permissions import can

from . import start_guide


@login_required(login_url="/login/")
def merchant_start_guide(request):
    from .views import _merchant_context, _staff_store

    store = _staff_store(request)
    may_set = can(request.user, store, "settings.manage")
    if request.method == "POST" and request.POST.get("action") == "ways":
        if not may_set:
            raise PermissionDenied
        ways = start_guide.set_ways(store, request.user, request.POST.getlist("way"))
        messages.success(request, "Panduan disesuaikan dengan cara berjualan Anda." if ways
                         else "Pilihan dikosongkan: panduan menampilkan semua langkah.")
        return redirect("merchant-start-guide")
    if request.method == "POST" and request.POST.get("action") == "practice":
        if not may_set:
            raise PermissionDenied
        from apps.shops.demo_company import DemoError
        try:
            practice, made = start_guide.open_practice(store, request.user)
        except DemoError as problem:
            messages.error(request, str(problem))
            return redirect("merchant-start-guide")
        request.session["merchant_store_id"] = practice.pk
        messages.success(request, ("Perusahaan latihan siap dengan data contoh 75 hari. " if made else "")
                         + f"Kembali ke {store.name} lewat pilihan perusahaan di atas.")
        return redirect(f"{reverse('merchant-dashboard')}?store={practice.pk}")
    steps = start_guide.steps(request, store)
    required = [s for s in steps if not s.optional]
    done = sum(1 for s in required if s.done)
    upcoming = next((s for s in steps if not s.done and not s.optional), None) or next(
        (s for s in steps if not s.done), None)
    return render(request, "merchant/start_guide.html", _merchant_context(request, store, steps=steps,
        done=done, required=len(required), pct=round(done * 100 / max(len(required), 1)), upcoming=upcoming,
        faq=start_guide.FAQ, tours=start_guide.TOURS, ways=start_guide.WAYS,
        chosen=set(store.selling_ways or []), may_set_ways=may_set,
        practice=None if store.is_demo else start_guide.practice_company(request.user),
        ways_label=", ".join(label for key, label, _ in start_guide.WAYS if key in (store.selling_ways or []))))


@login_required(login_url="/login/")
def merchant_help(request):
    """The top bar's Bantuan panel for the page at ``?path=`` (``page_help.build``)."""
    from . import page_help
    from .views import _staff_store

    store = _staff_store(request)
    path = str(request.GET.get("path") or "")[:300]
    if not path.startswith("/"):
        path = "/"
    return render(request, "merchant/_help_panel.html", {"help": page_help.build(request, store, path),
        "merchant_store": store, "tour_new": False})


@login_required(login_url="/login/")
def merchant_setup_widget(request):
    """The floating "Siapkan perusahaan" checklist, fetched after the page (empty when it should not show)."""
    from django.http import HttpResponse

    from apps.shops.permissions import role_of

    from .views import _staff_store

    store = _staff_store(request)
    widget = start_guide.setup_widget(request, store, role_of(request.user, store))
    if widget is None:
        return HttpResponse("")
    return render(request, "merchant/_setup_widget.html", {"w": widget})
