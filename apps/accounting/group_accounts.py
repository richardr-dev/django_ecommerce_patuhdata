"""Bagan akun grup: every company starts from the same standard chart (``ledger.CHART``); the accounts a company added
itself must mean the same everywhere before the consolidated statements can add them up. A code is compared by name and
type across the companies; bank and cash accounts (1100-1199) are each company's own and never compared.

Nothing is deleted and no journal changes: an account is added where it is missing, or renamed. A code whose **type**
differs between companies is only reported when the company to change already has journal lines on it."""
from django.db import transaction

from .ledger import CHART, chart_of_accounts, is_cash_code
from .models import Account, JournalLine

STANDARD = {code for code, _name, _kind in CHART}


class SharedAccountError(ValueError):
    pass


def compare(stores):
    """``[{"code", "names": [(store, account or None)], "missing", "name_differs", "type_differs", "standard"}]`` for
    every code that is not the same in all companies, or that someone added."""
    charts = {}
    for store in stores:
        chart_of_accounts(store)
    for account in Account.objects.filter(store__in=stores).order_by("code"):
        if not is_cash_code(account.code):
            charts.setdefault(account.code, {})[account.store_id] = account
    out = []
    for code, by_store in sorted(charts.items()):
        names = {a.name.strip().casefold() for a in by_store.values()}
        kinds = {a.type for a in by_store.values()}
        row = {"code": code, "cells": [(s, by_store.get(s.pk)) for s in stores], "missing": len(by_store) < len(stores),
            "name_differs": len(names) > 1, "type_differs": len(kinds) > 1, "standard": code in STANDARD}
        row["same"] = not (row["missing"] or row["name_differs"] or row["type_differs"])
        if not (row["same"] and row["standard"]):
            out.append(row)
    return out


def conflicts(stores):
    return [row for row in compare(stores) if row["name_differs"] or row["type_differs"]]


@transaction.atomic
def share(code, source, targets):
    """Give every company in ``targets`` the account ``code`` as ``source`` has it. Returns the companies changed."""
    model = Account.objects.filter(store=source, code=code).first()
    if model is None or is_cash_code(code):
        raise SharedAccountError("Akun ini tidak bisa disamakan.")
    changed = []
    for store in targets:
        account = Account.objects.select_for_update().filter(store=store, code=code).first()
        if account is None:
            Account.objects.create(store=store, code=code, name=model.name, type=model.type)
        elif account.name == model.name and account.type == model.type:
            continue
        else:
            if account.type != model.type and JournalLine.objects.filter(account=account).exists():
                raise SharedAccountError(f"Akun {code} di {store.name} bertipe lain dan sudah dipakai di jurnal. Pakai "
                    "kode lain untuk salah satunya.")
            account.name, account.type = model.name, model.type
            account.save(update_fields=["name", "type"])
        changed.append(store)
    return changed
