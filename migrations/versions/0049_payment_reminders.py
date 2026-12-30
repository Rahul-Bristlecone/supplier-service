"""Per-retailer payment reminder intervals, disabled by default."""
import sqlalchemy as sa
from alembic import op

revision = "0049"
down_revision = "0048"
branch_labels = depends_on = None


def upgrade():
    schema = "supplier" if op.get_context().dialect.name == "postgresql" else None
    op.add_column("ledger_accounts", sa.Column("payment_reminder_days", sa.Integer(), nullable=False,
                                              server_default="0"), schema=schema)
    op.add_column("ledger_accounts", sa.Column("payment_reminder_since", sa.DateTime(timezone=True)), schema=schema)


def downgrade():
    schema = "supplier" if op.get_context().dialect.name == "postgresql" else None
    if schema:
        op.execute("DROP VIEW IF EXISTS public.retailer_payment_terms")
    op.drop_column("ledger_accounts", "payment_reminder_since", schema=schema)
    op.drop_column("ledger_accounts", "payment_reminder_days", schema=schema)
