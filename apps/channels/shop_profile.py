"""Shop profile: what kind of shop this is, which marketplace programmes it joined, and whose tax ID it uses (audit M5).

A fee depends on the seller type and the programmes **on the day of the order**, so both are dated rows (``ShopTerm``) and an
upgrade never rewrites the past: a seller type holds from its start until the next one starts; a programme holds from its
start through its end (empty = still joined). Names are typed by the person (the marketplaces rename them), compared without
case or extra spaces. Books nothing and judges nothing by itself."""
from django.db import transaction

from apps.shops.audit import log
from apps.shops.dates import parse_date, tgl
from apps.tax.services import normalize_npwp, tax_profile

from .models import ShopTerm

# Offered while typing, never enforced.
SELLER_TYPES = {"shopee": ["Non-Star", "Star", "Mall"]}


class ProfileError(ValueError):
    pass


def _name(value, what):
    name = " ".join((value or "").split())
    if not name:
        raise ProfileError(f"Isi {what}.")
    if len(name) > 80:
        raise ProfileError(f"{what.capitalize()} terlalu panjang (maksimal 80 huruf).")
    return name


def _date(value, what, required=True):
    if not (value or "").strip():
        if required:
            raise ProfileError(f"Isi {what}.")
        return None
    day = parse_date(value.strip())
    if day is None or not 2000 <= day.year <= 2100:
        raise ProfileError(f"{what.capitalize()} tidak terbaca.")
    return day


def _terms(channel, kind):
    """From the prefetched rows when a list page prefetched them; newest start first."""
    return sorted((term for term in channel.terms.all() if term.kind == kind),
        key=lambda term: (term.starts_on, term.pk), reverse=True)


def seller_type_on(channel, day):
    """The seller type in force on ``day``, or None when nobody said (never guessed)."""
    return next((term.name for term in _terms(channel, ShopTerm.SELLER_TYPE) if term.starts_on <= day), None)


def programs_on(channel, day):
    return sorted(term.name for term in _terms(channel, ShopTerm.PROGRAM)
        if term.starts_on <= day and (term.ends_on is None or day <= term.ends_on))


def tax_id_of(channel):
    """The shop's own NPWP/NIK, else the company's: several shops can belong to one taxpayer."""
    return channel.tax_id or tax_profile(channel.store).npwp


def masked(tax_id):
    return f"•••• {tax_id[-4:]}" if tax_id else ""


@transaction.atomic
def set_seller_type(channel, name, since, *, actor=None):
    name, since = _name(name, "jenis toko"), _date(since, "tanggal mulai berlaku")
    term, created = ShopTerm.objects.get_or_create(channel=channel, kind=ShopTerm.SELLER_TYPE, starts_on=since,
        defaults={"name": name})
    before = "" if created else term.name
    if not created and term.name != name:       # the same day again corrects that row
        term.name = name
        term.save(update_fields=["name"])
    log(channel.store, actor, "channel.seller_type_set", channel, name=name, since=str(since), before=before)
    return term


@transaction.atomic
def add_program(channel, name, starts, ends="", *, actor=None):
    name, starts = _name(name, "nama program"), _date(starts, "tanggal mulai program")
    ends = _date(ends, "tanggal selesai program", required=False)
    _check_program(channel, name, starts, ends)
    term = ShopTerm.objects.create(channel=channel, kind=ShopTerm.PROGRAM, name=name, starts_on=starts, ends_on=ends)
    log(channel.store, actor, "channel.program_added", channel, name=name, starts=str(starts), ends=str(ends or ""))
    return term


def _check_program(channel, name, starts, ends, but=None):
    if ends is not None and ends < starts:
        raise ProfileError("Tanggal selesai program sebelum tanggal mulainya.")
    type(channel).objects.select_for_update().get(pk=channel.pk)        # two saves at once: one waits
    for other in ShopTerm.objects.filter(channel=channel, kind=ShopTerm.PROGRAM).exclude(pk=but):
        if (other.name.casefold() == name.casefold() and (other.ends_on is None or other.ends_on >= starts)
                and (ends is None or other.starts_on <= ends)):
            raise ProfileError(f"Program {other.name} sudah tercatat mulai {tgl(other.starts_on)}"
                + (f" sampai {tgl(other.ends_on)}." if other.ends_on else " dan masih berjalan."))


