"""suppliers: the business logo uploaded at registration

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-12 12:00:00

Both columns are NULL for suppliers who registered before logos existed, or without one.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0014'
down_revision = '0013'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    with op.batch_alter_table('suppliers', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('logo', sa.LargeBinary(), nullable=True))
        batch_op.add_column(sa.Column('logo_content_type', sa.String(length=20), nullable=True))


def downgrade():
    with op.batch_alter_table('suppliers', schema=_schema()) as batch_op:
        batch_op.drop_column('logo_content_type')
        batch_op.drop_column('logo')
