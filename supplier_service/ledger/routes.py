import re
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from flask import Blueprint, request
from pydantic import Field
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.orm import selectinload

from supplier_service.auth.roles import Permission, check, ledger_circle, requires
from supplier_service.circles.models import Circle, CircleLocation
from supplier_service.circles.service import checked_area
from supplier_service.common.base_model import clashes, utcnow
from supplier_service.common.errors import ApiError, not_found
from supplier_service.common.http import (
    OptionalText,
    Quantity,
    RequestSchema,
    iso_calendar_date,
    iso_timestamp,
    matches,
    paginate_list,
    parse_body,
    query_date,
    search_term,
    sort_descending,
)
from supplier_service.common.security import current_supplier, current_user, require_supplier
from supplier_service.extensions.database import db
from supplier_service.catalogue.models import Product
from supplier_service.invoices.models import Invoice, InvoiceLine, InvoiceStatus
from supplier_service.invoices.routes import invoice_detail_json
from supplier_service.invoices.schemas import EWayBillNumber
from supplier_service.ledger import offline_invoices
from supplier_service.ledger.models import ONLINE_ORDER, EntryType, LedgerAccount, LedgerEntry
from supplier_service.ledger.reconciliation import reconcile
from supplier_service.ledger.schemas import (
    AccountRequest,
    CustomizationRequest,
    EntryRequest,
    LinkRequest,
    PaymentUpdateRequest,
    VoidRequest,
    account_json,
    account_name,
    day_book_amounts,
    entry_json,
    invoice_entry_json,
)
from supplier_service.ledger.service import (
    ZERO,
    business_day,
    business_today,
    day_start,
    ensure_online_accounts,
    last_payments,
    opening_balances,
    sent_invoices,
    totals,
)
from supplier_service.notes.models import RetailerNote
from supplier_service.notifications.service import payment_by_salesman
from supplier_service.orders.models import Order
from supplier_service.retailers.models import Retailer, RetailerSettings, SupplierConnection
from supplier_service.retailers.service import same_retailer, settings_for

bp = Blueprint("ledger", __name__, url_prefix="/api")
bp.before_request(require_supplier)

MONEY = Decimal("0.01")
DAY_BOOK_ACCOUNT_KEYS = ("name", "isOnline", "circleId", "circleName", "locationId", "locationName")
DIGITS = re.compile(r"[0-9]+")


def _account_circle_id():
    """SQL, in _account_rows: the account's circle id, the online retailer's (retailer_settings) else its own."""
    return case((LedgerAccount.retailer_id.is_(None), LedgerAccount.circle_id), else_=RetailerSettings.circle_id)


def _account_rows(supplier_id: int):
    """select(LedgerAccount, Retailer | None, Circle | None, CircleLocation | None): every account of the supplier.

    The circle and location are the online retailer's (retailer_settings), else the offline account's own. The routes
    read them through _visible_rows; the owner's data export reads them all."""
    offline = LedgerAccount.retailer_id.is_(None)
    location_id = case((offline, LedgerAccount.location_id), else_=RetailerSettings.location_id)
    return (
        select(LedgerAccount, Retailer, Circle, CircleLocation)
        .outerjoin(Retailer, Retailer.id == LedgerAccount.retailer_id)
        .outerjoin(RetailerSettings, same_retailer(RetailerSettings, LedgerAccount))
        .outerjoin(Circle, Circle.id == _account_circle_id())
        .outerjoin(CircleLocation, CircleLocation.id == location_id)
        .where(LedgerAccount.supplier_id == supplier_id)
    )


def _visible_rows():
    """_account_rows for the signed-in user: a Salesman sees only their circle's retailers (auth/roles.py), so every
    other account is missing from their lists and answers 404, like another supplier's."""
    stmt = _account_rows(current_supplier().id)
    if (circle_id := ledger_circle()) is not None:
        stmt = stmt.where(_account_circle_id() == circle_id)
    return stmt


def _invoice_account_match():
    """ON clause linking an online invoice by retailer, or an offline invoice by its ledger account."""
    return and_(
        LedgerAccount.supplier_id == Invoice.supplier_id,
        or_(
            LedgerAccount.id == Invoice.ledger_account_id,
            and_(Invoice.ledger_account_id.is_(None), LedgerAccount.retailer_id == Invoice.retailer_id),
        ),
    )


