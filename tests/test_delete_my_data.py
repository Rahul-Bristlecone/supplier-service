"""Delete My Data: POST api/supplier/profile/delete (deletion/service.py), the privacy policy's §6.2.

Only the Owner, who closes the business, confirming with their own password; any other role is refused with 403, and a
refusal changes nothing. Afterwards nothing personal is left in any table, the records the law and retailers need are
kept, the old tokens and sign-ins stop working, and the email addresses can be used again.
"""

import base64
import importlib.util
import io
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from sqlalchemy import LargeBinary, String, event, func, select, text

from conftest import PASSWORD, Api, connect_retailer, outbox, place_order, registration, verify_email
from supplier_service.auth.models import Supplier, SupplierEmailCode, SupplierSession, SupplierUser
from supplier_service.catalogue.models import Category, Product, ProductContent
from supplier_service.circles.models import Circle, CircleLocation
from supplier_service.deletion.service import (
    CLOSED_REJECTION, FORMER_USER, OWNER_ONLY, PASSWORD_REQUIRED, WRONG_PASSWORD, supplier_placeholder_email,
    user_placeholder_email,
)
from supplier_service.extensions.database import db
from supplier_service.inventory.models import Inventory, InventoryTransaction
from supplier_service.invoices.models import Invoice, InvoiceLine
from supplier_service.ledger.models import LedgerAccount, LedgerEntry
from supplier_service.notes.models import RetailerNote
from supplier_service.notifications.models import SupplierNotification
from supplier_service.orders.models import Order, OrderItem
from supplier_service.pricing.models import PriceGroup, ProductPrice
from supplier_service.retailers.models import (
    RetailerPriceGroup, RetailerSettings, SupplierConnection, SupplierConnectionCode,
)
from supplier_service.retailers.shared_views import RETAILER_PRODUCTS, SUPPLIER_DIRECTORY, refresh_shared_views

URL = "/api/supplier/profile/delete"
STAFF_PASSWORD = "Staff1234"
UNKNOWN_EMAIL = "nobody-registered@example.com"
# Who the business's people are: the owner registers with conftest.registration()'s details.
OWNER = SimpleNamespace(name="Asha Verma", email="acme@example.com", phone="+91 98765 43210")
MANAGER = SimpleNamespace(name="Meera Iyer", email="meera@acme.example")
PACKER = SimpleNamespace(name="Kabir Das", email="kabir@acme.example")
# An offline retailer's contact, kept by the supplier on the retailer's ledger account.
OFFLINE = SimpleNamespace(name="Shree Kirana Stores", address="5 Market Road, Pune", contact="Gopal Rao",
                          phone="+91 98220 55555", notes="Pays on Saturdays")
# Notes page notes on retailers (api/notes): free text, here about the people at two shops.
NOTES = ("Ask for Ramesh's wife at the back door", "Owner's son collects the goods")
EVERYONE = (OWNER.name, OWNER.email, OWNER.phone, MANAGER.name, MANAGER.email, PACKER.name, PACKER.email,
            OFFLINE.contact, OFFLINE.phone, OFFLINE.notes, *NOTES)


# -- helpers -----------------------------------------------------------------------------------------


def png(color="teal") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(out, "PNG")
    return out.getvalue()


def sign_in(client, email: str, password: str) -> tuple[Api, str]:
    """The user's API client and the refresh token of their new session."""
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.json
    return Api(client, r.json["token"], r.json["supplier"]), r.json["refreshToken"]


def login_answer(client, email: str, password: str) -> tuple[int, dict]:
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    return r.status_code, r.json


def ok(response, status=200):
    assert response.status_code == status, response.json
    return response.json


def snapshot(app) -> dict[str, list[tuple]]:
    """Every row of every table (the retailer service's too), in key order."""
    with app.app_context():
        return {
            table.fullname: db.session.execute(select(table).order_by(*table.primary_key.columns)).all()
            for table in db.metadata.sorted_tables
        }


def changed_tables(before: dict, after: dict) -> set[str]:
    return {name for name in before if before[name] != after[name]}


def where_found(app, *values: str) -> list[tuple[str, str, str]]:
    """(table, column, value) for every text column of every table holding one of `values`, ignoring case."""
    found = []
    with app.app_context():
        for table in db.metadata.sorted_tables:
            for column in table.columns:
                if not isinstance(column.type, String):  # Text is a String too
                    continue
                for value in values:
                    hits = db.session.scalar(
                        select(func.count()).select_from(table).where(func.lower(column).contains(value.lower()))
                    )
                    if hits:
                        found.append((table.fullname, column.name, value))
    return found


