from flask import Blueprint, request, send_from_directory
from sqlalchemy import asc, case, desc, exists, func, select
from sqlalchemy.orm import selectinload

from supplier_service.auth.models import Supplier
from supplier_service.auth.roles import Permission, requires
from supplier_service.catalogue import images
from supplier_service.catalogue.storage import LocalImageStorage
from supplier_service.catalogue.models import Category, Product, ProductContent
from supplier_service.catalogue.schemas import CategoryRequest, ProductRequest, category_json, product_json
from supplier_service.common.base_model import clashes
from supplier_service.common.errors import ApiError, not_found
from supplier_service.common.http import matches, paginate, parse_body, search_term, sort_descending
from supplier_service.common.security import current_supplier, require_supplier
from supplier_service.extensions.database import db
from supplier_service.inventory import combos
from supplier_service.inventory.combos import parts_of, set_contents
from supplier_service.inventory.models import Inventory, ReferenceType, TransactionType
from supplier_service.inventory.service import DEFAULT_REORDER_LEVEL, held_for, held_quantity, new_inventory, record_movement
from supplier_service.invoices.gst import DEFAULT_RATE as DEFAULT_GST_RATE

bp = Blueprint("catalogue", __name__, url_prefix="/api")
bp.before_request(require_supplier)

# Public: the client's Image control loads imageUrl without an Authorization header.
media_bp = Blueprint("media", __name__, url_prefix="/media")


# ---- categories ---------------------------------------------------------------------------------


def _categories():
    return (
        select(Category)
        .where(Category.supplier_id == current_supplier().id)
        .options(selectinload(Category.parent_category))
        .order_by(Category.category_name, Category.id)
    )


def find_category(category_id: int) -> Category | None:
    return db.session.scalar(select(Category).filter_by(id=category_id, supplier_id=current_supplier().id))


def owned_category(category_id: int) -> Category:
    category = find_category(category_id)
    if category is None:
        raise not_found()
    return category


@bp.get("/categories")
@requires(Permission.CATALOGUE_VIEW)
def list_categories():
    stmt = _categories()
    if term := search_term():
        stmt = stmt.where(matches(term, Category.category_name))
    return paginate(stmt, category_json)


@bp.get("/categories/all")
@requires(Permission.CATALOGUE_VIEW)
def all_categories():
    return [category_json(c) for c in db.session.scalars(_categories())]


@bp.post("/categories")
@requires(Permission.CATALOGUE_EDIT)
def create_category():
    category = Category(supplier_id=current_supplier().id)
    _apply_category(category, parse_body(CategoryRequest))
    db.session.add(category)
    db.session.commit()
    return category_json(category), 201


@bp.put("/categories/<int:category_id>")
@requires(Permission.CATALOGUE_EDIT)
def update_category(category_id: int):
    category = owned_category(category_id)
    _apply_category(category, parse_body(CategoryRequest))
    db.session.commit()
    return category_json(category)


@bp.post("/categories/<int:category_id>/deactivate")
@requires(Permission.CATALOGUE_EDIT)
def deactivate_category(category_id: int):
    category = owned_category(category_id)
    category.is_active = False
    db.session.commit()
    return "", 204


def _apply_category(category: Category, body: CategoryRequest) -> None:
    if clashes(
        category, Category.supplier_id == category.supplier_id, func.lower(Category.category_name) == body.name.lower()
    ):
        raise ApiError(409, "A category with this name already exists.")

    parent = None
    if body.parent_category_id is not None:
        if category.id is not None:
            _moves_take_turns(category.supplier_id)
        parent = find_category(body.parent_category_id)
        if parent is None:
            raise ApiError(400, "Parent category not found.")
        if category.id is not None and _is_self_or_descendant(parent, category):
            raise ApiError(400, "A category cannot be its own parent or sit under one of its subcategories.")

    category.category_name = body.name
    category.parent_category = parent
    category.hsn_code = body.hsn_code
    category.is_active = body.status == "Active"


def _moves_take_turns(supplier_id: int) -> None:
    """Locks the supplier's row until the transaction ends, before a category is put under another (PostgreSQL;
    SQLite has no row locks). Two such moves at once (A under B, B under A) would each pass the check against the tree
    as it was and together make a loop, which hides both from the app's tree and drop-downs. The parents are read
    after the lock, so the second sees the first. FOR NO KEY UPDATE: an insert naming the supplier doesn't wait."""
    db.session.execute(select(Supplier.id).where(Supplier.id == supplier_id).with_for_update(key_share=True))


