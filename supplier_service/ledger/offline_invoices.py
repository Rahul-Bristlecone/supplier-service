"""Invoices for offline retailers: orders taken outside the Retailer Portal (by phone, at the counter).

- Only an offline ledger account (no retailer_id) gets one: connected retailers order through the Retailer Portal,
  and their invoices come from Orders. The retailer service reads orders and invoices by retailer, so it sees an
  offline retailer's only after linking.
- The supplier picks products, quantities and prices (a price defaults to the Standard group's current price),
  whether GST applies (each product's rate, or none) and whether the goods go to another state (IGST) or stay within
  the supplier's (CGST + SGST; the default, since the account's address has no state: invoices/gst.py). It is an order like a portal one: numbered in the same series (ORD-000123,
  orders/service.py:next_order_number), with its lines, for the account (ledger_account_id; no retailer_id yet). Its
  status is Invoice Sent (Invoiced in the app), then Packing In Progress while its invoice is being packed, and
  Fulfilled once packed (invoices/packing.py:follow_packing). Its invoice takes the next number in the supplier's series, is dated now, and has status Issued
  (Invoiced in the app, and Accepted once packed: invoices/schemas.py:api_status): there is no one to accept it. Deliver To is the retailer's own address.
- When the retailer onboards, linking the account (POST api/ledger/accounts/{id}/link) gives these orders and invoices
  the retailer's id: they become the retailer's, in the Retailer Portal too, and the ledger carries on as one balance.
- What it bills is an offline order in the ledger: an OfflineOrder entry for the grand total, dated the business day,
  referencing the invoice. So the retailer's balance, today's orders and the day book count it like any offline order.
- The goods leave stock: each line's quantity, refused when more than is available (on hand less what pending online
  orders reserve).
- It can be sent to one of the supplier's active Packers (packerId; invoice_packers lists them): while it waits to be
  packed, only that Packer, the Owner and Managers see it (invoices/packing.py:open_to). Without one, any packer can.
- It can carry the consignment's e-way bill number (eWayBillNumber: 12 digits, checked by the route), printed on the
  invoice. Each line keeps the HSN code its product's category gives it (catalogue/hsn.py), as it keeps the code and
  name.
- Cancelling (with a reason) marks it and its order Cancelled, voids its ledger entry and returns its stock. Voiding
  the entry from the ledger does the same.
"""

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select

from supplier_service.auth.models import SupplierUser
from supplier_service.auth.roles import Role
from supplier_service.catalogue.hsn import invoiced_hsn_codes
from supplier_service.catalogue.models import Product
from supplier_service.common.base_model import naive_utcnow, utcnow
from supplier_service.common.errors import ApiError
from supplier_service.common.http import matches
from supplier_service.extensions.database import db
from supplier_service.inventory.models import Inventory, ReferenceType, TransactionType
from supplier_service.inventory.service import held_quantity, lock_inventory, record_movement, receive_lot, stock_json
from supplier_service.invoices.models import Invoice, InvoiceLine, InvoiceStatus
from supplier_service.invoices.packing import is_active_packer
from supplier_service.invoices.service import (
    MONEY, checked_cartage, checked_price, invoice_totals, lock_numbering, next_invoice_number,
)
from supplier_service.ledger.models import EntryType, LedgerAccount, LedgerEntry
from supplier_service.ledger.service import business_today
from supplier_service.orders.models import Order, OrderItem, OrderStatus
from supplier_service.orders.service import next_order_number
from supplier_service.pricing.models import ProductPrice
from supplier_service.pricing.service import current_price, standard_group_id

ONLINE_ACCOUNT = "Connected retailers order through the Retailer Portal. Invoice their orders from Orders."
NO_LINES = "Add at least one product."
ONLY_OFFLINE = "Only offline invoices can be cancelled."
ALREADY_CANCELLED = "This invoice is already cancelled."
NOT_A_PACKER = "Choose one of your active packers, or Any packer."
MAX_PRODUCTS = 50


@dataclass
class Line:
    product_id: int
    quantity: int
    unit_price: Decimal


