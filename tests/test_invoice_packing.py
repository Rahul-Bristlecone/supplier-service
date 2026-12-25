"""Packing (invoices/packing.py): packers work through the invoices no one has packed, oldest first. Start
Packing reserves one (for 2 hours), only its packer can finish or stop it, the Owner and Managers can release or take
it over, and each person packs one at a time. A Packer sees the invoice's prices and totals (to print it), but not who
else is packing."""

from datetime import timedelta

import pytest

from conftest import connect_retailer, login, place_order
from supplier_service.common.base_model import naive_utcnow
from supplier_service.extensions.database import db
from supplier_service.invoices.models import Invoice, InvoiceStatus
from supplier_service.invoices.packing import HOLD
from supplier_service.orders.models import OrderStatus
from supplier_service.retailers.models import InvoiceAcceptance
from test_staff import STAFF_PASSWORD, add_user


NOT_PACKABLE = "Only an Invoiced invoice, or an Accepted one whose order isn't fulfilled yet, can be packed."


@pytest.fixture
def invoices(app, api):
    """Three Sent invoices for retailer 9, oldest (for ORD-1) first: their ids."""
    product = api.product("COLA", "Cola", stock=50)
    connect_retailer(app, api.supplier["id"], None, retailer_id=9, name="Metro Supermarket")
    ids = []
    for n in range(1, 4):
        order_id = place_order(app, api.supplier["id"], 9, [(product["id"], 2, 10)], number=f"ORD-{n}")
        line = api.get(f"/api/orders/{order_id}").json["lines"][0]["id"]
        invoice = api.post("/api/invoices", {"orderId": order_id, "lines": [{"orderLineId": line, "invoicedQuantity": 2}]})
        assert invoice.status_code == 201, invoice.json
        ids.append(invoice.json["id"])
    return ids


@pytest.fixture
def packer(api, client):
    add_user(api)  # Ravi Kumar, Packer
    return login(client, "ravi@acme.example", STAFF_PASSWORD)


@pytest.fixture
def other_packer(api, client):
    add_user(api, email="sita@acme.example", name="Sita Devi")
    return login(client, "sita@acme.example", STAFF_PASSWORD)


def numbers(response) -> list[str]:
    assert response.status_code == 200, response.json
    return [row["orderNumber"] for row in response.json["items"]]


def start(who, invoice_id):
    return who.post(f"/api/invoices/{invoice_id}/packing/start")


def finish(who, invoice_id):
    return who.post(f"/api/invoices/{invoice_id}/packing/finish")


def age_reservation(app, invoice_id, by=HOLD + timedelta(minutes=1)):
    with app.app_context():
        invoice = db.session.get(Invoice, invoice_id)
        invoice.packing_started_at = naive_utcnow() - by
        db.session.commit()
    # The test's requests share the fixture's session, which may still hold the invoice as it was (whether it does
    # depends on garbage collection): make their next query read the aged reservation, as a new request's would.
    db.session.expire_all()


# ---- what a Packer sees -------------------------------------------------------------------------


def test_a_packer_sees_whats_waiting_oldest_first_with_its_amounts(api, packer, invoices):
    rows = packer.get("/api/invoices/to-pack").json["items"]

    assert [row["orderNumber"] for row in rows] == ["ORD-1", "ORD-2", "ORD-3"]
    assert (rows[0]["packingStatus"], rows[0]["packingByMe"], rows[0]["packingBy"]) == ("Waiting", False, None)
    assert rows[0]["amount"] == 23.6  # 2 x 10.00 + 18% GST
    detail = packer.get(f"/api/invoices/{invoices[0]}").json
    line = detail["lines"][0]
    assert (line["productCode"], line["invoicedQuantity"], line["unitPrice"], line["lineTotal"]) == ("COLA", 2, 10.0, 20.0)
    assert (detail["subtotal"], detail["cartage"], detail["taxRate"], detail["taxAmount"]) == (20.0, 0.0, 0.18, 3.6)


def test_a_packer_is_sent_the_invoice_as_the_owner_is(api, packer, invoices):
    # Everything the PDF needs, the same as the owner gets; only who else is packing (no one, here) could differ.
    assert packer.get(f"/api/invoices/{invoices[0]}").json == api.get(f"/api/invoices/{invoices[0]}").json