def _is_self_or_descendant(candidate: Category, ancestor: Category) -> bool:
    seen = set()
    node = candidate
    while node is not None and node.id not in seen:
        if node.id == ancestor.id:
            return True
        seen.add(node.id)
        node = node.parent_category
    return False


# ---- products -----------------------------------------------------------------------------------


def owned_product(product_id: int) -> Product:
    product = db.session.scalar(select(Product).filter_by(id=product_id, supplier_id=current_supplier().id))
    if product is None:
        raise not_found()
    return product


@bp.get("/products")
@requires(Permission.CATALOGUE_VIEW)
def list_products():
    stock = func.coalesce(Inventory.on_hand_quantity, 0).label("stock")
    stmt = (
        select(Product, stock, Inventory.available_quantity, Category.category_name, held_quantity())
        .outerjoin(Inventory, Inventory.product_id == Product.id)
        .outerjoin(Category, Category.id == Product.category_id)
        .where(Product.supplier_id == current_supplier().id)
    )
    if term := search_term():
        stmt = stmt.where(matches(term, Product.product_name, Product.product_code))
    if (category_id := request.args.get("categoryId", type=int)) is not None:
        stmt = stmt.where(Product.category_id == category_id)
    if (status := request.args.get("status")) in ("Active", "Inactive"):
        stmt = stmt.where(Product.is_active == (status == "Active"))

    sort_keys = {
        "name": Product.product_name,
        "category": Category.category_name,
        "uom": Product.unit_of_measure,
        "stock": stock,
        "status": case((Product.is_active, 0), else_=1),
    }
    key = sort_keys.get(request.args.get("sortBy"), Product.product_code)
    stmt = stmt.order_by((desc if sort_descending() else asc)(key), Product.id)
    page = paginate(stmt, tuple, scalars=False)
    parts = parts_of(row[0].id for row in page["items"])  # the page's combos', in one query
    page["items"] = [product_json(*row[:4], parts.get(row[0].id, []), row[4]) for row in page["items"]]
    return page


@bp.get("/products/all")
@requires(Permission.CATALOGUE_VIEW)
def all_products():
    """The supplier's active products by name, for picking what goes in a combo (Edit Product's contents):
    [{id, productCode, name, unitOfMeasure, isCombo}]; isCombo: has contents, so can't go in one. Every active product,
    so only the columns it sends are read (no ORM object per row)."""
    is_combo = exists().where(ProductContent.combo_product_id == Product.id)
    rows = db.session.execute(
        select(Product.id, Product.product_code, Product.product_name, Product.unit_of_measure, is_combo)
        .where(Product.supplier_id == current_supplier().id, Product.is_active.is_(True))
        .order_by(func.lower(Product.product_name), Product.id)
    )
    return [
        {"id": product_id, "productCode": code, "name": name, "unitOfMeasure": unit, "isCombo": bool(combo)}
        for product_id, code, name, unit, combo in rows
    ]


COMBO_INITIAL_STOCK_MESSAGE = (
    f"A combo's Initial Stock is packed from its contents: a whole number from 0 to {combos.MAX_PACK_QUANTITY:,}."
)


@bp.post("/products")
@requires(Permission.CATALOGUE_EDIT)
def create_product():
    """A new product, with its Initial Stock. A combo's (one given contents) is packed from them, as Inventory's Pack
    Combo packs: each part's quantity in one, times the Initial Stock, out of the part's stock (400, nothing created,
    when a part has too little available). Packs that didn't come from the business's stock (bought ready-packed)
    take nothing from the parts: add the product without contents and with its stock, then give it its contents with
    Edit Product (set_contents allows a product with stock its first contents); a combo's stock can't be adjusted."""
    body = parse_body(ProductRequest)
    if body.contents and body.initial_stock > combos.MAX_PACK_QUANTITY:
        raise ApiError(400, COMBO_INITIAL_STOCK_MESSAGE)
    supplier = current_supplier()
    product = Product(supplier_id=supplier.id)
    category = _apply_product(product, body)
    db.session.add(product)
    db.session.flush()
    if body.contents:
        set_contents(product, _content_lines(body))

    inventory = new_inventory(product.id)
    db.session.add(inventory)
    if body.initial_stock and body.contents:
        db.session.flush()  # the contents and the stock record, which packing reads and locks
        combos.pack(product, int(body.initial_stock))
    elif body.initial_stock:
        record_movement(
            inventory, TransactionType.STOCK_ADDED, body.initial_stock,
            reference_type=ReferenceType.OPENING_STOCK, remarks="Opening stock",
        )
    db.session.commit()
    return _product_response(product), 201


