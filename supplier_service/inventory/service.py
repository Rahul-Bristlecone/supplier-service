"""Stock movements. Every change to on-hand stock goes through record_movement(), so the
transaction log always sums to on_hand_quantity (history derives running balances from it).

Both record_movement() and reserve() tell the business when they take a product's available quantity from above its
reorder level to at or below it (_check_low_stock; notifications/service.py:low_stock).
"""

from collections.abc import Iterable

from sqlalchemy import func, select

from supplier_service.common.base_model import utcnow

from supplier_service.catalogue.models import Product
from supplier_service.extensions.database import db
from supplier_service.inventory.models import CartHold, Inventory, InventoryLot, InventoryTransaction, TransactionType
from supplier_service.notifications.service import low_stock


DEFAULT_REORDER_LEVEL = 10
# The most one stock adjustment or a new product's opening stock can move: the apps' limit. Stock columns are 32-bit
# integers on PostgreSQL, so an unbounded quantity could fail the write instead of being refused.
MAX_ADJUSTMENT = 100_000_000
# db.session.info's key for _available_at_start().
_START = "inventory_available_at_start"


def is_low_stock(available: int | None, reorder_level: int) -> bool:
    """Low stock: what is available (on hand less what pending orders reserve; none without an inventory row) is at
    or below the product's reorder level. The app shows such a product's code in red, to prompt restocking."""
    return (available or 0) <= reorder_level


def stock_json(available: int | None, reorder_level: int, held: int = 0) -> dict:
    """The low-stock fields of a line or item in the API."""
    return {"available": (available or 0) - held, "reorderLevel": reorder_level, "isLowStock": is_low_stock(available, reorder_level)}


def stock_by_product(product_ids: Iterable[int]) -> dict[int, tuple[int | None, int, int]]:
    """(available before cart holds, reorder level, cart holds) per product id, stock_json's arguments, in one query. Available is None for
    a product without an inventory row (stock_json treats it as 0)."""
    ids = set(product_ids)
    if not ids:
        return {}
    rows = db.session.execute(
        select(Product.id, Inventory.available_quantity, Product.reorder_level, held_quantity())
        .outerjoin(Inventory, Inventory.product_id == Product.id)
        .where(Product.id.in_(ids))
    )
    return {product_id: (available, reorder_level, held) for product_id, available, reorder_level, held in rows}


def new_inventory(product_id: int) -> Inventory:
    inventory = Inventory(product_id=product_id, on_hand_quantity=0, reserved_quantity=0)
    inventory.recalculate_available()
    return inventory


def _now():
    return func.statement_timestamp() if db.engine.dialect.name == "postgresql" else utcnow()


def held_quantity():
    """Correlated total for each stock read. No cleanup or notification process is required."""
    return (select(func.coalesce(func.sum(CartHold.quantity), 0))
            .where(CartHold.product_id == Inventory.product_id, CartHold.expires_at > _now())
            .correlate(Inventory).scalar_subquery())


def held_for(product_id):
    return db.session.scalar(select(held_quantity()).select_from(Inventory).where(Inventory.product_id == product_id)) or 0


def lock_inventory(product_ids: Iterable[int]) -> dict[int, Inventory]:
    """SELECT ... FOR UPDATE the inventory rows, in product order so concurrent writers can't deadlock."""
    ids = sorted(set(product_ids))
    if not ids:
        return {}
    rows = db.session.scalars(
        select(Inventory).where(Inventory.product_id.in_(ids)).order_by(Inventory.product_id).with_for_update()
        .execution_options(populate_existing=True)
    )
    locked = {row.product_id: row for row in rows}
    # A concurrent checkout may have committed during the lock wait. Use a fresh READ COMMITTED snapshot.
    held = dict(db.session.execute(
        select(CartHold.product_id, func.sum(CartHold.quantity))
        .where(CartHold.product_id.in_(ids), CartHold.expires_at > _now()).group_by(CartHold.product_id)
    ).all())
    start = _available_at_start()
    for row in locked.values():
        row.cart_reserved = held.get(row.product_id, 0)
        start.setdefault(row, row.available_quantity)
    return locked


def record_movement(
    inventory: Inventory,
    transaction_type: str,
    quantity: int,
    *,
    reference_type: str,
    reference_id: str | None = None,
    remarks: str | None = None,
) -> InventoryTransaction:
    signed = quantity if transaction_type == TransactionType.STOCK_ADDED else -quantity
    before = inventory.available_quantity
    inventory.on_hand_quantity += signed
    inventory.recalculate_available()
    _check_low_stock(inventory, before)
    transaction = InventoryTransaction(
        product_id=inventory.product_id,
        transaction_type=transaction_type,
        quantity=quantity,
        reference_type=reference_type,
        reference_id=reference_id,
        remarks=remarks,
    )
    db.session.add(transaction)
    return transaction


