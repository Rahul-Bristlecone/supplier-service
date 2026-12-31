"""The Salesman role (auth/roles.py): the owner gives them one circle; they see only that circle's ledger and record its
retailers' payments, and nothing else of the business."""

from datetime import date

import pytest
from sqlalchemy import select

from supplier_service.auth.models import SupplierUser
from supplier_service.auth.roles import NOT_ALLOWED, Role
from supplier_service.circles.models import Circle
from supplier_service.deletion.service import OWNER_ONLY as DELETE_OWNER_ONLY, delete_my_data
from supplier_service.extensions.database import db
from supplier_service.invoices.schemas import InvoiceLineInput
from supplier_service.invoices.service import send_invoice
from supplier_service.ledger.models import EntryType, LedgerAccount, LedgerEntry
from supplier_service.ledger.service import business_today
from supplier_service.retailers.models import RetailerSettings

from .factories import (
    ledger_entry, make_circle, make_order, make_product, make_retailer, make_user, offline_account, reloaded,
)

PASSWORD = "Secret123"
NEW_SALESMAN = {"displayName": "Vikram Singh", "email": "vikram@acme.example", "role": "Salesman", "password": PASSWORD}
FORBIDDEN = {"message": NOT_ALLOWED, "code": "forbidden"}


@pytest.fixture
def north(supplier):
    return make_circle(supplier, "North Delhi", ["Rohini", "Pitampura"])


@pytest.fixture
def south(supplier):
    return make_circle(supplier, "South Delhi", ["Saket"])


@pytest.fixture
def salesman(supplier, north):
    return make_user(supplier, Role.SALESMAN, name="Vikram Singh", circle=north)


def _online(supplier, retailer_id, name, circle):
    make_retailer(supplier, retailer_id, name=name)
    if circle is not None:
        db.session.add(RetailerSettings(supplier_id=supplier.id, retailer_id=retailer_id, circle_id=circle.id))
    db.session.commit()


def _offline(supplier, name, circle):
    account = offline_account(supplier, name)
    account.circle_id = circle.id if circle is not None else None
    db.session.commit()
    return account


@pytest.fixture
def accounts(call, supplier, north, south):
    """By name: two retailers in North Delhi (online and offline), two in South Delhi, one in no circle."""
    _online(supplier, 1, "Green Valley Mart", north)
    _online(supplier, 2, "Saket Stores", south)
    _online(supplier, 3, "Nowhere Traders", None)
    _offline(supplier, "Shree Kirana Stores", north)
    _offline(supplier, "Malviya Mart", south)
    listed = call("GET", "/api/ledger/accounts/all").json  # as the owner: every account, the online ones created
    return {account["name"]: account["id"] for account in listed}


# -- the owner gives a Salesman their circle -----------------------------------------------------------------------


def test_the_owner_adds_a_salesman_with_their_circle(call, client, north):
    response = call("POST", "/api/users", {**NEW_SALESMAN, "circleId": north.id})

    assert response.status_code == 201, response.json
    assert (response.json["role"], response.json["circleId"], response.json["circleName"]) == (
        "Salesman", north.id, "North Delhi",
    )
    login = client.post("/api/auth/login", json={"email": "vikram@acme.example", "password": PASSWORD})
    assert (login.json["user"]["role"], login.json["user"]["circleName"]) == ("Salesman", "North Delhi")


@pytest.mark.parametrize("circle, message", [
    (None, "Choose the circle this Salesman works."),
    ("other supplier's", "Circle not found."),
    (999999, "Circle not found."),
])
def test_a_salesman_needs_one_of_the_businesss_circles(call, other_supplier, circle, message):
    if circle == "other supplier's":
        circle = make_circle(other_supplier, "Elsewhere").id

    response = call("POST", "/api/users", {**NEW_SALESMAN, "circleId": circle})

    assert (response.status_code, response.json["message"]) == (400, message)
    assert db.session.scalar(select(SupplierUser.id).filter_by(email="vikram@acme.example")) is None


def test_other_roles_get_no_circle(call, north):
    response = call("POST", "/api/users", {**NEW_SALESMAN, "role": "Accountant", "circleId": north.id})

    assert (response.json["role"], response.json["circleId"], response.json["circleName"]) == ("Accountant", None, None)


