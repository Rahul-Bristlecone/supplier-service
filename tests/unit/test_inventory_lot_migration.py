from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect


def test_migration_0047_keeps_lot_prices_and_restores_latest_values_on_downgrade():
    migration_path = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0047_remove_product_mrp_cost.py"
    spec = spec_from_file_location("supplier_migration_0047", migration_path)
    assert spec is not None and spec.loader is not None
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE products (id INTEGER PRIMARY KEY, mrp NUMERIC(10, 2), cost_price NUMERIC(10, 2))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE inventory_lots ("
            "id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL, mrp NUMERIC(10, 2), "
            "cost_price NUMERIC(10, 2), received_at DATETIME NOT NULL)"
        )
        connection.exec_driver_sql("INSERT INTO products VALUES (1, 190, 154)")
        connection.exec_driver_sql(
            "INSERT INTO inventory_lots VALUES "
            "(1, 1, 190, 154, '2026-12-06 09:00:00'), "
            "(2, 1, 180, 130, '2026-12-07 09:00:00')"
        )

        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()

        product_columns = {column["name"] for column in inspect(connection).get_columns("products")}
        assert not {"mrp", "cost_price"} & product_columns
        assert tuple(connection.exec_driver_sql("SELECT mrp, cost_price FROM inventory_lots WHERE id = 2").one()) == (180, 130)

        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()

        restored_columns = {column["name"] for column in inspect(connection).get_columns("products")}
        assert {"mrp", "cost_price"} <= restored_columns
        assert tuple(connection.exec_driver_sql("SELECT mrp, cost_price FROM products WHERE id = 1").one()) == (180, 130)

    engine.dispose()