def binary_values(app) -> list[tuple[str, str]]:
    """(table, column) for every binary column holding something (the logo is the only one)."""
    with app.app_context():
        return [
            (table.fullname, column.name)
            for table in db.metadata.sorted_tables for column in table.columns
            if isinstance(column.type, LargeBinary)
            and db.session.scalar(select(func.count()).select_from(table).where(column.is_not(None)))
        ]


def rows(app, model, *conditions) -> list:
    with app.app_context():
        found = db.session.scalars(select(model).where(*conditions)).all()
        db.session.expunge_all()
        return found


def count(app, model, *conditions) -> int:
    with app.app_context():
        return db.session.scalar(select(func.count()).select_from(model).where(*conditions))


def today(api) -> date:
    return date.fromisoformat(api.get("/api/ledger/summary").json["date"][:10])


def statements_of(app, api: Api, password: str) -> int:
    """How many SQL statements the user's Delete My Data takes (it must answer 204). Like a real request, it gets its
    own app context, and so its own database session: nothing comes from an earlier request's identity map."""
    seen = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(db.engine, "before_cursor_execute", listener)
    try:
        with app.app_context():
            assert api.post(URL, {"password": password}).status_code == 204
    finally:
        event.remove(db.engine, "before_cursor_execute", listener)
    return len(seen)


def _sqlite_view(statement: str) -> str:
    """A shared view's statement as SQLite runs it: a TEMP view (only those may read attached schemas, which stand in
    for PostgreSQL's here), with SQLite's clock instead of PostgreSQL's."""
    statement = (
        statement.replace("CREATE OR REPLACE VIEW public.", "CREATE TEMP VIEW ")
        .replace("(now() AT TIME ZONE 'UTC')", "CURRENT_TIMESTAMP")
        .replace("date_trunc('day', CURRENT_TIMESTAMP)", "date(CURRENT_TIMESTAMP)")
    )
    assert "now()" not in statement and "date_trunc" not in statement, "Translate the view's new function for SQLite"
    return statement


def through_retailer_views(app, *queries: str) -> list[list[tuple]]:
    """The rows of each query, run against the views the retailer service reads (retailers/shared_views.py) as it
    reads them. "{v}" in a query stands for the views' schema."""
    with app.app_context():
        connection = db.session.connection()
        sqlite = connection.dialect.name == "sqlite"
        try:
            if sqlite:
                for statement in (SUPPLIER_DIRECTORY, RETAILER_PRODUCTS):
                    connection.exec_driver_sql(_sqlite_view(statement))
                prefix = ""
            else:
                refresh_shared_views(connection)
                prefix = "public."
            return [[tuple(row) for row in connection.execute(text(query.format(v=prefix)))] for query in queries]
        finally:
            if sqlite:
                connection.exec_driver_sql("DROP VIEW IF EXISTS temp.retailer_supplier_directory")
                connection.exec_driver_sql("DROP VIEW IF EXISTS temp.retailer_products")
            db.session.rollback()  # PostgreSQL: DDL is transactional, so the views go too


DIRECTORY = (
    "SELECT supplier_code, supplier_name, contact_email, contact_phone, is_active FROM {v}retailer_supplier_directory"
)
CATALOGUE = "SELECT retailer_id, product_code FROM {v}retailer_products"


def seller_on(table: str, supplier_id: int, retailer_id: int = 1) -> str:
    """A retailer's orders or invoices from one supplier, with the seller as the retailer service shows it: from the
    directory, outer-joined (its orders/service.py and invoices/service.py)."""
    return (
        "SELECT d.supplier_name, d.supplier_code, d.gst_number, d.address, d.city, d.state, d.postal_code, d.country,"
        f" d.contact_email, d.contact_phone FROM supplier.{table} r"
        " LEFT JOIN {v}retailer_supplier_directory d ON d.supplier_id = r.supplier_id"
        f" WHERE r.retailer_id = {retailer_id} AND r.supplier_id = {supplier_id} ORDER BY r.id"
    )


def visible_to_retailers(app) -> tuple[set[str], set[tuple[int, str]]]:
    """The supplier codes in public.retailer_supplier_directory, and (retailer id, product code) in
    public.retailer_products."""
    directory, catalogue = through_retailer_views(app, DIRECTORY, CATALOGUE)
    return {row[0] for row in directory}, set(catalogue)


# -- the business ------------------------------------------------------------------------------------


