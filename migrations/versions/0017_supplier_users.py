"""supplier users: the owner who registered and the staff they add, each with a role

Revision ID: 0017
Revises: 0016
Create Date: 2026-11-18 15:00:00

supplier_users: everyone who signs in to a supplier's portal (supplier_service/auth/models.py SupplierUser), with a
role (auth/roles.py). Each existing supplier's account becomes its Owner: same email, password hash and name (the
contact person), so everyone signs in exactly as before.

supplier_sessions.user_id: the user a sign-in belongs to. Existing sessions are the owners', so nobody is signed out.

supplier_email_codes now belong to a user (user_id replaces supplier_id). The table is recreated empty: its codes live
15 minutes, and anyone halfway through verifying or resetting asks for a new code.

suppliers.password_hash goes: passwords are the users'. suppliers.email stays the business's email (retailers see it).
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0017'
down_revision = '0016'
branch_labels = None
depends_on = None


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def _email_codes_table(schema, prefix, owner_column: str, owner_table: str) -> None:
    """supplier_email_codes keyed by `owner_column` (user_id from this revision, supplier_id before it)."""
    op.create_table('supplier_email_codes',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column(owner_column, sa.Integer(), nullable=False),
    sa.Column('purpose', sa.String(length=16), nullable=False),
    sa.Column('code_hash', sa.String(length=64), nullable=False),
    sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint([owner_column], [f'{prefix}{owner_table}.id'], name=op.f(f'fk_supplier_email_codes_{owner_column}_{owner_table}'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_supplier_email_codes')),
    sa.UniqueConstraint(owner_column, 'purpose', name=op.f(f'uq_supplier_email_codes_{owner_column}_purpose')),
    schema=schema,
    )


def upgrade():
    schema = _schema()
    prefix = f"{schema}." if schema else ""

    op.create_table('supplier_users',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('supplier_id', sa.Integer(), nullable=False),
    sa.Column('email', sa.String(length=255), nullable=False),
    sa.Column('display_name', sa.String(length=255), nullable=False),
    sa.Column('password_hash', sa.String(length=255), nullable=False),
    sa.Column('role', sa.String(length=20), nullable=False),
    sa.Column('is_active', sa.Boolean(), nullable=False),
    sa.Column('last_sign_in_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['supplier_id'], [f'{prefix}suppliers.id'], name=op.f('fk_supplier_users_supplier_id_suppliers'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_supplier_users')),
    sa.UniqueConstraint('email', name=op.f('uq_supplier_users_email')),
    schema=schema,
    )
    with op.batch_alter_table('supplier_users', schema=schema) as batch_op:
        batch_op.create_index(batch_op.f('ix_supplier_users_supplier_id'), ['supplier_id'], unique=False)
    op.execute(
        f"INSERT INTO {prefix}supplier_users "
        "(supplier_id, email, display_name, password_hash, role, is_active, created_at, updated_at) "
        "SELECT id, email, contact_person, password_hash, 'Owner', TRUE, created_at, updated_at "
        f"FROM {prefix}suppliers"
    )

    with op.batch_alter_table('supplier_sessions', schema=schema) as batch_op:
        batch_op.add_column(sa.Column('user_id', sa.Integer(), nullable=True))
    op.execute(
        f"UPDATE {prefix}supplier_sessions SET user_id = (SELECT u.id FROM {prefix}supplier_users u "
        f"WHERE u.supplier_id = {prefix}supplier_sessions.supplier_id AND u.role = 'Owner')"
    )
    with op.batch_alter_table('supplier_sessions', schema=schema) as batch_op:
        batch_op.alter_column('user_id', existing_type=sa.Integer(), nullable=False)
        batch_op.create_index(batch_op.f('ix_supplier_sessions_user_id'), ['user_id'], unique=False)
        batch_op.create_foreign_key(
            batch_op.f('fk_supplier_sessions_user_id_supplier_users'), 'supplier_users', ['user_id'], ['id'],
            referent_schema=schema, ondelete='CASCADE',
        )

    op.drop_table('supplier_email_codes', schema=schema)
    _email_codes_table(schema, prefix, 'user_id', 'supplier_users')

    with op.batch_alter_table('suppliers', schema=schema) as batch_op:
        batch_op.drop_column('password_hash')


def downgrade():
    schema = _schema()
    prefix = f"{schema}." if schema else ""

    # Back on the supplier row: the owner's password. Staff lose their accounts.
    with op.batch_alter_table('suppliers', schema=schema) as batch_op:
        batch_op.add_column(sa.Column('password_hash', sa.String(length=255), nullable=True))
    op.execute(
        f"UPDATE {prefix}suppliers SET password_hash = (SELECT u.password_hash FROM {prefix}supplier_users u "
        f"WHERE u.supplier_id = {prefix}suppliers.id AND u.role = 'Owner')"
    )
    with op.batch_alter_table('suppliers', schema=schema) as batch_op:
        batch_op.alter_column('password_hash', existing_type=sa.String(length=255), nullable=False)

    op.drop_table('supplier_email_codes', schema=schema)
    _email_codes_table(schema, prefix, 'supplier_id', 'suppliers')

    op.execute(
        f"DELETE FROM {prefix}supplier_sessions WHERE user_id NOT IN "
        f"(SELECT id FROM {prefix}supplier_users WHERE role = 'Owner')"
    )
    with op.batch_alter_table('supplier_sessions', schema=schema) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_supplier_sessions_user_id_supplier_users'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_supplier_sessions_user_id'))
        batch_op.drop_column('user_id')

    with op.batch_alter_table('supplier_users', schema=schema) as batch_op:
        batch_op.drop_index(batch_op.f('ix_supplier_users_supplier_id'))
    op.drop_table('supplier_users', schema=schema)
