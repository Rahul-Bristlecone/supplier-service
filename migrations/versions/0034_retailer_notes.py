"""notes: the supplier's dated notes about its retailers (the app's Notes page)

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-02 12:00:00

Additive only: one new table, so nothing existing changes.

- retailer_notes: one row per note (supplier_service/notes/routes.py). A note is on a retailer's ledger account, online
  or offline, so it belongs to the supplier through the account. created_at is when it was added, edited_at when it
  was last edited (null until it is). Linking an offline retailer moves the notes of the online account it replaces
  (ledger/routes.py:link_account); closing the business deletes them (deletion/service.py).

The retailer service doesn't read this table: notes are the supplier's own.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0034'
down_revision = '0033'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    schema = _schema()
    prefix = f"{schema}." if schema else ""
    op.create_table('retailer_notes',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('account_id', sa.Integer(), nullable=False),
    sa.Column('description', sa.Text(), nullable=False),
    sa.Column('edited_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['account_id'], [f'{prefix}ledger_accounts.id'], name=op.f('fk_retailer_notes_account_id_ledger_accounts')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_retailer_notes')),
    schema=schema,
    )
    with op.batch_alter_table('retailer_notes', schema=schema) as batch_op:
        batch_op.create_index(batch_op.f('ix_retailer_notes_account_id'), ['account_id'], unique=False)


def downgrade():
    schema = _schema()
    with op.batch_alter_table('retailer_notes', schema=schema) as batch_op:
        batch_op.drop_index(batch_op.f('ix_retailer_notes_account_id'))
    op.drop_table('retailer_notes', schema=schema)
