"""Packing a sent invoice's goods: who is packing it, and who packed it.

Someone who packs (a Packer, the Owner or a Manager: Permission.INVOICES_PACK) starts packing an invoice, which
reserves it: no one else can start or finish it while the reservation lasts. Only the person who started can finish it
(Finish Packing) or stop, which releases it. The Owner and Managers (Permission.PACKING_MANAGE) can release anyone's
reservation, or take it over. A reservation lapses HOLD after it was made: anyone may then start packing the invoice,
and until someone does, the person who started can still finish it. Each person has at most one invoice in progress.

An invoice is packed once (can_be_packed): a Sent one (accepted by the retailer or not), an offline retailer's Issued
one, or an Accepted one while its order is Invoice Sent or Packing In Progress (TO_PACK). Not a cancelled or rejected
one. Packing is kept on the invoice (packing_by_user_id and packing_started_at: who started and when; packed_by_user_id
and packed_at: who finished and when). The retailer sees nothing of it.

Every order follows its invoice's packing (follow_packing): Invoice Sent (Invoiced in the app) until someone starts
packing, Packing In Progress until they finish (back to Invoice Sent if they stop or are released), and Fulfilled once
packed. The retailer accepting the invoice doesn't change the order (the retailer service only marks the invoice
Accepted). An offline invoice is reported Accepted once packed (invoices/schemas.py:api_status).

Create Invoice can send an offline invoice to one Packer (sent_to_packer_id), and Send to Packer (send_to) can send any
invoice that can be packed to a Packer, to another, or to any packer, until someone starts packing it. Until it is
packed, it is then open only to
that Packer, the Owner and Managers (open_to): other Packers don't see it on their dashboard, get it from Pack Next,
open it or start packing it. Should that Packer stop being an active Packer (deactivated, deleted, or given another
role), it is open to every packer again, so no invoice is left that no Packer can pack.

When a Packer starts packing (Start Packing or Pack Next), stops their own packing or finishes, the Owner and Managers
are told (notifications/service.py:packing_by_packer), in the same transaction. Not when the Owner or a Manager does.
"""

from datetime import datetime, timedelta

from sqlalchemy import and_, not_, or_, select, true
from sqlalchemy.orm import aliased

from supplier_service.auth.models import SupplierUser
from supplier_service.auth.roles import Permission, Role, allows, check
from supplier_service.common.base_model import naive_utcnow
from supplier_service.common.errors import ApiError, not_found
from supplier_service.extensions.database import db
from supplier_service.invoices.models import Invoice, InvoiceStatus
from supplier_service.notifications.models import NotificationKind
from supplier_service.notifications.service import packing_by_packer
from supplier_service.orders.models import Order, OrderStatus
from supplier_service.retailers.models import InvoiceAcceptance

HOLD = timedelta(hours=2)

# The statuses of an invoice whose goods go out: sent to a retailer, or an offline retailer's.
PACKABLE = (InvoiceStatus.SENT, InvoiceStatus.ISSUED)
# The order statuses in which an Accepted invoice is still to be packed. Before packing fulfilled orders, the retailer
# accepting the invoice did, so an invoice accepted then has its order Fulfilled, and isn't waiting to be packed.
TO_PACK = (OrderStatus.INVOICE_SENT, OrderStatus.PACKING)

NOT_PACKABLE = "Only an Invoiced invoice, or an Accepted one whose order isn't fulfilled yet, can be {}."


class PackingStatus:
    """packingStatus in the API: where a packable invoice is. None for one that can't be packed (can_be_packed)."""

    WAITING = "Waiting"  # no one is packing it (or their reservation has lapsed)
    IN_PROGRESS = "InProgress"
    PACKED = "Packed"


def is_accepted(invoice: Invoice) -> bool:
    """The retailer has accepted it (the retailer service records that); it is then reported as Accepted. It can
    still be packed."""
    return db.session.scalar(select(InvoiceAcceptance.id).filter_by(invoice_id=invoice.id)) is not None


def is_held(invoice: Invoice, at: datetime | None = None) -> bool:
    """Someone is packing it and their reservation hasn't lapsed."""
    at = at or naive_utcnow()
    return (
        invoice.packed_at is None and invoice.packing_by_user_id is not None
        and invoice.packing_started_at is not None and invoice.packing_started_at > at - HOLD
    )


def can_be_packed(status: str, order_status: str | None) -> bool:
    """An invoice with this status, for an order with this one, can be packed (if it hasn't been already)."""
    return status in PACKABLE or (status == InvoiceStatus.ACCEPTED and order_status in TO_PACK)


