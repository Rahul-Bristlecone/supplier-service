from flask import Blueprint, request
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import aliased, joinedload, selectinload

from supplier_service.auth.models import SupplierUser
from supplier_service.auth.roles import Permission, allows, requires
from supplier_service.auth.schemas import profile_json
from supplier_service.circles.service import in_area
from supplier_service.common.errors import ApiError, not_found
from supplier_service.common.http import area_filter, iso_timestamp, matches, paginate, parse_body, search_term
from supplier_service.common.security import current_supplier, current_user, require_supplier
from supplier_service.extensions.database import db
from supplier_service.invoices import packing
from supplier_service.invoices.models import Invoice, InvoiceStatus
from supplier_service.invoices.packing import is_accepted, open_to, waiting_to_be_packed
from supplier_service.invoices.schemas import (
    STATUS_LABELS,
    CancelInvoiceRequest,
    CreateInvoiceRequest,
    SendToPackerRequest,
    api_status_expr,
    invoice_json,
)
from supplier_service.invoices.service import send_invoice, tax_rate
from supplier_service.ledger.models import LedgerAccount
from supplier_service.ledger.schemas import print_settings_json
from supplier_service.ledger.offline_invoices import cancel_offline_invoice, checked_packer
from supplier_service.orders.models import Order
from supplier_service.orders.service import owned_order
from supplier_service.retailers.models import InvoiceAcceptance, Retailer
from supplier_service.retailers.service import offline_delivery_json, order_delivery_json

bp = Blueprint("invoices", __name__, url_prefix="/api")
bp.before_request(require_supplier)

def sees_every_invoice() -> bool:
    return allows(current_user().role, Permission.INVOICES_VIEW)


def as_seen_by_user(invoice: Invoice, payload: dict) -> dict:
    """invoice_json (or the detail) for the signed-in user: packingByMe says whether they started packing it (and
    haven't finished), sentToMe whether Create Invoice sent it to them to pack. A Packer is sent the invoice whole,
    prices and totals included (so they can print it), but not who else is packing it or since when, nor which other
    Packer it was sent to."""
    user = current_user()
    payload["packingByMe"] = invoice.packing_by_user_id == user.id and invoice.packed_at is None
    payload["sentToMe"] = invoice.sent_to_packer_id == user.id
    if sees_every_invoice():
        return payload
    if invoice.packing_by_user_id != user.id:
        payload["packingBy"] = payload["packingStartedAt"] = None
    if invoice.sent_to_packer_id != user.id:
        payload["sentToPacker"] = None
    return payload


def invoice_detail_json(invoice: Invoice) -> dict:
    """The invoice as the client shows and prints it, for the signed-in user (as_seen_by_user). An offline retailer's
    invoice, until they onboard, bills their ledger account (name, address, phone as the supplier keeps them) and is
    delivered to the same address."""
    supplier = current_supplier()
    packed_by = invoice.packed_by.display_name if invoice.packed_by is not None else None
    packing_by = invoice.packing_by.display_name if invoice.packing_by is not None else None
    sent_to = invoice.sent_to_packer.display_name if invoice.sent_to_packer is not None else None
    if invoice.retailer_id is None:  # an offline retailer who hasn't onboarded: the ledger account bills and receives
        account = invoice.ledger_account
        payload = invoice_json(invoice, invoice.order.order_number, account.name, packed_by=packed_by,
                               packing_by=packing_by, sent_to_packer=sent_to, order_status=invoice.order.status)
        billed = {"retailerCode": "", "retailerAddress": account.address or "", "retailerGst": "",
                  "retailerPhone": account.phone or "", "deliveryAddress": offline_delivery_json(account)}
    else:
        retailer = db.session.get(Retailer, invoice.retailer_id)
        payload = invoice_json(invoice, invoice.order.order_number, retailer.business_name if retailer else None,
                               is_accepted(invoice), packed_by, packing_by, sent_to, invoice.order.status)
        billed = {
            "retailerCode": (retailer.retailer_code if retailer else None) or "",
            "retailerAddress": retailer.full_address if retailer else "",
            "retailerGst": (retailer.gst_number if retailer else None) or "",
            "retailerPhone": (retailer.phone if retailer else None) or "",
            # The order's delivery address (ship to); null for orders placed before the retailer service recorded it.
            # An offline order (its retailer since onboarded) is delivered to the account's address.
            "deliveryAddress": order_delivery_json(invoice.order),
        }
    payload.update(
        {
            "supplier": profile_json(supplier),
            **billed,
            # How this retailer's invoices print (Customize Retailer › Printing), for the app's PDF.
            **print_settings_json(_retailers_account(invoice)),
            "cancelledAt": iso_timestamp(invoice.cancelled_at),
            "cancelReason": invoice.cancel_reason or "",
            "subtotal": invoice.subtotal,
            "cartage": invoice.cartage,
            "taxRate": tax_rate(invoice),
            "taxAmount": invoice.tax_amount,  # all the GST: CGST + SGST + IGST
            # IGST (true) or CGST + SGST (false); null for an invoice from before the split, whose GST is one amount.
            "interstate": invoice.interstate,
            "cgstAmount": invoice.cgst_amount,
            "sgstAmount": invoice.sgst_amount,
            "igstAmount": invoice.igst_amount,
            "notes": invoice.notes,
            "eWayBillNumber": invoice.e_way_bill_number,  # null when none was recorded
            "lines": [
                {
                    "productId": line.product_id,
                    "productCode": line.product_code,
                    "productName": line.product_name,
                    "hsnCode": line.hsn_code or "",
                    "orderedQuantity": line.ordered_quantity,
                    "invoicedQuantity": line.invoiced_quantity,
                    "unitPrice": line.unit_price,
                    "lineTotal": line.line_total,
                    # The rate (%) the line was taxed at, 0 without GST; null on an invoice from before the split.
                    "gstRate": line.gst_rate,
                }
                for line in sorted(invoice.lines, key=lambda line: line.id)
            ],
        }
    )
    return as_seen_by_user(invoice, payload)


