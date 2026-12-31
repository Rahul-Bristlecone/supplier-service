"""How many SQL statements the busiest endpoints take: never one per row.

Each test counts the statements of some GET requests with a little data, adds more of the same kind, and counts again:
the numbers must not change. Use a page large enough for both samples to compare the same pagination path. A loop that queries per order, invoice line, product or ledger entry (an N+1) fails it.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, select

from supplier_service.catalogue.models import ProductContent
from supplier_service.common.security import issue_token
from supplier_service.extensions.database import db
from supplier_service.invoices.schemas import InvoiceLineInput
from supplier_service.invoices.service import save_draft, send_invoice
from supplier_service.ledger.models import EntryType, LedgerAccount
from supplier_service.ledger.offline_invoices import Line, create_offline_invoice
from supplier_service.ledger.service import ensure_online_accounts
from supplier_service.notes.models import RetailerNote
from supplier_service.notifications.models import NotificationKind, SupplierNotification

from supplier_service.auth.roles import Role

from .conftest import signed_in_user
from .factories import (
    ledger_entry, make_category, make_group, make_order, make_product, make_retailer, make_user, offline_account,
    set_price, standard_group,
)


@pytest.fixture
def statements(app, supplier):
    """statements(url): how many SQL statements GET url takes, signed in as the supplier's owner (it must answer 200).
    Like a real request, each has its own app context and so its own database session."""
    client = app.test_client()

    def count(url: str) -> int:
        headers = {"Authorization": f"Bearer {issue_token(signed_in_user(supplier))[0]}"}
        seen = []

        def listener(conn, cursor, statement, parameters, context, executemany):
            seen.append(statement)

        event.listen(db.engine, "before_cursor_execute", listener)
        try:
            with app.app_context():
                response = client.get(url, headers=headers)
        finally:
            event.remove(db.engine, "before_cursor_execute", listener)
        assert response.status_code == 200, (url, response.json)
        return len(seen)

    return count


def counts(statements, urls) -> dict[str, int]:
    return {url: statements(url) for url in urls}


@pytest.fixture
def catalogue(supplier):
    """Three products with stock and a Standard price, and three connected retailers."""
    products = [make_product(supplier, f"P{n}", stock=1000) for n in range(3)]
    for product in products:
        set_price(standard_group(supplier), product, "10.00")
    for retailer_id in (1, 2, 3):
        make_retailer(supplier, retailer_id, name=f"Retailer {retailer_id} Mart")
    return products


def add_orders(supplier, products, first: int, count: int) -> None:
    """Orders across the retailers: pending ones, pending with a draft, and sent invoices with an added product."""
    for n in range(first, first + count):
        order = make_order(
            supplier, [(products[0], 2, "10"), (products[1], 1, "20")], retailer_id=1 + (n // 3) % 3,
            number=f"ORD-{n:04d}", order_date=datetime(2026, 11, 1) + timedelta(hours=n),
        )
        if n % 3 == 1:
            lines = [InvoiceLineInput(order_line_id=item.id, invoiced_quantity=item.quantity) for item in order.items]
            send_invoice(order, lines + [InvoiceLineInput(product_code=products[2].product_code, invoiced_quantity=1)])
        elif n % 3 == 2:
            save_draft(order, [InvoiceLineInput(order_line_id=order.items[0].id, invoiced_quantity=1)])
        db.session.commit()


def test_authenticating_a_request_takes_one_query(statements, supplier):
    # The user and their supplier are read together (common/security.py:require_supplier); /me reads nothing else.
    assert statements("/api/auth/me") == 1


def test_small_lists_skip_the_count_and_only_count_when_total_is_unknown(statements, supplier):
    make_retailer(supplier, 1)
    for n in range(10):
        make_product(supplier, f"P{n}", stock=1)

    # Authentication and page, plus one parts query for the displayed products.
    assert statements("/api/retailers") == 2
    assert statements("/api/products") == 3
    assert statements("/api/products?pageSize=10") == 3
    assert statements("/api/products?pageSize=5") == 4
    assert statements("/api/products?pageSize=5&page=2") == 3
    assert statements("/api/retailers?search=absent") == 2
    assert statements("/api/retailers?page=2") == 3


def test_order_and_invoice_lists_dont_query_per_order(statements, supplier, catalogue, fixed_rates):
    urls = [
        "/api/orders?pageSize=50", "/api/orders?search=mart&sortBy=status&pageSize=50", "/api/orders?circleId=1&locationId=1", "/api/orders/queue", "/api/dashboard",
        "/api/invoices", "/api/invoices/to-pack",
    ]
    add_orders(supplier, catalogue, 0, 3)
    before = counts(statements, urls)

    add_orders(supplier, catalogue, 3, 18)

    assert counts(statements, urls) == before


def test_an_order_doesnt_query_per_added_product(statements, supplier, catalogue, fixed_rates):
    extra = [make_product(supplier, f"X{n}", stock=50) for n in range(4)]
    order = make_order(supplier, [(catalogue[0], 2, "10")])

    def plan(added):
        save_draft(order, [InvoiceLineInput(order_line_id=order.items[0].id, invoiced_quantity=2)] + [
            InvoiceLineInput(product_code=product.product_code, invoiced_quantity=1, unit_price=Decimal("5"))
            for product in added
        ])
        db.session.commit()

    plan(extra[:1])
    before = statements(f"/api/orders/{order.id}")

    plan(extra)

    assert statements(f"/api/orders/{order.id}") == before


def test_edit_orders_product_search_doesnt_query_per_product(statements, supplier, catalogue):
    gold = make_group(supplier, "Gold")
    make_retailer(supplier, 4, group=gold)
    order = make_order(supplier, [(catalogue[0], 2, "10")], retailer_id=4)
    urls = [f"/api/orders/{order.id}/product-search", f"/api/orders/{order.id}/product-search?search=P"]
    before = counts(statements, urls)

    for n in range(3, 20):
        product = make_product(supplier, f"P{n}", stock=n)
        if n % 3:  # some priced in the retailer's group, some in Standard only, some in neither
            set_price(standard_group(supplier), product, "12.00")
        if n % 2:
            set_price(gold, product, "11.00")

    assert counts(statements, urls) == before


def test_catalogue_and_price_lists_dont_query_per_product(statements, supplier, catalogue):
    wholesale = make_group(supplier, "Wholesale")
    urls = [
        "/api/products?pageSize=50", "/api/products/all", "/api/inventory?pageSize=50", "/api/inventory/summary", "/api/pricegroups",
        "/api/pricegroups/matrix?pageSize=50", f"/api/pricegroups/{wholesale.id}/prices?pageSize=50", "/api/ledger/invoice-products",
        "/api/retailers",
    ]
    combo = make_product(supplier, "COMBO-1", stock=0)  # a combo of the first two (inventory/combos.py)
    db.session.add_all(ProductContent(combo_product_id=combo.id, part_product_id=part.id, quantity=1) for part in catalogue[:2])
    db.session.commit()
    before = counts(statements, urls)

    for n in range(3, 20):
        product = make_product(supplier, f"P{n}", stock=n)
        if n % 4:  # some have no Standard price
            set_price(standard_group(supplier), product, "12.00")
        if n % 2:
            set_price(wholesale, product, "11.00")
        if n % 3 == 0:  # more combos, of up to three products each
            db.session.add_all(
                ProductContent(combo_product_id=product.id, part_product_id=part.id, quantity=2) for part in catalogue[: n % 4 + 1]
            )
            db.session.commit()
    for retailer_id in range(4, 12):
        make_retailer(supplier, retailer_id, group=wholesale if retailer_id % 2 else None, gst=retailer_id % 3 == 0)

    assert counts(statements, urls) == before
    assert before["/api/products/all"] == 2  # signing in, and one query: the columns it sends and whether each is a combo


def test_ledger_reads_dont_query_per_account_or_entry(statements, supplier, catalogue, fixed_rates):
    shop = offline_account(supplier, "Shree Kirana Stores")
    today = date.today()

    def add_history(invoices: int) -> None:
        ledger_entry(shop, EntryType.PAYMENT, "100", today, payment_mode="Cash")
        for _ in range(invoices):  # each one an OfflineOrder entry whose description names its order
            create_offline_invoice(shop, [Line(catalogue[0].id, 1, Decimal("10"))], gst_applicable=True, notes=None)
        db.session.commit()

    def add_accounts(names) -> None:
        for name in names:
            account = offline_account(supplier, name)
            ledger_entry(account, EntryType.OPENING_BALANCE, "500", today - timedelta(days=30))
            ledger_entry(account, EntryType.PAYMENT, "50", today, payment_mode="Upi")

    add_history(1)
    add_accounts(["Shop A"])
    ensure_online_accounts(supplier.id)  # so no request below creates accounts (and counts the inserts)
    urls = [
        "/api/ledger/accounts", f"/api/ledger/accounts?productId={catalogue[0].id}",
        "/api/ledger/accounts/all", "/api/ledger/products", "/api/ledger/summary",
        "/api/ledger/accounts?includeSummary=true",
        f"/api/ledger/summary?productId={catalogue[0].id}", "/api/ledger/daybook",
        f"/api/ledger/accounts/{shop.id}/statement?from=2020-01-01", f"/api/ledger/accounts/{shop.id}/statement?all=true",
        f"/api/ledger/accounts/{shop.id}/payments",
    ]
    before = counts(statements, urls)

    combined = statements("/api/ledger/accounts?includeSummary=true")
    assert combined < statements("/api/ledger/accounts") + statements("/api/ledger/summary")

    add_history(6)
    add_accounts([f"Shop {n}" for n in range(10)])

    assert counts(statements, urls) == before


def test_category_lists_cost_the_same_however_deep_the_tree(statements, supplier):
    """The Categories page's tree and the category drop-downs (catalogue/routes.py): each category's parent, for its
    name, comes in one more query for the whole list, however many levels there are."""
    top = make_category(supplier, "Top")
    make_category(supplier, "Child", parent=top)
    urls = ["/api/categories?pageSize=50", "/api/categories/all"]
    before = counts(statements, urls)

    parent = top
    for n in range(12):
        parent = make_category(supplier, f"Level {n:02d}", parent=parent)
        make_category(supplier, f"Leaf {n:02d}", parent=parent)

    assert counts(statements, urls) == before


def test_notes_cost_the_same_however_many_and_whoever_they_are_on(statements, supplier):
    """The Notes page's list (notes/routes.py): online retailers' names come in the same query."""
    shops = [offline_account(supplier, "Shree Kirana Stores")]
    make_retailer(supplier, 1)
    ensure_online_accounts(supplier.id)

    def add_notes(count: int) -> None:
        accounts = [*shops, *db.session.scalars(select(LedgerAccount).where(LedgerAccount.retailer_id.is_not(None)))]
        for n in range(count):
            db.session.add(RetailerNote(account_id=accounts[n % len(accounts)].id, description=f"Note {n}"))
        db.session.commit()

    add_notes(2)
    before = statements("/api/notes")

    for n in range(2, 6):
        make_retailer(supplier, n, name=f"Mart {n}")
        shops.append(offline_account(supplier, f"Shop {n}"))
    ensure_online_accounts(supplier.id)
    add_notes(20)

    assert statements("/api/notes") == before


def test_notifications_cost_the_same_however_many(statements, supplier):
    """Three statements on a steady poll cover sign-in, expiry lookup, and the list with its unread count.
    Product codes and payment accounts come joined to the rows."""
    shop = offline_account(supplier)

    def add(count: int) -> None:
        for n in range(count):
            db.session.add(SupplierNotification(
                supplier_id=supplier.id, kind=NotificationKind.ORDER_PLACED, audience="orders.view",
                title=f"New order ORD-{n:04d}", message="Green Valley Mart ordered 1 product, ₹10.00.",
            ))
            payment = ledger_entry(shop, EntryType.PAYMENT, 100, date(2026, 12, 1), payment_mode="Cash")
            db.session.add(SupplierNotification(
                supplier_id=supplier.id, kind=NotificationKind.PAYMENT_RECORDED, audience="ledger.salesman_payments",
                title="Payment recorded: Shree Kirana Stores", ledger_entry_id=payment.id,
                message="Vikram Singh recorded a payment of ₹100.00 (Cash) from Shree Kirana Stores.",
            ))
        db.session.commit()

    add(2)
    before = statements("/api/notifications")
    add(60)

    assert statements("/api/notifications") == before == 3
    owner = signed_in_user(supplier)
    owner.notifications_cleared_at = datetime(2026, 1, 1)  # after Clear All: the same, filtered
    db.session.commit()
    assert statements("/api/notifications") == 3


def test_the_data_export_doesnt_query_per_row(statements, supplier, catalogue, fixed_rates):
    """Export My Data (export/service.py): every sheet at once costs the same with more of everything, and the account
    alone costs nothing beyond signing in."""
    wholesale = make_group(supplier, "Wholesale")
    shop = offline_account(supplier, "Shree Kirana Stores")

    def add_data(first: int, count: int) -> None:
        add_orders(supplier, catalogue, first, count)
        for n in range(first, first + count):
            make_user(supplier, Role.PACKER, name=f"Staff {n}")
            product = make_product(supplier, f"E{n}", stock=n + 1, category=make_category(supplier, f"Category {n}"))
            set_price(wholesale, product, "9.00")
            make_retailer(supplier, 100 + n, group=wholesale if n % 2 else None)
            offline_account(supplier, f"Shop {n}")
            ledger_entry(shop, EntryType.PAYMENT, "10", date.today(), payment_mode="Cash", voided=n % 3 == 0)
            create_offline_invoice(shop, [Line(catalogue[0].id, 1, Decimal("10"))], gst_applicable=True, notes=None)
            db.session.add(RetailerNote(account_id=shop.id, description=f"Note {n}"))
        db.session.commit()
        ensure_online_accounts(supplier.id)  # so no request below creates accounts (and counts the inserts)

    add_data(0, 3)
    urls = ["/api/supplier/profile/export", "/api/supplier/profile/export?sections=account"]
    before = counts(statements, urls)

    add_data(3, 18)

    assert counts(statements, urls) == before
    assert before["/api/supplier/profile/export?sections=account"] == 1
