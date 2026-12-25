"""suppliers verify their email address; emailed codes for that and for password resets

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-13 12:00:00

suppliers.email_verified_at: when the supplier proved its email address with an emailed code, NULL while the
registration is pending (such a supplier can't sign in). Suppliers registered before this are treated as verified:
the column is backfilled with their registration time (or now, where that is missing).

supplier_email_codes: the live code per (supplier, purpose), "verify" or "reset" (supplier_service/auth/email_codes.py),
deleted with its supplier.

public.retailer_supplier_directory now lists verified suppliers only, with the same columns. Where the view exists it
is replaced in place, which keeps its grants; where it doesn't, the refresh at the end of `flask db upgrade`
(supplier_service/retailers/shared_views.py, which has the same definition) creates and grants it.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0015'
down_revision = '0014'
branch_labels = None
depends_on = None


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if _is_postgresql() else None


# public.retailer_supplier_directory as shared_views.py defined it before this revision; upgrade() adds the WHERE.
_SUPPLIER_DIRECTORY = """
SELECT s.id           AS supplier_id,
       s.supplier_code AS supplier_code,
       s.company_name AS supplier_name,
       s.email        AS contact_email,
       s.phone        AS contact_phone,
       s.city         AS city,
       s.is_active    AS is_active,
       s.address      AS address,
       s.state        AS state,
       s.postal_code  AS postal_code,
       s.country      AS country,
       s.gst_number   AS gst_number
FROM supplier.suppliers s
"""
_VERIFIED_ONLY = "WHERE s.email_verified_at IS NOT NULL\n"


def _replace_supplier_directory(where: str) -> None:
    """Only where the view exists (it belongs to the shared PostgreSQL deployment, not this service's tests)."""
    if not _is_postgresql():
        return
    op.execute(
        "DO $migration$ BEGIN "
        "IF to_regclass('public.retailer_supplier_directory') IS NOT NULL THEN "
        f"EXECUTE $view$CREATE OR REPLACE VIEW public.retailer_supplier_directory AS {_SUPPLIER_DIRECTORY}{where}$view$; "
        "END IF; END $migration$"
    )


def upgrade():
    schema = _schema()
    prefix = f"{schema}." if schema else ""
    with op.batch_alter_table('suppliers', schema=schema) as batch_op:
        batch_op.add_column(sa.Column('email_verified_at', sa.DateTime(), nullable=True))
    now = "(now() AT TIME ZONE 'UTC')" if _is_postgresql() else "CURRENT_TIMESTAMP"  # timestamps are stored as UTC
    op.execute(f"UPDATE {prefix}suppliers SET email_verified_at = COALESCE(created_at, {now})")

    op.create_table('supplier_email_codes',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('supplier_id', sa.Integer(), nullable=False),
    sa.Column('purpose', sa.String(length=16), nullable=False),
    sa.Column('code_hash', sa.String(length=64), nullable=False),
    sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['supplier_id'], [f'{prefix}suppliers.id'], name=op.f('fk_supplier_email_codes_supplier_id_suppliers'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_supplier_email_codes')),
    sa.UniqueConstraint('supplier_id', 'purpose', name=op.f('uq_supplier_email_codes_supplier_id_purpose')),
    schema=schema,
    )

    _replace_supplier_directory(_VERIFIED_ONLY)


def downgrade():
    # First, so the view no longer depends on the column being dropped.
    _replace_supplier_directory("")
    op.drop_table('supplier_email_codes', schema=_schema())
    with op.batch_alter_table('suppliers', schema=_schema()) as batch_op:
        batch_op.drop_column('email_verified_at')