def _purchased_invoice_line():
    """A positive invoiced quantity on an invoice that contributes a purchase, not a draft or cancelled sale."""
    return and_(
        InvoiceLine.invoiced_quantity > 0,
        Invoice.status.notin_((InvoiceStatus.DRAFT, InvoiceStatus.CANCELLED)),
    )


def _matching_rows():
    """Apply visibility, text and area filters before fetching any account details."""
    supplier_id = current_supplier().id
    ensure_online_accounts(supplier_id)
    stmt = _visible_rows()
    search = search_term()
    if search:
        stmt = stmt.where(
            matches(
                search, LedgerAccount.name, LedgerAccount.account_no, Retailer.business_name, Retailer.retailer_code,
                Circle.name, CircleLocation.name,
            )
        )
    for key, column in (("circleId", Circle.id), ("locationId", CircleLocation.id)):
        if (wanted := request.args.get(key, type=int)) is not None:
            stmt = stmt.where(column == wanted)
    if (kind := request.args.get("type")) in ("online", "offline"):
        stmt = stmt.where(LedgerAccount.retailer_id.is_not(None) if kind == "online" else LedgerAccount.retailer_id.is_(None))
    if (product_id := request.args.get("productId", type=int)) is not None:
        purchased = (
            select(LedgerAccount.id)
            .join(Invoice, _invoice_account_match())
            .join(InvoiceLine, InvoiceLine.invoice_id == Invoice.id)
            .where(Invoice.supplier_id == supplier_id, InvoiceLine.product_id == product_id, _purchased_invoice_line())
        )
        stmt = stmt.where(LedgerAccount.id.in_(purchased))
    return stmt


def _filtered_accounts() -> list[dict]:
    """Only the fields needed to sort, page and total the filtered list. Keep Python's natural A/C order."""
    rows = db.session.execute(_matching_rows().with_only_columns(
        LedgerAccount.id, LedgerAccount.account_no, LedgerAccount.name, LedgerAccount.retailer_id, Retailer.business_name,
    )).all()
    if not rows:
        return []
    # Keep IN lists bounded even when a supplier has many thousands of accounts.
    ids = [row.id for row in rows] if len(rows) <= 200 else None
    balances = totals(current_supplier().id, account_id=ids)
    dues_only = request.args.get("dues") == "true"
    accounts = []
    for account_id, number, name, retailer_id, business in rows:
        balance = balances[account_id].net
        if not dues_only or balance > 0:
            accounts.append({
                "id": account_id, "accountNo": number or "", "balance": balance,
                "name": business if business is not None else name or f"Retailer #{retailer_id}",
            })
    return accounts


def _owned_row(account_id: int):
    row = db.session.execute(_visible_rows().where(LedgerAccount.id == account_id)).first()
    if row is None:
        raise not_found()
    return row


def _owned_account(account_id: int) -> LedgerAccount:
    return _owned_row(account_id)[0]


def _account_response(account_id: int, row=None) -> dict:
    """row: the account's _owned_row, when the request has just read it (and changed nothing since)."""
    supplier_id = current_supplier().id
    account, retailer, circle, location = row or _owned_row(account_id)
    balance = totals(supplier_id, account_id=account.id)[account.id].net
    return account_json(
        account, retailer, circle, location, balance,
        last_payments(supplier_id, account.id).get(account.id), opening_balances(supplier_id, account.id).get(account.id),
    )


def account_number_order(account: dict) -> tuple:
    """Sort key: A/C No. order, as a ledger book keeps it and the client's printed balance sheet lists it
    (BalanceSheet.CompareAccountNumbers): runs of digits by their value, so 2, 2A, 3, 10; any other character by
    itself, ignoring case. The retailers without a number come last, by name."""
    number = account["accountNo"].strip()
    parts, at = [], 0
    for run in DIGITS.finditer(number):
        parts += [_character_order(c) for c in number[at:run.start()]]
        # Every digit's code sits between the same two characters, so "0" stands in for the run's first digit.
        parts.append((ord("0"), int(run.group())))
        at = run.end()
    parts += [_character_order(c) for c in number[at:]]
    return not number, parts, account["name"].lower(), account["id"]


