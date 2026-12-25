"""offline orders: an offline invoice comes with an order, numbered in the portal orders' series

Revision ID: 0019
Revises: 0018
Create Date: 2026-11-18 21:00:00

orders: an order is now a retailer's (retailer_id, as before) or an offline retailer's ledger account's
(ledger_account_id, set when the supplier invoices it from the ledger). retailer_id becomes nullable; linking the
account when the retailer onboards sets it. ck_orders_retailer_or_account keeps one of the two.

invoices: every invoice has an order again (order_id NOT NULL). Offline invoices made under 0018, which had none, get
one here: status Fulfilled (Cancelled for a cancelled invoice), the invoice's lines as its items, dated like the
invoice, numbered from retailer.order_number_seq (the retailer service's sequence: the migration login needs USAGE on
it when there are such invoices; without the sequence, from the highest ORD- number in use). Their lines' ordered
quantity becomes the invoiced one. ck_invoices_online_or_offline is replaced by ck_invoices_retailer_or_account.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0019'
down_revision = '0018'
branch_labels = None
depends_on = None

ONLINE_OR_OFFLINE = (
    "(order_id IS NOT NULL AND retailer_id IS NOT NULL AND ledger_account_id IS NULL)"
    " OR (order_id IS NULL AND retailer_id IS NULL AND ledger_account_id IS NOT NULL)"
)
RETAILER_OR_ACCOUNT = "retailer_id IS NOT NULL OR ledger_account_id IS NOT NULL"


def _postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def _schema() -> str | None:
    # 0003 moved the tables into the supplier schema on PostgreSQL only.
    return "supplier" if _postgresql() else None


def _order_numbers(connection, prefix: str):
    """Yields the next order numbers: from the retailer service's sequence when it exists, else after the highest."""
    if _postgresql() and connection.scalar(sa.text("SELECT to_regclass('retailer.order_number_seq')")) is not None:
        next_value = sa.text("SELECT nextval('retailer.order_number_seq')")
        while True:
            yield f"ORD-{connection.scalar(next_value):06d}"
    used = connection.scalars(sa.text(f"SELECT order_number FROM {prefix}orders WHERE order_number LIKE 'ORD-%'"))
    value = max((int(number[4:]) for number in used if number[4:].isdigit()), default=0)
    while True:
        value += 1
        yield f"ORD-{value:06d}"


def _backfill_orders(prefix: str) -> None:
    """An order for each offline invoice that has none (made under 0018)."""
    connection = op.get_bind()
    invoices = connection.execute(sa.text(
        "SELECT id, supplier_id, ledger_account_id, invoice_number, invoice_date, status, subtotal, notes, created_at"
        f" FROM {prefix}invoices WHERE order_id IS NULL ORDER BY id"
    )).all()
    numbers = _order_numbers(connection, prefix)
    for invoice in invoices:
        lines = connection.execute(sa.text(
            f"SELECT product_id, invoiced_quantity, unit_price, line_total FROM {prefix}invoice_lines"
            " WHERE invoice_id = :id ORDER BY id"
        ), {"id": invoice.id}).all()
        if not lines:
            continue
        units = sum(line.invoiced_quantity for line in lines)
        order_id = connection.execute(sa.text(
            f"INSERT INTO {prefix}orders (supplier_id, retailer_id, ledger_account_id, product_id, order_number, status,"
            " order_date, ordered_qty, invoiced_qty, price, total_amount, notes, invoice_number, created_at, updated_at)"
            " VALUES (:supplier_id, NULL, :account_id, :product_id, :number, :status, :date, :units, :units, :price,"
            " :total, :notes, :invoice_number, :created, :created) RETURNING id"
        ), {
            "supplier_id": invoice.supplier_id, "account_id": invoice.ledger_account_id, "product_id": lines[0].product_id,
            "number": next(numbers), "status": "Cancelled" if invoice.status == "Cancelled" else "Fulfilled",
            "date": invoice.invoice_date, "units": units, "price": lines[0].unit_price, "total": invoice.subtotal,
            "notes": invoice.notes, "invoice_number": invoice.invoice_number, "created": invoice.created_at,
        }).scalar_one()
        connection.execute(sa.text(
            f"INSERT INTO {prefix}order_items (order_id, product_id, quantity, unit_price, total_amount, created_at,"
            " updated_at) VALUES (:order_id, :product_id, :quantity, :price, :total, :created, :created)"
        ), [
            {"order_id": order_id, "product_id": line.product_id, "quantity": line.invoiced_quantity,
             "price": line.unit_price, "total": line.line_total, "created": invoice.created_at}
            for line in lines
        ])
        connection.execute(sa.text(f"UPDATE {prefix}invoices SET order_id = :order_id WHERE id = :id"),
                           {"order_id": order_id, "id": invoice.id})
        connection.execute(sa.text(
            f"UPDATE {prefix}invoice_lines SET ordered_quantity = invoiced_quantity WHERE invoice_id = :id"
        ), {"id": invoice.id})


