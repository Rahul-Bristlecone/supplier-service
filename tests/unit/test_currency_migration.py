from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine


def test_upgrading_existing_suppliers_preserves_rupees_and_does_not_create_a_payee():
    path = Path(__file__).resolve().parents[2] / "migrations/versions/0050_currency_upi.py"
    spec = spec_from_file_location("migration_0050", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    with create_engine("sqlite://").begin() as connection:
        sql = connection.exec_driver_sql
        sql("CREATE TABLE suppliers (id INTEGER PRIMARY KEY)")
        sql("INSERT INTO suppliers VALUES (10)")
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            assert tuple(sql("SELECT * FROM suppliers").one()) == (10, "INR", None, None)
            migration.downgrade()
            assert tuple(sql("SELECT * FROM suppliers").one()) == (10,)
