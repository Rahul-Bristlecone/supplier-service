"""supplier_service/retailers/shared_views.py: the views the retailer service reads, refreshed by `flask db upgrade`."""

import os
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select, text

from supplier_service.extensions.database import db
from supplier_service.invoices.schemas import InvoiceLineInput
from supplier_service.invoices.service import save_draft, send_invoice
from supplier_service.ledger.models import EntryType, LedgerAccount
from supplier_service.ledger.service import ensure_online_accounts, totals
from supplier_service.retailers.shared_views import (
    GRANTS,
    RETAILER_LEDGER,
    RETAILER_PAYMENT_TERMS,
    RETAILER_PRODUCTS,
    RETAILER_UPI_PAYEES,
    SUPPLIER_DIRECTORY,
    refresh_shared_views,
    should_refresh,
)

from .factories import (
    ledger_entry, make_order, make_product, make_retailer, make_supplier, offline_account, set_price, standard_group,
)

# The retailer service's copy of these statements, in this repository's retailer-service folder.
RETAILER_SCRIPT = Path(os.environ.get(
    "RETAILER_SERVICE_DIR", Path(__file__).resolve().parents[3] / "retailer-service"
)) / "sql" / "02_supplier_access.sql"


# -- when migrations/env.py refreshes the views ----------------------------------------------------


@pytest.mark.parametrize(
    "dialect, revision_argument, current, newest, expected",
    [
        pytest.param("postgresql", "0013", ["0013"], ["0013"], True, id="upgrade reaching the newest revision"),
        pytest.param("postgresql", "head", ["0013"], ["0013"], True, id="stamp head"),
        pytest.param("postgresql", "0013", ["b", "a"], ["a", "b"], True, id="several heads, any order"),
        pytest.param("postgresql", None, ["0013"], ["0013"], False, id="current or check: nothing moved"),
        pytest.param("postgresql", "0012", ["0012"], ["0013"], False, id="downgrade or older target"),
        pytest.param("sqlite", "0013", ["0013"], ["0013"], False, id="not PostgreSQL"),
    ],
)
def test_views_are_refreshed_only_after_reaching_the_newest_revision_on_postgresql(
    dialect, revision_argument, current, newest, expected
):
    assert should_refresh(dialect, revision_argument, current, newest) is expected


# -- the same statements as the retailer service's script ------------------------------------------


def statements(sql: str) -> list[str]:
    """The SQL statements in a script, comments removed and whitespace collapsed."""
    sql = re.sub(r"--[^\n]*", "", sql)
    return [" ".join(part.split()) for part in sql.split(";") if part.strip()]


@pytest.fixture
def retailer_script() -> list[str]:
    if not RETAILER_SCRIPT.is_file():
        pytest.skip(f"The retailer service isn't checked out at {RETAILER_SCRIPT.parents[1]} (set RETAILER_SERVICE_DIR)")
    return statements(RETAILER_SCRIPT.read_text(encoding="utf-8"))


def test_the_views_match_the_retailer_services_script(retailer_script):
    views = [s for s in retailer_script if s.startswith("CREATE OR REPLACE VIEW")]
    assert views == statements(SUPPLIER_DIRECTORY) + statements(RETAILER_PRODUCTS) + statements(RETAILER_LEDGER) + statements(RETAILER_PAYMENT_TERMS) + statements(RETAILER_UPI_PAYEES)


def test_the_grants_match_the_retailer_services_script(retailer_script):
    view_grant = (
        "GRANT SELECT ON public.retailer_supplier_directory, public.retailer_products, public.retailer_upi_payees, public.retailer_ledger, public.retailer_payment_terms TO retailer_svc"
    )
    assert {s for s in retailer_script if s.startswith("GRANT")} == {*GRANTS, view_grant}


# -- on PostgreSQL ---------------------------------------------------------------------------------


def test_the_views_show_what_a_retailer_sees_on_postgresql(app, supplier):
    if db.engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL only: set TEST_DATABASE_URL to an empty PostgreSQL database")
    make_retailer(supplier)
    cola = make_product(supplier, "COLA", stock=40)
    set_price(standard_group(supplier), cola, "12.50")
    expected_directory = [(supplier.supplier_code, supplier.company_name, True)]

    connection = db.session.connection()
    try:
        refresh_shared_views(connection)
        directory = connection.execute(text(
            "SELECT supplier_code, supplier_name, is_active FROM public.retailer_supplier_directory"
        )).all()
        products = connection.execute(text(
            "SELECT retailer_id, product_code, price, available_qty, is_active FROM public.retailer_products"
        )).all()
    finally:
        db.session.rollback()  # DDL is transactional here: the views go too, so the tables can be dropped after

    assert directory == expected_directory
    assert products == [(1, "COLA", Decimal("12.50"), 40, True)]