def packing_status(invoice: Invoice, order_status: str | None, at: datetime | None = None) -> str | None:
    """order_status: the status of the invoice's order (stored, as Order.status)."""
    if invoice.packed_at is not None:
        return PackingStatus.PACKED
    if not can_be_packed(invoice.status, order_status):
        return None
    return PackingStatus.IN_PROGRESS if is_held(invoice, at) else PackingStatus.WAITING


def waiting_to_be_packed():
    """SQL: an invoice that can be packed (can_be_packed) and that no one has finished packing (it may be in
    progress)."""
    order = aliased(Order)  # the list query joins Order too: don't correlate with it
    accepted_to_pack = and_(
        Invoice.status == InvoiceStatus.ACCEPTED,
        select(order.id).where(order.id == Invoice.order_id, order.status.in_(TO_PACK)).exists(),
    )
    return and_(Invoice.packed_at.is_(None), or_(Invoice.status.in_(PACKABLE), accepted_to_pack))


def is_active_packer(user: SupplierUser | None) -> bool:
    """Someone Create Invoice can send an invoice to: an active user with the Packer role."""
    return user is not None and user.is_active and user.deleted_at is None and user.role == Role.PACKER


def open_to(user: SupplierUser):
    """SQL: the invoices the user may pack (with waiting_to_be_packed: the ones they see waiting). The Owner and
    Managers: every one. A Packer: one sent to no one, to them, or to someone who is no longer an active Packer."""
    if allows(user.role, Permission.PACKING_MANAGE):
        return true()
    packer = aliased(SupplierUser)  # the list query joins SupplierUser too: don't correlate with it
    sent_to_an_active_packer = select(packer.id).where(
        packer.id == Invoice.sent_to_packer_id, packer.is_active.is_(True), packer.deleted_at.is_(None),
        packer.role == Role.PACKER,
    ).exists()
    return or_(Invoice.sent_to_packer_id == user.id, ~sent_to_an_active_packer)


def is_open_to(invoice: Invoice, user: SupplierUser) -> bool:
    """open_to, for one invoice."""
    if allows(user.role, Permission.PACKING_MANAGE) or invoice.sent_to_packer_id in (None, user.id):
        return True
    return not is_active_packer(invoice.sent_to_packer)


def held(at: datetime):
    """SQL: someone holds a reservation on it that hasn't lapsed at `at` (with waiting_to_be_packed: in progress)."""
    return and_(Invoice.packing_by_user_id.is_not(None), Invoice.packing_started_at > at - HOLD)


def _in_progress_by(user: SupplierUser, at: datetime, besides: Invoice | None = None) -> str | None:
    """The number of the invoice the user is packing now (a reservation that hasn't lapsed), if any."""
    stmt = select(Invoice.invoice_number).where(
        Invoice.supplier_id == user.supplier_id, Invoice.packing_by_user_id == user.id, Invoice.packed_at.is_(None),
        Invoice.packing_started_at > at - HOLD,
    )
    if besides is not None:
        stmt = stmt.where(Invoice.id != besides.id)
    return db.session.scalar(stmt.limit(1))


def _one_at_a_time(user: SupplierUser, invoice: Invoice | None, at: datetime) -> None:
    if (number := _in_progress_by(user, at, besides=invoice)) is not None:
        raise ApiError(409, f"You're already packing invoice {number}. Finish or stop packing it first.",
                       code="already_packing")


def _packable(invoice: Invoice) -> None:
    if invoice.packed_at is not None:
        raise _already_packed(invoice)
    if not can_be_packed(invoice.status, invoice.order.status):
        raise ApiError(400, NOT_PACKABLE.format("packed"))


def _already_packed(invoice: Invoice) -> ApiError:
    return ApiError(409, f"Invoice {invoice.invoice_number} has already been packed.", code="already_packed")


def _in_progress(invoice: Invoice) -> ApiError:
    # Not who: a Packer doesn't see who else is packing (the Owner and Managers see it on the invoice).
    return ApiError(409, f"Packing is already in progress for invoice {invoice.invoice_number}.", code="packing_in_progress")


def follow_packing(invoice: Invoice, from_statuses: set[str], to: str) -> None:
    """The invoice's order takes the packing's status, from any of from_statuses: one already Fulfilled (from before
    orders followed packing) is left as it is."""
    order = invoice.order
    if order is not None and order.status in from_statuses:
        order.status = to


def _reserve(invoice: Invoice, user: SupplierUser, at: datetime) -> None:
    invoice.packing_by_user_id = user.id
    invoice.packing_started_at = at
    follow_packing(invoice, {OrderStatus.INVOICE_SENT}, OrderStatus.PACKING)


