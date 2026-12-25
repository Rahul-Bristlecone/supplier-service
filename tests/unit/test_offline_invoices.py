"""ledger/offline_invoices.py and its endpoints: invoices for orders an offline retailer placed outside the portal."""

from decimal import Decimal

import pytest
from sqlalchemy import select

from supplier_service.auth.roles import Role
from supplier_service.extensions.database import db
from supplier_service.inventory.models import InventoryTransaction
from supplier_service.invoices.models import Invoice, InvoiceStatus
from supplier_service.ledger.models import EntryType, LedgerAccount, LedgerEntry
from supplier_service.orders.models import Order, OrderStatus
from supplier_service.orders.service import next_order_number

from .factories import (
    inventory_of, make_category, make_product, make_retailer, make_user, offline_account, set_price, standard_group,
)


@pytest.fixture
def shop(app, supplier, fixed_rates):
    account = offline_account(supplier, "Shree Kirana Stores")
    account.phone, account.address = "+91 90000 22222", "5 Station Road, Pune"
    db.session.commit()
    return account


@pytest.fixture
def cola(supplier):
    product = make_product(supplier, "COLA", name="Cola 500ml", stock=50, barcode="8901234567890")
    set_price(standard_group(supplier), product, "40.00")
    return product


@pytest.fixture
def chips(supplier):
    return make_product(supplier, "CHIPS", name="Masala Chips", stock=20)


def url(account) -> str:
    return f"/api/ledger/accounts/{account.id}/invoices"


def line(product, quantity=1, price="40.00") -> dict:
    return {"productId": product.id, "quantity": quantity, "unitPrice": price}


def reloaded(model, row_id):
    return db.session.get(model, row_id, populate_existing=True)


# -- issuing -------------------------------------------------------------------------------------------


def test_an_offline_invoice_bills_the_lines_with_gst(call, shop, cola, chips):
    response = call("POST", url(shop), {"lines": [line(cola, 3, "40.00"), line(chips, 2, "12.50")], "notes": "Phone order"})

    assert response.status_code == 201, response.json
    body = response.json
    order = db.session.get(Order, body["orderId"])
    assert (body["isOffline"], body["ledgerAccountId"], body["orderNumber"]) == (True, shop.id, order.order_number)
    assert (body["status"], body["retailerName"]) == ("Invoiced", "Shree Kirana Stores")
    assert (body["retailerAddress"], body["retailerPhone"], body["retailerGst"]) == (
        "5 Station Road, Pune", "+91 90000 22222", "",
    )
    # Deliver To is the retailer's own address.
    assert body["deliveryAddress"] == {
        "name": "Shree Kirana Stores", "locationType": "", "phone": "+91 90000 22222", "address": "5 Station Road, Pune",
        "city": "", "state": "", "postalCode": "", "country": "",
    }
    assert [(l["productCode"], l["orderedQuantity"], l["invoicedQuantity"], l["unitPrice"], l["lineTotal"])
            for l in body["lines"]] == [("COLA", 3, 3, 40.0, 120.0), ("CHIPS", 2, 2, 12.5, 25.0)]
    assert (body["subtotal"], body["taxRate"], body["taxAmount"], body["amount"]) == (145.0, 0.18, 26.1, 171.1)
    assert body["notes"] == "Phone order" and body["invoiceNumber"].startswith(f"INV-{shop.supplier_id:04d}-")


def test_it_records_the_e_way_bill_number_and_each_products_category_hsn_code(call, supplier, shop, cola, chips):
    drinks = make_category(supplier, "Drinks")
    drinks.hsn_code, cola.category = "22021010", drinks
    db.session.commit()

    body = call("POST", url(shop), {"lines": [line(cola), line(chips, 1, "12.50")], "eWayBillNumber": " 3410 1234 5678 "}).json

    assert body["eWayBillNumber"] == "341012345678"  # its 12 digits, the spaces dropped
    assert [(l["productCode"], l["hsnCode"]) for l in body["lines"]] == [("COLA", "22021010"), ("CHIPS", "")]
    assert call("GET", f"/api/invoices/{body['id']}").json["eWayBillNumber"] == "341012345678"


