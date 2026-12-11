"""Pay periods → invoice drafts → emailed invoice."""
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings

from core import payperiods
from core.models import Client, Invoice


class PayPeriodTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create(username="o")
        self.client_ = Client.objects.create(
            owner=self.user,
            name="Quarrymare Limited",
            short_name="Autodesk",
            billing_unit=Client.UNIT_DAY,
            default_unit_price=410,
            default_description="Senior Solutions Architect",
            active_from=date(2026, 9, 21),
            invoice_email="inv@example.com",
        )
        payperiods.upsert_periods(
            self.user,
            payperiods.find_client(self.user, "autodesk"),
            [
                {"start": "2026-10-19", "end": "2026-11-22"},
                {"start": "2026-11-23", "end": "2026-12-13"},
            ],
        )

    def test_draft_send_cycle(self):
        # Too early: 5-week period pays 12 Dec, drafts from 9 Dec.
        self.assertEqual(payperiods.generate_due(self.user, date(2026, 12, 8)), [])
        (period,) = payperiods.generate_due(self.user, date(2026, 12, 10))
        inv = period.invoice
        self.assertEqual((inv.quantity, inv.total_amount), (25, Decimal("10250.00")))
        self.assertEqual(inv.sale_date, date(2026, 11, 22))
        self.assertEqual(payperiods.generate_due(self.user, date(2026, 12, 10)), [])

        # A day off: correcting the period updates the open draft.
        payperiods.upsert_periods(
            self.user, self.client_, [{"start": "2026-10-19", "end": "2026-11-22", "days": 24}]
        )
        inv.refresh_from_db()
        self.assertEqual(inv.total_amount, Decimal("9840.00"))

        with override_settings(EMAIL_HOST="smtp.test"):
            self.assertEqual(payperiods.send_invoice(inv), "inv@example.com")
            self.assertEqual(inv.status, Invoice.STATUS_ISSUED)
            self.assertEqual(len(mail.outbox), 1)
            self.assertEqual(mail.outbox[0].attachments[0][2], "application/pdf")
            with self.assertRaises(ValueError):  # never twice
                payperiods.send_invoice(inv)

    def test_three_week_period_pays_in_january(self):
        self.assertEqual(payperiods.default_pay_date(date(2026, 12, 13)), date(2027, 1, 12))
        (period,) = [
            p for p in payperiods.generate_due(self.user, date(2027, 1, 9))
            if p.start == date(2026, 11, 23)
        ]
        self.assertEqual(period.invoice.quantity, 15)

    def test_form_advice_and_manual_invoice_adopted(self):
        adv = payperiods.advice_for(self.client_, 2026, 11)
        self.assertEqual((adv["suggested_quantity"], adv["sale_date"]), ("25", "2026-11-22"))
        self.assertEqual(payperiods.advice_for(self.client_, 2026, 10), {})
        manual = Invoice.objects.create(
            owner=self.user, client=self.client_, number="26121101",
            service_year=2026, service_month=11, issue_date=date(2026, 12, 11),
            sale_date=date(2026, 11, 22), due_date=date(2026, 12, 25),
            description="x", quantity=25, unit_price=410,
        )
        self.assertEqual(payperiods.generate_due(self.user, date(2026, 12, 11)), [])
        self.assertEqual(manual.pay_period.start, date(2026, 10, 19))
        self.assertEqual(Invoice.objects.count(), 1)
