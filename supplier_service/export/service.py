"""Export My Data: the signed-in user's data as plain tables, which the desktop app writes into an Excel workbook.

The app has one workbook writer for its three portals, so retailer-service and sales-service answer the same shape:
{"sheets": [{"name", "columns", "rows"}]}. A cell is a string, a number or null: money and quantities are numbers, yes/no
values "Yes" or "No", timestamps "YYYY-MM-DD HH:MM:SS" in UTC under a header ending " (UTC)", calendar dates
"YYYY-MM-DD". Each sheet says what the app shows for the same things (the columns come from the endpoints' JSON).

Only the Owner exports, any section; every other role is refused (403, before anything is read). Sheets come in
SECTIONS' order, whatever order they were asked for, and a section with no data still gives its sheets (columns, no
rows).

Never exported: password hashes, sessions and refresh tokens, emailed codes, connection codes, the logo's and product
images' bytes (the logo is Yes/No, an image its URL), and anything of another supplier's.

Each sheet is one query, the ledger's balances a few grouped ones: the statements a request takes don't grow with the
data (tests/unit/test_query_counts.py).
"""

import re
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import aliased, selectinload

from supplier_service.auth.models import Supplier, SupplierUser
from supplier_service.auth.roles import Role
from supplier_service.catalogue.hsn import invoiced_hsn_codes
from supplier_service.catalogue.images import product_image_url
from supplier_service.catalogue.models import Category, Product, ProductContent
from supplier_service.catalogue.schemas import EXPIRY_TYPE_LABELS
from supplier_service.circles.models import Circle, CircleLocation
from supplier_service.common.errors import ApiError
from supplier_service.extensions.database import db
from supplier_service.inventory.models import Inventory, InventoryTransaction, ReferenceType, TransactionType
from supplier_service.inventory.service import held_quantity, is_low_stock
from supplier_service.invoices.models import Invoice, InvoiceLine, InvoiceStatus
from supplier_service.invoices.schemas import invoice_json
from supplier_service.invoices.service import tax_rate
from supplier_service.ledger.models import ONLINE_ORDER, PAYMENT_MODES, EntryType, LedgerAccount, LedgerEntry
from supplier_service.ledger.routes import _account_rows
from supplier_service.ledger.schemas import _description, account_json, account_name
from supplier_service.ledger.service import (
    ZERO, business_day, ensure_online_accounts, last_payments, opening_balances, sent_invoices, totals,
)
from supplier_service.notes.models import RetailerNote
from supplier_service.orders.models import Order, OrderItem
from supplier_service.orders.schemas import order_json, order_rows
from supplier_service.pricing.models import PriceGroup, ProductPrice
from supplier_service.retailers.models import InvoiceAcceptance, OrderDelivery, Retailer
from supplier_service.retailers.routes import retailer_json
from supplier_service.retailers.service import delivery_json, offline_delivery_json, retailer_rows, same_retailer

ACCOUNT = "account"
# The sections, in the order their sheets come.
SECTIONS = (ACCOUNT, "users", "products", "inventory", "retailers", "orders", "invoices", "ledger")

OWNER_ONLY = "Only the owner can export the business's data."

_REFERENCE_TYPES = {
    ReferenceType.OPENING_STOCK: "Opening stock", ReferenceType.ADJUSTMENT: "Adjustment", ReferenceType.INVOICE: "Invoice",
    ReferenceType.COMBO_PACK: "Combo packed", ReferenceType.COMBO_UNPACK: "Combo unpacked",
}


def requested_sections(values: list[str], role: str) -> set[str]:
    """The sections asked for in `sections` (each value comma-separated, spaces ignored), checked: 403 for any role but
    the Owner, whatever was asked for; then 400 for an unknown id (the first). None asked for: every section."""
    if role != Role.OWNER:
        raise ApiError(403, OWNER_ONLY, code="forbidden")
    ids = [part.strip() for value in values for part in value.split(",")]
    ids = [section for section in ids if section]
    for section in ids:
        if section not in SECTIONS:
            raise ApiError(400, f"Unknown export section: {section}.")
    return set(ids or SECTIONS)


def export_sheets(sections: set[str], supplier: Supplier, user: SupplierUser) -> list[dict]:
    """The sheets of `sections` (already checked), in SECTIONS' order."""
    supplier_id = supplier.id  # read now: the ledger may commit (ensure_online_accounts), which expires the row
    sheets = []
    for section in SECTIONS:
        if section in sections:
            sheets += _account(supplier, user) if section == ACCOUNT else _BUILDERS[section](supplier_id)
    return sheets


