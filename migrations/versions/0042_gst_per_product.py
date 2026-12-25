"""GST per product: a GST rate on each product, the rate on each invoice line, and CGST / SGST / IGST on invoices

Revision ID: 0042
Revises: 0041
Create Date: 2026-12-10 18:00:00

Additive only (invoices/gst.py has the rules):

- products.gst_rate (numeric 5,2, not null, default 18): the product's GST rate, a percentage. Every product already
  in the catalogue gets 18, the rate every invoice was charged at until now (GST_RATE).
- invoice_lines.gst_rate (numeric 5,2, nullable): the rate the line was taxed at. NULL on the lines already invoiced:
  their invoice was taxed at one rate, which it still reports (invoices/service.py:tax_rate).
- invoices.interstate (boolean, nullable): IGST (true) or CGST + SGST (false). NULL on the invoices already raised:
  their GST stays one amount (tax_amount), printed as before.
- invoices.cgst_amount, sgst_amount, igst_amount (numeric 12,2, not null, default 0): the split. 0 on the invoices
  already raised.

No row is rewritten: on PostgreSQL a column added with a constant default only changes the catalogue. Downgrading
drops the six columns.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0042'
down_revision = '0041'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    with op.batch_alter_table('products', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('gst_rate', sa.Numeric(precision=5, scale=2), nullable=False, server_default='18'))
    with op.batch_alter_table('invoice_lines', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('gst_rate', sa.Numeric(precision=5, scale=2), nullable=True))
    with op.batch_alter_table('invoices', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('interstate', sa.Boolean(), nullable=True))
        for column in ('cgst_amount', 'sgst_amount', 'igst_amount'):
            batch_op.add_column(sa.Column(column, sa.Numeric(precision=12, scale=2), nullable=False, server_default='0'))


def downgrade():
    with op.batch_alter_table('invoices', schema=_schema()) as batch_op:
        for column in ('igst_amount', 'sgst_amount', 'cgst_amount', 'interstate'):
            batch_op.drop_column(column)
    with op.batch_alter_table('invoice_lines', schema=_schema()) as batch_op:
        batch_op.drop_column('gst_rate')
    with op.batch_alter_table('products', schema=_schema()) as batch_op:
        batch_op.drop_column('gst_rate')
