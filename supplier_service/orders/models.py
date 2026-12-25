from datetime import datetime, timezone
from sqlalchemy import CheckConstraint, Index, Sequence, UniqueConstraint, text
from supplier_service.common.base_model import BaseModel
from supplier_service.extensions.database import db


class OrderStatus:
    PENDING = "Pending"
    CANCELLED = "Cancelled"
    SUPPLIER_REJECT = "Supplier Reject"
    INVOICE_SENT = "Invoice Sent"
    # An order while its invoice is being packed (invoices/packing.py:follow_packing): it is Invoice Sent from Send
    # Invoice (or an offline invoice's Create Invoice), Packing In Progress from Start Packing (back to Invoice Sent if
    # packing stops), and Fulfilled once packing finishes. The retailer accepting the invoice doesn't change it.
    PACKING = "Packing In Progress"
    IN_TRANSIT = "In-Transit"
    FULFILLED = "Fulfilled"
    VALUES = {
        PENDING,
        CANCELLED,
        SUPPLIER_REJECT,
        INVOICE_SENT,
        PACKING,
        IN_TRANSIT,
        FULFILLED,
    }
    # Orders that count for nothing: no units were or will be shipped against them.
    CLOSED = {SUPPLIER_REJECT, CANCELLED}
    ALLOWED_TRANSITIONS = {
        PENDING: {CANCELLED, SUPPLIER_REJECT, INVOICE_SENT, IN_TRANSIT},
        CANCELLED: set(),
        SUPPLIER_REJECT: set(),
        INVOICE_SENT: {IN_TRANSIT, FULFILLED, PACKING},
        PACKING: {INVOICE_SENT, FULFILLED},
        IN_TRANSIT: {FULFILLED},
        FULFILLED: set(),
    }


# The retailer service's counter for order numbers (ORD-000123). Offline orders take theirs from it too, so a
# retailer's offline and portal orders are one series (orders/service.py:next_order_number). Owned and migrated by the
# retailer service; declared here so the tests' create_all makes one on PostgreSQL.
ORDER_NUMBER_SEQ = Sequence("order_number_seq", schema="retailer", metadata=db.metadata)

# An order the supplier rejected: the rejected-orders index's condition. The database uses that index only for a query
# with the same condition (the retailer service's notifications/service.py:_feed has it).
REJECTED = text(f"status = '{OrderStatus.SUPPLIER_REJECT}'")


class Order(BaseModel):
    """A retailer's order: placed in the Retailer Portal (retailer_id), or an offline retailer's order the supplier
    invoiced from the ledger (ledger_account_id; ledger/offline_invoices.py). When the offline retailer onboards,
    linking their account sets retailer_id too, and the order becomes theirs in the Retailer Portal."""

    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("supplier_id", "order_number", name="uq_supplier_order_number"),
        CheckConstraint("retailer_id IS NOT NULL OR ledger_account_id IS NOT NULL", name="retailer_or_account"),
        # The order list, newest first (and the dashboard's recent orders that aren't pending); migration 0024.
        Index("ix_orders_supplier_id_order_date", "supplier_id", "order_date", "id"),
        # Pending orders: the dashboard's count and recent pending orders, the Next up queue (oldest first) and the
        # list's status filter.
        Index("ix_orders_supplier_id_status", "supplier_id", "status", "order_date"),
        # A retailer's orders, newest first: the retailer service's Orders list; migration 0036.
        Index("ix_orders_retailer_id_order_date", "retailer_id", "order_date", "id"),
        # A retailer's rejected orders: the retailer service's notifications (its order_rejected rows and their unread
        # count), asked for every 30 seconds, read only these instead of every order the retailer ever placed; migration
        # 0037.
        Index(
            "ix_orders_retailer_id_rejected_at_rejected", "retailer_id", "rejected_at",
            postgresql_where=REJECTED, sqlite_where=REJECTED,
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id"), nullable=False, index=True)
    retailer_id = db.Column(db.Integer, nullable=True, index=True)
    ledger_account_id = db.Column(db.Integer, db.ForeignKey("ledger_accounts.id"), nullable=True, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=False, index=True)
    store_id = db.Column(db.Integer, nullable=True, index=True)
    order_number = db.Column(db.String(64), nullable=False)
    status = db.Column(db.String(50), nullable=False, default=OrderStatus.PENDING)
    order_date = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    ordered_qty = db.Column(db.Integer, nullable=False, default=0)
    invoiced_qty = db.Column(db.Integer, nullable=False, default=0)
    price = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    total_amount = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    notes = db.Column(db.Text, nullable=True)
    invoice_number = db.Column(db.String(64), nullable=True)
    rejection_reason = db.Column(db.Text, nullable=True)
    # When the supplier rejected it (Supplier Reject: orders/service.py:reject_order, or closing the business,
    # deletion/service.py), naive UTC; NULL for any other status. The retailer service's notifications date the
    # rejection by it. Migration 0037 set it to updated_at for the orders rejected before.
    rejected_at = db.Column(db.DateTime, nullable=True)
    supplier = db.relationship("Supplier", backref=db.backref("orders", lazy="dynamic"))
    product = db.relationship("Product", backref=db.backref("orders", lazy="dynamic"))
    ledger_account = db.relationship("LedgerAccount")
    items = db.relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")


class OrderItem(BaseModel):
    __tablename__ = "order_items"
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"), nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=False, index=True)
    quantity = db.Column(db.Integer, nullable=False, default=1)
    unit_price = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    total_amount = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    order = db.relationship("Order", back_populates="items")
    product = db.relationship("Product", backref=db.backref("order_items", lazy="dynamic"))
