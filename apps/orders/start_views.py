"""Mulai di sini (``start_guide.py``): the step-by-step setup tutorial for a new company."""
from django.contrib.auth.decorators import login_required
from django.shortcuts import render

from . import start_guide


@login_required(login_url="/login/")
def merchant_start_guide(request):
    from .views import _merchant_context, _staff_store

    store = _staff_store(request)
    steps = start_guide.steps(request, store)
    required = [s for s in steps if not s.optional]
    done = sum(1 for s in required if s.done)
    upcoming = next((s for s in steps if not s.done and not s.optional), None) or next(
        (s for s in steps if not s.done), None)
    return render(request, "merchant/start_guide.html", _merchant_context(request, store, steps=steps,
        done=done, required=len(required), pct=round(done * 100 / max(len(required), 1)), upcoming=upcoming,
        faq=start_guide.FAQ, tours=start_guide.TOURS))
