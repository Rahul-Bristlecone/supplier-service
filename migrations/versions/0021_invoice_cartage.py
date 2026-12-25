"""cartage: delivery charged on an invoice, with GST

Revision ID: 0021
Revises: 0020
Create Date: 2026-11-19 12:00:00

invoices.cartage: what the supplier charges for delivery on the invoice (0 for existing invoices). GST applies to it
too: tax_amount is on subtotal + cartage and grand_total = subtotal + cartage + tax_amount
(supplier_service/invoices/service.py:invoice_totals). The retailer service reads it for the retailer's invoice; its
grants (SELECT on supplier.invoices) already cover the new column.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0021'
down_revision = '0020'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    with op.batch_alter_table('invoices', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('cartage', sa.Numeric(precision=12, scale=2), server_default='0', nullable=False))


def downgrade():
    # The totals already include any cartage; going back keeps them and drops only the breakdown.
    with op.batch_alter_table('invoices', schema=_schema()) as batch_op:
        batch_op.drop_column('cartage')
