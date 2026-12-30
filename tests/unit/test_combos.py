"""Combos (inventory/combos.py): products a supplier packs from other products ahead of orders, with stock of their
own. What's in one (Edit Product's contents), Pack and Unpack on Inventory, and what the rest of the API shows of them."""

from types import SimpleNamespace

import pytest
from sqlalchemy import event, select
from sqlalchemy.dialects.postgresql import psycopg2

from supplier_service.catalogue.models import Product, ProductContent
from supplier_service.extensions.database import db
from supplier_service.inventory import combos
from supplier_service.inventory.models import InventoryTransaction, ReferenceType
from supplier_service.notifications.models import NotificationKind, SupplierNotification

from .factories import inventory_of, make_category, make_product, reloaded

NOT_FOUND_PART = "A product in the contents wasn't found."
QUANTITY_RULE = "The quantity of a product in a combo must be a whole number from 1 to 1,000."
PACK_QUANTITY_RULE = "Quantity must be a whole number from 1 to 1,000,000."


@pytest.fixture
def shelf(supplier):
    """Shampoo (100 in stock), Conditioner (40) and a Comb (12), and two products to make combos of: the duo and the
    kit, with no stock and no contents yet."""
    category = make_category(supplier, "Hair care")

    def product(code, name, stock):
        return make_product(supplier, code, name=name, stock=stock, category=category)

    return SimpleNamespace(
        category=category,
        shampoo=product("SH-1", "Shampoo", 100), conditioner=product("CO-1", "Conditioner", 40),
        comb=product("CB-1", "Comb", 12),
        duo=product("DUO-2", "Shampoo + Conditioner", 0), kit=product("KIT-3", "Hair care kit", 0),
    )


def lines(*pairs) -> list[dict]:
    return [{"productId": product.id, "quantity": quantity} for product, quantity in pairs]


def edit(call, shelf, product, contents=..., **fields):
    """PUT the product as it is, with these contents (left out when not given) and any field changed."""
    body = {
        "productCode": product.product_code, "name": product.product_name, "categoryId": shelf.category.id,
        "measurementType": "Count", "packageQuantity": 1, "packageUom": "Piece", "unitOfMeasure": "pcs", "status": "Active",
    } | fields
    if contents is not ...:
        body["contents"] = contents
    return call("PUT", f"/api/products/{product.id}", body)


def contents_of(product) -> list[tuple[int, int]]:
    return [(c.part_product_id, c.quantity) for c in db.session.scalars(
        select(ProductContent).where(ProductContent.combo_product_id == product.id).order_by(ProductContent.id)
    )]


def stock(*products) -> list[int]:
    return [inventory_of(product).on_hand_quantity for product in products]


def pack(call, product, quantity, action="pack"):
    return call("POST", f"/api/inventory/{product.id}/{action}", {"quantity": quantity})


@pytest.fixture
def kit(call, shelf):
    """The kit holds 2 Shampoos, a Conditioner and a Comb, given in that order."""
    response = edit(call, shelf, shelf.kit, lines((shelf.shampoo, 2), (shelf.conditioner, 1), (shelf.comb, 1)))
    assert response.status_code == 200, response.json
    return shelf.kit


# -- what's in a combo -----------------------------------------------------------------------------


def test_edit_product_gives_a_product_its_contents_in_the_order_given(call, shelf, kit):
    expected = [
        {"productId": shelf.shampoo.id, "productCode": "SH-1", "productName": "Shampoo", "quantity": 2},
        {"productId": shelf.conditioner.id, "productCode": "CO-1", "productName": "Conditioner", "quantity": 1},
        {"productId": shelf.comb.id, "productCode": "CB-1", "productName": "Comb", "quantity": 1},
    ]
    response = edit(call, shelf, shelf.kit, lines((shelf.shampoo, 2), (shelf.conditioner, 1), (shelf.comb, 1)))

    assert response.json["contents"] == expected
    listed = {item["productCode"]: item["contents"] for item in call("GET", "/api/products").json["items"]}
    assert listed["KIT-3"] == expected
    assert listed["SH-1"] == listed["DUO-2"] == []  # ordinary products


