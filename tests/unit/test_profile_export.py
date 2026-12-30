"""GET api/supplier/profile/export (export/service.py): Export My Data, the tables the app writes as an Excel workbook.

Only the Owner exports, any section; every other role gets 403. Statement counts: test_query_counts.py.
"""

import base64
import json
import re
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from supplier_service.auth import email_codes
from supplier_service.auth.models import SupplierEmailCode
from supplier_service.auth.roles import Role
from supplier_service.auth.sessions import refresh_token, start_session
from supplier_service.circles.models import Circle, CircleLocation
from supplier_service.export.service import OWNER_ONLY, SECTIONS
from supplier_service.extensions.database import db
from supplier_service.invoices.schemas import InvoiceLineInput
from supplier_service.invoices.service import send_invoice
from supplier_service.ledger.models import EntryType, LedgerAccount, LedgerEntry
from supplier_service.ledger.offline_invoices import Line, create_offline_invoice
from supplier_service.ledger.service import ensure_online_accounts
from supplier_service.notes.models import RetailerNote
from supplier_service.orders.service import reject_order
from supplier_service.retailers import connection_codes
from supplier_service.retailers.models import OrderDelivery, Retailer, RetailerSettings, SupplierConnection

from .factories import (
    ledger_entry, make_category, make_group, make_order, make_product, make_retailer, make_supplier, make_user,
    offline_account, set_price, standard_group,
)

URL = "/api/supplier/profile/export"
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
EVERY_SHEET = [
    "Account", "Users", "Products", "Prices", "Combo contents", "Inventory", "Stock movements", "Retailers", "Orders", "Order lines",
    "Invoices", "Invoice lines", "Ledger accounts", "Ledger entries", "Retailer notes",
]
# A PNG signature and some bytes no JSON would carry by chance.
LOGO = b"\x89PNG\r\n\x1a\n" + b"logo-bytes-0123456789-ZQXJ" * 4


def sheets(response) -> dict[str, dict]:
    assert response.status_code == 200, response.json
    return {sheet["name"]: sheet for sheet in response.json["sheets"]}


def names(response) -> list[str]:
    assert response.status_code == 200, response.json
    return [sheet["name"] for sheet in response.json["sheets"]]


def rows(sheet: dict) -> list[tuple]:
    return [tuple(row) for row in sheet["rows"]]


def fields(sheet: dict) -> dict:
    assert sheet["columns"] == ["Field", "Value"]
    return dict(rows(sheet))


def column(sheet: dict, name: str) -> list:
    index = sheet["columns"].index(name)
    return [row[index] for row in sheet["rows"]]


