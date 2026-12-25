"""payment notifications: supplier_notifications.ledger_entry_id, for a Salesman's payment

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-08 12:00:00

Additive only: one nullable column on supplier_notifications, with a foreign key to ledger_entries, no backfill (the
rows there tell of orders, invoices and products).

- ledger_entry_id: the payment a payment_recorded row tells of (a Salesman recorded it; the Owner and Managers are
  told: notifications/service.py:payment_by_salesman). The app opens the entry's account.

On PostgreSQL adding a nullable column without a default only changes the catalogue: no table rewrite. The retailer
service's inserts (order_placed, invoice_accepted) name their columns and leave this one null. Downgrading drops the
column.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0039'
down_revision = '0038'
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
    with op.batch_alter_table('supplier_notifications', schema=schema) as batch_op:
        batch_op.add_column(sa.Column('ledger_entry_id', sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            batch_op.f('fk_supplier_notifications_ledger_entry_id_ledger_entries'),
            'ledger_entries', ['ledger_entry_id'], ['id'], referent_schema=schema,
        )


def downgrade():
    with op.batch_alter_table('supplier_notifications', schema=_schema()) as batch_op:
        batch_op.drop_constraint(
            batch_op.f('fk_supplier_notifications_ledger_entry_id_ledger_entries'), type_='foreignkey',
        )
        batch_op.drop_column('ledger_entry_id')
