"""Invoicing an order.

Edit Order (planned invoiced quantities) is stored as a Draft invoice for the order; sending
the invoice turns that draft into the real one. Invoice lines carry the product rather than the
order item, so lines are matched to order items by product (an order lists each product once).

The supplier may invoice more than was ordered (over-shipping), and may add products the retailer didn't
order: those are invoice lines for a product not on the order, with an ordered quantity of 0. A line's price
can be changed for the invoice alone; the order and the price groups keep theirs.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from flask import current_app
from sqlalchemy import func, select

from supplier_service.auth.models import Supplier
from supplier_service.catalogue.hsn import invoiced_hsn_codes
from supplier_service.catalogue.models import Product
from supplier_service.common.base_model import utcnow
from supplier_service.common.errors import ApiError
from supplier_service.common.http import matches
from supplier_service.extensions.database import db
from supplier_service.inventory.models import Inventory, ReferenceType, TransactionType
from supplier_service.inventory.service import allocate_lots, held_quantity, lock_inventory, record_movement, release, stock_json
from supplier_service.invoices.gst import gst_amounts, is_interstate
from supplier_service.invoices.models import Invoice, InvoiceLine, InvoiceStatus
from supplier_service.invoices.schemas import InvoiceLineInput
from supplier_service.orders.models import Order, OrderStatus
from supplier_service.orders.service import ensure_transition
from supplier_service.pricing.service import retailer_price, retailer_price_expr
from supplier_service.retailers.models import OrderDelivery, Retailer
from supplier_service.retailers.service import gst_applicable

MONEY = Decimal("0.01")
# The most Edit Order's product search lists (it asks for 20).
MAX_PRODUCT_SUGGESTIONS = 50
MAX_PRICE = Decimal("99999999.99")  # as in Price Groups
BAD_CARTAGE = "Cartage must be from 0 to 99,999,999.99."


def checked_cartage(value: Decimal | None) -> Decimal | None:
    """Cartage as typed, rounded to paise; None when left out. 400 outside 0..99,999,999.99."""
    if value is None:
        return None
    if value < 0 or value > MAX_PRICE:
        raise ApiError(400, BAD_CARTAGE)
    return value.quantize(MONEY, rounding=ROUND_HALF_UP)


def invoice_totals(invoice: Invoice, interstate: bool) -> None:
    """Sets the invoice's subtotal (its lines) and, from the lines' GST rates and its cartage, the GST (IGST when
    interstate, else CGST + SGST: invoices/gst.py) and grand total. GST is charged on the goods and the cartage alike
    (freight the supplier charges on its invoice is part of what it supplies), the cartage at the lines' highest rate."""
    invoice.subtotal = sum((line.line_total for line in invoice.lines), Decimal("0"))
    cartage = invoice.cartage or Decimal("0")
    amounts = gst_amounts(((line.line_total, line.gst_rate or Decimal("0")) for line in invoice.lines), cartage, interstate)
    invoice.interstate = interstate
    invoice.cgst_amount, invoice.sgst_amount, invoice.igst_amount = amounts.cgst, amounts.sgst, amounts.igst
    invoice.tax_amount = amounts.total
    invoice.grand_total = invoice.subtotal + cartage + invoice.tax_amount


def supply_is_interstate(order: Order) -> bool:
    """Whether an invoice for the order goes to another state (IGST) as its addresses say (invoices/gst.py): the
    supplier's state (its GSTIN's) against the delivery address's, or the retailer's own when the order has none. An
    offline retailer's address has no state: within the state, unless Create Invoice said otherwise (its invoice
    says)."""
    if order.ledger_account_id is not None:
        return bool(order.invoice is not None and order.invoice.interstate)
    delivery = db.session.get(OrderDelivery, order.id)
    if delivery is not None:
        state = delivery.state
    else:
        retailer = db.session.get(Retailer, order.retailer_id) if order.retailer_id is not None else None
        state = retailer.state if retailer is not None else None
    supplier = order.supplier
    return is_interstate(supplier.state, supplier.gst_number, state)


@dataclass
class AddedLine:
    """A product the supplier adds to the order, priced as the retailer would pay for it."""

    product: Product
    quantity: int
    unit_price: Decimal


def invoiced_quantities(order: Order) -> dict[int, int | None]:
    """Per order item: the invoiced quantity once sent, the planned one while drafted, else None."""
    if order.status in OrderStatus.CLOSED:
        return {item.id: 0 for item in order.items}
    invoice = order.invoice
    if invoice is None:
        return {item.id: None for item in order.items}
    by_product = {line.product_id: line.invoiced_quantity for line in invoice.lines}
    missing = None if invoice.status == InvoiceStatus.DRAFT else 0
    return {item.id: by_product.get(item.product_id, missing) for item in order.items}