def upgrade():
    schema = _schema()
    prefix = f"{schema}." if schema else ""
    with op.batch_alter_table('orders', schema=schema) as batch_op:
        batch_op.add_column(sa.Column('ledger_account_id', sa.Integer(), nullable=True))
        batch_op.alter_column('retailer_id', existing_type=sa.Integer(), nullable=True)
        batch_op.create_index(batch_op.f('ix_orders_ledger_account_id'), ['ledger_account_id'], unique=False)
        batch_op.create_foreign_key(
            batch_op.f('fk_orders_ledger_account_id_ledger_accounts'), 'ledger_accounts', ['ledger_account_id'], ['id'],
            referent_schema=schema,
        )
        batch_op.create_check_constraint(op.f('ck_orders_retailer_or_account'), RETAILER_OR_ACCOUNT)

    with op.batch_alter_table('invoices', schema=schema) as batch_op:
        batch_op.drop_constraint(op.f('ck_invoices_online_or_offline'), type_='check')
    _backfill_orders(prefix)
    with op.batch_alter_table('invoices', schema=schema) as batch_op:
        batch_op.alter_column('order_id', existing_type=sa.Integer(), nullable=False)
        batch_op.create_check_constraint(op.f('ck_invoices_retailer_or_account'), RETAILER_OR_ACCOUNT)


def downgrade():
    schema = _schema()
    prefix = f"{schema}." if schema else ""
    # Back to offline invoices without orders, and without a retailer even if theirs has onboarded.
    with op.batch_alter_table('invoices', schema=schema) as batch_op:
        batch_op.drop_constraint(op.f('ck_invoices_retailer_or_account'), type_='check')
        batch_op.alter_column('order_id', existing_type=sa.Integer(), nullable=True)
    op.execute(f"UPDATE {prefix}invoices SET order_id = NULL, retailer_id = NULL WHERE ledger_account_id IS NOT NULL")
    op.execute(
        f"UPDATE {prefix}invoice_lines SET ordered_quantity = 0 WHERE invoice_id IN "
        f"(SELECT id FROM {prefix}invoices WHERE ledger_account_id IS NOT NULL)"
    )
    op.execute(
        f"DELETE FROM {prefix}order_items WHERE order_id IN "
        f"(SELECT id FROM {prefix}orders WHERE ledger_account_id IS NOT NULL)"
    )
    op.execute(f"DELETE FROM {prefix}orders WHERE ledger_account_id IS NOT NULL")
    with op.batch_alter_table('invoices', schema=schema) as batch_op:
        batch_op.create_check_constraint(op.f('ck_invoices_online_or_offline'), ONLINE_OR_OFFLINE)

    with op.batch_alter_table('orders', schema=schema) as batch_op:
        batch_op.drop_constraint(op.f('ck_orders_retailer_or_account'), type_='check')
        batch_op.drop_constraint(batch_op.f('fk_orders_ledger_account_id_ledger_accounts'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_orders_ledger_account_id'))
        batch_op.alter_column('retailer_id', existing_type=sa.Integer(), nullable=False)
        batch_op.drop_column('ledger_account_id')
