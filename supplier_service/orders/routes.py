from flask import Blueprint, request
from sqlalchemy import select

from supplier_service.auth.roles import Permission, requires
from supplier_service.circles.service import in_area
from supplier_service.common.errors import ApiError
from supplier_service.common.http import area_filter, matches, paginate, parse_body, search_term, sort_descending
from supplier_service.common.security import current_supplier, require_supplier
from supplier_service.extensions.database import db
from supplier_service.inventory.models import Inventory
from supplier_service.inventory.service import held_for
from supplier_service.ledger.models import LedgerAccount
from supplier_service.invoices.schemas import InvoiceLinesRequest
from supplier_service.invoices.service import (
    addable_product,
    addable_products,
    ensure_editable,
    group_price,
    order_product_json,
    save_draft,
)
from supplier_service.orders.models import Order
from supplier_service.orders.schemas import (
    STATUS_FILTER,
    RejectOrderRequest,
    api_status_expr,
    order_detail_json,
    order_json,
    order_rows,
)
from supplier_service.orders.queue import fulfilment_queue
from supplier_service.orders.service import owned_order, reject_order
from supplier_service.retailers.models import Retailer

bp = Blueprint("orders", __name__, url_prefix="/api")
bp.before_request(require_supplier)


@bp.get("/orders")
@requires(Permission.ORDERS_VIEW)
def list_orders():
    """search, status and circleId/locationId (circles/service.py:in_area) filter; sortBy=date|status with sortDir;
    paged."""
    stmt = in_area(order_rows(current_supplier().id), Order, *area_filter())
    if term := search_term():
        stmt = stmt.where(matches(term, Order.order_number, Retailer.business_name, LedgerAccount.name))
    if statuses := STATUS_FILTER.get(request.args.get("status")):
        stmt = stmt.where(Order.status.in_(statuses))

    newest_first = (Order.order_date.desc(), Order.id.desc())
    match request.args.get("sortBy"):
        case "date" if not sort_descending():
            ordering = (Order.order_date.asc(), Order.id.asc())
        case "status":
            label = api_status_expr()
            ordering = (label.desc() if sort_descending() else label.asc(), *newest_first)
        case _:
            ordering = newest_first
    return paginate(stmt.order_by(*ordering), lambda row: order_json(*row), scalars=False)


@bp.get("/orders/queue")
@requires(Permission.ORDERS_VIEW)
def queue():
    """The Next up widget: pending orders, oldest first, with each retailer's contact details, delivery address and
    record across this supplier's orders (see orders/queue.py)."""
    return fulfilment_queue(current_supplier().id)


@bp.get("/orders/<int:order_id>")
@requires(Permission.ORDERS_VIEW)
def get_order(order_id: int):
    order = owned_order(current_supplier().id, order_id)
    return order_detail_json(order, _retailer(order))


@bp.post("/orders/<int:order_id>/reject")
@requires(Permission.ORDERS_REJECT)
def reject(order_id: int):
    body = parse_body(RejectOrderRequest)
    order = owned_order(current_supplier().id, order_id, lock=True)
    reject_order(order, body.reason)
    db.session.commit()
    retailer = _retailer(order)
    return order_json(order, retailer.business_name if retailer else None)


@bp.get("/orders/<int:order_id>/product-lookup")
@requires(Permission.ORDERS_EDIT)
def product_lookup(order_id: int):
    """Edit Order: a product to add by its code, with the price the retailer pays for it (null if their price
    group and Standard both lack one: the supplier types it) and the stock on hand."""
    order = owned_order(current_supplier().id, order_id)
    ensure_editable(order)
    code = request.args.get("code", "").strip()
    if not code:
        raise ApiError(400, "Enter a product code.")
    product = addable_product(order, code, missing_status=404)
    inventory = db.session.scalar(select(Inventory).filter_by(product_id=product.id))
    return order_product_json(
        product,
        inventory.on_hand_quantity if inventory else 0,
        inventory.available_quantity if inventory else 0,
        group_price(order, product), held_for(product.id),
    )


@bp.get("/orders/<int:order_id>/product-search")
@requires(Permission.ORDERS_EDIT)
def product_search(order_id: int):
    """Edit Order's Add Line box, as the supplier types: up to `limit` (20) products it can add, matching code, name
    or barcode (all of them, by name, with no search), each as product-lookup gives it."""
    order = owned_order(current_supplier().id, order_id)
    ensure_editable(order)
    limit = request.args.get("limit", default=20, type=int)
    return addable_products(order, search_term(), limit)


@bp.put("/orders/<int:order_id>/invoiced-quantities")
@requires(Permission.ORDERS_EDIT)
def update_invoiced_quantities(order_id: int):
    body = parse_body(InvoiceLinesRequest)
    order = owned_order(current_supplier().id, order_id, lock=True)
    save_draft(order, body.lines, body.cartage)
    db.session.commit()
    return order_detail_json(order, _retailer(order))


def _retailer(order: Order) -> Retailer | None:
    """The order's retailer; None for an offline retailer's order until they onboard."""
    return db.session.get(Retailer, order.retailer_id) if order.retailer_id is not None else None
