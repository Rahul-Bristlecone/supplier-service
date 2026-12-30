from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import Field, StrictBool, field_validator, model_validator

from supplier_service.circles.models import Circle, CircleLocation
from supplier_service.circles.service import area_json
from supplier_service.common.base_model import utcnow
from supplier_service.common.http import CalendarDate, OptionalText, RequestSchema, Text, iso_calendar_date
from supplier_service.invoices.models import Invoice
from supplier_service.ledger.models import (
    BILL_TO_POSITIONS, ONLINE_ORDER, PAYMENT_MODES, PRINT_LAYOUTS, EntryType, LedgerAccount, LedgerEntry,
)
from supplier_service.ledger.service import ZERO, Totals, business_day
from supplier_service.retailers.models import Retailer

MAX_AMOUNT = Decimal("9999999999.99")  # NUMERIC(12, 2)
PaymentMode = Literal["Cash", "Upi", "Cheque", "BankTransfer", "Other"]  # PAYMENT_MODES' keys


class AccountRequest(RequestSchema):
    """An offline retailer's details."""

    name: Text = Field(min_length=1, max_length=120)
    # A/C No.: the retailer's number in the supplier's ledger book (unique per supplier, ignoring case).
    account_no: OptionalText = Field(default=None, max_length=20)
    contact_person: OptionalText = Field(default=None, max_length=120)
    phone: OptionalText = Field(default=None, max_length=20)
    address: OptionalText = Field(default=None, max_length=500)
    notes: OptionalText = Field(default=None, max_length=1000)
    # A null circle clears both.
    circle_id: int | None = None
    location_id: int | None = None


class LinkRequest(RequestSchema):
    retailer_id: int


PRINT_LAYOUT_MESSAGE = "Choose A4 or A5 for the printing layout."
SHOW_SHIP_TO_MESSAGE = "showShipTo must be true or false."
BILL_TO_POSITION_MESSAGE = "Choose Right or Left for where Bill To prints."


class CustomizationRequest(RequestSchema):
    """Customize Retailer. Each setting is optional: one left out keeps its value."""

    payment_reminder_days: Literal[0, 30, 60, 90, 180] | None = None
    per_invoice_payments: StrictBool | None = None
    print_layout: str | None = None
    show_ship_to: object = None  # checked below: only JSON true or false, not pydantic's lax 0/1 or "true"
    bill_to_position: str | None = None

    @field_validator("payment_reminder_days", mode="before")
    @classmethod
    def _interval(cls, value):
        if value is not None and type(value) is not int:
            raise ValueError("Choose 30, 60, 90 or 180 days, or 0 to disable reminders.")
        return value

    @field_validator("print_layout", mode="before")
    @classmethod
    def _layout(cls, value):
        if value is not None and value not in PRINT_LAYOUTS:
            raise ValueError(PRINT_LAYOUT_MESSAGE)
        return value

    @field_validator("show_ship_to", mode="before")
    @classmethod
    def _ship_to(cls, value):
        if value is not None and not isinstance(value, bool):
            raise ValueError(SHOW_SHIP_TO_MESSAGE)
        return value

    @field_validator("bill_to_position", mode="before")
    @classmethod
    def _bill_to(cls, value):
        if value is not None and value not in BILL_TO_POSITIONS:
            raise ValueError(BILL_TO_POSITION_MESSAGE)
        return value

    def apply_to(self, account: LedgerAccount) -> None:
        if self.payment_reminder_days is not None and self.payment_reminder_days != account.payment_reminder_days:
            account.payment_reminder_days = self.payment_reminder_days
            account.payment_reminder_since = utcnow() if self.payment_reminder_days else None
        if self.per_invoice_payments is not None:
            account.per_invoice_payments = self.per_invoice_payments
        if self.print_layout is not None:
            account.print_layout = self.print_layout
        if self.show_ship_to is not None:
            account.show_ship_to = self.show_ship_to
        if self.bill_to_position is not None:
            account.bill_to_position = self.bill_to_position


def print_settings_json(account: LedgerAccount | None) -> dict:
    """How the retailer's invoices print (Customize Retailer › Printing); the defaults (A5, no Ship To, Bill To on the
    left) when there is no account, or for a setting an account not yet saved hasn't had its default filled in."""
    layout = account.print_layout if account else None
    ship_to = account.show_ship_to if account else None
    bill_to = account.bill_to_position if account else None
    return {"printLayout": layout or "A5", "showShipTo": False if ship_to is None else ship_to,
            "billToPosition": bill_to or "Left"}


class EntryRequest(RequestSchema):
    entry_type: Literal["OpeningBalance", "OfflineOrder", "Payment"] = Field(alias="type")
    entry_date: CalendarDate = Field(alias="date")
    amount: Decimal = Field(gt=0, le=MAX_AMOUNT)
    reference: OptionalText = Field(default=None, max_length=64)
    expected_balance: Decimal | None = None
    payment_invoice_id: int | None = Field(default=None, gt=0, strict=True)
    payment_order_id: int | None = Field(default=None, gt=0, strict=True)
    # Payments only (ignored otherwise).
    payment_mode: PaymentMode | None = None
    collected_by: OptionalText = Field(default=None, max_length=120)
    notes: OptionalText = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _payment_mode(self):
        if self.payment_invoice_id and self.payment_order_id:
            raise ValueError("Select only one invoice or order.")
        if (self.payment_invoice_id or self.payment_order_id) and self.entry_type != EntryType.PAYMENT:
            raise ValueError("Only payments can be allocated.")
        if self.entry_type == EntryType.PAYMENT and self.payment_mode is None:
            raise ValueError("Choose how the payment was made.")
        return self