@pytest.mark.parametrize("number", [None, "", "   "])
def test_the_e_way_bill_number_is_optional(call, shop, cola, number):
    body = call("POST", url(shop), {"lines": [line(cola)], "eWayBillNumber": number}).json
    assert body["eWayBillNumber"] is None


@pytest.mark.parametrize("number", ["34101234567", "3410123456789", "34101234567A"])
def test_an_e_way_bill_number_that_isnt_12_digits_is_refused(call, shop, cola, number):
    response = call("POST", url(shop), {"lines": [line(cola)], "eWayBillNumber": number})

    assert (response.status_code, response.json["message"]) == (400, "An e-way bill number is 12 digits.")
    assert db.session.scalar(select(Invoice.id)) is None


def test_without_gst_the_total_is_the_subtotal(call, shop, cola):
    body = call("POST", url(shop), {"gstApplicable": False, "lines": [line(cola, 2, "40.00")]}).json
    assert (body["taxRate"], body["taxAmount"], body["amount"]) == (0.0, 0.0, 80.0)


def test_it_takes_the_next_number_in_the_suppliers_series(call, shop, cola):
    first = call("POST", url(shop), {"lines": [line(cola)]}).json["invoiceNumber"]
    second = call("POST", url(shop), {"lines": [line(cola)]}).json["invoiceNumber"]
    assert int(second[-4:]) == int(first[-4:]) + 1 and first[:-4] == second[:-4]


def test_the_retailer_owes_it_as_an_offline_order(call, shop, cola):
    body = call("POST", url(shop), {"lines": [line(cola, 1, "100.00")]}).json

    [entry] = db.session.scalars(select(LedgerEntry).filter_by(account_id=shop.id)).all()
    assert (entry.entry_type, entry.amount, entry.reference, entry.invoice_id) == (
        EntryType.OFFLINE_ORDER, Decimal("118.00"), body["invoiceNumber"], body["id"],
    )
    accounts = call("GET", "/api/ledger/accounts?search=Shree").json["items"]
    assert accounts[0]["balance"] == 118.0


def test_the_statement_links_the_entry_to_its_invoice(call, shop, cola):
    body = call("POST", url(shop), {"lines": [line(cola)]}).json

    [row] = call("GET", f"/api/ledger/accounts/{shop.id}/statement").json["entries"]

    assert (row["kind"], row["invoiceId"], row["description"]) == (
        "OfflineOrder", body["id"], f"Offline order {body['orderNumber']}, invoice {body['invoiceNumber']}",
    )
    assert (row["orderNumber"], row["invoiceNumber"]) == (body["orderNumber"], body["invoiceNumber"])


def test_the_goods_leave_stock(call, shop, cola):
    body = call("POST", url(shop), {"lines": [line(cola, 7)]}).json

    stock = inventory_of(reloaded(type(cola), cola.id))
    assert (stock.on_hand_quantity, stock.available_quantity) == (43, 43)
    movement = db.session.scalars(select(InventoryTransaction).filter_by(product_id=cola.id).order_by(InventoryTransaction.id.desc())).first()
    assert (movement.transaction_type, movement.quantity, movement.reference_id) == ("StockRemoved", 7, body["invoiceNumber"])
    assert movement.remarks == f"Sold on offline invoice {body['invoiceNumber']} to Shree Kirana Stores"


# -- refusals ------------------------------------------------------------------------------------------


def test_a_connected_retailer_is_invoiced_from_orders(call, supplier, cola):
    make_retailer(supplier, 7)
    online = LedgerAccount(supplier_id=supplier.id, retailer_id=7)
    db.session.add(online)
    db.session.commit()

    response = call("POST", url(online), {"lines": [line(cola)]})

    assert (response.status_code, response.json["message"]) == (
        400, "Connected retailers order through the Retailer Portal. Invoice their orders from Orders.",
    )


