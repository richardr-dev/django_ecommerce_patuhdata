from django.apps import AppConfig


class TaxConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.tax"

    def ready(self):
        from . import marketplace_costs, posting  # noqa: F401  register their ledger backlogs