@transaction.atomic
def end_program(channel, term_id, ends, *, actor=None):
    term = _own(channel, term_id, ShopTerm.PROGRAM)
    ends = _date(ends, "tanggal selesai program")
    _check_program(channel, term.name, term.starts_on, ends, but=term.pk)
    before, term.ends_on = term.ends_on, ends
    term.save(update_fields=["ends_on"])
    log(channel.store, actor, "channel.program_ended", channel, name=term.name, ends=str(ends), before=str(before or ""))
    return term


@transaction.atomic
def remove(channel, term_id, *, actor=None):
    """A row typed by mistake. What it said stays in the activity log."""
    term = _own(channel, term_id)
    log(channel.store, actor, "channel.profile_row_removed", channel, kind=term.get_kind_display(), name=term.name,
        starts=str(term.starts_on), ends=str(term.ends_on or ""))
    term.delete()


def _own(channel, term_id, kind=None):
    rows = ShopTerm.objects.filter(channel=channel, pk=term_id if str(term_id).isdigit() else None)
    term = (rows.filter(kind=kind) if kind else rows).first()
    if term is None:
        raise ProfileError("Baris ini sudah tidak ada.")
    return term


def set_tax_id(channel, value, *, actor=None):
    try:
        tax_id = normalize_npwp(value)
    except ValueError as error:
        raise ProfileError("NPWP atau NIK harus 16 angka (NPWP lama 15 angka).") from error
    if (value or "").strip() and not tax_id:
        raise ProfileError("NPWP atau NIK harus 16 angka.")
    if tax_id == tax_profile(channel.store).npwp:
        tax_id = ""                     # the company's own: follows it when it changes
    if tax_id != channel.tax_id:
        channel.tax_id = tax_id
        channel.save(update_fields=["tax_id"])
        log(channel.store, actor, "channel.tax_id_set", channel, tax_id=masked(tax_id) or "ikut perusahaan")


def act(channel, action, post, *, actor=None):
    """One button of the panel; returns the message for the person."""
    if action == "type":
        term = set_seller_type(channel, post.get("name"), post.get("starts_on"), actor=actor)
        return f"Jenis toko {term.name} berlaku mulai {tgl(term.starts_on)}."
    if action == "program":
        return f"Program {add_program(channel, post.get('name'), post.get('starts_on'), post.get('ends_on'), actor=actor).name} dicatat."
    if action == "end":
        term = end_program(channel, post.get("term"), post.get("ends_on"), actor=actor)
        return f"Program {term.name} selesai {tgl(term.ends_on)}."
    if action == "remove":
        remove(channel, post.get("term"), actor=actor)
        return "Baris dihapus."
    if action == "tax":
        set_tax_id(channel, post.get("tax_id"), actor=actor)
        return "NPWP / NIK toko disimpan."
    raise ProfileError("Pilihan tidak dikenal.")


def panel(channel, today):
    """What the shop page shows."""
    known = ShopTerm.objects.filter(channel__store=channel.store, kind=ShopTerm.PROGRAM)
    types, programs = _terms(channel, ShopTerm.SELLER_TYPE), _terms(channel, ShopTerm.PROGRAM)
    current = next((term for term in types if term.starts_on <= today), None)
    for term in programs:
        term.running = term.starts_on <= today and (term.ends_on is None or today <= term.ends_on)
        term.later = term.starts_on > today
    company = tax_profile(channel.store).npwp
    return {"types": types, "current": current, "programs": programs, "company_tax_id": masked(company),
        "tax_id": masked(channel.tax_id), "type_options": SELLER_TYPES.get(channel.platform, []),
        "program_options": sorted(set(known.values_list("name", flat=True)))}