@pytest.mark.parametrize("lines, message", [
    ([], "Add at least one product."),
    ([{"productId": 999999, "quantity": 1, "unitPrice": "1"}], "Product 999999 was not found."),
    ("twice", "COLA is listed twice."),
    ("zero quantity", "Cola 500ml: enter a quantity of at least 1."),
    ("zero price", "Cola 500ml: enter a price above 0."),
    ("huge price", "Cola 500ml: the price can be at most 99,999,999.99."),
    ("too many", "Cola 500ml: only 50 available."),
])
def test_bad_lines_are_refused_and_nothing_changes(call, shop, cola, lines, message):
    lines = {
        "twice": [line(cola), line(cola)],
        "zero quantity": [line(cola, 0)],
        "zero price": [line(cola, 1, "0.004")],
        "huge price": [line(cola, 1, "100000000")],
        "too many": [line(cola, 51)],
    }[lines] if isinstance(lines, str) else lines

    response = call("POST", url(shop), {"lines": lines})

    assert (response.status_code, response.json["message"]) == (400, message)
    assert db.session.scalar(select(Invoice.id)) is None
    assert inventory_of(cola).on_hand_quantity == 50


def test_stock_reserved_for_pending_orders_isnt_sold(call, shop, cola):
    stock = inventory_of(cola)
    stock.reserved_quantity = 45
    stock.recalculate_available()
    db.session.commit()

    response = call("POST", url(shop), {"lines": [line(cola, 6)]})

    assert (response.status_code, response.json["message"]) == (400, "Cola 500ml: only 5 available.")


def test_an_inactive_product_cant_be_invoiced(call, shop, supplier):
    old = make_product(supplier, "OLD", name="Old Soda", active=False)
    response = call("POST", url(shop), {"lines": [line(old)]})
    assert (response.status_code, response.json["message"]) == (400, "Old Soda is inactive.")


def test_another_suppliers_account_or_product_is_refused(call, shop, other_supplier, cola):
    theirs = offline_account(other_supplier)
    their_product = make_product(other_supplier, "THEIRS")

    assert call("POST", url(theirs), {"lines": [line(cola)]}).status_code == 404
    response = call("POST", url(shop), {"lines": [line(their_product)]})
    assert (response.status_code, response.json["message"]) == (400, f"Product {their_product.id} was not found.")


# -- the product search ----------------------------------------------------------------------------------


def test_the_product_search_offers_active_products_with_price_and_availability(call, supplier, cola, chips):
    make_product(supplier, "GONE", name="Discontinued", active=False)

    everything = call("GET", "/api/ledger/invoice-products").json
    by_barcode = call("GET", "/api/ledger/invoice-products?search=890123").json

    assert [p["productCode"] for p in everything] == ["COLA", "CHIPS"]  # by name: "Cola 500ml", "Masala Chips"
    assert everything[0] == {
        "productId": cola.id, "productCode": "COLA", "productName": "Cola 500ml", "unitOfMeasure": "pcs",
        "available": 50, "price": 40.0, "gstRate": 18.0, "reorderLevel": 10, "isLowStock": False,
    }
    assert everything[1]["price"] is None  # not priced in the Standard group
    assert [p["productCode"] for p in by_barcode] == ["COLA"]


def test_the_product_search_is_limited(call, supplier):
    for n in range(5):
        make_product(supplier, f"P{n}")
    assert len(call("GET", "/api/ledger/invoice-products?limit=3").json) == 3


# -- the Invoices page -----------------------------------------------------------------------------------


def test_offline_invoices_are_listed_with_online_ones_and_can_be_filtered(call, supplier, shop, cola):
    other = offline_account(supplier, "Mehta Traders")
    mine = call("POST", url(shop), {"lines": [line(cola)]}).json
    call("POST", url(other), {"lines": [line(cola)]})

    listed = call("GET", "/api/invoices").json
    filtered = call("GET", f"/api/invoices?ledgerAccountId={shop.id}").json
    searched = call("GET", "/api/invoices?search=kirana").json

    assert listed["totalCount"] == 2
    assert [(i["invoiceNumber"], i["retailerName"], i["isOffline"]) for i in filtered["items"]] == [
        (mine["invoiceNumber"], "Shree Kirana Stores", True),
    ]
    assert [i["id"] for i in searched["items"]] == [mine["id"]]
    assert call("GET", f"/api/invoices/{mine['id']}").json["retailerPhone"] == "+91 90000 22222"


