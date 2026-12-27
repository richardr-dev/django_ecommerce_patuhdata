"""Kalender kewajiban: a company's own duties, the email reminders, and the tax board over several companies."""
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase
from django.urls import reverse

from apps.accounting.ledger import post_journal
from apps.accounting.models import Expense, Withholding
from apps.accounting.todo import todo_items
from apps.shops.models import AuditLog, Organization, Store, StoreStaff
from apps.tax import compliance, group_board
from apps.tax.models import (
    ComplianceDuty,
    ComplianceReminder,
    ComplianceReminderLog,
    TaxFiling,
    TaxProfile,
)


class Base(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("pemilik", password="x", email="pemilik@contoh.id")
        self.store = self.company("PT Satu", "satu")

    def company(self, name, slug, **kwargs):
        return Store.objects.create(owner=self.owner, name=name, slug=slug, **kwargs)

    def duty(self, due_on, repeat="once", title="Perpanjang sewa", store=None):
        return compliance.add_duty(store or self.store, title=title, category="contract", due_on=due_on, repeat=repeat,
            actor=self.owner)


class DutyTests(Base):
    def test_the_31st_comes_back_after_february(self):
        duty = self.duty(date(2027, 1, 31), "monthly")
        self.assertEqual(compliance.dates(duty, date(2027, 1, 1), date(2027, 4, 30)),
            [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31), date(2027, 4, 30)])
        self.assertEqual(compliance.dates(duty, date(2028, 2, 1), date(2028, 2, 29)), [date(2028, 2, 29)])

    def test_other_repeats_and_a_date_before_the_first(self):
        first = date(2026, 11, 15)
        for repeat, second in (("quarterly", date(2027, 2, 15)), ("halfyear", date(2027, 5, 15)),
                ("yearly", date(2027, 11, 15))):
            duty = self.duty(first, repeat)
            self.assertEqual(compliance.dates(duty, date(2020, 1, 1), second), [first, second], repeat)
        self.assertEqual(compliance.dates(self.duty(first), date(2026, 12, 1), date(2030, 1, 1)), [])

    def test_only_the_latest_missed_date_is_late_and_done_ends_it(self):
        duty, today = self.duty(date(2026, 9, 5), "monthly"), date(2026, 12, 20)
        rows = compliance.attention(self.store, today)
        self.assertEqual([(r["due"], r["status"]) for r in rows], [(date(2026, 12, 5), "overdue")])
        TaxFiling.objects.create(store=self.store, code=rows[0]["code"], done_on=today)
        self.assertEqual(compliance.attention(self.store, today), [])
        compliance.end_duty(duty, today=today)
        self.assertEqual(compliance.month_rows(self.store, 2027, 1, today), [])
        self.assertEqual(len(compliance.month_rows(self.store, 2026, 11, today)), 1)      # what was missed stays


