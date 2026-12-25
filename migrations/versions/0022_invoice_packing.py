"""invoice packing: who packed an invoice's goods, and when

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-19 18:00:00

invoices.packed_by_user_id and invoices.packed_at: set once, when a Packer (or an Owner or Manager) finishes packing a
Sent invoice (supplier_service/invoices/packing.py; 0023 adds who started and when). Existing invoices aren't packed.
The retailer service doesn't read them.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0022'
down_revision = '0021'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    schema = _schema()
    with op.batch_alter_table('invoices', schema=schema) as batch_op:
        batch_op.add_column(sa.Column('packed_by_user_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('packed_at', sa.DateTime(), nullable=True))
        batch_op.create_index(batch_op.f('ix_invoices_packed_by_user_id'), ['packed_by_user_id'], unique=False)
        batch_op.create_foreign_key(
            batch_op.f('fk_invoices_packed_by_user_id_supplier_users'), 'supplier_users', ['packed_by_user_id'], ['id'],
            referent_schema=schema,
        )


def downgrade():
    with op.batch_alter_table('invoices', schema=_schema()) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_invoices_packed_by_user_id_supplier_users'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_invoices_packed_by_user_id'))
        batch_op.drop_column('packed_at')
        batch_op.drop_column('packed_by_user_id')