# -- cells -------------------------------------------------------------------------------------------


def stamp(value: datetime | None) -> str | None:
    """A timestamp as "YYYY-MM-DD HH:MM:SS" in UTC (naive values from the database are UTC)."""
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%d %H:%M:%S")


def day(value: date | datetime | None) -> str | None:
    """A calendar date as "YYYY-MM-DD"."""
    if value is None:
        return None
    return (value.date() if isinstance(value, datetime) else value).isoformat()


# Names the app words its own way (its StatusText), rather than one capital per word.
_LABELS = {"PackingInProgress": "Packing in Progress"}


def humanize(value: str | None) -> str | None:
    """An API enum as the app shows it: "SupplierRejected" → "Supplier Rejected" (the client's StatusText)."""
    if not value:
        return None
    return _LABELS.get(value) or re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", value)


def _cell(value):
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, str):
        return value or None
    if value is None or isinstance(value, (int, float, Decimal)):
        return value
    raise TypeError(f"An export cell can't hold a {type(value).__name__}.")


def _sheet(name: str, columns: tuple[str, ...], rows) -> dict:
    body = []
    for row in rows:
        if len(row) != len(columns):
            raise ValueError(f"A row of {name} has {len(row)} cells for {len(columns)} columns.")
        body.append([_cell(value) for value in row])
    return {"name": name, "columns": list(columns), "rows": body}


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo is not None else value


# -- sections ----------------------------------------------------------------------------------------


def _account(supplier: Supplier, user: SupplierUser) -> list[dict]:
    """The business, then the Owner's own user. Both rows are already loaded (common/security.py), so this takes no
    query; the logo is Yes/No without loading its bytes."""
    fields = [
        ("Supplier code", supplier.supplier_code),
        ("Company name", supplier.company_name),
        ("Trading currency", supplier.trading_currency),
        ("UPI ID", supplier.upi_id),
        ("UPI merchant name", supplier.upi_merchant_name),
        ("Contact person", supplier.contact_person),
        ("Email", supplier.email),
        ("Phone", supplier.phone),
        ("Address", supplier.address),
        ("City", supplier.city),
        ("State", supplier.state),
        ("Country", supplier.country),
        ("Postal code", supplier.postal_code),
        ("GST number", supplier.gst_number),
        ("Logo", supplier.logo_content_type is not None),  # set with the logo, and cleared with it
        ("Registered (UTC)", stamp(supplier.created_at)),
        ("Email verified (UTC)", stamp(supplier.email_verified_at)),
        ("Privacy policy version", supplier.privacy_policy_version),
        ("Privacy policy accepted (UTC)", stamp(supplier.privacy_policy_accepted_at)),
        ("Promotional offers", supplier.marketing_opt_in),
        ("Your name", user.display_name),
        ("Your email", user.email),
        ("Your role", user.role),
        ("Last sign-in (UTC)", stamp(user.last_sign_in_at)),
    ]
    return [_sheet("Account", ("Field", "Value"), fields)]


def _users(supplier_id: int) -> list[dict]:
    """As the Users page lists them: the owner first, then by name; users who deleted their data aren't."""
    users = db.session.execute(
        select(SupplierUser, Circle.name)
        .outerjoin(Circle, Circle.id == SupplierUser.circle_id)
        .where(SupplierUser.supplier_id == supplier_id, SupplierUser.deleted_at.is_(None))
        .order_by(case((SupplierUser.role == Role.OWNER, 0), else_=1), func.lower(SupplierUser.display_name), SupplierUser.id)
    )
    return [_sheet(
        "Users", ("Name", "Email", "Role", "Circle", "Active", "Added (UTC)", "Last sign-in (UTC)"),
        ((u.display_name, u.email, u.role, circle, u.is_active, stamp(u.created_at), stamp(u.last_sign_in_at))
         for u, circle in users),
    )]