def _retailers_account(invoice: Invoice) -> LedgerAccount | None:
    """The retailer's ledger account: an offline invoice's own (kept once its retailer is linked), else the online
    retailer's; None before the Ledger has made one (the print settings are then the defaults)."""
    if invoice.ledger_account is not None:
        return invoice.ledger_account
    return db.session.scalar(
        select(LedgerAccount).filter_by(supplier_id=invoice.supplier_id, retailer_id=invoice.retailer_id)
    )


def visible_invoices():
    """The invoices the signed-in user may see: with INVOICES_VIEW, all the supplier's (drafts never); a Packer, the
    ones they packed and the ones waiting to be packed (in progress or not) that are open to them (not sent to another
    Packer: invoices/packing.py:open_to). A role that neither views nor packs invoices (a Salesman) sees none."""
    condition = and_(Invoice.supplier_id == current_supplier().id, Invoice.status != InvoiceStatus.DRAFT)
    if sees_every_invoice():
        return condition
    user = current_user()
    if not allows(user.role, Permission.INVOICES_PACK):
        return and_(condition, Invoice.packed_by_user_id == user.id)
    return and_(condition, or_(Invoice.packed_by_user_id == user.id, and_(waiting_to_be_packed(), open_to(user))))


def invoice_rows():
    """invoice_json's arguments for each invoice the user may see, matching the search (if any)."""
    packed_by, packing_by, sent_to = aliased(SupplierUser), aliased(SupplierUser), aliased(SupplierUser)
    stmt = (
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
        .where(visible_invoices())
    )
    if term := search_term():
        stmt = stmt.where(
            matches(term, Invoice.invoice_number, Order.order_number, Retailer.business_name, LedgerAccount.name)
        )
    return stmt


def row_json(row) -> dict:
    return as_seen_by_user(row[0], invoice_json(*row))


@bp.get("/invoices")
def list_invoices():
    """Online and offline invoices, newest first. ledgerAccountId: one offline retailer's. circleId and locationId: the
    ones in that area (circles/service.py:in_area). status: the ones reporting that status (Invoiced, Accepted,
    Cancelled or Rejected, as invoice_json gives it); any other value is ignored. A Packer (no INVOICES_VIEW) gets only
    the invoices they packed."""
    stmt = in_area(invoice_rows(), Invoice, *area_filter()).order_by(Invoice.invoice_date.desc(), Invoice.id.desc())
    if not sees_every_invoice():
        stmt = stmt.where(Invoice.packed_by_user_id == current_user().id)
    if (account_id := request.args.get("ledgerAccountId", type=int)) is not None:
        stmt = stmt.where(Invoice.ledger_account_id == account_id)
    if (status := request.args.get("status")) in STATUS_LABELS:
        stmt = stmt.where(api_status_expr(InvoiceAcceptance.id.is_not(None)) == status)
    return paginate(stmt, row_json, scalars=False)