class ReminderTests(Base):
    def setUp(self):
        super().setUp()
        self.due = date(2027, 8, 20)      # a month without an annual return beside it
        self.duty(self.due)
        self.setting = compliance.save_settings(self.store, enabled=True, recipients="a@contoh.id; b@contoh.id",
            days_before="1, 7, 3", actor=self.owner)

    def test_mailed_once_per_step_worked_example(self):
        """Due on the 20th with 7,3,1: the 13th, 17th, 19th, 20th and 21st, whatever the worker's hours."""
        sent = []
        for offset in range(-12, 6):
            day = self.due + timedelta(days=offset)
            for _run in range(2):
                if compliance.run_all(day):
                    sent.append(day.day)
        self.assertEqual(sent, [13, 17, 19, 20, 21])
        self.assertEqual(mail.outbox[0].to, ["a@contoh.id", "b@contoh.id"])
        self.assertIn("Perpanjang sewa", mail.outbox[0].body)
        self.assertIn("7 hari lagi", mail.outbox[0].body)
        self.assertIn("terlambat 1 hari", mail.outbox[-1].body)

    def test_a_missed_day_catches_up(self):
        self.assertEqual(compliance.run_all(self.due - timedelta(days=5)), 1)       # the worker was down on the 13th
        self.assertEqual(ComplianceReminderLog.objects.get().step, 7)

    def test_a_failed_mail_is_kept_and_tried_again(self):
        day = self.due - timedelta(days=7)
        with mock.patch("django.core.mail.EmailMultiAlternatives.send", side_effect=OSError("kuota habis")):
            self.assertEqual(compliance.run_all(day), 0)
        self.setting.refresh_from_db()
        self.assertIn("kuota habis", self.setting.last_error)
        self.assertEqual(ComplianceReminderLog.objects.count(), 0)
        self.assertEqual(compliance.run_all(day), 1)
        self.setting.refresh_from_db()
        self.assertEqual(self.setting.last_error, "")

    def test_done_off_and_demo_companies_get_nothing(self):
        day = self.due - timedelta(days=7)
        Store.objects.filter(pk=self.store.pk).update(is_demo=True)
        self.assertEqual(compliance.run_all(day), 0)
        Store.objects.filter(pk=self.store.pk).update(is_demo=False)
        ComplianceReminder.objects.update(enabled=False)
        self.assertEqual(compliance.run_all(day), 0)
        ComplianceReminder.objects.update(enabled=True)
        TaxFiling.objects.create(store=self.store, code=compliance.code_of(ComplianceDuty.objects.get(), self.due),
            done_on=day)
        self.assertEqual(compliance.run_all(day), 0)

    def test_a_tax_duty_of_next_month_is_reminded_too(self):
        TaxProfile.objects.update_or_create(store=self.store, defaults={"is_pkp": True, "taxpayer_type": "company"})
        post_journal(self.store, date=date(2027, 4, 1), memo="mulai", lines=[("1100", 10, 0), ("3100", 0, 10)])
        compliance.save_settings(self.store, enabled=True, recipients="a@contoh.id", days_before="40")
        found = {row["due"]: step for row, step in compliance.due(self.store, date(2027, 5, 25))
            if row["title"] == "Setor dan lapor SPT Masa PPN"}
        # March's is late (the company was installed in 2026), April's falls on 31 May, May's on 30 June.
        self.assertEqual(found, {date(2027, 4, 30): -1, date(2027, 5, 31): 40, date(2027, 6, 30): 40})

    def test_wrong_settings_are_refused(self):
        for bad in ({"recipients": "bukan-email"}, {"recipients": ""}, {"days_before": "besok"}, {"days_before": "0"}):
            with self.assertRaises(compliance.ComplianceError):
                compliance.save_settings(self.store, **{"enabled": True, "recipients": "a@contoh.id", "days_before": "7",
                    **bad})


class CalendarPageTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.url = reverse("merchant-tax-calendar")

    def test_add_do_and_stop_a_duty(self):
        self.client.post(self.url, {"action": "duty", "title": "RUPS tahunan", "category": "corporate",
            "due_on": "2027-06-30", "repeat": "yearly"})
        page = self.client.get(self.url + "?month=2028-06")
        self.assertContains(page, "RUPS tahunan")
        self.assertContains(page, "Pengingat email: mati")
        duty = ComplianceDuty.objects.get()
        code = f"duty:{duty.pk}:2028-06-30"
        self.client.post(self.url + "?month=2028-06", {"code": code, "done_on": "2028-06-01", "reference": "Akta 12"})
        self.assertContains(self.client.get(self.url + "?month=2028-06"), "Akta 12")
        self.client.post(self.url, {"action": "end_duty", "code": duty.pk})
        duty.refresh_from_db()
        self.assertIsNotNone(duty.ended_on)

    def test_refusals_say_why_and_a_viewer_changes_nothing(self):
        page = self.client.post(self.url, {"action": "duty", "title": "", "category": "other", "due_on": "2027-13-45",
            "repeat": "once"}, follow=True)
        self.assertContains(page, "Isi nama kewajibannya")
        page = self.client.post(self.url, {"action": "duty", "title": "x", "category": "other", "due_on": "2027-13-45",
            "repeat": "once"}, follow=True)
        self.assertContains(page, "Isi tanggal jatuh temponya")
        viewer = User.objects.create_user("lihat")
        StoreStaff.objects.create(store=self.store, user=viewer, role="viewer")
        self.client.force_login(viewer)
        self.client.post(self.url, {"action": "duty", "title": "x", "category": "other", "due_on": "2027-01-01",
            "repeat": "once"})
        self.assertEqual(ComplianceDuty.objects.count(), 0)

    def test_the_reminder_form_and_another_companys_duty(self):
        self.client.post(self.url, {"action": "reminder", "enabled": "1", "recipients": "a@contoh.id",
            "days_before": "14, 2"})
        self.assertEqual((ComplianceReminder.objects.get().enabled, ComplianceReminder.objects.get().days_before),
            (True, "14,2"))
        self.assertTrue(AuditLog.objects.filter(action="compliance.reminder_set").exists())
        stranger = User.objects.create_user("lain")
        theirs = self.duty(date(2027, 1, 1), store=Store.objects.create(owner=stranger, name="Lain", slug="lain"))
        self.assertEqual(self.client.post(self.url, {"action": "end_duty", "code": theirs.pk}).status_code, 404)

    def test_beranda_names_it(self):
        self.duty(date(2027, 1, 10))
        labels = [i["label"] for i in todo_items(self.store, date(2027, 1, 12), self.owner)]
        self.assertIn("kewajiban perusahaan lewat jatuh tempo", labels)