def _products(supplier_id: int) -> list[dict]:
    """The catalogue by product code, each price a product has in a price group (Standard first), and what's in each
    combo (inventory/combos.py), in the order it was given. A product's HSN code is the one its category gives it
    (catalogue/hsn.py), as its invoices take it."""
    hsn_codes = invoiced_hsn_codes(supplier_id)
    products = db.session.execute(
        select(Product, Category.category_name)
        .outerjoin(Category, Category.id == Product.category_id)
        .where(Product.supplier_id == supplier_id)
        .order_by(Product.product_code, Product.id)
    )
    prices = db.session.execute(
        select(
            Product.product_code, Product.product_name, PriceGroup.group_name, ProductPrice.unit_price,
            ProductPrice.effective_from, ProductPrice.effective_to,
        )
        .select_from(ProductPrice)
        .join(Product, Product.id == ProductPrice.product_id)
        .join(PriceGroup, PriceGroup.id == ProductPrice.price_group_id)
        .where(Product.supplier_id == supplier_id, PriceGroup.supplier_id == supplier_id)
        .order_by(Product.product_code, Product.id, PriceGroup.is_default.desc(), PriceGroup.id)
    )
    combo, part = aliased(Product), aliased(Product)
    contents = db.session.execute(
        select(ProductContent, combo, part)
        .join(combo, combo.id == ProductContent.combo_product_id)
        .join(part, part.id == ProductContent.part_product_id)
        .where(combo.supplier_id == supplier_id)
        .order_by(combo.product_code, combo.id, ProductContent.id)
    )
    return [
        _sheet(
            "Products",
            ("Product code", "Name", "Description", "Category", "Unit", "Barcode", "Batch number", "Expiry type",
             "Expiry date", "HSN code", "GST rate (%)", "Reorder level", "Active", "Image URL"),
            (
                (p.product_code, p.product_name, p.description, category, p.unit_of_measure, p.barcode, p.batch_number,
                 EXPIRY_TYPE_LABELS.get(p.expiry_type), day(p.expiry_date), hsn_codes.get(p.category_id), p.gst_rate,
                 p.reorder_level, p.is_active, product_image_url(p.image_filename))
                for p, category in products
            ),
        ),
        _sheet(
            "Prices", ("Product code", "Product name", "Price group", "Price", "Effective from", "Effective to"),
            ((code, name, group, price, day(start), day(end)) for code, name, group, price, start, end in prices),
        ),
        _sheet(
            "Combo contents", ("Combo code", "Combo name", "Product code", "Product name", "Quantity in one"),
            (
                (combo.product_code, combo.product_name, part.product_code, part.product_name, line.quantity)
                for line, combo, part in contents
            ),
        ),
    ]


def _inventory(supplier_id: int) -> list[dict]:
    """Stock per product (as GET api/inventory), and every stock movement, oldest first, with the product's balance
    after it (as a product's stock history)."""
    stock = db.session.execute(
        select(Inventory, Product, held_quantity())
        .join(Product, Product.id == Inventory.product_id)
        .where(Product.supplier_id == supplier_id)
        .order_by(Product.product_code, Product.id)
    )
    signed = case(
        (InventoryTransaction.transaction_type == TransactionType.STOCK_ADDED, InventoryTransaction.quantity),
        else_=-InventoryTransaction.quantity,
    )
    balance = func.sum(signed).over(
        partition_by=InventoryTransaction.product_id, order_by=(InventoryTransaction.created_at, InventoryTransaction.id),
    )
    movements = db.session.execute(
        select(InventoryTransaction, Product.product_code, Product.product_name, balance)
        .join(Product, Product.id == InventoryTransaction.product_id)
        .where(Product.supplier_id == supplier_id)
        .order_by(InventoryTransaction.created_at, InventoryTransaction.id)
    )
    return [
        _sheet(
            "Inventory",
            ("Product code", "Product name", "On hand", "Reserved", "Cart holds", "Available", "Reorder level", "Low stock",
             "Last updated (UTC)"),
            (
                (p.product_code, p.product_name, i.on_hand_quantity, i.reserved_quantity, held, i.available_quantity - held,
                 p.reorder_level, is_low_stock(i.available_quantity, p.reorder_level), stamp(i.last_updated or i.updated_at))
                for i, p, held in stock
            ),
        ),
        _sheet(
            "Stock movements",
            ("Date (UTC)", "Product code", "Product name", "Type", "Quantity", "Balance after", "Reference type",
             "Reference", "Remarks"),
            (
                (stamp(t.created_at), code, name, humanize(t.transaction_type), t.quantity, balance_after,
                 _REFERENCE_TYPES.get(t.reference_type, t.reference_type), t.reference_id, t.remarks)
                for t, code, name, balance_after in movements
            ),
        ),
    ]


RETAILER_COLUMNS = (
    "Retailer code", "Name", "Online", "Status", "Contact person", "Email", "Phone", "Address", "City", "State",
    "Postal code", "Country", "GST number", "Price group", "GST applicable", "Circle", "Location", "Connected (UTC)",
)