def _character_order(character: str) -> tuple[int, int]:
    upper = character.upper()
    return ord(upper if len(upper) == 1 else character), 0


def _sort(accounts: list[dict], last_paid: dict) -> list[dict]:
    """By A/C No. (account_number_order), or sortBy=balance | lastPayment, sortDir=asc|desc. Ties stay in A/C No.
    order (the sorts are stable).

    sortDir defaults to asc, except for balance: largest dues first."""
    sort_by = request.args.get("sortBy")
    descending = sort_descending(default=sort_by == "balance")
    accounts = sorted(accounts, key=account_number_order)
    match sort_by:
        case "balance":
            accounts.sort(key=lambda a: a["balance"], reverse=descending)
        case "lastPayment":
            # Values are (day, amount). Never paid goes last in either direction.
            paid = [a for a in accounts if a["id"] in last_paid]
            paid.sort(key=lambda a: last_paid[a["id"]], reverse=descending)
            accounts = paid + [a for a in accounts if a["id"] not in last_paid]
        case _:
            if descending:
                accounts.reverse()
    return accounts


@bp.get("/ledger/accounts")
@requires(Permission.LEDGER_VIEW)
def list_accounts():
    """The optional summary uses exactly the balances that determine this page's order and membership."""
    accounts = _filtered_accounts()
    supplier_id = current_supplier().id
    by_payment = request.args.get("sortBy") == "lastPayment"
    paid = last_payments(supplier_id) if by_payment and accounts else {}
    page = paginate_list(_sort(accounts, paid))
    if request.args.get("includeSummary") == "true":
        page["summary"] = _summary(accounts)

    ids = [item["id"] for item in page["items"]]
    if ids:
        if not by_payment:
            paid = last_payments(supplier_id, ids)
        openings = opening_balances(supplier_id, ids)
        # Reapply visibility when loading contact details. Preserve the order of the selected page.
        rows = {row[0].id: row for row in db.session.execute(_visible_rows().where(LedgerAccount.id.in_(ids)))}
        page["items"] = [
            account_json(*rows[item["id"]], item["balance"], paid.get(item["id"]), openings.get(item["id"]))
            for item in page["items"] if item["id"] in rows
        ]
    return page


@bp.get("/ledger/accounts/all")
@requires(Permission.LEDGER_VIEW)
def all_accounts():
    """Every account, by name, for pickers."""
    supplier_id = current_supplier().id
    ensure_online_accounts(supplier_id)
    balances = totals(supplier_id)
    paid = last_payments(supplier_id)
    openings = opening_balances(supplier_id)
    accounts = [
        account_json(account, retailer, circle, location, balances[account.id].net, paid.get(account.id), openings.get(account.id))
        for account, retailer, circle, location in db.session.execute(_visible_rows())
    ]
    return sorted(accounts, key=lambda a: (a["name"].lower(), a["id"]))


@bp.get("/ledger/products")
@requires(Permission.LEDGER_VIEW)
def ledger_products():
    """Distinct products with positive quantities on non-draft, non-cancelled invoices for visible retailers."""
    supplier_id = current_supplier().id
    ensure_online_accounts(supplier_id)
    visible_accounts = _visible_rows().with_only_columns(LedgerAccount.id).subquery()
    rows = db.session.execute(
        select(Product.id, Product.product_code, Product.product_name)
        .join(InvoiceLine, InvoiceLine.product_id == Product.id)
        .join(Invoice, Invoice.id == InvoiceLine.invoice_id)
        .join(LedgerAccount, _invoice_account_match())
        .where(
            Product.supplier_id == supplier_id,
            Invoice.supplier_id == supplier_id,
            _purchased_invoice_line(),
            LedgerAccount.id.in_(select(visible_accounts.c.id)),
        )
        .distinct()
        .order_by(Product.product_name, Product.product_code, Product.id)
    )
    return [{"id": product_id, "productCode": code, "name": name} for product_id, code, name in rows]


@bp.get("/ledger/summary")
@requires(Permission.LEDGER_VIEW)
def ledger_summary():
    """accountCount, accountsWithDues and totalDue: the retailers the list shows for the same search and filters
    (see _filtered_accounts; every retailer without any). todayOrders and todayPayments: the whole business, today
    (business day), whatever the filters; for a Salesman, their circle's retailers."""
    return _summary(_filtered_accounts())


