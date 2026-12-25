"""packing reservations: who started packing an invoice, and when

Revision ID: 0023
Revises: 0022
Create Date: 2026-11-19 21:00:00

invoices.packing_by_user_id and invoices.packing_started_at (supplier_service/invoices/packing.py): Start Packing
reserves a Sent invoice for whoever pressed it (for 2 hours); Finish Packing then sets packed_by_user_id and packed_at
(0022). After packing they keep the start of the packing that finished. Invoices packed before this revision get
their packer and packing time as both. The retailer service doesn't read them.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0023'
down_revision = '0022'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    schema = _schema()
    with op.batch_alter_table('invoices', schema=schema) as batch_op:
        batch_op.add_column(sa.Column('packing_by_user_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('packing_started_at', sa.DateTime(), nullable=True))
        batch_op.create_index(batch_op.f('ix_invoices_packing_by_user_id'), ['packing_by_user_id'], unique=False)
        batch_op.create_foreign_key(
            batch_op.f('fk_invoices_packing_by_user_id_supplier_users'), 'supplier_users', ['packing_by_user_id'], ['id'],
            referent_schema=schema,
        )
    table = f"{schema}.invoices" if schema else "invoices"
    op.execute(
        f"UPDATE {table} SET packing_by_user_id = packed_by_user_id, packing_started_at = packed_at "
        "WHERE packed_at IS NOT NULL"
    )


def downgrade():
    # Packing already finished stays recorded (0022's columns); reservations in progress are dropped.
    with op.batch_alter_table('invoices', schema=_schema()) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_invoices_packing_by_user_id_supplier_users'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_invoices_packing_by_user_id'))
        batch_op.drop_column('packing_started_at')
        batch_op.drop_column('packing_by_user_id')