@pytest.fixture
def business(app, client):
    """Acme Traders, with everything Delete My Data touches: an owner with a logo, a Manager and a Packer (each signed
    in), products with categories, images, barcodes and prices in two groups, retailers with a price group, GST setting
    and area, a circle, invoiced and pending orders (one with an Edit Order draft), an invoice packed by the Packer and
    one they're packing, payments collected by the Manager, an offline retailer with an invoice, a connection code and
    a password reset code, and a combo of two products, never packed."""
    ok(client.post("/api/auth/register", json=registration(
        logo={"contentType": "image/png", "data": base64.b64encode(png()).decode()}, marketingOptIn=True,
    )), 201)
    verify_email(client)
    owner, owner_refresh = sign_in(client, OWNER.email, PASSWORD)
    supplier_id = owner.supplier["id"]
    users = {}
    for person, role in ((MANAGER, "Manager"), (PACKER, "Packer")):
        users[role] = ok(owner.post("/api/users", {
            "displayName": person.name, "email": person.email, "role": role, "password": STAFF_PASSWORD,
        }), 201)
    manager, manager_refresh = sign_in(client, MANAGER.email, STAFF_PASSWORD)
    packer, packer_refresh = sign_in(client, PACKER.email, STAFF_PASSWORD)

    drinks = owner.category("Beverages")
    soft = owner.category("Soft drinks", parent_id=drinks["id"])

    def product(code, stock, barcode=None, contents=None):
        return ok(owner.post("/api/products", {
            "productCode": code, "name": code.title(), "description": f"{code.title()}, described", "barcode": barcode,
            "categoryId": soft["id"], "measurementType": "Volume", "packageQuantity": 500, "packageUom": "ml", "unitOfMeasure": "Bottle", "initialStock": stock, "status": "Active",
            "contents": contents,
        }), 201)

    cola, soda = product("COLA", 100, barcode="8901234567890"), product("SODA", 50)
    juice = product("JUICE", 0)  # nothing refers to it: no order, no stock movement, no stock
    water, soap = product("WATER", 10), product("SOAP", 20)  # water: a stock record only
    # A combo never packed: nothing refers to it but its contents.
    duo = product("DUO", 0, contents=[{"productId": cola["id"], "quantity": 1}, {"productId": soda["id"], "quantity": 2}])
    for item in (cola, soda):
        ok(owner.post(f"/api/products/{item['id']}/image", data={"file": (io.BytesIO(png("red")), "photo.png")},
                      content_type="multipart/form-data"))

    standard = owner.price_group("Standard")
    wholesale = owner.price_group("Wholesale")
    prices = ((standard, cola, 50), (standard, soda, 30), (standard, juice, 20), (wholesale, cola, 45))
    for group, item, price in prices:
        ok(owner.put(f"/api/pricegroups/{group['id']}/prices/{item['id']}", {"price": price}))

    connect_retailer(app, supplier_id, None, retailer_id=1, name="Green Valley Mart")
    connect_retailer(app, supplier_id, None, retailer_id=2, name="City Fresh Grocers")
    ok(owner.put("/api/retailers/1/price-group", {"priceGroupId": wholesale["id"]}))
    ok(owner.put("/api/retailers/2/gst", {"gstApplicable": False}))
    north = ok(owner.post("/api/circles", {
        "name": "North", "locations": [{"name": "Karol Bagh"}, {"name": "Rohini"}],
    }), 201)
    karol_bagh, rohini = (location["id"] for location in north["locations"])
    ok(owner.put("/api/retailers/1/area", {"circleId": north["id"], "locationId": karol_bagh}))

    def invoice(order_id):
        lines = [{"orderLineId": line["id"], "invoicedQuantity": line["quantity"]}
                 for line in owner.get(f"/api/orders/{order_id}").json["lines"]]
        return ok(owner.post("/api/invoices", {"orderId": order_id, "lines": lines}), 201)

    orders = {
        "packed": place_order(app, supplier_id, 1, [(cola["id"], 4, 45)], number="ORD-0001"),
        "draft": place_order(app, supplier_id, 2, [(soda["id"], 3, 30)], number="ORD-0002"),
        "pending": place_order(app, supplier_id, 1, [(cola["id"], 2, 45), (soda["id"], 1, 30)], number="ORD-0003"),
        "packing": place_order(app, supplier_id, 1, [(soda["id"], 1, 30)], number="ORD-0004"),
    }
    packed, packing = invoice(orders["packed"]), invoice(orders["packing"])
    draft_line = owner.get(f"/api/orders/{orders['draft']}").json["lines"][0]["id"]
    ok(owner.put(f"/api/orders/{orders['draft']}/invoiced-quantities",
                 {"lines": [{"orderLineId": draft_line, "invoicedQuantity": 2}]}))
    ok(packer.post(f"/api/invoices/{packed['id']}/packing/start"))
    ok(packer.post(f"/api/invoices/{packed['id']}/packing/finish"))
    ok(packer.post(f"/api/invoices/{packing['id']}/packing/start"))

    day = today(owner)
    account = next(a for a in owner.get("/api/ledger/accounts").json["items"] if a["retailerId"] == 1)
    payments = [
        ok(owner.post(f"/api/ledger/accounts/{account['id']}/entries", {
            "type": "Payment", "date": day.isoformat(), "amount": amount, "paymentMode": "Cash", "collectedBy": by,
        }), 201)
        for amount, by in ((50, MANAGER.name), (20, MANAGER.name.upper()), (10, "Mohan"))
    ]
    offline = ok(owner.post("/api/ledger/accounts", {
        "name": OFFLINE.name, "contactPerson": OFFLINE.contact, "phone": OFFLINE.phone, "address": OFFLINE.address,
        "notes": OFFLINE.notes, "circleId": north["id"], "locationId": rohini,
    }), 201)
    offline_invoice = ok(owner.post(f"/api/ledger/accounts/{offline['id']}/invoices",
                                    {"lines": [{"productId": soap["id"], "quantity": 3, "unitPrice": 25}]}), 201)
    for account_id, note in zip((account["id"], offline["id"]), NOTES):
        ok(manager.post("/api/notes", {"accountId": account_id, "description": note}), 201)

    ok(owner.post("/api/retailers/connection-code"), 201)
    ok(client.post("/api/auth/password-reset/request", json={"email": MANAGER.email}), 204)

    return SimpleNamespace(
        id=supplier_id, owner=owner, manager=manager, packer=packer,
        refresh={"owner": owner_refresh, "manager": manager_refresh, "packer": packer_refresh},
        manager_id=users["Manager"]["id"], packer_id=users["Packer"]["id"],
        products={"cola": cola, "soda": soda, "juice": juice, "water": water, "soap": soap, "duo": duo},
        orders=orders, packed=packed, packing=packing, account=account, payments=payments, day=day,
        offline=offline, offline_invoice=offline_invoice,
    )


