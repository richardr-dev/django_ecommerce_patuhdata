"""Mutasi otomatis: bank statement lines that arrive by themselves, through Brick (onebrick.io).

Brick is an Indonesian bank-data provider (BCA, Mandiri, BRI, BNI, and others through internet banking access the
account holder grants). One partner app serves every company: its client id and secret are typed by the platform
partner on Konsol partner › Integrasi (``partner_keys.brick``). A company links one bank account at a time:

1. "Hubungkan" asks Brick for a public token (``/v1/auth/token``, basic auth with the partner keys) and sends the
   person to Brick's widget, which asks for the bank login and returns to ``merchant-bank-feed-callback`` with the
   user access token and our signed state (company + bank account).
2. The token is stored encrypted on ``BankFeed``. The worker (``process_outbox`` step ``bank_feeds``, hourly) and the
   "Sinkron sekarang" button read ``/v1/transaction/list`` from three days before the last sync to today.
3. Every transaction becomes a statement line through ``bank.import_statement`` (the same mutation never twice) and
   ``bank.auto_match`` matches what has exactly one partner in the books. Nothing is booked by the feed itself.

``rows_from_brick`` reads Brick's JSON loosely (field names vary between Brick's API versions) and is the only place
that knows them. **Not yet run against Brick**: it needs the partner's Brick account, sandbox first.
"""
import base64
import datetime
from decimal import Decimal, InvalidOperation

from django.core import signing
from django.utils import timezone

from apps.integrations.http import ProviderError, request_json
from apps.shops.audit import log as audit_log

from .models import BankFeed

SALT = "bank-feed-connect"
BACKFILL_DAYS = 30
OVERLAP_DAYS = 3


class FeedError(ValueError):
    pass


def keys():
    from apps.channels.partner_keys import brick
    return brick()


def state_for(store, bank_account):
    return signing.dumps({"s": store.id, "b": bank_account.id}, salt=SALT)


def read_state(text):
    try:
        return signing.loads(text or "", salt=SALT, max_age=3600)
    except signing.BadSignature as error:
        raise FeedError("Tautan penghubung kedaluwarsa. Mulai lagi dari halaman rekening.") from error


def _public_token(conf):
    basic = base64.b64encode(f"{conf.client_id}:{conf.client_secret}".encode()).decode()
    data = request_json(f"{conf.host}/v1/auth/token", headers={"Authorization": f"Basic {basic}"})
    token = (data.get("data") or {}).get("access_token") or data.get("access_token")
    if not token:
        raise FeedError("Brick tidak memberi token. Periksa kunci partner di Konsol partner › Integrasi.")
    return token


def connect_url(store, bank_account, callback_url):
    """Brick's widget address for linking ``bank_account``."""
    conf = keys()
    if not conf.ready:
        raise FeedError("Mutasi otomatis belum tersedia: partner platform belum memasang kunci Brick.")
    try:
        token = _public_token(conf)
    except ProviderError as error:
        raise FeedError(f"Brick tidak bisa dihubungi: {error}") from error
    from urllib.parse import urlencode
    back = f"{callback_url}?{urlencode({'state': state_for(store, bank_account)})}"
    return f"{conf.widget}?{urlencode({'accessToken': token, 'redirect_url': back})}"


def connect(store, bank_account, token, *, actor=None):
    """Store the user access token Brick returned and run the first sync."""
    token = (token or "").strip()
    if not token:
        raise FeedError("Brick tidak mengembalikan token akses rekening.")
    feed, _ = BankFeed.objects.update_or_create(bank_account=bank_account, defaults={"store": store,
        "provider": "brick", "status": BankFeed.CONNECTED, "last_error": "", "connected_by": actor})
    feed.token = token
    feed.save(update_fields=["encrypted_token"])
    audit_log(store, actor, "bank_feed.connected", bank_account, provider="brick")
    return feed


def disconnect(feed, *, actor=None):
    feed.status, feed.encrypted_token = BankFeed.DISCONNECTED, ""
    feed.save(update_fields=["status", "encrypted_token"])
    audit_log(feed.store, actor, "bank_feed.disconnected", feed.bank_account)


