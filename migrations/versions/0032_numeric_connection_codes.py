"""connection codes: 6 digits, issued again after 30 days

Revision ID: 0032
Revises: 0031
Create Date: 2026-11-30 12:00:00

supplier_connection_codes (supplier_service/retailers/connection_codes.py): new codes are 6 random digits instead of
XXXX-XXXX-XXXX. A million values would run out if codes were never issued twice, so:

- uq_supplier_connection_codes_code (unique on every code ever issued) goes. In its place, the partial unique index
  uq_supplier_connection_codes_open_code keeps codes that are neither used nor replaced from sharing digits, and the
  plain index ix_supplier_connection_codes_code serves the retailer service's lookup (the newest row with a code).
- Every code that is neither used nor replaced is marked replaced now. The live ones are XXXX-XXXX-XXXX, which the
  Retailer Portal no longer accepts, so the supplier's Profile page shows no code until it generates a 6-digit one.

Downgrading drops the two indexes and restores the unique constraint, which fails once two rows share a code.
"""
from datetime import UTC, datetime

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0032'
down_revision = '0031'
branch_labels = None
depends_on = None

_OPEN = 'used_at IS NULL AND replaced_at IS NULL'


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    schema = _schema()
    prefix = f"{schema}." if schema else ""
    # Naive UTC, like every timestamp in the schema (CURRENT_TIMESTAMP would follow the server's time zone).
    now = datetime.now(UTC).replace(tzinfo=None)
    op.execute(
        sa.text(f"UPDATE {prefix}supplier_connection_codes SET replaced_at = :now WHERE {_OPEN}").bindparams(now=now)
    )
    with op.batch_alter_table('supplier_connection_codes', schema=schema) as batch_op:
        batch_op.drop_constraint(batch_op.f('uq_supplier_connection_codes_code'), type_='unique')
        batch_op.create_index(batch_op.f('ix_supplier_connection_codes_code'), ['code'], unique=False)
    # Written by hand: autogenerate skips partial indexes.
    op.create_index(
        'uq_supplier_connection_codes_open_code', 'supplier_connection_codes', ['code'], unique=True, schema=schema,
        postgresql_where=sa.text(_OPEN), sqlite_where=sa.text(_OPEN),
    )


def downgrade():
    schema = _schema()
    op.drop_index('uq_supplier_connection_codes_open_code', table_name='supplier_connection_codes', schema=schema)
    with op.batch_alter_table('supplier_connection_codes', schema=schema) as batch_op:
        batch_op.drop_index(batch_op.f('ix_supplier_connection_codes_code'))
        batch_op.create_unique_constraint(batch_op.f('uq_supplier_connection_codes_code'), ['code'])
