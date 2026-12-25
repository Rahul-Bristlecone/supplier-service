"""HSN codes on categories and invoice lines, and an e-way bill number on invoices

Revision ID: 0030
Revises: 0029
Create Date: 2026-11-26 12:00:00

Additive only: three nullable columns, so existing rows need no backfill (NULL: none).

- categories.hsn_code: the HSN code (GST classification) of the goods in the category, 4 to 8 digits, set in the
  category dialog (Catalogue › Categories); optional. A product is invoiced with its category's code, or the nearest
  parent category's (catalogue/hsn.py).
- invoice_lines.hsn_code: the code the line was invoiced with, kept as its product code and name are. Lines invoiced
  before this migration have none.
- invoices.e_way_bill_number: the consignment's e-way bill number (12 digits), recorded by Generate Invoice, Send
  Invoice or Create Invoice.

The invoice detail sends them for the app's PDF, which prints an HSN Code column and an E-Way Bill No. line. The
retailer service doesn't read them.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0030'
down_revision = '0029'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    with op.batch_alter_table('categories', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('hsn_code', sa.String(length=8), nullable=True))
    with op.batch_alter_table('invoice_lines', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('hsn_code', sa.String(length=8), nullable=True))
    with op.batch_alter_table('invoices', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('e_way_bill_number', sa.String(length=12), nullable=True))


def downgrade():
    with op.batch_alter_table('invoices', schema=_schema()) as batch_op:
        batch_op.drop_column('e_way_bill_number')
    with op.batch_alter_table('invoice_lines', schema=_schema()) as batch_op:
        batch_op.drop_column('hsn_code')
    with op.batch_alter_table('categories', schema=_schema()) as batch_op:
        batch_op.drop_column('hsn_code')
