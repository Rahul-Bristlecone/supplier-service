from flask import Blueprint
from sqlalchemy import func, select

from supplier_service.auth.roles import Permission, requires
from supplier_service.catalogue.models import Product
from supplier_service.common.security import current_supplier, require_supplier
from supplier_service.extensions.database import db
from supplier_service.invoices.models import Invoice, InvoiceStatus
from supplier_service.orders.models import Order, OrderStatus
from supplier_service.orders.schemas import order_json, order_rows
from supplier_service.retailers.models import SupplierConnection

bp = Blueprint("dashboard", __name__, url_prefix="/api")
bp.before_request(require_supplier)

RECENT_ORDERS = 15


@bp.get("/dashboard")
@requires(Permission.ORDERS_VIEW)  # a Packer's dashboard is the invoices waiting to be packed (GET /api/invoices/to-pack)
def dashboard():
    supplier_id = current_supplier().id

    def count(column, *conditions):
        return select(func.count(column)).where(*conditions).scalar_subquery()

    # The four figures in one statement.
    products, retailers, pending, invoices = db.session.execute(
        select(
            count(Product.id, Product.supplier_id == supplier_id, Product.is_active.is_(True)),
            count(SupplierConnection.id, SupplierConnection.supplier_id == supplier_id),
            count(Order.id, Order.supplier_id == supplier_id, Order.status == OrderStatus.PENDING),
            count(
                Invoice.id, Invoice.supplier_id == supplier_id,
                Invoice.status.not_in((InvoiceStatus.DRAFT, InvoiceStatus.CANCELLED)),  # offline ones count once issued
            ),
        )
    ).one()
    return {
        "totalProducts": products or 0,
        "totalRetailers": retailers or 0,
        "pendingOrders": pending or 0,
        "invoicesSent": invoices or 0,
        "orders": [order_json(*row) for row in recent_orders(supplier_id)],
    }


def recent_orders(supplier_id: int) -> list:
    """order_rows for the dashboard: the RECENT_ORDERS most recent, pending ones first, then newest first (order date,
    then id). Two statements, each read in order from an index instead of sorting all the supplier's orders: the
    pending ones (ix_orders_supplier_id_status), then, if there are fewer than RECENT_ORDERS, the others
    (ix_orders_supplier_id_order_date)."""
    newest = (Order.order_date.desc(), Order.id.desc())
    pending = db.session.execute(
        order_rows(supplier_id).where(Order.status == OrderStatus.PENDING).order_by(*newest).limit(RECENT_ORDERS)
    ).all()
    if len(pending) == RECENT_ORDERS:
        return pending
    others = order_rows(supplier_id).where(Order.status != OrderStatus.PENDING)
    if pending:
        # An order invoiced or rejected between the two statements would otherwise be listed twice.
        others = others.where(Order.id.not_in([order.id for order, _ in pending]))
    return pending + db.session.execute(others.order_by(*newest).limit(RECENT_ORDERS - len(pending))).all()
