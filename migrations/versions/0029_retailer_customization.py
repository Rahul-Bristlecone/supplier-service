"""customize retailer: how a retailer's invoices print

Revision ID: 0029
Revises: 0028
Create Date: 2026-11-23 22:00:00

Additive only: two NOT NULL columns with server defaults, so existing rows need no backfill.
PUT api/ledger/accounts/{id}/customization (Ledger › Retailer Balances › Customize Retailer › Printing) sets them:

- ledger_accounts.print_layout: the paper the retailer's invoices print on, 'A4' (the default) or 'A5'.
- ledger_accounts.show_ship_to: whether the printed invoice has the Ship To block (true by default).

They are on the ledger account, which every retailer on Retailer Balances has (online or offline), and linking an
offline retailer keeps its account, so the settings carry over. The invoice detail sends them for the app's PDF. The
retailer service doesn't read them.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0029'
down_revision = '0028'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    with op.batch_alter_table('ledger_accounts', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('print_layout', sa.String(length=2), nullable=False, server_default='A4'))
        batch_op.add_column(sa.Column('show_ship_to', sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade():
    with op.batch_alter_table('ledger_accounts', schema=_schema()) as batch_op:
        batch_op.drop_column('show_ship_to')
        batch_op.drop_column('print_layout')