def _summary(accounts: list[dict]) -> dict:
    dues = [account["balance"] for account in accounts if account["balance"] > 0]
    today = business_today()
    by_account = totals(current_supplier().id, start=today, end=today + timedelta(days=1))
    if ledger_circle() is not None:
        visible = set(db.session.scalars(_visible_rows().with_only_columns(LedgerAccount.id)))
        by_account = {account_id: day for account_id, day in by_account.items() if account_id in visible}
    day = by_account.values()
    return {
        "date": iso_calendar_date(today),
        "accountCount": len(accounts),
        "accountsWithDues": len(dues),
        "totalDue": sum(dues, ZERO),
        "todayOrders": sum((t.online_orders + t.offline_orders for t in day), ZERO),
        "todayPayments": sum((t.payments for t in day), ZERO),
    }


@bp.post("/ledger/accounts")
@requires(Permission.LEDGER_EDIT)
def create_account():
    """Adds an offline retailer (one not onboarded yet)."""
    account = LedgerAccount(supplier_id=current_supplier().id)
    _apply_account(account, parse_body(AccountRequest))
    db.session.add(account)
    db.session.commit()
    return _account_response(account.id), 201


@bp.put("/ledger/accounts/<int:account_id>")
@requires(Permission.LEDGER_EDIT)
def update_account(account_id: int):
    account = _owned_account(account_id)
    if account.retailer_id is not None:
        raise ApiError(400, "An online retailer's details come from their own profile.")
    _apply_account(account, parse_body(AccountRequest))
    db.session.commit()
    return _account_response(account.id)


@bp.put("/ledger/accounts/<int:account_id>/customization")
@requires(Permission.LEDGER_EDIT)
def customize_account(account_id: int):
    """Save payment and printing preferences for one online or offline retailer."""
    body = parse_body(CustomizationRequest)
    account = _owned_account(account_id)
    body.apply_to(account)
    db.session.commit()
    return _account_response(account.id)


@bp.post("/ledger/accounts/<int:account_id>/link")
@requires(Permission.LEDGER_EDIT)
def link_account(account_id: int):
    """An offline retailer has onboarded: their history joins their online account, so they have one balance, and
    their offline orders and invoices become theirs (the Retailer Portal shows them from now on). The offline account
    is kept; an online account the retailer already had gives it its entries and notes and is deleted."""
    body = parse_body(LinkRequest)
    supplier_id = current_supplier().id
    account = _owned_account(account_id)
    if account.retailer_id is not None:
        raise ApiError(400, "This retailer is already online.")
    connected = select(SupplierConnection.id).filter_by(supplier_id=supplier_id, retailer_id=body.retailer_id)
    if db.session.scalar(connected) is None:
        raise ApiError(400, "Retailer not found among your connected retailers.")
    online = db.session.scalar(select(LedgerAccount).filter_by(supplier_id=supplier_id, retailer_id=body.retailer_id))
    if online is not None:
        db.session.execute(update(LedgerEntry).where(LedgerEntry.account_id == online.id).values(account_id=account.id))
        db.session.execute(update(RetailerNote).where(RetailerNote.account_id == online.id).values(account_id=account.id))
        for model in (Order, Invoice):  # offline orders an earlier link brought to the online account
            db.session.execute(update(model).where(model.ledger_account_id == online.id).values(ledger_account_id=account.id))
        db.session.delete(online)
        db.session.flush()  # frees the retailer id before this account takes it
    for model in (Order, Invoice):
        db.session.execute(
            update(model).where(model.ledger_account_id == account.id).values(retailer_id=body.retailer_id)
        )
    # Online accounts show the retailer's circle: the offline one carries over only if the retailer has none.
    if account.circle_id is not None:
        settings = settings_for(supplier_id, body.retailer_id)
        if settings.circle_id is None:
            settings.circle_id, settings.location_id = account.circle_id, account.location_id
        account.circle_id = account.location_id = None
    account.retailer_id = body.retailer_id
    db.session.commit()
    return _account_response(account.id)


