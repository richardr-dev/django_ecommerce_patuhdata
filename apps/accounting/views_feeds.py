"""Mutasi otomatis: link a bank account through Brick, sync now, disconnect (``bank_feeds.py``)."""
import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.orders.views import _require_roles, _staff_store
from apps.shops.permissions import roles

from . import bank_feeds
from .models import BankAccount, BankFeed


@login_required(login_url="/login/")
@require_POST
def merchant_bank_feed(request, account_id):
    store = _staff_store(request)
    _require_roles(request, store, roles("books.edit"))
    account = get_object_or_404(BankAccount, pk=account_id, store=store)
    back = redirect("merchant-bank-account", account_id=account.pk)
    action = request.POST.get("action")
    try:
        if action == "connect":
            callback = request.build_absolute_uri(reverse("merchant-bank-feed-callback"))
            return redirect(bank_feeds.connect_url(store, account, callback))
        feed = BankFeed.objects.filter(bank_account=account).first()
        if feed is None:
            raise bank_feeds.FeedError("Rekening ini belum terhubung.")
        if action == "sync":
            added, matched = bank_feeds.sync(feed, actor=request.user)
            messages.success(request, f"{added} mutasi baru, {matched} langsung cocok dengan buku." if added
                else "Tidak ada mutasi baru.")
        elif action == "disconnect":
            bank_feeds.disconnect(feed, actor=request.user)
            messages.success(request, "Mutasi otomatis diputus. Mutasi yang sudah masuk tetap ada.")
    except bank_feeds.FeedError as error:
        messages.error(request, str(error))
    return back


@csrf_exempt
def merchant_bank_feed_callback(request):
    """Brick's widget comes back here with the user access token and our signed state. The state (signed, one
    hour) names the company and account, so the token is never stored on an account the person did not start
    linking."""
    data = request.GET.dict()
    if request.content_type == "application/json":
        try:
            body = json.loads(request.body or b"{}")
            data.update(body if isinstance(body, dict) else {})
        except ValueError:
            pass
    else:
        data.update(request.POST.dict())
    try:
        state = bank_feeds.read_state(data.get("state"))
        account = BankAccount.objects.select_related("store").get(pk=state["b"], store_id=state["s"])
        token = data.get("user_access_token") or data.get("accessToken") or data.get("access_token") \
            or data.get("token")
        feed = bank_feeds.connect(account.store, account, token,
            actor=request.user if request.user.is_authenticated else None)
        try:
            added, _ = bank_feeds.sync(feed)
            messages.success(request, f"Rekening terhubung. {added} mutasi 30 hari terakhir masuk.")
        except bank_feeds.FeedError as error:
            messages.warning(request, f"Rekening terhubung, tetapi sinkron pertama gagal: {error}")
    except (bank_feeds.FeedError, BankAccount.DoesNotExist) as error:
        messages.error(request, str(error) or "Rekening tidak ditemukan.")
        return redirect("merchant-bank-accounts")
    return redirect("merchant-bank-account", account_id=account.pk)