@pytest.fixture
def other_supplier(app, client):
    """Another business, connected to retailer 1 with a product in its catalogue: what must stay visible."""
    ok(client.post("/api/auth/register", json=registration("other@example.com", "Other Supplies")), 201)
    verify_email(client, "other@example.com")
    other, _ = sign_in(client, "other@example.com", PASSWORD)
    tea = other.product("TEA", "Tea", stock=5)
    ok(other.put(f"/api/pricegroups/{other.price_group('Standard')['id']}/prices/{tea['id']}", {"price": 99}))
    with app.app_context():
        db.session.add(SupplierConnection(retailer_id=1, supplier_id=other.supplier["id"]))
        db.session.commit()
    return other


def supplier_row(app, supplier_id: int) -> Supplier:
    with app.app_context():
        supplier = db.session.get(Supplier, supplier_id)
        _ = supplier.logo  # deferred: load it before the session goes
        db.session.expunge(supplier)
        return supplier


# -- refusals ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("body, message", [
    # body(the user's own password)
    pytest.param(lambda _: None, PASSWORD_REQUIRED, id="no body"),
    pytest.param(lambda _: {}, PASSWORD_REQUIRED, id="no password"),
    pytest.param(lambda _: {"password": None}, PASSWORD_REQUIRED, id="null"),
    pytest.param(lambda _: {"password": ""}, PASSWORD_REQUIRED, id="empty"),
    pytest.param(lambda _: {"password": "   "}, PASSWORD_REQUIRED, id="blank"),
    pytest.param(lambda _: {"password": 12345678}, PASSWORD_REQUIRED, id="a number"),
    pytest.param(lambda own: {"password": [own]}, PASSWORD_REQUIRED, id="a list"),
    pytest.param(lambda _: {"password": "Wrong@1234"}, WRONG_PASSWORD, id="wrong"),
    pytest.param(lambda own: {"password": own.lower()}, WRONG_PASSWORD, id="wrong case"),
    pytest.param(lambda own: {"password": f" {own} "}, WRONG_PASSWORD, id="not trimmed"),
])
def test_a_refusal_changes_nothing(app, business, body, message):
    before = snapshot(app)

    r = business.owner.post(URL, body(PASSWORD))

    assert (r.status_code, r.json) == (400, {"message": message})
    assert snapshot(app) == before
    assert business.owner.get("/api/auth/me").status_code == 200


