"""one-time connection codes: a retailer connects with a code the supplier generated, not the supplier code

Revision ID: 0016
Revises: 0015
Create Date: 2026-11-18 12:00:00

supplier_connection_codes: one row per code a supplier generated (supplier_service/retailers/connection_codes.py).
A code connects one retailer, once, within 24 hours; generating another replaces the unused one. The retailer service
redeems codes, which needs SELECT and UPDATE (used_at, used_by_retailer_id) on the table: the refresh at the end of
`flask db upgrade` (supplier_service/retailers/shared_views.py, GRANTS) grants them, as the retailer service's
sql/02_supplier_access.sql does.

suppliers.supplier_code is unchanged: it stays the supplier's ID on orders and invoices, but no longer connects
anyone. Existing connections are kept.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0016'
down_revision = '0015'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    schema = _schema()
    prefix = f"{schema}." if schema else ""
    op.create_table('supplier_connection_codes',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('supplier_id', sa.Integer(), nullable=False),
    sa.Column('code', sa.String(length=14), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.Column('replaced_at', sa.DateTime(), nullable=True),
    sa.Column('used_at', sa.DateTime(), nullable=True),
    sa.Column('used_by_retailer_id', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['supplier_id'], [f'{prefix}suppliers.id'], name=op.f('fk_supplier_connection_codes_supplier_id_suppliers'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_supplier_connection_codes')),
    sa.UniqueConstraint('code', name=op.f('uq_supplier_connection_codes_code')),
    schema=schema,
    )
    with op.batch_alter_table('supplier_connection_codes', schema=schema) as batch_op:
        batch_op.create_index(batch_op.f('ix_supplier_connection_codes_supplier_id'), ['supplier_id'], unique=False)


def downgrade():
    schema = _schema()
    with op.batch_alter_table('supplier_connection_codes', schema=schema) as batch_op:
        batch_op.drop_index(batch_op.f('ix_supplier_connection_codes_supplier_id'))
    op.drop_table('supplier_connection_codes', schema=schema)