def add(call, shelf, code, initial_stock, contents, **fields):
    """POST a new product with this Initial Stock and these contents."""
    return call("POST", "/api/products", {
        "productCode": code, "name": "Travel duo", "categoryId": shelf.category.id, "initialStock": initial_stock,
        "measurementType": "Count", "packageQuantity": 1, "packageUom": "Piece", "contents": contents,
    } | fields)


def test_a_new_combos_initial_stock_is_packed_from_its_contents(call, shelf):
    """As the warehouse packs it: 1 Shampoo and 2 Conditioners in each, 10 packed take 10 Shampoos and 20 Conditioners."""
    response = add(call, shelf, "DUO-9", 10, lines((shelf.shampoo, 1), (shelf.conditioner, 2)))

    assert response.status_code == 201, response.json
    assert [line["productCode"] for line in response.json["contents"]] == ["SH-1", "CO-1"]
    assert response.json["currentStock"] == 10
    duo = db.session.scalar(select(Product).where(Product.product_code == "DUO-9"))
    assert stock(duo, shelf.shampoo, shelf.conditioner) == [10, 90, 20]
    moved = {
        t.product_id: (t.transaction_type, t.quantity, t.reference_type, t.reference_id, t.remarks)
        for t in db.session.scalars(select(InventoryTransaction).where(InventoryTransaction.reference_id == "DUO-9"))
    }
    assert moved == {
        duo.id: ("StockAdded", 10, ReferenceType.COMBO_PACK, "DUO-9", "Packed from 10 × SH-1, 20 × CO-1"),
        shelf.shampoo.id: ("StockRemoved", 10, ReferenceType.COMBO_PACK, "DUO-9", "Packed into 10 × DUO-9 (Travel duo)"),
        shelf.conditioner.id: ("StockRemoved", 20, ReferenceType.COMBO_PACK, "DUO-9", "Packed into 10 × DUO-9 (Travel duo)"),
    }
    history = db.session.scalars(select(InventoryTransaction.reference_type).where(InventoryTransaction.product_id == duo.id))
    assert history.all() == [ReferenceType.COMBO_PACK]  # and no opening stock besides


def test_a_new_combo_without_enough_of_a_part_isnt_created(call, shelf):
    response = add(call, shelf, "DUO-9", 21, lines((shelf.shampoo, 1), (shelf.conditioner, 2)))  # 42 needed, 40 there

    assert (response.status_code, response.json["message"]) == (
        400, "Not enough Conditioner (CO-1) to pack 21: it takes 42, and 40 are available.",
    )
    assert db.session.scalar(select(Product).where(Product.product_code == "DUO-9")) is None
    assert stock(shelf.shampoo, shelf.conditioner) == [100, 40]


def test_a_new_combo_with_no_initial_stock_takes_nothing(call, shelf):
    response = add(call, shelf, "DUO-9", 0, lines((shelf.shampoo, 1), (shelf.conditioner, 1)))

    assert (response.status_code, response.json["currentStock"]) == (201, 0)
    assert stock(shelf.shampoo, shelf.conditioner) == [100, 40]


def test_a_new_combos_initial_stock_is_at_most_what_pack_combo_packs(call, shelf):
    response = add(call, shelf, "DUO-9", 1_000_001, lines((shelf.shampoo, 1)))

    assert (response.status_code, response.json["message"]) == (
        400, "A combo's Initial Stock is packed from its contents: a whole number from 0 to 1,000,000.",
    )
    assert db.session.scalar(select(Product).where(Product.product_code == "DUO-9")) is None


def test_a_new_ordinary_products_initial_stock_is_opening_stock(call, shelf):
    response = add(call, shelf, "SH-2", 1_000_001, [])

    assert (response.status_code, response.json["currentStock"]) == (201, 1_000_001)
    assert stock(shelf.shampoo, shelf.conditioner) == [100, 40]


