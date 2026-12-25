"""reorder level: a product is low on stock at or below it

Revision ID: 0020
Revises: 0019
Create Date: 2026-11-19 10:00:00

products.reorder_level: when a product's available stock (on hand less what pending orders reserve) is at or below
this, it is low on stock and the app shows its code in red on orders, invoices and the inventory list, to prompt the
supplier to restock (supplier_service/inventory/service.py:is_low_stock). Existing products get 10.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0020'
down_revision = '0019'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    with op.batch_alter_table('products', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('reorder_level', sa.Integer(), server_default='10', nullable=False))


def downgrade():
    with op.batch_alter_table('products', schema=_schema()) as batch_op:
        batch_op.drop_column('reorder_level')
