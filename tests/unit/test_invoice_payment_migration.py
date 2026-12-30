from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect


def test_existing_payments_remain_unallocated_and_feature_is_opt_in():
    path = Path(__file__).resolve().parents[2] / "migrations/versions/0048_invoice_payments.py"
    spec = spec_from_file_location("migration_0048", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    with create_engine("sqlite://").begin() as connection:
        sql = connection.exec_driver_sql
        sql("CREATE TABLE ledger_accounts (id INTEGER PRIMARY KEY)")
        sql("CREATE TABLE invoices (id INTEGER PRIMARY KEY)")
        sql("CREATE TABLE ledger_entries (id INTEGER PRIMARY KEY, amount NUMERIC)")
        sql("INSERT INTO ledger_accounts VALUES (1)")
        sql("INSERT INTO ledger_entries VALUES (1, 250)")
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            assert sql("SELECT per_invoice_payments FROM ledger_accounts").scalar() == 0
            assert tuple(sql("SELECT amount, payment_invoice_id, payment_order_id FROM ledger_entries").one()) == (250, None, None)
            assert len(inspect(connection).get_foreign_keys("ledger_entries")) == 2
            migration.downgrade()
            assert tuple(sql("SELECT * FROM ledger_entries").one()) == (1, 250)


def test_existing_ledgers_have_no_reminders_until_enabled():
    path = Path(__file__).resolve().parents[2] / "migrations/versions/0049_payment_reminders.py"
    spec = spec_from_file_location("migration_0049", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    with create_engine("sqlite://").begin() as connection:
        sql = connection.exec_driver_sql
        sql("CREATE TABLE ledger_accounts (id INTEGER PRIMARY KEY)")
        sql("INSERT INTO ledger_accounts VALUES (1)")
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            assert tuple(sql("SELECT * FROM ledger_accounts").one()) == (1, 0, None)
            migration.downgrade()
            assert tuple(sql("SELECT * FROM ledger_accounts").one()) == (1,)