def test_another_users_password_doesnt_do(business):
    r = business.owner.post(URL, {"password": STAFF_PASSWORD})  # the manager's

    assert (r.status_code, r.json) == (400, {"message": WRONG_PASSWORD})


@pytest.mark.parametrize("who", ["manager", "packer"])
@pytest.mark.parametrize("body", [
    pytest.param({"password": STAFF_PASSWORD}, id="their own password"),
    pytest.param({"password": PASSWORD}, id="the owner's password"),
    pytest.param({"password": "Wrong@1234"}, id="wrong"),
    pytest.param(None, id="no body"),
])
def test_staff_are_refused_before_the_password_and_nothing_changes(app, client, business, who, body):
    before = snapshot(app)

    r = getattr(business, who).post(URL, body)

    # The message the contract fixes, with the code this service gives every refusal by role.
    assert r.status_code == 403
    assert r.json == {"message": "Only the owner can delete the business's data.", "code": "forbidden"}
    assert r.json["message"] == OWNER_ONLY
    assert snapshot(app) == before
    assert getattr(business, who).get("/api/auth/me").status_code == 200
    assert business.owner.get("/api/supplier/profile").status_code == 200
    assert client.post("/api/auth/refresh", json={"refreshToken": business.refresh[who]}).status_code == 200


def test_signed_out_is_401(client):
    assert client.post(URL, json={"password": PASSWORD}).status_code == 401


# -- the owner closes the business -------------------------------------------------------------------


def test_the_owner_closes_the_business_and_no_one_can_sign_in(app, client, business):
    unknown = login_answer(client, UNKNOWN_EMAIL, PASSWORD)

    r = business.owner.post(URL, {"password": PASSWORD})

    assert (r.status_code, r.data) == (204, b"")
    for api in (business.owner, business.manager, business.packer):
        assert api.get("/api/auth/me").status_code == 401
        assert api.get("/api/supplier/profile/export").status_code == 401
        assert api.post(URL, {"password": PASSWORD}).status_code == 401
    for token in business.refresh.values():
        assert client.post("/api/auth/refresh", json={"refreshToken": token}).status_code == 401
    # Signing in with the old details is answered as for an email no one registered, and so is the placeholder's.
    assert login_answer(client, OWNER.email, PASSWORD) == unknown
    assert login_answer(client, MANAGER.email, STAFF_PASSWORD) == unknown
    assert login_answer(client, PACKER.email, STAFF_PASSWORD) == unknown
    assert login_answer(client, user_placeholder_email(business.manager_id), STAFF_PASSWORD) == unknown
    assert login_answer(client, supplier_placeholder_email(business.id), PASSWORD) == unknown
    # A password reset neither sends a code nor reveals anything.
    sent = len(outbox(app))
    assert client.post("/api/auth/password-reset/request", json={"email": OWNER.email}).status_code == 204
    assert len(outbox(app)) == sent


def test_the_emails_can_register_again(app, client, business):
    business.owner.post(URL, {"password": PASSWORD})

    ok(client.post("/api/auth/register", json=registration()), 201)
    verified = verify_email(client)
    again, _ = sign_in(client, OWNER.email, PASSWORD)
    staff_again = ok(client.post("/api/auth/register", json=registration(MANAGER.email, "Meera Stores")), 201)

    assert again.supplier["id"] != business.id
    assert again.get("/api/supplier/profile").json["email"] == OWNER.email
    assert verified["supplierCode"] != supplier_row(app, business.id).supplier_code
    assert staff_again["email"] == MANAGER.email


def test_closing_leaves_nothing_personal_anywhere(app, business):
    assert len(where_found(app, *EVERYONE)) > 0  # the search finds them while they're there

    business.owner.post(URL, {"password": PASSWORD})

    assert where_found(app, *EVERYONE) == []
    assert where_found(app, "98765", "acme@") == []  # not even a part
    assert binary_values(app) == []  # the logo


def test_the_supplier_keeps_only_what_its_records_name_it_by(app, business):
    kept = supplier_row(app, business.id)

    business.owner.post(URL, {"password": PASSWORD})

    supplier = supplier_row(app, business.id)
    assert (supplier.supplier_code, supplier.company_name, supplier.gst_number) == (
        kept.supplier_code, "Acme Traders", "27ABCDE1234F1Z5",
    )
    assert (supplier.address, supplier.city, supplier.state, supplier.country, supplier.postal_code) == (
        "42 Industrial Estate", "Pune", "Maharashtra", "India", "411001",
    )
    assert (supplier.contact_person, supplier.phone) == ("", "")
    assert supplier.email == f"deleted-{business.id}@deleted.invalid"
    assert (supplier.logo, supplier.logo_content_type) == (None, None)
    assert (supplier.privacy_policy_version, supplier.privacy_policy_accepted_at, supplier.marketing_opt_in) == (
        None, None, False,
    )
    assert supplier.is_active is False and supplier.deleted_at is not None


