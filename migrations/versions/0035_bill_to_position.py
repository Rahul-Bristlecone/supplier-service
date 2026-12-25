"""customize retailer: which side of the printed invoice Bill To is on

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-02 18:00:00

Additive only: one NOT NULL column with a server default, so existing rows need no backfill and every retailer's
invoices keep printing as before.

- ledger_accounts.bill_to_position: 'Right' (the default: From on the left, then Bill To, then Ship To when shown) or
  'Left' (Bill To on the left, then Ship To when shown, then From on the right). PUT
  api/ledger/accounts/{id}/customization (Ledger › Retailer Balances › Customize Retailer › Printing) sets it, beside
  0029's print_layout and show_ship_to, and the invoice detail sends it for the app's PDF.

The retailer service doesn't read it.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0035'
down_revision = '0034'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    with op.batch_alter_table('ledger_accounts', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('bill_to_position', sa.String(length=5), nullable=False, server_default='Right'))


def downgrade():
    with op.batch_alter_table('ledger_accounts', schema=_schema()) as batch_op:
        batch_op.drop_column('bill_to_position')