def test_the_dashboard_counts_issued_invoices_but_not_cancelled_ones(call, shop, cola):
    first = call("POST", url(shop), {"lines": [line(cola)]}).json
    call("POST", url(shop), {"lines": [line(cola)]})
    call("POST", f"/api/invoices/{first['id']}/cancel", {"reason": "Wrong shop"})

    assert call("GET", "/api/dashboard").json["invoicesSent"] == 1


def test_offline_invoices_dont_make_a_ledger_account_for_a_missing_retailer(call, shop, cola):
    call("POST", url(shop), {"lines": [line(cola)]})
    call("GET", "/api/ledger/accounts")  # creates accounts for connected and invoiced retailers

    assert db.session.scalar(select(db.func.count(LedgerAccount.id))) == 1


# -- cancelling ------------------------------------------------------------------------------------------


def test_cancelling_voids_the_entry_and_returns_the_stock(call, shop, cola):
    body = call("POST", url(shop), {"lines": [line(cola, 4)]}).json

    response = call("POST", f"/api/invoices/{body['id']}/cancel", {"reason": "Billed the wrong shop"})

    assert response.status_code == 200
    assert (response.json["status"], response.json["cancelReason"]) == ("Cancelled", "Billed the wrong shop")
    assert response.json["cancelledAt"].endswith("Z")
    entry = db.session.scalar(select(LedgerEntry).filter_by(invoice_id=body["id"]).execution_options(populate_existing=True))
    assert (entry.voided_at is not None, entry.void_reason) == (True, "Billed the wrong shop")
    assert inventory_of(reloaded(type(cola), cola.id)).on_hand_quantity == 50
    assert call("GET", "/api/ledger/accounts?search=Shree").json["items"][0]["balance"] == 0


def test_voiding_the_entry_in_the_ledger_cancels_the_invoice(call, shop, cola):
    body = call("POST", url(shop), {"lines": [line(cola, 4)]}).json
    entry_id = db.session.scalar(select(LedgerEntry.id).filter_by(invoice_id=body["id"]))

    response = call("POST", f"/api/ledger/entries/{entry_id}/void", {"reason": "Duplicate"})

    assert response.status_code == 200 and response.json["isVoided"] is True
    invoice = reloaded(Invoice, body["id"])
    assert (invoice.status, invoice.cancel_reason) == (InvoiceStatus.CANCELLED, "Duplicate")
    assert inventory_of(reloaded(type(cola), cola.id)).on_hand_quantity == 50


def test_a_receptionist_cant_cancel_an_invoice_through_the_ledger(call, supplier, shop, cola):
    body = call("POST", url(shop), {"lines": [line(cola)]}).json
    entry_id = db.session.scalar(select(LedgerEntry.id).filter_by(invoice_id=body["id"]))

    response = call("POST", f"/api/ledger/entries/{entry_id}/void", {"reason": "x"}, as_=make_user(supplier, Role.RECEPTIONIST))

    assert response.status_code == 403
    assert reloaded(Invoice, body["id"]).status == InvoiceStatus.ISSUED


@pytest.mark.parametrize("reason", ["", "   ", None])
def test_cancelling_needs_a_reason(call, shop, cola, reason):
    body = call("POST", url(shop), {"lines": [line(cola)]}).json
    response = call("POST", f"/api/invoices/{body['id']}/cancel", {"reason": reason})
    assert (response.status_code, response.json["message"]) == (400, "Enter a reason for cancelling.")


def test_an_invoice_is_cancelled_once(call, shop, cola):
    body = call("POST", url(shop), {"lines": [line(cola)]}).json
    call("POST", f"/api/invoices/{body['id']}/cancel", {"reason": "Wrong"})

    again = call("POST", f"/api/invoices/{body['id']}/cancel", {"reason": "Wrong"})

    assert (again.status_code, again.json["message"]) == (400, "This invoice is already cancelled.")
    assert inventory_of(reloaded(type(cola), cola.id)).on_hand_quantity == 50  # returned once