def test_packing_a_new_combo_that_takes_a_part_to_its_reorder_level_tells_the_business(call, shelf):
    add(call, shelf, "DUO-9", 2, lines((shelf.comb, 1)))  # combs 12 -> 10, the default reorder level

    told = db.session.scalars(
        select(SupplierNotification.product_id).where(SupplierNotification.kind == NotificationKind.LOW_STOCK)
    ).all()
    assert told == [shelf.comb.id]


def test_contents_left_out_or_null_stay_and_empty_contents_make_an_ordinary_product(call, shelf, kit):
    assert edit(call, shelf, kit, name="Hair care kit, large").status_code == 200
    assert edit(call, shelf, kit, None).status_code == 200
    assert len(contents_of(kit)) == 3

    response = edit(call, shelf, kit, [])

    assert (response.status_code, response.json["contents"]) == (200, [])
    assert contents_of(kit) == []


def test_contents_can_be_changed_while_none_are_packed(call, shelf, kit):
    response = edit(call, shelf, kit, lines((shelf.comb, 3), (shelf.shampoo, 1)))

    assert response.status_code == 200, response.json
    assert contents_of(kit) == [(shelf.comb.id, 3), (shelf.shampoo.id, 1)]


def test_the_picker_lists_active_products_by_name_marking_combos(call, shelf, kit):
    make_product(shelf.shampoo.supplier, "OLD-1", name="Old stock", active=False)

    response = call("GET", "/api/products/all")

    assert response.status_code == 200
    assert [(p["productCode"], p["isCombo"]) for p in response.json] == [
        ("CB-1", False), ("CO-1", False), ("KIT-3", True), ("SH-1", False), ("DUO-2", False),
    ]  # Comb, Conditioner, Hair care kit, Shampoo, Shampoo + Conditioner
    assert response.json[0] == {
        "id": shelf.comb.id, "productCode": "CB-1", "name": "Comb", "unitOfMeasure": "pcs", "isCombo": False,
    }


@pytest.mark.parametrize("quantity", [0, -1, 1.5, 1001, True, "2", float("inf"), float("-inf"), float("nan")])
def test_a_part_comes_in_whole_numbers_from_1_to_1000(call, shelf, quantity):
    # Infinity (1e400 in JSON) and NaN are refused like the rest; they used to fail int() in the check (500).
    response = edit(call, shelf, shelf.duo, [{"productId": shelf.shampoo.id, "quantity": quantity}])

    assert (response.status_code, response.json["message"]) == (400, QUANTITY_RULE)
    assert contents_of(shelf.duo) == []


def test_a_combo_holds_at_most_20_products(call, shelf, supplier):
    parts = [make_product(supplier, f"P-{n}") for n in range(21)]

    response = edit(call, shelf, shelf.duo, lines(*((part, 1) for part in parts)))

    assert (response.status_code, response.json["message"]) == (400, "A combo can hold at most 20 products.")


def test_what_isnt_the_suppliers_product_is_refused(call, shelf, other_supplier):
    theirs = make_product(other_supplier, "SH-1")

    for part_id in (theirs.id, 999_999):
        response = edit(call, shelf, shelf.duo, [{"productId": part_id, "quantity": 1}])
        assert (response.status_code, response.json["message"]) == (400, NOT_FOUND_PART)


@pytest.mark.parametrize("case, message", [
    ("itself", "A combo can't contain itself: take DUO-2 out of its contents."),
    ("twice", "SH-1 is in the contents twice: give it once, with the whole quantity."),
    ("a combo", "KIT-3 is a combo itself: a combo is packed from products that aren't combos."),
])
def test_contents_that_cant_be_are_refused_and_nothing_changes(call, shelf, kit, case, message):
    contents = {
        "itself": lines((shelf.shampoo, 1), (shelf.duo, 1)),
        "twice": lines((shelf.shampoo, 1), (shelf.conditioner, 1), (shelf.shampoo, 2)),
        "a combo": lines((kit, 1), (shelf.comb, 1)),
    }[case]

    response = edit(call, shelf, shelf.duo, contents, name="Renamed")

    assert (response.status_code, response.json["message"]) == (400, message)
    assert (contents_of(shelf.duo), reloaded(shelf.duo).product_name) == ([], "Shampoo + Conditioner")


