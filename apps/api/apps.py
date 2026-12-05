from django.apps import AppConfig


class ApiConfig(AppConfig):
    name = "apps.api"
    label = "books_api"
    verbose_name = "API integrasi"

    def ready(self):
        from . import schema  # noqa: F401  (registers the Bearer scheme for Swagger)