def test_every_user_is_anonymised_and_deactivated(app, business):
    business.owner.post(URL, {"password": PASSWORD})

    users = rows(app, SupplierUser, SupplierUser.supplier_id == business.id)
    assert len(users) == 3
    for user in users:
        assert (user.display_name, user.email) == (FORMER_USER, f"deleted-user-{user.id}@deleted.invalid")
        assert (user.is_active, user.last_sign_in_at, user.notifications_read_at, user.notifications_cleared_at) == (
            False, None, None, None)
        assert user.deleted_at is not None
        assert not user.check_password(PASSWORD) and not user.check_password(STAFF_PASSWORD)
    user_ids = [user.id for user in users]
    assert count(app, SupplierSession, SupplierSession.user_id.in_(user_ids)) == 0
    assert count(app, SupplierEmailCode, SupplierEmailCode.user_id.in_(user_ids)) == 0


def test_business_data_no_one_needs_is_erased(app, business):
    images = list((Path(app.config["UPLOAD_FOLDER"]) / "products").iterdir())
    assert len(images) == 4  # two photos and their thumbnails
    assert count(app, RetailerNote) == 2
    # What the Packer did (started, finished, started): the messages name them and the retailers.
    assert count(app, SupplierNotification, SupplierNotification.supplier_id == business.id) == 3

    business.owner.post(URL, {"password": PASSWORD})

    sid = business.id
    assert list((Path(app.config["UPLOAD_FOLDER"]) / "products").iterdir()) == []
    assert count(app, RetailerNote) == 0  # the Notes page's notes, deleted
    assert count(app, SupplierNotification) == 0
    for model in (PriceGroup, RetailerPriceGroup, RetailerSettings, Circle, CircleLocation, Category,
                  SupplierConnectionCode):
        assert count(app, model, model.supplier_id == sid) == 0, model.__name__
    assert count(app, ProductPrice) == 0
    # Products the records name stay, inactive, without what they don't need; those nothing names are gone, the combo
    # with what's in it.
    assert count(app, ProductContent) == 0
    products = {p.product_code: p for p in rows(app, Product, Product.supplier_id == sid)}
    assert set(products) == {"COLA", "SODA", "WATER", "SOAP"}
    for product in products.values():
        assert (product.product_name, product.unit_of_measure) == (product.product_code.title(), "Bottle")
        assert (product.description, product.barcode, product.image_filename, product.category_id) == (None,) * 4
        assert product.is_active is False
    for gone in ("juice", "duo"):
        assert count(app, Inventory, Inventory.product_id == business.products[gone]["id"]) == 0
    # The ledger keeps the offline retailer's name and address, what its invoice is billed to.
    account = rows(app, LedgerAccount, LedgerAccount.id == business.offline["id"])[0]
    assert (account.name, account.address) == (OFFLINE.name, OFFLINE.address)
    assert (account.contact_person, account.phone, account.notes, account.circle_id, account.location_id) == (None,) * 5
    assert {e.collected_by for e in rows(app, LedgerEntry, LedgerEntry.account_id == business.account["id"])} == {None}


def test_tax_and_accounting_records_are_kept(app, business):
    sid = business.id

    def ids(query) -> list[int]:
        return sorted(db.session.scalars(query))

    records = (Order, OrderItem, InventoryTransaction, LedgerAccount, LedgerEntry)
    with app.app_context():
        before = {model.__tablename__: ids(select(model.id)) for model in records}
        sent = ids(select(Invoice.id).where(Invoice.status != "Draft"))
        sent_lines = ids(select(InvoiceLine.id).join(Invoice).where(Invoice.status != "Draft"))
        stock = dict(db.session.execute(select(Inventory.product_id, Inventory.on_hand_quantity)).all())
    assert len(sent) == 3 and len(sent_lines) == 3 and before["ledger_entries"]

    business.owner.post(URL, {"password": PASSWORD})

    with app.app_context():
        assert {model.__tablename__: ids(select(model.id)) for model in records} == before
        assert ids(select(Invoice.id)) == sent  # the draft is gone, the rest stay
        assert ids(select(InvoiceLine.id)) == sent_lines
        on_hand = dict(db.session.execute(select(Inventory.product_id, Inventory.on_hand_quantity)).all())
        gone = {business.products[name]["id"] for name in ("juice", "duo")}  # nothing names them
        assert on_hand == {pid: qty for pid, qty in stock.items() if pid not in gone}
        assert db.session.scalar(select(func.sum(Inventory.reserved_quantity))) == 0
        invoice = db.session.get(Invoice, business.packed["id"])
        assert (invoice.supplier_id, invoice.packed_by.display_name, invoice.packed_at is not None) == (
            sid, FORMER_USER, True,
        )
        assert db.session.get(Invoice, business.packing["id"]).packing_by_user_id is None
        if db.engine.dialect.name == "sqlite":  # PostgreSQL enforces foreign keys as it goes
            for schema in ("supplier", "retailer"):
                assert db.session.execute(text(f"PRAGMA {schema}.foreign_key_check")).all() == []


