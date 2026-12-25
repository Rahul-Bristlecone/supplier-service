"""product batch and expiry: an optional batch number, expiry type and expiry date on products

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-07 18:00:00

Additive only: three nullable columns on products, no backfill (existing products have no batch and no expiry).

- batch_number (64): the batch (lot) the product's stock is from, as the supplier types it.
- expiry_type (16): what expiry_date means: BestBefore, UseBy or ExpiryDate (catalogue/schemas.py EXPIRY_TYPES).
- expiry_date: the date. The service sets the type and the date together or not at all (ProductRequest).

On PostgreSQL adding a nullable column without a default only changes the catalogue: no table rewrite. Downgrading
drops the three columns.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0038'
down_revision = '0037'
branch_labels = None
depends_on = None


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if _is_postgresql() else None


def upgrade():
    with op.batch_alter_table('products', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('batch_number', sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column('expiry_type', sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column('expiry_date', sa.Date(), nullable=True))


def downgrade():
    with op.batch_alter_table('products', schema=_schema()) as batch_op:
        batch_op.drop_column('expiry_date')
        batch_op.drop_column('expiry_type')
        batch_op.drop_column('batch_number')
