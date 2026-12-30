"""Package contents per inventory unit. Leave legacy fields null until the next edit."""
import sqlalchemy as sa
from alembic import op

revision = "0052"
down_revision = "0051"
branch_labels = depends_on = None


def upgrade():
    schema = "supplier" if op.get_context().dialect.name == "postgresql" else None
    op.add_column("products", sa.Column("measurement_type", sa.String(12)), schema=schema)
    op.add_column("products", sa.Column("package_quantity", sa.Numeric(12, 3)), schema=schema)
    op.add_column("products", sa.Column("package_uom", sa.String(12)), schema=schema)


def downgrade():
    schema = "supplier" if op.get_context().dialect.name == "postgresql" else None
    for column in ("package_uom", "package_quantity", "measurement_type"):
        op.drop_column("products", column, schema=schema)