def invoice_products(supplier_id: int, search: str | None, limit: int) -> list[dict]:
    """The supplier's active products matching code, name or barcode, by name, for the invoice's product search, each
    with its Standard price today (null without one), in one query."""
    stmt = (
        select(Product, Inventory.available_quantity, held_quantity(), ProductPrice.unit_price)
        .outerjoin(Inventory, Inventory.product_id == Product.id)
        .outerjoin(ProductPrice, current_price(Product.id, standard_group_id(supplier_id)))
        .where(Product.supplier_id == supplier_id, Product.is_active.is_(True))
        .order_by(func.lower(Product.product_name), Product.id)
        .limit(max(1, min(limit, MAX_PRODUCTS)))
    )
    if search:
        stmt = stmt.where(matches(search, Product.product_code, Product.product_name, Product.barcode))
    return [
        {
            "productId": product.id,
            "productCode": product.product_code,
            "productName": product.product_name,
            "unitOfMeasure": product.unit_of_measure,
            "price": price,
            "gstRate": product.gst_rate,
            **stock_json(available, product.reorder_level, held),
        }
        for product, available, held, price in db.session.execute(stmt)
    ]


def invoice_packers(supplier_id: int) -> list[dict]:
    """The Packers an offline invoice can be sent to: the supplier's active Packers, by name."""
    rows = db.session.execute(
        select(SupplierUser.id, SupplierUser.display_name)
        .where(
            SupplierUser.supplier_id == supplier_id, SupplierUser.role == Role.PACKER,
            SupplierUser.is_active.is_(True), SupplierUser.deleted_at.is_(None),
        )
        .order_by(func.lower(SupplierUser.display_name), SupplierUser.id)
    )
    return [{"id": user_id, "displayName": name} for user_id, name in rows]


def checked_packer(supplier_id: int, packer_id: int | None) -> SupplierUser | None:
    """The Packer to send the invoice to, or None (any packer). One of the supplier's active Packers, else a 400."""
    if packer_id is None:
        return None
    packer = db.session.get(SupplierUser, packer_id)
    if packer is None or packer.supplier_id != supplier_id or not is_active_packer(packer):
        raise ApiError(400, NOT_A_PACKER)
    return packer


def create_offline_invoice(
    account: LedgerAccount, lines: list[Line], gst_applicable: bool, notes: str | None, cartage: Decimal | None = None,
    packer_id: int | None = None, e_way_bill_number: str | None = None, interstate: bool = False,
) -> Invoice:
    """Issues the invoice, records its offline order and takes its stock. Sent to the Packer packer_id when given
    (invoices/packing.py:open_to); else any packer can pack it. e_way_bill_number (already checked: 12 digits, or None)
    is kept on the invoice, and each line keeps the HSN code its product's category gives it and its GST rate (0
    without GST). interstate: IGST, else CGST + SGST. Doesn't commit."""
    if account.retailer_id is not None:
        raise ApiError(400, ONLINE_ACCOUNT)
    if not lines:
        raise ApiError(400, NO_LINES)
    packer = checked_packer(account.supplier_id, packer_id)
    cartage = checked_cartage(cartage) or Decimal("0")
    products = _checked_products(account.supplier_id, lines)

    stock = lock_inventory(line.product_id for line in lines)
    for line in lines:
        product = products[line.product_id]
        available = stock[product.id].free_quantity if product.id in stock else 0
        if line.quantity > available:
            raise ApiError(400, f"{product.product_name}: only {available} available.")

    supplier = lock_numbering(account.supplier_id)
    now = utcnow()
    number = next_invoice_number(supplier)
    units = sum(line.quantity for line in lines)
    # The order row also carries a single product and price, mirroring its first line (as the retailer service does).
    order = Order(
        supplier_id=supplier.id, ledger_account_id=account.id, product_id=lines[0].product_id, price=lines[0].unit_price,
        order_number=next_order_number(), status=OrderStatus.INVOICE_SENT, order_date=now, ordered_qty=units,
        invoiced_qty=units, notes=notes, invoice_number=number,
    )
    invoice = Invoice(
        supplier_id=supplier.id, ledger_account_id=account.id, order=order, invoice_number=number, invoice_date=now,
        status=InvoiceStatus.ISSUED, notes=notes, cartage=cartage, sent_to_packer=packer,
        e_way_bill_number=e_way_bill_number,
    )
    hsn_codes = invoiced_hsn_codes(account.supplier_id)
    for line in lines:
        product = products[line.product_id]
        line_total = (line.unit_price * line.quantity).quantize(MONEY)
        order.items.append(OrderItem(
            product_id=product.id, quantity=line.quantity, unit_price=line.unit_price, total_amount=line_total,
        ))
        invoice.lines.append(InvoiceLine(
            product_id=product.id, product_code=product.product_code, product_name=product.product_name,
            hsn_code=hsn_codes.get(product.category_id), ordered_quantity=line.quantity, invoiced_quantity=line.quantity, unit_price=line.unit_price,
            line_total=line_total, gst_rate=product.gst_rate if gst_applicable else Decimal("0"),
        ))
    invoice_totals(invoice, interstate)
    order.total_amount = invoice.subtotal
    db.session.add_all([order, invoice])
    db.session.flush()

    db.session.add(LedgerEntry(
        account_id=account.id, entry_type=EntryType.OFFLINE_ORDER, entry_date=business_today(),
        amount=invoice.grand_total, reference=invoice.invoice_number, notes=notes, invoice_id=invoice.id,
    ))
    for line in lines:
        record_movement(
            stock[line.product_id], TransactionType.STOCK_REMOVED, line.quantity,
            reference_type=ReferenceType.INVOICE, reference_id=invoice.invoice_number,
            remarks=f"Sold on offline invoice {invoice.invoice_number} to {account.name}",
        )
    return invoice


