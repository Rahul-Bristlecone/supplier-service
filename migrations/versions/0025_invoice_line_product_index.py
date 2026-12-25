"""invoice line product index: invoice_lines (invoice_id, product_id)

Revision ID: 0025
Revises: 0024
Create Date: 2026-11-23 12:00:00

Additive only: one index, no column or constraint changes. The Next up queue's customer record (orders/queue.py
_add_history) sums each invoiced order's items as invoiced, joining each order item to its line on the order's invoice
by invoice and product. Without the pair indexed, a database may look lines up by product alone, across every invoice
that has the product: on SQLite, about 3 s instead of about 25 ms for 40 retailers with 4,000 orders.

The single-column index this extends (ix_invoice_lines_invoice_id) is kept. On PostgreSQL the CREATE INDEX blocks
writes to invoice_lines while it builds (inside the upgrade's transaction): moments at today's data sizes. A table of
millions of rows would want CREATE INDEX CONCURRENTLY instead, outside a transaction.
"""
from alembic import op


# revision identifiers, used by Alembic.
revision = '0025'
down_revision = '0024'
branch_labels = None
depends_on = None

NAME = 'ix_invoice_lines_invoice_id_product_id'


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    op.create_index(NAME, 'invoice_lines', ['invoice_id', 'product_id'], unique=False, schema=_schema())


def downgrade():
    op.drop_index(NAME, table_name='invoice_lines', schema=_schema())