# ---- starting and finishing ---------------------------------------------------------------------


def test_starting_reserves_it_and_finishing_records_both_times(packer, invoices):
    started = start(packer, invoices[1])
    finished = finish(packer, invoices[1])

    assert started.status_code == 200, started.json
    assert (started.json["packingStatus"], started.json["packingByMe"], started.json["packingBy"]) == ("InProgress", True, "Ravi Kumar")
    assert finished.status_code == 200, finished.json
    assert (finished.json["packingStatus"], finished.json["packedBy"], finished.json["packingByMe"]) == ("Packed", "Ravi Kumar", False)
    assert finished.json["packingStartedAt"] <= finished.json["packedAt"]
    assert finished.json["status"] == "Invoiced"  # packing doesn't accept a retailer's invoice: only they do
    assert numbers(packer.get("/api/invoices/to-pack")) == ["ORD-1", "ORD-3"]
    assert numbers(packer.get("/api/invoices")) == ["ORD-2"]


def test_finishing_needs_starting_first(packer, invoices):
    r = finish(packer, invoices[0])

    assert (r.status_code, r.json["code"]) == (409, "not_started")
    assert r.json["message"].startswith("Start packing invoice ")


def test_two_packers_cant_pack_the_same_invoice(packer, other_packer, invoices):
    start(packer, invoices[0])

    again = start(other_packer, invoices[0])
    finishing = finish(other_packer, invoices[0])

    assert (again.status_code, again.json["code"]) == (409, "packing_in_progress")
    assert again.json["message"].startswith("Packing is already in progress for invoice ")
    assert "Ravi" not in again.json["message"]
    assert (finishing.status_code, finishing.json["code"]) == (409, "packing_in_progress")


def test_other_packers_see_that_its_in_progress_but_not_who(packer, other_packer, invoices):
    start(packer, invoices[0])

    row = other_packer.get("/api/invoices/to-pack").json["items"][0]
    detail = other_packer.get(f"/api/invoices/{invoices[0]}").json

    assert (row["packingStatus"], row["packingByMe"], row["packingBy"], row["packingStartedAt"]) == ("InProgress", False, None, None)
    assert (detail["packingStatus"], detail["packingBy"]) == ("InProgress", None)


def test_the_owner_sees_who_is_packing(api, packer, invoices):
    start(packer, invoices[0])

    detail = api.get(f"/api/invoices/{invoices[0]}").json

    assert (detail["packingStatus"], detail["packingBy"], detail["packingByMe"]) == ("InProgress", "Ravi Kumar", False)
    assert detail["packingStartedAt"].endswith("Z")


def test_one_invoice_at_a_time(packer, invoices):
    start(packer, invoices[0])

    r = start(packer, invoices[1])

    assert (r.status_code, r.json["code"]) == (409, "already_packing")
    assert r.json["message"].endswith("Finish or stop packing it first.")
    assert start(packer, invoices[0]).status_code == 200  # their own again: nothing changes


def test_stopping_releases_it(packer, other_packer, invoices):
    start(packer, invoices[0])

    stopped = packer.post(f"/api/invoices/{invoices[0]}/packing/stop")

    assert (stopped.status_code, stopped.json["packingStatus"], stopped.json["packingBy"]) == (200, "Waiting", None)
    assert start(other_packer, invoices[0]).status_code == 200


def test_a_packer_cant_stop_someone_elses(packer, other_packer, invoices):
    start(packer, invoices[0])

    assert other_packer.post(f"/api/invoices/{invoices[0]}/packing/stop").status_code == 403


def test_the_owner_releases_or_takes_over(api, packer, other_packer, invoices):
    start(packer, invoices[0])
    start(other_packer, invoices[1])

    released = api.post(f"/api/invoices/{invoices[0]}/packing/stop")
    taken = api.post(f"/api/invoices/{invoices[1]}/packing/take-over")

    assert (released.status_code, released.json["packingStatus"]) == (200, "Waiting")
    assert (taken.status_code, taken.json["packingBy"], taken.json["packingByMe"]) == (200, "Asha Verma", True)
    assert finish(other_packer, invoices[1]).json["code"] == "packing_in_progress"
    assert finish(api, invoices[1]).json["packedBy"] == "Asha Verma"


