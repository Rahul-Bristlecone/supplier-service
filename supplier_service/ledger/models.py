from sqlalchemy import Index, UniqueConstraint, false
from supplier_service.common.base_model import BaseModel
from supplier_service.extensions.database import db


class EntryType:
    """What the supplier records in the ledger. Online orders aren't stored: they are read from sent invoices."""

    OPENING_BALANCE = "OpeningBalance"
    OFFLINE_ORDER = "OfflineOrder"
    PAYMENT = "Payment"
    # Raise what the retailer owes; a payment lowers it.
    DEBITS = {OPENING_BALANCE, OFFLINE_ORDER}


# The API's kind for a sent invoice in a statement.
ONLINE_ORDER = "OnlineOrder"

# Customize Retailer › Printing: the paper a retailer's invoices print on. A5 is the A4 layout at A5 size.
PRINT_LAYOUTS = ("A4", "A5")
# Customize Retailer › Printing: which side of the printed invoice Bill To is on. Right: From on the left, then Bill To
# (then Ship To, when shown); Left: Bill To on the left (then Ship To), then From on the right.
BILL_TO_POSITIONS = ("Right", "Left")
PAYMENT_MODES = {"Cash": "Cash", "Upi": "UPI", "Cheque": "Cheque", "BankTransfer": "Bank transfer", "Other": "Other"}


class LedgerAccount(BaseModel):
    """A retailer the supplier keeps a ledger for.

    Connected (online) retailers get one automatically, keyed by retailer_id, and their details come from the
    retailer service. Offline retailers are added by the supplier with their own details; once one onboards,
    linking sets retailer_id, so their offline history and new invoices share one balance.
    """

    __tablename__ = "ledger_accounts"
    __table_args__ = (
        UniqueConstraint("supplier_id", "retailer_id", name="uq_ledger_account_retailer"),
    )
    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id"), nullable=False, index=True)
    # No foreign key: retailers live in the retailer service's schema. Null for an offline retailer.
    retailer_id = db.Column(db.Integer, nullable=True, index=True)
    # Offline retailers' details (an online retailer's own profile takes precedence).
    name = db.Column(db.String(120), nullable=True)
    contact_person = db.Column(db.String(120), nullable=True)
    phone = db.Column(db.String(20), nullable=True)
    address = db.Column(db.String(500), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    # A/C No. (migration 0031): the retailer's number in the supplier's ledger book, unique per supplier ignoring case
    # (checked by the API). Set with an offline retailer's details; linking keeps the account, so it carries over.
    account_no = db.Column(db.String(20), nullable=True)
    # Offline accounts only: an online account shows its retailer's circle and location (retailer_settings).
    circle_id = db.Column(db.Integer, db.ForeignKey("circles.id"), nullable=True, index=True)
    location_id = db.Column(db.Integer, db.ForeignKey("circle_locations.id"), nullable=True, index=True)
    # Customize Retailer › Printing (migration 0029): the paper the retailer's invoices print on (PRINT_LAYOUTS), and
    # whether the printed invoice shows Ship To; and (migration 0035) which side Bill To prints on (BILL_TO_POSITIONS).
    # A new retailer starts on A5, without Ship To, Bill To on the left (migration 0041). The invoice detail sends them
    # for the app's PDF.
    payment_reminder_days = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    payment_reminder_since = db.Column(db.DateTime(timezone=True))
    per_invoice_payments = db.Column(db.Boolean, nullable=False, default=False, server_default=false())
    print_layout = db.Column(db.String(2), nullable=False, default="A5", server_default="A5")
    show_ship_to = db.Column(db.Boolean, nullable=False, default=False, server_default=false())
    bill_to_position = db.Column(db.String(5), nullable=False, default="Left", server_default="Left")


class LedgerEntry(BaseModel):
    """An entry the supplier recorded. Entries aren't deleted: a wrong one is voided, with a reason. The one exception
    is a retailer's last payment, which can be corrected in place (PUT /ledger/entries/<id>)."""

    __tablename__ = "ledger_entries"
    __table_args__ = (
        # An account's entries by day: statements, the payments list (newest first), balances up to a day; migration
        # 0024.
        Index("ix_ledger_entries_account_id_entry_date", "account_id", "entry_date"),
    )
    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("ledger_accounts.id"), nullable=False, index=True)
    entry_type = db.Column(db.String(20), nullable=False)
    # The business day (BUSINESS_TIMEZONE) it belongs to, as written in the ledger book.
    entry_date = db.Column(db.Date, nullable=False, index=True)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    reference = db.Column(db.String(64), nullable=True)  # bill no., cheque no., UPI reference
    payment_mode = db.Column(db.String(20), nullable=True)
    collected_by = db.Column(db.String(120), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    voided_at = db.Column(db.DateTime, nullable=True)
    void_reason = db.Column(db.Text, nullable=True)
    # An offline order the supplier invoiced (ledger/offline_invoices.py): voiding the entry cancels the invoice.
    invoice_id = db.Column(db.Integer, db.ForeignKey("invoices.id"), nullable=True, unique=True)
    account = db.relationship("LedgerAccount", backref=db.backref("entries", lazy="dynamic"))
    invoice = db.relationship("Invoice", foreign_keys=[invoice_id])
    # A payment targets a billed invoice or an amount-only offline order. invoice_id
    # above remains unique and is reserved for the original offline debit.
    payment_invoice_id = db.Column(db.Integer, db.ForeignKey("invoices.id"), index=True)
    payment_order_id = db.Column(db.Integer, db.ForeignKey("ledger_entries.id"), index=True)
    payment_invoice = db.relationship("Invoice", foreign_keys=[payment_invoice_id])
    payment_order = db.relationship("LedgerEntry", remote_side=[id], foreign_keys=[payment_order_id])