@bp.get("/ledger/accounts/<int:account_id>/statement")
@requires(Permission.LEDGER_VIEW)
def account_statement(account_id: int):
    """Entries from..to (default: this month so far) with a running balance, starting from what was owed before.

    all=true: the whole history up to `to` (Retailer Ledger in the app); `from` is ignored, nothing was owed before,
    and the response's `from` is the first entry's day (`to` when there are none)."""
    supplier_id = current_supplier().id
    row = _owned_row(account_id)
    account = row[0]
    today = business_today()
    start = None if request.args.get("all") == "true" else query_date("from") or today.replace(day=1)
    end = query_date("to") or today
    if start is not None and end < start:
        raise ApiError(400, "The To date can't be before the From date.")

    # (sort key, payload builder, its arguments): by day; an opening balance first in its day, then in the order
    # recorded.
    rows = []
    in_dates = [LedgerEntry.entry_date <= end] + ([LedgerEntry.entry_date >= start] if start else [])
    entries = db.session.scalars(
        select(LedgerEntry)
        .where(LedgerEntry.account_id == account.id, *in_dates)
        # An invoiced offline order's description names its order: load those invoices, with their orders, in one
        # query, not two per entry.
        .options(selectinload(LedgerEntry.invoice).joinedload(Invoice.order),
                 selectinload(LedgerEntry.payment_invoice), selectinload(LedgerEntry.payment_order))
    )
    for entry in entries:
        first = entry.entry_type == EntryType.OPENING_BALANCE
        rows.append(((entry.entry_date, not first, entry.created_at), entry_json, (entry,)))
    if account.retailer_id is not None:
        invoiced_in_dates = [Invoice.invoice_date < day_start(end + timedelta(days=1))]
        if start:
            invoiced_in_dates.append(Invoice.invoice_date >= day_start(start))
        invoices = db.session.execute(
            select(Invoice, Order.order_number)
            .join(Order, Order.id == Invoice.order_id)
            .where(
                Invoice.supplier_id == supplier_id,
                Invoice.retailer_id == account.retailer_id,
                sent_invoices(),
                *invoiced_in_dates,
            )
        )
        for invoice, order_number in invoices:
            rows.append(((business_day(invoice.invoice_date), True, invoice.invoice_date), invoice_entry_json, (invoice, order_number)))
    rows.sort(key=lambda row: row[0])

    if start is None:
        start = rows[0][0][0] if rows else end
        opening = balance = ZERO
    else:
        opening = balance = totals(supplier_id, end=start, account_id=account.id)[account.id].net
    # Current allocations include payments outside the displayed period.
    paid = reconcile(account).paid if account.per_invoice_payments else {}
    debits = credits = ZERO
    items = []
    for _, build, arguments in rows:
        item = build(*arguments)
        if not item["isVoided"]:
            if account.per_invoice_payments and item["kind"] in (ONLINE_ORDER, EntryType.OFFLINE_ORDER):
                key = (item["invoiceId"], None) if item["invoiceId"] else (None, item["id"])
                item["paidAmount"] = paid.get(key, ZERO)
            debits += item["debit"]
            credits += item["credit"]
            balance += item["debit"] - item["credit"]
            item["balance"] = balance
        items.append(item)
    return {
        "account": _account_response(account.id, row),
        "from": iso_calendar_date(start),
        "to": iso_calendar_date(end),
        "openingBalance": opening,
        "totalDebit": debits,
        "totalCredit": credits,
        "closingBalance": balance,
        "entries": items,
    }


def _check_allocation(account, invoice_id, order_id, amount, previous=ZERO, expected_balance=None):
    """The account is locked first. Validate against current invoice and account headroom."""
    account_id = account.id
    if invoice_id is not None:
        total = db.session.scalar(
            select(Invoice.grand_total).join(LedgerAccount, _invoice_account_match())
            .where(LedgerAccount.id == account_id, Invoice.id == invoice_id,
                   Invoice.status.notin_((InvoiceStatus.DRAFT, InvoiceStatus.CANCELLED)))
            .with_for_update(of=Invoice)
        )
    else:
        total = db.session.scalar(
            select(LedgerEntry.amount).filter_by(id=order_id, account_id=account_id, entry_type=EntryType.OFFLINE_ORDER,
                                                 invoice_id=None, voided_at=None).with_for_update()
        )
    if total is None:
        raise ApiError(400, "Choose an active invoice or order for this retailer.")
    allocation = reconcile(account)
    due = allocation.remaining.get((invoice_id, order_id))
    if due is None:
        raise ApiError(400, "Choose an active invoice or order for this retailer.")
    # An edit replaces the old payment. Corrections may reduce it even on an account in credit.
    limit = previous + min(due, max(ZERO, allocation.balance))
    if limit <= ZERO:
        raise ApiError(409, "Payment for this invoice is already made.")
    if amount > limit:
        raise ApiError(400, "Payment exceeds the remaining amount on this invoice.")
    _check_balance(expected_balance, allocation.balance)