@pytest.fixture
def business(supplier, fixed_rates):
    """Something in every section of the supplier's export, at fixed times where the export shows them."""
    s = supplier
    s.gst_number = "27ABCDE1234F1Z5"
    s.logo, s.logo_content_type = LOGO, "image/png"
    s.created_at = datetime(2026, 10, 30, 8, 15, 30, 123456)
    s.privacy_policy_version = "2026-11-23"
    s.privacy_policy_accepted_at = datetime(2026, 10, 30, 8, 15, 31)
    s.marketing_opt_in = True
    s.owner.last_sign_in_at = datetime(2026, 11, 20, 6, 0)
    s.owner.set_password("Owner-Secret-1")
    db.session.commit()
    packer = make_user(s, Role.PACKER, name="Ravi Kumar", password="Packer-Secret-1")
    packer.created_at = datetime(2026, 11, 10, 9, 0)

    beverages = make_category(s, "Beverages")
    cola = make_product(s, "COLA", name="Cola 500ml", stock=100, category=beverages, barcode="8901234567890")
    beverages.hsn_code = "22021010"  # the HSN code Cola is exported and invoiced with
    cola.description, cola.image_filename, cola.reorder_level = "Chilled", "cola-1.png", 12
    cola.batch_number, cola.expiry_type, cola.expiry_date = "B-11", "BestBefore", date(2027, 3, 31)
    chips = make_product(s, "CHIPS", name="Potato Chips", stock=50)
    chips.reorder_level = 60
    make_product(s, "OLD", name="Old Stock", stock=None, active=False)
    wholesale = make_group(s, "Wholesale")
    set_price(standard_group(s), cola, "10.00")
    set_price(wholesale, cola, "9.50", effective_from=datetime(2026, 11, 1), effective_to=datetime(2026, 12, 31))
    set_price(standard_group(s), chips, "20.00")

    circle = Circle(supplier_id=s.id, name="Pune West", state="Maharashtra")
    db.session.add(circle)
    db.session.flush()
    kothrud = CircleLocation(supplier_id=s.id, circle_id=circle.id, name="Kothrud")
    db.session.add(kothrud)
    db.session.commit()
    make_retailer(s, 1, name="Green Valley Mart", group=wholesale, gst=True)
    make_retailer(s, 2, name="Apex Stores")
    settings = db.session.scalar(select(RetailerSettings).filter_by(supplier_id=s.id, retailer_id=1))
    settings.circle_id, settings.location_id = circle.id, kothrud.id
    green, apex = (db.session.scalar(select(SupplierConnection).filter_by(supplier_id=s.id, retailer_id=r)) for r in (1, 2))
    green.connected_at = datetime(2026, 11, 1, 4, 30, tzinfo=timezone.utc)
    apex.connected_at, apex.status = datetime(2026, 11, 1, 5, 0, tzinfo=timezone.utc), "Blocked"
    shop = offline_account(s, "Shree Kirana Stores")
    shop.contact_person, shop.phone, shop.address = "Mohan Lal", "+91 90000 20000", "5 Market Road, Pune"
    shop.notes, shop.circle_id, shop.account_no = "Pays on Fridays", circle.id, "A-17"
    shop.print_layout, shop.show_ship_to, shop.bill_to_position = "A4", True, "Right"  # Customize Retailer › Printing
    db.session.commit()

    first = make_order(s, [(cola, 2, "9.50"), (chips, 1, "20")], number="ORD-000001", order_date=datetime(2026, 11, 2, 9))
    invoice = send_invoice(
        first, [InvoiceLineInput(order_line_id=item.id, invoiced_quantity=item.quantity) for item in first.items],
        cartage=Decimal("50"),
    )
    invoice.invoice_date = datetime(2026, 11, 2, 12)
    invoice.packing_by_user_id = invoice.packed_by_user_id = packer.id
    invoice.packing_started_at, invoice.packed_at = datetime(2026, 11, 2, 12, 30), datetime(2026, 11, 2, 13)
    db.session.commit()
    second = make_order(s, [(cola, 5, "9.50")], number="ORD-000002", order_date=datetime(2026, 11, 3, 10, 30),
                        notes="Deliver after 5 pm")
    db.session.add(OrderDelivery(
        order_id=second.id, retailer_id=1, location_type="Store", name="Green Valley Mart - Kothrud",
        phone="+91 90000 10001", address="12 Paud Road", city="Pune", state="Maharashtra", country="India",
        postal_code="411038",
    ))
    rejected = make_order(s, [(chips, 2, "20")], retailer_id=2, number="ORD-000003", order_date=datetime(2026, 11, 4, 8))
    reject_order(rejected, "Out of stock")
    db.session.commit()

    offline = create_offline_invoice(shop, [Line(cola.id, 3, Decimal("10"))], gst_applicable=False, notes="Counter sale",
                                     packer_id=packer.id, e_way_bill_number="341012345678")
    db.session.commit()
    offline.invoice_date = offline.order.order_date = datetime(2026, 11, 5, 6)
    entry = db.session.scalar(select(LedgerEntry).filter_by(invoice_id=offline.id))
    entry.entry_date, entry.created_at = date(2026, 11, 5), datetime(2026, 11, 5, 6)
    ledger_entry(shop, EntryType.OPENING_BALANCE, "500", date(2026, 10, 1), created_at=datetime(2026, 11, 1, 5))
    ledger_entry(shop, EntryType.PAYMENT, "100", date(2026, 11, 6), payment_mode="Cash", collected_by="Ravi",
                 reference="RCPT-7", created_at=datetime(2026, 11, 6, 7))
    ledger_entry(shop, EntryType.PAYMENT, "40", date(2026, 11, 6), payment_mode="Cash", voided=True,
                 created_at=datetime(2026, 11, 6, 8))
    ensure_online_accounts(s.id)
    online = db.session.scalar(select(LedgerAccount).filter_by(supplier_id=s.id, retailer_id=1))
    ledger_entry(online, EntryType.PAYMENT, "50", date(2026, 11, 3), payment_mode="Upi",
                 created_at=datetime(2026, 11, 3, 9))
    return {"owner": s.owner, "packer": packer, "invoice": invoice.invoice_number, "offline": offline.invoice_number}


