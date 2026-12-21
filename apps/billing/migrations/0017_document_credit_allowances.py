"""Starting monthly allowances of "Baca tagihan otomatis" pages per plan (user decision 2026-12-21: Pro 50,
Business 100, Custom 200; Starter none). Only plans still at 0 are set, so a figure typed on Paket & harga stays."""
from django.db import migrations

ALLOWANCES = {"pro": 50, "pro-khusus": 50, "business": 100, "custom": 200}


def set_allowances(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    for code, pages in ALLOWANCES.items():
        Plan.objects.filter(code=code, document_credits_monthly=0).update(document_credits_monthly=pages)


def clear_allowances(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    for code, pages in ALLOWANCES.items():
        Plan.objects.filter(code=code, document_credits_monthly=pages).update(document_credits_monthly=0)


class Migration(migrations.Migration):
    dependencies = [("billing", "0016_plan_document_credits_monthly_creditentry")]
    operations = [migrations.RunPython(set_allowances, clear_allowances)]
