"""notifications: supplier_notifications, each user's read marker, and when an order was rejected

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-07 12:00:00

Additive: one new table, two nullable columns, each backfilled, and one partial index.

- supplier_notifications: what the business's people are told of on the Notifications page and in the app's Windows
  notifications (supplier_service/notifications/service.py): a new order and an accepted invoice (written by the
  retailer service, which may only insert here: retailers/shared_views.py GRANTS, applied at the end of the upgrade),
  a Packer's packing and low stock (written here). The index serves the list (a business's newest first) and the
  unread count (those after a read marker).
- supplier_users.notifications_read_at: each user's read marker. Set to the migration's time for the users there are,
  so nothing from before reads as unread; NULL for users added later, meaning since they were added.
- orders.rejected_at: when the supplier rejected the order; the retailer service's notifications are dated by it.
  Orders already rejected get their updated_at, the time of the last change, which for a rejected order is the
  rejection.
- orders (retailer_id, rejected_at) WHERE status = 'Supplier Reject': a retailer's rejected orders, which the retailer
  service's notifications (its order_rejected rows and their unread count, asked for every 30 seconds) read; without
  it they walked every order the retailer ever placed (ix_orders_retailer_id_order_date). It holds only rejected
  orders. On PostgreSQL the CREATE INDEX blocks writes to orders while it builds: moments at today's sizes.

Closing the business (deletion/service.py) deletes its notifications. Downgrading drops the index, the table and both
columns.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0037'
down_revision = '0036'
branch_labels = None
depends_on = None

LIST = 'ix_supplier_notifications_supplier_id_created_at'
REJECTED_ORDERS = 'ix_orders_retailer_id_rejected_at_rejected'
REJECTED = "status = 'Supplier Reject'"


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if _is_postgresql() else None


def upgrade():
    schema = _schema()
    prefix = f"{schema}." if schema else ""
    op.create_table('supplier_notifications',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('supplier_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=32), nullable=False),
    sa.Column('audience', sa.String(length=32), nullable=False),
    sa.Column('title', sa.String(length=300), nullable=False),
    sa.Column('message', sa.Text(), nullable=False),
    sa.Column('order_id', sa.Integer(), nullable=True),
    sa.Column('invoice_id', sa.Integer(), nullable=True),
    sa.Column('product_id', sa.Integer(), nullable=True),
    sa.Column('actor_user_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['supplier_id'], [f'{prefix}suppliers.id'], name=op.f('fk_supplier_notifications_supplier_id_suppliers')),
    sa.ForeignKeyConstraint(['order_id'], [f'{prefix}orders.id'], name=op.f('fk_supplier_notifications_order_id_orders')),
    sa.ForeignKeyConstraint(['invoice_id'], [f'{prefix}invoices.id'], name=op.f('fk_supplier_notifications_invoice_id_invoices')),
    sa.ForeignKeyConstraint(['product_id'], [f'{prefix}products.id'], name=op.f('fk_supplier_notifications_product_id_products')),
    sa.ForeignKeyConstraint(['actor_user_id'], [f'{prefix}supplier_users.id'], name=op.f('fk_supplier_notifications_actor_user_id_supplier_users')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_supplier_notifications')),
    schema=schema,
    )
    op.create_index(LIST, 'supplier_notifications', ['supplier_id', 'created_at', 'id'], unique=False, schema=schema)

    now = "(now() AT TIME ZONE 'UTC')" if _is_postgresql() else "CURRENT_TIMESTAMP"  # timestamps are stored as UTC
    with op.batch_alter_table('supplier_users', schema=schema) as batch_op:
        batch_op.add_column(sa.Column('notifications_read_at', sa.DateTime(), nullable=True))
    op.execute(f"UPDATE {prefix}supplier_users SET notifications_read_at = {now}")

    with op.batch_alter_table('orders', schema=schema) as batch_op:
        batch_op.add_column(sa.Column('rejected_at', sa.DateTime(), nullable=True))
    op.execute(f"UPDATE {prefix}orders SET rejected_at = updated_at WHERE {REJECTED}")
    op.create_index(
        REJECTED_ORDERS, 'orders', ['retailer_id', 'rejected_at'], unique=False, schema=schema,
        postgresql_where=sa.text(REJECTED), sqlite_where=sa.text(REJECTED),
    )


def downgrade():
    schema = _schema()
    op.drop_index(REJECTED_ORDERS, table_name='orders', schema=schema)
    with op.batch_alter_table('orders', schema=schema) as batch_op:
        batch_op.drop_column('rejected_at')
    with op.batch_alter_table('supplier_users', schema=schema) as batch_op:
        batch_op.drop_column('notifications_read_at')
    op.drop_index(LIST, table_name='supplier_notifications', schema=schema)
    op.drop_table('supplier_notifications', schema=schema)