def test_an_online_invoice_cant_be_cancelled(call, supplier):
    from .factories import make_order
    from supplier_service.invoices.service import send_invoice
    from supplier_service.invoices.schemas import InvoiceLineInput

    product = make_product(supplier, "TEA", stock=10)
    make_retailer(supplier, 3)
    order = make_order(supplier, [(product, 2, "10.00")], retailer_id=3)
    invoice = send_invoice(order, [InvoiceLineInput(order_line_id=order.items[0].id, invoiced_quantity=2)])
    db.session.commit()

    response = call("POST", f"/api/invoices/{invoice.id}/cancel", {"reason": "x"})

    assert (response.status_code, response.json["message"]) == (400, "Only offline invoices can be cancelled.")


def test_an_invoice_needs_an_order_and_a_retailer_or_account(app, supplier, cola):
    # The database's constraints, not just the code.
    order = Order(supplier_id=supplier.id, product_id=cola.id, order_number="ORD-X", status=OrderStatus.FULFILLED)
    db.session.add(order)
    with pytest.raises(Exception):
        db.session.commit()  # an order with neither a retailer nor a ledger account
    db.session.rollback()
    db.session.add(Invoice(supplier_id=supplier.id, invoice_number="BAD-1", status=InvoiceStatus.ISSUED))
    with pytest.raises(Exception):
        db.session.commit()  # an invoice with no order
    db.session.rollback()


# -- the order it comes with -----------------------------------------------------------------------------


def test_the_invoice_comes_with_an_invoiced_order_for_the_account(call, shop, cola, chips):
    body = call("POST", url(shop), {"lines": [line(cola, 3, "40.00"), line(chips, 2, "12.50")], "notes": "Phone order"}).json

    order = db.session.get(Order, body["orderId"])
    assert (order.status, order.ledger_account_id, order.retailer_id, order.invoice_number) == (
        OrderStatus.INVOICE_SENT, shop.id, None, body["invoiceNumber"],  # Fulfilled once packed
    )
    assert (order.ordered_qty, order.invoiced_qty, order.total_amount, order.notes) == (5, 5, Decimal("145.00"), "Phone order")
    assert [(item.product_id, item.quantity, item.unit_price) for item in order.items] == [
        (cola.id, 3, Decimal("40.00")), (chips.id, 2, Decimal("12.50")),
    ]


def test_offline_orders_are_numbered_in_the_portal_orders_series(call, supplier, shop, cola):
    from .factories import make_order

    make_retailer(supplier, 3)
    make_order(supplier, [(cola, 1, "40.00")], retailer_id=3, number="ORD-000041")

    first = call("POST", url(shop), {"lines": [line(cola)]}).json["orderNumber"]
    second = call("POST", url(shop), {"lines": [line(cola)]}).json["orderNumber"]

    # SQLite has no sequence: the tests carry on from the highest number (PostgreSQL uses retailer.order_number_seq).
    assert (first, second) == ("ORD-000042", "ORD-000043")


def test_next_order_number_starts_the_series_when_there_are_none(app):
    assert next_order_number() == "ORD-000001"


def test_offline_orders_are_on_the_orders_page_as_invoiced_until_packed(call, shop, cola):
    body = call("POST", url(shop), {"lines": [line(cola, 2)]}).json

    [listed] = call("GET", "/api/orders").json["items"]
    searched = call("GET", "/api/orders?search=kirana").json["items"]
    detail = call("GET", f"/api/orders/{body['orderId']}").json
    recent = call("GET", "/api/dashboard").json["orders"]

    assert (listed["orderNumber"], listed["retailerName"], listed["status"], listed["isOffline"], listed["retailerId"]) == (
        body["orderNumber"], "Shree Kirana Stores", "Invoiced", True, None,
    )
    assert [o["id"] for o in searched] == [body["orderId"]] and recent[0]["id"] == body["orderId"]
    assert (detail["retailerPhone"], detail["retailerAddress"], detail["invoiceId"], detail["gstApplicable"]) == (
        "+91 90000 22222", "5 Station Road, Pune", body["id"], True,
    )
    assert detail["deliveryAddress"]["address"] == "5 Station Road, Pune"
    assert [(l["quantity"], l["invoicedQuantity"]) for l in detail["lines"]] == [(2, 2)]


