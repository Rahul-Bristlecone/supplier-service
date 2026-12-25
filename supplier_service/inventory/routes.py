from typing import Literal
from decimal import Decimal

from flask import Blueprint
from pydantic import Field, ValidationError, field_validator, model_validator
from sqlalchemy import case, func, select
from sqlalchemy.orm import aliased

from supplier_service.auth.roles import Permission, requires
from supplier_service.catalogue.models import Product
from supplier_service.catalogue.routes import owned_product
from supplier_service.common.errors import ApiError
from supplier_service.common.http import (
    OptionalText, CalendarDate,
    Quantity,
    RequestSchema,
    iso_timestamp,
    matches,
    paginate,
    parse_body,
    search_term,
)
from supplier_service.common.security import current_supplier, require_supplier
from supplier_service.extensions.database import db
from supplier_service.inventory import combos
from supplier_service.inventory.combos import Part, contents_json, parts_of
from supplier_service.inventory.models import Inventory, InventoryLot, InventoryTransaction, ReferenceType, TransactionType
from supplier_service.inventory.service import (
    MAX_ADJUSTMENT, allocate_lots, held_for, held_quantity, is_low_stock, lock_inventory, new_inventory, receive_lot, record_movement,
)
from supplier_service.pricing.models import ProductPrice
from supplier_service.pricing.service import current_price, standard_group_id

bp = Blueprint("inventory", __name__, url_prefix="/api")
bp.before_request(require_supplier)


class StockAdjustmentRequest(RequestSchema):
    type: Literal["StockAdded", "StockRemoved"]
    quantity: Quantity = Field(gt=0, le=MAX_ADJUSTMENT)
    remarks: OptionalText = Field(default=None, max_length=500)


PACK_QUANTITY_MESSAGE = f"Quantity must be a whole number from 1 to {combos.MAX_PACK_QUANTITY:,}."


class ComboPackRequest(RequestSchema):
    quantity: Quantity = Field(gt=0, le=combos.MAX_PACK_QUANTITY)

    @field_validator("quantity", mode="wrap")
    @classmethod
    def _quantity(cls, value, handler):
        """Any quantity that isn't one gets the apps' message (Pack Combo's PackComboForm.QuantityMessage)."""
        try:
            return handler(value)
        except ValidationError:
            raise ValueError(PACK_QUANTITY_MESSAGE) from None


class StockReceiveRequest(RequestSchema):
    quantity: Quantity = Field(gt=0, le=MAX_ADJUSTMENT)
    reference: OptionalText = Field(default=None, max_length=128)
    batch_number: OptionalText = Field(default=None, max_length=64)
    expiry_type: OptionalText = None
    expiry_date: CalendarDate | None = None
    mrp: Decimal | None = None
    cost_price: Decimal | None = None

    @field_validator("expiry_type")
    @classmethod
    def _expiry_type(cls, value):
        if value is not None and value not in ("BestBefore", "UseBy", "ExpiryDate"):
            raise ValueError("Expiry type must be BestBefore, UseBy or ExpiryDate.")
        return value

    @model_validator(mode="after")
    def _expiry_together(self):
        if (self.expiry_type is None) != (self.expiry_date is None):
            raise ValueError("Choose both the expiry type and expiry date.")
        return self

    @field_validator("mrp", "cost_price", mode="before")
    @classmethod
    def _money(cls, value):
        if value is None:
            return None
        try:
            amount = Decimal(str(value))
        except Exception:
            raise ValueError("Enter a valid price of ₹0 or more.") from None
        if amount < 0 or amount > Decimal("99999999.99"):
            raise ValueError("Enter a valid price of ₹0 or more.")
        return amount.quantize(Decimal("0.01"))


def inventory_json(inventory: Inventory, product: Product, parts: list[Part], held: int) -> dict:
    """A product's stock. contents: what's in one of a combo, with each part's available stock ([] for an ordinary
    product; inventory/combos.py)."""
    return {
        "productId": product.id,
        "productCode": product.product_code,
        "productName": product.product_name,
        "onHand": inventory.on_hand_quantity,
        "reserved": inventory.reserved_quantity,
        "cartReserved": held,
        "available": inventory.available_quantity - held,
        "lastUpdated": iso_timestamp(inventory.last_updated or inventory.updated_at),
        "reorderLevel": product.reorder_level,
        "isLowStock": is_low_stock(inventory.available_quantity, product.reorder_level),
        "contents": contents_json(parts, with_stock=True),
    }


