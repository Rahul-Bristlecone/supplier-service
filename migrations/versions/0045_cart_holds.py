"""Temporary stock holds and reconciliation of pending retailer orders."""
import sqlalchemy as sa
from alembic import op

revision = "0045"
down_revision = "0044"
branch_labels = depends_on = None


def schema():
    return "supplier" if op.get_context().dialect.name == "postgresql" else None


def upgrade():
    prefix = "supplier." if schema() else ""
    op.create_table(
        "cart_holds",
        sa.Column("product_id", sa.Integer, sa.ForeignKey(prefix + "products.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("retailer_id", sa.Integer, primary_key=True),
        sa.Column("supplier_id", sa.Integer, nullable=False),
        sa.Column("quantity", sa.Integer, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("quantity > 0", name="positive_hold"),
        schema=schema(),
    )
    op.create_index("ix_cart_holds_owner", "cart_holds", ["retailer_id", "supplier_id"], schema=schema())
    op.create_index("ix_cart_holds_expiry", "cart_holds", ["product_id", "expires_at"], schema=schema())
    # Earlier online orders bypassed supplier create_order. Recompute, don't add to any
    # existing reservations. An already overcommitted product remains unavailable.
    op.execute(f"""
        WITH pending AS (
            SELECT i.product_id, sum(i.quantity) AS units
            FROM {prefix}order_items i JOIN {prefix}orders o ON o.id = i.order_id
            WHERE o.status = 'Pending' GROUP BY i.product_id
        )
        UPDATE {prefix}inventory SET reserved_quantity = pending.units,
            available_quantity = on_hand_quantity - pending.units
        FROM pending WHERE pending.product_id = inventory.product_id
    """)


def downgrade():
    op.drop_table("cart_holds", schema=schema())
