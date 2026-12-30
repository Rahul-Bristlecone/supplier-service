"""GST per product (invoices/gst.py): each product's own rate, CGST + SGST within the supplier's state, IGST to another
state, and the cartage at the invoice's highest rate."""

from decimal import Decimal as D

import pytest

from supplier_service.extensions.database import db
from supplier_service.invoices.gst import (
    RATE_MESSAGE, checked_rate, gst_amounts, gstin_state_code, is_interstate, state_code, taxable_by_rate,
)
from supplier_service.invoices.schemas import InvoiceLineInput
from supplier_service.invoices.service import save_draft, send_invoice, tax_rate
from supplier_service.retailers.models import OrderDelivery, Retailer

from .factories import make_category, make_order, make_product, make_retailer, offline_account

# -- states ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "typed, code",
    [
        ("Maharashtra", "27"), ("  maharashtra ", "27"), ("MH", "27"), ("27", "27"), ("Tamil  Nadu", "33"),
        ("Jammu & Kashmir", "01"), ("J&K", "01"), ("Orissa", "21"), ("Pondicherry", "34"), ("New Delhi", "07"),
        ("Daman and Diu", "26"), ("Mumbai", None), ("", None), (None, None),
    ],
)
def test_a_state_as_typed_has_its_gst_state_code(typed, code):
    assert state_code(typed) == code


def test_a_gstin_starts_with_its_state_code():
    assert gstin_state_code("27ABCDE1234F1Z5") == "27"
    assert gstin_state_code("99ABCDE1234F1Z5") is None  # not a state
    assert gstin_state_code("27ABC") is None
    assert gstin_state_code(None) is None


@pytest.mark.parametrize(
    "supplier_state, gstin, delivery_state, interstate",
    [
        ("Maharashtra", None, "Maharashtra", False),
        ("Maharashtra", None, "MH", False),
        ("Maharashtra", None, "Karnataka", True),
        ("Maharashtra", "29ABCDE1234F1Z5", "Karnataka", False),  # registered in Karnataka, as its GSTIN says
        ("Maharashtra", None, "", False),  # where the goods go isn't known: within the state
        ("Maharashtra", None, None, False),
        ("Atlantis", None, " atlantis", False),  # not in the table: the text decides
        ("Atlantis", None, "Lemuria", True),
    ],
)
def test_goods_leaving_the_suppliers_state_are_interstate(supplier_state, gstin, delivery_state, interstate):
    assert is_interstate(supplier_state, gstin, delivery_state) is interstate


# -- amounts ---------------------------------------------------------------------------------------


GOODS = [(D("200.00"), D("5")), (D("100.00"), D("18"))]


def test_within_the_state_cgst_and_sgst_are_each_half_of_each_rate():
    amounts = gst_amounts(GOODS, D("0"), interstate=False)
    # 200 × 2.5% = 5.00 and 100 × 9% = 9.00, as CGST and again as SGST.
    assert (amounts.cgst, amounts.sgst, amounts.igst, amounts.total) == (D("14.00"), D("14.00"), D("0"), D("28.00"))


def test_to_another_state_it_is_igst_at_each_whole_rate():
    amounts = gst_amounts(GOODS, D("0"), interstate=True)
    assert (amounts.cgst, amounts.sgst, amounts.igst) == (D("0"), D("0"), D("28.00"))


def test_cartage_is_taxed_at_the_highest_rate_among_the_lines_taxed():
    lines = [(D("100"), D("5")), (D("50"), D("18")), (D("0"), D("28")), (D("70"), D("0"))]
    assert taxable_by_rate(lines, D("30")) == {D("5"): D("100"), D("18"): D("80")}
    assert gst_amounts([(D("100"), D("0"))], D("50"), interstate=False).total == 0  # nothing taxed, nor the cartage


def test_each_half_is_rounded_half_up_to_the_paisa():
    within = gst_amounts([(D("0.25"), D("18"))], D("0"), interstate=False)  # 0.0225 each
    across = gst_amounts([(D("0.25"), D("18"))], D("0"), interstate=True)  # 0.045
    assert (within.cgst, within.sgst, across.igst) == (D("0.02"), D("0.02"), D("0.05"))


@pytest.mark.parametrize("value", ["0", "0.25", "3", "18", "40", "100", "12.50"])
def test_a_gst_rate_is_from_0_to_100(value):
    assert checked_rate(D(value)) == D(value)


