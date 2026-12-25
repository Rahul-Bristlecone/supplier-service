"""Clear All on the Notifications page: each user's cleared marker

Revision ID: 0043
Revises: 0042
Create Date: 2026-12-10 20:00:00

Additive only (notifications/service.py has the rules):

- supplier_users.notifications_cleared_at (timestamp, nullable): the user's cleared marker. GET api/notifications lists
  only the notifications after it; NULL (every user there is) means nothing cleared, so the list is as before. POST
  api/notifications/clear moves it forward, for that user only.

Downgrading drops the column.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0043'
down_revision = '0042'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    with op.batch_alter_table('supplier_users', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('notifications_cleared_at', sa.DateTime(), nullable=True))


def downgrade():
    with op.batch_alter_table('supplier_users', schema=_schema()) as batch_op:
        batch_op.drop_column('notifications_cleared_at')
