"""combo contents: product_contents, what's in each combo product a supplier packs from other products

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-08 18:00:00

Additive only: one new table, no change to an existing one and no backfill (no product is a combo until the supplier
gives it contents).

- product_contents: one row per part of a combo (combo_product_id, part_product_id, quantity in one combo), unique
  per combo and part, indexed by part ("is this product in a combo?"). The supplier packs combos ahead of orders:
  Inventory's Pack Combo takes the parts out of their stock and adds the combo to its own (inventory/combos.py), and
  Unpack puts them back. Orders, invoices and the retailer service's views see a combo as any other product.

Downgrading drops the table: the combos become ordinary products, their stock and its history unchanged.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0040'
down_revision = '0039'
branch_labels = None
depends_on = None


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if _is_postgresql() else None


def upgrade():
    schema = _schema()
    prefix = f"{schema}." if schema else ""
    op.create_table('product_contents',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('combo_product_id', sa.Integer(), nullable=False),
    sa.Column('part_product_id', sa.Integer(), nullable=False),
    sa.Column('quantity', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['combo_product_id'], [f'{prefix}products.id'], name=op.f('fk_product_contents_combo_product_id_products')),
    sa.ForeignKeyConstraint(['part_product_id'], [f'{prefix}products.id'], name=op.f('fk_product_contents_part_product_id_products')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_product_contents')),
    sa.UniqueConstraint('combo_product_id', 'part_product_id', name='uq_product_contents_combo_part'),
    schema=schema,
    )
    op.create_index(op.f('ix_product_contents_part_product_id'), 'product_contents', ['part_product_id'], unique=False, schema=schema)


def downgrade():
    schema = _schema()
    op.drop_index(op.f('ix_product_contents_part_product_id'), table_name='product_contents', schema=schema)
    op.drop_table('product_contents', schema=schema)
