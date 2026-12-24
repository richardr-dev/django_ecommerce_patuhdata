"""The files marketplace imports were read from: kept as uploaded, with the row every order came from.

``keep_orders`` / ``keep_income`` run once a file has been read, before anything is booked. The same content for the
same shop is one ``ImportedFile`` however often it is uploaded. ``sources`` answers "which file and row is this order
from". The files hold buyers' names and addresses: private storage, downloads logged, and ``remove`` deletes the
contents while the row numbers stay."""
import hashlib
import logging

from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import ImportedFile, ImportedRow

logger = logging.getLogger(__name__)


def keep_orders(channel, upload, orders, *, actor=None):
    dates = [timezone.localtime(o.placed_at).date() for o in orders if o.placed_at]
    return _keep(channel, upload, ImportedFile.ORDERS, [("", number, o.external_id) for o in orders for number in o.rows],
        dates, actor)


def keep_income(channel, upload, rows, *, actor=None):
    return _keep(channel, upload, ImportedFile.INCOME, [(r.sheet, r.line, r.order_id) for r in rows],
        [r.released_on for r in rows if r.released_on], actor)


def _keep(channel, upload, kind, rows, dates, actor):
    upload.seek(0)
    content = upload.read()
    upload.seek(0)
    with transaction.atomic():
        kept, created = ImportedFile.objects.get_or_create(channel=channel, kind=kind,
            sha256=hashlib.sha256(content).hexdigest(), defaults={"store": channel.store, "name": upload.name[:255],
                "size": len(content), "uploaded_by": actor, "row_count": len(rows),
                "order_count": len({reference for *_, reference in rows}),
                "first_date": min(dates, default=None), "last_date": max(dates, default=None)})
        if created:
            ImportedRow.objects.bulk_create([ImportedRow(file=kept, sheet=sheet[:100], number=number,
                reference=reference[:80]) for sheet, number, reference in rows], batch_size=2000)
        ImportedFile.objects.filter(pk=kept.pk).update(uploads=F("uploads") + 1, last_uploaded_at=timezone.now())
    if not kept.file:
        # Outside the transaction: a storage failure is reported (Galat sistem) and the import goes on; the page says
        # the contents are missing, and uploading the file again stores them.
        try:
            kept.file.save(upload.name, ContentFile(content), save=False)
            ImportedFile.objects.filter(pk=kept.pk).update(file=kept.file.name, removed_at=None)
        except Exception:
            logger.exception("Imported file %s could not be stored", kept.pk)
    return kept


def sources(channel, references):
    """``{order number: [{"file", "kind", "where"}]}``, newest file first."""
    found = {}
    rows = ImportedRow.objects.filter(file__channel=channel, reference__in=list(references)).select_related(
        "file").order_by("-file__last_uploaded_at", "-file_id", "number")
    for row in rows:
        entries = found.setdefault(row.reference, [])
        if entries and entries[-1]["file"].pk == row.file_id:
            entries[-1]["numbers"].append(row.number)
        else:
            entries.append({"file": row.file, "sheet": row.sheet, "numbers": [row.number]})
    return found


def remove(kept):
    """Delete the stored contents; the record and its row numbers stay."""
    if kept.file:
        kept.file.storage.delete(kept.file.name)
    ImportedFile.objects.filter(pk=kept.pk).update(file="", removed_at=timezone.now())
