import re
from decimal import Decimal

from pydantic import Field, field_validator, model_validator

from supplier_service.catalogue.images import product_image_url, product_thumbnail_url
from supplier_service.catalogue.models import Category, Product
from supplier_service.common.http import (
    CalendarDate, OptionalText, Quantity, RecordStatus, RequestSchema, Text, record_status,
)
from supplier_service.inventory.combos import MAX_PART_QUANTITY, MAX_PARTS, Part, contents_json
from supplier_service.invoices.gst import RATE_MESSAGE, checked_rate
from supplier_service.inventory.service import MAX_ADJUSTMENT, stock_json

PACKAGE_UNITS = {
    "Weight": ("g", "kg", "tonne"),
    "Volume": ("ml", "L", "kL"),
    "Length": ("cm", "m", "ft", "inch"),
    "Count": ("Piece", "pack", "Box", "carton", "packet", "bag", "Can", "Bottle"),
}

PRODUCT_CODE_RULE = re.compile(r"^[A-Za-z0-9\-_]{2,64}$")
HSN_CODE_RULE = re.compile(r"^[0-9]{4,8}$")
HSN_CODE_MESSAGE = "HSN code must be 4 to 8 digits."

# A product's expiry: what its date means (the app shows them as "Best before", "Use by" and "Expiry date").
EXPIRY_TYPES = ("BestBefore", "UseBy", "ExpiryDate")
EXPIRY_TYPE_LABELS = {"BestBefore": "Best before", "UseBy": "Use by", "ExpiryDate": "Expiry date"}
EXPIRY_TYPE_MESSAGE = "Expiry type must be BestBefore, UseBy or ExpiryDate."
EXPIRY_DATE_MISSING = "Choose the date for the expiry type."
EXPIRY_TYPE_MISSING = "Choose the expiry type for the date."


class CategoryRequest(RequestSchema):
    name: Text = Field(min_length=1, max_length=150)
    parent_category_id: int | None = None
    status: RecordStatus = "Active"
    # The HSN code of the goods in the category (catalogue/hsn.py). Optional: left out or blank, it has none.
    hsn_code: OptionalText = None

    @field_validator("hsn_code")
    @classmethod
    def _hsn_code(cls, value: str | None) -> str | None:
        if value is not None and not HSN_CODE_RULE.fullmatch(value):
            raise ValueError(HSN_CODE_MESSAGE)
        return value


class ContentLineRequest(RequestSchema):
    """One line of what's in a combo (inventory/combos.py): a product and how many of it are in one."""
    product_id: int
    quantity: int

    @field_validator("quantity", mode="before")
    @classmethod
    def _quantity(cls, value):
        # The range before int(): it refuses an infinity (1e400 in JSON) or NaN, which int() can't convert.
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= MAX_PART_QUANTITY or value != int(value):
            raise ValueError(f"The quantity of a product in a combo must be a whole number from 1 to {MAX_PART_QUANTITY:,}.")
        return int(value)


