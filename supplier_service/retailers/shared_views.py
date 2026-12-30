"""The three views the retailer service reads, and what that service may do with supplier tables.

The retailer service (retailer-service/ in this repository) sees suppliers, products and what it owes each supplier
(the ledger) only through these views. A
view runs with its owner's rights, so they must be created by the owner of the supplier tables, which is this
service's migration login. The retailer service's own login can't read those tables, and mustn't be able to. Beyond
the views it gets only GRANTS: orders, invoices, the connection codes it redeems, and adding notifications.

Its sql/02_supplier_access.sql holds the same statements, and its tests build the views from that script. Keep the two
identical: tests/unit/test_shared_views.py compares them.

migrations/env.py calls refresh_shared_views() at the end of every `flask db upgrade` that leaves a PostgreSQL
database at the newest revision, so a new database needs no separate step:
- public.retailer_supplier_directory reads only supplier.suppliers, so it is always created or replaced.
- public.retailer_products also reads retailer.supplier_connections. Until the retailer service's migration has
  created that table the view is skipped, with a warning, and the next `flask db upgrade` creates it.
- public.retailer_ledger reads only supplier tables (the ledger, invoices and orders), so it is always created or
  replaced.
- The grants go to retailer_svc once that login exists (the retailer service's sql/01_retailer_schema.sql creates it).

CREATE OR REPLACE VIEW can only add columns at the end. To rename, remove or reorder a column, add a migration that
drops the view; the refresh at the end of the upgrade then creates it again.
"""

import logging
from collections.abc import Sequence

from sqlalchemy import Connection, text

RETAILER_ROLE = "retailer_svc"

# Suppliers as retailers see them: contact details, the supplier code (its ID on orders and invoices; a retailer
# connects with a one-time connection code instead), and what a tax invoice prints for the supplier (address and GSTIN).
# Only verified suppliers: a pending registration (email not yet verified) isn't a supplier yet (migration 0015). A
# supplier closed with Delete My Data stays, because retailers' orders and invoices name it as the seller through this
# view, but inactive and without contact details: its email and phone are NULL here (migration 0027). The casts keep
# the columns' types, which CREATE OR REPLACE VIEW can't change.
SUPPLIER_DIRECTORY = """
CREATE OR REPLACE VIEW public.retailer_supplier_directory AS
SELECT s.id           AS supplier_id,
       s.supplier_code AS supplier_code,
       s.company_name AS supplier_name,
       CAST(CASE WHEN s.deleted_at IS NULL THEN s.email END AS VARCHAR(255)) AS contact_email,
       CAST(CASE WHEN s.deleted_at IS NULL THEN s.phone END AS VARCHAR(50))  AS contact_phone,
       s.city         AS city,
       s.is_active    AS is_active,
       s.address      AS address,
       s.state        AS state,
       s.postal_code  AS postal_code,
       s.country      AS country,
       s.gst_number   AS gst_number,
       s.trading_currency AS trading_currency
FROM supplier.suppliers s
WHERE s.email_verified_at IS NOT NULL
"""

# Products as one retailer sees them: one row per (retailer, product) for each supplier the retailer is connected to.
# The price is today's in the retailer's price group, or in the supplier's Standard group when none is assigned
# (pricing/service.py:retailer_price applies the same rule). No current price there means a NULL price. Stock is the
# available quantity, 0 without an inventory row. is_active is false unless the connection's status is Active. A
# supplier closed with Delete My Data has no rows: its catalogue is gone (migration 0027).
RETAILER_PRODUCTS = """
CREATE OR REPLACE VIEW public.retailer_products AS
SELECT sc.retailer_id    AS retailer_id,
       p.id              AS product_id,
       p.supplier_id     AS supplier_id,
       p.product_code    AS product_code,
       p.product_name    AS product_name,
       p.description     AS description,
       c.category_name   AS category_name,
       p.unit_of_measure AS unit_of_measure,
       pp.unit_price     AS price,
       COALESCE(i.available_quantity, 0) AS available_qty,
       p.image_filename  AS image_filename,
       (p.is_active AND COALESCE(c.is_active, TRUE) AND sc.status = 'Active') AS is_active,
       p.reorder_level AS reorder_level
FROM retailer.supplier_connections sc
JOIN supplier.suppliers s ON s.id = sc.supplier_id
JOIN supplier.products p ON p.supplier_id = sc.supplier_id
LEFT JOIN supplier.retailer_price_groups rpg
       ON rpg.supplier_id = sc.supplier_id AND rpg.retailer_id = sc.retailer_id
LEFT JOIN supplier.categories c ON c.id = p.category_id
LEFT JOIN supplier.inventory i ON i.product_id = p.id
LEFT JOIN supplier.product_prices pp
       ON pp.price_group_id = COALESCE(
              rpg.price_group_id,
              (SELECT g.id FROM supplier.price_groups g
               WHERE g.supplier_id = sc.supplier_id AND g.is_default LIMIT 1))
      AND pp.product_id = p.id
      AND pp.effective_from <= (now() AT TIME ZONE 'UTC')
      AND (pp.effective_to IS NULL OR pp.effective_to >= date_trunc('day', (now() AT TIME ZONE 'UTC')))
WHERE s.deleted_at IS NULL
"""

