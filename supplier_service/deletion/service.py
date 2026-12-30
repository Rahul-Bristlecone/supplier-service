"""Delete My Data (the GodaamPe Privacy Policy's §6.2): the Owner closes the business from the Profile page,
confirming with their password. It is permanent and happens at once. Only the Owner: any other role is refused with
403 forbidden (OWNER_ONLY) before the password is looked at, and nothing changes; staff ask the owner.

Closing the business, for good (suppliers.deleted_at):
1. Every user goes, the owner included, so no one can sign in again; any request with an old token is 401. Each user's
   row stays, because past records point at it (who packed an invoice), but nothing of the person is left on it: the
   name reads "Former user" wherever the app shows it (packed by); the email is a placeholder that can never be real
   (deleted-user-<id>@deleted.invalid; auth/schemas.py refuses .invalid addresses, so no one holds one first), so the
   address can be used again and a sign-in with it is answered as for any unknown email; the password matches
   nothing; the user is deactivated and deleted (deleted_at); when they last signed in and read their notifications is
   cleared; their sessions and emailed codes are deleted; an invoice they had started packing is released. The business email becomes deleted-<id>@deleted.invalid, so it can register
   again.
2. Personal data erased: the contact person, phone, email, logo and privacy policy consent (marketing opt-in off),
   connection codes, emailed codes, sessions; offline retailers' contact person, phone and notes on their ledger
   accounts; who collected each payment; the Notes page's notes on retailers (deleted); the notifications
   (notifications/service.py; deleted), whose messages name the people who packed or recorded payments, and the
   retailers.
3. Business data that no one else needs and no law requires, erased: prices, price groups and the retailers'
   assignments to them, circles and their locations, the supplier's own settings for each retailer (GST, area),
   categories, product images (the database's names and the files), what's in each combo (inventory/combos.py; the
   combos and their parts stay products like any other). Products: their description, barcode, image and
   category go and they are deactivated; those nothing refers to (no order, order line, invoice line, stock movement or
   stock on hand) are deleted with their stock row.
4. Kept, unreadable through this API from now on: orders, invoices and their lines, stock and stock movements, ledger
   accounts and entries. They are tax and accounting records (India's GST law requires invoices, stock and account
   records to be kept for years) and records retailers rely on. The supplier row keeps what they name it by as the
   seller: supplier code, company name, GST number and business address. Offline retailers' accounts keep the name and
   address their invoices are billed to.
5. What retailers see (the views in retailers/shared_views.py): their past orders and invoices, still naming the
   seller, since the directory view keeps a closed supplier's name, code, address and GSTIN; but it is inactive there,
   without email or phone, its products are gone from the catalogue view, no code connects to it, and its connections
   are set to Blocked, so no retailer can order from it.
6. Pending orders, not yet invoiced, are rejected as the Reject button would (orders/service.py:reject_order): status
   Supplier Reject, the status the app already shows for an order the supplier won't fill (Cancelled is the retailer's
   own action), with a reason the retailer sees, dated (rejected_at) so the retailer is notified of it. Their drafts
   (Edit Order) are deleted and the stock they reserved is released.

Everything happens in one transaction, in a fixed number of bulk statements (UPDATE or DELETE ... WHERE), whatever the
amount of data; image files are deleted once it has committed. A refusal (not the Owner, no password, wrong password)
changes nothing.
"""

from sqlalchemy import String, and_, cast, delete, exists, literal, or_, select, update

from supplier_service.auth.models import Supplier, SupplierEmailCode, SupplierSession, SupplierUser
from supplier_service.auth.roles import Role
from supplier_service.catalogue.images import delete_product_image
from supplier_service.catalogue.models import Category, Product, ProductContent
from supplier_service.circles.models import Circle, CircleLocation
from supplier_service.common.base_model import naive_utcnow
from supplier_service.common.errors import ApiError
from supplier_service.common.security import SESSION_EXPIRED
from supplier_service.extensions.database import db
from supplier_service.inventory.models import CartHold, Inventory, InventoryTransaction
from supplier_service.invoices.models import Invoice, InvoiceLine, InvoiceStatus
from supplier_service.ledger.models import LedgerAccount, LedgerEntry
from supplier_service.notes.models import RetailerNote
from supplier_service.notifications.models import SupplierNotification
from supplier_service.orders.models import Order, OrderItem, OrderStatus
from supplier_service.pricing.models import PriceGroup, ProductPrice
from supplier_service.retailers.models import (
    RetailerPriceGroup, RetailerSettings, RetailerStatus, SupplierConnection, SupplierConnectionCode,
)