# -- who may export what ---------------------------------------------------------------------------


def test_signing_in_is_required(call):
    response = call("GET", URL, signed_in=False)

    assert response.status_code == 401
    assert response.json == {"message": "Your session has expired. Please sign in again."}


def test_the_owner_gets_every_sheet_in_order(call, business):
    assert names(call("GET", URL)) == EVERY_SHEET
    assert names(call("GET", f"{URL}?sections=")) == EVERY_SHEET
    assert names(call("GET", f"{URL}?sections={','.join(reversed(SECTIONS))}")) == EVERY_SHEET


@pytest.mark.parametrize("role", Role.STAFF)
def test_staff_may_not_export_anything(call, business, supplier, role):
    user = make_user(supplier, role)
    asked = ["", "?sections=", "?sections=account", *(f"?sections={section}" for section in SECTIONS[1:]),
             f"?sections={','.join(SECTIONS)}"]

    for query in asked:
        response = call("GET", f"{URL}{query}", as_=user)

        assert response.status_code == 403, query
        # The message the contract fixes, with the code this service gives every refusal by role.
        assert response.json == {"message": "Only the owner can export the business's data.", "code": "forbidden"}
        assert response.json["message"] == OWNER_ONLY


# -- sections ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("asked, expected", [
    ("orders,account", ["Account", "Orders", "Order lines"]),
    (" ledger , users,users ", ["Users", "Ledger accounts", "Ledger entries", "Retailer notes"]),
    ("inventory,,products,", ["Products", "Prices", "Combo contents", "Inventory", "Stock movements"]),
    ("invoices", ["Invoices", "Invoice lines"]),
    ("retailers,account,retailers", ["Account", "Retailers"]),
])
def test_only_the_sections_asked_for_in_the_fixed_order(call, business, asked, expected):
    assert names(call("GET", URL, query_string={"sections": asked})) == expected


def test_sections_may_be_given_more_than_once(call, business):
    assert names(call("GET", f"{URL}?sections=users&sections=account")) == ["Account", "Users"]


@pytest.mark.parametrize("asked, unknown", [
    ("account,bogus", "bogus"), ("Account", "Account"), ("orders,lines,x", "lines"), ("account, order", "order"),
])
def test_an_unknown_section_is_refused(call, supplier, asked, unknown):
    response = call("GET", URL, query_string={"sections": asked})

    assert response.status_code == 400
    assert response.json == {"message": f"Unknown export section: {unknown}."}


def test_staff_are_refused_before_the_sections_are_looked_at(call, supplier):
    response = call("GET", f"{URL}?sections=users,bogus", as_=make_user(supplier, Role.MANAGER))

    assert (response.status_code, response.json) == (403, {"message": OWNER_ONLY, "code": "forbidden"})


def test_a_business_without_data_still_gets_every_sheet(call, supplier):
    exported = sheets(call("GET", URL))

    assert list(exported) == EVERY_SHEET
    for name, sheet in exported.items():
        assert sheet["columns"], name
        if name not in ("Account", "Users"):
            assert sheet["rows"] == [], name
    assert column(exported["Users"], "Role") == ["Owner"]


# -- each sheet --------------------------------------------------------------------------------------