# What a retailer owes each supplier, line by line, as the supplier's ledger counts it (ledger/service.py): one row per
# (retailer, line), so every query on this view filters by retailer_id. Lines are the entries the supplier recorded in
# an account linked to the retailer (opening balances, offline orders and payments; voided ones are left out, as are
# offline retailers' accounts until linked), and the retailer's online orders as their sent invoices (sent_invoices():
# not drafts, and not offline invoices, which count through their entry). An entry's day is entry_date, the business
# day the supplier recorded it on; an online order has invoiced_at instead (UTC), whose business day the retailer
# service works out. The supplier's notes and void reasons stay with the supplier.
RETAILER_LEDGER = """
CREATE OR REPLACE VIEW public.retailer_ledger AS
SELECT a.retailer_id     AS retailer_id,
       a.supplier_id     AS supplier_id,
       e.entry_type      AS kind,
       e.entry_date      AS entry_date,
       CAST(NULL AS TIMESTAMP) AS invoiced_at,
       e.amount          AS amount,
       e.reference       AS reference,
       e.payment_mode    AS payment_mode,
       e.collected_by    AS collected_by,
       e.invoice_id      AS invoice_id,
       o.order_number    AS order_number,
       i.invoice_number  AS invoice_number,
       e.created_at      AS recorded_at
FROM supplier.ledger_entries e
JOIN supplier.ledger_accounts a ON a.id = e.account_id
LEFT JOIN supplier.invoices i ON i.id = e.invoice_id
LEFT JOIN supplier.orders o ON o.id = i.order_id
WHERE a.retailer_id IS NOT NULL AND e.voided_at IS NULL
UNION ALL
SELECT i.retailer_id     AS retailer_id,
       i.supplier_id     AS supplier_id,
       'OnlineOrder'     AS kind,
       CAST(NULL AS DATE) AS entry_date,
       i.invoice_date    AS invoiced_at,
       i.grand_total     AS amount,
       CAST(NULL AS VARCHAR(64))  AS reference,
       CAST(NULL AS VARCHAR(20))  AS payment_mode,
       CAST(NULL AS VARCHAR(120)) AS collected_by,
       i.id              AS invoice_id,
       o.order_number    AS order_number,
       i.invoice_number  AS invoice_number,
       i.invoice_date    AS recorded_at
FROM supplier.invoices i
JOIN supplier.orders o ON o.id = i.order_id
WHERE i.retailer_id IS NOT NULL AND i.ledger_account_id IS NULL AND i.status <> 'Draft'
"""

RETAILER_UPI_PAYEES = """
CREATE OR REPLACE VIEW public.retailer_upi_payees AS
SELECT sc.retailer_id, sc.supplier_id, s.upi_id, s.upi_merchant_name
FROM retailer.supplier_connections sc
JOIN supplier.suppliers s ON s.id = sc.supplier_id
WHERE s.deleted_at IS NULL AND s.is_active AND s.email_verified_at IS NOT NULL
  AND s.upi_id IS NOT NULL AND s.upi_merchant_name IS NOT NULL
"""

RETAILER_PAYMENT_TERMS = """
CREATE OR REPLACE VIEW public.retailer_payment_terms AS
SELECT retailer_id, supplier_id, payment_reminder_days, payment_reminder_since
FROM supplier.ledger_accounts
WHERE retailer_id IS NOT NULL AND payment_reminder_days > 0
"""

