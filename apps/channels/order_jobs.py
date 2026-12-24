"""Large order files are imported by the worker in parts.

An order takes about 0,1–0,3 s to import (order, stock, invoice, payment, journal) and a web request may last
60 s, so a file above ``DIRECT_LIMIT`` orders is queued as an ``OrderImportJob`` and the person sees a page that
follows it. The worker (``process_outbox`` step ``order_imports``) imports ``CHUNK`` orders at a time into one
``ImportBatch``, saving its place after each part, for about ``seconds`` per run. Each order is its own
transaction and is imported once (``ChannelOrder`` is unique), so a job that stopped is taken over by the next
run (``STALE_AFTER``) or finished by uploading the same file again."""
import time
from datetime import datetime, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .adapters import MarketplaceOrder, OrderLine
from .models import OrderImportJob

DIRECT_LIMIT = 150     # orders imported inside the request; above this the file goes to the worker
CHUNK = 50
STALE_AFTER = 180      # seconds without progress before another worker run takes a running job over


def _encode(order):
    def value(v):
        if isinstance(v, Decimal):
            return {"$d": str(v)}
        if isinstance(v, datetime):
            return {"$t": v.isoformat()}
        return v
    data = {name: value(getattr(order, name)) for name in MarketplaceOrder.__dataclass_fields__ if name != "lines"}
    data["lines"] = [{name: value(getattr(line, name)) for name in OrderLine.__dataclass_fields__}
        for line in order.lines]
    return data


def _decode(data):
    def value(v):
        if isinstance(v, dict) and "$d" in v:
            return Decimal(v["$d"])
        if isinstance(v, dict) and "$t" in v:
            return datetime.fromisoformat(v["$t"])
        return v
    fields = {name: value(v) for name, v in data.items() if name != "lines"}
    fields["lines"] = [OrderLine(**{name: value(v) for name, v in line.items()}) for line in data["lines"]]
    return MarketplaceOrder(**fields)


def queue(channel, orders, *, file_name, actor, options):
    """One job for one file. ``options`` are ``import_orders``' keyword choices (JSON-safe)."""
    return OrderImportJob.objects.create(store=channel.store, channel=channel, created_by=actor,
        file_name=file_name[:255], orders=[_encode(order) for order in orders], options=options,
        total=len(orders))


def run_jobs(*, seconds=45):
    """Worker step: carry queued jobs (and jobs a stopped worker left behind) forward for about ``seconds``."""
    deadline = time.monotonic() + seconds
    stale = timezone.now() - timedelta(seconds=STALE_AFTER)
    done = 0
    for job_id in OrderImportJob.objects.filter(Q(status=OrderImportJob.QUEUED)
            | Q(status=OrderImportJob.RUNNING, updated_at__lt=stale)).values_list("pk", flat=True):
        if time.monotonic() >= deadline:
            break
        with transaction.atomic():
            job = OrderImportJob.objects.select_for_update(skip_locked=True).filter(pk=job_id).first()
            if job is None or not job.running:
                continue
            job.status = OrderImportJob.RUNNING
            job.save(update_fields=["status", "updated_at"])
        run_job(job, deadline)
        done += 1
    return done


def run_job(job, deadline=None):
    """Import the job's orders from where it stopped until done or ``deadline`` (``time.monotonic``)."""
    from apps.shops.models import AuditLog

    from .models import ImportBatch
    from .services import import_orders
    options = dict(job.options)
    skipped = options.pop("skipped", 0)
    if options.get("states") is not None:
        options["states"] = set(options["states"])
    summary = dict(job.summary)
    try:
        while job.position < job.total:
            if deadline is not None and time.monotonic() >= deadline:
                # Out of time: back in the queue so the next worker pass carries on at once (left "running", it
                # waited STALE_AFTER before being taken over and a large file crawled).
                job.status = OrderImportJob.QUEUED
                job.save(update_fields=["status", "updated_at"])
                return job
            part = [_decode(data) for data in job.orders[job.position:job.position + CHUNK]]
            summary = import_orders(job.channel, part, file_name=job.file_name, imported_by=job.created_by,
                skipped=skipped, batch=job.batch, summary=summary, **options)
            if job.batch_id is None:
                job.batch = ImportBatch.objects.get(pk=summary["batch_id"])
            job.position = min(job.total, job.position + CHUNK)
            job.summary = summary
            job.save(update_fields=["position", "summary", "batch", "updated_at"])
    except Exception as error:  # noqa: BLE001 - the job stops with the reason shown; what was imported stays
        # The orders (buyers' names and addresses) are not kept: uploading the file again finishes the import.
        job.status, job.error, job.finished_at, job.orders = OrderImportJob.FAILED, str(error)[:1000], timezone.now(), []
        job.save(update_fields=["status", "error", "finished_at", "orders", "updated_at"])
        return job
    job.status, job.finished_at = OrderImportJob.DONE, timezone.now()
    job.orders = []   # the file's content is not kept once imported
    job.save(update_fields=["status", "finished_at", "orders", "updated_at"])
    AuditLog.objects.create(store=job.store, actor=job.created_by, action="channel.orders_imported",
        object_type="SalesChannel", object_id=str(job.channel_id),
        details={"platform": job.channel.platform, "file": job.file_name, "created": summary.get("created", 0),
            "updated": summary.get("updated", 0), "errors": len(summary.get("errors", [])), "background": True})
    return job