@bp.put("/products/<int:product_id>")
@requires(Permission.CATALOGUE_EDIT)
def update_product(product_id: int):
    product = owned_product(product_id)
    body = parse_body(ProductRequest)
    _apply_product(product, body)
    if body.contents is not None:  # left out or null: unchanged (a client from before 0040 doesn't send them)
        set_contents(product, _content_lines(body))
    db.session.commit()
    return _product_response(product)


@bp.post("/products/<int:product_id>/deactivate")
@requires(Permission.CATALOGUE_EDIT)
def deactivate_product(product_id: int):
    owned_product(product_id).is_active = False
    db.session.commit()
    return "", 204


@bp.post("/products/<int:product_id>/image")
@requires(Permission.CATALOGUE_EDIT)
def upload_product_image(product_id: int):
    product = owned_product(product_id)
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        raise ApiError(400, "An image file is required (multipart field 'file').")
    new_name = images.store_product_image(product.id, upload)
    old_name, product.image_filename = product.image_filename, new_name
    try:
        db.session.commit()
    except Exception:
        images.delete_product_image(new_name)
        raise
    images.delete_product_image(old_name)
    return _product_response(product)


@bp.delete("/products/<int:product_id>/image")
@requires(Permission.CATALOGUE_EDIT)
def delete_product_image(product_id: int):
    product = owned_product(product_id)
    old_name, product.image_filename = product.image_filename, None
    db.session.commit()
    images.delete_product_image(old_name)
    return "", 204


@media_bp.get("/products/<filename>")
def product_image(filename: str):
    # Local-disk storage only: with cloud storage the CDN serves these files and this route goes away.
    images.ensure_thumbnail(filename)  # images uploaded before thumbnails existed get theirs on first request
    # File names are unique per upload, so they can be cached indefinitely.
    return send_from_directory(LocalImageStorage().folder, filename, max_age=31_536_000)


def _apply_product(product: Product, body: ProductRequest) -> Category:
    same_code = func.upper(Product.product_code) == body.product_code
    if clashes(product, Product.supplier_id == product.supplier_id, same_code):
        raise ApiError(409, f"Product code '{body.product_code}' already exists.")
    if body.barcode is not None and clashes(product, Product.barcode == body.barcode):
        raise ApiError(409, f"Barcode '{body.barcode}' is already in use.")

    category = find_category(body.category_id)
    if category is None:
        raise ApiError(400, "Category not found.")
    product.product_code = body.product_code
    product.product_name = body.name
    product.description = body.description
    product.category = category
    product.unit_of_measure = body.unit_of_measure
    product.measurement_type = body.measurement_type
    product.package_quantity = body.package_quantity
    product.package_uom = body.package_uom
    product.barcode = body.barcode
    product.is_active = body.status == "Active"
    if body.reorder_level is not None:
        product.reorder_level = body.reorder_level
    elif product.reorder_level is None:  # a new product
        product.reorder_level = DEFAULT_REORDER_LEVEL
    # Left out on an update, the GST rate stays as it is (a client from before 0042 doesn't send it).
    if body.gst_rate is not None:
        product.gst_rate = body.gst_rate
    elif product.gst_rate is None:  # a new product
        product.gst_rate = DEFAULT_GST_RATE
    # Left out on an update, the batch and the expiry stay as they are (a client from before 0038 doesn't send them).
    sent = body.model_fields_set
    if product.id is None or "batch_number" in sent:
        product.batch_number = body.batch_number
    if product.id is None or sent & {"expiry_type", "expiry_date"}:
        product.expiry_type, product.expiry_date = body.expiry_type, body.expiry_date
    return category


def _content_lines(body: ProductRequest) -> list[tuple[int, int]]:
    return [(line.product_id, line.quantity) for line in body.contents or []]


def _product_response(product: Product) -> dict:
    inventory = product.inventory
    return product_json(
        product,
        inventory.on_hand_quantity if inventory else 0,
        inventory.available_quantity if inventory else None,
        product.category.category_name if product.category else None,
        parts_of([product.id]).get(product.id, []), held_for(product.id),
    )