class PaymentUpdateRequest(RequestSchema):
    """Corrects a retailer's last payment: everything but its type."""

    entry_date: CalendarDate = Field(alias="date")
    amount: Decimal = Field(gt=0, le=MAX_AMOUNT)
    payment_mode: PaymentMode
    reference: OptionalText = Field(default=None, max_length=64)
    collected_by: OptionalText = Field(default=None, max_length=120)
    notes: OptionalText = Field(default=None, max_length=1000)


class VoidRequest(RequestSchema):
    reason: Text = Field(min_length=1, max_length=250)


def account_name(account: LedgerAccount, retailer: Retailer | None) -> str:
    if retailer is not None:
        return retailer.business_name
    return account.name or f"Retailer #{account.retailer_id}"


def account_json(
    account: LedgerAccount,
    retailer: Retailer | None,
    circle: Circle | None,
    location: CircleLocation | None,
    balance: Decimal,
    last_payment: tuple[date, Decimal] | None = None,
    opening: tuple[date, Decimal] | None = None,
) -> dict:
    """circle / location: the online retailer's (retailer_settings), else the offline account's own.
    last_payment / opening: (day, amount), from last_payments() / opening_balances()."""
    # An online retailer's own profile wins over details kept from before they onboarded.
    return {
        "id": account.id,
        "name": account_name(account, retailer),
        "isOnline": account.retailer_id is not None,
        "retailerId": account.retailer_id,
        "retailerCode": (retailer.retailer_code if retailer else None) or "",
        # The supplier's own number for the retailer (A/C No.), online or offline.
        "accountNo": account.account_no or "",
        "contactPerson": (retailer.contact_person if retailer else account.contact_person) or "",
        "phone": (retailer.phone if retailer else account.phone) or "",
        "address": (retailer.full_address if retailer else account.address) or "",
        "notes": account.notes or "",
        **area_json(circle, location),
        # What the retailer owes; negative = paid in advance.
        "balance": balance,
        "paymentReminderDays": account.payment_reminder_days or 0,
        "perInvoicePayments": bool(account.per_invoice_payments),
        # The latest day a payment came in, and the total received that day.
        "lastPaymentDate": iso_calendar_date(last_payment[0]) if last_payment else None,
        "lastPaymentAmount": last_payment[1] if last_payment else None,
        # The non-voided OpeningBalance entry (null until one is recorded).
        "openingBalance": opening[1] if opening else None,
        "openingBalanceDate": iso_calendar_date(opening[0]) if opening else None,
        # Customize Retailer › Printing.
        **print_settings_json(account),
    }


_DESCRIPTIONS = {EntryType.OPENING_BALANCE: "Opening balance", EntryType.OFFLINE_ORDER: "Offline order"}


def _description(entry: LedgerEntry) -> str:
    if entry.invoice_id is not None:
        return f"Offline order {entry.invoice.order.order_number}, invoice {entry.reference}"
    if entry.entry_type != EntryType.PAYMENT:
        return _DESCRIPTIONS[entry.entry_type]
    text = f"Payment ({PAYMENT_MODES.get(entry.payment_mode, entry.payment_mode)})"
    return f"{text}, collected by {entry.collected_by}" if entry.collected_by else text


def entry_json(entry: LedgerEntry, balance: Decimal | None = None) -> dict:
    """balance: the running balance after this entry, in a statement (voided entries don't move it). orderNumber and
    invoiceNumber: an invoiced offline order's (null for any other entry, an amount-only offline order too)."""
    debit = entry.entry_type in EntryType.DEBITS
    voided = entry.voided_at is not None
    invoice = entry.invoice if entry.invoice_id is not None else None
    payment_for = None
    if entry.payment_invoice_id:
        payment_for = entry.payment_invoice.invoice_number
    elif entry.payment_order_id:
        payment_for = entry.payment_order.reference or f"Order #{entry.payment_order_id}"
    return {
        "id": entry.id,
        "kind": entry.entry_type,
        "date": iso_calendar_date(entry.entry_date),
        "description": _description(entry),
        "orderNumber": invoice.order.order_number if invoice else None,
        "invoiceNumber": invoice.invoice_number if invoice else None,
        "reference": entry.reference or "",
        "paymentMode": entry.payment_mode,
        "collectedBy": entry.collected_by or "",
        "notes": entry.notes or "",
        "debit": entry.amount if debit else ZERO,
        "credit": ZERO if debit else entry.amount,
        "balance": None if voided else balance,
        "isVoided": voided,
        "voidReason": entry.void_reason or "",
        "invoiceId": entry.invoice_id,
        "paymentInvoiceId": entry.payment_invoice_id,
        "paymentOrderId": entry.payment_order_id,
        "paymentFor": payment_for,
        "canVoid": not voided,
    }


def invoice_entry_json(invoice: Invoice, order_number: str, balance: Decimal | None = None) -> dict:
    """A sent invoice as a statement entry: read-only (fixing it means fixing the invoice)."""
    return {
        "id": None,
        "kind": ONLINE_ORDER,
        "date": iso_calendar_date(business_day(invoice.invoice_date)),
        "description": f"Online order {order_number}",
        "orderNumber": order_number,
        "invoiceNumber": invoice.invoice_number,
        "reference": invoice.invoice_number,
        "paymentMode": None,
        "collectedBy": "",
        "notes": "",
        "debit": invoice.grand_total,
        "credit": ZERO,
        "balance": balance,
        "isVoided": False,
        "voidReason": "",
        "invoiceId": invoice.id,
        "canVoid": False,
    }


def day_book_amounts(owed_at_start: Decimal, day: Totals) -> dict:
    return {
        "openingBalance": owed_at_start,
        "onlineOrders": day.online_orders,
        "offlineOrders": day.offline_orders,
        "payments": day.payments,
        "closingBalance": owed_at_start + day.online_orders + day.offline_orders - day.payments,
    }
