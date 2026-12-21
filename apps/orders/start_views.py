"""Mulai di sini (``start_guide.py``): the step-by-step setup tutorial for a new company."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render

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
    steps = start_guide.steps(request, store)
    required = [s for s in steps if not s.optional]
    done = sum(1 for s in required if s.done)
    upcoming = next((s for s in steps if not s.done and not s.optional), None) or next(
        (s for s in steps if not s.done), None)
    return render(request, "merchant/start_guide.html", _merchant_context(request, store, steps=steps,
        done=done, required=len(required), pct=round(done * 100 / max(len(required), 1)), upcoming=upcoming,
        faq=start_guide.FAQ, tours=start_guide.TOURS, ways=start_guide.WAYS,
        chosen=set(store.selling_ways or []), may_set_ways=may_set,
        ways_label=", ".join(label for key, label, _ in start_guide.WAYS if key in (store.selling_ways or []))))
