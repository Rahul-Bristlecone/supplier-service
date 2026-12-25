"""registration consent: the privacy policy accepted, and the marketing opt-in, on suppliers

Revision ID: 0026
Revises: 0025
Create Date: 2026-11-23 15:00:00

Additive only: three columns on suppliers, no table, index or constraint changes. Registration now requires the
version of the GodaamPe Privacy Policy the person accepted in the app, and may say whether they want promotional
offers and new product launches (supplier_service/auth/schemas.py RegisterRequest):

- privacy_policy_version: the version accepted (up to 32 characters, e.g. "2026-11-23").
- privacy_policy_accepted_at: when the service recorded it (naive UTC, like the table's other timestamps).
- marketing_opt_in: false unless the person ticked the box.

Suppliers registered before this keep NULL, NULL and false (the server default fills the existing rows). The views
and grants the retailer service reads (supplier_service/retailers/shared_views.py) don't include the new columns.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0026'
down_revision = '0025'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    with op.batch_alter_table('suppliers', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('privacy_policy_version', sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column('privacy_policy_accepted_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('marketing_opt_in', sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade():
    with op.batch_alter_table('suppliers', schema=_schema()) as batch_op:
        batch_op.drop_column('marketing_opt_in')
        batch_op.drop_column('privacy_policy_accepted_at')
        batch_op.drop_column('privacy_policy_version')
