from sqlalchemy import UniqueConstraint
from supplier_service.common.base_model import BaseModel
from supplier_service.extensions.database import db


class Category(BaseModel):
    __tablename__ = "categories"
    __table_args__ = (
        UniqueConstraint("supplier_id", "category_name", name="uq_supplier_category_name"),
    )
    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id"), nullable=False, index=True)
    category_name = db.Column(db.String(150), nullable=False)
    parent_category_id = db.Column(db.Integer, db.ForeignKey("categories.id"), nullable=True)
    # The HSN code (GST classification) of the goods in this category, 4 to 8 digits; optional (migration 0030). Its
    # products are invoiced with it, or with the nearest parent category's when it has none (catalogue/hsn.py).
    hsn_code = db.Column(db.String(8), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    supplier = db.relationship("Supplier", backref=db.backref("categories", lazy="dynamic"))
    parent_category = db.relationship("Category", remote_side="Category.id", backref="children")


class Product(BaseModel):
    __tablename__ = "products"
    __table_args__ = (
        UniqueConstraint("supplier_id", "product_code", name="uq_supplier_product_code"),
        UniqueConstraint("barcode", name="uq_products_barcode"),
        db.Index("ix_products_supplier_expiry", "supplier_id", "expiry_date"),
    )
    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id"), nullable=False, index=True)
    product_code = db.Column(db.String(64), nullable=False)
    product_name = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=True)
    category_id = db.Column(db.Integer, db.ForeignKey("categories.id"), nullable=True)
    unit_of_measure = db.Column(db.String(64), nullable=False, default="pcs")
    measurement_type = db.Column(db.String(12))
    package_quantity = db.Column(db.Numeric(12, 3))
    package_uom = db.Column(db.String(12))
    barcode = db.Column(db.String(128), nullable=True, unique=True, index=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    # Low stock at or below this many available (inventory/service.py:is_low_stock): the app shows the code in red.
    reorder_level = db.Column(db.Integer, nullable=False, default=10, server_default="10")
    # The product's GST rate, a percentage from 0 to 100 (migration 0042): its invoice lines are taxed at it, as CGST +
    # SGST or IGST (invoices/gst.py). 18 unless the supplier gives another.
    gst_rate = db.Column(db.Numeric(5, 2), nullable=False, default=18, server_default="18")
    # Stored file name under UPLOAD_FOLDER/products (see catalogue/images.py); served at /media/products/<name>.
    image_filename = db.Column(db.String(255), nullable=True)
    # Optional (migration 0038): the batch (lot) number, and the expiry as a type (catalogue/schemas.py EXPIRY_TYPES:
    # best before, use by or expiry date) with its date. The type and the date are set together or not at all.
    batch_number = db.Column(db.String(64), nullable=True)
    expiry_type = db.Column(db.String(16), nullable=True)
    expiry_date = db.Column(db.Date, nullable=True)
    supplier = db.relationship("Supplier", backref=db.backref("products", lazy="dynamic"))
    category = db.relationship("Category", backref=db.backref("products", lazy="dynamic"))


class ProductContent(BaseModel):
    """One line of what's in a combo (migration 0040): `quantity` of the part in each one of the combo product. The
    supplier packs combos ahead of orders and keeps them as stock of their own (inventory/combos.py: packing takes
    the parts out of their stock). One level only: a part isn't a combo itself. The lines keep the order they were
    given in (id)."""
    __tablename__ = "product_contents"
    __table_args__ = (
        UniqueConstraint("combo_product_id", "part_product_id", name="uq_product_contents_combo_part"),
    )
    id = db.Column(db.Integer, primary_key=True)
    combo_product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=False)
    # Indexed for "is this product in a combo?" (a combo's lines are found through the unique constraint's index).
    part_product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=False, index=True)
    quantity = db.Column(db.Integer, nullable=False)
