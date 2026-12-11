"""Pay periods: irregular client pay cycles → invoice drafts → emailed invoices."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from django.conf import settings
from django.core.mail import EmailMessage
from django.db.models import Q
from django.utils import timezone

from . import invoicing
from .models import Client, Invoice, PayPeriod

LEAD_DAYS = 3  # draft the invoice this many days before the pay date


def default_pay_date(end: dt.date) -> dt.date:
    """CPL pays the umbrella on the 12th of the month after the period ends."""
    return (end.replace(day=1) + dt.timedelta(days=32)).replace(day=12)


def working_days(start: dt.date, end: dt.date) -> int:
    # ponytail: Mon–Fri only, no holiday calendar. Leave/holidays go in PayPeriod.days.
    return sum(
        1
        for i in range((end - start).days + 1)
        if (start + dt.timedelta(days=i)).weekday() < 5
    )


def quantity(period: PayPeriod) -> Decimal:
    client = period.client
    if period.days is not None:
        days = period.days
    else:
        lo = max(period.start, client.active_from or period.start)
        hi = min(period.end, client.active_to or period.end)
        days = Decimal(working_days(lo, hi))
    return days if client.billing_unit == Client.UNIT_DAY else days * 8


def find_client(owner, text: str) -> Client | None:
    text = (text or "").strip()
    if not text:
        return None
    return (
        Client.objects.filter(owner=owner)
        .filter(Q(name__icontains=text) | Q(short_name__icontains=text))
        .first()
    )


def upsert_periods(owner, client: Client, rows: list[dict]) -> list[PayPeriod]:
    """Create/update periods keyed by start date. Raises ValueError on bad dates."""
    out = []
    for row in rows:
        start = dt.date.fromisoformat(str(row["start"]))
        end = dt.date.fromisoformat(str(row["end"]))
        if end < start:
            raise ValueError(f"Period {start} ends before it starts.")
        defaults = {
            "end": end,
            "pay_date": (
                dt.date.fromisoformat(str(row["pay_date"]))
                if row.get("pay_date")
                else default_pay_date(end)
            ),
        }
        if row.get("days") is not None:
            defaults["days"] = Decimal(str(row["days"]))
        period, _ = PayPeriod.objects.update_or_create(
            owner=owner, client=client, start=start, defaults=defaults
        )
        inv = period.invoice
        # A corrected day count flows into the open draft; a bare re-seed leaves it alone.
        if inv and not inv.is_issued and "days" in defaults:
            _fill(inv, period)
            inv.save()
        out.append(period)
    return out


def _description(period: PayPeriod) -> str:
    return (
        f"{period.client.default_description} "
        f"{period.start:%d.%m.%Y}–{period.end:%d.%m.%Y}"
    ).strip()


def _fill(inv: Invoice, period: PayPeriod) -> None:
    client = period.client
    inv.service_year, inv.service_month = period.end.year, period.end.month
    inv.sale_date = period.end
    inv.description = _description(period)
    inv.quantity = quantity(period)
    inv.unit = client.billing_unit
    inv.unit_price = client.default_unit_price
    inv.currency = client.currency
    invoicing.apply_snapshots(inv)
    inv.recalculate_amounts()


def generate_due(owner, today: dt.date | None = None) -> list[PayPeriod]:
    """Draft an invoice for every finished, uninvoiced period whose pay date is near."""
    today = today or dt.date.today()
    due = PayPeriod.objects.filter(
        owner=owner,
        invoice__isnull=True,
        end__lte=today,
        pay_date__lte=today + dt.timedelta(days=LEAD_DAYS),
    ).select_related("client")
    out = []
    for period in due:
        # Invoice already made by hand for that service month: adopt it, don't duplicate.
        manual = Invoice.objects.filter(
            owner=owner,
            client=period.client,
            pay_period__isnull=True,
            service_year=period.end.year,
            service_month=period.end.month,
        ).first()
        if manual:
            period.invoice = manual
            period.save(update_fields=["invoice"])
            continue
        inv = Invoice(
            owner=owner,
            client=period.client,
            account=invoicing.default_invoice_account(owner),
            number=invoicing.suggest_number(owner, today),
            issue_date=today,
            due_date=today + dt.timedelta(days=14),
        )
        _fill(inv, period)
        inv.save()
        period.invoice = inv
        period.save(update_fields=["invoice"])
        out.append(period)
    return out


def advice_for(client: Client, year: int, month: int) -> dict:
    """Invoice-form advice from the pay period ending in that month ({} if none)."""
    period = PayPeriod.objects.filter(
        client=client, end__year=year, end__month=month
    ).first()
    if not period:
        return {}
    qty = quantity(period)
    days = qty if client.billing_unit == Client.UNIT_DAY else qty / 8
    return {
        "working_days": f"{days:g}",
        "suggested_hours": f"{qty:g}",
        "suggested_quantity": f"{qty:g}",
        "sale_date": period.end.isoformat(),
        "period_start": period.start.isoformat(),
        "period_end": period.end.isoformat(),
        "pay_date": period.pay_date.isoformat(),
        "description": _description(period),
    }


def describe(period: PayPeriod) -> str:
    inv = period.invoice
    to = period.client.invoice_email or "nobody yet (set the client's invoice email)"
    return (
        f"Draft invoice #{inv.number} (id {inv.id}) for {period.client.display_name()}: "
        f"{period.start:%d %b} – {period.end:%d %b %Y}, "
        f"{inv.quantity:g} {inv.unit}s × {inv.unit_price} = {inv.total_amount} {inv.currency}. "
        f"Pay date {period.pay_date:%d %b}.\n"
        f"Day count is every Mon–Fri in the period — tell me the real number if you "
        f"had days off. Say \"send invoice {inv.id}\" to issue it and email it to {to}."
    )


def send_invoice(invoice: Invoice) -> str:
    """Issue (if still a draft) and email the PDF to the client. Returns the recipient."""
    if invoice.sent_at:
        raise ValueError(f"Invoice {invoice.number} was already sent on {invoice.sent_at:%Y-%m-%d}.")
    to = invoice.client.invoice_email
    if not to:
        raise ValueError(f"{invoice.client.display_name()} has no invoice email set.")
    if not settings.EMAIL_HOST:
        raise ValueError("Email is not configured (set EMAIL_HOST and friends in .env).")
    if not invoice.is_issued:
        invoicing.issue_invoice(invoice)
    me = invoice.issuer_email
    msg = EmailMessage(
        subject=f"Invoice {invoice.number} – {invoice.issuer_name}",
        body=f"Hi,\n\nPlease find my invoice {invoice.number} attached.\n\nBest,\n{invoice.issuer_name}",
        to=[to],
        cc=[me] if me else [],
        reply_to=[me] if me else [],
    )
    msg.attach(f"invoice-{invoice.number}.pdf", invoicing.build_pdf(invoice), "application/pdf")
    msg.send()
    invoice.sent_at = timezone.now()
    invoice.save(update_fields=["sent_at"])
    return to
