"""ledger accounts: the supplier's own account number for a retailer (A/C No.)

Revision ID: 0031
Revises: 0030
Create Date: 2026-11-26 18:00:00

Additive only: one nullable column, so existing rows need no backfill (NULL: none).

- ledger_accounts.account_no: the retailer's account number in the supplier's ledger book, up to 20 characters,
  entered in Add Retailer or Edit Retailer (Ledger › Retailer Balances) for an offline retailer; optional. It is unique
  per supplier, ignoring case (checked by the API, like an offline retailer's name). Linking an offline retailer keeps
  its account, so the number carries over. Retailer Balances shows it in an A/C No. column and its search matches it.

The retailer service doesn't read it.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0031'
down_revision = '0030'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    with op.batch_alter_table('ledger_accounts', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('account_no', sa.String(length=20), nullable=True))


def downgrade():
    with op.batch_alter_table('ledger_accounts', schema=_schema()) as batch_op:
        batch_op.drop_column('account_no')
