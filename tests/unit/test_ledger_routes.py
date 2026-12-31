"""Ledger endpoints (ledger/routes.py) the API tests don't reach: linking an offline account to a connected retailer
who has no ledger account of their own yet; the A/C No. order. (Recent payments and editing the last one:
test_ledger_payments.py.)"""

from datetime import date

import pytest
from sqlalchemy import select

from supplier_service.circles.models import Circle, CircleLocation
from supplier_service.extensions.database import db
from supplier_service.ledger.models import EntryType, LedgerAccount
from supplier_service.ledger.routes import account_number_order
from supplier_service.retailers.models import RetailerSettings

from .factories import ledger_entry, make_product, make_retailer, offline_account


def test_an_offline_account_becomes_the_retailers_account_when_they_have_none_yet(call, supplier):
    make_retailer(supplier)  # connected, never opened in the ledger: no account of their own
    circle = Circle(supplier_id=supplier.id, name="North Delhi", state="Delhi")
    db.session.add(circle)
    db.session.flush()
    location = CircleLocation(supplier_id=supplier.id, circle_id=circle.id, name="Rohini")
    db.session.add(location)
    shop = offline_account(supplier, "Green Valley (paper ledger)")
    shop.circle_id, shop.location_id = circle.id, location.id
    db.session.commit()
    ledger_entry(shop, EntryType.OFFLINE_ORDER, 500, date(2026, 11, 1))

    response = call("POST", f"/api/ledger/accounts/{shop.id}/link", {"retailerId": 1})

    assert response.status_code == 200, response.json
    linked = response.json
    assert (linked["id"], linked["isOnline"], linked["retailerId"], linked["name"]) == (shop.id, True, 1, "Green Valley Mart")
    assert (linked["circleId"], linked["locationId"], linked["balance"]) == (circle.id, location.id, 500)

    # The area moves to the retailer's own settings (an online account shows those); the history stays.
    settings = db.session.scalar(select(RetailerSettings).filter_by(supplier_id=supplier.id, retailer_id=1))
    assert (settings.circle_id, settings.location_id) == (circle.id, location.id)
    account = db.session.get(LedgerAccount, shop.id, populate_existing=True)
    assert (account.retailer_id, account.circle_id, account.location_id) == (1, None, None)
    assert db.session.scalars(select(LedgerAccount.id).filter_by(supplier_id=supplier.id)).all() == [shop.id]


def test_product_filter_matches_non_cancelled_invoice_lines(call, supplier):
    cola = make_product(supplier, "COLA", name="Cola 500ml")
    chips = make_product(supplier, "CHIPS", name="Masala Chips")
    returned = make_product(supplier, "RETURNED", name="Returned Drink")
    cola_shop = offline_account(supplier, "Cola Shop")
    chips_shop = offline_account(supplier, "Chips Shop")
    returned_shop = offline_account(supplier, "Returned Shop")

    def invoice(account, product):
        response = call("POST", f"/api/ledger/accounts/{account.id}/invoices", {
            "lines": [{"productId": product.id, "quantity": 2, "unitPrice": "10.00"}],
        })
        assert response.status_code == 201, response.json
        return response.json

    cola_invoice = invoice(cola_shop, cola)
    invoice(chips_shop, chips)
    returned_invoice = invoice(returned_shop, returned)
    cancel = call("POST", f"/api/invoices/{returned_invoice['id']}/cancel", {"reason": "Returned by retailer"})
    assert cancel.status_code == 200, cancel.json
    cola.is_active = False
    db.session.commit()

    choices = call("GET", "/api/ledger/products")
    filtered = call("GET", f"/api/ledger/accounts?productId={cola.id}")
    summary = call("GET", f"/api/ledger/summary?productId={cola.id}")
    combined = call("GET", f"/api/ledger/accounts?productId={cola.id}&includeSummary=true").json
    assert combined == {**filtered.json, "summary": summary.json}

    assert [(item["id"], item["productCode"]) for item in choices.json] == [
        (cola.id, "COLA"), (chips.id, "CHIPS"),
    ]
    assert [item["id"] for item in filtered.json["items"]] == [cola_shop.id]
    assert (summary.json["accountCount"], summary.json["accountsWithDues"]) == (1, 1)
    assert cola_invoice["status"] == "Invoiced"


# The same cases as the client's BalanceSheetTests, so the list and the printed sheet agree.
@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [("A-9", "A-10", -1), ("a-10", "A-10", 0), ("007", "7", 0), ("B-1", "A-99", 1), ("61", "61A", -1), ("2A", "10", -1), ("10", "A", -1)],
)
def test_account_numbers_compare_by_their_numbers_value(a, b, expected):
    def key(number):
        return account_number_order({"accountNo": number, "name": "", "id": 0})

    assert (key(a) > key(b)) - (key(a) < key(b)) == expected


def test_retailers_without_an_account_number_come_last_by_name():
    accounts = [{"accountNo": n, "name": name, "id": i} for i, (n, name) in enumerate((("", "Zed"), ("", "ayush"), ("99", "Om")))]
    assert [a["name"] for a in sorted(accounts, key=account_number_order)] == ["Om", "ayush", "Zed"]
