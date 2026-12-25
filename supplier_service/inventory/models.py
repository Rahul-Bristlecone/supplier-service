from sqlalchemy import Index, UniqueConstraint
from supplier_service.common.base_model import BaseModel
from supplier_service.extensions.database import db


class TransactionType:
    """inventory_transactions.transaction_type values; named like the client's AdjustmentType enum."""
    STOCK_ADDED = "StockAdded"
    STOCK_REMOVED = "StockRemoved"


class ReferenceType:
    """inventory_transactions.reference_type values: what caused the movement."""
    OPENING_STOCK = "opening_stock"
    ADJUSTMENT = "adjustment"
    INVOICE = "invoice"
    # Inventory's Pack Combo (inventory/combos.py): the combo's stock and its parts', reference_id the combo's code.
    COMBO_PACK = "combo_pack"
    COMBO_UNPACK = "combo_unpack"


class CartHold(db.Model):
    """One current or expired hold per retailer and product. Expiry never moves physical stock."""
    __tablename__ = "cart_holds"
    __table_args__ = (
        db.CheckConstraint("quantity > 0", name="positive_hold"),
        Index("ix_cart_holds_owner", "retailer_id", "supplier_id"),
        Index("ix_cart_holds_expiry", "product_id", "expires_at"),
    )
    product_id = db.Column(db.Integer, db.ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    retailer_id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, nullable=False)
    quantity = db.Column(db.Integer, nullable=False)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)


class Inventory(BaseModel):
    __tablename__ = "inventory"
    __table_args__ = (
        UniqueConstraint("product_id", name="uq_inventory_product_id"),
    )
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=False, index=True)
    on_hand_quantity = db.Column(db.Integer, nullable=False, default=0)
    reserved_quantity = db.Column(db.Integer, nullable=False, default=0)
    available_quantity = db.Column(db.Integer, nullable=False, default=0)
    last_updated = db.Column(db.DateTime, nullable=True)
    product = db.relationship("Product", backref=db.backref("inventory", uselist=False))

    # Snapshot populated by lock_inventory for mutation checks. Never persisted or used for reorder alerts.
    cart_reserved = 0

    @property
    def free_quantity(self):
        return self.available_quantity - self.cart_reserved

    def recalculate_available(self):
        self.available_quantity = self.on_hand_quantity - self.reserved_quantity
        self.last_updated = db.func.now()


class InventoryTransaction(BaseModel):
    __tablename__ = "inventory_transactions"
    __table_args__ = (
        # A product's stock history, in the order its running balance is computed; migration 0024.
        Index("ix_inventory_transactions_product_id_created_at", "product_id", "created_at"),
    )
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=False, index=True)
    transaction_type = db.Column(db.String(64), nullable=False)
    quantity = db.Column(db.Integer, nullable=False, default=0)
    reference_type = db.Column(db.String(64), nullable=True)
    reference_id = db.Column(db.String(128), nullable=True)
    remarks = db.Column(db.Text, nullable=True)
    product = db.relationship("Product", backref=db.backref("inventory_transactions", lazy="dynamic"))


class InventoryLot(BaseModel):
    """A received quantity of a product, kept separately by batch/expiry/MRP/cost provenance."""
    __tablename__ = "inventory_lots"
    __table_args__ = (
        db.Index("ix_inventory_lots_product_remaining", "product_id", "remaining_quantity"),
        db.Index("ix_inventory_lots_product_expiry", "product_id", "expiry_date"),
    )

    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    supplier_id = db.Column(db.Integer, nullable=False, index=True)
    batch_number = db.Column(db.String(64), nullable=True)
    expiry_type = db.Column(db.String(16), nullable=True)
    expiry_date = db.Column(db.Date, nullable=True)
    mrp = db.Column(db.Numeric(10, 2), nullable=True)
    cost_price = db.Column(db.Numeric(10, 2), nullable=True)
    reference_type = db.Column(db.String(64), nullable=False)
    reference_id = db.Column(db.String(128), nullable=True)
    received_quantity = db.Column(db.Integer, nullable=False)
    remaining_quantity = db.Column(db.Integer, nullable=False)
    received_at = db.Column(db.DateTime(timezone=True), nullable=False)