def _check_balance(expected, actual):
    if expected is not None and actual != expected:
        raise ApiError(409, "The outstanding balance changed. Refresh the ledger before recording payment.")


@bp.post("/ledger/accounts/<int:account_id>/entries")
@requires(Permission.LEDGER_PAYMENT)
def add_entry(account_id: int):
    """Records a payment (LEDGER_PAYMENT: a Salesman too, for their circle's retailers) or an opening balance
    (LEDGER_EDIT). A Salesman's payment is told to the Owner and Managers (notifications/service.py), in the same
    transaction."""
    body = parse_body(EntryRequest)
    if body.entry_type != EntryType.PAYMENT:
        check(Permission.LEDGER_EDIT)
    account, retailer, _, _ = _owned_row(account_id)
    amount = _checked_amount(body.amount)
    _check_not_future(body.entry_date)
    if body.entry_type == EntryType.OPENING_BALANCE:
        existing = select(LedgerEntry.id).filter_by(account_id=account.id, entry_type=EntryType.OPENING_BALANCE, voided_at=None)
        if db.session.scalar(existing) is not None:
            raise ApiError(400, "This retailer already has an opening balance. Void it to enter a different one.")
    payment = body.entry_type == EntryType.PAYMENT
    if payment:
        db.session.refresh(account, ["per_invoice_payments"], with_for_update=True)
        if body.payment_invoice_id or body.payment_order_id:
            if not account.per_invoice_payments:
                raise ApiError(400, "Per-invoice payments are disabled for this retailer.")
            _check_allocation(account, body.payment_invoice_id, body.payment_order_id, amount,
                              expected_balance=body.expected_balance)
        elif body.expected_balance is not None:
            # A stale bulk payment must not silently turn into an advance.
            _check_balance(body.expected_balance, totals(account.supplier_id, account_id=account.id)[account.id].net)
    entry = LedgerEntry(
        payment_invoice_id=body.payment_invoice_id,
        payment_order_id=body.payment_order_id,
        account_id=account.id,
        entry_type=body.entry_type,
        entry_date=body.entry_date,
        amount=amount,
        reference=body.reference,
        payment_mode=body.payment_mode if payment else None,
        collected_by=body.collected_by if payment else None,
        notes=body.notes,
    )
    db.session.add(entry)
    if payment:
        payment_by_salesman(entry, account_name(account, retailer), current_user())
    db.session.commit()
    return entry_json(entry), 201


@bp.post("/ledger/entries/<int:entry_id>/void")
@requires(Permission.LEDGER_EDIT)
def void_entry(entry_id: int):
    """A wrong entry stays visible with the reason, but no longer counts. Voiding an invoiced offline order cancels
    its invoice (and returns its stock), which takes the right to send invoices."""
    body = parse_body(VoidRequest)
    entry = _owned_entry(entry_id, lock=True)
    if entry.voided_at is not None:
        raise ApiError(400, "This entry is already voided.")
    if entry.invoice_id is not None:
        check(Permission.INVOICES_SEND)
        offline_invoices.cancel_offline_invoice(entry.invoice, body.reason)
    else:
        entry.voided_at = utcnow()
        entry.void_reason = body.reason
    db.session.commit()
    return entry_json(entry)


# -- offline invoices (ledger/offline_invoices.py) ----------------------------------------------------


class OfflineInvoiceLineRequest(RequestSchema):
    product_id: int
    quantity: Quantity
    unit_price: Decimal  # checked in the service, so the message can name the product


