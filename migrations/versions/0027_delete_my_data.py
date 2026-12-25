"""delete my data: when a supplier was closed, or a user deleted, by Delete My Data

Revision ID: 0027
Revises: 0026
Create Date: 2026-11-23 18:00:00

Additive only: two nullable columns, no table, index or constraint changes. POST api/supplier/profile/delete
(supplier_service/deletion/service.py) sets them:

- suppliers.deleted_at: when the owner closed the business (naive UTC). A closed supplier is deactivated and keeps
  only what its tax records name it by.
- supplier_users.deleted_at: when the user deleted their data (naive UTC), the owner included when the business
  closes. The row stays, anonymised, because past records point at it.

Existing rows get NULL: nobody has deleted anything yet.

The two views the retailer service reads change for closed suppliers. public.retailer_supplier_directory keeps them,
because retailers' orders and invoices name the seller through it, but gives NULL for their contact_email and
contact_phone (cast to the columns' types, which a replaced view must keep). public.retailer_products joins
supplier.suppliers to drop a closed supplier's products. The views' columns don't change. Where a view exists it is
replaced in place, which keeps its grants; where it doesn't, the
refresh at the end of `flask db upgrade` (supplier_service/retailers/shared_views.py, which has the same definitions)
creates and grants it. The downgrade puts the 0026 definitions back first, so that no view depends on the column it
drops.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0027'
down_revision = '0026'
branch_labels = None
depends_on = None


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if _is_postgresql() else None


# The views as shared_views.py defines them at this revision (new) and before it (old). Frozen copies: a later
# change to shared_views.py doesn't change what this migration did.
_DIRECTORY_COLUMNS = """
SELECT s.id           AS supplier_id,
       s.supplier_code AS supplier_code,
       s.company_name AS supplier_name,
{contacts}
       s.city         AS city,
       s.is_active    AS is_active,
       s.address      AS address,
       s.state        AS state,
       s.postal_code  AS postal_code,
       s.country      AS country,
       s.gst_number   AS gst_number
FROM supplier.suppliers s
WHERE s.email_verified_at IS NOT NULL
"""
_DIRECTORY = _DIRECTORY_COLUMNS.format(contacts="""\
       s.email        AS contact_email,
       s.phone        AS contact_phone,""")
_DIRECTORY_NEW = _DIRECTORY_COLUMNS.format(contacts="""\
       CAST(CASE WHEN s.deleted_at IS NULL THEN s.email END AS VARCHAR(255)) AS contact_email,
       CAST(CASE WHEN s.deleted_at IS NULL THEN s.phone END AS VARCHAR(50))  AS contact_phone,""")

_PRODUCTS_SELECT = """
SELECT sc.retailer_id    AS retailer_id,
       p.id              AS product_id,
       p.supplier_id     AS supplier_id,
       p.product_code    AS product_code,
       p.product_name    AS product_name,
       p.description     AS description,
       c.category_name   AS category_name,
       p.unit_of_measure AS unit_of_measure,
       pp.unit_price     AS price,
       COALESCE(i.available_quantity, 0) AS available_qty,
       p.image_filename  AS image_filename,
       (p.is_active AND COALESCE(c.is_active, TRUE) AND sc.status = 'Active') AS is_active
FROM retailer.supplier_connections sc
"""
_PRODUCTS_JOINS = """JOIN supplier.products p ON p.supplier_id = sc.supplier_id
LEFT JOIN supplier.retailer_price_groups rpg
       ON rpg.supplier_id = sc.supplier_id AND rpg.retailer_id = sc.retailer_id
LEFT JOIN supplier.categories c ON c.id = p.category_id
LEFT JOIN supplier.inventory i ON i.product_id = p.id
LEFT JOIN supplier.product_prices pp
       ON pp.price_group_id = COALESCE(
              rpg.price_group_id,
              (SELECT g.id FROM supplier.price_groups g
               WHERE g.supplier_id = sc.supplier_id AND g.is_default LIMIT 1))
      AND pp.product_id = p.id
      AND pp.effective_from <= (now() AT TIME ZONE 'UTC')
      AND (pp.effective_to IS NULL OR pp.effective_to >= date_trunc('day', (now() AT TIME ZONE 'UTC')))
"""
_PRODUCTS = _PRODUCTS_SELECT + _PRODUCTS_JOINS
_PRODUCTS_NEW = (
    _PRODUCTS_SELECT + "JOIN supplier.suppliers s ON s.id = sc.supplier_id\n" + _PRODUCTS_JOINS
    + "WHERE s.deleted_at IS NULL\n"
)


def _replace_views(directory: str, products: str) -> None:
    """Each view only where it exists (they belong to the shared PostgreSQL deployment, not this service's tests)."""
    if not _is_postgresql():
        return
    for name, body in (("public.retailer_supplier_directory", directory), ("public.retailer_products", products)):
        op.execute(
            "DO $migration$ BEGIN "
            f"IF to_regclass('{name}') IS NOT NULL THEN "
            f"EXECUTE $view$CREATE OR REPLACE VIEW {name} AS {body}$view$; "
            "END IF; END $migration$"
        )


def upgrade():
    with op.batch_alter_table('suppliers', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('deleted_at', sa.DateTime(), nullable=True))
    with op.batch_alter_table('supplier_users', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('deleted_at', sa.DateTime(), nullable=True))
    _replace_views(_DIRECTORY_NEW, _PRODUCTS_NEW)


def downgrade():
    # First, so no view depends on the column being dropped.
    _replace_views(_DIRECTORY, _PRODUCTS)
    with op.batch_alter_table('supplier_users', schema=_schema()) as batch_op:
        batch_op.drop_column('deleted_at')
    with op.batch_alter_table('suppliers', schema=_schema()) as batch_op:
        batch_op.drop_column('deleted_at')
