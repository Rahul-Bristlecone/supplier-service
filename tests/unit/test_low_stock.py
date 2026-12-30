"""Low stock (inventory/service.py:is_low_stock): a product's available stock at or below its reorder level. The app
shows such a product's code in red on orders, Edit Order, Create Invoice, the inventory list and the products list."""

import pytest

from supplier_service.catalogue.models import Product
from supplier_service.extensions.database import db
from supplier_service.inventory.service import is_low_stock, reserve

from .factories import inventory_of, make_category, make_order, make_product, make_retailer, offline_account, set_price, standard_group


@pytest.mark.parametrize("available, level, low", [
    (11, 10, False), (10, 10, True), (3, 10, True), (0, 0, True), (1, 0, False), (None, 5, True),
])
def test_low_means_available_at_or_below_the_reorder_level(available, level, low):
    assert is_low_stock(available, level) is low


# -- the reorder level on products -----------------------------------------------------------------------


def product_body(category, **fields) -> dict:
    return {"productCode": "TEA-01", "name": "Tea", "categoryId": category.id, "measurementType": "Count", "packageQuantity": 1, "packageUom": "Piece", "unitOfMeasure": "Box", "status": "Active", **fields}


def test_a_new_product_has_a_reorder_level_of_10_unless_given(call, supplier):
    category = make_category(supplier)

    default = call("POST", "/api/products", product_body(category)).json
    chosen = call("POST", "/api/products", product_body(category, productCode="TEA-02", reorderLevel=25)).json

    assert (default["reorderLevel"], chosen["reorderLevel"]) == (10, 25)


def test_an_edit_changes_the_reorder_level_or_keeps_it_when_left_out(call, supplier):
    category = make_category(supplier)
    product_id = call("POST", "/api/products", product_body(category, reorderLevel=25)).json["id"]

    kept = call("PUT", f"/api/products/{product_id}", product_body(category, name="Green Tea")).json
    changed = call("PUT", f"/api/products/{product_id}", product_body(category, reorderLevel=0)).json

    assert (kept["name"], kept["reorderLevel"], changed["reorderLevel"]) == ("Green Tea", 25, 0)


@pytest.mark.parametrize("value", [-1, 1.5, "ten", True, 1_000_001, float("inf"), float("-inf"), float("nan")])
def test_a_reorder_level_is_a_whole_number_from_0_to_a_million(call, supplier, value):
    # Infinity (1e400 in JSON) and NaN are refused like the rest; they used to fail int() in the check (500).
    response = call("POST", "/api/products", product_body(make_category(supplier), reorderLevel=value))
    assert response.status_code == 400
    assert "Reorder level must be a whole number from 0 to 1,000,000." in response.json["message"]


# -- the screens' data -----------------------------------------------------------------------------------


def test_the_inventory_list_flags_products_low_on_available_stock(call, supplier):
    make_product(supplier, "PLENTY", stock=50)
    reserved = make_product(supplier, "RESERVED", stock=50)
    reserve(inventory_of(reserved), 45)  # 5 available: what pending orders reserve doesn't count
    db.session.commit()

    items = {item["productCode"]: item for item in call("GET", "/api/inventory").json["items"]}

    assert (items["PLENTY"]["isLowStock"], items["PLENTY"]["reorderLevel"]) == (False, 10)
    assert (items["RESERVED"]["isLowStock"], items["RESERVED"]["available"]) == (True, 5)


def test_the_products_list_flags_products_low_on_available_stock(call, supplier):
    make_product(supplier, "PLENTY", stock=50)
    reserved = make_product(supplier, "RESERVED", stock=50)
    reserve(inventory_of(reserved), 45)  # 5 available: on hand is still 50
    db.session.commit()

    products = {p["productCode"]: p for p in call("GET", "/api/products").json["items"]}

    assert (products["PLENTY"]["available"], products["PLENTY"]["isLowStock"]) == (50, False)
    assert (products["RESERVED"]["currentStock"], products["RESERVED"]["available"]) == (50, 5)
    assert (products["RESERVED"]["reorderLevel"], products["RESERVED"]["isLowStock"]) == (10, True)


def test_a_saved_product_says_whether_it_is_low_on_stock(call, supplier):
    category = make_category(supplier)

    created = call("POST", "/api/products", product_body(category, initialStock=4)).json
    edited = call("PUT", f"/api/products/{created['id']}", product_body(category, reorderLevel=3)).json

    assert (created["available"], created["reorderLevel"], created["isLowStock"]) == (4, 10, True)
    assert (edited["available"], edited["reorderLevel"], edited["isLowStock"]) == (4, 3, False)


def test_an_orders_lines_flag_low_stock_by_each_products_own_level(call, supplier):
    make_retailer(supplier, 3)
    cola = make_product(supplier, "COLA", stock=30)
    tea = make_product(supplier, "TEA", stock=30)
    db.session.get(Product, tea.id).reorder_level = 25
    db.session.commit()
    order = make_order(supplier, [(cola, 5, "10.00"), (tea, 5, "10.00")], retailer_id=3)  # reserves 5 of each

    lines = {line["productCode"]: line for line in call("GET", f"/api/orders/{order.id}").json["lines"]}

    assert (lines["COLA"]["available"], lines["COLA"]["reorderLevel"], lines["COLA"]["isLowStock"]) == (25, 10, False)
    assert (lines["TEA"]["available"], lines["TEA"]["reorderLevel"], lines["TEA"]["isLowStock"]) == (25, 25, True)


def test_edit_orders_product_lookup_flags_low_stock(call, supplier):
    make_retailer(supplier, 3)
    cola = make_product(supplier, "COLA", stock=30)
    order = make_order(supplier, [(cola, 1, "10.00")], retailer_id=3)
    make_product(supplier, "WATER", stock=4)

    found = call("GET", f"/api/orders/{order.id}/product-lookup?code=water").json

    assert (found["available"], found["reorderLevel"], found["isLowStock"]) == (4, 10, True)


def test_the_offline_invoices_product_search_flags_low_stock(call, supplier):
    low = make_product(supplier, "LOW", name="A Low One", stock=2)
    set_price(standard_group(supplier), low, "5.00")
    make_product(supplier, "OK", name="B Plenty", stock=200)
    offline_account(supplier)

    products = {p["productCode"]: p for p in call("GET", "/api/ledger/invoice-products").json}

    assert (products["LOW"]["isLowStock"], products["OK"]["isLowStock"]) == (True, False)
    assert products["LOW"]["reorderLevel"] == 10