def receive_lot(
    inventory: Inventory,
    quantity: int,
    *,
    batch_number: str | None = None,
    expiry_type: str | None = None,
    expiry_date=None,
    mrp=None,
    cost_price=None,
    reference_type: str,
    reference_id: str | None = None,
    remarks: str | None = None,
) -> InventoryLot:
    """Adds one procurement lot and the matching aggregate stock movement."""
    record_movement(
        inventory,
        TransactionType.STOCK_ADDED,
        quantity,
        reference_type=reference_type,
        reference_id=reference_id,
        remarks=remarks,
    )
    now = utcnow()
    lot = InventoryLot(
        product_id=inventory.product_id,
        supplier_id=db.session.get(Product, inventory.product_id).supplier_id,
        batch_number=batch_number,
        expiry_type=expiry_type,
        expiry_date=expiry_date,
        mrp=mrp,
        cost_price=cost_price,
        reference_type=reference_type,
        reference_id=reference_id,
        received_quantity=quantity,
        remaining_quantity=quantity,
        received_at=now,
    )
    db.session.add(lot)
    return lot


def allocate_lots(inventory: Inventory, quantity: int) -> list[tuple[InventoryLot, int]]:
    """FEFO: earliest expiry first; FIFO: oldest receipt next. Returns consumed lot quantities."""
    if quantity <= 0:
        return []
    lots = list(db.session.scalars(
        select(InventoryLot)
        .where(InventoryLot.product_id == inventory.product_id, InventoryLot.remaining_quantity > 0)
        .order_by(
            InventoryLot.expiry_date.is_(None),
            InventoryLot.expiry_date.asc(),
            InventoryLot.received_at.asc(),
            InventoryLot.id.asc(),
        )
        .with_for_update()
    ))
    if not lots and inventory.on_hand_quantity > 0:
        product = db.session.get(Product, inventory.product_id)
        legacy = InventoryLot(
            product_id=inventory.product_id,
            supplier_id=product.supplier_id,
            batch_number=product.batch_number,
            expiry_type=product.expiry_type,
            expiry_date=product.expiry_date,
            reference_type="legacy",
            received_quantity=inventory.on_hand_quantity,
            remaining_quantity=inventory.on_hand_quantity,
            received_at=utcnow(),
        )
        db.session.add(legacy)
        db.session.flush()
        lots = [legacy]
    remaining = quantity
    allocations = []
    for lot in lots:
        if remaining == 0:
            break
        consumed = min(lot.remaining_quantity, remaining)
        lot.remaining_quantity -= consumed
        remaining -= consumed
        allocations.append((lot, consumed))
    if remaining:
        raise ValueError("Lot stock is lower than aggregate inventory.")
    return allocations


def reserve(inventory: Inventory, quantity: int) -> None:
    before = inventory.available_quantity
    inventory.reserved_quantity += quantity
    inventory.recalculate_available()
    _check_low_stock(inventory, before)


def release(inventory: Inventory, quantity: int) -> None:
    inventory.reserved_quantity = max(0, inventory.reserved_quantity - quantity)
    inventory.recalculate_available()


def _available_at_start() -> dict[Inventory, int]:
    """What each inventory row had available when the current transaction locked it (lock_inventory: every change to
    an existing row locks it first). Kept in the session's info with the transaction it belongs to, so the next
    transaction starts afresh."""
    session = db.session()
    transaction = session.get_transaction()
    held = session.info.get(_START)
    if held is None or held[0] is not transaction:
        held = session.info[_START] = (transaction, {})
    return held[1]


def _check_low_stock(inventory: Inventory, before: int) -> None:
    """After a change that took the row's available quantity from `before` to what it is now: tells the business when
    the product has gone from above its reorder level to at or below it (is_low_stock), once per crossing.

    Judged from what was available when the transaction locked the row, not just before this change: sending an
    invoice releases the order's reservation and then removes what is shipped, and a product that was low before
    that is still low after it, with nothing new to tell. A product already low that falls further gets nothing; one
    stocked above its level again and taken down again is told again. Changing the reorder level tells nothing.

    The product comes from the row's relationship, which the session already holds (every caller has loaded the
    products it moves), so this adds no query per line.
    """
    after = inventory.available_quantity
    if after >= before:
        return  # nothing fell
    start = _available_at_start()
    began = start.get(inventory, before)
    product = inventory.product
    if product is None or is_low_stock(began, product.reorder_level) or not is_low_stock(after, product.reorder_level):
        return
    low_stock(product, after)
    start[inventory] = after  # told: it is low from here on, for the rest of the transaction
