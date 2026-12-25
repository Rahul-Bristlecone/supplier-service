import re
from decimal import Decimal
from typing import Annotated

from pydantic import AfterValidator, Field, model_validator
from sqlalchemy import and_, case, or_

from supplier_service.common.http import OptionalText, Quantity, RequestSchema, iso_timestamp
from supplier_service.invoices.models import Invoice, InvoiceStatus
from supplier_service.invoices.packing import packing_status

# The desktop client's InvoiceStatus enum (api_status). Invoiced: sent to a retailer (Invoice Sent), or an offline
# retailer's (Issued). Accepted: the retailer accepted it (a retailer.invoice_acceptances row, or the status the retailer
# side sets), or an offline one has been packed (invoices/packing.py). Rejected and Cancelled pass through. Drafts are
# never listed.
INVOICED = "Invoiced"
ACCEPTED = "Accepted"
# Stored statuses reported as Invoiced, until accepted (or packed, offline).
_INVOICED = (InvoiceStatus.SENT, InvoiceStatus.ISSUED)
# The labels the list's status filter takes (invoices/routes.py:list_invoices): every one a listed invoice can report.
STATUS_LABELS = frozenset({INVOICED, ACCEPTED, InvoiceStatus.REJECTED, InvoiceStatus.CANCELLED})

E_WAY_BILL_RULE = re.compile(r"^[0-9]{12}$")
E_WAY_BILL_MESSAGE = "An e-way bill number is 12 digits."


def api_status(invoice: Invoice, accepted: bool) -> str:
    """The status invoice_json reports; accepted: the retailer accepted the invoice (an invoice_acceptances row)."""
    if invoice.status not in _INVOICED:
        return invoice.status
    packed_offline = invoice.status == InvoiceStatus.ISSUED and invoice.packed_at is not None
    return ACCEPTED if accepted or packed_offline else INVOICED


def api_status_expr(accepted):
    """api_status in SQL; accepted: SQL that is true when the retailer accepted the invoice."""
    packed_offline = and_(Invoice.status == InvoiceStatus.ISSUED, Invoice.packed_at.is_not(None))
    return case(
        (Invoice.status.not_in(_INVOICED), Invoice.status),
        (or_(accepted, packed_offline), ACCEPTED),
        else_=INVOICED,
    )


def _e_way_bill_number(value: str | None) -> str | None:
    if value is None:
        return None
    digits = "".join(value.split())
    if not E_WAY_BILL_RULE.fullmatch(digits):
        raise ValueError(E_WAY_BILL_MESSAGE)
    return digits


# The consignment's e-way bill number, printed on the invoice (invoices.e_way_bill_number): 12 digits, the spaces
# between them dropped, else 400. Left out, null or blank: none.
EWayBillNumber = Annotated[OptionalText, AfterValidator(_e_way_bill_number)]


class InvoiceLineInput(RequestSchema):
    """An order line by order_line_id, or a product the supplier adds to the order by product_code.

    An order line's quantity may be more than was ordered (over-shipping). unit_price is the price on this
    invoice only; null keeps the order's price (an added product: the retailer's price-group price)."""

    order_line_id: int | None = None
    product_code: OptionalText = Field(default=None, max_length=64)
    invoiced_quantity: Quantity = Field(ge=0)
    unit_price: Decimal | None = None  # checked in the service, so the message can name the product

    @model_validator(mode="after")
    def _one_line(self):
        if (self.order_line_id is None) == (self.product_code is None):
            raise ValueError("Each line needs an order line or a product code.")
        return self


class InvoiceLinesRequest(RequestSchema):
    lines: list[InvoiceLineInput] = Field(min_length=1)
    # Delivery charged on the invoice (invoices/service.py:checked_cartage). Left out: a draft keeps its cartage, and
    # sending uses the draft's (0 without one).
    cartage: Decimal | None = None


class CreateInvoiceRequest(InvoiceLinesRequest):
    order_id: int
    e_way_bill_number: EWayBillNumber = None  # Generate Invoice and Send Invoice; a draft has none
    # Charge GST on this invoice (Generate Invoice and Send Invoice's switch); left out or null: the retailer's GST
    # setting (PUT api/retailers/{id}/gst), which this doesn't change.
    gst_applicable: bool | None = None
    # Where the goods go (their Interstate switch): true, to another state (IGST); false, within the supplier's state
    # (CGST + SGST); left out or null: as the order's addresses say (invoices/service.py:supply_is_interstate).
    interstate: bool | None = None


class CancelInvoiceRequest(RequestSchema):
    reason: OptionalText = Field(default=None, max_length=500)


class SendToPackerRequest(RequestSchema):
    """Send to Packer: one of the active Packers (GET api/ledger/invoice-packers); left out or null, any packer."""

    packer_id: int | None = None


def invoice_json(
    invoice: Invoice, order_number: str | None, retailer_name: str | None, accepted: bool = False,
    packed_by: str | None = None, packing_by: str | None = None, sent_to_packer: str | None = None,
    order_status: str | None = None,
) -> dict:
    """A list row, as the Owner sees it (invoices/routes.py:as_seen_by_user trims it for others). An offline invoice's
    retailer (ledger/offline_invoices.py), until they onboard, is the ledger account: pass the account's name as
    retailer_name.

    Packing (invoices/packing.py): packed_by and packing_by are the names of the users who finished and who started
    packing it. packingStatus is Waiting, InProgress or Packed (null when it can't be packed: order_status is the
    stored status of the invoice's order, which decides it for an Accepted invoice); packingBy and
    packingStartedAt say who is packing it (or who did) and since when, packedBy and packedAt who finished and when.
    sent_to_packer is the name of the Packer Create Invoice sent it to (sentToPacker; null: any packer)."""
    offline = invoice.ledger_account_id is not None
    started = invoice.packing_by_user_id is not None
    return {
        "id": invoice.id,
        "invoiceNumber": invoice.invoice_number,
        "orderId": invoice.order_id,
        "orderNumber": order_number,
        "retailerName": retailer_name or ("" if offline else f"Retailer #{invoice.retailer_id}"),
        "invoiceDate": iso_timestamp(invoice.invoice_date),
        "amount": invoice.grand_total,
        "status": api_status(invoice, accepted),
        "isOffline": offline,
        "ledgerAccountId": invoice.ledger_account_id,
        "packingStatus": packing_status(invoice, order_status),
        "packingBy": packing_by if started else None,
        "packingStartedAt": iso_timestamp(invoice.packing_started_at) if started else None,
        "packedBy": packed_by if invoice.packed_at is not None else None,
        "packedAt": iso_timestamp(invoice.packed_at),
        "sentToPacker": sent_to_packer if invoice.sent_to_packer_id is not None else None,
    }
