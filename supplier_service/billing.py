"""Phase 1. Recompute unpaid periods from unique, committed invoice events. No payment writes."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from flask import request
from sqlalchemy import case, func, literal, select, union_all

from supplier_service.common.errors import ApiError
from supplier_service.extensions.database import db

DAY = timedelta(days=1)
TRIAL = 60
CYCLE = 30
RATE = Decimal("0.005")
ZERO = Decimal("0.00")
IST = timezone(timedelta(hours=5, minutes=30))
RESTRICTED = "GodaamPe payment is due. Open Profile for billing. Existing records remain available."


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def period(day):
    return 0 if day < TRIAL else 1 + (day - TRIAL) // CYCLE


def period_totals(stamp, amount, start, now, current, owner):
    """Bound the indexed timestamp first. Staff only need completed periods."""
    if not stamp.type.timezone:
        start, now = start.replace(tzinfo=None), now.replace(tzinfo=None)
    last = current if owner else current - 1
    first_due = start + TRIAL * DAY
    cutoff = stamp <= now if owner else stamp < first_due + last * CYCLE * DAY
    bucket = case(*[(stamp < first_due + n * CYCLE * DAY, n) for n in range(last)],
                  else_=last) if last else literal(0)
    query = select(bucket.label("billing_period"), func.sum(amount)).where(stamp >= start, cutoff)
    return query.group_by("billing_period") if last else query


def calculate(start, now, totals, owner=True):
    """Combine all sources before rounding once per period."""
    current = period((now - start).days)
    amounts = defaultdict(lambda: ZERO)
    for number, total in totals:
        if total is not None:
            amounts[number] += total
    fees = {n: (total * RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            for n, total in amounts.items()}
    owed = [n for n in fees if n < current and fees[n] > ZERO]
    result = {"owner": owner, "restricted": bool(owed), "trial": current == 0}
    if not owner:
        if current == 0:
            result["daysRemaining"] = TRIAL - max(0, (now - start).days)
        return result
    shown = min(owed, default=current)
    due = start + (TRIAL + shown * CYCLE) * DAY
    length = TRIAL if shown == 0 else CYCLE
    elapsed = max(0, min(length, (now - (due - length * DAY)).days))
    result.update(
        periodDays=length, daysCompleted=elapsed, daysRemaining=length - elapsed,
        processed=amounts[shown], estimated=fees.get(shown, ZERO),
        amountDue=sum((fees[n] for n in owed), ZERO),
        dueAt=due.astimezone(IST).isoformat(), firstDue=shown == 0,
    )
    return result


def status(account, owner=True):
    start = utc(account.billing_started_at or account.email_verified_at or account.created_at)
    now = datetime.now(timezone.utc)
    current = period((now - start).days)
    totals = invoice_totals(account, start, now, current, owner) if owner or current else ()
    return calculate(start, now, totals, owner)


def enforce(account):
    path = request.path
    if path in PROFILE_PATHS:
        return
    if request.method in {"GET", "HEAD"} and readable(path):
        return
    if status(account, owner=False)["restricted"]:
        raise ApiError(403, RESTRICTED, "billing_overdue")


PROFILE_PATHS = {"/api/billing", "/api/auth/me", "/api/auth/change-password", "/api/auth/logout",
                 "/api/supplier/profile", "/api/supplier/profile/logo", "/api/supplier/profile/delete",
                 "/api/supplier/profile/export"}


def readable(path):
    return (path.startswith(("/api/ledger/", "/api/orders", "/api/invoices", "/api/inventory", "/api/notifications"))
            and not path.endswith(("/to-pack", "/product-search", "/product-lookup", "/invoice-products",
                                   "/invoice-packers", "/products", "/queue")))


def invoice_totals(account, start, now, current, owner):
    from supplier_service.invoices.models import Invoice, InvoiceStatus
    from supplier_service.retailers.models import InvoiceAcceptance

    if account.trading_currency != "INR":
        return ()
    offline = period_totals(Invoice.invoice_date, Invoice.grand_total, start, now, current, owner).where(
        Invoice.supplier_id == account.id, Invoice.ledger_account_id.is_not(None),
        Invoice.status == InvoiceStatus.ISSUED, Invoice.cancelled_at.is_(None))
    online = (period_totals(InvoiceAcceptance.accepted_at, Invoice.grand_total, start, now, current, owner)
              .select_from(Invoice)
              .join(InvoiceAcceptance, InvoiceAcceptance.invoice_id == Invoice.id)
              .where(Invoice.supplier_id == account.id, Invoice.ledger_account_id.is_(None),
                     Invoice.retailer_id == InvoiceAcceptance.retailer_id, Invoice.status == InvoiceStatus.ACCEPTED))
    return db.session.execute(union_all(offline, online))
