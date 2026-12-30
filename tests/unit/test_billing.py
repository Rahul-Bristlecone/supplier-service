from datetime import datetime, timedelta, timezone
from decimal import Decimal

from supplier_service import billing


def calculate(start, now, events, owner=True):
    from sqlalchemy import DateTime, Numeric, create_engine, literal, select, union_all

    if not events:
        return billing.calculate(start, now, (), owner)
    source = union_all(*(select(literal(at, DateTime(timezone=True)).label("stamp"),
                                literal(amount, Numeric(12, 2)).label("amount"))
                         for at, amount in events)).subquery()
    current = billing.period((now - start).days)
    query = billing.period_totals(source.c.stamp, source.c.amount, start, now, current, owner)
    with create_engine("sqlite://").connect() as connection:
        rows = connection.execute(query).all()
    assert len(rows) <= current + int(owner)
    return billing.calculate(start, now, rows, owner)


def test_boundaries_zero_periods_and_rounding():
    start = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
    first = start + timedelta(days=60)
    second = first + timedelta(days=30)
    events = [(start - timedelta(seconds=1), Decimal(10000)), (start, Decimal("0.50")),
              (start, Decimal("0.50")), (first, Decimal(10000))]
    day_15 = start + timedelta(days=15)
    assert calculate(start, day_15, events)["daysRemaining"] == 45
    assert calculate(start, day_15, (), owner=False)["daysRemaining"] == 45
    assert not calculate(start, start + timedelta(days=45), events)["restricted"]
    trial = calculate(start, first - timedelta(microseconds=1), events)
    assert (trial["daysRemaining"], trial["estimated"], trial["restricted"]) == (1, Decimal("0.01"), False)
    assert trial["dueAt"] == "2027-03-02T17:30:00+05:30"
    due = calculate(start, first, events)
    assert due["restricted"] and due["amountDue"] == Decimal("0.01")
    assert calculate(start, second, events)["amountDue"] == Decimal("50.01")
    assert not calculate(start, first, events[-1:], owner=False)["restricted"]
    assert calculate(start, second, events[-1:], owner=False)["restricted"]
    assert calculate(start, first, [(first + timedelta(microseconds=1), Decimal(100))])["processed"] == 0
    free = calculate(start, first, events[-1:])
    assert not free["restricted"] and free["daysRemaining"] == 30 and not free["trial"]
    assert calculate(start, second, events[-1:])["amountDue"] == Decimal(50)


def advance(monkeypatch):
    future = datetime.now(timezone.utc) + timedelta(days=61)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return future

    monkeypatch.setattr(billing, "datetime", Clock)


def test_supplier_trial_and_restriction(call, supplier, fixed_rates, monkeypatch):
    from .factories import make_product, offline_account, make_user
    account = offline_account(supplier)
    manager = make_user(supplier, "Manager")
    product = make_product(supplier, stock=10)
    path = f"/api/ledger/accounts/{account.id}/invoices"
    body = {"lines": [{"productId": product.id, "quantity": 1, "unitPrice": "100.00"}]}
    issued = call("POST", path, body)
    assert issued.status_code == 201
    assert call("GET", "/api/billing").json["processed"] == issued.json["amount"]
    call("POST", f"/api/invoices/{issued.json['id']}/cancel", {"reason": "Wrong shop"})
    assert call("GET", "/api/billing").json["processed"] == 0
    assert call("POST", path, body).status_code == 201
    advance(monkeypatch)
    assert call("GET", "/api/billing", as_=manager).json == {"owner": False, "trial": False, "restricted": True}
    for user in (supplier, manager):
        assert call("POST", "/api/categories", {"name": "New"}, as_=user).json["code"] == "billing_overdue"
    assert call("GET", "/api/supplier/profile").status_code == 200
    assert call("GET", "/api/ledger/accounts").status_code == 200


def test_supplier_only_counts_online_acceptance(call, supplier, fixed_rates):
    from .factories import make_product, make_retailer, make_order
    from supplier_service.extensions.database import db
    from supplier_service.invoices.models import InvoiceStatus
    from supplier_service.invoices.schemas import InvoiceLineInput
    from supplier_service.invoices.service import send_invoice
    from supplier_service.retailers.models import InvoiceAcceptance
    make_retailer(supplier, 1)
    order = make_order(supplier, [(make_product(supplier, stock=10), 2, "50")])
    send_invoice(order, [InvoiceLineInput(order_line_id=order.items[0].id, invoiced_quantity=2)])
    db.session.commit()
    assert call("GET", "/api/billing").json["processed"] == 0
    order.invoice.status = InvoiceStatus.ACCEPTED
    db.session.add(InvoiceAcceptance(invoice_id=order.invoice.id, retailer_id=1))
    db.session.commit()
    assert call("GET", "/api/billing").json["processed"] == 118
    supplier.trading_currency = "USD"
    db.session.commit()
    assert call("GET", "/api/billing").json["processed"] == 0
