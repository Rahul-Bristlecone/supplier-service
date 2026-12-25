"""offline invoices: the supplier invoices an offline retailer's order from the ledger

Revision ID: 0018
Revises: 0017
Create Date: 2026-11-18 18:00:00

invoices: an invoice is now for a retailer's order (order_id and retailer_id, as before) or for an offline retailer's
ledger account (ledger_account_id, no order). order_id and retailer_id become nullable; the check constraint
ck_invoices_online_or_offline keeps every row one or the other. cancelled_at and cancel_reason record a cancelled
offline invoice (supplier_service/ledger/offline_invoices.py). New statuses Issued and Cancelled are plain values.

ledger_entries.invoice_id: the OfflineOrder entry an offline invoice recorded (at most one per invoice).

The retailer service reads invoices by retailer and order, so offline invoices never reach it; its grants don't
change.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0018'
down_revision = '0017'
branch_labels = None
depends_on = None

ONLINE_OR_OFFLINE = (
    "(order_id IS NOT NULL AND retailer_id IS NOT NULL AND ledger_account_id IS NULL)"
    " OR (order_id IS NULL AND retailer_id IS NULL AND ledger_account_id IS NOT NULL)"
)


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    schema = _schema()
    with op.batch_alter_table('invoices', schema=schema) as batch_op:
        batch_op.add_column(sa.Column('ledger_account_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('cancelled_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('cancel_reason', sa.Text(), nullable=True))
        batch_op.alter_column('order_id', existing_type=sa.Integer(), nullable=True)
        batch_op.alter_column('retailer_id', existing_type=sa.Integer(), nullable=True)
        batch_op.create_index(batch_op.f('ix_invoices_ledger_account_id'), ['ledger_account_id'], unique=False)
        batch_op.create_foreign_key(
            batch_op.f('fk_invoices_ledger_account_id_ledger_accounts'), 'ledger_accounts', ['ledger_account_id'], ['id'],
            referent_schema=schema,
        )
        batch_op.create_check_constraint(op.f('ck_invoices_online_or_offline'), ONLINE_OR_OFFLINE)

    with op.batch_alter_table('ledger_entries', schema=schema) as batch_op:
        batch_op.add_column(sa.Column('invoice_id', sa.Integer(), nullable=True))
        batch_op.create_unique_constraint(batch_op.f('uq_ledger_entries_invoice_id'), ['invoice_id'])
        batch_op.create_foreign_key(
            batch_op.f('fk_ledger_entries_invoice_id_invoices'), 'invoices', ['invoice_id'], ['id'], referent_schema=schema,
        )


def downgrade():
    schema = _schema()
    prefix = f"{schema}." if schema else ""
    # Offline invoices can't exist before this revision. Their ledger entries stay, as plain offline orders for the
    # same amounts; their stock movements stay too.
    with op.batch_alter_table('ledger_entries', schema=schema) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_ledger_entries_invoice_id_invoices'), type_='foreignkey')
        batch_op.drop_constraint(batch_op.f('uq_ledger_entries_invoice_id'), type_='unique')
        batch_op.drop_column('invoice_id')
    op.execute(
        f"DELETE FROM {prefix}invoice_lines WHERE invoice_id IN "
        f"(SELECT id FROM {prefix}invoices WHERE ledger_account_id IS NOT NULL)"
    )
    op.execute(f"DELETE FROM {prefix}invoices WHERE ledger_account_id IS NOT NULL")

    with op.batch_alter_table('invoices', schema=schema) as batch_op:
        batch_op.drop_constraint(op.f('ck_invoices_online_or_offline'), type_='check')
        batch_op.drop_constraint(batch_op.f('fk_invoices_ledger_account_id_ledger_accounts'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_invoices_ledger_account_id'))
        batch_op.alter_column('retailer_id', existing_type=sa.Integer(), nullable=False)
        batch_op.alter_column('order_id', existing_type=sa.Integer(), nullable=False)
        batch_op.drop_column('cancel_reason')
        batch_op.drop_column('cancelled_at')
        batch_op.drop_column('ledger_account_id')