def _retailers(supplier_id: int) -> list[dict]:
    """The connected retailers (as GET api/retailers), then the offline retailers the supplier keeps a ledger for, each
    by name."""
    rows = []
    for connection, retailer, group, gst, circle, location in db.session.execute(retailer_rows(supplier_id)):
        r = retailer_json(connection, retailer, group, bool(gst), circle, location)
        rows.append((
            r["retailerCode"], r["name"], True, r["status"], r["contactPerson"], r["email"], r["phone"], r["address"],
            r["city"], r["state"], r["postalCode"], r["country"], r["gstNumber"], r["priceGroupName"], r["gstApplicable"],
            r["circleName"], r["locationName"], stamp(connection.connected_at),
        ))
    offline = db.session.execute(
        select(LedgerAccount, Circle.name, CircleLocation.name)
        .outerjoin(Circle, Circle.id == LedgerAccount.circle_id)
        .outerjoin(CircleLocation, CircleLocation.id == LedgerAccount.location_id)
        .where(LedgerAccount.supplier_id == supplier_id, LedgerAccount.retailer_id.is_(None))
        .order_by(func.lower(LedgerAccount.name), LedgerAccount.id)
    )
    for account, circle, location in offline:
        rows.append((
            None, account.name, False, None, account.contact_person, None, account.phone, account.address, None, None,
            None, None, None, None, None, circle, location, None,
        ))
    return [_sheet("Retailers", RETAILER_COLUMNS, rows)]


def _orders(supplier_id: int) -> list[dict]:
    """Every order, oldest first (as GET api/orders and the order detail), and their lines."""
    orders = db.session.execute(
        order_rows(supplier_id)
        .add_columns(Retailer.retailer_code, Invoice.invoice_number, OrderDelivery, LedgerAccount)
        .outerjoin(Invoice, and_(Invoice.order_id == Order.id, Invoice.status != InvoiceStatus.DRAFT))
        .outerjoin(OrderDelivery, OrderDelivery.order_id == Order.id)
        .order_by(Order.order_date, Order.id)
    )
    lines = db.session.execute(
        select(
            Order.order_number, Product.product_code, Product.product_name, OrderItem.quantity, OrderItem.unit_price,
            OrderItem.total_amount,
        )
        .select_from(OrderItem)
        .join(Order, Order.id == OrderItem.order_id)
        .join(Product, Product.id == OrderItem.product_id)
        .where(Order.supplier_id == supplier_id)
        .order_by(Order.order_date, Order.id, OrderItem.id)
    )
    rows = []
    for order, retailer_name, retailer_code, invoice_number, delivery, account in orders:
        o = order_json(order, retailer_name)
        # Deliver To as the order detail has it (retailers/service.py:order_delivery_json).
        if delivery is not None:
            deliver_to = delivery_json(delivery)
        else:
            deliver_to = offline_delivery_json(account) if order.ledger_account_id is not None and account else None
        rows.append((
            o["orderNumber"], stamp(order.order_date), o["retailerName"], retailer_code, o["isOffline"],
            humanize(o["status"]), order.total_amount, invoice_number, order.notes, order.rejection_reason,
            _one_line(deliver_to),
        ))
    return [
        _sheet(
            "Orders",
            ("Order number", "Order date (UTC)", "Retailer", "Retailer code", "Offline", "Status", "Amount",
             "Invoice number", "Notes", "Rejection reason", "Deliver to"),
            rows,
        ),
        _sheet(
            "Order lines", ("Order number", "Product code", "Product name", "Quantity", "Unit price", "Line total"), lines,
        ),
    ]


def _one_line(address: dict | None) -> str | None:
    if address is None:
        return None
    parts = (address[key] for key in ("name", "address", "city", "state", "postalCode", "country"))
    return ", ".join(part for part in parts if part) or None


