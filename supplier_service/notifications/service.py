"""Notifications: the app's Notifications page, and the Windows notifications the app shows while it is open.

Who sees what. Each row's audience is the permission of whoever can see what it is about (AUDIENCES):
- order_placed (a retailer placed an order): ORDERS_VIEW; invoice_accepted (a retailer accepted an invoice):
  INVOICES_VIEW; low_stock (a product fell to its reorder level): STOCK_VIEW. The Owner, Managers, Receptionists and
  Accountants.
- packing_started, packing_stopped, packing_finished (what a Packer did): PACKING_MANAGE. The Owner and Managers.
- payment_recorded (a Salesman recorded a retailer's payment): SALESMAN_PAYMENTS. The Owner and Managers.
Packers and Salesmen get none. Nobody sees a row their own action wrote (actor_user_id): they know already.

Where each is written, in the same transaction as what it tells of, so neither happens without the other:
- order_placed and invoice_accepted: by the retailer service (its orders/service.py:place_order and
  invoices/service.py:accept_invoice), which may only insert rows here (retailers/shared_views.py GRANTS). An offline
  order the supplier records itself (Create Invoice) isn't one: the supplier knows of it.
- packing_*: invoices/packing.py, when a Packer starts packing (Start Packing or Pack Next), stops their own packing or
  finishes (packing_by_packer). Not when the Owner or a Manager packs, releases someone's packing or takes it over:
  they are the audience, and the rows tell them what the Packers are doing.
- low_stock: inventory/service.py, when a stock movement or a reservation takes a product's available quantity from
  above its reorder level to at or below it (is_low_stock, the rule that shows its code in red), once per crossing.
- payment_recorded: ledger/routes.py:add_entry, when a Salesman records a payment (payment_by_salesman). Not when
  anyone else does: the Owner and Managers are told what the Salesmen collect on their rounds.

The text is composed here (and by the retailer service for its two kinds), so the app shows it as it comes.

Read marker: supplier_users.notifications_read_at, each person's own. Rows newer than it are unread. Null means since
the user was added (created_at), so a new user doesn't start with a backlog; migration 0037 set it to the migration's
time for the users there were. It only moves forward (mark_read).

Cleared marker: supplier_users.notifications_cleared_at, each person's own (Clear All, migration 0043). Only rows newer
than it are listed; null lists them all. It only moves forward, and moves the read marker with it (clear): what is
cleared is read. The rows themselves stay, for everyone else who sees them.
"""

from datetime import datetime

from flask import g, has_app_context
from sqlalchemy import func, or_, select, update

from supplier_service.auth.models import SupplierUser
from supplier_service.auth.roles import Permission, Role, allows
from supplier_service.catalogue.models import Product
from supplier_service.common.base_model import naive_utcnow
from supplier_service.common.http import iso_timestamp
from supplier_service.common.money import rupees
from supplier_service.extensions.database import db
from supplier_service.ledger.models import PAYMENT_MODES, LedgerEntry
from supplier_service.notifications.models import NotificationKind, SupplierNotification
from supplier_service.retailers.models import Retailer

# The newest this many are listed; unreadCount counts them all.
MAX_ITEMS = 50
# Every audience a row can have: a role sees the rows of those it is allowed.
AUDIENCES = (
    Permission.ORDERS_VIEW, Permission.INVOICES_VIEW, Permission.PACKING_MANAGE, Permission.STOCK_VIEW,
    Permission.SALESMAN_PAYMENTS,
)

NOT_UPDATED = "Send the time of the newest notification read."
NOT_CLEARED = "Send the time of the newest notification cleared."

_PACKING_TEXTS = {
    NotificationKind.PACKING_STARTED: (
        "Packing started: {invoice}", "{packer} started packing the invoice for {retailer}.",
    ),
    NotificationKind.PACKING_STOPPED: (
        "Packing stopped: {invoice}",
        "{packer} stopped packing the invoice for {retailer}. It is waiting to be packed again.",
    ),
    NotificationKind.PACKING_FINISHED: (
        "Packing finished: {invoice}", "{packer} finished packing the invoice for {retailer}.",
    ),
}


