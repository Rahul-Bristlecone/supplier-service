"""Check calendar deadlines on stock viewers' feed polls, even when stock hasn't changed."""
from datetime import timedelta

from sqlalchemy import String, cast, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from supplier_service.auth.roles import Permission
from supplier_service.catalogue.models import Product
from supplier_service.catalogue.schemas import EXPIRY_TYPE_LABELS
from supplier_service.extensions.database import db
from supplier_service.inventory.models import Inventory
from supplier_service.ledger.service import business_today
from supplier_service.notifications.models import NotificationKind, SupplierNotification

EXPIRY_NOTICE_DAYS = 30


def check_expiry(supplier_id: int) -> None:
    today = business_today()
    key = cast(Product.expiry_date, String) + "|" + func.coalesce(Product.batch_number, "")
    already_sent = select(SupplierNotification.id).where(
        SupplierNotification.product_id == Product.id, SupplierNotification.expiry_key == key,
    ).exists()
    due = db.session.execute(
        select(Product, key).join(Inventory, Inventory.product_id == Product.id)
        .where(Product.supplier_id == supplier_id, Product.is_active.is_(True),
               Product.expiry_date.between(today, today + timedelta(days=EXPIRY_NOTICE_DAYS)),
               Inventory.on_hand_quantity > 0, ~already_sent)
        .order_by(Product.expiry_date.desc(), Product.id)
    ).all()
    if not due:
        return

    rows = []
    for product, expiry_key in due:
        batch = f", batch {product.batch_number}" if product.batch_number else ""
        label = EXPIRY_TYPE_LABELS.get(product.expiry_type, "Expiry date")
        rows.append(dict(
            supplier_id=supplier_id, product_id=product.id, expiry_key=expiry_key,
            kind=NotificationKind.EXPIRING_SOON, audience=Permission.STOCK_VIEW,
            title=f"Upcoming expiry: {product.product_name}",
            message=f"{product.product_code}{batch}. {label}: {product.expiry_date:%d %b %Y}.",
        ))
    # Two team members can poll simultaneously. Only the first insert wins.
    insert = pg_insert if db.engine.dialect.name == "postgresql" else sqlite_insert
    statement = insert(SupplierNotification.__table__).on_conflict_do_nothing(
        index_elements=["product_id", "expiry_key"],
    )
    db.session.execute(statement, rows)
    db.session.commit()
