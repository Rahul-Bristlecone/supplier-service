from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, Index, text

from supplier_service.common.base_model import BaseModel
from supplier_service.extensions.database import db

# An invoice no one has finished packing: the to-pack index's condition. The database uses that index only for a query
# that has the same condition of its own (invoices/packing.py:waiting_to_be_packed does).
UNPACKED = text("packed_at IS NULL")


class InvoiceStatus:
    DRAFT = "Draft"
    SENT = "Invoice Sent"
    ACCEPTED = "Accepted"
    REJECTED = "Rejected"
    # Offline invoices (ledger/offline_invoices.py): there is no retailer to accept them.
    ISSUED = "Issued"
    CANCELLED = "Cancelled"


class Invoice(BaseModel):
    """An invoice for an order: a retailer's (retailer_id), or an offline retailer's that the supplier invoiced from
    the ledger (ledger_account_id; ledger/offline_invoices.py). Like its order, an offline invoice gets retailer_id when
    the retailer onboards and the account is linked; until then the retailer service, which reads invoices by
    retailer, doesn't see it.
    """

    __tablename__ = "invoices"
    __table_args__ = (
        CheckConstraint("retailer_id IS NOT NULL OR ledger_account_id IS NOT NULL", name="retailer_or_account"),
        # The invoice list, newest first; migration 0024.
        Index("ix_invoices_supplier_id_invoice_date", "supplier_id", "invoice_date", "id"),
        # The invoices to pack and Pack Next, oldest first: only the invoices not packed yet, so the walk skips the
        # supplier's packed history. It also holds those never to be packed (drafts, cancelled, rejected, and invoices
        # accepted before packing existed, whose packed_at stayed NULL), which the queries' other checks leave out;
        # migration 0036.
        Index(
            "ix_invoices_supplier_id_invoice_date_unpacked", "supplier_id", "invoice_date", "id",
            postgresql_where=UNPACKED, sqlite_where=UNPACKED,
        ),
        # A retailer's invoices by date: the ledger's statement and balances, and the retailer service's invoice list.
        Index("ix_invoices_retailer_id_invoice_date", "retailer_id", "invoice_date"),
    )
    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id"), nullable=False, index=True)
    retailer_id = db.Column(db.Integer, nullable=True, index=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"), nullable=False, index=True, unique=True)
    ledger_account_id = db.Column(db.Integer, db.ForeignKey("ledger_accounts.id"), nullable=True, index=True)
    invoice_number = db.Column(db.String(64), nullable=False, unique=True, index=True)
    invoice_date = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    status = db.Column(db.String(30), nullable=False, default=InvoiceStatus.SENT)
    subtotal = db.Column(db.Numeric(12, 2), nullable=False, default=0)  # the lines' total (the goods)
    # Delivery charged on the invoice. GST applies to it too, at the highest rate among the lines; grand_total is
    # subtotal + cartage + tax_amount (invoices/service.py:invoice_totals).
    cartage = db.Column(db.Numeric(12, 2), nullable=False, default=0, server_default="0")
    # All the GST: cgst_amount + sgst_amount + igst_amount (invoices/gst.py), or for an invoice from before the split
    # (interstate NULL) the one amount it was charged at a single rate.
    tax_amount = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    # Where the goods went (migration 0042): true, to another state (IGST); false, within the supplier's state (CGST +
    # SGST). NULL for an invoice from before, whose GST is one amount (tax_amount) and whose split amounts are 0.
    interstate = db.Column(db.Boolean, nullable=True)
    cgst_amount = db.Column(db.Numeric(12, 2), nullable=False, default=0, server_default="0")
    sgst_amount = db.Column(db.Numeric(12, 2), nullable=False, default=0, server_default="0")
    igst_amount = db.Column(db.Numeric(12, 2), nullable=False, default=0, server_default="0")
    grand_total = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    notes = db.Column(db.Text, nullable=True)
    # The consignment's e-way bill number (12 digits), as Generate Invoice, Send Invoice or Create Invoice recorded it;
    # printed on the invoice. NULL: none (migration 0030).
    e_way_bill_number = db.Column(db.String(12), nullable=True)
    # Offline invoices only: when and why the supplier cancelled it (its ledger entry is voided, its stock returned).
    cancelled_at = db.Column(db.DateTime, nullable=True)
    cancel_reason = db.Column(db.Text, nullable=True)
    # Packing (invoices/packing.py), naive UTC. Who started packing and when: a reservation while the invoice isn't
    # packed (it lapses after packing.HOLD), and afterwards the start of the packing that finished. Who finished it
    # and when: set once. Only a Sent invoice the retailer hasn't accepted, or an offline retailer's Issued one, can be
    # packed.
    packing_by_user_id = db.Column(db.Integer, db.ForeignKey("supplier_users.id"), nullable=True, index=True)
    packing_started_at = db.Column(db.DateTime, nullable=True)
    packed_by_user_id = db.Column(db.Integer, db.ForeignKey("supplier_users.id"), nullable=True, index=True)
    packed_at = db.Column(db.DateTime, nullable=True)
    # The Packer Create Invoice sent this offline invoice to (migration 0028): while it waits to be packed, only they
    # (and the Owner and Managers) see it, unless they stop being an active Packer (invoices/packing.py:open_to).
    # NULL: any packer.
    sent_to_packer_id = db.Column(db.Integer, db.ForeignKey("supplier_users.id"), nullable=True, index=True)
    supplier = db.relationship("Supplier", backref=db.backref("invoices", lazy="dynamic"))
    ledger_account = db.relationship("LedgerAccount")
    packing_by = db.relationship("SupplierUser", foreign_keys=[packing_by_user_id])
    packed_by = db.relationship("SupplierUser", foreign_keys=[packed_by_user_id])
    sent_to_packer = db.relationship("SupplierUser", foreign_keys=[sent_to_packer_id])
    order = db.relationship("Order", backref=db.backref("invoice", uselist=False, lazy="joined"))
    lines = db.relationship("InvoiceLine", back_populates="invoice", cascade="all, delete-orphan")


class InvoiceLine(BaseModel):
    __tablename__ = "invoice_lines"
    __table_args__ = (
        # An order item's line on its order's invoice, found by invoice and product: the Next up queue's customer
        # record sums them (orders/queue.py _add_history); migration 0025.
        Index("ix_invoice_lines_invoice_id_product_id", "invoice_id", "product_id"),
    )
    id = db.Column(db.Integer, primary_key=True)
    invoice_id = db.Column(db.Integer, db.ForeignKey("invoices.id"), nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=False, index=True)
    product_code = db.Column(db.String(64), nullable=False)
    product_name = db.Column(db.String(255), nullable=False)
    # The HSN code the product's category gave it when the line was invoiced (catalogue/hsn.py), kept as its code and
    # name are (migration 0030). NULL: it had none.
    hsn_code = db.Column(db.String(8), nullable=True)
    ordered_quantity = db.Column(db.Integer, nullable=False, default=0)
    invoiced_quantity = db.Column(db.Integer, nullable=False, default=0)
    unit_price = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    line_total = db.Column(db.Numeric(12, 2), nullable=False, default=0)  # the taxable value
    # The GST rate (%) the line was taxed at: its product's when it was invoiced, or 0 on an invoice without GST
    # (migration 0042). NULL on an invoice from before, which was taxed at one rate.
    gst_rate = db.Column(db.Numeric(5, 2), nullable=True)
    invoice = db.relationship("Invoice", back_populates="lines")
    product = db.relationship("Product", backref=db.backref("invoice_lines", lazy="dynamic"))
