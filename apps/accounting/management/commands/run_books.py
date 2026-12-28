import logging
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.accounting import adjustments, inventory_rounding, period_accruals
from apps.accounting.assets import depreciate
from apps.accounting.ledger import post_everything
from apps.accounting.models import FixedAsset
from apps.integrations.models import WorkerHeartbeat
from apps.shops.models import Store
from apps.tax import reminders
from apps.tax.posting import mark_overdue
from apps.tax.recurring import run_due


class Command(BaseCommand):
    help = ("The books' daily worker: posts documents missing from the ledger, issues due "
        "recurring invoices, and books depreciation up to the end of last month. Safe to run "
        "any number of times.")

    def handle(self, *args, **options):
        try:
            self._run()
        except Exception:
            logging.getLogger("niagakit.worker").exception("run_books failed")   # kept in Galat sistem
            raise
        from apps.shops.error_watch import send_alerts
        try:
            send_alerts(watch=["process_outbox"])   # this loop watches the outbox worker, which watches it back
        except Exception:  # the books are done; a failed alert email is itself logged
            logging.getLogger("niagakit.worker").exception("error alert email failed")

    def _run(self):
        today = timezone.localdate()
        posted = post_everything()
        issued = len(run_due(today))
        last_month_end = today.replace(day=1) - timedelta(days=1)
        depreciated = 0
        for store in Store.objects.filter(fixed_assets__status=FixedAsset.ACTIVE).distinct():
            depreciated += len(depreciate(store, through=last_month_end))
        adjusted = 0
        for store in Store.objects.all():
            adjusted += len(adjustments.amortize(store, through=last_month_end))
            adjusted += len(adjustments.run_templates(store, today=today))
            adjusted += len(period_accruals.run(store, through=last_month_end))
            adjusted += bool(inventory_rounding.run_last_month(store, today))
        overdue = mark_overdue(today=today)  # before reminders, which read the status
        self.stdout.write(f"{overdue} invoice lewat jatuh tempo.")
        reminded = reminders.run_all(today)
        self.stdout.write(f"{reminded} pengingat pembayaran otomatis dikirim.")
        from apps.shops import buyer_privacy
        cleared = buyer_privacy.run_all(today)
        self.stdout.write(f"Kontak pembeli dihapus dari {cleared} pesanan lama.")
        from django.conf import settings

        from apps.channels import digest
        digests = digest.run_all(today, base_url=settings.PUBLIC_BASE_URL)
        from apps.tax import compliance
        duties = compliance.run_all(today, base_url=settings.PUBLIC_BASE_URL)
        self.stdout.write(f"{duties} pengingat kewajiban dikirim.")
        self.stdout.write(f"{digests} ringkasan analisis mingguan dikirim.")
        self.stdout.write(f"{adjusted} jurnal penyesuaian (biaya dibayar di muka, akrual, berulang) dicatat.")
        self.stdout.write(f"{posted} jurnal diposting, {issued} invoice berulang diterbitkan, "
            f"{depreciated} jurnal penyusutan dicatat.")
        WorkerHeartbeat.beat("run_books")  # the books container's health check reads this
