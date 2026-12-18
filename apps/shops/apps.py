from django.apps import AppConfig


class ShopsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.shops"


    def ready(self):
        from . import two_factor  # noqa: F401 - sign-in signals