@bp.get("/invoices/to-pack")
@requires(Permission.INVOICES_PACK)
def invoices_to_pack():
    """The invoices waiting to be packed, in progress or not, oldest first: a Packer's dashboard. Not those sent to
    another Packer (invoices/packing.py:open_to)."""
    stmt = invoice_rows().where(waiting_to_be_packed(), open_to(current_user())).order_by(Invoice.invoice_date.asc(), Invoice.id.asc())
    return paginate(stmt, row_json, scalars=False)


@bp.post("/invoices/to-pack/next")
@requires(Permission.INVOICES_PACK)
def pack_next():
    """Pack Next: reserves the oldest invoice no one is packing for the signed-in user (invoices/packing.py)."""
    invoice = packing.next_for(current_user())
    db.session.commit()
    return invoice_detail_json(invoice)


@bp.get("/invoices/<int:invoice_id>")
def get_invoice(invoice_id: int):
    invoice = db.session.scalar(
        select(Invoice)
        .where(Invoice.id == invoice_id, visible_invoices())
        .options(
            selectinload(Invoice.lines), selectinload(Invoice.order),
            joinedload(Invoice.packed_by), joinedload(Invoice.packing_by),  # names shown on the invoice
            joinedload(Invoice.sent_to_packer),
        )
    )
    if invoice is None:
        raise not_found()
    return invoice_detail_json(invoice)


def locked_invoice(invoice_id: int) -> Invoice:
    """The supplier's invoice (not a draft), locked until the request commits."""
    invoice = db.session.scalar(
        select(Invoice)
        .where(Invoice.id == invoice_id, Invoice.supplier_id == current_supplier().id, Invoice.status != InvoiceStatus.DRAFT)
        .with_for_update()
    )
    if invoice is None:
        raise not_found()
    return invoice


def _packing(invoice_id: int, action) -> dict:
    invoice = locked_invoice(invoice_id)
    action(invoice, current_user())
    db.session.commit()
    return invoice_detail_json(invoice)


@bp.post("/invoices/<int:invoice_id>/packing/start")
@requires(Permission.INVOICES_PACK)
def start_packing(invoice_id: int):
    return _packing(invoice_id, packing.start)


@bp.post("/invoices/<int:invoice_id>/packing/stop")
@requires(Permission.INVOICES_PACK)
def stop_packing(invoice_id: int):
    """The person packing it stops; the Owner or a Manager releases anyone's (PACKING_MANAGE, checked in packing.stop)."""
    return _packing(invoice_id, packing.stop)


@bp.post("/invoices/<int:invoice_id>/packing/take-over")
@requires(Permission.PACKING_MANAGE)
def take_over_packing(invoice_id: int):
    return _packing(invoice_id, packing.take_over)


@bp.post("/invoices/<int:invoice_id>/packing/finish")
@requires(Permission.INVOICES_PACK)
def finish_packing(invoice_id: int):
    return _packing(invoice_id, packing.finish)


@bp.post("/invoices/<int:invoice_id>/send-to-packer")
@requires(Permission.INVOICES_SEND)
def send_to_packer(invoice_id: int):
    """Send to Packer: an invoice that can be packed (Invoiced, or Accepted while its order isn't fulfilled) and that
    no one is packing goes to one Packer (packerId), or to any packer (null), as Create Invoice's choice does
    (invoices/packing.py:send_to)."""
    body = parse_body(SendToPackerRequest)
    invoice = locked_invoice(invoice_id)
    packer = checked_packer(invoice.supplier_id, body.packer_id)
    packing.send_to(invoice, packer)
    db.session.commit()
    return invoice_detail_json(invoice)


@bp.post("/invoices/<int:invoice_id>/cancel")
@requires(Permission.INVOICES_SEND)
def cancel_invoice(invoice_id: int):
    """Cancels an offline invoice (ledger/offline_invoices.py): its ledger entry is voided and its stock returned."""
    body = parse_body(CancelInvoiceRequest)
    if not body.reason:
        raise ApiError(400, "Enter a reason for cancelling.")
    invoice = locked_invoice(invoice_id)
    cancel_offline_invoice(invoice, body.reason)
    db.session.commit()
    return invoice_detail_json(invoice)


@bp.post("/invoices")
@requires(Permission.INVOICES_SEND)
def create_invoice():
    body = parse_body(CreateInvoiceRequest)
    order = owned_order(current_supplier().id, body.order_id, lock=True, missing="Order not found.")
    invoice = send_invoice(order, body.lines, body.cartage, body.e_way_bill_number, body.gst_applicable, body.interstate)
    db.session.commit()
    return invoice_detail_json(invoice), 201