class OfflineInvoiceRequest(RequestSchema):
    gst_applicable: bool = True
    notes: OptionalText = Field(default=None, max_length=500)
    lines: list[OfflineInvoiceLineRequest] = Field(default_factory=list, max_length=100)
    cartage: Decimal | None = None  # delivery charged on the invoice; GST applies to it too
    # The Packer to send it to (GET api/ledger/invoice-packers); left out or null, any packer can pack it.
    packer_id: int | None = None
    e_way_bill_number: EWayBillNumber = None  # see invoices/schemas.py
    # The goods go to another state (IGST); left out or false, within the supplier's own (CGST + SGST). The account's
    # address has no state, so the supplier says (invoices/gst.py).
    interstate: bool = False


@bp.get("/ledger/invoice-products")
@requires(Permission.INVOICES_SEND)
def invoice_products():
    """Active products to put on an offline invoice, each with its Standard price and what's available."""
    limit = request.args.get("limit", default=20, type=int)
    return offline_invoices.invoice_products(current_supplier().id, search_term(), limit)


@bp.get("/ledger/invoice-packers")
@requires(Permission.INVOICES_SEND)
def invoice_packers():
    """The Packers Create Invoice can send an invoice to: the supplier's active Packers, by name."""
    return offline_invoices.invoice_packers(current_supplier().id)


@bp.post("/ledger/accounts/<int:account_id>/invoices")
@requires(Permission.INVOICES_SEND)
def create_offline_invoice(account_id: int):
    """An invoice for an offline retailer's order: issued, recorded in the ledger, its stock taken. With packerId, it
    is sent to that Packer: only they (and the Owner and Managers) see it to pack (invoices/packing.py:open_to). With
    eWayBillNumber, the invoice records (and prints) it."""
    body = parse_body(OfflineInvoiceRequest)
    account = _owned_account(account_id)
    lines = [offline_invoices.Line(line.product_id, int(line.quantity), line.unit_price) for line in body.lines]
    invoice = offline_invoices.create_offline_invoice(
        account, lines, body.gst_applicable, body.notes, body.cartage, body.packer_id, body.e_way_bill_number,
        body.interstate,
    )
    db.session.commit()
    return invoice_detail_json(invoice), 201


@bp.get("/ledger/accounts/<int:account_id>/payments")
@requires(Permission.LEDGER_VIEW)
def account_payments(account_id: int):
    """The retailer's latest payments that count (limit, default 10, at most 50), newest first, and how many there are.
    The first is their last payment, the only one that can be edited (canEdit)."""
    account = _owned_account(account_id)
    limit = min(max(request.args.get("limit", 10, type=int), 1), 50)
    payments = _counted_payments(account.id)
    total = db.session.scalar(select(func.count()).select_from(payments.subquery()))
    items = []
    payments = payments.options(selectinload(LedgerEntry.payment_invoice), selectinload(LedgerEntry.payment_order))
    for index, entry in enumerate(db.session.scalars(payments.order_by(*LATEST_PAYMENT_FIRST).limit(limit))):
        item = entry_json(entry)
        item["canEdit"] = index == 0
        item["recordedAt"] = iso_timestamp(entry.created_at)
        items.append(item)
    return {"payments": items, "totalCount": total}


@bp.put("/ledger/entries/<int:entry_id>")
@requires(Permission.LEDGER_EDIT)
def update_payment(entry_id: int):
    """Corrects a retailer's last payment (any other entry is voided instead). Same rules as recording one; the
    balance, Last Payment and today's collections follow from the entry."""
    body = parse_body(PaymentUpdateRequest)
    entry = _owned_entry(entry_id, lock=True)
    if entry.entry_type != EntryType.PAYMENT:
        raise ApiError(400, "Only payments can be edited.")
    last = db.session.scalar(_counted_payments(entry.account_id).order_by(*LATEST_PAYMENT_FIRST).limit(1))
    if entry.voided_at is not None or last is None or last.id != entry.id:
        raise ApiError(400, "Only the last payment can be edited.")
    amount = _checked_amount(body.amount)
    if entry.payment_invoice_id or entry.payment_order_id:
        _check_allocation(entry.account, entry.payment_invoice_id, entry.payment_order_id, amount, entry.amount)
    entry.amount = amount
    _check_not_future(body.entry_date)
    entry.entry_date = body.entry_date
    entry.payment_mode = body.payment_mode
    entry.reference = body.reference
    entry.collected_by = body.collected_by
    entry.notes = body.notes
    db.session.commit()
    return entry_json(entry)