def invoiced_prices(order: Order) -> dict[int, Decimal | None]:
    """Per order item: the price on its draft or sent invoice line, else None."""
    if order.invoice is None or order.status in OrderStatus.CLOSED:
        return {item.id: None for item in order.items}
    by_product = {line.product_id: line.unit_price for line in order.invoice.lines}
    return {item.id: by_product.get(item.product_id) for item in order.items}


def added_lines(order: Order) -> list[InvoiceLine]:
    """The products the supplier added to the order, on its draft or sent invoice, in the order they were added."""
    if order.invoice is None or order.status in OrderStatus.CLOSED:
        return []
    on_order = {item.product_id for item in order.items}
    return sorted((line for line in order.invoice.lines if line.product_id not in on_order), key=lambda line: line.id)


def ensure_editable(order: Order) -> None:
    if order.status != OrderStatus.PENDING:
        raise ApiError(400, "Only pending orders can be edited.")


def addable_product(order: Order, code: str, *, missing_status: int = 400) -> Product:
    """The supplier's active product with this code (ignoring case), if it isn't on the order already."""
    code = code.strip().upper()
    product = db.session.scalar(
        select(Product).where(
            Product.supplier_id == order.supplier_id, func.upper(Product.product_code) == code, Product.is_active.is_(True)
        )
    )
    if product is None:
        raise ApiError(missing_status, f"No active product with code {code}.")
    if any(item.product_id == product.id for item in order.items):
        raise ApiError(400, f"{product.product_code} is already on this order.")
    return product


def group_price(order: Order, product: Product) -> Decimal | None:
    """What the retailer pays for a product added to their order: their price group's price, else Standard's."""
    return retailer_price(order.supplier_id, order.retailer_id, product.id)


def addable_products(order: Order, search: str | None, limit: int) -> list[dict]:
    """Edit Order's product search: the products addable_product would accept (active, not on the order) whose code,
    name or barcode contains `search`, by name, each as order_product_json gives it, in one query."""
    stmt = (
        select(
            Product,
            Inventory.on_hand_quantity,
            Inventory.available_quantity, held_quantity(),
            retailer_price_expr(order.supplier_id, order.retailer_id, Product.id),
        )
        .outerjoin(Inventory, Inventory.product_id == Product.id)
        .where(Product.supplier_id == order.supplier_id, Product.is_active.is_(True))
        .order_by(func.lower(Product.product_name), Product.id)
        .limit(max(1, min(limit, MAX_PRODUCT_SUGGESTIONS)))
    )
    if on_order := {item.product_id for item in order.items}:
        stmt = stmt.where(Product.id.not_in(on_order))
    if search:
        stmt = stmt.where(matches(search, Product.product_code, Product.product_name, Product.barcode))
    return [
        order_product_json(product, on_hand, available, price, held)
        for product, on_hand, available, held, price in db.session.execute(stmt)
    ]


def order_product_json(product: Product, on_hand: int | None, available: int | None, price: Decimal | None, held: int = 0) -> dict:
    """A product Edit Order can add: the price the retailer pays (group_price; null when neither their group nor
    Standard prices it, and the supplier types one), its GST rate (%) and its stock."""
    return {
        "productId": product.id,
        "productCode": product.product_code,
        "productName": product.product_name,
        "unitPrice": price,
        "gstRate": product.gst_rate,
        "onHand": on_hand or 0,
        **stock_json(available, product.reorder_level, held),
    }


def save_draft(order: Order, inputs: Iterable[InvoiceLineInput], cartage: Decimal | None = None) -> Invoice:
    """Order lines not in the request keep their planned quantity and price (the ordered ones if never set);
    the request's added products replace the draft's. cartage None keeps the draft's (0 for a new one)."""
    ensure_editable(order)
    cartage = checked_cartage(cartage)
    ordered, added = _validated(order, inputs)
    quantities, prices = invoiced_quantities(order), invoiced_prices(order)
    planned = {
        item.id: (
            item.quantity if quantities[item.id] is None else quantities[item.id],
            item.unit_price if prices[item.id] is None else prices[item.id],
        )
        for item in order.items
    }
    planned.update(ordered)
    if not any(quantity for quantity, _ in planned.values()) and not added:
        raise ApiError(400, "At least one line must have an invoiced quantity. Reject the order instead.")

    invoice = order.invoice
    if invoice is None:
        invoice = Invoice(
            order=order,
            supplier_id=order.supplier_id,
            retailer_id=order.retailer_id,
            invoice_number=f"DRAFT-{order.id}",
            status=InvoiceStatus.DRAFT,
            cartage=Decimal("0"),
        )
        db.session.add(invoice)
    if cartage is not None:
        invoice.cartage = cartage
    _fill(invoice, order, planned, added, keep_zero_lines=True)
    return invoice