def _item_json(inventory: Inventory, product: Product) -> dict:
    held = held_for(product.id)
    return inventory_json(inventory, product, parts_of([product.id]).get(product.id, []), held or 0)


@bp.get("/inventory")
@requires(Permission.STOCK_VIEW)
def list_inventory():
    stmt = (
        select(Inventory, Product, held_quantity())
        .join(Product, Product.id == Inventory.product_id)
        .where(Product.supplier_id == current_supplier().id)
        .order_by(Product.product_code, Product.id)
    )
    if term := search_term():
        stmt = stmt.where(matches(term, Product.product_name, Product.product_code))
    page = paginate(stmt, tuple, scalars=False)
    parts = parts_of(product.id for _, product, _ in page["items"])  # the page's combos', in one query
    page["items"] = [inventory_json(inventory, product, parts.get(product.id, []), held) for inventory, product, held in page["items"]]
    return page


@bp.get("/inventory/summary")
@requires(Permission.STOCK_VIEW)
def inventory_summary():
    supplier_id = current_supplier().id
    # Stock is valued at the current price in the supplier's Standard price group.
    count, on_hand, reserved, held, value = db.session.execute(
        select(
            func.count(Inventory.id),
            func.coalesce(func.sum(Inventory.on_hand_quantity), 0),
            func.coalesce(func.sum(Inventory.reserved_quantity), 0),
            func.coalesce(func.sum(held_quantity()), 0),
            func.coalesce(func.sum(Inventory.on_hand_quantity * ProductPrice.unit_price), 0),
        )
        .join(Product, Product.id == Inventory.product_id)
        .outerjoin(ProductPrice, current_price(Inventory.product_id, standard_group_id(supplier_id)))
        .where(Product.supplier_id == supplier_id)
    ).one()
    return {"productCount": count, "totalOnHand": on_hand, "totalReserved": reserved, "totalCartReserved": int(held), "totalValue": value}


@bp.post("/inventory/<int:product_id>/adjust")
@requires(Permission.STOCK_ADJUST)
def adjust_stock(product_id: int):
    """Stock added or removed by hand, for a product that isn't a combo: a combo's stock changes only by packing and
    unpacking it (400, inventory/combos.py), so it always stands for parts taken out of stock."""
    body = parse_body(StockAdjustmentRequest)
    product = owned_product(product_id)
    if combos.is_combo(product.id):
        raise ApiError(400, combos.not_adjustable_message(product))
    inventory = lock_inventory([product.id]).get(product.id)
    if inventory is None:
        inventory = new_inventory(product.id)
        db.session.add(inventory)
    if body.type == TransactionType.STOCK_REMOVED and body.quantity > inventory.free_quantity:
        raise ApiError(
            400,
            f"Cannot remove {body.quantity}; only {inventory.free_quantity} available (excluding reserved stock).",
        )
    if body.type == TransactionType.STOCK_REMOVED:
        allocate_lots(inventory, int(body.quantity))
    else:
        receive_lot(
            inventory,
            int(body.quantity),
            batch_number=product.batch_number,
            expiry_type=product.expiry_type,
            expiry_date=product.expiry_date,
            reference_type=ReferenceType.ADJUSTMENT,
            remarks=body.remarks,
        )
        db.session.commit()
        return _item_json(inventory, product)
    record_movement(inventory, body.type, body.quantity, reference_type=ReferenceType.ADJUSTMENT, remarks=body.remarks)
    db.session.commit()
    return _item_json(inventory, product)


