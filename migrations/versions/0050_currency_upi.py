"""Default trading currency and optional owner-managed UPI payee."""
import sqlalchemy as sa
from alembic import op

revision = "0050"
down_revision = "0049"
branch_labels = depends_on = None


def upgrade():
    schema = "supplier" if op.get_context().dialect.name == "postgresql" else None
    op.add_column("suppliers", sa.Column("trading_currency", sa.String(3), nullable=False, server_default="INR"), schema=schema)
    op.add_column("suppliers", sa.Column("upi_id", sa.String(129)), schema=schema)
    op.add_column("suppliers", sa.Column("upi_merchant_name", sa.String(30)), schema=schema)


def downgrade():
    schema = "supplier" if op.get_context().dialect.name == "postgresql" else None
    for name in ("upi_merchant_name", "upi_id", "trading_currency"):
        op.drop_column("suppliers", name, schema=schema)
