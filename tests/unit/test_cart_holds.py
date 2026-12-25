from datetime import timedelta

import pytest

from supplier_service.common.base_model import utcnow
from supplier_service.common.errors import ApiError
from supplier_service.extensions.database import db
from supplier_service.inventory.models import CartHold
from supplier_service.invoices.schemas import InvoiceLineInput
from supplier_service.invoices.service import send_invoice
from supplier_service.notifications.models import SupplierNotification
from .factories import make_order, make_product, make_retailer


def test_active_holds_protect_stock_without_reorder_alerts(call, supplier):
    product = make_product(supplier, stock=50)
    for retailer, minutes, units in [(1, 15, 10), (2, 15, 31), (3, -1, 8)]:
        db.session.add(CartHold(product_id=product.id, retailer_id=retailer, supplier_id=supplier.id,
                                quantity=units, expires_at=utcnow() + timedelta(minutes=minutes)))
    db.session.commit()
    item = call("GET", "/api/inventory").json["items"][0]
    assert (item["onHand"], item["reserved"], item["cartReserved"], item["available"]) == (50, 0, 41, 9)
    assert not item["isLowStock"]
    catalogue = call("GET", "/api/products").json["items"][0]
    assert catalogue["available"] == 9 and not catalogue["isLowStock"]
    assert call("GET", "/api/inventory/summary").json["totalCartReserved"] == 41
    response = call("POST", f"/api/inventory/{product.id}/adjust", {"type": "StockRemoved", "quantity": 10})
    assert response.status_code == 400 and "only 9 available" in response.json["message"]
    assert db.session.query(SupplierNotification).count() == 0


def test_invoice_can_use_its_own_units_but_no_other_holds(supplier, fixed_rates):
    make_retailer(supplier)
    product = make_product(supplier, stock=20)
    order = make_order(supplier, [(product, 5, "12")])
    make_order(supplier, [(product, 6, "12")], number="ORD-2")
    db.session.add(CartHold(product_id=product.id, retailer_id=2, supplier_id=supplier.id,
                            quantity=9, expires_at=utcnow() + timedelta(minutes=15)))
    db.session.commit()
    with pytest.raises(ApiError, match="only 5 available"):
        send_invoice(order, [InvoiceLineInput(order_line_id=order.items[0].id, invoiced_quantity=6)])
    send_invoice(order, [InvoiceLineInput(order_line_id=order.items[0].id, invoiced_quantity=5)])
    assert product.inventory.on_hand_quantity == 15
    assert product.inventory.reserved_quantity == 6


def test_migration_reconciles_existing_orders_without_double_counting():
    import runpy
    from pathlib import Path
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = runpy.run_path(str(Path(__file__).resolve().parents[2] / "migrations/versions/0045_cart_holds.py"))
    with sa.create_engine("sqlite://").begin() as connection:
        execute = connection.exec_driver_sql
        execute("CREATE TABLE products (id INTEGER PRIMARY KEY)")
        execute("CREATE TABLE inventory (product_id INTEGER, on_hand_quantity INTEGER, "
                "reserved_quantity INTEGER, available_quantity INTEGER)")
        execute("CREATE TABLE orders (id INTEGER, status TEXT)")
        execute("CREATE TABLE order_items (order_id INTEGER, product_id INTEGER, quantity INTEGER)")
        execute("INSERT INTO inventory VALUES (1, 50, 10, 40), (2, 20, 0, 20)")
        execute("INSERT INTO orders VALUES (1, 'Pending'), (2, 'Cancelled'), (3, 'Pending')")
        execute("INSERT INTO order_items VALUES (1,1,10), (2,1,5), (3,2,4)")
        with Operations.context(MigrationContext.configure(connection)):
            migration["upgrade"]()
            assert execute("SELECT * FROM inventory ORDER BY product_id").all() == [(1, 50, 10, 40), (2, 20, 4, 16)]
            assert execute("SELECT * FROM cart_holds").all() == []
            migration["downgrade"]()
            assert not sa.inspect(connection).has_table("cart_holds")
