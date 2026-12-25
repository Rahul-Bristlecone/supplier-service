"""Keep MRP and cost on inventory lots, not products."""
from alembic import op

revision = "0047"
down_revision = "0046"
branch_labels = depends_on = None


def schema():
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    with op.batch_alter_table("products", schema=schema()) as batch_op:
        batch_op.drop_column("cost_price")
        batch_op.drop_column("mrp")


def downgrade():
    import sqlalchemy as sa

    s = schema()
    prefix = "supplier." if s else ""
    with op.batch_alter_table("products", schema=s) as batch_op:
        batch_op.add_column(sa.Column("mrp", sa.Numeric(10, 2), nullable=True))
        batch_op.add_column(sa.Column("cost_price", sa.Numeric(10, 2), nullable=True))
    op.execute(f"""
        UPDATE {prefix}products
        SET mrp = (
            SELECT mrp FROM {prefix}inventory_lots
            WHERE inventory_lots.product_id = products.id
            ORDER BY received_at DESC, id DESC LIMIT 1
        ),
        cost_price = (
            SELECT cost_price FROM {prefix}inventory_lots
            WHERE inventory_lots.product_id = products.id
            ORDER BY received_at DESC, id DESC LIMIT 1
        )
    """)