def test_the_owners_account_sheet_is_the_business_then_their_own_user(call, business, supplier):
    account = fields(sheets(call("GET", f"{URL}?sections=account"))["Account"])

    assert account == {
        "Supplier code": supplier.supplier_code,
        "Company name": "Acme Traders",
        "Trading currency": "INR",
        "UPI ID": None,
        "UPI merchant name": None,
        "Contact person": "Asha Verma",
        "Email": supplier.email,
        "Phone": "+91 98765 43210",
        "Address": "42 Industrial Estate",
        "City": "Pune",
        "State": "Maharashtra",
        "Country": "India",
        "Postal code": "411001",
        "GST number": "27ABCDE1234F1Z5",
        "Logo": "Yes",
        "Registered (UTC)": "2026-10-30 08:15:30",
        "Email verified (UTC)": "2026-11-01 00:00:00",
        "Privacy policy version": "2026-11-23",
        "Privacy policy accepted (UTC)": "2026-10-30 08:15:31",
        "Promotional offers": "Yes",
        "Your name": "Asha Verma",
        "Your email": supplier.email,
        "Your role": "Owner",
        "Last sign-in (UTC)": "2026-11-20 06:00:00",
    }


def test_a_business_registered_before_consent_was_asked(call, supplier):
    account = fields(sheets(call("GET", f"{URL}?sections=account"))["Account"])

    assert (account["Logo"], account["GST number"], account["Privacy policy version"]) == ("No", None, None)
    assert (account["Privacy policy accepted (UTC)"], account["Promotional offers"]) == (None, "No")


def test_users(call, business, supplier):
    users = sheets(call("GET", f"{URL}?sections=users"))["Users"]

    assert users["columns"] == ["Name", "Email", "Role", "Circle", "Active", "Added (UTC)", "Last sign-in (UTC)"]
    owner, packer = rows(users)
    assert owner[:5] == ("Asha Verma", supplier.email, "Owner", None, "Yes") and owner[6] == "2026-11-20 06:00:00"
    assert packer == ("Ravi Kumar", business["packer"].email, "Packer", None, "Yes", "2026-11-10 09:00:00", None)


def test_products_and_prices(call, business):
    exported = sheets(call("GET", f"{URL}?sections=products"))

    assert exported["Products"]["columns"] == [
        "Product code", "Name", "Description", "Category", "Unit", "Barcode", "Batch number", "Expiry type",
        "Expiry date", "HSN code", "GST rate (%)", "Reorder level", "Active", "Image URL",
    ]
    assert rows(exported["Products"]) == [
        ("CHIPS", "Potato Chips", None, None, "pcs", None, None, None, None, None, 18, 60, "Yes", None),
        ("COLA", "Cola 500ml", "Chilled", "Beverages", "pcs", "8901234567890", "B-11", "Best before", "2027-03-31",
         "22021010", 18, 12, "Yes", "http://localhost/media/products/cola-1.png"),
        ("OLD", "Old Stock", None, None, "pcs", None, None, None, None, None, 18, 10, "No", None),
    ]
    assert exported["Prices"]["columns"] == [
        "Product code", "Product name", "Price group", "Price", "Effective from", "Effective to",
    ]
    assert rows(exported["Prices"]) == [
        ("CHIPS", "Potato Chips", "Standard", 20, "2020-01-01", None),
        ("COLA", "Cola 500ml", "Standard", 10, "2020-01-01", None),
        ("COLA", "Cola 500ml", "Wholesale", 9.5, "2026-11-01", "2026-12-31"),
    ]