def test_pending_orders_are_rejected_with_a_reason(app, business):
    business.owner.post(URL, {"password": PASSWORD})

    with app.app_context():
        orders = {o.order_number: o for o in db.session.scalars(select(Order).where(Order.supplier_id == business.id))}
        assert {number: o.status for number, o in orders.items()} == {
            # ORD-0001 was packed; ORD-0004's packing was released with its packer; the offline one wasn't packed.
            "ORD-0001": "Fulfilled", "ORD-0002": "Supplier Reject", "ORD-0003": "Supplier Reject",
            "ORD-0004": "Invoice Sent", business.offline_invoice["orderNumber"]: "Invoice Sent",
        }
        assert {o.rejection_reason for o in orders.values() if o.status == "Supplier Reject"} == {CLOSED_REJECTION}
        # Dated, as Reject dates them: the retailer is notified of each (the retailer service's notifications).
        assert all(o.rejected_at is not None for o in orders.values() if o.status == "Supplier Reject")
        assert all(o.rejected_at is None for o in orders.values() if o.status != "Supplier Reject")
        assert db.session.scalar(select(func.count()).select_from(Invoice).where(Invoice.status == "Draft")) == 0


def test_retailers_lose_the_catalogue_and_the_contact_details_but_not_the_seller(app, business, other_supplier):
    acme = supplier_row(app, business.id).supplier_code
    other = other_supplier.get("/api/supplier/profile").json["supplierCode"]
    seller = ("Acme Traders", acme, "27ABCDE1234F1Z5", "42 Industrial Estate", "Pune", "Maharashtra", "411001", "India")
    directory, catalogue, orders, invoices = through_retailer_views(
        app, DIRECTORY, CATALOGUE, seller_on("orders", business.id), seller_on("invoices", business.id),
    )
    assert sorted(directory) == sorted([
        (acme, "Acme Traders", OWNER.email, OWNER.phone, True),
        (other, "Other Supplies", "other@example.com", OWNER.phone, True),
    ])
    assert {(1, "COLA"), (1, "TEA"), (2, "SODA")} <= set(catalogue)
    assert orders == [(*seller, OWNER.email, OWNER.phone)] * 3  # ORD-0001, ORD-0003, ORD-0004
    assert invoices == [(*seller, OWNER.email, OWNER.phone)] * 2

    business.owner.post(URL, {"password": PASSWORD})

    directory, catalogue, orders, invoices = through_retailer_views(
        app, DIRECTORY, CATALOGUE, seller_on("orders", business.id), seller_on("invoices", business.id),
    )
    # Still named as the seller on the retailer's orders and invoices, but inactive and with no way to reach it.
    assert sorted(directory) == sorted([
        (acme, "Acme Traders", None, None, False),
        (other, "Other Supplies", "other@example.com", OWNER.phone, True),
    ])
    assert orders == [(*seller, None, None)] * 3
    assert invoices == [(*seller, None, None)] * 2
    # No catalogue, no connection: its products are gone from the view, its connections blocked, its codes deleted.
    assert set(catalogue) == {(1, "TEA")}
    connections = rows(app, SupplierConnection, SupplierConnection.supplier_id == business.id)
    assert {connection.status for connection in connections} == {"Blocked"}
    assert count(app, SupplierConnectionCode, SupplierConnectionCode.supplier_id == business.id) == 0


