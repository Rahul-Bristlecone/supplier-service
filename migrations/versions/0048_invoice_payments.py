"""Opt-in payment allocation for retailer ledgers."""
import sqlalchemy as sa
from alembic import op

revision = "0048"
down_revision = "0047"
branch_labels = depends_on = None


def upgrade():
    schema = "supplier" if op.get_context().dialect.name == "postgresql" else None
    op.add_column("ledger_accounts", sa.Column("per_invoice_payments", sa.Boolean(), nullable=False,
                                              server_default=sa.false()), schema=schema)
    with op.batch_alter_table("ledger_entries", schema=schema) as batch:
        for column, table in (("payment_invoice_id", "invoices"), ("payment_order_id", "ledger_entries")):
            batch.add_column(sa.Column(column, sa.Integer(), nullable=True))
            batch.create_foreign_key("fk_ledger_entries_" + column, table, [column], ["id"], referent_schema=schema)
            batch.create_index("ix_ledger_entries_" + column, [column])


def downgrade():
    schema = "supplier" if op.get_context().dialect.name == "postgresql" else None
    with op.batch_alter_table("ledger_entries", schema=schema) as batch:
        for column in ("payment_invoice_id", "payment_order_id"):
            batch.drop_index("ix_ledger_entries_" + column)
            batch.drop_constraint("fk_ledger_entries_" + column, type_="foreignkey")
            batch.drop_column(column)
    op.drop_column("ledger_accounts", "per_invoice_payments", schema=schema)
