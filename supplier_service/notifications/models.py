from sqlalchemy import Index

from supplier_service.common.base_model import naive_utcnow
from supplier_service.extensions.database import db


class NotificationKind:
    """supplier_notifications.kind values, as the API reports them."""

    ORDER_PLACED = "order_placed"  # written by the retailer service, when a retailer places an order
    INVOICE_ACCEPTED = "invoice_accepted"  # written by the retailer service, when a retailer accepts an invoice
    PACKING_STARTED = "packing_started"
    PACKING_STOPPED = "packing_stopped"
    PACKING_FINISHED = "packing_finished"
    LOW_STOCK = "low_stock"
    EXPIRING_SOON = "expiring_soon"
    PAYMENT_RECORDED = "payment_recorded"  # a Salesman recorded a retailer's payment


class SupplierNotification(db.Model):
    """Something one of the business's people should hear about, worded for them (title and message, shown as they
    are by the app and in its Windows notifications). Written in the same transaction as what it tells of: by this
    service (packing, low stock, a Salesman's payment: notifications/service.py) and by the retailer service (a new
    order, an accepted invoice: it may only insert here, retailers/shared_views.py GRANTS).

    audience is the permission (auth/roles.py) a role needs to see the row: whoever can see what it is about. A row is
    never shown to the person whose action wrote it (actor_user_id; null for the retailer service's rows). order_id,
    invoice_id, product_id or ledger_entry_id is what it is about, for the app to open; the others are null. Never
    changed once written; closing the business deletes them (deletion/service.py). Migrations 0037 and 0039
    (ledger_entry_id).
    """

    __tablename__ = "supplier_notifications"
    __table_args__ = (
        # GET api/notifications: the business's newest first, and those newer than a read marker.
        Index("ix_supplier_notifications_supplier_id_created_at", "supplier_id", "created_at", "id"),
        Index("uq_notification_product_expiry", "product_id", "expiry_key", unique=True),
    )
    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id"), nullable=False)
    kind = db.Column(db.String(32), nullable=False)  # one of NotificationKind
    audience = db.Column(db.String(32), nullable=False)  # a Permission
    title = db.Column(db.String(300), nullable=False)  # "Low stock: " and a product name (up to 255) the longest
    message = db.Column(db.Text, nullable=False)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"), nullable=True)
    invoice_id = db.Column(db.Integer, db.ForeignKey("invoices.id"), nullable=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=True)
    expiry_key = db.Column(db.String(75), nullable=True)  # ISO date + separator + optional 64-character batch
    # A payment's ledger entry. The app opens the entry's account, which it reads at the time: linking an offline
    # retailer moves its entries to the online retailer's account (ledger/routes.py:link_account).
    ledger_entry_id = db.Column(db.Integer, db.ForeignKey("ledger_entries.id"), nullable=True)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("supplier_users.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=naive_utcnow)  # naive UTC, like the other timestamps