def test_a_packer_cant_take_over(packer, other_packer, invoices):
    start(packer, invoices[0])

    assert other_packer.post(f"/api/invoices/{invoices[0]}/packing/take-over").status_code == 403


def test_a_reservation_lapses_after_two_hours(app, packer, other_packer, invoices):
    start(packer, invoices[0])
    age_reservation(app, invoices[0])

    row = other_packer.get("/api/invoices/to-pack").json["items"][0]
    assert row["packingStatus"] == "Waiting"
    assert start(other_packer, invoices[0]).status_code == 200
    assert finish(packer, invoices[0]).json["code"] == "packing_in_progress"


def test_a_lapsed_reservation_can_still_be_finished_if_no_one_took_it(app, packer, invoices):
    start(packer, invoices[0])
    age_reservation(app, invoices[0])

    assert start(packer, invoices[1]).status_code == 200  # the lapsed one no longer counts as in progress
    assert finish(packer, invoices[0]).json["packedBy"] == "Ravi Kumar"


def test_an_invoice_is_packed_once(api, packer, invoices):
    start(packer, invoices[0])
    finish(packer, invoices[0])

    again = start(api, invoices[0])

    assert (again.status_code, again.json["code"]) == (409, "already_packed")


def accept(app, invoice_id, order_status=None):
    """What the retailer side writes when the retailer accepts the invoice; order_status: the order's, if set."""
    with app.app_context():
        db.session.add(InvoiceAcceptance(invoice_id=invoice_id, retailer_id=9))
        invoice = db.session.get(Invoice, invoice_id)
        invoice.status = InvoiceStatus.ACCEPTED
        if order_status is not None:
            invoice.order.status = order_status
        db.session.commit()


def test_an_accepted_invoice_is_still_packed(app, api, packer, invoices):
    """Packing, not the retailer's acceptance, fulfils the order."""
    accept(app, invoices[0])

    assert numbers(packer.get("/api/invoices/to-pack")) == ["ORD-1", "ORD-2", "ORD-3"]
    started = start(packer, invoices[0])
    assert (started.json["status"], started.json["packingStatus"]) == ("Accepted", "InProgress")
    assert finish(packer, invoices[0]).json["packingStatus"] == "Packed"
    assert api.get(f"/api/orders/{started.json['orderId']}").json["status"] == "Fulfilled"


def test_an_invoice_accepted_when_that_fulfilled_its_order_isnt_packed(app, packer, invoices):
    """Before packing fulfilled orders, accepting an invoice did: such an invoice isn't waiting to be packed."""
    accept(app, invoices[0], OrderStatus.FULFILLED)

    r = start(packer, invoices[0])

    assert (r.status_code, r.json["message"]) == (400, NOT_PACKABLE)
    assert numbers(packer.get("/api/invoices/to-pack")) == ["ORD-2", "ORD-3"]
    assert packer.get(f"/api/invoices/{invoices[0]}").status_code == 404


@pytest.fixture
def offline_invoice(api):
    """An offline retailer's invoice, made in the Ledger (status Issued): its id."""
    product = api.product("SOAP", "Soap", stock=20)
    account = api.post("/api/ledger/accounts", {"name": "Aman Sanitary & H/W", "contactPerson": "Aman", "phone": "+91 98220 11111"})
    assert account.status_code == 201, account.json
    made = api.post(f"/api/ledger/accounts/{account.json['id']}/invoices",
                    {"lines": [{"productId": product["id"], "quantity": 3, "unitPrice": 25}]})
    assert made.status_code == 201, made.json
    return made.json["id"]