@bp.post("/inventory/<int:product_id>/receive")
@requires(Permission.STOCK_ADJUST)
def receive_stock(product_id: int):
    """Receives a procurement lot: batch/expiry guide FEFO/FIFO; MRP/cost are recorded only on that lot."""
    body = parse_body(StockReceiveRequest)
    product = owned_product(product_id)
    if combos.is_combo(product.id):
        raise ApiError(400, "A combo's stock changes only by packing or unpacking it.")
    inventory = lock_inventory([product.id]).get(product.id)
    if inventory is None:
        inventory = new_inventory(product.id)
        db.session.add(inventory)
    lot = receive_lot(
        inventory,
        int(body.quantity),
        batch_number=body.batch_number,
        expiry_type=body.expiry_type,
        expiry_date=body.expiry_date,
        mrp=body.mrp,
        cost_price=body.cost_price,
        reference_type="procurement",
        reference_id=body.reference,
        remarks=body.reference,
    )
    db.session.commit()
    return _item_json(inventory, product)


@bp.get("/inventory/<int:product_id>/lots")
@requires(Permission.STOCK_VIEW)
def stock_lots(product_id: int):
    product = owned_product(product_id)
    lots = db.session.scalars(
        select(InventoryLot)
        .where(InventoryLot.product_id == product.id, InventoryLot.remaining_quantity > 0)
        .order_by(
            InventoryLot.expiry_date.is_(None),
            InventoryLot.expiry_date.asc(),
            InventoryLot.received_at.asc(),
            InventoryLot.id.asc(),
        )
    ).all()
    return [
        {
            "id": lot.id,
            "productId": lot.product_id,
            "batchNumber": lot.batch_number,
            "expiryType": lot.expiry_type,
            "expiryDate": lot.expiry_date.isoformat() if lot.expiry_date else None,
            "mrp": lot.mrp,
            "costPrice": lot.cost_price,
            "referenceType": lot.reference_type,
            "referenceId": lot.reference_id,
            "receivedQuantity": lot.received_quantity,
            "remainingQuantity": lot.remaining_quantity,
            "receivedAt": iso_timestamp(lot.received_at),
        }
        for lot in lots
    ]


@bp.post("/inventory/<int:product_id>/pack")
@requires(Permission.STOCK_ADJUST)
def pack_combo(product_id: int):
    """Packs `quantity` of a combo from its parts' stock (inventory/combos.py:pack); returns the combo's stock."""
    product = owned_product(product_id)
    inventory = combos.pack(product, int(parse_body(ComboPackRequest).quantity))
    db.session.commit()
    return _item_json(inventory, product)


@bp.post("/inventory/<int:product_id>/unpack")
@requires(Permission.STOCK_ADJUST)
def unpack_combo(product_id: int):
    """Unpacks `quantity` of a combo back into its parts' stock (inventory/combos.py:unpack); returns the combo's
    stock."""
    product = owned_product(product_id)
    inventory = combos.unpack(product, int(parse_body(ComboPackRequest).quantity))
    db.session.commit()
    return _item_json(inventory, product)


@bp.get("/inventory/<int:product_id>/history")
@requires(Permission.STOCK_VIEW)
def stock_history(product_id: int):
    product = owned_product(product_id)
    signed = case(
        (InventoryTransaction.transaction_type == TransactionType.STOCK_ADDED, InventoryTransaction.quantity),
        else_=-InventoryTransaction.quantity,
    )
    balance = func.sum(signed).over(order_by=(InventoryTransaction.created_at, InventoryTransaction.id))
    ledger = (
        select(InventoryTransaction, balance.label("balance_after"))
        .where(InventoryTransaction.product_id == product.id)
        .subquery()
    )
    entry = aliased(InventoryTransaction, ledger)
    stmt = select(entry, ledger.c.balance_after).order_by(ledger.c.created_at.desc(), ledger.c.id.desc())

    # Movements don't record which user made them: manual ones are shown as the business's contact person, and
    # invoice dispatch as System.
    performer = current_supplier().contact_person

    def serialize(row) -> dict:
        txn, balance_after = row
        return {
            "id": txn.id,
            "productId": txn.product_id,
            "date": iso_timestamp(txn.created_at),
            "type": txn.transaction_type,
            "quantity": txn.quantity,
            "balanceAfter": balance_after,
            "remarks": txn.remarks,
            "referenceType": txn.reference_type,
            "referenceId": txn.reference_id,
            "performedBy": "System" if txn.reference_type == ReferenceType.INVOICE else performer,
        }

    return paginate(stmt, serialize, scalars=False)