# Newest first: by business day, then the later recorded (id breaks ties within the same instant).
LATEST_PAYMENT_FIRST = (LedgerEntry.entry_date.desc(), LedgerEntry.created_at.desc(), LedgerEntry.id.desc())


def _counted_payments(account_id: int):
    """SELECT of an account's payments that count (not voided)."""
    return select(LedgerEntry).where(
        LedgerEntry.account_id == account_id, LedgerEntry.entry_type == EntryType.PAYMENT, LedgerEntry.voided_at.is_(None)
    )


def _owned_entry(entry_id: int, *, lock: bool = False) -> LedgerEntry:
    query = (
        select(LedgerEntry)
        .join(LedgerEntry.account)
        .where(LedgerEntry.id == entry_id, LedgerAccount.supplier_id == current_supplier().id)
    )
    if lock:
        # Serialize edits and reversals with payments on the same account, including other invoices.
        db.session.scalar(select(LedgerAccount.id).join(LedgerEntry, LedgerAccount.id == LedgerEntry.account_id)
                          .where(LedgerEntry.id == entry_id, LedgerAccount.supplier_id == current_supplier().id)
                          .with_for_update(of=LedgerAccount))
    entry = db.session.scalar(query.with_for_update(of=LedgerEntry) if lock else query)
    if entry is None:
        raise not_found()
    return entry


def _checked_amount(amount: Decimal) -> Decimal:
    amount = amount.quantize(MONEY, rounding=ROUND_HALF_UP)
    if amount <= 0:
        raise ApiError(400, "Amount must be greater than zero.")
    return amount


def _check_not_future(day) -> None:
    if day > business_today():
        raise ApiError(400, "The date can't be in the future.")


@bp.get("/ledger/daybook")
@requires(Permission.LEDGER_VIEW)
def day_book():
    """One business day (default today), per retailer: owed at the start, orders and payments that day, owed at the end.

    Lists retailers who owe something (or are in advance) or had activity that day. An opening balance dated
    that day counts as owed at the start: it is what the paper ledger carried over.
    """
    supplier_id = current_supplier().id
    day = query_date("date") or business_today()
    ensure_online_accounts(supplier_id)
    before = totals(supplier_id, end=day)
    during = totals(supplier_id, start=day, end=day + timedelta(days=1))

    rows = []
    for account, retailer, circle, location in db.session.execute(_visible_rows()):
        that_day = during[account.id]
        owed_at_start = before[account.id].net + that_day.opening
        if not (owed_at_start or that_day.online_orders or that_day.offline_orders or that_day.payments):
            continue
        rows.append({
            "accountId": account.id,
            **{key: value for key, value in account_json(account, retailer, circle, location, ZERO).items() if key in DAY_BOOK_ACCOUNT_KEYS},
            **day_book_amounts(owed_at_start, that_day),
        })
    rows.sort(key=lambda row: (row["name"].lower(), row["accountId"]))
    columns = ("openingBalance", "onlineOrders", "offlineOrders", "payments", "closingBalance")
    return {
        "date": iso_calendar_date(day),
        "rows": rows,
        "totals": {column: sum((row[column] for row in rows), ZERO) for column in columns},
    }


def _apply_account(account: LedgerAccount, body: AccountRequest) -> None:
    if clashes(
        account,
        LedgerAccount.supplier_id == account.supplier_id,
        LedgerAccount.retailer_id.is_(None),
        func.lower(LedgerAccount.name) == body.name.lower(),
    ):
        raise ApiError(409, "An offline retailer with this name already exists.")
    if body.account_no is not None and clashes(
        account,
        LedgerAccount.supplier_id == account.supplier_id,
        func.lower(LedgerAccount.account_no) == body.account_no.lower(),
    ):
        raise ApiError(409, f"Another retailer already has A/C No. {body.account_no}.")
    account.name = body.name
    # Left out (an app from before A/C No.): the account keeps its number. null or blank clears it.
    if "account_no" in body.model_fields_set:
        account.account_no = body.account_no
    account.contact_person = body.contact_person
    account.phone = body.phone
    account.address = body.address
    account.notes = body.notes
    account.circle_id, account.location_id = checked_area(account.supplier_id, body.circle_id, body.location_id)
