"""send an invoice to a packer: the Packer an offline invoice was sent to when it was created

Revision ID: 0028
Revises: 0027
Create Date: 2026-11-23 20:00:00

Additive only: one nullable column, its index and its foreign key. invoices.sent_to_packer_id is the Packer that Create
Invoice (POST api/ledger/accounts/{id}/invoices with packerId) sent the invoice to: while it waits to be packed, only
that Packer, the Owner and Managers see it (supplier_service/invoices/packing.py:open_to). NULL, as for every existing
invoice and every invoice for a retailer's order, means any packer can pack it. The retailer service doesn't read it.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0028'
down_revision = '0027'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    schema = _schema()
    with op.batch_alter_table('invoices', schema=schema) as batch_op:
        batch_op.add_column(sa.Column('sent_to_packer_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_invoices_sent_to_packer_id'), ['sent_to_packer_id'], unique=False)
        batch_op.create_foreign_key(
            batch_op.f('fk_invoices_sent_to_packer_id_supplier_users'), 'supplier_users', ['sent_to_packer_id'], ['id'],
            referent_schema=schema,
        )


def downgrade():
    with op.batch_alter_table('invoices', schema=_schema()) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_invoices_sent_to_packer_id_supplier_users'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_invoices_sent_to_packer_id'))
        batch_op.drop_column('sent_to_packer_id')