def test_inventory_and_stock_movements(call, business):
    exported = sheets(call("GET", f"{URL}?sections=inventory"))

    inventory = exported["Inventory"]
    assert inventory["columns"] == [
        "Product code", "Product name", "On hand", "Reserved", "Cart holds", "Available", "Reorder level", "Low stock",
        "Last updated (UTC)",
    ]
    # CHIPS: 50, 1 invoiced; the rejected order's reservation released. COLA: 100, 2 invoiced, 3 sold offline, 5 reserved
    # by the pending order. OLD has no stock record.
    assert [row[:8] for row in rows(inventory)] == [
        ("CHIPS", "Potato Chips", 49, 0, 0, 49, 60, "Yes"),
        ("COLA", "Cola 500ml", 95, 5, 0, 90, 12, "No"),
    ]
    assert all(TIMESTAMP.fullmatch(stamp) for stamp in column(inventory, "Last updated (UTC)"))

    movements = exported["Stock movements"]
    assert movements["columns"] == [
        "Date (UTC)", "Product code", "Product name", "Type", "Quantity", "Balance after", "Reference type", "Reference",
        "Remarks",
    ]
    assert [row[1:8] for row in rows(movements)] == [
        ("COLA", "Cola 500ml", "Stock Added", 100, 100, "Opening stock", None),
        ("CHIPS", "Potato Chips", "Stock Added", 50, 50, "Opening stock", None),
        ("COLA", "Cola 500ml", "Stock Removed", 2, 98, "Invoice", business["invoice"]),
        ("CHIPS", "Potato Chips", "Stock Removed", 1, 49, "Invoice", business["invoice"]),
        ("COLA", "Cola 500ml", "Stock Removed", 3, 95, "Invoice", business["offline"]),
    ]
    assert column(movements, "Remarks")[2] == f"Dispatched on invoice {business['invoice']} (order ORD-000001)"


def test_retailers_connected_then_offline(call, business):
    retailers = sheets(call("GET", f"{URL}?sections=retailers"))["Retailers"]

    assert retailers["columns"] == [
        "Retailer code", "Name", "Online", "Status", "Contact person", "Email", "Phone", "Address", "City", "State",
        "Postal code", "Country", "GST number", "Price group", "GST applicable", "Circle", "Location", "Connected (UTC)",
    ]
    assert rows(retailers) == [
        ("RTL-000002", "Apex Stores", "Yes", "Blocked", "Ravi Kumar", "orders2@retailer.example", "+91 90000 10000",
         "10, MG Road", "Pune", "Maharashtra", "411005", "India", None, "Standard", "Yes", None, None,
         "2026-11-01 05:00:00"),
        ("RTL-000001", "Green Valley Mart", "Yes", "Active", "Ravi Kumar", "orders1@retailer.example",
         "+91 90000 10000", "10, MG Road", "Pune", "Maharashtra", "411005", "India", None, "Wholesale", "Yes",
         "Pune West", "Kothrud", "2026-11-01 04:30:00"),
        (None, "Shree Kirana Stores", "No", None, "Mohan Lal", None, "+91 90000 20000", "5 Market Road, Pune", None,
         None, None, None, None, None, None, "Pune West", None, None),
    ]


def test_orders_and_their_lines(call, business):
    exported = sheets(call("GET", f"{URL}?sections=orders"))

    assert exported["Orders"]["columns"] == [
        "Order number", "Order date (UTC)", "Retailer", "Retailer code", "Offline", "Status", "Amount", "Invoice number",
        "Notes", "Rejection reason", "Deliver to",
    ]
    assert rows(exported["Orders"]) == [
        ("ORD-000001", "2026-11-02 09:00:00", "Green Valley Mart", "RTL-000001", "No", "Invoiced", 39,
         business["invoice"], None, None, None),
        ("ORD-000002", "2026-11-03 10:30:00", "Green Valley Mart", "RTL-000001", "No", "Pending", 47.5, None,
         "Deliver after 5 pm", None, "Green Valley Mart - Kothrud, 12 Paud Road, Pune, Maharashtra, 411038, India"),
        ("ORD-000003", "2026-11-04 08:00:00", "Apex Stores", "RTL-000002", "No", "Supplier Rejected", 40, None, None,
         "Out of stock", None),
        ("ORD-000004", "2026-11-05 06:00:00", "Shree Kirana Stores", None, "Yes", "Invoiced", 30, business["offline"],
         "Counter sale", None, "Shree Kirana Stores, 5 Market Road, Pune"),
    ]
    assert exported["Order lines"]["columns"] == [
        "Order number", "Product code", "Product name", "Quantity", "Unit price", "Line total",
    ]
    assert rows(exported["Order lines"]) == [
        ("ORD-000001", "COLA", "Cola 500ml", 2, 9.5, 19),
        ("ORD-000001", "CHIPS", "Potato Chips", 1, 20, 20),
        ("ORD-000002", "COLA", "Cola 500ml", 5, 9.5, 47.5),
        ("ORD-000003", "CHIPS", "Potato Chips", 2, 20, 40),
        ("ORD-000004", "COLA", "Cola 500ml", 3, 10, 30),
    ]


