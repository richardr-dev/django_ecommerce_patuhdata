"""Buat banyak invoice above DIRECT_LIMIT runs in the worker in chunks: progress is kept, a stop keeps what was made,
and uploading the same rows again finishes the rest (orders already invoiced are skipped)."""
from django.urls import reverse
from test_sales_docs import Base

from apps.catalog.models import InventoryLevel
from apps.tax import invoice_batch as batch
from apps.tax.models import Invoice, InvoiceBatchJob


def rows(count, start=0):
    return "\n".join(f"R-{n:04d};Budi;03/11/2026;;KBL;1;100000" for n in range(start, start + count))


class BatchJobTests(Base):
    def post_create(self, text):
        self.client.force_login(self.owner)
        return self.client.post(reverse("merchant-invoice-batch"), {"action": "create", "cara": "tempel",
            "rows": text, "idem": f"k-{len(text)}-{Invoice.objects.count()}"})

    def test_a_large_file_is_made_by_the_worker(self):
        response = self.post_create(rows(60))
        job = InvoiceBatchJob.objects.get()
        self.assertRedirects(response, reverse("merchant-invoice-batch-job", args=[job.pk]),
            fetch_redirect_response=False)
        self.assertEqual((job.status, job.total, Invoice.objects.count()), ("queued", 60, 0))
        self.assertContains(self.client.get(reverse("merchant-invoice-batch-job", args=[job.pk])), "Menunggu giliran")
        batch.run_jobs(seconds=120)
        job.refresh_from_db()
        self.assertEqual((job.status, job.made, Invoice.objects.count()), ("done", 60, 60))
        self.assertEqual(job.rows, "")                        # buyers' names and addresses are not kept
        self.assertContains(self.client.get(reverse("merchant-invoice-batch-job", args=[job.pk])), "Selesai")

    def test_a_run_out_of_time_goes_back_in_the_queue(self):
        """A pass that ends with invoices left hands the job back at once; before, it stayed "running" and waited
        STALE_AFTER (2 minutes) between every 45-second pass."""
        job = batch.queue(self.store, rows(30), batch.parse_paste(self.store, rows(30)), options={}, actor=self.owner)
        batch.run_jobs(seconds=0.000001)
        batch._run_job(InvoiceBatchJob.objects.get(pk=job.pk), deadline=0)
        job.refresh_from_db()
        self.assertEqual(job.status, "queued")
        batch.run_jobs(seconds=120)
        job.refresh_from_db()
        self.assertEqual((job.status, job.made), ("done", 30))

    def test_a_stop_keeps_what_was_made_and_the_same_file_finishes_it(self):
        InventoryLevel.objects.filter(product=self.kabel).update(on_hand=30)   # enough for one chunk and a bit
        job = batch.queue(self.store, rows(50), batch.parse_paste(self.store, rows(50)), options={}, actor=self.owner)
        batch.run_jobs(seconds=120)
        job.refresh_from_db()
        self.assertEqual((job.status, job.made, Invoice.objects.count()), ("failed", 25, 25))
        self.assertEqual(job.rows, "")
        self.assertIn("Stok", job.error)
        InventoryLevel.objects.filter(product=self.kabel).update(on_hand=100)
        plans = batch.parse_paste(self.store, rows(50))
        again = batch.queue(self.store, rows(50), plans, options={}, actor=self.owner)
        self.assertEqual((again.total, again.skipped), (50, 25))
        batch.run_jobs(seconds=120)
        again.refresh_from_db()
        self.assertEqual((again.status, again.made, Invoice.objects.count()), ("done", 25, 50))

    def test_without_order_numbers_a_large_file_is_refused(self):
        text = "\n".join(";Budi;03/11/2026;;KBL;1;100000" for _ in range(45))
        page = self.post_create(text)
        self.assertContains(page, "isi No. Pesanan di setiap baris")
        self.assertFalse(InvoiceBatchJob.objects.exists())
