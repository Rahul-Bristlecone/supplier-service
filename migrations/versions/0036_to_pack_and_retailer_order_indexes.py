"""to-pack and retailer order indexes: the invoices not packed yet, and a retailer's orders by date

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-03 12:00:00

Additive only: two indexes, no column or constraint changes.

- invoices (supplier_id, invoice_date, id) WHERE packed_at IS NULL: the invoices to pack (a Packer's dashboard, which
  asks for them every minute) and Pack Next, oldest first (invoices/packing.py:waiting_to_be_packed and next_for).
  0024's full index on the same columns made them walk every invoice the supplier ever packed. This one holds only
  the invoices no one has finished packing: those waiting or in progress, and those that never will be packed
  (drafts, cancelled and rejected ones, and those the retailer accepted before 0022 added packing, when accepting
  fulfilled the order: their packed_at stayed NULL). The queries keep their other checks, so those are skipped as
  before; only the packed ones are no longer read.
- orders (retailer_id, order_date, id): a retailer's orders, newest first. The retailer service's Orders list reads
  them this way on every page (the table is this service's, so its index is declared here).

The single-column indexes these extend (ix_invoices_supplier_id, ix_orders_retailer_id) and 0024's
ix_invoices_supplier_id_invoice_date (the invoice list) are kept. On PostgreSQL each CREATE INDEX blocks writes to its
table while it builds (inside the upgrade's transaction): moments at today's data sizes. Tables of millions of rows
would want CREATE INDEX CONCURRENTLY instead, outside a transaction.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0036'
down_revision = '0035'
branch_labels = None
depends_on = None

TO_PACK = 'ix_invoices_supplier_id_invoice_date_unpacked'
RETAILER_ORDERS = 'ix_orders_retailer_id_order_date'
UNPACKED = 'packed_at IS NULL'


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    schema = _schema()
    op.create_index(
        TO_PACK, 'invoices', ['supplier_id', 'invoice_date', 'id'], unique=False, schema=schema,
        postgresql_where=sa.text(UNPACKED), sqlite_where=sa.text(UNPACKED),
    )
    op.create_index(RETAILER_ORDERS, 'orders', ['retailer_id', 'order_date', 'id'], unique=False, schema=schema)


def downgrade():
    schema = _schema()
    op.drop_index(RETAILER_ORDERS, table_name='orders', schema=schema)
    op.drop_index(TO_PACK, table_name='invoices', schema=schema)