def send_invoice(
    order: Order, inputs: Iterable[InvoiceLineInput], cartage: Decimal | None = None, e_way_bill_number: str | None = None,
    charge_gst: bool | None = None, interstate: bool | None = None,
) -> Invoice:
    """cartage None: the draft's, or 0 without a draft. e_way_bill_number (already checked: 12 digits, or None for
    none) is kept on the invoice. charge_gst: whether this invoice carries GST; None: the retailer's GST setting.
    interstate: IGST (True) or CGST + SGST (False); None: as the order's addresses say (supply_is_interstate)."""
    ensure_transition(order, OrderStatus.INVOICE_SENT, "Only pending orders can be invoiced.")
    cartage = checked_cartage(cartage)
    ordered, added = _validated(order, inputs)
    planned = {item.id: (0, item.unit_price) for item in order.items} | ordered
    if not any(quantity for quantity, _ in planned.values()) and not added:
        raise ApiError(400, "Invoice at least one item.")

    # What leaves the warehouse, over-shipped and added quantities included: (product, quantity), one per product.
    shipped = [(item.product, planned[item.id][0]) for item in order.items] + [(a.product, a.quantity) for a in added]
    stock = lock_inventory(product.id for product, _ in shipped)
    own = {item.product_id: item.quantity for item in order.items}
    for product, quantity in shipped:
        on_hand = stock[product.id].on_hand_quantity if product.id in stock else 0
        if quantity > on_hand:
            raise ApiError(400, f"{product.product_name}: only {on_hand} on hand.")
        if quantity and product.id in stock:
            # Existing overcommitted orders may still ship their own units, up to physical stock.
            # Only additional units may come from the unreserved balance.
            free = own.get(product.id, 0) + max(0, stock[product.id].free_quantity)
            if quantity > free:
                raise ApiError(400, f"{product.product_name}: only {free} available after other reservations.")

    number = next_invoice_number(lock_numbering(order.supplier_id))

    invoice = order.invoice
    if invoice is None:
        invoice = Invoice(order=order, supplier_id=order.supplier_id, retailer_id=order.retailer_id)
        db.session.add(invoice)
    invoice.invoice_number = number
    invoice.invoice_date = utcnow()
    invoice.status = InvoiceStatus.SENT
    invoice.e_way_bill_number = e_way_bill_number
    if cartage is not None or invoice.cartage is None:
        invoice.cartage = cartage if cartage is not None else Decimal("0")
    _fill(invoice, order, planned, added, keep_zero_lines=False, charge_gst=charge_gst, interstate=interstate)

    for item in order.items:
        if item.product_id in stock:
            release(stock[item.product_id], item.quantity)
    for product, quantity in shipped:
        if quantity:
            allocate_lots(stock[product.id], quantity)
            record_movement(
                stock[product.id], TransactionType.STOCK_REMOVED, quantity,
                reference_type=ReferenceType.INVOICE, reference_id=number,
                remarks=f"Dispatched on invoice {number} (order {order.order_number})",
            )
    order.status = OrderStatus.INVOICE_SENT
    order.invoice_number = number
    order.invoiced_qty = sum(quantity for _, quantity in shipped)
    return invoice


def tax_rate(invoice: Invoice) -> Decimal:
    """The invoice's GST rate as one fraction (taxRate in the API; 0.18 for 18%), for clients that show one GST row.
    Since each product has its own rate (invoices/gst.py), it is the lines' rate when they share one, else the tax as a
    share of what was taxed (goods and cartage); 0 without GST. An invoice from before (interstate NULL) didn't store a
    rate: the configured one if it explains the stored tax, else the share."""
    taxable = invoice.subtotal + (invoice.cartage or Decimal("0"))
    if invoice.interstate is not None:
        rates = {line.gst_rate for line in invoice.lines if line.line_total and line.gst_rate}
        if not invoice.tax_amount or not rates:
            return Decimal("0")
        if len(rates) == 1:
            return (rates.pop() / 100).quantize(Decimal("0.0001"))
        return (invoice.tax_amount / taxable).quantize(Decimal("0.0001"))
    configured = current_app.config["GST_RATE"]
    expected = (taxable * configured).quantize(MONEY, rounding=ROUND_HALF_UP)
    if not taxable or abs(expected - invoice.tax_amount) <= MONEY:
        return configured
    return (invoice.tax_amount / taxable).quantize(Decimal("0.0001"))