def test_invoices_and_their_lines(call, business):
    exported = sheets(call("GET", f"{URL}?sections=invoices"))

    assert exported["Invoices"]["columns"] == [
        "Invoice number", "Invoice date (UTC)", "Order number", "E-way bill number", "Retailer", "Offline", "Status",
        "Subtotal", "Cartage", "GST rate (%)", "GST", "Supply", "CGST", "SGST", "IGST", "Grand total", "Notes",
        "Packing status", "Sent to packer", "Packed by", "Packed (UTC)", "Cancelled (UTC)", "Cancel reason",
    ]
    # The pending order's draft isn't an invoice yet; none was planned here, but drafts never show anyway.
    within = "Within the state (CGST + SGST)"
    assert rows(exported["Invoices"]) == [
        (business["invoice"], "2026-11-02 12:00:00", "ORD-000001", None, "Green Valley Mart", "No", "Invoiced", 39, 50, 18,
         16.02, within, 8.01, 8.01, 0, 105.02, None, "Packed", None, "Ravi Kumar", "2026-11-02 13:00:00", None, None),
        # Create Invoice sent the offline one to Ravi Kumar to pack.
        (business["offline"], "2026-11-05 06:00:00", "ORD-000004", "341012345678", "Shree Kirana Stores", "Yes", "Invoiced",
         30, 0, 0, 0, within, 0, 0, 0, 30, "Counter sale", "Waiting", "Ravi Kumar", None, None, None, None),
    ]
    assert exported["Invoice lines"]["columns"] == [
        "Invoice number", "Product code", "Product name", "HSN code", "Ordered quantity", "Invoiced quantity",
        "Unit price", "Line total", "GST rate (%)",
    ]
    assert rows(exported["Invoice lines"]) == [
        (business["invoice"], "COLA", "Cola 500ml", "22021010", 2, 2, 9.5, 19, 18),
        (business["invoice"], "CHIPS", "Potato Chips", None, 1, 1, 20, 20, 18),
        (business["offline"], "COLA", "Cola 500ml", "22021010", 3, 3, 10, 30, 0),  # without GST
    ]


