"""The fulfilment queue behind the Supplier Portal's Next up widget.

Every pending order (waiting to be invoiced, and so to be shipped), oldest first, with what the supplier needs in
order to follow it up: the retailer's contact details, where the order is to be delivered, and the retailer's record
across all of this supplier's orders (how much of what they ordered has been invoiced, and what is still waiting).

Shipping isn't recorded yet, so an invoiced unit stands for a shipped one.
"""

from decimal import Decimal

from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import selectinload

from supplier_service.common.http import iso_timestamp
from supplier_service.extensions.database import db
from supplier_service.invoices.models import Invoice, InvoiceLine
from supplier_service.orders.models import Order, OrderItem, OrderStatus
from supplier_service.retailers.models import OrderDelivery, Retailer
from supplier_service.retailers.service import delivery_json

# Orders that leave the queue invoiced: their invoiced units count as shipped.
INVOICED = {OrderStatus.INVOICE_SENT, OrderStatus.PACKING, OrderStatus.IN_TRANSIT, OrderStatus.FULFILLED}


def _record() -> dict:
    return {
        "orders": 0,
        "invoicedOrders": 0,
        "orderedUnits": 0,
        "invoicedUnits": 0,
        "pendingOrders": 0,
        "pendingUnits": 0,
        "pendingValue": Decimal("0.00"),
    }


def _add_history(records: dict[int, dict], supplier_id: int) -> None:
    """
    Each queued retailer's record across every order they placed with this supplier (rejected and cancelled orders
    left out): orders, units ordered, and orders and units invoiced. The database counts them in three statements,
    however long the history: the widget asks every couple of minutes, and loading every order with its items,
    invoice and lines took seconds for retailers with a few thousand orders.

    An invoiced order's units are counted as invoiced_quantities reads them: each order item's quantity on the
    order's invoice line for the same product. A product the supplier added isn't an order item, so it doesn't count;
    an item left off the invoice counts 0. (An invoice has at most one line per product.)
    """
    history = (
        Order.supplier_id == supplier_id,
        Order.retailer_id.in_(list(records)),
        Order.status.not_in(OrderStatus.CLOSED),
    )
    invoiced = Order.status.in_(INVOICED)

    orders = select(Order.retailer_id, func.count(Order.id), func.count(case((invoiced, Order.id))))
    for retailer_id, count, invoiced_count in db.session.execute(orders.where(*history).group_by(Order.retailer_id)):
        records[retailer_id].update(orders=count, invoicedOrders=invoiced_count)

    ordered = select(Order.retailer_id, func.sum(OrderItem.quantity)).join(OrderItem, OrderItem.order_id == Order.id)
    for retailer_id, units in db.session.execute(ordered.where(*history).group_by(Order.retailer_id)):
        records[retailer_id]["orderedUnits"] = units or 0

    shipped = (
        select(Order.retailer_id, func.sum(InvoiceLine.invoiced_quantity))
        .join(OrderItem, OrderItem.order_id == Order.id)
        .join(Invoice, Invoice.order_id == Order.id)
        .join(InvoiceLine, and_(InvoiceLine.invoice_id == Invoice.id, InvoiceLine.product_id == OrderItem.product_id))
    )
    for retailer_id, units in db.session.execute(shipped.where(*history, invoiced).group_by(Order.retailer_id)):
        records[retailer_id]["invoicedUnits"] = units or 0


def fulfilment_queue(supplier_id: int) -> dict:
    pending = db.session.scalars(
        select(Order)
        .where(Order.supplier_id == supplier_id, Order.status == OrderStatus.PENDING)
        .options(selectinload(Order.items))
        .order_by(Order.order_date.asc(), Order.id.asc())
    ).all()
    if not pending:
        return {"items": []}

    retailer_ids = {order.retailer_id for order in pending}
    retailers = {r.id: r for r in db.session.scalars(select(Retailer).where(Retailer.id.in_(retailer_ids)))}
    deliveries = {
        d.order_id: d
        for d in db.session.scalars(select(OrderDelivery).where(OrderDelivery.order_id.in_([o.id for o in pending])))
    }

    records = {retailer_id: _record() for retailer_id in retailer_ids}
    _add_history(records, supplier_id)
    # What is still waiting: these retailers' pending orders are the queue's own, already loaded with their items.
    for order in pending:
        record = records[order.retailer_id]
        record["pendingOrders"] += 1
        record["pendingUnits"] += sum(item.quantity for item in order.items)
        record["pendingValue"] += order.total_amount

    items = []
    for order in pending:
        retailer = retailers.get(order.retailer_id)
        delivery = deliveries.get(order.id)
        items.append(
            {
                "orderId": order.id,
                "orderNumber": order.order_number,
                "orderDate": iso_timestamp(order.order_date),
                "amount": order.total_amount,
                "lineCount": len(order.items),
                "units": sum(item.quantity for item in order.items),
                "notes": order.notes,
                "retailerId": order.retailer_id,
                "retailerName": retailer.business_name if retailer else f"Retailer #{order.retailer_id}",
                "retailerCode": (retailer.retailer_code if retailer else None) or "",
                "contactPerson": retailer.contact_person if retailer else "",
                "phone": retailer.phone if retailer else "",
                "email": retailer.email if retailer else "",
                "deliveryAddress": delivery_json(delivery) if delivery else None,
                "customer": records[order.retailer_id],
            }
        )
    return {"items": items}
