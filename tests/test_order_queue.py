"""GET /api/orders/queue: the Next up widget's fulfilment queue."""

from datetime import datetime, timedelta, timezone

import pytest

from conftest import connect_retailer, place_order


@pytest.fixture
def shop(app, api):
    """Two connected retailers and two products: Cola @ 10.00, Chips @ 5.00."""
    cola = api.product("COLA", "Cola", stock=500)
    chips = api.product("CHIPS", "Chips", stock=500)
    group = api.price_group()
    connect_retailer(app, api.supplier["id"], group["id"])
    connect_retailer(app, api.supplier["id"], group["id"], retailer_id=2, name="Harbor Foods")
    return {"cola": cola["id"], "chips": chips["id"]}


def days_ago(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


def invoice(api, order_id: int, quantities: dict[str, int]) -> None:
    lines = {line["productCode"]: line["id"] for line in api.get(f"/api/orders/{order_id}").json["lines"]}
    body = [{"orderLineId": lines[code], "invoicedQuantity": qty} for code, qty in quantities.items()]
    r = api.post("/api/invoices", {"orderId": order_id, "lines": body})
    assert r.status_code == 201, r.json


def test_an_empty_queue(api):
    assert api.get("/api/orders/queue").json == {"items": []}


def test_pending_orders_oldest_first_with_contact_and_delivery(app, api, shop):
    from supplier_service.extensions.database import db
    from supplier_service.retailers.models import OrderDelivery

    sid = api.supplier["id"]
    newer = place_order(app, sid, 2, [(shop["chips"], 4, 5)], number="ORD-2", order_date=days_ago(1))
    older = place_order(app, sid, 1, [(shop["cola"], 10, 10), (shop["chips"], 2, 5)], number="ORD-1",
                        order_date=days_ago(6), notes="Deliver before Saturday")
    with app.app_context():
        db.session.add(OrderDelivery(
            order_id=older, retailer_id=1, location_type="Store", name="Green Valley Mart MG Road", phone="",
            address="10, MG Road", city="Pune", state="Maharashtra", country="India", postal_code="411005",
        ))
        db.session.commit()

    items = api.get("/api/orders/queue").json["items"]

    assert [i["orderId"] for i in items] == [older, newer]
    first = items[0]
    assert (first["orderNumber"], first["amount"], first["lineCount"], first["units"]) == ("ORD-1", 110.0, 2, 12)
    assert first["notes"] == "Deliver before Saturday"
    assert (first["retailerName"], first["contactPerson"], first["phone"], first["email"]) == (
        "Green Valley Mart", "Ravi Kumar", "+91 90000 10000", "orders1@retailer.example")
    assert first["retailerCode"] == "RTL-000001"
    assert first["deliveryAddress"]["name"] == "Green Valley Mart MG Road"
    assert first["deliveryAddress"]["locationType"] == "Store"
    assert items[1]["deliveryAddress"] is None and items[1]["notes"] is None


def test_the_customer_record_counts_invoiced_units_against_ordered(app, api, shop):
    sid = api.supplier["id"]
    # Retailer 1: an order of 50 invoiced at 40, a rejected order (left out), and 10 units still pending.
    first = place_order(app, sid, 1, [(shop["cola"], 50, 10)], number="ORD-1", order_date=days_ago(9))
    invoice(api, first, {"COLA": 40})
    rejected = place_order(app, sid, 1, [(shop["cola"], 99, 10)], number="ORD-2", order_date=days_ago(8))
    api.post(f"/api/orders/{rejected}/reject", {"reason": "No slot"})
    pending = place_order(app, sid, 1, [(shop["chips"], 10, 5)], number="ORD-3", order_date=days_ago(2))
    # A draft (Edit Order) on the pending order doesn't count as invoiced.
    line = api.get(f"/api/orders/{pending}").json["lines"][0]["id"]
    api.put(f"/api/orders/{pending}/invoiced-quantities", {"lines": [{"orderLineId": line, "invoicedQuantity": 10}]})

    [item] = api.get("/api/orders/queue").json["items"]

    assert item["orderId"] == pending
    assert item["customer"] == {
        "orders": 2, "invoicedOrders": 1, "orderedUnits": 60, "invoicedUnits": 40,
        "pendingOrders": 1, "pendingUnits": 10, "pendingValue": 50.0,
    }


def test_invoiced_orders_leave_the_queue(app, api, shop):
    sid = api.supplier["id"]
    done = place_order(app, sid, 1, [(shop["cola"], 5, 10)], number="ORD-1", order_date=days_ago(3))
    waiting = place_order(app, sid, 1, [(shop["cola"], 5, 10)], number="ORD-2", order_date=days_ago(2))
    other = place_order(app, sid, 2, [(shop["cola"], 3, 10)], number="ORD-3", order_date=days_ago(1))
    invoice(api, done, {"COLA": 5})

    items = api.get("/api/orders/queue").json["items"]

    assert [i["orderId"] for i in items] == [waiting, other]
    assert items[0]["customer"]["pendingOrders"] == 1 and items[0]["customer"]["invoicedUnits"] == 5
    assert items[1]["customer"]["orders"] == 1 and items[1]["customer"]["invoicedUnits"] == 0


def test_the_customer_record_across_every_kind_of_order(app, api, shop):
    """
    The record is counted by the database (orders/queue.py _add_history), as invoiced_quantities reads an invoice:
    each order item's quantity on its invoice, by product. Added products, rejected and cancelled orders don't count.
    """
    from supplier_service.extensions.database import db
    from supplier_service.orders.models import Order, OrderStatus

    sid = api.supplier["id"]
    api.product("CANDY", "Candy", stock=500)

    def set_status(order_id: int, status: str) -> None:
        with app.app_context():
            db.session.get(Order, order_id).status = status
            db.session.commit()

    # Retailer 1. Invoiced: cola 40 of 50, chips left at 0, and an added product (not on the order: not counted).
    partly = place_order(app, sid, 1, [(shop["cola"], 50, 10), (shop["chips"], 20, 5)], number="ORD-1", order_date=days_ago(9))
    lines = {line["productCode"]: line["id"] for line in api.get(f"/api/orders/{partly}").json["lines"]}
    sent = api.post("/api/invoices", {"orderId": partly, "lines": [
        {"orderLineId": lines["COLA"], "invoicedQuantity": 40},
        {"orderLineId": lines["CHIPS"], "invoicedQuantity": 0},
        {"productCode": "CANDY", "invoicedQuantity": 7, "unitPrice": 2},
    ]})
    assert sent.status_code == 201, sent.json
    # On its way (10 of 10) and delivered (6 of 5: shipped more than ordered) both count as invoiced.
    on_its_way = place_order(app, sid, 1, [(shop["cola"], 10, 10)], number="ORD-2", order_date=days_ago(8))
    invoice(api, on_its_way, {"COLA": 10})
    set_status(on_its_way, OrderStatus.IN_TRANSIT)
    delivered = place_order(app, sid, 1, [(shop["chips"], 5, 5)], number="ORD-3", order_date=days_ago(7))
    invoice(api, delivered, {"CHIPS": 6})
    set_status(delivered, OrderStatus.FULFILLED)
    # Left out: rejected and cancelled.
    rejected = place_order(app, sid, 1, [(shop["cola"], 99, 10)], number="ORD-4", order_date=days_ago(6))
    api.post(f"/api/orders/{rejected}/reject", {"reason": "No slot"})
    cancelled = place_order(app, sid, 1, [(shop["chips"], 30, 5)], number="ORD-5", order_date=days_ago(5))
    set_status(cancelled, OrderStatus.CANCELLED)
    waiting = place_order(app, sid, 1, [(shop["cola"], 3, 10), (shop["chips"], 2, 5)], number="ORD-6", order_date=days_ago(4))
    # Retailer 2: one invoiced, one waiting.
    shipped = place_order(app, sid, 2, [(shop["cola"], 8, 10)], number="ORD-7", order_date=days_ago(3))
    invoice(api, shipped, {"COLA": 8})
    other = place_order(app, sid, 2, [(shop["chips"], 4, 5)], number="ORD-8", order_date=days_ago(2))

    items = api.get("/api/orders/queue").json["items"]

    assert [(i["orderId"], i["customer"]) for i in items] == [
        (waiting, {"orders": 4, "invoicedOrders": 3, "orderedUnits": 90, "invoicedUnits": 56,
                   "pendingOrders": 1, "pendingUnits": 5, "pendingValue": 40.0}),
        (other, {"orders": 2, "invoicedOrders": 1, "orderedUnits": 12, "invoicedUnits": 8,
                 "pendingOrders": 1, "pendingUnits": 4, "pendingValue": 20.0}),
    ]


def test_other_suppliers_orders_stay_out_of_the_queue(app, api, other_api, shop):
    place_order(app, api.supplier["id"], 1, [(shop["cola"], 5, 10)])
    assert other_api.get("/api/orders/queue").json == {"items": []}
    assert len(api.get("/api/orders/queue").json["items"]) == 1


def test_the_queue_needs_a_signed_in_supplier(client):
    assert client.get("/api/orders/queue").status_code == 401
