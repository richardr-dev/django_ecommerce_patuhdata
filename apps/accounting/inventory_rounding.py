"""Selisih pembulatan persediaan: the cents that moving-average costing leaves behind, booked away each month.

Each item's cost is a moving average kept to the cent, and a sale books HPP as units × that cost. Every receipt
that changes the average and every sale therefore moves Persediaan by up to half a cent per unit more or less than
the shelf value changes. Over months the books and the shelf drift apart by rounding alone: an item sold out can
leave Rp0,37 in Persediaan. Mature systems clear it; so do we:

* ``difference`` is Persediaan in the books minus what the shelves explain (``inventory.reconciliation`` without its
  tolerance): shelf value + goods in transit + stock between warehouses − open stok minus.
* ``bound`` is the most rounding can explain: half a cent for every unit moved since the last true-up, plus Rp1.
* ``true_up`` books a difference within the bound to HPP 5100 against Persediaan 1400, as
  ``("inventory_rounding", "YYYY-MM")`` on the month's last day (``run_books`` does it for last month). A larger
  difference is never booked: it is a real one (stock moved without its document, a cost changed by hand) and
  stays on Tutup buku & kontrol for a person.

Worked example (``tests/test_rounding.py``): 3 units at 10,00 and 7 at 10,01 average 10,007 → 10,01; selling the 10
books HPP 100,10 while the goods cost 100,07, so Persediaan shows −0,03 with nothing on the shelf. The true-up books
−0,03 back from HPP and Persediaan is 0,00.
"""
import datetime
from decimal import Decimal

from django.db.models import Sum

from .ledger import COGS, INVENTORY, live_entry, money, post_entry

ZERO = Decimal(0)
HALF_CENT = Decimal("0.005")
SOURCE = "inventory_rounding"


def difference(store):
    from . import inventory
    data = inventory.reconciliation(store)
    expected = data["shelf_value"] + data["in_transit"] + data["moving"] - data["deficit_value"]
    return money(data["book"] - expected)


def _last_true_up(store):
    from .models import JournalEntry
    return JournalEntry.objects.filter(store=store, source_type=SOURCE).order_by("-created_at").first()


def bound(store):
    from apps.orders.models import InventoryMovement
    moves = InventoryMovement.objects.filter(store=store)
    last = _last_true_up(store)
    if last:
        moves = moves.filter(created_at__gt=last.created_at)
    units = moves.aggregate(n=Sum("quantity"))["n"] or 0
    return money(units * HALF_CENT + 1)


def month_key(day):
    return f"{day.year}-{day.month:02d}"


def true_up(store, month_end, *, actor=None):
    """Book this month's rounding left in Persediaan. Returns the entry, or ``None`` when there is nothing to book,
    it was booked already, or the difference is larger than rounding can explain."""
    key = month_key(month_end)
    if live_entry(store, SOURCE, key):
        return None
    left = difference(store)
    if not left or abs(left) > bound(store):
        return None
    return post_entry(store, date=month_end, actor=actor, source=(SOURCE, key),
        memo=f"Selisih pembulatan harga pokok persediaan {key}", amounts={COGS: left, INVENTORY: -left})


def run_last_month(store, today):
    """For ``run_books``: true up the month that just ended (only once the books have entries)."""
    from .models import JournalEntry
    if not JournalEntry.objects.filter(store=store).exists():
        return None
    month_end = today.replace(day=1) - datetime.timedelta(days=1)
    return true_up(store, month_end)