def test_the_directory_lists_only_verified_suppliers_on_postgresql(app, supplier):
    if db.engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL only: set TEST_DATABASE_URL to an empty PostgreSQL database")
    make_supplier("Pending Traders", verified=False)

    connection = db.session.connection()
    try:
        refresh_shared_views(connection)
        directory = connection.execute(text("SELECT supplier_code FROM public.retailer_supplier_directory")).all()
    finally:
        db.session.rollback()

    assert directory == [(supplier.supplier_code,)]


def test_the_directory_leaves_out_suppliers_whose_email_is_not_verified():
    assert statements(SUPPLIER_DIRECTORY)[0].endswith("FROM supplier.suppliers s WHERE s.email_verified_at IS NOT NULL")


def test_the_directory_keeps_closed_suppliers_without_their_contact_details():
    # Delete My Data (deletion/service.py): retailers' orders and invoices still name a closed supplier as the seller
    # through the directory, but its (placeholder) email and phone never reach them. The casts keep the columns' types.
    directory = statements(SUPPLIER_DIRECTORY)[0]
    assert "CAST(CASE WHEN s.deleted_at IS NULL THEN s.email END AS VARCHAR(255)) AS contact_email" in directory
    assert "CAST(CASE WHEN s.deleted_at IS NULL THEN s.phone END AS VARCHAR(50)) AS contact_phone" in directory
    assert "s.email AS" not in directory and "s.phone AS" not in directory
    # The casts are the columns' own types, or CREATE OR REPLACE VIEW refuses to change them on PostgreSQL.
    from supplier_service.auth.models import Supplier

    assert (Supplier.__table__.c.email.type.length, Supplier.__table__.c.phone.type.length) == (255, 50)


def test_the_catalogue_leaves_out_closed_suppliers():
    # Delete My Data (deletion/service.py): a closed supplier's products are in no retailer's catalogue.
    products = statements(RETAILER_PRODUCTS)[0]
    assert "JOIN supplier.suppliers s ON s.id = sc.supplier_id" in products
    assert products.endswith("WHERE s.deleted_at IS NULL")


def test_payee_details_are_connection_scoped_and_not_in_the_directory():
    assert "upi_id" not in SUPPLIER_DIRECTORY
    assert "sc.retailer_id, sc.supplier_id" in RETAILER_UPI_PAYEES
    assert "s.deleted_at IS NULL AND s.is_active" in RETAILER_UPI_PAYEES


def test_the_retailer_service_cant_see_registration_consent():
    # Migration 0026's columns are in no view, and no grant reaches the suppliers table itself.
    shared = " ".join([SUPPLIER_DIRECTORY, RETAILER_PRODUCTS, RETAILER_LEDGER, RETAILER_PAYMENT_TERMS, RETAILER_UPI_PAYEES, *GRANTS])
    for column in ("privacy_policy_version", "privacy_policy_accepted_at", "marketing_opt_in"):
        assert column not in shared
    assert "supplier.suppliers" not in " ".join(GRANTS)


def test_the_retailer_service_may_only_add_notifications():
    # A supplier's order_placed and invoice_accepted rows are its to write (its place_order and accept_invoice); it
    # reads none of them, whose messages name the supplier's people.
    assert [grant for grant in GRANTS if "supplier_notifications" in grant] == [
        "GRANT INSERT ON supplier.supplier_notifications TO retailer_svc",
        "GRANT USAGE ON SEQUENCE supplier.supplier_notifications_id_seq TO retailer_svc",
    ]


# -- public.retailer_ledger: what a retailer owes each supplier -------------------------------------------------------


LEDGER_COLUMNS = (
    "supplier_id, kind, entry_date, invoiced_at, amount, reference, payment_mode, collected_by, invoice_id, order_number,"
    " invoice_number"
)


def NOV(day: int) -> date:  # noqa: N802  (reads like a calendar)
    return date(2026, 11, day)


