from decimal import Decimal

from pydantic import Field
from sqlalchemy import case, func, select
from sqlalchemy.orm import lazyload

from supplier_service.catalogue.models import Product
from supplier_service.common.http import OptionalText, RequestSchema, iso_timestamp
from supplier_service.extensions.database import db
from supplier_service.invoices.models import InvoiceStatus
from supplier_service.inventory.service import stock_by_product, stock_json
from supplier_service.invoices.service import added_lines, invoiced_prices, invoiced_quantities, supply_is_interstate
from supplier_service.orders.models import Order, OrderStatus
from supplier_service.retailers.models import Retailer
from supplier_service.ledger.models import LedgerAccount
from supplier_service.retailers.service import gst_applicable, order_delivery_json

# The database values (OrderStatus) as the desktop client's OrderStatus enum names them. Packing In Progress and
# Fulfilled follow the invoice's packing (invoices/packing.py:follow_packing); Cancelled is set by the retailer side
# (or by cancelling an offline invoice); In-Transit by older versions only.
API_STATUS = {
    OrderStatus.PENDING: "Pending",
    OrderStatus.SUPPLIER_REJECT: "SupplierRejected",
    OrderStatus.INVOICE_SENT: "Invoiced",
    OrderStatus.PACKING: "PackingInProgress",
    OrderStatus.IN_TRANSIT: "InTransit",
    OrderStatus.FULFILLED: "Fulfilled",
    OrderStatus.CANCELLED: "Cancelled",
}
STATUS_FILTER = {
    label: {status for status, mapped in API_STATUS.items() if mapped == label} for label in set(API_STATUS.values())
}


class RejectOrderRequest(RequestSchema):
    reason: OptionalText = Field(default=None, max_length=500)


def api_status_expr():
    """SQL expression for the API status label (for sorting by status)."""
    return case(API_STATUS, value=Order.status, else_=Order.status)


def order_rows(supplier_id: int):
    """select(Order, retailer name) for a supplier's orders; an offline order's retailer, until they onboard, is its
    ledger account. A list row doesn't show the invoice, so it isn't joined (Order.invoice is joined-eager otherwise)."""
    return (
        select(Order, func.coalesce(Retailer.business_name, LedgerAccount.name))
        .outerjoin(Retailer, Retailer.id == Order.retailer_id)
        .outerjoin(LedgerAccount, LedgerAccount.id == Order.ledger_account_id)
        .where(Order.supplier_id == supplier_id)
        .options(lazyload(Order.invoice))
    )


def order_json(order: Order, retailer_name: str | None) -> dict:
    """retailer_name: the retailer's, or for an offline order whose retailer hasn't onboarded, the ledger account's."""
    offline = order.ledger_account_id is not None
    return {
        "id": order.id,
        "orderNumber": order.order_number,
        "retailerId": order.retailer_id,
        "retailerName": retailer_name or ("" if order.retailer_id is None else f"Retailer #{order.retailer_id}"),
        "orderDate": iso_timestamp(order.order_date),
        "amount": order.total_amount,
        "status": API_STATUS.get(order.status, order.status),
        "isOffline": offline,
        "ledgerAccountId": order.ledger_account_id,
    }


def order_detail_json(order: Order, retailer: Retailer | None) -> dict:
    invoice = order.invoice
    sent = invoice if invoice is not None and invoice.status != InvoiceStatus.DRAFT else None
    invoiced = invoiced_quantities(order)
    prices = invoiced_prices(order)
    added = added_lines(order)
    # Low stock per product, so the app can show each line's code in red (inventory/service.py:is_low_stock). One
    # query for every line, added products included (their Product rows aren't loaded with the order).
    stock = stock_by_product([item.product_id for item in order.items] + [line.product_id for line in added])
    # The added products' GST rates, in one query too (the order items' products are loaded with the order).
    added_rates = dict(db.session.execute(
        select(Product.id, Product.gst_rate).where(Product.id.in_([line.product_id for line in added]))
    ).all()) if added else {}
    account = order.ledger_account if retailer is None else None  # an offline order whose retailer hasn't onboarded
    payload = order_json(order, retailer.business_name if retailer else (account.name if account else None))
    payload.update(
        {
            "retailerCode": (retailer.retailer_code if retailer else None) or "",
            "retailerEmail": retailer.email if retailer else "",
            "retailerPhone": retailer.phone if retailer else ((account.phone or "") if account else ""),
            "retailerAddress": retailer.full_address if retailer else ((account.address or "") if account else ""),
            "deliveryAddress": order_delivery_json(order),
            # Whether an invoice raised now would carry GST (the client previews totals with it). An offline order is
            # invoiced already: its invoice says.
            "gstApplicable": (
                sent.tax_amount > 0 if order.ledger_account_id is not None and sent is not None
                else gst_applicable(order.supplier_id, order.retailer_id)
            ),
            # Whether that invoice would go to another state (IGST) rather than stay within the supplier's (CGST + SGST):
            # as the sent invoice says, else as the order's addresses say (invoices/service.py:supply_is_interstate).
            "interstate": (
                sent.interstate if sent is not None and sent.interstate is not None else supply_is_interstate(order)
            ),
            "storeId": order.store_id,
            "notes": order.notes,
            "rejectionReason": order.rejection_reason,
            "invoiceId": sent.id if sent else None,
            "invoiceNumber": sent.invoice_number if sent else None,
            # The cartage planned (Edit Order's draft) or invoiced; 0 when neither.
            "cartage": invoice.cartage if invoice is not None and invoice.cartage is not None else Decimal("0.00"),
            "lines": [
                {
                    "id": item.id,
                    "productId": item.product_id,
                    "productCode": item.product.product_code,
                    "productName": item.product.product_name,
                    "quantity": item.quantity,
                    "unitPrice": item.unit_price,
                    "lineTotal": item.total_amount,
                    "invoicedQuantity": invoiced[item.id],
                    # The planned (draft) or invoiced price, when the supplier changed it from the order's.
                    "invoicedUnitPrice": prices[item.id] if prices[item.id] not in (None, item.unit_price) else None,
                    "isAdded": False,
                    "gstRate": item.product.gst_rate,  # the product's GST rate (%), which an invoice raised now charges
                    **stock_json(*stock[item.product_id]),
                }
                for item in sorted(order.items, key=lambda i: i.id)
            ]
            + [
                # A product the supplier added (Edit Order): nothing was ordered, so there's no order line.
                {
                    "id": None,
                    "productId": line.product_id,
                    "productCode": line.product_code,
                    "productName": line.product_name,
                    "quantity": 0,
                    "unitPrice": line.unit_price,
                    "lineTotal": Decimal("0.00"),
                    "invoicedQuantity": line.invoiced_quantity,
                    "invoicedUnitPrice": None,
                    "isAdded": True,
                    "gstRate": added_rates[line.product_id],
                    **stock_json(*stock[line.product_id]),
                }
                for line in added
            ],
        }
    )
    return payload
