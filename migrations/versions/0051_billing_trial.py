"""Start existing verified accounts at rollout. Pending registrations start on verification."""
import sqlalchemy as sa
from alembic import op

revision = "0051"
down_revision = "0050"
branch_labels = depends_on = None


def upgrade():
    schema = "supplier" if op.get_context().dialect.name == "postgresql" else None
    op.add_column("suppliers", sa.Column("billing_started_at", sa.DateTime(timezone=True)), schema=schema)
    accounts = sa.table("suppliers", sa.column("billing_started_at"), sa.column("email_verified_at"), schema=schema)
    op.execute(accounts.update().where(accounts.c.email_verified_at.is_not(None)).values(billing_started_at=sa.func.now()))


def downgrade():
    schema = "supplier" if op.get_context().dialect.name == "postgresql" else None
    op.drop_column("suppliers", "billing_started_at", schema=schema)