def ledger_lines(retailer_id: int) -> list[dict]:
    """The view's rows for one retailer, oldest recorded first, as the retailer service reads them. On SQLite the view
    is a TEMP one: only those may read the attached schemas that stand in for PostgreSQL's."""
    connection = db.session.connection()
    sqlite = connection.dialect.name == "sqlite"
    try:
        if sqlite:
            connection.exec_driver_sql(RETAILER_LEDGER.replace("CREATE OR REPLACE VIEW public.", "CREATE TEMP VIEW "))
        else:
            refresh_shared_views(connection)
        view = "retailer_ledger" if sqlite else "public.retailer_ledger"
        rows = connection.execute(
            text(f"SELECT {LEDGER_COLUMNS} FROM {view} WHERE retailer_id = :retailer ORDER BY recorded_at, invoice_id"),
            {"retailer": retailer_id},
        ).mappings().all()
        return [dict(row) for row in rows]
    finally:
        if sqlite:
            connection.exec_driver_sql("DROP VIEW IF EXISTS temp.retailer_ledger")
        db.session.rollback()  # PostgreSQL: DDL is transactional, so the view goes too


def owed(lines: list[dict]) -> Decimal:
    """What the lines come to: a payment lowers the balance, every other line raises it."""
    return sum(
        (Decimal(str(line["amount"])) * (-1 if line["kind"] == EntryType.PAYMENT else 1) for line in lines), Decimal(0)
    )


def online_account(supplier, retailer_id: int) -> LedgerAccount:
    ensure_online_accounts(supplier.id)
    return db.session.scalar(select(LedgerAccount).filter_by(supplier_id=supplier.id, retailer_id=retailer_id))


def test_the_ledger_view_is_what_the_supplier_says_the_retailer_owes(supplier, fixed_rates):
    make_retailer(supplier, 1)
    make_retailer(supplier, 2, name="Other Mart")
    account, other = online_account(supplier, 1), online_account(supplier, 2)
    ledger_entry(account, EntryType.OPENING_BALANCE, 1000, NOV(1))
    ledger_entry(account, EntryType.PAYMENT, 300, NOV(4), payment_mode="Upi", reference="UTR 42", collected_by="Ramesh",
                 notes="Paid at the shop")
    ledger_entry(account, EntryType.PAYMENT, 50, NOV(4), payment_mode="Cash", voided=True)
    ledger_entry(other, EntryType.OFFLINE_ORDER, 999, NOV(2))
    ledger_entry(offline_account(supplier), EntryType.OFFLINE_ORDER, 777, NOV(2))  # not linked: no retailer's
    product = make_product(supplier, stock=100)
    order = make_order(supplier, [(product, 2, "50")])
    send_invoice(order, [InvoiceLineInput(order_line_id=order.items[0].id, invoiced_quantity=2)])  # 118.00
    save_draft(make_order(supplier, [(product, 1, "50")], number="ORD-0002"), [])  # only planned: not owed
    db.session.commit()

    lines = ledger_lines(1)

    assert owed(lines) == totals(supplier.id)[account.id].net == Decimal("818.00")
    assert [line["kind"] for line in lines] == ["OpeningBalance", "Payment", "OnlineOrder"]
    payment, online = lines[1], lines[2]
    assert (payment["payment_mode"], payment["reference"], payment["collected_by"]) == ("Upi", "UTR 42", "Ramesh")
    assert str(payment["entry_date"]) == "2026-11-04" and payment["invoiced_at"] is None
    assert (online["order_number"], online["invoice_number"], online["entry_date"]) == ("ORD-0001", order.invoice.invoice_number, None)
    assert online["invoiced_at"] is not None and online["invoice_id"] == order.invoice.id
    assert owed(ledger_lines(2)) == Decimal("999.00")


def test_a_linked_offline_invoice_is_owed_once_through_its_entry(call, supplier, fixed_rates):
    shop = offline_account(supplier)
    cola = make_product(supplier, "COLA", stock=50)
    made = call("POST", f"/api/ledger/accounts/{shop.id}/invoices", {"lines": [{"productId": cola.id, "quantity": 2, "unitPrice": "100.00"}]})
    assert made.status_code == 201, made.json
    assert ledger_lines(7) == []  # an offline retailer's, until linked
    make_retailer(supplier, 7)
    assert call("POST", f"/api/ledger/accounts/{shop.id}/link", {"retailerId": 7}).status_code == 200

    lines = ledger_lines(7)

    assert [(line["kind"], line["invoice_number"], line["order_number"]) for line in lines] == [
        ("OfflineOrder", made.json["invoiceNumber"], made.json["orderNumber"]),
    ]
    assert owed(lines) == totals(supplier.id)[shop.id].net == Decimal(str(made.json["amount"]))


def test_the_ledger_view_keeps_the_suppliers_notes_and_void_reasons():
    ledger = statements(RETAILER_LEDGER)[0]
    for column in ("notes", "void_reason", "voided_at AS"):
        assert column not in ledger
    assert "e.voided_at IS NULL" in ledger and "i.status <> 'Draft'" in ledger and "i.ledger_account_id IS NULL" in ledger