def _first(record, *names):
    for name in names:
        value = record.get(name)
        if value not in (None, ""):
            return value
    return None


def rows_from_brick(payload):
    """Statement rows (``bank.import_statement``'s shape) from Brick's transaction list. Pending and failed
    transactions are left out; an amount without a direction takes its own sign."""
    records = payload.get("data") if isinstance(payload, dict) else payload
    if isinstance(records, dict):
        records = records.get("transactions") or records.get("data") or []
    rows = []
    for record in records or []:
        status = str(_first(record, "status", "transaction_status") or "").lower()
        if status in ("pending", "failed", "rejected", "cancelled"):
            continue
        raw_date = str(_first(record, "date", "transaction_date", "dateTimestamp", "created_at") or "")[:10]
        try:
            day = datetime.date.fromisoformat(raw_date)
        except ValueError:
            continue
        try:
            amount = Decimal(str(_first(record, "amount", "transaction_amount") or 0))
        except InvalidOperation:
            continue
        direction = str(_first(record, "direction", "type", "transaction_type", "flow") or "").lower()
        if direction in ("out", "debit", "db", "dr", "outgoing", "withdrawal"):
            amount = -abs(amount)
        elif direction in ("in", "credit", "cr", "incoming", "deposit"):
            amount = abs(amount)
        if not amount:
            continue
        balance = _first(record, "balance", "running_balance")
        rows.append({"date": day, "amount": amount,
            "description": str(_first(record, "description", "remark", "note", "category") or "")[:300],
            "reference": str(_first(record, "reference_id", "reference", "id") or "")[:120],
            "balance": Decimal(str(balance)) if balance not in (None, "") else None})
    return rows


def fetch(feed, since, until):
    conf = keys()
    if not conf.ready:
        raise FeedError("Kunci Brick tidak ada lagi di Konsol partner.")
    from urllib.parse import urlencode
    url = f"{conf.host}/v1/transaction/list?{urlencode({'from': since.isoformat(), 'to': until.isoformat()})}"
    return request_json(url, headers={"Authorization": f"Bearer {feed.token}"})


def sync(feed, *, today=None, actor=None):
    """Pull the account's new transactions into its statement and auto-match. Returns ``(added, matched)``.
    A provider failure is kept on the feed (shown on the page) and raised as ``FeedError``."""
    from . import bank
    today = today or timezone.localdate()
    if feed.status == BankFeed.DISCONNECTED or not feed.encrypted_token:
        raise FeedError("Rekening ini tidak terhubung.")
    since = (feed.synced_through - datetime.timedelta(days=OVERLAP_DAYS) if feed.synced_through
        else today - datetime.timedelta(days=BACKFILL_DAYS))
    try:
        rows = rows_from_brick(fetch(feed, since, today))
    except ProviderError as error:
        feed.status, feed.last_error = BankFeed.ERROR, str(error)[:300]
        feed.save(update_fields=["status", "last_error"])
        raise FeedError(f"Brick menolak: {error}") from error
    added, _ = bank.import_statement(feed.bank_account, rows)
    from .recon_engine import auto_reconcile
    matched = sum(auto_reconcile(feed.bank_account, actor=actor).values()) if added else 0
    feed.status, feed.last_error, feed.last_added = BankFeed.CONNECTED, "", added
    feed.last_synced_at, feed.synced_through = timezone.now(), today
    feed.save(update_fields=["status", "last_error", "last_added", "last_synced_at", "synced_through"])
    if added:
        audit_log(feed.store, actor, "bank_feed.synced", feed.bank_account, added=added, matched=matched)
    return added, matched


def sync_due(limit=50):
    """The worker step: every linked account, one at a time; a failing one does not stop the rest."""
    done = 0
    for feed in BankFeed.objects.exclude(status=BankFeed.DISCONNECTED).exclude(encrypted_token="").select_related(
            "bank_account", "store")[:limit]:
        try:
            sync(feed)
        except FeedError:
            continue
        done += 1
    return done
