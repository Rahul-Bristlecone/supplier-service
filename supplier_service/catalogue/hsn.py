"""HSN codes (the GST classification of goods) belong to categories, not products.

A product is invoiced with its category's HSN code; when its category has none, with the nearest parent category's that
has one; and with none when no category up the tree has one (or it has no category). Each invoice line keeps the code
it was invoiced with (invoice_lines.hsn_code), so changing a category later doesn't change invoices already made.
"""

from sqlalchemy import select

from supplier_service.catalogue.models import Category
from supplier_service.extensions.database import db


def invoiced_hsn_codes(supplier_id: int) -> dict[int, str]:
    """The HSN code each of the supplier's categories gives its products, by category id: its own, else its nearest
    parent's. Categories with none up the tree are left out. One query."""
    tree = {
        category_id: (parent_id, code)
        for category_id, parent_id, code in db.session.execute(
            select(Category.id, Category.parent_category_id, Category.hsn_code).where(Category.supplier_id == supplier_id)
        )
    }
    codes: dict[int, str] = {}
    for category_id in tree:
        seen: set[int] = set()
        node = category_id
        while node in tree and node not in seen:  # `seen` guards against a loop, which the API never makes
            seen.add(node)
            parent_id, code = tree[node]
            if code:
                codes[category_id] = code
                break
            node = parent_id
    return codes