def test_a_product_in_a_combo_cant_be_a_combo_itself(call, shelf, kit):
    response = edit(call, shelf, shelf.comb, lines((shelf.shampoo, 1)))

    assert (response.status_code, response.json["message"]) == (
        400, "CB-1 is in the combo KIT-3: a product packed into a combo can't be a combo itself.",
    )
    # Taking nothing in isn't a combo: the part can still be edited.
    assert edit(call, shelf, shelf.comb, [], name="Wide comb").status_code == 200


def test_whats_in_a_combo_cant_change_while_some_are_packed(call, shelf, kit):
    assert pack(call, kit, 2).status_code == 200

    for contents in (lines((shelf.shampoo, 1), (shelf.conditioner, 1), (shelf.comb, 1)), []):
        response = edit(call, shelf, kit, contents)
        assert (response.status_code, response.json["message"]) == (
            400, "KIT-3 has 2 packed: unpack them (Inventory › Pack Combo) before changing what's in it.",
        )
    # The same contents in another order aren't a change; the rest of the product can change.
    reordered = edit(call, shelf, kit, lines((shelf.comb, 1), (shelf.shampoo, 2), (shelf.conditioner, 1)), name="Kit")
    assert reordered.status_code == 200, reordered.json

    assert pack(call, kit, 2, "unpack").status_code == 200
    assert edit(call, shelf, kit, lines((shelf.shampoo, 1))).status_code == 200


def test_a_product_with_stock_can_be_given_its_first_contents(call, shelf, supplier):
    boxed = make_product(supplier, "BOX-1", name="Boxed duo", stock=7, category=shelf.category)

    response = edit(call, shelf, boxed, lines((shelf.shampoo, 1), (shelf.conditioner, 1)))

    assert response.status_code == 200, response.json
    assert stock(boxed, shelf.shampoo, shelf.conditioner) == [7, 100, 40]


# -- packing and unpacking -------------------------------------------------------------------------


def test_packing_takes_the_parts_out_of_stock_and_adds_the_combo(call, shelf, kit):
    response = pack(call, kit, 10)

    assert response.status_code == 200, response.json
    assert (response.json["productCode"], response.json["onHand"], response.json["available"]) == ("KIT-3", 10, 10)
    assert [(line["productCode"], line["quantity"], line["available"]) for line in response.json["contents"]] == [
        ("SH-1", 2, 80), ("CO-1", 1, 30), ("CB-1", 1, 2),
    ]
    assert stock(kit, shelf.shampoo, shelf.conditioner, shelf.comb) == [10, 80, 30, 2]
    moved = {
        t.product_id: (t.transaction_type, t.quantity, t.reference_type, t.reference_id, t.remarks)
        for t in db.session.scalars(select(InventoryTransaction).where(InventoryTransaction.reference_id == "KIT-3"))
    }
    assert moved == {
        kit.id: ("StockAdded", 10, ReferenceType.COMBO_PACK, "KIT-3", "Packed from 20 × SH-1, 10 × CO-1, 10 × CB-1"),
        shelf.shampoo.id: ("StockRemoved", 20, ReferenceType.COMBO_PACK, "KIT-3", "Packed into 10 × KIT-3 (Hair care kit)"),
        shelf.conditioner.id: ("StockRemoved", 10, ReferenceType.COMBO_PACK, "KIT-3", "Packed into 10 × KIT-3 (Hair care kit)"),
        shelf.comb.id: ("StockRemoved", 10, ReferenceType.COMBO_PACK, "KIT-3", "Packed into 10 × KIT-3 (Hair care kit)"),
    }


def test_packing_more_than_a_part_allows_moves_nothing(call, shelf, kit):
    response = pack(call, kit, 13)  # 13 combs needed, 12 there

    assert (response.status_code, response.json["message"]) == (
        400, "Not enough Comb (CB-1) to pack 13: it takes 13, and 12 are available.",
    )
    assert stock(kit, shelf.shampoo, shelf.conditioner, shelf.comb) == [0, 100, 40, 12]


