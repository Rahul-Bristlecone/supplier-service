"""Combos: products a supplier packs from other products ahead of orders (A+B, A+B+C) and keeps as stock of their own.

A combo is a product with contents (catalogue.models.ProductContent: so many of each part in one combo). Inventory's
Pack Combo packs some: it takes that many times each part's quantity out of the parts' stock and adds them to the
combo's; Unpack puts them back. A new combo's Initial Stock is packed the same way (catalogue/routes.py:create_product).
Adjust Stock is refused for a combo (inventory/routes.py:adjust_stock): its stock changes only by packing, unpacking,
orders and invoices, so it always stands for parts taken out of stock. Each is a movement in the stock history of the combo and of every part
(ReferenceType.COMBO_PACK / COMBO_UNPACK, reference_id the combo's code). Retailers order, and are invoiced, a combo
as any other product, from its own stock.

One level only: a part isn't a combo, and a product in a combo can't be given contents. What's in a combo can't change
while some are packed (on hand), or unpacking them would put back what they don't hold; a product that already has
stock can be given its first contents (boxes packed before the app knew what's in them).

Pack, Unpack and a change of what's in a combo take turns on the combo's product row (lock_combo), each before it reads
the contents, so none works from contents another is changing. The row is locked before any stock row
(lock_inventory); the order, invoice and Adjust Stock paths lock stock rows but never a product row, so they can't
deadlock with it.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import Select, delete, exists, select

from supplier_service.catalogue.models import Product, ProductContent
from supplier_service.common.errors import ApiError
from supplier_service.extensions.database import db
from supplier_service.inventory.models import Inventory, ReferenceType, TransactionType
from supplier_service.inventory.service import allocate_lots, held_quantity, lock_inventory, new_inventory, receive_lot, record_movement

MAX_PARTS = 20
MAX_PART_QUANTITY = 1_000
MAX_PACK_QUANTITY = 1_000_000


@dataclass(frozen=True)
class Part:
    product: Product
    quantity: int  # in one combo
    available: int  # the part's available stock (0 without a stock record)


def parts_of(combo_ids: Iterable[int]) -> dict[int, list[Part]]:
    """What's in each of these products, in the order it was given, by combo id (an ordinary product isn't there): one
    query, for a whole page."""
    ids = set(combo_ids)
    if not ids:
        return {}
    rows = db.session.execute(
        select(ProductContent.combo_product_id, ProductContent.quantity, Product, Inventory.available_quantity - held_quantity())
        .join(Product, Product.id == ProductContent.part_product_id)
        .outerjoin(Inventory, Inventory.product_id == Product.id)
        .where(ProductContent.combo_product_id.in_(ids))
        .order_by(ProductContent.combo_product_id, ProductContent.id)
    )
    found: dict[int, list[Part]] = {}
    for combo_id, quantity, product, available in rows:
        found.setdefault(combo_id, []).append(Part(product, quantity, available or 0))
    return found


def contents_json(parts: Sequence[Part], *, with_stock: bool = False) -> list[dict]:
    """A combo's contents as the API gives them ([] for an ordinary product); with_stock adds each part's available
    stock (Inventory's Pack Combo shows what packing would take)."""
    return [
        {
            "productId": part.product.id,
            "productCode": part.product.product_code,
            "productName": part.product.product_name,
            "quantity": part.quantity,
            **({"available": part.available} if with_stock else {}),
        }
        for part in parts
    ]


def set_contents(combo: Product, lines: Sequence[tuple[int, int]]) -> None:
    """Makes `lines` ((product id, quantity in one) pairs) what's in `combo`; none makes it an ordinary product. Refused
    (400, nothing changed): a product that isn't the supplier's or is given twice, the combo itself, a part that is a
    combo, contents for a product that is in a combo, and any change while some of the combo are packed (its first
    contents excepted). The order of lines isn't a change. Locks the combo (lock_combo) before reading what's in it and
    how many are packed. Doesn't commit."""
    current = []
    if combo.id is not None:
        lock_combo(combo)
        current = list(db.session.scalars(
            select(ProductContent).where(ProductContent.combo_product_id == combo.id).order_by(ProductContent.id)
        ))
    wanted = list(lines)
    if {c.part_product_id: c.quantity for c in current} == dict(wanted) and len(dict(wanted)) == len(wanted):
        return

    ids = [product_id for product_id, _ in wanted]
    parts = {p.id: p for p in db.session.scalars(
        select(Product).where(Product.id.in_(ids), Product.supplier_id == combo.supplier_id)
    )} if ids else {}
    if any(product_id not in parts for product_id in ids):
        raise ApiError(400, "A product in the contents wasn't found.")
    if combo.id in parts:
        raise ApiError(400, f"A combo can't contain itself: take {combo.product_code} out of its contents.")
    seen = set()
    for product_id in ids:
        if product_id in seen:
            raise ApiError(400, f"{parts[product_id].product_code} is in the contents twice: give it once, with the whole quantity.")
        seen.add(product_id)
    combo_part = db.session.scalar(
        select(ProductContent.combo_product_id).where(ProductContent.combo_product_id.in_(ids)).limit(1)
    ) if ids else None
    if combo_part is not None:
        raise ApiError(400, f"{parts[combo_part].product_code} is a combo itself: a combo is packed from products that aren't combos.")
    if wanted and combo.id is not None:
        holder = db.session.scalar(
            select(Product.product_code)
            .join(ProductContent, ProductContent.combo_product_id == Product.id)
            .where(ProductContent.part_product_id == combo.id)
            .limit(1)
        )
        if holder is not None:
            raise ApiError(400, f"{combo.product_code} is in the combo {holder}: a product packed into a combo can't be a combo itself.")
    if current:
        packed = db.session.scalar(select(Inventory.on_hand_quantity).where(Inventory.product_id == combo.id)) or 0
        if packed > 0:
            raise ApiError(400, f"{combo.product_code} has {packed} packed: unpack them (Inventory › Pack Combo) before changing what's in it.")

    # Replaced, not edited: the lines keep the order they were given in (a bulk delete runs at once, so the unique
    # (combo, part) pairs never meet their replacements).
    if current:
        db.session.execute(delete(ProductContent).where(ProductContent.combo_product_id == combo.id))
    db.session.add_all(
        ProductContent(combo_product_id=combo.id, part_product_id=product_id, quantity=quantity)
        for product_id, quantity in wanted
    )


def pack(combo: Product, quantity: int) -> Inventory:
    """Packs `quantity` of the combo: each part's quantity in one, times `quantity`, out of the part's stock, and
    `quantity` into the combo's. Refused (400, nothing moved) for a product without contents or a part with too little
    available. Returns the combo's stock record. Doesn't commit."""
    lock_combo(combo)
    parts = _contents(combo)
    stock = _stock([combo, *(part.product for part in parts)])
    for part in parts:
        needed, available = part.quantity * quantity, stock[part.product.id].free_quantity
        if needed > available:
            raise ApiError(
                400,
                f"Not enough {part.product.product_name} ({part.product.product_code}) to pack {quantity}: "
                f"it takes {needed}, and {available} are available.",
            )
    for part in parts:
        allocate_lots(stock[part.product.id], part.quantity * quantity)
        record_movement(
            stock[part.product.id], TransactionType.STOCK_REMOVED, part.quantity * quantity,
            reference_type=ReferenceType.COMBO_PACK, reference_id=combo.product_code,
            remarks=f"Packed into {quantity} × {combo.product_code} ({combo.product_name})",
        )
    receive_lot(
        stock[combo.id], quantity,
        batch_number=combo.batch_number,
        expiry_type=combo.expiry_type,
        expiry_date=combo.expiry_date,
        reference_type=ReferenceType.COMBO_PACK,
        reference_id=combo.product_code,
        remarks="Packed from " + _listed(parts, quantity),
    )
    return stock[combo.id]


def unpack(combo: Product, quantity: int) -> Inventory:
    """Unpacks `quantity` of the combo: out of its stock, and each part's quantity in one, times `quantity`, back into
    the part's. Refused (400, nothing moved) for a product without contents, or more than the combo has available.
    Returns the combo's stock record. Doesn't commit."""
    lock_combo(combo)
    parts = _contents(combo)
    stock = _stock([combo, *(part.product for part in parts)])
    available = stock[combo.id].free_quantity
    if quantity > available:
        raise ApiError(400, f"Only {available} of {combo.product_code} are available to unpack.")
    allocate_lots(stock[combo.id], quantity)
    record_movement(
        stock[combo.id], TransactionType.STOCK_REMOVED, quantity,
        reference_type=ReferenceType.COMBO_UNPACK, reference_id=combo.product_code,
        remarks="Unpacked into " + _listed(parts, quantity),
    )
    for part in parts:
        receive_lot(
            stock[part.product.id], part.quantity * quantity,
            batch_number=part.product.batch_number,
            expiry_type=part.product.expiry_type,
            expiry_date=part.product.expiry_date,
            reference_type=ReferenceType.COMBO_UNPACK, reference_id=combo.product_code,
            remarks=f"Unpacked from {quantity} × {combo.product_code} ({combo.product_name})",
        )
    return stock[combo.id]


def is_combo(product_id: int) -> bool:
    """Whether the product has contents (is a combo): one query."""
    return bool(db.session.scalar(select(exists().where(ProductContent.combo_product_id == product_id))))


def not_adjustable_message(product: Product) -> str:
    """Adjust Stock's answer for a combo (400)."""
    return f"{product.product_code} is a combo: change its stock by packing or unpacking it (Inventory › Pack Combo)."


def lock_combo(combo: Product) -> None:
    """Locks the combo's product row until the transaction ends, so Pack, Unpack and a change of what's in it take
    turns (PostgreSQL; SQLite has no row locks). FOR NO KEY UPDATE, as an UPDATE of the row would take: the foreign key
    check of a new order line, invoice line or stock row (FOR KEY SHARE) doesn't wait for it."""
    db.session.execute(combo_lock(combo.id))


def combo_lock(combo_id: int) -> Select:
    return select(Product.id).where(Product.id == combo_id).with_for_update(key_share=True)


def _contents(combo: Product) -> list[Part]:
    parts = parts_of([combo.id]).get(combo.id)
    if not parts:
        raise ApiError(400, f"{combo.product_code} has no contents: give it what's in one with Edit Product (Catalogue › Products), then pack it.")
    return parts


def _stock(products: Sequence[Product]) -> dict[int, Inventory]:
    """The products' stock records, locked; one is started for a product without (its first movement keeps it)."""
    stock = lock_inventory(product.id for product in products)
    for product in products:
        if product.id not in stock:
            stock[product.id] = new_inventory(product.id)
            stock[product.id].product = product  # for the low-stock check
            db.session.add(stock[product.id])
    return stock


def _listed(parts: Sequence[Part], quantity: int) -> str:
    """"10 × A-100, 20 × B-200": what packing or unpacking `quantity` moves."""
    return ", ".join(f"{part.quantity * quantity} × {part.product.product_code}" for part in parts)
