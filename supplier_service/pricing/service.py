from decimal import Decimal

from sqlalchemy import and_, case, or_, select

from supplier_service.common.base_model import naive_utcnow
from supplier_service.extensions.database import db
from supplier_service.pricing.models import PriceGroup, ProductPrice
from supplier_service.retailers.models import RetailerPriceGroup


def retailer_price(supplier_id: int, retailer_id: int, product_id: int) -> Decimal | None:
    """The product's current price in the retailer's price group, else in the supplier's Standard group.

    None if neither prices it today. One query: both groups' current prices, the retailer's group's first.
    """
    return db.session.scalar(select(retailer_price_expr(supplier_id, retailer_id, product_id)))


def retailer_price_expr(supplier_id: int, retailer_id: int, product_id):
    """SQL: retailer_price as a scalar subquery. product_id may be a column (Product.id), so a list of products is
    priced in the query that lists them."""
    assigned = (
        select(RetailerPriceGroup.price_group_id)
        .filter_by(supplier_id=supplier_id, retailer_id=retailer_id)
        .limit(1)
        .scalar_subquery()
    )
    return (
        select(ProductPrice.unit_price)
        .where(
            ProductPrice.product_id == product_id,
            or_(ProductPrice.price_group_id == assigned, ProductPrice.price_group_id == standard_group_id(supplier_id)),
            price_in_effect(),
        )
        .order_by(case((ProductPrice.price_group_id == assigned, 0), else_=1))
        .limit(1)
        .scalar_subquery()
    )


def standard_group_id(supplier_id: int):
    """SQL: the id of the supplier's Standard (default) group, whose prices an offline retailer (who has no price group)
    is charged and stock is valued at."""
    return (
        select(PriceGroup.id)
        .where(PriceGroup.supplier_id == supplier_id, PriceGroup.is_default.is_(True))
        .limit(1)
        .scalar_subquery()
    )


def price_in_effect():
    """SQL: the ProductPrice applies today (effective_to is a date, so it counts for that whole day)."""
    now = naive_utcnow()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return and_(
        ProductPrice.effective_from <= now,
        or_(ProductPrice.effective_to.is_(None), ProductPrice.effective_to >= today),
    )


def current_price(product_id, group_id):
    """ON clause for an outer join to ProductPrice: the price of product `product_id` (a column) in group `group_id`
    (an id or a scalar subquery such as standard_group_id) that applies today. A group prices a product at most once
    (uq_price_group_product), so the join adds no rows."""
    return and_(ProductPrice.product_id == product_id, ProductPrice.price_group_id == group_id, price_in_effect())