def test_unpacking_puts_the_parts_back(call, shelf, kit):
    pack(call, kit, 10)

    response = pack(call, kit, 4, "unpack")

    assert response.status_code == 200, response.json
    assert response.json["onHand"] == 6
    assert stock(kit, shelf.shampoo, shelf.conditioner, shelf.comb) == [6, 88, 34, 6]
    unpacked = db.session.scalars(
        select(InventoryTransaction).where(InventoryTransaction.reference_type == ReferenceType.COMBO_UNPACK)
        .order_by(InventoryTransaction.id)
    ).all()
    assert [(t.product_id, t.transaction_type, t.quantity) for t in unpacked] == [
        (kit.id, "StockRemoved", 4), (shelf.shampoo.id, "StockAdded", 8), (shelf.conditioner.id, "StockAdded", 4),
        (shelf.comb.id, "StockAdded", 4),
    ]
    assert unpacked[0].remarks == "Unpacked into 8 × SH-1, 4 × CO-1, 4 × CB-1"
    assert unpacked[1].remarks == "Unpacked from 4 × KIT-3 (Hair care kit)"


def test_unpacking_more_than_is_available_moves_nothing(call, shelf, kit):
    pack(call, kit, 3)

    response = pack(call, kit, 4, "unpack")

    assert (response.status_code, response.json["message"]) == (400, "Only 3 of KIT-3 are available to unpack.")
    assert stock(kit, shelf.shampoo) == [3, 94]


@pytest.mark.parametrize("action", ["pack", "unpack"])
def test_an_ordinary_product_cant_be_packed_or_unpacked(call, shelf, action):
    response = pack(call, shelf.duo, 1, action)

    assert (response.status_code, response.json["message"]) == (
        400, "DUO-2 has no contents: give it what's in one with Edit Product (Catalogue › Products), then pack it.",
    )


@pytest.mark.parametrize("action", ["pack", "unpack"])
@pytest.mark.parametrize("quantity", [0, -2, 1.5, 1_000_001, "many", None, True, float("inf"), float("nan")])
def test_packing_takes_a_whole_number_from_1_to_a_million(call, kit, quantity, action):
    response = pack(call, kit, quantity, action)

    # The apps' message (PackComboForm.QuantityMessage), whatever is wrong with it.
    assert (response.status_code, response.json["message"]) == (400, PACK_QUANTITY_RULE)
    assert inventory_of(kit).on_hand_quantity == 0


@pytest.mark.parametrize("action", ["pack", "unpack", "edit"])
def test_packing_and_changing_whats_in_a_combo_lock_the_combo_before_reading_it(call, shelf, kit, monkeypatch, action):
    """Pack, Unpack and Edit Product's contents take turns on the combo's row (combos.lock_combo), each locking it
    before it reads what's in the combo. Else, on PostgreSQL, a Pack could take the old parts while an edit, which saw
    none packed, changed them: unpacking would then put back parts that never went in."""
    pack(call, kit, 2)
    seen = []
    lock_combo = combos.lock_combo
    monkeypatch.setattr(combos, "lock_combo", lambda combo: (seen.append(("lock", combo.id)), lock_combo(combo))[1])

    def listener(conn, cursor, statement, parameters, context, executemany):
        seen.append(("read contents", None) if "product_contents" in statement else ("other", None))

    event.listen(db.engine, "before_cursor_execute", listener)
    try:
        if action == "edit":  # the same contents in another order: read, and left as they are
            response = edit(call, shelf, kit, lines((shelf.comb, 1), (shelf.shampoo, 2), (shelf.conditioner, 1)))
        else:
            response = pack(call, kit, 1, action)
    finally:
        event.remove(db.engine, "before_cursor_execute", listener)

    assert response.status_code == 200, response.json
    first_read = seen.index(("read contents", None))
    assert ("lock", kit.id) in seen[:first_read]


def test_the_combo_lock_lets_new_order_lines_through(shared_app):
    """FOR NO KEY UPDATE, not FOR UPDATE: the foreign key check of an order line, invoice line or stock row for the
    combo (FOR KEY SHARE) doesn't wait for a Pack."""
    statement = str(combos.combo_lock(7).compile(dialect=psycopg2.dialect()))  # the driver config.py uses

    assert statement.endswith("FOR NO KEY UPDATE")