class TaxBoardTests(Base):
    def setUp(self):
        super().setUp()
        org = Organization.objects.create(name="Grup", slug="grup-p", owner=self.owner)
        self.other = self.company("PT Dua", "dua", organization=org)
        TaxProfile.objects.update_or_create(store=self.store, defaults={"is_pkp": True, "taxpayer_type": "company"})
        for store in (self.store, self.other):
            post_journal(store, date=date(2026, 9, 1), memo="mulai", lines=[("1100", 10, 0), ("3100", 0, 10)])
        self.today = date(2026, 12, 12)

    def test_each_company_with_its_duties_and_what_to_fix(self):
        expense = Expense.objects.create(store=self.other, date=date(2026, 11, 5), amount=Decimal(1_000_000),
            description="Jasa", **({"category": "6900"} if hasattr(Expense, "category") else {}))
        Withholding.objects.create(store=self.other, date=date(2026, 11, 5), kind="pph23_jasa", base=Decimal(1_000_000),
            rate=Decimal(2), amount=Decimal(20_000), payee_name="CV Jasa", number="BP1", source_type="expense",
            source_id=str(expense.pk))
        self.duty(date(2026, 12, 15), store=self.other, title="Lapor LKPM")
        board = group_board.build([self.store, self.other], 2026, 12, self.today)
        self.assertEqual([r["store"].name for r in board["rows"]], ["PT Dua", "PT Satu"])          # the late one first
        dua, satu = board["rows"]
        self.assertEqual(board["columns"], ["Setor PPh dipotong", "Lapor PPh Unifikasi", "SPT Masa PPN"])
        self.assertEqual([[d["status"] for d in cell] for cell in dua["cells"]], [["overdue"], ["upcoming"], []])
        self.assertEqual([d["title"] for d in dua["own"]], ["Lapor LKPM"])
        self.assertEqual(dua["problems"], [("1 bukti potong", "merchant-ebupot")])       # no 16-digit NPWP
        self.assertEqual([[d["status"] for d in cell] for cell in satu["cells"]], [[], [], ["upcoming"]])
        self.assertEqual(board["totals"]["late"], 1)

    def test_the_page_shows_only_companies_the_person_keeps(self):
        clerk = User.objects.create_user("staf")
        StoreStaff.objects.create(store=self.store, user=clerk, role="finance")
        self.client.force_login(clerk)
        url = reverse("merchant-group-tax") + f"?store={self.store.pk}&month=2026-12"
        page = self.client.get(url)
        self.assertContains(page, "PT Satu")
        self.assertNotContains(page, "PT Dua")
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(url), "PT Dua")
        for junk in ("9999-12", "2026-13", "x"):
            self.assertEqual(self.client.get(reverse("merchant-group-tax") + f"?month={junk}").status_code, 200)
