"""query indexes: composite indexes for the busiest lists' filter and sort

Revision ID: 0024
Revises: 0023
Create Date: 2026-11-20 12:00:00

Additive only: six indexes, no column or constraint changes. Each pairs the column a hot query filters on with the
one it sorts or ranges on, so the database reads the rows in order instead of sorting all of a supplier's:

- orders (supplier_id, order_date, id): the order list, newest first.
- orders (supplier_id, status, order_date): pending orders (the dashboard's count, the Next up queue, the status filter).
- invoices (supplier_id, invoice_date, id): the invoice list, the invoices to pack and Pack Next.
- invoices (retailer_id, invoice_date): a retailer's invoices by date (the ledger's statement and balances; the
  retailer service lists a retailer's invoices this way too).
- ledger_entries (account_id, entry_date): statements, the payments list, balances up to a day.
- inventory_transactions (product_id, created_at): a product's stock history.

The single-column indexes these extend (ix_orders_supplier_id, ix_invoices_retailer_id, ...) are kept. On PostgreSQL
each CREATE INDEX blocks writes to its table while it builds (inside the upgrade's transaction): moments at today's
data sizes. Tables of millions of rows would want CREATE INDEX CONCURRENTLY instead, outside a transaction.
"""
from alembic import op


# revision identifiers, used by Alembic.
revision = '0024'
down_revision = '0023'
branch_labels = None
depends_on = None

INDEXES = (
    ('ix_orders_supplier_id_order_date', 'orders', ['supplier_id', 'order_date', 'id']),
    ('ix_orders_supplier_id_status', 'orders', ['supplier_id', 'status', 'order_date']),
    ('ix_invoices_supplier_id_invoice_date', 'invoices', ['supplier_id', 'invoice_date', 'id']),
    ('ix_invoices_retailer_id_invoice_date', 'invoices', ['retailer_id', 'invoice_date']),
    ('ix_ledger_entries_account_id_entry_date', 'ledger_entries', ['account_id', 'entry_date']),
    ('ix_inventory_transactions_product_id_created_at', 'inventory_transactions', ['product_id', 'created_at']),
)


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    schema = _schema()
    for name, table, columns in INDEXES:
        op.create_index(name, table, columns, unique=False, schema=schema)


def downgrade():
    schema = _schema()
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table, schema=schema)