def test_closing_takes_the_same_statements_whatever_the_amount_of_data(app, client):
    """Bulk statements only: a business with more of everything costs exactly as many."""

    def close(email: str, size: int) -> int:
        ok(client.post("/api/auth/register", json=registration(email, f"Business {size}")), 201)
        verify_email(client, email)
        owner, _ = sign_in(client, email, PASSWORD)
        sid = owner.supplier["id"]
        for n in range(size):
            ok(owner.post("/api/users", {"displayName": f"Staff {n}", "email": f"staff{n}.{email}", "role": "Packer",
                                         "password": STAFF_PASSWORD}), 201)
            item = owner.product(f"P{n}", f"Product {n}", stock=50)
            ok(owner.post(f"/api/products/{item['id']}/image", data={"file": (io.BytesIO(png()), "p.png")},
                          content_type="multipart/form-data"))
            ok(owner.put(f"/api/pricegroups/{owner.price_group('Standard')['id']}/prices/{item['id']}", {"price": 5}))
            ok(owner.post("/api/circles", {"name": f"Circle {n}", "locations": [{"name": f"Place {n}"}]}), 201)
            retailer_id = 100 * size + n
            connect_retailer(app, sid, None, retailer_id=retailer_id, name=f"Retailer {n}")
            for number in (2 * n, 2 * n + 1):  # one invoiced, one pending
                place_order(app, sid, retailer_id, [(item["id"], 1, 5)], number=f"ORD-{size}-{number}")
            order_id = owner.get(f"/api/orders?search=ORD-{size}-{2 * n}").json["items"][0]["id"]
            line = owner.get(f"/api/orders/{order_id}").json["lines"][0]["id"]
            ok(owner.post("/api/invoices", {
                "orderId": order_id, "lines": [{"orderLineId": line, "invoicedQuantity": 1}],
            }), 201)
        for account in owner.get("/api/ledger/accounts/all").json:
            ok(owner.post("/api/notes", {"accountId": account["id"], "description": f"Note on {account['name']}"}), 201)
        return statements_of(app, owner, PASSWORD)

    small, large = close("small@example.com", 1), close("large@example.com", 4)
    assert small == large == 33  # signing in, two locks, image names and 29 bulk statements including cart holds


def test_another_businesss_notifications_are_kept(app, business, other_supplier):
    other_id = other_supplier.supplier["id"]
    with app.app_context():
        db.session.add(SupplierNotification(
            supplier_id=other_id, kind="low_stock", audience="stock.view", title="Low stock: Tea",
            message="TEA: 5 available, at or below its reorder level of 10.",
        ))
        db.session.commit()

    business.owner.post(URL, {"password": PASSWORD})

    assert count(app, SupplierNotification, SupplierNotification.supplier_id == business.id) == 0
    assert [n.title for n in rows(app, SupplierNotification)] == ["Low stock: Tea"]


# -- addresses that can't be real are reserved for deleted accounts ------------------------------------


def test_no_one_can_take_an_address_kept_for_deleted_accounts(client, business):
    registered = client.post("/api/auth/register", json=registration("deleted-99@deleted.invalid"))
    added = business.owner.post("/api/users", {"displayName": "Sneaky", "email": "deleted-user-99@deleted.invalid",
                                               "role": "Packer", "password": STAFF_PASSWORD})

    assert (registered.status_code, registered.json) == (400, {"message": "Enter a valid email address."})
    assert (added.status_code, added.json) == (400, {"message": "Enter a valid email address."})


# -- migration 0027 ------------------------------------------------------------------------------------


def _migration(revision: str):
    path = next((Path(__file__).resolve().parents[1] / "migrations" / "versions").glob(f"{revision}_*.py"))
    spec = importlib.util.spec_from_file_location(f"migration_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sql(statement: str) -> str:
    return " ".join(re.sub(r"--[^\n]*", "", statement).replace(";", " ").split())


def test_migration_0027_leaves_the_views_as_shared_views_defines_them():
    migration = _migration("0027")
    view = "CREATE OR REPLACE VIEW public.{} AS "

    directory = migration._DIRECTORY_NEW.replace("AS gst_number", "AS gst_number, s.trading_currency AS trading_currency")
    assert _sql(view.format("retailer_supplier_directory") + directory) == _sql(SUPPLIER_DIRECTORY)
    # Revision 0045 appends reorder_level to allow confirmed checkout to detect low-stock crossings.
    expected = migration._PRODUCTS_NEW.replace("AS is_active", "AS is_active, p.reorder_level AS reorder_level")
    assert _sql(view.format("retailer_products") + expected) == _sql(RETAILER_PRODUCTS)
    # and the downgrade puts back the definitions 0026 left, without the new column
    assert "deleted_at" not in migration._DIRECTORY + migration._PRODUCTS
    verified_only = _migration("0015")  # 0015's directory, which 0026 still had
    assert _sql(migration._DIRECTORY) == _sql(verified_only._SUPPLIER_DIRECTORY + verified_only._VERIFIED_ONLY)