# -- reading ---------------------------------------------------------------------------------------


def audiences(role: str) -> list[str]:
    """The audiences whose rows this role sees (none for a Packer or a Salesman)."""
    return [permission for permission in AUDIENCES if allows(role, permission)]


def read_marker(user: SupplierUser) -> datetime:
    """Rows after this are unread: the user's marker, or, before they ever read any, when they were added."""
    return user.notifications_read_at or user.created_at


def feed(user: SupplierUser) -> dict:
    """GET api/notifications: {items, unreadCount}. items: the newest MAX_ITEMS rows the user sees and hasn't cleared,
    newest first; unreadCount: every row they see newer than their read marker (which clearing moves past what it
    cleared). One statement for the list and count after the expiry check, none for a role without an audience."""
    seen = audiences(user.role)
    if not seen:
        return {"items": [], "unreadCount": 0}
    visible = (
        SupplierNotification.supplier_id == user.supplier_id,
        SupplierNotification.audience.in_(seen),
        or_(SupplierNotification.actor_user_id.is_(None), SupplierNotification.actor_user_id != user.id),
    )
    if user.notifications_cleared_at is not None:
        visible += (SupplierNotification.created_at > user.notifications_cleared_at,)
    # Count all unread rows independently of the page limit, in the same snapshot as the list.
    unread = (
        select(func.count()).select_from(SupplierNotification)
        .where(*visible, SupplierNotification.created_at > read_marker(user))
        .correlate(None).scalar_subquery()
    )
    rows = db.session.execute(
        # The product's code as it is now (a low-stock row's), for the app to find the product in Inventory; the
        # account a payment is in now (a payment_recorded row's), for the app to open its ledger.
        select(SupplierNotification, Product.product_code, LedgerEntry.account_id, unread)
        .outerjoin(Product, Product.id == SupplierNotification.product_id)
        .outerjoin(LedgerEntry, LedgerEntry.id == SupplierNotification.ledger_entry_id)
        .where(*visible)
        .order_by(SupplierNotification.created_at.desc(), SupplierNotification.id.desc())
        .limit(MAX_ITEMS)
    ).all()
    return {
        "items": [notification_json(row, code, account_id) for row, code, account_id, _ in rows],
        "unreadCount": rows[0][3] if rows else 0,
    }


def notification_json(row: SupplierNotification, product_code: str | None = None,
                      ledger_account_id: int | None = None) -> dict:
    return {
        "id": str(row.id),
        "kind": row.kind,
        "title": row.title,
        "message": row.message,
        "createdAt": iso_timestamp(row.created_at),
        # What it is about, for the app to open; null when it isn't about one.
        "orderId": row.order_id,
        "invoiceId": row.invoice_id,
        "productId": row.product_id,
        # The product's current code (it can be changed since), which Inventory searches for; null without a product.
        "productCode": product_code,
        # The ledger account the payment is in now (linking moves it), whose ledger the app opens; null without one.
        "ledgerAccountId": ledger_account_id,
    }


def mark_read(user: SupplierUser, up_to: datetime) -> None:
    """POST api/notifications/read: the user's marker becomes up_to (naive UTC: a createdAt the list gave) when that is
    later than it is now, so a stale request from another window can't take it back. Never later than now, so a clock
    that is ahead can't mark unwritten rows read. One UPDATE, which checks the marker itself; commits."""
    up_to = min(up_to, naive_utcnow())
    db.session.execute(
        update(SupplierUser)
        .where(
            SupplierUser.id == user.id,
            func.coalesce(SupplierUser.notifications_read_at, SupplierUser.created_at) < up_to,
        )
        .values(notifications_read_at=up_to),
        execution_options={"synchronize_session": False},
    )
    db.session.commit()