def test_ledger_accounts_and_every_accounts_statement(call, business):
    exported = sheets(call("GET", f"{URL}?sections=ledger"))

    assert exported["Ledger accounts"]["columns"] == [
        "Name", "A/C no.", "Online", "Retailer code", "Contact person", "Phone", "Address", "Notes", "Circle",
        "Location", "Opening balance", "Opening balance date", "Last payment date", "Last payment amount", "Balance",
        "Printing layout", "Show Ship To", "Bill To position",
    ]
    address = "10, MG Road\nPune, Maharashtra, 411005, India"
    assert rows(exported["Ledger accounts"]) == [
        ("Apex Stores", None, "Yes", "RTL-000002", "Ravi Kumar", "+91 90000 10000", address, None, None, None, None,
         None, None, None, 0, "A5", "No", "Left"),
        ("Green Valley Mart", None, "Yes", "RTL-000001", "Ravi Kumar", "+91 90000 10000", address, None, "Pune West",
         "Kothrud", None, None, "2026-11-03", 50, 55.02, "A5", "No", "Left"),
        ("Shree Kirana Stores", "A-17", "No", None, "Mohan Lal", "+91 90000 20000", "5 Market Road, Pune",
         "Pays on Fridays", "Pune West", None, 500, "2026-10-01", "2026-11-06", 100, 430, "A4", "Yes", "Right"),  # customized
    ]
    entries = exported["Ledger entries"]
    assert entries["columns"] == [
        "Account", "Date", "Type", "Description", "Reference", "Payment mode", "Collected by", "Notes", "Debit",
        "Credit", "Balance", "Voided", "Void reason", "Recorded (UTC)",
    ]
    assert rows(entries) == [
        ("Green Valley Mart", "2026-11-02", "Online Order", "Online order ORD-000001", business["invoice"], None, None,
         None, 105.02, 0, 105.02, "No", None, "2026-11-02 12:00:00"),
        ("Green Valley Mart", "2026-11-03", "Payment", "Payment (UPI)", None, "UPI", None, None, 0, 50, 55.02, "No",
         None, "2026-11-03 09:00:00"),
        ("Shree Kirana Stores", "2026-10-01", "Opening Balance", "Opening balance", None, None, None, None, 500, 0, 500,
         "No", None, "2026-11-01 05:00:00"),
        ("Shree Kirana Stores", "2026-11-05", "Offline Order",
         f"Offline order ORD-000004, invoice {business['offline']}", business["offline"], None, None, "Counter sale", 30,
         0, 530, "No", None, "2026-11-05 06:00:00"),
        ("Shree Kirana Stores", "2026-11-06", "Payment", "Payment (Cash), collected by Ravi", "RCPT-7", "Cash", "Ravi",
         None, 0, 100, 430, "No", None, "2026-11-06 07:00:00"),
        ("Shree Kirana Stores", "2026-11-06", "Payment", "Payment (Cash)", None, "Cash", None, None, 0, 40, None, "Yes",
         "Entered twice", "2026-11-06 08:00:00"),
    ]


def test_the_notes_on_retailers_by_retailer_then_as_added(call, supplier, other_supplier):
    shop = offline_account(supplier, "Shree Kirana Stores")
    make_retailer(supplier, 1)
    mart = LedgerAccount(supplier_id=supplier.id, retailer_id=1)  # its name is the retailer's own
    elsewhere = offline_account(other_supplier, "Another Business's Shop")
    db.session.add(mart)
    db.session.flush()
    db.session.add_all([
        RetailerNote(account_id=shop.id, description="Added later", created_at=datetime(2026, 11, 4, 8)),
        RetailerNote(account_id=shop.id, description="Pays on Saturdays.\nCall first.",
                     created_at=datetime(2026, 11, 1, 8), edited_at=datetime(2026, 11, 3, 10, 15)),
        RetailerNote(account_id=mart.id, description="Gate at the back", created_at=datetime(2026, 11, 2, 9, 30)),
        RetailerNote(account_id=elsewhere.id, description="Not this business's", created_at=datetime(2026, 11, 1)),
    ])
    db.session.commit()

    notes = sheets(call("GET", f"{URL}?sections=ledger"))["Retailer notes"]

    assert notes["columns"] == ["Retailer", "Description", "Added (UTC)", "Edited (UTC)"]
    assert rows(notes) == [
        ("Green Valley Mart", "Gate at the back", "2026-11-02 09:30:00", None),
        ("Shree Kirana Stores", "Pays on Saturdays.\nCall first.", "2026-11-01 08:00:00", "2026-11-03 10:15:00"),
        ("Shree Kirana Stores", "Added later", "2026-11-04 08:00:00", None),
    ]


def test_the_ledger_has_an_account_for_every_connected_retailer(call, supplier):
    # As the Ledger page does, the export creates the accounts of retailers no ledger read has met yet.
    make_retailer(supplier, 5, name="New Mart")

    accounts = sheets(call("GET", f"{URL}?sections=ledger"))["Ledger accounts"]

    assert column(accounts, "Name") == ["New Mart"]
    assert column(accounts, "Balance") == [0]


# -- what the export never holds ---------------------------------------------------------------------