def test_the_owner_moves_a_salesman_to_another_circle_and_leaving_it_out_keeps_theirs(call, salesman, south):
    kept = call("PUT", f"/api/users/{salesman.id}", {"displayName": "Vikram S", "role": "Salesman"})
    moved = call("PUT", f"/api/users/{salesman.id}", {"displayName": "Vikram S", "circleId": south.id})

    assert kept.json["circleName"] == "North Delhi"
    assert (moved.json["circleId"], moved.json["circleName"]) == (south.id, "South Delhi")


def test_another_role_clears_the_circle_and_becoming_a_salesman_needs_one(call, supplier, salesman, north):
    made_manager = call("PUT", f"/api/users/{salesman.id}", {"displayName": "Vikram", "role": "Manager"})
    without_circle = call("PUT", f"/api/users/{salesman.id}", {"displayName": "Vikram", "role": "Salesman"})
    with_circle = call("PUT", f"/api/users/{salesman.id}", {"displayName": "Vikram", "role": "Salesman", "circleId": north.id})

    assert (made_manager.json["role"], made_manager.json["circleId"]) == ("Manager", None)
    assert (without_circle.status_code, without_circle.json["message"]) == (400, "Choose the circle this Salesman works.")
    assert (with_circle.json["role"], with_circle.json["circleId"]) == ("Salesman", north.id)


def test_a_salesman_cant_change_their_circle_or_manage_users(call, salesman, south):
    response = call("PUT", f"/api/users/{salesman.id}", {"displayName": "Vikram", "circleId": south.id}, as_=salesman)

    assert (response.status_code, response.json) == (403, FORBIDDEN)
    assert reloaded(salesman).circle_id != south.id


def test_a_circle_a_salesman_works_cant_be_deleted(call, salesman, north):
    response = call("DELETE", f"/api/circles/{north.id}")

    assert (response.status_code, response.json["message"]) == (
        400, "Vikram Singh (Salesman) works this circle. Give them another circle on the Users page first.",
    )


def test_a_salesman_sees_only_their_circle_in_the_circle_list(call, salesman, north, south):
    assert [c["name"] for c in call("GET", "/api/circles").json] == ["North Delhi", "South Delhi"]
    assert [c["name"] for c in call("GET", "/api/circles", as_=salesman).json] == ["North Delhi"]


# -- their ledger: one circle -------------------------------------------------------------------------------------


def test_the_ledger_lists_only_the_salesmans_circle(call, salesman, accounts):
    listed = call("GET", "/api/ledger/accounts", as_=salesman).json
    everything = call("GET", "/api/ledger/accounts/all", as_=salesman).json
    # Another circle, asked for by id, matches nothing.
    filtered = call("GET", f"/api/ledger/accounts?circleId={accounts['Saket Stores']}", as_=salesman).json

    assert [a["name"] for a in listed["items"]] == ["Green Valley Mart", "Shree Kirana Stores"]
    assert listed["totalCount"] == 2
    assert [a["name"] for a in everything] == ["Green Valley Mart", "Shree Kirana Stores"]
    assert filtered["items"] == []


def test_other_retailers_are_not_found(call, salesman, accounts):
    for name in ("Saket Stores", "Malviya Mart", "Nowhere Traders"):
        account_id = accounts[name]
        for url in (f"/api/ledger/accounts/{account_id}/statement", f"/api/ledger/accounts/{account_id}/payments"):
            assert call("GET", url, as_=salesman).status_code == 404, (name, url)
        payment = {"type": "Payment", "amount": 100, "date": str(business_today()), "paymentMode": "Cash"}
        assert call("POST", f"/api/ledger/accounts/{account_id}/entries", payment, as_=salesman).status_code == 404

    statement = call("GET", f"/api/ledger/accounts/{accounts['Green Valley Mart']}/statement", as_=salesman)
    assert statement.status_code == 200


def test_the_summary_and_day_book_count_only_their_circle(call, supplier, salesman, accounts):
    today = business_today()
    for name, amount in (("Shree Kirana Stores", 300), ("Malviya Mart", 1000)):
        account = db.session.get(LedgerAccount, accounts[name])
        ledger_entry(account, EntryType.OPENING_BALANCE, amount * 2, today)
        ledger_entry(account, EntryType.PAYMENT, amount, today, payment_mode="Cash")

    mine = call("GET", "/api/ledger/summary", as_=salesman).json
    page = call("GET", "/api/ledger/accounts?includeSummary=true&pageSize=1", as_=salesman).json
    assert page["summary"] == mine
    assert page["totalCount"] == mine["accountCount"] and len(page["items"]) == 1
    business = call("GET", "/api/ledger/summary").json
    day_book = call("GET", "/api/ledger/daybook", as_=salesman).json

    assert (mine["accountCount"], mine["accountsWithDues"], mine["totalDue"], mine["todayPayments"]) == (2, 1, 300, 300)
    assert (business["accountCount"], business["todayPayments"]) == (5, 1300)
    assert [row["name"] for row in day_book["rows"]] == ["Shree Kirana Stores"]
    assert day_book["totals"]["payments"] == 300