def start(invoice: Invoice, user: SupplierUser) -> None:
    """Start Packing. Pass the invoice locked (with_for_update), so two people starting at once can't both get it. An
    invoice sent to another Packer is not found, as it isn't when they open it."""
    at = naive_utcnow()
    if not is_open_to(invoice, user):
        raise not_found()
    _packable(invoice)
    if invoice.packing_by_user_id == user.id:
        return  # theirs already
    if is_held(invoice, at):
        raise _in_progress(invoice)
    _one_at_a_time(user, invoice, at)
    _reserve(invoice, user, at)
    packing_by_packer(NotificationKind.PACKING_STARTED, invoice, user)


def stop(invoice: Invoice, user: SupplierUser) -> None:
    """Stop Packing (the person packing it), or release it (the Owner or a Manager): anyone can then start packing it."""
    if invoice.packed_at is not None:
        raise _already_packed(invoice)
    if invoice.packing_by_user_id is None:
        raise ApiError(409, f"No one is packing invoice {invoice.invoice_number}.", code="not_packing")
    own = invoice.packing_by_user_id == user.id
    if not own:
        check(Permission.PACKING_MANAGE)
    invoice.packing_by_user_id = None
    invoice.packing_started_at = None
    follow_packing(invoice, {OrderStatus.PACKING}, OrderStatus.INVOICE_SENT)
    if own:  # releasing someone else's is the Owner's or a Manager's doing
        packing_by_packer(NotificationKind.PACKING_STOPPED, invoice, user)


def take_over(invoice: Invoice, user: SupplierUser) -> None:
    """The Owner or a Manager takes someone's packing over: it is theirs to finish, from now."""
    at = naive_utcnow()
    _packable(invoice)
    if invoice.packing_by_user_id is None:
        raise ApiError(409, f"No one is packing invoice {invoice.invoice_number}. Start packing it instead.",
                       code="not_packing")
    if invoice.packing_by_user_id == user.id:
        return
    _one_at_a_time(user, invoice, at)
    _reserve(invoice, user, at)


def finish(invoice: Invoice, user: SupplierUser) -> None:
    """Finish Packing: only by the person who started (their reservation may have lapsed, if no one has taken it)."""
    if invoice.packed_at is not None:
        raise _already_packed(invoice)
    if invoice.packing_by_user_id != user.id:
        if is_held(invoice):
            raise _in_progress(invoice)
        raise ApiError(409, f"Start packing invoice {invoice.invoice_number} before finishing it.", code="not_started")
    _packable(invoice)
    invoice.packed_by_user_id = user.id
    invoice.packed_at = naive_utcnow()
    follow_packing(invoice, {OrderStatus.INVOICE_SENT, OrderStatus.PACKING, OrderStatus.IN_TRANSIT}, OrderStatus.FULFILLED)
    packing_by_packer(NotificationKind.PACKING_FINISHED, invoice, user)


ONLY_PACKABLE = NOT_PACKABLE.format("sent to a packer")


def send_to(invoice: Invoice, packer: SupplierUser | None) -> None:
    """Send to Packer: an invoice that can be packed (can_be_packed) and that no one is packing goes to `packer` (one
    of the business's active Packers, checked by the caller), or with None to any packer. It is then open as open_to
    says. Not a cancelled invoice, one being packed (release it first) or a packed one. A reservation that has lapsed
    is dropped, as Release would drop it: the invoice starts again with whoever it now goes to."""
    if invoice.packed_at is not None:
        raise _already_packed(invoice)
    if not can_be_packed(invoice.status, invoice.order.status):
        raise ApiError(400, ONLY_PACKABLE)
    if is_held(invoice):
        raise _in_progress(invoice)
    if invoice.packing_by_user_id is not None:
        invoice.packing_by_user_id = None
        invoice.packing_started_at = None
        follow_packing(invoice, {OrderStatus.PACKING}, OrderStatus.INVOICE_SENT)
    invoice.sent_to_packer = packer


def next_for(user: SupplierUser) -> Invoice:
    """Pack Next: reserves the oldest invoice waiting that no one is packing, of those open to the user (open_to). SKIP
    LOCKED (PostgreSQL) lets two people asking at once get different invoices."""
    at = naive_utcnow()
    _one_at_a_time(user, None, at)
    invoice = db.session.scalar(
        select(Invoice)
        .where(Invoice.supplier_id == user.supplier_id, waiting_to_be_packed(), not_(held(at)), open_to(user))
        .order_by(Invoice.invoice_date.asc(), Invoice.id.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if invoice is None:
        raise ApiError(404, "No invoices are waiting to be packed.", code="nothing_to_pack")
    _reserve(invoice, user, at)
    packing_by_packer(NotificationKind.PACKING_STARTED, invoice, user)
    return invoice