OWNER_ONLY = "Only the owner can delete the business's data."
PASSWORD_REQUIRED = "Enter your password to delete your data."
WRONG_PASSWORD = "The password is incorrect."
FORMER_USER = "Former user"
# The reason a retailer sees on its pending orders when the supplier closes.
CLOSED_REJECTION = "The supplier has closed its account."
# Not a werkzeug hash ("method$salt$hash"), so check_password_hash() is False whatever the password.
UNUSABLE_PASSWORD = "!"
PLACEHOLDER_DOMAIN = "deleted.invalid"


def user_placeholder_email(user_id: int) -> str:
    return f"deleted-user-{user_id}@{PLACEHOLDER_DOMAIN}"


def supplier_placeholder_email(supplier_id: int) -> str:
    return f"deleted-{supplier_id}@{PLACEHOLDER_DOMAIN}"


def require_owner(user: SupplierUser) -> None:
    """403 forbidden (OWNER_ONLY) for any role but the Owner: the route asks before reading the body."""
    if user.role != Role.OWNER:
        raise ApiError(403, OWNER_ONLY, code="forbidden")


def delete_my_data(supplier_id: int, user_id: int, password: str) -> None:
    """Closes the business once `password` is the Owner's. Commits. 403 OWNER_ONLY (the user, read again, isn't the
    Owner) and 400 WRONG_PASSWORD change nothing."""
    supplier, user = _lock(supplier_id, user_id)
    require_owner(user)
    if not user.check_password(password):
        raise ApiError(400, WRONG_PASSWORD)
    images = _close_business(supplier.id, naive_utcnow())
    db.session.commit()
    for name in images:  # files aren't transactional: only once the rows are gone
        delete_product_image(name)


def _lock(supplier_id: int, user_id: int) -> tuple[Supplier, SupplierUser]:
    """The supplier and the user, locked and read again. Two deletions at once (a double click) take turns, and the
    second finds the first's work: 401, as its next request would."""
    supplier = db.session.scalar(
        select(Supplier).where(Supplier.id == supplier_id).with_for_update().execution_options(populate_existing=True)
    )
    user = db.session.scalar(
        select(SupplierUser).where(SupplierUser.id == user_id).with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        supplier is None or user is None or not supplier.is_active or supplier.deleted_at is not None
        or not user.is_active or user.deleted_at is not None
    ):
        raise ApiError(401, SESSION_EXPIRED)
    return supplier, user


def _run(statement) -> None:
    """One bulk statement, and only that: the session's objects aren't updated to match (nothing reads them before
    the commit expires them), so it costs the same on every database whatever it touches."""
    db.session.execute(statement, execution_options={"synchronize_session": False})