def _invoices(supplier_id: int) -> list[dict]:
    """Every invoice but drafts (which no list shows), oldest first, as the Owner sees them, and their lines."""
    packed_by, packing_by, sent_to = aliased(SupplierUser), aliased(SupplierUser), aliased(SupplierUser)
    invoices = db.session.execute(
        select(
            Invoice, Order.order_number, func.coalesce(Retailer.business_name, LedgerAccount.name),
            InvoiceAcceptance.id.is_not(None), packed_by.display_name, packing_by.display_name, sent_to.display_name,
            Order.status,
        )
        .outerjoin(Order, Order.id == Invoice.order_id)
        .outerjoin(Retailer, Retailer.id == Invoice.retailer_id)
        .outerjoin(LedgerAccount, LedgerAccount.id == Invoice.ledger_account_id)
        .outerjoin(InvoiceAcceptance, InvoiceAcceptance.invoice_id == Invoice.id)
        .outerjoin(packed_by, packed_by.id == Invoice.packed_by_user_id)
        .outerjoin(packing_by, packing_by.id == Invoice.packing_by_user_id)
        .outerjoin(sent_to, sent_to.id == Invoice.sent_to_packer_id)
        .where(Invoice.supplier_id == supplier_id, Invoice.status != InvoiceStatus.DRAFT)
        .order_by(Invoice.invoice_date, Invoice.id)
        .options(selectinload(Invoice.lines))  # tax_rate reads the lines' GST rates: one query for them all
    )
    lines = db.session.execute(
        select(
            Invoice.invoice_number, InvoiceLine.product_code, InvoiceLine.product_name, InvoiceLine.hsn_code,
            InvoiceLine.ordered_quantity, InvoiceLine.invoiced_quantity, InvoiceLine.unit_price, InvoiceLine.line_total,
            InvoiceLine.gst_rate,
        )
        .select_from(InvoiceLine)
        .join(Invoice, Invoice.id == InvoiceLine.invoice_id)
        .where(Invoice.supplier_id == supplier_id, Invoice.status != InvoiceStatus.DRAFT)
        .order_by(Invoice.invoice_date, Invoice.id, InvoiceLine.id)
    )
    rows = []
    for invoice, order_number, retailer_name, accepted, packed_by_name, packing_by_name, sent_to_name, order_status in invoices:
        i = invoice_json(invoice, order_number, retailer_name, bool(accepted), packed_by_name, packing_by_name, sent_to_name,
                         order_status)
        rows.append((
            i["invoiceNumber"], stamp(invoice.invoice_date), order_number, invoice.e_way_bill_number, i["retailerName"],
            i["isOffline"],
            humanize(i["status"]), invoice.subtotal, invoice.cartage, tax_rate(invoice) * 100, invoice.tax_amount,
            SUPPLY.get(invoice.interstate), invoice.cgst_amount, invoice.sgst_amount, invoice.igst_amount,
            invoice.grand_total, invoice.notes, humanize(i["packingStatus"]), i["sentToPacker"], i["packedBy"],
            stamp(invoice.packed_at),
            stamp(invoice.cancelled_at), invoice.cancel_reason,
        ))
    return [
        _sheet(
            "Invoices",
            ("Invoice number", "Invoice date (UTC)", "Order number", "E-way bill number", "Retailer", "Offline", "Status",
             "Subtotal", "Cartage", "GST rate (%)", "GST", "Supply", "CGST", "SGST", "IGST", "Grand total", "Notes", "Packing status", "Sent to packer",
             "Packed by", "Packed (UTC)", "Cancelled (UTC)", "Cancel reason"),
            rows,
        ),
        _sheet(
            "Invoice lines",
            ("Invoice number", "Product code", "Product name", "HSN code", "Ordered quantity", "Invoiced quantity",
             "Unit price", "Line total", "GST rate (%)"),
            lines,
        ),
    ]


# The Invoices sheet's Supply column (invoices/gst.py); blank for an invoice from before the split.
SUPPLY = {False: "Within the state (CGST + SGST)", True: "Interstate (IGST)"}

LEDGER_ENTRY_COLUMNS = (
    "Account", "Date", "Type", "Description", "Reference", "Payment mode", "Collected by", "Notes", "Debit", "Credit",
    "Balance", "Voided", "Void reason", "Recorded (UTC)",
)