def clear(user: SupplierUser, up_to: datetime) -> None:
    """POST api/notifications/clear (Clear All): the user's cleared marker becomes up_to (naive UTC: a createdAt the list
    gave) when that is later than it is now, never back and never later than now, as mark_read; and the read marker
    moves up to it too, as what is cleared is read. Only this user's list changes. Two UPDATEs, each checking its own
    marker; commits."""
    up_to = min(up_to, naive_utcnow())
    db.session.execute(
        update(SupplierUser)
        .where(
            SupplierUser.id == user.id,
            or_(SupplierUser.notifications_cleared_at.is_(None), SupplierUser.notifications_cleared_at < up_to),
        )
        .values(notifications_cleared_at=up_to),
        execution_options={"synchronize_session": False},
    )
    mark_read(user, up_to)  # commits both


# -- writing ---------------------------------------------------------------------------------------


def packing_by_packer(kind: str, invoice, user: SupplierUser) -> None:
    """A Packer started (Start Packing, Pack Next), stopped or finished packing the invoice: tells the Owner and
    Managers. Nothing when the user isn't a Packer: the Owner and Managers, who pack too, are the ones told."""
    if user.role != Role.PACKER:
        return
    title, message = _PACKING_TEXTS[kind]
    words = {"invoice": invoice.invoice_number, "packer": user.display_name, "retailer": _retailer_name(invoice)}
    _add(
        invoice.supplier_id, kind, Permission.PACKING_MANAGE, title.format(**words), message.format(**words),
        actor=user, invoice_id=invoice.id,
    )


def low_stock(product, available: int) -> None:
    """The product's available quantity has just fallen to its reorder level or below (inventory/service.py decides
    when). The user whose request moved the stock is the actor, so they aren't told what they did."""
    _add(
        product.supplier_id, NotificationKind.LOW_STOCK, Permission.STOCK_VIEW,
        f"Low stock: {product.product_name}",
        f"{product.product_code}: {available} available, at or below its reorder level of {product.reorder_level}.",
        actor=_signed_in_user(), product_id=product.id,
    )


def payment_by_salesman(entry: LedgerEntry, retailer: str, user: SupplierUser) -> None:
    """A Salesman recorded a payment from the retailer (its name as the ledger shows it): tells the Owner and Managers.
    Nothing when the user isn't a Salesman: the Owner and Managers want to know what is collected on the rounds. The
    entry is added to the session, not yet committed: it is flushed here for its id."""
    if user.role != Role.SALESMAN:
        return
    db.session.flush()
    mode = PAYMENT_MODES.get(entry.payment_mode, entry.payment_mode)
    code = user.supplier.trading_currency or "INR"
    amount = rupees(entry.amount) if code == "INR" else f"{code} {entry.amount:,.2f}"
    _add(
        user.supplier_id, NotificationKind.PAYMENT_RECORDED, Permission.SALESMAN_PAYMENTS,
        f"Payment recorded: {retailer}",
        f"{user.display_name} recorded a payment of {amount} ({mode}) from {retailer}.",
        actor=user, ledger_entry_id=entry.id,
    )


def _add(supplier_id: int, kind: str, audience: str, title: str, message: str, *, actor: SupplierUser | None,
         order_id: int | None = None, invoice_id: int | None = None, product_id: int | None = None,
         ledger_entry_id: int | None = None) -> None:
    db.session.add(SupplierNotification(
        supplier_id=supplier_id, kind=kind, audience=audience, title=title, message=message, order_id=order_id,
        invoice_id=invoice_id, product_id=product_id, ledger_entry_id=ledger_entry_id,
        actor_user_id=actor.id if actor is not None else None,
    ))


def _signed_in_user() -> SupplierUser | None:
    """The user whose request this is (common/security.py:require_supplier); None outside a request, such as the demo
    seed."""
    return g.get("user") if has_app_context() else None


def _retailer_name(invoice) -> str:
    """Who the invoice is for, as the invoice list names them: the online retailer's business name, else the offline
    retailer's ledger account name."""
    if invoice.retailer_id is not None:
        retailer = db.session.get(Retailer, invoice.retailer_id)
        if retailer is not None:
            return retailer.business_name
    account = invoice.ledger_account
    return (account.name if account is not None else None) or "the retailer"