def test_another_suppliers_product_isnt_found(call, kit, other_supplier):
    assert pack(call, kit, 1, "pack").status_code == 200
    assert call("POST", f"/api/inventory/{kit.id}/unpack", {"quantity": 1}, as_=other_supplier).status_code == 404


@pytest.mark.parametrize("kind", ["StockAdded", "StockRemoved"])
def test_a_combos_stock_cant_be_adjusted(call, shelf, kit, kind):
    pack(call, kit, 2)

    response = call("POST", f"/api/inventory/{kit.id}/adjust", {"type": kind, "quantity": 1, "remarks": "Count"})

    assert (response.status_code, response.json["message"]) == (
        400, "KIT-3 is a combo: change its stock by packing or unpacking it (Inventory › Pack Combo).",
    )
    assert stock(kit, shelf.shampoo) == [2, 96]


def test_a_part_and_a_product_no_longer_a_combo_can_be_adjusted(call, shelf, kit):
    part = call("POST", f"/api/inventory/{shelf.comb.id}/adjust", {"type": "StockAdded", "quantity": 3})
    edit(call, shelf, kit, [])  # nothing packed: it becomes an ordinary product

    ordinary = call("POST", f"/api/inventory/{kit.id}/adjust", {"type": "StockAdded", "quantity": 4})

    assert (part.status_code, ordinary.status_code) == (200, 200)
    assert stock(shelf.comb, kit) == [15, 4]


def test_packing_that_takes_a_part_down_to_its_reorder_level_tells_the_business(call, shelf, kit):
    pack(call, kit, 2)  # combs 12 -> 10, the default reorder level

    told = db.session.scalars(
        select(SupplierNotification.product_id).where(SupplierNotification.kind == NotificationKind.LOW_STOCK)
    ).all()
    assert told == [shelf.comb.id]


# -- what the rest of the API shows ----------------------------------------------------------------


def test_inventory_lists_a_combos_parts_with_what_they_have_available(call, shelf, kit):
    pack(call, kit, 1)

    items = {item["productCode"]: item for item in call("GET", "/api/inventory").json["items"]}

    assert items["KIT-3"]["contents"] == [
        {"productId": shelf.shampoo.id, "productCode": "SH-1", "productName": "Shampoo", "quantity": 2, "available": 98},
        {"productId": shelf.conditioner.id, "productCode": "CO-1", "productName": "Conditioner", "quantity": 1, "available": 39},
        {"productId": shelf.comb.id, "productCode": "CB-1", "productName": "Comb", "quantity": 1, "available": 11},
    ]
    assert items["SH-1"]["contents"] == []


def test_the_history_shows_packing(call, shelf, kit):
    pack(call, kit, 5)

    [latest, *_] = call("GET", f"/api/inventory/{shelf.shampoo.id}/history").json["items"]

    assert (latest["type"], latest["quantity"], latest["balanceAfter"], latest["referenceType"], latest["remarks"]) == (
        "StockRemoved", 10, 90, "combo_pack", "Packed into 5 × KIT-3 (Hair care kit)",
    )


def test_the_export_lists_whats_in_each_combo_and_names_packing(call, shelf, kit):
    pack(call, kit, 1)

    sheets = {s["name"]: s for s in call("GET", "/api/supplier/profile/export?sections=products,inventory").json["sheets"]}

    assert sheets["Combo contents"]["columns"] == ["Combo code", "Combo name", "Product code", "Product name", "Quantity in one"]
    assert [tuple(row) for row in sheets["Combo contents"]["rows"]] == [
        ("KIT-3", "Hair care kit", "SH-1", "Shampoo", 2), ("KIT-3", "Hair care kit", "CO-1", "Conditioner", 1),
        ("KIT-3", "Hair care kit", "CB-1", "Comb", 1),
    ]
    movements = sheets["Stock movements"]
    kinds = {row[movements["columns"].index("Reference type")] for row in movements["rows"]}
    assert "Combo packed" in kinds