def test_every_sheet_follows_the_workbook_rules(call, business):
    exported = call("GET", URL).json["sheets"]

    assert len({sheet["name"] for sheet in exported}) == len(exported)
    for sheet in exported:
        assert 1 <= len(sheet["name"]) <= 31 and not set(sheet["name"]) & set(":\\/?*[]"), sheet["name"]
        assert sheet["columns"] and all(isinstance(name, str) and name for name in sheet["columns"])
        for row in sheet["rows"]:
            assert len(row) == len(sheet["columns"]), (sheet["name"], row)
            for cell in row:
                assert cell is None or type(cell) in (str, int, float), (sheet["name"], row)
                assert cell != "", (sheet["name"], row)  # empty is null


def test_timestamps_are_utc_without_a_time_zone_and_dates_are_plain(call, business):
    exported = sheets(call("GET", URL))

    labelled = {field: value for field, value in rows(exported["Account"])}
    stamps = [value for field, value in labelled.items() if field.endswith(" (UTC)")]
    dates = []
    for sheet in exported.values():
        for index, name in enumerate(sheet["columns"]):
            cells = [row[index] for row in sheet["rows"] if row[index] is not None]
            if name.endswith(" (UTC)"):
                stamps += cells
            elif name in ("Date", "Effective from", "Effective to", "Opening balance date", "Last payment date"):
                dates += cells
    assert len(stamps) > 20 and all(TIMESTAMP.fullmatch(value) for value in stamps if value is not None)
    assert len(dates) > 10 and all(DAY.fullmatch(value) for value in dates)
    # Nothing else looks like a date or time: the API's ISO forms ("...T...Z", "T00:00:00") never appear.
    assert not re.search(r"\d{2}T\d{2}:\d{2}", json.dumps(exported))


def test_no_secret_ever_appears(call, business, supplier):
    owner, packer = business["owner"], business["packer"]
    session = start_session(owner)
    db.session.commit()
    token = refresh_token(session)
    assert email_codes.issue_and_send(owner, email_codes.RESET)
    code = connection_codes.generate(supplier.id).code
    retailer = db.session.get(Retailer, 1)
    retailer.password_hash = "pbkdf2:sha256:600000$retailer-only-secret-hash"
    db.session.commit()
    code_hash = db.session.scalar(select(SupplierEmailCode.code_hash).filter_by(user_id=owner.id))

    text = call("GET", URL).get_data(as_text=True)

    secrets = [
        owner.password_hash, packer.password_hash, session.public_id, token, code_hash, code,
        "retailer-only-secret-hash", base64.b64encode(LOGO).decode(), LOGO.decode("latin-1"), "logo-bytes",
    ]
    for secret in secrets:
        assert secret and secret not in text
    assert "pbkdf2" not in text and "scrypt" not in text


def test_no_other_suppliers_data_appears(call, business, supplier):
    other = make_supplier("Rival Wholesale")
    rival_staff = make_user(other, Role.MANAGER, name="Rival Staffer")
    product = make_product(other, "RIVALPROD", name="Rival Secret Product", stock=30)
    set_price(make_group(other, "Rival Tier"), product, "77.00")
    make_retailer(other, 9, name="Rival Only Mart")
    make_retailer(other, 1)  # a retailer both suppliers serve: only this supplier's dealings with it are exported
    make_order(other, [(product, 4, "77")], retailer_id=1, number="ORD-777777")
    rival_shop = offline_account(other, "Rival Kirana")
    ledger_entry(rival_shop, EntryType.PAYMENT, "123.45", date(2026, 11, 7), payment_mode="Cash",
                 notes="rival-ledger-note")
    create_offline_invoice(rival_shop, [Line(product.id, 1, Decimal("77"))], gst_applicable=True, notes="rival-sale")
    db.session.commit()

    text = call("GET", URL).get_data(as_text=True)

    for theirs in (
        "Rival Wholesale", other.supplier_code, other.email, rival_staff.email, "Rival Staffer", "RIVALPROD",
        "Rival Secret Product", "Rival Tier", "Rival Only Mart", "ORD-777777", "Rival Kirana", "rival-ledger-note",
        "rival-sale", f"INV-{other.id:04d}-",
    ):
        assert theirs not in text
    exported = sheets(call("GET", URL))
    assert column(exported["Order lines"], "Order number").count("ORD-000001") == 2
    assert len(exported["Users"]["rows"]) == 2