class ProductRequest(RequestSchema):
    product_code: Text
    name: Text = Field(min_length=1, max_length=255)
    description: OptionalText = None
    category_id: int
    unit_of_measure: Text = Field(default="pcs", min_length=1, max_length=64)
    measurement_type: Text = Field(min_length=1, max_length=12)
    package_quantity: Decimal = Field(gt=0, max_digits=12, decimal_places=3)
    package_uom: Text = Field(min_length=1, max_length=12)
    initial_stock: Quantity = Field(default=0, ge=0, le=MAX_ADJUSTMENT)  # only used on create
    status: RecordStatus = "Active"
    barcode: OptionalText = Field(default=None, max_length=128)
    # Low-stock threshold (inventory/service.py:is_low_stock). Left out: 10 for a new product, unchanged on an update.
    reorder_level: int | None = None
    # The product's GST rate, a percentage from 0 to 100 with at most two decimals (invoices/gst.py). Left out or
    # null: 18 for a new product, unchanged on an update.
    gst_rate: Decimal | None = None
    # Optional batch (lot) number and expiry (a type and its date, together or neither). Left out: none for a new
    # product, unchanged on an update (routes.py:_apply_product); null or blank clears them.
    batch_number: OptionalText = Field(default=None, max_length=64)
    expiry_type: OptionalText = None
    expiry_date: CalendarDate | None = None
    # What's in one, for a combo the supplier packs from other products (inventory/combos.py:set_contents). Left out or
    # null: none for a new product, unchanged on an update; empty: an ordinary product.
    contents: list[ContentLineRequest] | None = None

    @model_validator(mode="after")
    def _package(self):
        if self.package_uom not in PACKAGE_UNITS.get(self.measurement_type, ()):
            raise ValueError("Choose a package UOM for the measurement type.")
        if self.measurement_type == "Count" and self.package_quantity != int(self.package_quantity):
            raise ValueError("Enter a whole number for Count.")
        return self

    @field_validator("contents")
    @classmethod
    def _contents(cls, value: list[ContentLineRequest] | None) -> list[ContentLineRequest] | None:
        if value is not None and len(value) > MAX_PARTS:
            raise ValueError(f"A combo can hold at most {MAX_PARTS} products.")
        return value

    @field_validator("expiry_type")
    @classmethod
    def _expiry_type(cls, value: str | None) -> str | None:
        if value is not None and value not in EXPIRY_TYPES:
            raise ValueError(EXPIRY_TYPE_MESSAGE)
        return value

    @model_validator(mode="after")
    def _expiry_together(self):
        if self.expiry_type is not None and self.expiry_date is None:
            raise ValueError(EXPIRY_DATE_MISSING)
        if self.expiry_type is None and self.expiry_date is not None:
            raise ValueError(EXPIRY_TYPE_MISSING)
        return self

    @field_validator("reorder_level", mode="before")
    @classmethod
    def _reorder_level(cls, value):
        if value is None:
            return None
        # The range before int(), as in ContentLineRequest.
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1_000_000 or value != int(value):
            raise ValueError("Reorder level must be a whole number from 0 to 1,000,000.")
        return int(value)

    @field_validator("gst_rate", mode="before")
    @classmethod
    def _gst_rate(cls, value):
        if value is None:
            return None
        # Numbers only (not "18%"), checked before Decimal() so an infinity or NaN is refused with the message.
        if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
            raise ValueError(RATE_MESSAGE)
        try:
            return checked_rate(Decimal(str(value)))
        except ArithmeticError:
            raise ValueError(RATE_MESSAGE) from None

    @field_validator("product_code")
    @classmethod
    def _product_code(cls, value: str) -> str:
        if not PRODUCT_CODE_RULE.fullmatch(value):
            raise ValueError("Product code must be 2–64 letters, digits, '-' or '_'.")
        return value.upper()


def category_json(category: Category) -> dict:
    parent = category.parent_category
    return {
        "id": category.id,
        "name": category.category_name,
        "parentCategoryId": category.parent_category_id,
        "parentCategoryName": parent.category_name if parent else None,
        "hsnCode": category.hsn_code,  # its own (null when none), not a parent's
        "status": record_status(category.is_active),
    }


def product_json(
    product: Product, current_stock: int, available: int | None, category_name: str | None, parts: list[Part], held: int = 0,
) -> dict:
    """A product as the API returns it. currentStock is on hand; available (on hand less what pending orders reserve;
    None without an inventory row) decides isLowStock, so the Products page can show a low product's code in red.
    contents: what's in one, for a combo ([] for an ordinary product; inventory/combos.py)."""
    return {
        "id": product.id,
        "productCode": product.product_code,
        "name": product.product_name,
        "description": product.description or "",
        # The client's CategoryId is a non-nullable int.
        "categoryId": product.category_id or 0,
        "categoryName": category_name or "",
        "unitOfMeasure": product.unit_of_measure,
        **({
            "measurementType": product.measurement_type,
            "packageQuantity": product.package_quantity,
            "packageUom": product.package_uom,
        } if product.measurement_type else {}),
        "barcode": product.barcode,
        "batchNumber": product.batch_number,
        "expiryType": product.expiry_type,
        "expiryDate": product.expiry_date.isoformat() if product.expiry_date else None,
        "currentStock": current_stock,
        **stock_json(available, product.reorder_level, held),  # available, reorderLevel, isLowStock
        "gstRate": product.gst_rate,  # a percentage: 18 is 18%
        "status": record_status(product.is_active),
        "imageUrl": product_image_url(product.image_filename),
        # ~256 px JPEG for lists and previews; null when there is no image.
        "thumbnailUrl": product_thumbnail_url(product.image_filename),
        "contents": contents_json(parts),
    }
