from django.apps import AppConfig


class AccountingConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.accounting"

    def ready(self):
        from . import (  # noqa: F401  register their ledger backlog
            intercompany,
            intercompany_entries,
            landed_costs,
            marketplace_adjustments,
            payables,
            stock_adjustments,
            supplier_advances,
        )