def cancel_offline_invoice(invoice: Invoice, reason: str) -> None:
    """Cancels an offline invoice: Cancelled, its ledger entry voided, its stock returned. Doesn't commit."""
    if invoice.ledger_account_id is None:
        raise ApiError(400, ONLY_OFFLINE)
    if invoice.status == InvoiceStatus.CANCELLED:
        raise ApiError(400, ALREADY_CANCELLED)
    now = naive_utcnow()
    invoice.status = InvoiceStatus.CANCELLED
    invoice.order.status = OrderStatus.CANCELLED
    invoice.cancelled_at = now
    invoice.cancel_reason = reason
    entry = db.session.scalar(select(LedgerEntry).where(LedgerEntry.invoice_id == invoice.id))
    if entry is not None and entry.voided_at is None:
        entry.voided_at = now
        entry.void_reason = reason
    stock = lock_inventory(line.product_id for line in invoice.lines)
    for line in invoice.lines:
        if line.product_id in stock and line.invoiced_quantity:
            product = db.session.get(Product, line.product_id)
            receive_lot(
                stock[line.product_id], line.invoiced_quantity,
                batch_number=product.batch_number,
                expiry_type=product.expiry_type,
                expiry_date=product.expiry_date,
                reference_type=ReferenceType.INVOICE,
                reference_id=invoice.invoice_number,
                remarks=f"Returned: offline invoice {invoice.invoice_number} cancelled",
            )


def _checked_products(supplier_id: int, lines: list[Line]) -> dict[int, Product]:
    """The lines' products, each the supplier's and active, listed once, with a quantity and price."""
    found = {
        product.id: product
        for product in db.session.scalars(
            select(Product).where(Product.supplier_id == supplier_id, Product.id.in_({line.product_id for line in lines}))
        )
    }
    seen: set[int] = set()
    for line in lines:
        product = found.get(line.product_id)
        if product is None:
            raise ApiError(400, f"Product {line.product_id} was not found.")
        if not product.is_active:
            raise ApiError(400, f"{product.product_name} is inactive.")
        if product.id in seen:
            raise ApiError(400, f"{product.product_code} is listed twice.")
        seen.add(product.id)
        if line.quantity < 1:
            raise ApiError(400, f"{product.product_name}: enter a quantity of at least 1.")
        line.unit_price = checked_price(product, line.unit_price)
    return found
