"""users: the Salesman role and its circle (supplier_users.circle_id)

Revision ID: 0033
Revises: 0032
Create Date: 2026-11-30 15:00:00

Additive only: one nullable column, so existing rows need no backfill (NULL: no circle, as every role but Salesman).

- supplier_users.circle_id: a Salesman's circle, chosen by the owner on the Users page. The Salesman sees only the
  ledger of that circle's retailers and records their payments (auth/roles.py). The foreign key refuses deleting a
  circle a user still has; circles/service.py says so first, by name.

The role itself is a value of supplier_users.role (a string), so it needs no schema change. The retailer service
doesn't read this table.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0033'
down_revision = '0032'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    with op.batch_alter_table('supplier_users', schema=_schema()) as batch_op:
        batch_op.add_column(sa.Column('circle_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_supplier_users_circle_id'), ['circle_id'], unique=False)
        batch_op.create_foreign_key(
            batch_op.f('fk_supplier_users_circle_id_circles'), 'circles', ['circle_id'], ['id'],
            referent_schema=_schema(),
        )


def downgrade():
    # Code from before this revision doesn't know the Salesman role, so a Salesman left after it is allowed nothing.
    # Give them another role on the Users page before downgrading.
    with op.batch_alter_table('supplier_users', schema=_schema()) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_supplier_users_circle_id_circles'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_supplier_users_circle_id'))
        batch_op.drop_column('circle_id')
