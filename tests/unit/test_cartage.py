"""Cartage (invoices/service.py:invoice_totals): delivery charged on an invoice. GST applies to it like the goods:
tax on subtotal + cartage; grand total = subtotal + cartage + tax."""

from decimal import Decimal

import pytest

from supplier_service.extensions.database import db
from supplier_service.invoices.models import Invoice
from supplier_service.invoices.service import tax_rate
from supplier_service.ledger.models import LedgerEntry

from .factories import make_order, make_product, make_retailer, offline_account


@pytest.fixture
def order(app, supplier, fixed_rates):
    make_retailer(supplier, 3)
    tea = make_product(supplier, "TEA", stock=100)
    return make_order(supplier, [(tea, 4, "25.00")], retailer_id=3)  # 100.00 of goods


def lines(order, quantity=4) -> list[dict]:
    return [{"orderLineId": order.items[0].id, "invoicedQuantity": quantity}]


def send(call, order, **body):
    return call("POST", "/api/invoices", {"orderId": order.id, "lines": lines(order), **body})


def test_cartage_is_taxed_with_the_goods(call, order):
    body = send(call, order, cartage="50.00").json

    invoice = call("GET", f"/api/invoices/{body['id']}").json
    assert (invoice["subtotal"], invoice["cartage"], invoice["taxAmount"], invoice["taxRate"], invoice["amount"]) == (
        100.0, 50.0, 27.0, 0.18, 177.0,
    )


def test_a_retailer_without_gst_pays_no_tax_on_cartage_either(call, supplier, fixed_rates):
    make_retailer(supplier, 4, gst=False)
    tea = make_product(supplier, "TEA", stock=10)
    order = make_order(supplier, [(tea, 4, "25.00")], retailer_id=4)

    invoice = send(call, order, cartage="50.00").json

    assert (invoice["taxAmount"], invoice["amount"], invoice["taxRate"]) == (0.0, 150.0, 0.0)


def test_the_retailer_owes_the_cartage_too(call, order):
    send(call, order, cartage="50.00")

    [account] = call("GET", "/api/ledger/accounts").json["items"]

    assert account["balance"] == 177.0


def test_no_cartage_means_none(call, order):
    invoice = send(call, order).json
    assert (invoice["cartage"], invoice["amount"]) == (0.0, 118.0)


def test_edit_order_keeps_the_cartage_and_sending_uses_it(call, order):
    drafted = call("PUT", f"/api/orders/{order.id}/invoiced-quantities", {"lines": lines(order, 3), "cartage": "40"})
    kept = call("PUT", f"/api/orders/{order.id}/invoiced-quantities", {"lines": lines(order, 4)})  # cartage left out

    sent = send(call, order).json  # cartage left out again: the draft's

    assert (drafted.json["cartage"], kept.json["cartage"]) == (40.0, 40.0)
    assert (sent["cartage"], sent["amount"]) == (40.0, 165.2)  # (100 + 40) x 1.18


def test_sending_can_change_the_drafts_cartage(call, order):
    call("PUT", f"/api/orders/{order.id}/invoiced-quantities", {"lines": lines(order), "cartage": "40"})

    sent = send(call, order, cartage="0").json

    assert (sent["cartage"], sent["amount"]) == (0.0, 118.0)


def test_the_order_shows_its_cartage(call, order):
    before = call("GET", f"/api/orders/{order.id}").json["cartage"]
    send(call, order, cartage="12.50")

    assert (before, call("GET", f"/api/orders/{order.id}").json["cartage"]) == (0.0, 12.5)


@pytest.mark.parametrize("cartage", ["-1", "100000000"])
def test_cartage_is_from_0_to_99999999_99(call, order, cartage):
    response = send(call, order, cartage=cartage)
    assert (response.status_code, response.json["message"]) == (400, "Cartage must be from 0 to 99,999,999.99.")


def test_cartage_is_rounded_to_paise(call, order):
    assert send(call, order, cartage="10.005").json["cartage"] == 10.01


def test_an_offline_invoice_carries_cartage_into_the_ledger(call, supplier, fixed_rates):
    from .factories import set_price, standard_group

    shop = offline_account(supplier)
    cola = make_product(supplier, "COLA", stock=10)
    set_price(standard_group(supplier), cola, "40.00")

    body = call("POST", f"/api/ledger/accounts/{shop.id}/invoices", {
        "lines": [{"productId": cola.id, "quantity": 1, "unitPrice": "100.00"}], "cartage": "20.00",
    }).json

    assert (body["subtotal"], body["cartage"], body["taxAmount"], body["amount"]) == (100.0, 20.0, 21.6, 141.6)
    entry = db.session.query(LedgerEntry).filter_by(invoice_id=body["id"]).one()
    assert entry.amount == Decimal("141.60")


def test_the_rate_is_read_back_with_the_cartage_in_the_taxable_value(app, fixed_rates):
    invoice = Invoice(subtotal=Decimal("100.00"), cartage=Decimal("50.00"), tax_amount=Decimal("27.00"))
    assert tax_rate(invoice) == Decimal("0.18")