def _ledger(supplier_id: int) -> list[dict]:
    """The ledger accounts by name, with their balances (as GET api/ledger/accounts), and each account's statement from
    the start: its recorded entries and its sent online invoices, with the running balance (voided entries don't move
    it), so an account's last balance is its Balance."""
    ensure_online_accounts(supplier_id)  # as the Ledger page does: every connected or invoiced retailer has an account
    balances, paid, openings = totals(supplier_id), last_payments(supplier_id), opening_balances(supplier_id)
    accounts = sorted(
        (
            account_json(account, retailer, circle, location, balances[account.id].net, paid.get(account.id),
                         openings.get(account.id))
            for account, retailer, circle, location in db.session.execute(_account_rows(supplier_id))
        ),
        key=lambda a: (a["name"].lower(), a["id"]),
    )
    account_rows = [
        (a["name"], a["accountNo"], a["isOnline"], a["retailerCode"], a["contactPerson"], a["phone"], a["address"],
         a["notes"], a["circleName"], a["locationName"], a["openingBalance"],
         day(openings[a["id"]][0]) if a["id"] in openings else None, day(paid[a["id"]][0]) if a["id"] in paid else None,
         a["lastPaymentAmount"], a["balance"], a["printLayout"], a["showShipTo"], a["billToPosition"])
        for a in accounts
    ]

    # Per account: (sort key, debit, credit, voided, the row's other cells), sorted as a statement is: by day, an
    # opening balance first in its day, then in the order recorded.
    statement = defaultdict(list)
    entries = db.session.execute(
        select(LedgerEntry, Order.order_number)
        .join(LedgerAccount, LedgerAccount.id == LedgerEntry.account_id)
        .outerjoin(Invoice, Invoice.id == LedgerEntry.invoice_id)
        .outerjoin(Order, Order.id == Invoice.order_id)
        .where(LedgerAccount.supplier_id == supplier_id)
    )
    for entry, order_number in entries:
        debit = entry.entry_type in EntryType.DEBITS
        description = (
            f"Offline order {order_number}, invoice {entry.reference}" if entry.invoice_id is not None
            else _description(entry)
        )
        key = (entry.entry_date, entry.entry_type != EntryType.OPENING_BALANCE, _naive_utc(entry.created_at), 0, entry.id)
        statement[entry.account_id].append((
            key, entry.amount if debit else ZERO, ZERO if debit else entry.amount, entry.voided_at is not None,
            (day(entry.entry_date), humanize(entry.entry_type), description, entry.reference,
             PAYMENT_MODES.get(entry.payment_mode, entry.payment_mode), entry.collected_by, entry.notes),
            (entry.void_reason, stamp(entry.created_at)),
        ))
    invoices = db.session.execute(
        select(
            LedgerAccount.id, Invoice.id, Invoice.invoice_number, Invoice.invoice_date, Invoice.grand_total,
            Order.order_number,
        )
        .select_from(Invoice)
        .join(LedgerAccount, same_retailer(Invoice, LedgerAccount))
        .join(Order, Order.id == Invoice.order_id)
        .where(LedgerAccount.supplier_id == supplier_id, sent_invoices())
    )
    for account_id, invoice_id, number, sent_at, grand_total, order_number in invoices:
        business_date = business_day(sent_at)
        statement[account_id].append((
            (business_date, True, _naive_utc(sent_at), 1, invoice_id), grand_total, ZERO, False,
            (day(business_date), humanize(ONLINE_ORDER), f"Online order {order_number}", number, None, None, None),
            (None, stamp(sent_at)),
        ))

    entry_rows = []
    for a in accounts:
        balance = ZERO
        for _, debit, credit, voided, cells, trailer in sorted(statement[a["id"]], key=lambda line: line[0]):
            if not voided:
                balance += debit - credit
            entry_rows.append((a["name"], *cells, debit, credit, None if voided else balance, voided, *trailer))

    # The Notes page's notes, by retailer, then as they were added.
    notes = db.session.execute(
        select(RetailerNote, LedgerAccount, Retailer)
        .join(LedgerAccount, LedgerAccount.id == RetailerNote.account_id)
        .outerjoin(Retailer, Retailer.id == LedgerAccount.retailer_id)
        .where(LedgerAccount.supplier_id == supplier_id)
    )
    note_rows = sorted(
        ((account_name(account, retailer), note.description, stamp(note.created_at), stamp(note.edited_at), note.id)
         for note, account, retailer in notes),
        key=lambda row: (row[0].lower(), row[2], row[4]),
    )
    return [
        _sheet(
            "Ledger accounts",
            ("Name", "A/C no.", "Online", "Retailer code", "Contact person", "Phone", "Address", "Notes", "Circle",
             "Location", "Opening balance", "Opening balance date", "Last payment date", "Last payment amount", "Balance",
             "Printing layout", "Show Ship To", "Bill To position"),
            account_rows,
        ),
        _sheet("Ledger entries", LEDGER_ENTRY_COLUMNS, entry_rows),
        _sheet("Retailer notes", ("Retailer", "Description", "Added (UTC)", "Edited (UTC)"),
               [row[:4] for row in note_rows]),
    ]


_BUILDERS = {
    "users": _users,
    "products": _products,
    "inventory": _inventory,
    "retailers": _retailers,
    "orders": _orders,
    "invoices": _invoices,
    "ledger": _ledger,
}