def _validated(
    order: Order, inputs: Iterable[InvoiceLineInput]
) -> tuple[dict[int, tuple[int, Decimal]], list[AddedLine]]:
    """((quantity, price) per order item, added products).

    An order line takes any quantity from 0; more than ordered is over-shipping. An added product must be
    addable (see addable_product) and needs at least 1. A line without a price keeps the order's price, or for
    an added product takes the retailer's price-group price."""
    items = {item.id: item for item in order.items}
    ordered: dict[int, tuple[int, Decimal]] = {}
    added: list[AddedLine] = []
    for line in inputs:
        if line.order_line_id is not None:
            item = items.get(line.order_line_id)
            if item is None:
                raise ApiError(400, f"Order line {line.order_line_id} is not part of this order.")
            price = checked_price(item.product, line.unit_price)
            ordered[item.id] = (line.invoiced_quantity, item.unit_price if price is None else price)
            continue
        product = addable_product(order, line.product_code)
        if any(other.product.id == product.id for other in added):
            raise ApiError(400, f"{product.product_code} is listed twice.")
        if line.invoiced_quantity < 1:
            raise ApiError(400, f"{product.product_code}: an added product needs a quantity of at least 1.")
        price = checked_price(product, line.unit_price)
        if price is None:
            price = group_price(order, product)
        if price is None:
            raise ApiError(400, f"{product.product_code} has no price for this retailer. Enter a price, or set one in Price Groups.")
        added.append(AddedLine(product, line.invoiced_quantity, price))
    return ordered, added


def checked_price(product: Product, price: Decimal | None) -> Decimal | None:
    """A price the supplier typed for this invoice, rounded to paise; None when they didn't. 400, naming the product,
    above 99,999,999.99 or not above 0."""
    if price is None:
        return None
    if price > MAX_PRICE:
        raise ApiError(400, f"{product.product_name}: the price can be at most 99,999,999.99.")
    price = price.quantize(MONEY, rounding=ROUND_HALF_UP)
    if price <= 0:
        raise ApiError(400, f"{product.product_name}: enter a price above 0.")
    return price


def _fill(
    invoice: Invoice,
    order: Order,
    planned: dict[int, tuple[int, Decimal]],
    added: list[AddedLine],
    *,
    keep_zero_lines: bool,
    charge_gst: bool | None = None,
    interstate: bool | None = None,
) -> None:
    """planned: (quantity, price) per order item; a missing item isn't invoiced. Each line keeps the HSN code its
    product's category gives it now (catalogue/hsn.py), and its product's GST rate (0 without GST). charge_gst: GST on
    this invoice or not; None: the retailer's GST setting. interstate: IGST or CGST + SGST; None: as the order's
    addresses say (supply_is_interstate)."""
    # The retailer's GST setting is read when the invoice is (re)filled, unless the invoice being sent says otherwise,
    # so a sent invoice keeps the tax it was sent with. Likewise where the goods go.
    if charge_gst is None:
        charge_gst = gst_applicable(order.supplier_id, order.retailer_id)
    if interstate is None:
        interstate = supply_is_interstate(order)

    def rate(product: Product) -> Decimal:
        return product.gst_rate if charge_gst else Decimal("0")

    hsn_codes = invoiced_hsn_codes(order.supplier_id)
    invoice.lines.clear()
    for item in sorted(order.items, key=lambda i: i.id):
        quantity, price = planned.get(item.id, (0, item.unit_price))
        if quantity or keep_zero_lines:
            invoice.lines.append(
                InvoiceLine(
                    product_id=item.product_id,
                    product_code=item.product.product_code,
                    product_name=item.product.product_name,
                    hsn_code=hsn_codes.get(item.product.category_id),
                    ordered_quantity=item.quantity,
                    invoiced_quantity=quantity,
                    unit_price=price,
                    line_total=(price * quantity).quantize(MONEY),
                    gst_rate=rate(item.product),
                )
            )
    for line in added:
        invoice.lines.append(
            InvoiceLine(
                product_id=line.product.id,
                product_code=line.product.product_code,
                product_name=line.product.product_name,
                hsn_code=hsn_codes.get(line.product.category_id),
                ordered_quantity=0,
                invoiced_quantity=line.quantity,
                unit_price=line.unit_price,
                line_total=(line.unit_price * line.quantity).quantize(MONEY),
                gst_rate=rate(line.product),
            )
        )
    invoice_totals(invoice, interstate)


def lock_numbering(supplier_id: int) -> Supplier:
    """The supplier, its row locked until the transaction ends: serialises invoice numbering per supplier, online and
    offline invoices alike."""
    return db.session.execute(select(Supplier).where(Supplier.id == supplier_id).with_for_update()).scalar_one()


def next_invoice_number(supplier: Supplier) -> str:
    # invoice_number is unique across suppliers, so it carries the supplier id; sequence restarts monthly.
    prefix = f"INV-{supplier.id:04d}-{utcnow():%Y%m}-"
    issued = db.session.scalar(
        select(func.count(Invoice.id)).where(Invoice.supplier_id == supplier.id, Invoice.invoice_number.like(f"{prefix}%"))
    )
    return f"{prefix}{issued + 1:04d}"