def _close_business(supplier_id: int, now) -> list[str]:
    """Returns the product images to delete once committed."""
    products = select(Product.id).where(Product.supplier_id == supplier_id)
    accounts = select(LedgerAccount.id).where(LedgerAccount.supplier_id == supplier_id)
    images = list(db.session.scalars(
        select(Product.image_filename).where(Product.supplier_id == supplier_id, Product.image_filename.is_not(None))
    ))

    # 2. The notifications: their messages name people (who packed, who recorded a payment) and retailers. First, as
    # they refer to products and ledger entries.
    _run(delete(SupplierNotification).where(SupplierNotification.supplier_id == supplier_id))

    _run(delete(CartHold).where(CartHold.supplier_id == supplier_id))

    # 6. Pending orders: rejected with their drafts; nothing stays reserved once none is pending.
    drafts = select(Invoice.id).where(Invoice.supplier_id == supplier_id, Invoice.status == InvoiceStatus.DRAFT)
    _run(delete(InvoiceLine).where(InvoiceLine.invoice_id.in_(drafts)))
    _run(delete(Invoice).where(Invoice.supplier_id == supplier_id, Invoice.status == InvoiceStatus.DRAFT))
    _run(
        update(Order)
        .where(Order.supplier_id == supplier_id, Order.status == OrderStatus.PENDING)
        .values(status=OrderStatus.SUPPLIER_REJECT, rejection_reason=CLOSED_REJECTION, rejected_at=now, invoiced_qty=0)
    )
    _run(
        update(Inventory)
        .where(Inventory.product_id.in_(products), Inventory.reserved_quantity != 0)
        .values(reserved_quantity=0, available_quantity=Inventory.on_hand_quantity, last_updated=now)
    )

    # 3. Prices, price groups, circles, the supplier's settings for its retailers.
    groups = select(PriceGroup.id).where(PriceGroup.supplier_id == supplier_id)
    _run(delete(ProductPrice).where(
        or_(ProductPrice.price_group_id.in_(groups), ProductPrice.product_id.in_(products))
    ))
    _run(delete(RetailerPriceGroup).where(RetailerPriceGroup.supplier_id == supplier_id))
    _run(delete(PriceGroup).where(PriceGroup.supplier_id == supplier_id))
    _run(delete(RetailerSettings).where(RetailerSettings.supplier_id == supplier_id))
    # 2. and 4. Ledger accounts stay, with an offline retailer's name and address (what its invoices bill).
    _run(
        update(LedgerAccount)
        .where(LedgerAccount.supplier_id == supplier_id)
        .values(circle_id=None, location_id=None, contact_person=None, phone=None, notes=None)
    )
    _run(
        update(LedgerEntry)
        .where(LedgerEntry.account_id.in_(accounts), LedgerEntry.collected_by.is_not(None))
        .values(collected_by=None)
    )
    # 2. The Notes page's notes on retailers: free text, which may say anything about anyone.
    _run(delete(RetailerNote).where(RetailerNote.account_id.in_(accounts)))
    # The circles go once the users are erased (below), which clears a Salesman's circle.

    # 3. and 4. Products: what the records need stays, deactivated; the rest goes. What's in each combo is catalogue
    # (how the business packs), not a record: it goes first, as it refers to the products.
    _run(delete(ProductContent).where(ProductContent.combo_product_id.in_(products)))
    _run(
        update(Product)
        .where(Product.supplier_id == supplier_id)
        .values(description=None, barcode=None, image_filename=None, category_id=None, is_active=False)
    )
    unreferenced = and_(
        Product.supplier_id == supplier_id,
        ~exists().where(OrderItem.product_id == Product.id),
        ~exists().where(Order.product_id == Product.id),
        ~exists().where(InvoiceLine.product_id == Product.id),
        ~exists().where(InventoryTransaction.product_id == Product.id),
        ~exists().where(Inventory.product_id == Product.id, Inventory.on_hand_quantity != 0),
    )
    _run(delete(Inventory).where(Inventory.product_id.in_(select(Product.id).where(unreferenced))))
    _run(delete(Product).where(unreferenced))
    _run(
        update(Category)
        .where(Category.supplier_id == supplier_id, Category.parent_category_id.is_not(None))
        .values(parent_category_id=None)
    )
    _run(delete(Category).where(Category.supplier_id == supplier_id))

    # 5. Retailers can't connect (no code works, and the views leave the supplier out) or order.
    _run(delete(SupplierConnectionCode).where(SupplierConnectionCode.supplier_id == supplier_id))
    _run(
        update(SupplierConnection)
        .where(SupplierConnection.supplier_id == supplier_id)
        .values(status=RetailerStatus.BLOCKED)
    )

    # 1. and 2. Every user, then the business.
    _release_packing(and_(Invoice.supplier_id == supplier_id, Invoice.packing_by_user_id.is_not(None)))
    _erase_users(SupplierUser.supplier_id == supplier_id, now)
    # 3. Circles and their locations: no retailer or user has one now.
    _run(delete(CircleLocation).where(CircleLocation.supplier_id == supplier_id))
    _run(delete(Circle).where(Circle.supplier_id == supplier_id))
    _run(
        update(Supplier)
        .where(Supplier.id == supplier_id)
        .values(
            contact_person="", phone="", email=supplier_placeholder_email(supplier_id), logo=None,
            upi_id=None, upi_merchant_name=None,
            logo_content_type=None, privacy_policy_version=None, privacy_policy_accepted_at=None,
            marketing_opt_in=False, is_active=False, deleted_at=now,
        )
    )
    return images


def _release_packing(condition) -> None:
    """Invoices someone had started packing and not finished go back to waiting, and their orders from Packing In
    Progress to Invoice Sent, as Stop Packing does (invoices/packing.py:follow_packing); who packed one stays."""
    released = and_(condition, Invoice.packed_at.is_(None))
    _run(
        update(Order)
        .where(Order.id.in_(select(Invoice.order_id).where(released)), Order.status == OrderStatus.PACKING)
        .values(status=OrderStatus.INVOICE_SENT)
    )
    _run(update(Invoice).where(released).values(packing_by_user_id=None, packing_started_at=None))


def _erase_users(condition, now) -> None:
    """The users matching `condition`: sessions and emailed codes deleted, the rows anonymised and deactivated."""
    users = select(SupplierUser.id).where(condition)
    _run(delete(SupplierSession).where(SupplierSession.user_id.in_(users)))
    _run(delete(SupplierEmailCode).where(SupplierEmailCode.user_id.in_(users)))
    # user_placeholder_email(id), for every row at once
    placeholder = (
        literal("deleted-user-", String) + cast(SupplierUser.id, String) + literal(f"@{PLACEHOLDER_DOMAIN}", String)
    )
    _run(
        update(SupplierUser)
        .where(condition)
        .values(
            display_name=FORMER_USER, email=placeholder, password_hash=UNUSABLE_PASSWORD, is_active=False,
            last_sign_in_at=None, notifications_read_at=None, notifications_cleared_at=None, deleted_at=now, circle_id=None,
        )
    )