# Besides reading the views: the retailer service places orders, cancels pending ones, accepts sent invoices, and
# redeems connection codes (retailers/connection_codes.py): it finds the code, locks its row, and marks it used. It
# also tells the supplier of the orders placed and invoices accepted (notifications/service.py): it adds those rows to
# supplier_notifications, and can't read, change or delete any.
GRANTS = (
    "GRANT USAGE ON SCHEMA public, supplier TO retailer_svc",
    "GRANT SELECT, INSERT ON supplier.orders, supplier.order_items TO retailer_svc",
    "GRANT UPDATE (status, updated_at) ON supplier.orders TO retailer_svc",
    "GRANT USAGE ON SEQUENCE supplier.orders_id_seq, supplier.order_items_id_seq TO retailer_svc",
    "GRANT SELECT ON supplier.invoices, supplier.invoice_lines TO retailer_svc",
    "GRANT UPDATE (status, updated_at) ON supplier.invoices TO retailer_svc",
    "GRANT SELECT, UPDATE (used_at, used_by_retailer_id) ON supplier.supplier_connection_codes TO retailer_svc",
    "GRANT SELECT, INSERT, UPDATE, DELETE ON supplier.cart_holds TO retailer_svc",
    "GRANT SELECT (product_id, reserved_quantity, available_quantity), UPDATE (reserved_quantity, available_quantity, last_updated) ON supplier.inventory TO retailer_svc",
    "GRANT INSERT ON supplier.supplier_notifications TO retailer_svc",
    "GRANT USAGE ON SEQUENCE supplier.supplier_notifications_id_seq TO retailer_svc",
)


def should_refresh(dialect: str, revision_argument: str | None, current_heads: Sequence[str],
                   newest_heads: Sequence[str]) -> bool:
    """True when an Alembic command has just left a PostgreSQL database at the newest revision.

    revision_argument is None for commands that don't move the database (current, check, revision --autogenerate).
    A downgrade, or an upgrade to an older revision, doesn't end at the newest heads, and older schemas may lack
    what the views read.
    """
    return dialect == "postgresql" and revision_argument is not None and set(current_heads) == set(newest_heads)


def refresh_shared_views(connection: Connection) -> list[tuple[int, str]]:
    """Creates or replaces the views, and grants the retailer service its access. PostgreSQL only; doesn't commit.

    Returns (logging level, message) pairs describing what it did, for the upgrade's output.
    """
    log: list[tuple[int, str]] = []
    connection.exec_driver_sql(SUPPLIER_DIRECTORY)
    views = ["public.retailer_supplier_directory"]

    if connection.scalar(text("SELECT to_regclass('retailer.supplier_connections')")) is None:
        log.append((logging.WARNING, (
            "Skipped view public.retailer_products: retailer.supplier_connections doesn't exist yet. "
            "Run the retailer service's migration (flask --app wsgi db upgrade), then `flask db upgrade` here again."
        )))
    else:
        connection.exec_driver_sql(RETAILER_PRODUCTS)
        views.append("public.retailer_products")
        connection.exec_driver_sql(RETAILER_UPI_PAYEES)
        views.append("public.retailer_upi_payees")
    connection.exec_driver_sql(RETAILER_LEDGER)
    views.append("public.retailer_ledger")
    connection.exec_driver_sql(RETAILER_PAYMENT_TERMS)
    views.append("public.retailer_payment_terms")
    log.insert(0, (logging.INFO, f"Created or updated view(s): {', '.join(views)}."))

    if connection.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :role"), {"role": RETAILER_ROLE}) is None:
        log.append((logging.INFO, (
            f"No {RETAILER_ROLE} login, so no grants (fine when both services use the same login). The retailer "
            f"service's sql/01_retailer_schema.sql creates it; the next `flask db upgrade` then grants its access."
        )))
    else:
        connection.exec_driver_sql(f"GRANT SELECT ON {', '.join(views)} TO {RETAILER_ROLE}")
        for grant in GRANTS:
            connection.exec_driver_sql(grant)
        log.append((logging.INFO, (
            f"Granted {RETAILER_ROLE} its access to the views, orders, invoices, connection codes and notifications."
        )))
    return log