def test_an_offline_retailers_invoice_is_packed_too(packer, offline_invoice):
    row = next(row for row in packer.get("/api/invoices/to-pack").json["items"] if row["id"] == offline_invoice)
    detail = packer.get(f"/api/invoices/{offline_invoice}").json

    assert (row["status"], row["isOffline"], row["packingStatus"], row["retailerName"]) == ("Invoiced", True, "Waiting", "Aman Sanitary & H/W")
    assert (detail["amount"], detail["lines"][0]["unitPrice"]) == (88.5, 25.0)  # 3 x 25.00 + 18% GST
    assert start(packer, offline_invoice).json["packingStatus"] == "InProgress"
    finished = finish(packer, offline_invoice).json
    assert (finished["packedBy"], finished["status"]) == ("Ravi Kumar", "Accepted")  # packed: there's no one else to accept it


def test_a_cancelled_offline_invoice_isnt_packed(api, packer, offline_invoice):
    assert api.post(f"/api/invoices/{offline_invoice}/cancel", {"reason": "Wrong retailer"}).status_code == 200

    r = start(packer, offline_invoice)

    assert offline_invoice not in [row["id"] for row in packer.get("/api/invoices/to-pack").json["items"]]
    assert (r.status_code, r.json["message"]) == (400, NOT_PACKABLE)


# ---- Pack Next ----------------------------------------------------------------------------------


def test_pack_next_reserves_the_oldest_no_one_is_packing(packer, other_packer, invoices):
    start(other_packer, invoices[0])

    r = packer.post("/api/invoices/to-pack/next")

    assert r.status_code == 200, r.json
    assert (r.json["orderNumber"], r.json["packingByMe"], r.json["packingStatus"]) == ("ORD-2", True, "InProgress")


def test_pack_next_while_packing_is_refused(packer, invoices):
    packer.post("/api/invoices/to-pack/next")

    r = packer.post("/api/invoices/to-pack/next")

    assert (r.status_code, r.json["code"]) == (409, "already_packing")


def test_pack_next_with_nothing_left(api, client, invoices):
    for n, invoice_id in enumerate(invoices):
        add_user(api, email=f"p{n}@acme.example", name=f"Packer {n}")
        start(login(client, f"p{n}@acme.example", STAFF_PASSWORD), invoice_id)
    add_user(api, email="late@acme.example", name="Late Packer")

    r = login(client, "late@acme.example", STAFF_PASSWORD).post("/api/invoices/to-pack/next")

    assert (r.status_code, r.json["code"], r.json["message"]) == (404, "nothing_to_pack", "No invoices are waiting to be packed.")


# ---- lists and roles ----------------------------------------------------------------------------


def test_a_packers_invoices_are_the_ones_they_packed(api, packer, other_packer, invoices):
    for who, invoice_id in ((packer, invoices[0]), (other_packer, invoices[2])):
        start(who, invoice_id)
        finish(who, invoice_id)

    assert numbers(packer.get("/api/invoices")) == ["ORD-1"]
    assert numbers(other_packer.get("/api/invoices")) == ["ORD-3"]
    owner_rows = {row["orderNumber"]: row["packedBy"] for row in api.get("/api/invoices").json["items"]}
    assert owner_rows == {"ORD-1": "Ravi Kumar", "ORD-2": None, "ORD-3": "Sita Devi"}
    assert packer.get(f"/api/invoices/{invoices[2]}").status_code == 404  # someone else's packed invoice


def test_a_packer_doesnt_see_orders_stock_or_the_dashboard(packer, invoices):
    assert packer.get("/api/dashboard").status_code == 403
    assert packer.get("/api/orders").status_code == 403
    assert packer.get("/api/orders/queue").status_code == 403
    assert packer.get("/api/inventory").status_code == 403
    assert packer.get("/api/products").status_code == 200  # the catalogue stays


@pytest.mark.parametrize("role", ["Receptionist", "Accountant"])
def test_roles_that_dont_pack_still_see_every_invoice(api, client, invoices, role):
    add_user(api, email="staff@acme.example", role=role)
    staff = login(client, "staff@acme.example", STAFF_PASSWORD)

    assert staff.get("/api/invoices").json["totalCount"] == 3
    assert "amount" in staff.get("/api/invoices").json["items"][0]
    assert start(staff, invoices[0]).status_code == 403
    assert staff.get("/api/invoices/to-pack").status_code == 403


def test_searching_whats_waiting(packer, invoices):
    assert numbers(packer.get("/api/invoices/to-pack?search=ORD-2")) == ["ORD-2"]