def test_a_salesman_records_a_payment_and_nothing_else(call, salesman, accounts):
    shop = accounts["Shree Kirana Stores"]
    day = str(business_today())
    payment = {"type": "Payment", "amount": 250, "date": day, "paymentMode": "Cash", "collectedBy": "Vikram"}

    recorded = call("POST", f"/api/ledger/accounts/{shop}/entries", payment, as_=salesman)
    opening = call("POST", f"/api/ledger/accounts/{shop}/entries", {"type": "OpeningBalance", "amount": 500, "date": day},
                   as_=salesman)
    edited = call("PUT", f"/api/ledger/entries/{recorded.json['id']}", {**payment, "amount": 300}, as_=salesman)
    voided = call("POST", f"/api/ledger/entries/{recorded.json['id']}/void", {"reason": "Wrong"}, as_=salesman)
    added = call("POST", "/api/ledger/accounts", {"name": "New Shop"}, as_=salesman)

    assert recorded.status_code == 201, recorded.json
    assert (recorded.json["kind"], recorded.json["credit"]) == ("Payment", 250)
    assert [r.status_code for r in (opening, edited, voided, added)] == [403, 403, 403, 403]
    entries = db.session.scalars(select(LedgerEntry).filter_by(account_id=shop)).all()
    assert [(e.entry_type, e.amount, e.voided_at) for e in entries] == [(EntryType.PAYMENT, 250, None)]


def test_without_a_circle_a_salesman_sees_no_retailer(call, supplier, accounts):
    stray = make_user(supplier, Role.SALESMAN)  # only a test makes one: the API requires a circle

    assert call("GET", "/api/ledger/accounts", as_=stray).json["items"] == []
    assert call("GET", "/api/circles", as_=stray).json == []


def test_closing_the_business_deletes_the_circle_a_salesman_works(supplier, salesman, north):
    owner, circle_id = supplier.owner, north.id
    owner.set_password(PASSWORD)
    db.session.commit()

    delete_my_data(supplier.id, owner.id, PASSWORD)

    assert db.session.get(Circle, circle_id) is None
    assert reloaded(salesman).circle_id is None and reloaded(salesman).deleted_at is not None


def test_a_salesman_cant_delete_data_and_keeps_their_circle(call, supplier, salesman, north):
    salesman.set_password(PASSWORD)
    db.session.commit()

    response = call("POST", "/api/supplier/profile/delete", {"password": PASSWORD}, as_=salesman)

    assert (response.status_code, response.json) == (403, {"message": DELETE_OWNER_ONLY, "code": "forbidden"})
    assert (reloaded(salesman).circle_id, reloaded(salesman).deleted_at) == (north.id, None)


# -- nothing else of the business ----------------------------------------------------------------------------------


@pytest.mark.parametrize("url", ["/api/products", "/api/categories", "/api/categories/all", "/api/orders", "/api/dashboard",
                                 "/api/inventory", "/api/retailers", "/api/pricegroups"])
def test_a_salesman_sees_no_catalogue_orders_stock_or_retailers(call, salesman, url):
    assert call("GET", url, as_=salesman).json == FORBIDDEN


def test_a_salesman_sees_no_invoice_not_even_one_waiting_to_be_packed(call, supplier, salesman, accounts):
    order = make_order(supplier, [(make_product(supplier, "COLA", stock=50), 2, "10")], retailer_id=1)
    invoice = send_invoice(order, [InvoiceLineInput(order_line_id=order.items[0].id, invoiced_quantity=2)])
    db.session.commit()

    assert call("GET", "/api/invoices", as_=salesman).json["items"] == []
    assert call("GET", f"/api/invoices/{invoice.id}", as_=salesman).status_code == 404
    # A Packer still sees it waiting.
    packer = make_user(supplier, Role.PACKER)
    assert call("GET", f"/api/invoices/{invoice.id}", as_=packer).status_code == 200
