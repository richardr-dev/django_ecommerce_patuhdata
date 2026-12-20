from django.core.management.base import BaseCommand

from apps.shops import demo_company


class Command(BaseCommand):
    help = "Make a demo company with 75 days of sample trading (Konsol partner › Perusahaan demo does the same)"

    def add_arguments(self, parser):
        parser.add_argument("--name", default="Demo Sport")

    def handle(self, *args, **options):
        store = demo_company.build(name=options["name"])
        self.stdout.write(self.style.SUCCESS(f"Demo ready: {store.name} ({store.slug}, id {store.pk}). "
            "Open it from Konsol partner › Ringkasan › Perusahaan demo."))
