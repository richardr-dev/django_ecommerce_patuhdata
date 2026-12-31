"""Email that stops going out is seen in the app (2026-12-31): SMTP2GO refused everything for ten days, and the alert
about it was itself an email."""
import smtplib
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from test_smtp2go_email import BACKEND, FakeResponse

from apps.integrations import mail_health
from apps.integrations.models import WorkerHeartbeat

EXHAUSTED = FakeResponse(429, {"data": {"error": "Your probation email allowance is exhausted", "succeeded": 0}})
POST = "apps.integrations.email.requests.post"


def send():
    return mail.send_mail("Tes", "Isi", None, ["ayu@pembeli.id"], fail_silently=True)


@override_settings(EMAIL_BACKEND=BACKEND, SMTP2GO_API_KEY="api-rahasia-test")
class MailHealthTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("partner", "partner@patuh.id", "pw-partner-1")
        self.client.force_login(self.admin)

    def test_the_console_tells_since_when_and_why_until_an_email_goes_out(self):
        self.assertNotContains(self.client.get(reverse("platform-home")), "Email tidak terkirim sejak")
        with mock.patch(POST, return_value=FakeResponse()):
            send()
        with mock.patch(POST, return_value=EXHAUSTED):
            send()
            first = mail_health.state()["since"]
            send()
        state = mail_health.state()
        self.assertTrue(state["down"])
        self.assertEqual(state["since"], first)                              # since the first refusal, not the last
        self.assertIsNotNone(state["last_ok"])
        self.assertContains(self.client.get(reverse("platform-home")), "Email tidak terkirim sejak")
        page = self.client.get(reverse("platform-errors"))
        self.assertContains(page, "probation email allowance is exhausted")
        self.assertNotContains(page, "api-rahasia-test")
        with mock.patch(POST, return_value=FakeResponse()):
            send()
        self.assertFalse(mail_health.is_down())
        self.assertNotContains(self.client.get(reverse("platform-home")), "Email tidak terkirim sejak")

    def test_the_test_email_shows_the_answer_of_the_service(self):
        with mock.patch(POST, return_value=EXHAUSTED):
            page = self.client.post(reverse("platform-errors"), {"action": "test_email"}, follow=True)
        self.assertContains(page, "Email uji ditolak")
        with mock.patch(POST, return_value=FakeResponse()) as post:
            page = self.client.post(reverse("platform-errors"), {"action": "test_email"}, follow=True)
        self.assertEqual(post.call_args.kwargs["json"]["to"], ["partner@patuh.id"])
        self.assertContains(page, "Email uji diterima")

    def test_only_the_partner_sends_test_emails(self):
        self.client.force_login(User.objects.create_user("orang", "orang@toko.id", "pw-orang-1"))
        with mock.patch(POST, return_value=FakeResponse()) as post:
            self.client.post(reverse("platform-errors"), {"action": "test_email"})
        post.assert_not_called()

    def test_a_forgotten_password_does_not_promise_an_email_that_was_refused(self):
        self.client.logout()
        with mock.patch(POST, return_value=EXHAUSTED):
            page = self.client.post(reverse("password-reset"), {"email": "partner@patuh.id"}, follow=True)
        self.assertContains(page, "Email sedang terganggu")
        self.assertNotContains(page, "sudah kami kirim")
        # the same words for an address nobody has: the page never tells which accounts exist
        other = self.client.post(reverse("password-reset"), {"email": "tidak-ada@patuh.id"}, follow=True)
        self.assertContains(other, "Email sedang terganggu")
        with mock.patch(POST, return_value=FakeResponse()):
            page = self.client.post(reverse("password-reset"), {"email": "partner@patuh.id"}, follow=True)
        self.assertContains(page, "sudah kami kirim")

    def test_a_working_service_writes_at_most_every_ten_minutes(self):
        mail_health.sent()
        old = timezone.now() - timedelta(minutes=5)
        WorkerHeartbeat.objects.filter(name=mail_health.OK).update(last_seen_at=old)
        mail_health.sent()
        self.assertEqual(WorkerHeartbeat.objects.get(name=mail_health.OK).last_seen_at, old)


@override_settings(EMAIL_BACKEND="apps.integrations.email.SmtpBackend", EMAIL_HOST="smtp.contoh.id")
class SmtpTests(TestCase):
    """Amazon SES, Resend and others over SMTP: the same record, without new code."""
    DJANGO = "django.core.mail.backends.smtp.EmailBackend.send_messages"

    def test_success_failure_and_one_bad_address(self):
        with mock.patch(self.DJANGO, side_effect=smtplib.SMTPAuthenticationError(535, b"wrong")), \
                self.assertRaises(smtplib.SMTPAuthenticationError):
            mail.send_mail("Tes", "Isi", None, ["ayu@pembeli.id"])
        self.assertTrue(mail_health.is_down())
        with mock.patch(self.DJANGO, return_value=1):
            self.assertEqual(mail.send_mail("Tes", "Isi", None, ["ayu@pembeli.id"]), 1)
        self.assertFalse(mail_health.is_down())
        with mock.patch(self.DJANGO, side_effect=smtplib.SMTPRecipientsRefused({})), \
                self.assertRaises(smtplib.SMTPRecipientsRefused):
            mail.send_mail("Tes", "Isi", None, ["salah@pembeli.id"])
        self.assertFalse(mail_health.is_down())
        with mock.patch(self.DJANGO) as never:
            self.assertEqual(mail.send_mail("Tes", "Isi", None, ["demo@toko.test"]), 0)
        never.assert_not_called()
        self.assertEqual(mail_health.service(), "smtp.contoh.id")