@pytest.mark.parametrize("value", ["-1", "100.01", "12.345", "NaN", "Infinity"])
def test_a_gst_rate_outside_0_to_100_or_finer_than_paise_is_refused(value):
    with pytest.raises(ValueError, match="GST rate must be"):
        checked_rate(D(value))


# -- products --------------------------------------------------------------------------------------


def product_body(category, **changes) -> dict:
    return {"productCode": "TEA", "name": "Tea", "categoryId": category.id, "measurementType": "Count", "packageQuantity": 1, "packageUom": "Piece", "unitOfMeasure": "pcs"} | changes


def test_a_new_product_is_at_18_percent_unless_it_says(call, supplier):
    category = make_category(supplier)
    assert call("POST", "/api/products", product_body(category)).json["gstRate"] == 18.0
    assert call("POST", "/api/products", product_body(category, productCode="MILK", gstRate=5)).json["gstRate"] == 5.0


def test_an_edit_changes_the_gst_rate_or_keeps_it_when_left_out(call, supplier):
    category = make_category(supplier)
    product_id = call("POST", "/api/products", product_body(category, gstRate=0.25)).json["id"]

    kept = call("PUT", f"/api/products/{product_id}", product_body(category, name="Green Tea")).json
    changed = call("PUT", f"/api/products/{product_id}", product_body(category, gstRate=40)).json

    assert (kept["name"], kept["gstRate"], changed["gstRate"]) == ("Green Tea", 0.25, 40.0)


@pytest.mark.parametrize("value", [-1, 100.5, 12.345, "18%", True, float("inf"), float("nan")])
def test_a_products_gst_rate_must_be_a_percentage(call, supplier, value):
    response = call("POST", "/api/products", product_body(make_category(supplier), gstRate=value))
    assert response.status_code == 400
    assert RATE_MESSAGE in response.json["message"]


# -- invoices for orders ---------------------------------------------------------------------------


@pytest.fixture
def goods(supplier):
    """Tea at 5%, soap at 18%."""
    return make_product(supplier, "TEA", gst_rate="5"), make_product(supplier, "SOAP", gst_rate="18")


@pytest.fixture
def order(app, supplier, fixed_rates, goods):
    """The supplier and the retailer are both in Maharashtra: 200.00 of tea and 100.00 of soap."""
    make_retailer(supplier)
    tea, soap = goods
    return make_order(supplier, [(tea, 10, "20.00"), (soap, 2, "50.00")])


def deliver_to(order, state: str) -> None:
    db.session.add(OrderDelivery(
        order_id=order.id, retailer_id=order.retailer_id, location_type="Store", name="Main Store",
        phone="+91 90000 10000", address="G202", city="Somewhere", state=state, country="India", postal_code="560001",
    ))
    db.session.commit()


def every_line(order) -> list[InvoiceLineInput]:
    return [InvoiceLineInput(order_line_id=item.id, invoiced_quantity=item.quantity) for item in order.items]


def split(invoice) -> tuple:
    return invoice.interstate, invoice.cgst_amount, invoice.sgst_amount, invoice.igst_amount, invoice.tax_amount


def test_within_the_state_each_product_is_taxed_at_its_rate_as_cgst_and_sgst(order):
    invoice = send_invoice(order, every_line(order))

    assert [line.gst_rate for line in invoice.lines] == [D("5.00"), D("18.00")]
    assert split(invoice) == (False, D("14.00"), D("14.00"), D("0"), D("28.00"))
    assert invoice.grand_total == D("328.00")
    assert tax_rate(invoice) == D("0.0933")  # two rates: the tax as a share of what was taxed (28 / 300)


def test_delivery_to_another_state_is_igst(order):
    deliver_to(order, "Karnataka")
    assert split(send_invoice(order, every_line(order))) == (True, D("0"), D("0"), D("28.00"), D("28.00"))


def test_the_delivery_address_decides_and_else_the_retailers_own_state(order):
    db.session.get(Retailer, order.retailer_id).state = "Karnataka"
    db.session.commit()
    assert supply_of(order) is True  # no delivery address: the retailer's state

    deliver_to(order, "MH")
    assert supply_of(order) is False  # delivered within Maharashtra


def supply_of(order) -> bool:
    return save_draft(order, []).interstate


def test_the_invoice_can_say_otherwise(order):
    deliver_to(order, "Karnataka")
    invoice = send_invoice(order, every_line(order), interstate=False)
    assert split(invoice) == (False, D("14.00"), D("14.00"), D("0"), D("28.00"))