def test_an_offline_order_cant_be_edited_or_rejected(call, shop, cola):
    order_id = call("POST", url(shop), {"lines": [line(cola)]}).json["orderId"]

    rejected = call("POST", f"/api/orders/{order_id}/reject", {"reason": "x"})
    edited = call("PUT", f"/api/orders/{order_id}/invoiced-quantities", {"lines": []})

    assert rejected.status_code == 400 and edited.status_code == 400
    assert call("GET", "/api/orders/queue").json["items"] == []  # never pending, so never in Next up


def test_cancelling_cancels_the_order_too(call, shop, cola):
    body = call("POST", url(shop), {"lines": [line(cola)]}).json
    call("POST", f"/api/invoices/{body['id']}/cancel", {"reason": "Wrong shop"})

    assert reloaded(Order, body["orderId"]).status == OrderStatus.CANCELLED
    assert call("GET", f"/api/orders/{body['orderId']}").json["status"] == "Cancelled"


# -- onboarding: linking the account ---------------------------------------------------------------------


def onboard(supplier, account, retailer_id=7, name="Shree Kirana Stores Pvt"):
    make_retailer(supplier, retailer_id, name=name)
    return f"/api/ledger/accounts/{account.id}/link", {"retailerId": retailer_id}


def test_linking_makes_the_offline_orders_and_invoices_the_retailers(call, supplier, shop, cola):
    body = call("POST", url(shop), {"lines": [line(cola, 2, "100.00")]}).json
    link_url, link_body = onboard(supplier, shop)

    linked = call("POST", link_url, link_body)

    assert linked.status_code == 200 and linked.json["isOnline"] is True
    assert (reloaded(Order, body["orderId"]).retailer_id, reloaded(Invoice, body["id"]).retailer_id) == (7, 7)
    invoice = call("GET", f"/api/invoices/{body['id']}").json
    assert (invoice["retailerName"], invoice["isOffline"], invoice["orderNumber"]) == (
        "Shree Kirana Stores Pvt", True, body["orderNumber"],
    )
    assert invoice["deliveryAddress"]["address"] == "5 Station Road, Pune"  # still where it went
    assert call("GET", "/api/orders").json["items"][0]["retailerName"] == "Shree Kirana Stores Pvt"


def test_after_linking_the_balance_counts_the_offline_invoice_once(call, supplier, shop, cola):
    body = call("POST", url(shop), {"lines": [line(cola, 1, "100.00")]}).json
    link_url, link_body = onboard(supplier, shop)
    call("POST", link_url, link_body)

    [account] = call("GET", "/api/ledger/accounts").json["items"]
    statement = call("GET", f"/api/ledger/accounts/{account['id']}/statement").json

    assert account["balance"] == 118.0
    assert [(row["kind"], row["invoiceId"]) for row in statement["entries"]] == [("OfflineOrder", body["id"])]
    assert statement["closingBalance"] == 118.0


def test_linking_into_an_account_that_already_has_offline_history_keeps_it(call, supplier, cola):
    # The retailer's account came from an earlier link and has offline orders; linking a second offline account to
    # the same retailer merges into the second one, taking those orders and invoices along.
    first, second = offline_account(supplier, "Kirana One"), offline_account(supplier, "Kirana Two")
    first_id, second_id = first.id, second.id
    old = call("POST", url(first), {"lines": [line(cola)]}).json
    link_url, link_body = onboard(supplier, first)
    call("POST", link_url, link_body)
    new = call("POST", url(second), {"lines": [line(cola)]}).json

    merged = call("POST", f"/api/ledger/accounts/{second_id}/link", link_body)

    assert merged.status_code == 200
    db.session.expire_all()  # the endpoint ran in its own session
    assert db.session.get(LedgerAccount, first_id) is None
    for order_id in (old["orderId"], new["orderId"]):
        order = reloaded(Order, order_id)
        assert (order.retailer_id, order.ledger_account_id) == (7, second_id)
    assert reloaded(Invoice, old["id"]).ledger_account_id == second_id
    assert call("GET", "/api/ledger/accounts").json["items"][0]["balance"] == 2 * 47.2

