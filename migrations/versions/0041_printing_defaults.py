"""customize retailer: new retailers print on A5, without Ship To, with Bill To on the left

Revision ID: 0041
Revises: 0040
Create Date: 2026-12-10 12:00:00

Changes only the three columns' server defaults; no row is touched, so every retailer already in the ledger keeps
printing as before (their settings can't be told apart from a choice made in Customize Retailer).

- ledger_accounts.print_layout: 'A5' (was 'A4', migration 0029).
- ledger_accounts.show_ship_to: false (was true, migration 0029).
- ledger_accounts.bill_to_position: 'Left' (was 'Right', migration 0035).

Downgrading puts the old defaults back, again without touching a row.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0041'
down_revision = '0040'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def _defaults(layout: str, ship_to, bill_to: str) -> None:
    with op.batch_alter_table('ledger_accounts', schema=_schema()) as batch_op:
        batch_op.alter_column('print_layout', existing_type=sa.String(length=2), existing_nullable=False,
                              server_default=layout)
        batch_op.alter_column('show_ship_to', existing_type=sa.Boolean(), existing_nullable=False,
                              server_default=ship_to)
        batch_op.alter_column('bill_to_position', existing_type=sa.String(length=5), existing_nullable=False,
                              server_default=bill_to)


def upgrade():
    _defaults('A5', sa.false(), 'Left')


def downgrade():
    _defaults('A4', sa.true(), 'Right')