def test_an_invoice_without_gst_has_its_lines_at_0(order):
    invoice = send_invoice(order, every_line(order), charge_gst=False)
    assert [line.gst_rate for line in invoice.lines] == [D("0"), D("0")]
    assert split(invoice) == (False, D("0"), D("0"), D("0"), D("0"))
    assert tax_rate(invoice) == D("0")


def test_cartage_is_taxed_at_the_invoices_highest_rate(order):
    invoice = send_invoice(order, every_line(order), cartage=D("50.00"))
    # Tea: 200 × 2.5% = 5.00 each; soap and cartage: 150 × 9% = 13.50 each.
    assert split(invoice) == (False, D("18.50"), D("18.50"), D("0"), D("37.00"))
    assert invoice.grand_total == D("387.00")


def test_one_rate_is_reported_as_the_invoices_rate(order, goods):
    tea, _ = goods
    tea_only = [InvoiceLineInput(order_line_id=order.items[0].id, invoiced_quantity=10),
                InvoiceLineInput(order_line_id=order.items[1].id, invoiced_quantity=0)]
    assert tax_rate(send_invoice(order, tea_only)) == D("0.0500")


def test_the_invoice_shows_the_split_and_each_lines_rate(call, order):
    deliver_to(order, "Karnataka")
    lines = [{"orderLineId": item.id, "invoicedQuantity": item.quantity} for item in order.items]

    body = call("POST", "/api/invoices", {"orderId": order.id, "lines": lines}).json

    assert (body["interstate"], body["cgstAmount"], body["sgstAmount"], body["igstAmount"], body["taxAmount"]) == (
        True, 0.0, 0.0, 28.0, 28.0,
    )
    assert [line["gstRate"] for line in body["lines"]] == [5.0, 18.0]


def test_generate_invoice_can_send_it_interstate(call, order):
    lines = [{"orderLineId": item.id, "invoicedQuantity": item.quantity} for item in order.items]
    body = call("POST", "/api/invoices", {"orderId": order.id, "lines": lines, "interstate": True}).json
    assert (body["interstate"], body["igstAmount"], body["amount"]) == (True, 28.0, 328.0)


def test_the_order_says_how_an_invoice_raised_now_is_taxed(call, order):
    detail = call("GET", f"/api/orders/{order.id}").json
    assert (detail["interstate"], [line["gstRate"] for line in detail["lines"]]) == (False, [5.0, 18.0])

    deliver_to(order, "Karnataka")
    assert call("GET", f"/api/orders/{order.id}").json["interstate"] is True


def test_an_invoice_from_before_the_split_keeps_one_gst_amount(call, order):
    invoice = send_invoice(order, every_line(order))
    invoice.interstate, invoice.cgst_amount, invoice.sgst_amount, invoice.tax_amount = None, D("0"), D("0"), D("54.00")
    for line in invoice.lines:
        line.gst_rate = None
    db.session.commit()

    body = call("GET", f"/api/invoices/{invoice.id}").json

    assert (body["interstate"], body["taxRate"], body["taxAmount"]) == (None, 0.18, 54.0)
    assert [line["gstRate"] for line in body["lines"]] == [None, None]


# -- offline invoices (Create Invoice) -------------------------------------------------------------


def test_create_invoice_is_within_the_state_unless_it_says_interstate(call, supplier, fixed_rates, goods):
    shop = offline_account(supplier)
    tea, soap = goods
    url = f"/api/ledger/accounts/{shop.id}/invoices"
    lines = [{"productId": tea.id, "quantity": 10, "unitPrice": "20.00"},
             {"productId": soap.id, "quantity": 2, "unitPrice": "50.00"}]

    within = call("POST", url, {"lines": lines}).json
    across = call("POST", url, {"lines": lines, "interstate": True}).json
    untaxed = call("POST", url, {"lines": lines, "gstApplicable": False}).json

    assert (within["interstate"], within["cgstAmount"], within["sgstAmount"], within["igstAmount"]) == (False, 14.0, 14.0, 0.0)
    assert (across["interstate"], across["igstAmount"], across["amount"]) == (True, 28.0, 328.0)
    assert (untaxed["taxAmount"], [line["gstRate"] for line in untaxed["lines"]]) == (0.0, [0.0, 0.0])


def test_create_invoices_products_carry_their_gst_rate(call, goods):
    found = call("GET", "/api/ledger/invoice-products").json
    assert {product["productCode"]: product["gstRate"] for product in found} == {"TEA": 5.0, "SOAP": 18.0}
