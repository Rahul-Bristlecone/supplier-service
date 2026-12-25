"""Order and invoice endpoints (orders/routes.py, invoices/routes.py, dashboard/routes.py) the API tests don't reach:
listing orders oldest first, the dashboard's recent orders, and invoices that can't be opened (unknown, another
supplier's, or still a draft)."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import case

from supplier_service.common.errors import NOT_FOUND
from supplier_service.dashboard.routes import RECENT_ORDERS
from supplier_service.extensions.database import db
from supplier_service.invoices.schemas import InvoiceLineInput
from supplier_service.invoices.service import save_draft, send_invoice
from supplier_service.orders.models import Order, OrderStatus
from supplier_service.orders.schemas import order_rows
from supplier_service.orders.service import reject_order

from .factories import make_order, make_product, make_retailer


def first_line(order, quantity=1) -> list[InvoiceLineInput]:
    return [InvoiceLineInput(order_line_id=order.items[0].id, invoiced_quantity=quantity)]


@pytest.mark.parametrize(
    "query, numbers",
    [
        ("", ["ORD-3", "ORD-2", "ORD-1"]),  # newest first by default
        ("?sortBy=date", ["ORD-1", "ORD-2", "ORD-3"]),
        ("?sortBy=date&sortDir=asc", ["ORD-1", "ORD-2", "ORD-3"]),
        ("?sortBy=date&sortDir=desc", ["ORD-3", "ORD-2", "ORD-1"]),
    ],
)
def test_orders_can_be_listed_oldest_first(call, supplier, query, numbers):
    make_retailer(supplier)
    cola = make_product(supplier)
    # Recorded out of date order, so the ids don't give the answer away.
    for number, day in (("ORD-2", 3), ("ORD-1", 1), ("ORD-3", 5)):
        make_order(supplier, [(cola, 1, "10")], number=number, order_date=datetime(2026, 11, day, 10, 0))

    assert [o["orderNumber"] for o in call("GET", f"/api/orders{query}").json["items"]] == numbers


def test_orders_on_the_same_instant_keep_a_stable_order(call, supplier):
    make_retailer(supplier)
    cola = make_product(supplier)
    for number in ("ORD-A", "ORD-B"):
        make_order(supplier, [(cola, 1, "10")], number=number, order_date=datetime(2026, 11, 1, 10, 0))

    def numbers(query):
        return [o["orderNumber"] for o in call("GET", f"/api/orders{query}").json["items"]]

    assert numbers("?sortBy=date") == ["ORD-A", "ORD-B"]
    assert numbers("") == ["ORD-B", "ORD-A"]


def sorted_pending_first(supplier_id: int) -> list[int]:
    """The dashboard's recent orders as one statement sorting every order, as the dashboard read them before it took
    two indexed statements: pending first, then newest first (order date, then id), at most RECENT_ORDERS."""
    pending_first = case((Order.status == OrderStatus.PENDING, 0), else_=1)
    rows = db.session.execute(
        order_rows(supplier_id).order_by(pending_first, Order.order_date.desc(), Order.id.desc()).limit(RECENT_ORDERS)
    ).all()
    return [order.id for order, _ in rows]


@pytest.mark.parametrize("pending", [0, 1, 6, RECENT_ORDERS - 1, RECENT_ORDERS, RECENT_ORDERS + 3])
def test_the_dashboards_recent_orders_are_pending_first_then_newest_first(call, supplier, fixed_rates, pending):
    make_retailer(supplier)
    cola = make_product(supplier, stock=1000)
    count = RECENT_ORDERS + 8
    # Slot n is the n-th instant's half: two orders share each instant, so ids break ties. Orders are recorded out of
    # date order (7 and count are coprime), so ids don't follow dates. The pending ones are every third slot from the
    # oldest, then the next ones needed: pending and other orders share instants, and other orders are newer than
    # most pending ones. The others are rejected or invoiced.
    by_slot = {}
    for slot in ((n * 7) % count for n in range(count)):
        by_slot[slot] = make_order(
            supplier, [(cola, 1, "10")], number=f"ORD-{slot:03d}",
            order_date=datetime(2026, 11, 1, 10, 0) + timedelta(hours=slot // 2),
        )
    pending_slots = sorted(range(count), key=lambda slot: (slot % 3, slot))[:pending]
    for slot, order in by_slot.items():
        if slot in pending_slots:
            continue
        if slot % 2:
            reject_order(order, None)
        else:
            send_invoice(order, [InvoiceLineInput(order_line_id=order.items[0].id, invoiced_quantity=1)])
        db.session.commit()

    listed = [o["id"] for o in call("GET", "/api/dashboard").json["orders"]]

    assert listed == sorted_pending_first(supplier.id)
    orders = {order.id: order for order in by_slot.values()}
    shown_pending = min(pending, RECENT_ORDERS)
    is_pending = [orders[order_id].status == OrderStatus.PENDING for order_id in listed]
    assert is_pending == [True] * shown_pending + [False] * (RECENT_ORDERS - shown_pending)
    for group in (listed[:shown_pending], listed[shown_pending:]):
        keys = [(orders[order_id].order_date, order_id) for order_id in group]
        assert keys == sorted(keys, reverse=True)  # newest first, the higher id first on the same instant


def test_the_dashboard_lists_every_order_when_there_are_few(call, supplier):
    make_retailer(supplier)
    cola = make_product(supplier)
    make_order(supplier, [(cola, 1, "10")], number="ORD-1", order_date=datetime(2026, 11, 1, 10, 0))
    newer = make_order(supplier, [(cola, 1, "10")], number="ORD-2", order_date=datetime(2026, 11, 2, 10, 0))
    reject_order(newer, None)
    db.session.commit()

    assert [o["orderNumber"] for o in call("GET", "/api/dashboard").json["orders"]] == ["ORD-1", "ORD-2"]


@pytest.fixture
def invoices(supplier, other_supplier, fixed_rates):
    """The supplier's sent invoice and draft, and another supplier's sent invoice."""
    make_retailer(supplier)
    make_retailer(other_supplier)
    cola, theirs = make_product(supplier), make_product(other_supplier)
    sent_order = make_order(supplier, [(cola, 2, "10")], number="ORD-1")
    draft_order = make_order(supplier, [(cola, 2, "10")], number="ORD-2")
    their_order = make_order(other_supplier, [(theirs, 2, "10")], number="ORD-9")
    result = {
        "sent": send_invoice(sent_order, first_line(sent_order)),
        "draft": save_draft(draft_order, first_line(draft_order)),
        "theirs": send_invoice(their_order, first_line(their_order)),
    }
    db.session.commit()
    return {name: invoice.id for name, invoice in result.items()}


def test_a_sent_invoice_can_be_opened(call, invoices):
    response = call("GET", f"/api/invoices/{invoices['sent']}")
    assert (response.status_code, response.json["id"], response.json["status"]) == (200, invoices["sent"], "Invoiced")


@pytest.mark.parametrize("which", ["draft", "theirs", "unknown"])
def test_drafts_other_suppliers_and_unknown_invoices_are_not_found(call, invoices, which):
    invoice_id = invoices.get(which, 9999)
    response = call("GET", f"/api/invoices/{invoice_id}")
    assert (response.status_code, response.json) == (404, {"message": NOT_FOUND})
