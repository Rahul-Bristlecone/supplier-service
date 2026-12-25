"""Deduplicate expiry alerts across concurrent polls and index the supplier's expiry window."""
from alembic import op
import sqlalchemy as sa

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


def _schema():
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    op.add_column("supplier_notifications", sa.Column("expiry_key", sa.String(75)), schema=_schema())
    op.create_index("uq_notification_product_expiry", "supplier_notifications",
                    ["product_id", "expiry_key"], unique=True, schema=_schema())
    op.create_index("ix_products_supplier_expiry", "products", ["supplier_id", "expiry_date"], schema=_schema())


def downgrade():
    op.drop_index("ix_products_supplier_expiry", table_name="products", schema=_schema())
    op.drop_index("uq_notification_product_expiry", table_name="supplier_notifications", schema=_schema())
    op.drop_column("supplier_notifications", "expiry_key", schema=_schema())
