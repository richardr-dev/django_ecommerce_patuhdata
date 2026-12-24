"""Galat sistem (2026-12-19, user: "what else is needed for this software as a service", alerts first): every
server error is kept per kind, counted, shown on Konsol partner › Galat sistem and emailed to the partner; a
stopped background loop is told once a day."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.integrations.management.commands.process_outbox import _run_task
from apps.integrations.models import WorkerHeartbeat
from apps.shops import error_watch
from apps.shops.models import ErrorReport


class ErrorReportTests(TestCase):
    def setUp(self):
        switch = override_settings(ERROR_REPORTS=True)   # after conftest's autouse switch-off
        switch.enable()
        self.addCleanup(switch.disable)
        self.partner = User.objects.create_superuser("partner@x.id", "partner@x.id", "pw-partner-1")
        WorkerHeartbeat.beat("process_outbox")
        WorkerHeartbeat.beat("run_books")

    def boom(self):
        client = Client(raise_request_exception=False)
        client.force_login(self.partner)
        with mock.patch.object(error_watch, "loops", side_effect=ZeroDivisionError("pembagian nol")):
            return client.get(reverse("platform-errors") + "?status=open", HTTP_X_REQUEST_ID="req-12345678")

    def test_a_page_error_is_kept_once_per_kind_and_counted(self):
        self.assertEqual(self.boom().status_code, 500)
        self.boom()
        report = ErrorReport.objects.get()
        self.assertEqual((report.kind, report.count, report.last_method, report.last_path),
            ("request", 2, "GET", reverse("platform-errors")))
        self.assertEqual(report.title, "ZeroDivisionError: pembagian nol")
        self.assertIn("apps/shops/error_views.py", report.location)
        self.assertIn("ZeroDivisionError", report.traceback)
        self.assertEqual((report.last_user_id, report.request_id), (self.partner.pk, "req-12345678"))

    def test_a_failed_worker_task_is_kept(self):
        errors = []
        _run_task("ledger_posting", lambda: 1 / 0, errors)
        report = ErrorReport.objects.get()
        self.assertEqual((report.kind, report.logger), ("worker", "niagakit.worker"))
        self.assertEqual(errors, ["ledger_posting: division by zero"])

    def test_a_refused_email_is_tried_again_after_an_hour_not_every_five_minutes(self):
        from unittest import mock

        from django.core.cache import cache
        self.addCleanup(cache.delete, error_watch.REFUSED)
        self.boom()
        with mock.patch("django.core.mail.send_mail", side_effect=RuntimeError("kuota habis")) as send:
            with self.assertRaises(RuntimeError):
                error_watch.send_alerts()
            self.assertEqual(error_watch.send_alerts(), 0)
            self.assertEqual(send.call_count, 1)
        cache.delete(error_watch.REFUSED)                       # an hour later
        self.assertGreaterEqual(error_watch.send_alerts(), 1)

    def test_the_partner_is_emailed_each_new_error_once_and_again_when_it_comes_back(self):
        self.boom()
        self.assertEqual(error_watch.send_alerts(), 1)
        self.assertEqual(mail.outbox[0].to, ["partner@x.id"])
        self.assertIn("1 galat sistem", mail.outbox[0].subject)
        self.assertIn("ZeroDivisionError: pembagian nol (1x di GET", mail.outbox[0].body)
        self.assertEqual(error_watch.send_alerts(), 0)          # nothing new: no second email
        self.boom()
        self.assertEqual(error_watch.send_alerts(), 1)          # it happened again
        self.assertIn("(2x", mail.outbox[1].body)
        ErrorReport.objects.update(resolved_at=timezone.now())
        self.assertEqual(error_watch.send_alerts(), 0)
        self.boom()                                             # a solved error that returns opens again
        self.assertIsNone(ErrorReport.objects.get().resolved_at)
        self.assertEqual(error_watch.send_alerts(), 1)

    def test_a_stopped_loop_is_emailed_once_a_day(self):
        WorkerHeartbeat.objects.filter(name="run_books").update(last_seen_at=timezone.now() - timedelta(hours=20))
        self.assertEqual(error_watch.send_alerts(watch=["run_books"]), 1)
        self.assertIn("pekerja berhenti", mail.outbox[0].subject)
        self.assertIn("BERHENTI: Pekerja pembukuan harian", mail.outbox[0].body)
        self.assertEqual(error_watch.send_alerts(watch=["run_books"]), 0)
        self.assertEqual(error_watch.send_alerts(watch=["process_outbox"]), 0)   # that one is running

    def test_the_konsol_page_lists_errors_and_marks_them_done(self):
        self.boom()
        self.client.force_login(self.partner)
        page = self.client.get(reverse("platform-errors"))
        self.assertContains(page, "ZeroDivisionError: pembagian nol")
        self.assertContains(page, "Berjalan")
        report = ErrorReport.objects.get()
        self.client.post(reverse("platform-errors"), {"id": report.pk})
        report.refresh_from_db()
        self.assertIsNotNone(report.resolved_at)
        self.assertContains(self.client.get(reverse("platform-home")), "Galat sistem")
        staff = User.objects.create_user("staf@x.id", "staf@x.id", "pw-staf-1")
        self.client.force_login(staff)
        self.assertEqual(self.client.get(reverse("platform-errors")).status_code, 302)

    def test_nothing_is_kept_when_switched_off(self):
        with override_settings(ERROR_REPORTS=False):
            self.boom()
        self.assertFalse(ErrorReport.objects.exists())
