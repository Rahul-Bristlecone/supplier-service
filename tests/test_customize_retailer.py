"""Customize Retailer (Ledger › Retailer Balances): a retailer's own settings on their ledger account, online or offline.
For now Printing: the paper their invoices print on (A4 or A5), whether the printed invoice shows Ship To, and which side
Bill To prints on (Right or Left). The invoice detail carries them, so the app's PDF follows them for every role that
prints it."""

import pytest

from conftest import connect_retailer, login
from test_ledger import offline_retailer, send_invoice
from test_staff import STAFF_PASSWORD, add_user

LAYOUT_MESSAGE = "Choose A4 or A5 for the printing layout."
BILL_TO_MESSAGE = "Choose Right or Left for where Bill To prints."


def customize(api, account_id: int, body: dict):
    return api.put(f"/api/ledger/accounts/{account_id}/customization", body)


def online_account(api, retailer_id=1) -> dict:
    return next(a for a in api.get("/api/ledger/accounts").json["items"] if a["retailerId"] == retailer_id)


def test_a_retailer_prints_on_a5_without_ship_to_and_bill_to_on_the_left_until_customized(api):
    account = offline_retailer(api)

    assert (account["printLayout"], account["showShipTo"], account["billToPosition"]) == ("A5", False, "Left")


def test_the_printing_settings_are_saved_and_listed(api):
    account = offline_retailer(api)

    saved = customize(api, account["id"], {"printLayout": "A4", "showShipTo": True, "billToPosition": "Right"})

    assert saved.status_code == 200, saved.json
    assert (saved.json["printLayout"], saved.json["showShipTo"], saved.json["billToPosition"], saved.json["name"]) == (
        "A4", True, "Right", "Shree Kirana Stores")
    listed = next(a for a in api.get("/api/ledger/accounts").json["items"] if a["id"] == account["id"])
    assert (listed["printLayout"], listed["showShipTo"], listed["billToPosition"]) == ("A4", True, "Right")


def test_a_setting_left_out_keeps_its_value(api):
    account = offline_retailer(api)
    customize(api, account["id"], {"printLayout": "A4", "showShipTo": True, "billToPosition": "Right"})

    saved = customize(api, account["id"], {"showShipTo": False}).json

    assert (saved["printLayout"], saved["showShipTo"], saved["billToPosition"]) == ("A4", False, "Right")
    assert customize(api, account["id"], {"billToPosition": "Left"}).json["billToPosition"] == "Left"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"printLayout": "Letter"}, LAYOUT_MESSAGE),
        ({"printLayout": "a5"}, LAYOUT_MESSAGE),
        ({"printLayout": 5}, LAYOUT_MESSAGE),
        ({"showShipTo": "yes"}, "showShipTo must be true or false."),
        ({"showShipTo": 1}, "showShipTo must be true or false."),
        ({"billToPosition": "Centre"}, BILL_TO_MESSAGE),
        ({"billToPosition": "left"}, BILL_TO_MESSAGE),
        ({"billToPosition": 1}, BILL_TO_MESSAGE),
    ],
)
def test_only_a4_or_a5_true_or_false_and_right_or_left_are_accepted(api, body, message):
    account = offline_retailer(api)

    refused = customize(api, account["id"], body)

    assert (refused.status_code, refused.json["message"]) == (400, message)
    kept = online_or_offline(api, account["id"])
    assert (kept["printLayout"], kept["billToPosition"]) == ("A5", "Left")


def online_or_offline(api, account_id):
    return next(a for a in api.get("/api/ledger/accounts").json["items"] if a["id"] == account_id)


def test_an_online_retailer_is_customized_too_and_their_invoices_carry_it(app, api):
    connect_retailer(app, api.supplier["id"], None)
    invoice = send_invoice(app, api)
    account = online_account(api)

    customize(api, account["id"], {"printLayout": "A4", "showShipTo": True, "billToPosition": "Right"})

    detail = api.get(f"/api/invoices/{invoice['id']}").json
    assert (detail["printLayout"], detail["showShipTo"], detail["billToPosition"]) == ("A4", True, "Right")


def test_an_invoice_before_the_ledger_has_an_account_prints_as_the_default(app, api):
    connect_retailer(app, api.supplier["id"], None)
    invoice = send_invoice(app, api)  # the Ledger page, not sending, makes online accounts

    detail = api.get(f"/api/invoices/{invoice['id']}").json

    assert (detail["printLayout"], detail["showShipTo"], detail["billToPosition"]) == ("A5", False, "Left")


def test_an_offline_retailers_invoices_carry_it_for_a_packer_too(api, client):
    product = api.product("SOAP", "Soap", stock=20)
    account = offline_retailer(api)
    customize(api, account["id"], {"printLayout": "A4", "billToPosition": "Right"})
    made = api.post(f"/api/ledger/accounts/{account['id']}/invoices",
                    {"lines": [{"productId": product["id"], "quantity": 1, "unitPrice": 25}]}).json
    add_user(api)  # Ravi Kumar, Packer
    packer = login(client, "ravi@acme.example", STAFF_PASSWORD)

    assert (made["printLayout"], made["showShipTo"], made["billToPosition"]) == ("A4", False, "Right")
    seen = packer.get(f"/api/invoices/{made['id']}").json
    assert (seen["printLayout"], seen["billToPosition"]) == ("A4", "Right")


def test_only_the_roles_that_edit_the_ledger_customize(api, client):
    account = offline_retailer(api)
    add_user(api)  # a Packer
    packer = login(client, "ravi@acme.example", STAFF_PASSWORD)

    assert customize(packer, account["id"], {"printLayout": "A4"}).status_code == 403


def test_another_suppliers_retailer_isnt_found(api, client):
    from conftest import register
    register(client, email="other@example.com", company="Other Foods")
    other = login(client, "other@example.com")
    theirs = offline_retailer(other, "Their Shop")

    assert customize(api, theirs["id"], {"printLayout": "A4"}).status_code == 404
