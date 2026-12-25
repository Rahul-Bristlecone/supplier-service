"""Lot/MRP/cost inventory provenance."""
import sqlalchemy as sa
from alembic import op

revision = "0046"
down_revision = "0045"
branch_labels = depends_on = None


def schema():
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    s = schema()
    prefix = "supplier." if s else ""
    with op.batch_alter_table("products", schema=s) as batch_op:
        batch_op.add_column(sa.Column("mrp", sa.Numeric(10, 2), nullable=True))
        batch_op.add_column(sa.Column("cost_price", sa.Numeric(10, 2), nullable=True))

    op.create_table(
        "inventory_lots",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("product_id", sa.Integer, sa.ForeignKey(prefix + "products.id", ondelete="CASCADE"), nullable=False),
        sa.Column("supplier_id", sa.Integer, nullable=False),
        sa.Column("batch_number", sa.String(64), nullable=True),
        sa.Column("expiry_type", sa.String(16), nullable=True),
        sa.Column("expiry_date", sa.Date(), nullable=True),
        sa.Column("mrp", sa.Numeric(10, 2), nullable=True),
        sa.Column("cost_price", sa.Numeric(10, 2), nullable=True),
        sa.Column("reference_type", sa.String(64), nullable=False),
        sa.Column("reference_id", sa.String(128), nullable=True),
        sa.Column("received_quantity", sa.Integer, nullable=False),
        sa.Column("remaining_quantity", sa.Integer, nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("received_quantity >= 0", name="lot_received_quantity"),
        sa.CheckConstraint("remaining_quantity >= 0", name="lot_remaining_quantity"),
        schema=s,
    )
    op.create_index("ix_inventory_lots_product_remaining", "inventory_lots", ["product_id", "remaining_quantity"], schema=s)
    op.create_index("ix_inventory_lots_product_expiry", "inventory_lots", ["product_id", "expiry_date"], schema=s)
    op.execute(f"""
        INSERT INTO {prefix}inventory_lots
            (product_id, supplier_id, batch_number, expiry_type, expiry_date, mrp, cost_price,
             reference_type, reference_id, received_quantity, remaining_quantity, received_at, created_at, updated_at)
        SELECT i.product_id, p.supplier_id, p.batch_number, p.expiry_type, p.expiry_date, p.mrp, p.cost_price,
               'legacy', NULL, i.on_hand_quantity, i.on_hand_quantity, CURRENT_TIMESTAMP,
               CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
        FROM {prefix}inventory i
        JOIN {prefix}products p ON p.id = i.product_id
        WHERE i.on_hand_quantity > 0
    """)


def downgrade():
    s = schema()
    op.drop_index("ix_inventory_lots_product_expiry", table_name="inventory_lots", schema=s)
    op.drop_index("ix_inventory_lots_product_remaining", table_name="inventory_lots", schema=s)
    op.drop_table("inventory_lots", schema=s)
    with op.batch_alter_table("products", schema=s) as batch_op:
        batch_op.drop_column("cost_price")
        batch_op.drop_column("mrp")
