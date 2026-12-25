"""Create Invoice can send an offline invoice to one Packer (invoices/packing.py:open_to): while it waits to be packed,
only that Packer, the Owner and Managers see it, get it from Pack Next and can start packing it. Without a packer, or
once the Packer it went to is no longer an active Packer, any packer can."""

import pytest

from conftest import login, register
from supplier_service.extensions.database import db
from supplier_service.invoices.models import Invoice, InvoiceStatus
from supplier_service.orders.models import Order, OrderStatus
from supplier_service.retailers.models import InvoiceAcceptance
from test_invoice_packing import finish, start
from test_staff import STAFF_PASSWORD, add_user

NOT_A_PACKER = "Choose one of your active packers, or Any packer."


@pytest.fixture
def staff(api):
    """Two Packers and a Manager, as the owner added them: their users."""
    return {
        "ravi": add_user(api),  # Packer
        "sita": add_user(api, email="sita@acme.example", name="Sita Devi"),  # Packer
        "meena": add_user(api, email="meena@acme.example", role="Manager", name="Meena Shah"),
    }


@pytest.fixture
def ravi(client, staff):
    return login(client, "ravi@acme.example", STAFF_PASSWORD)


@pytest.fixture
def sita(client, staff):
    return login(client, "sita@acme.example", STAFF_PASSWORD)


@pytest.fixture
def meena(client, staff):
    return login(client, "meena@acme.example", STAFF_PASSWORD)


@pytest.fixture
def make_invoice(api):
    """Creates an offline invoice from the Ledger, sent to packer_id when given: the response."""
    product = api.product("SOAP", "Soap", stock=50)
    account = api.post("/api/ledger/accounts", {"name": "Aman Sanitary & H/W"}).json

    def _make(packer_id=None, **body):
        payload = {"lines": [{"productId": product["id"], "quantity": 1, "unitPrice": 25}], **body}
        if packer_id is not None:
            payload["packerId"] = packer_id
        return api.post(f"/api/ledger/accounts/{account['id']}/invoices", payload)

    return _make


def to_pack(who) -> list[int]:
    response = who.get("/api/invoices/to-pack")
    assert response.status_code == 200, response.json
    return [row["id"] for row in response.json["items"]]


# ---- choosing the packer ------------------------------------------------------------------------


def test_the_packers_to_choose_from_are_the_active_packers_by_name(api, staff):
    add_user(api, email="zoya@acme.example", name="Arjun Das")  # Packer, sorts first
    add_user(api, email="neha@acme.example", role="Accountant", name="Neha Jain")
    api.put(f"/api/users/{staff['sita']['id']}", {"displayName": "Sita Devi", "isActive": False})

    packers = api.get("/api/ledger/invoice-packers").json

    assert [p["displayName"] for p in packers] == ["Arjun Das", "Ravi Kumar"]
    assert packers[1]["id"] == staff["ravi"]["id"]


def test_only_those_who_create_invoices_list_the_packers(ravi):
    assert ravi.get("/api/ledger/invoice-packers").status_code == 403


def test_the_invoice_says_whom_it_was_sent_to(api, staff, make_invoice):
    sent = make_invoice(staff["ravi"]["id"])
    anyone = make_invoice()

    assert sent.status_code == 201, sent.json
    assert (sent.json["sentToPacker"], sent.json["sentToMe"]) == ("Ravi Kumar", False)
    assert anyone.json["sentToPacker"] is None
    rows = {row["id"]: row for row in api.get("/api/invoices").json["items"]}
    assert (rows[sent.json["id"]]["sentToPacker"], rows[anyone.json["id"]]["sentToPacker"]) == ("Ravi Kumar", None)
    assert api.get(f"/api/invoices/{sent.json['id']}").json["sentToPacker"] == "Ravi Kumar"


@pytest.mark.parametrize("who", ["meena", "neha", "sita_inactive", "nobody", "owner"])
def test_an_invoice_is_sent_only_to_an_active_packer_of_the_business(api, client, staff, make_invoice, who):
    if who == "sita_inactive":
        api.put(f"/api/users/{staff['sita']['id']}", {"displayName": "Sita Devi", "isActive": False})
    neha = add_user(api, email="neha@acme.example", role="Accountant", name="Neha Jain")
    packer_id = {
        "meena": staff["meena"]["id"], "neha": neha["id"], "sita_inactive": staff["sita"]["id"], "nobody": 99_999,
        "owner": api.get("/api/users").json[0]["id"],
    }[who]

    response = make_invoice(packer_id)

    assert (response.status_code, response.json["message"]) == (400, NOT_A_PACKER)
    assert api.get("/api/invoices").json["totalCount"] == 0  # nothing was invoiced


def test_a_packer_of_another_business_cant_be_chosen(app, client, make_invoice):
    register(client, email="other@example.com", company="Other Foods")
    other = login(client, "other@example.com")
    stranger = add_user(other, email="kiran@other.example", name="Kiran")

    response = make_invoice(stranger["id"])

    assert (response.status_code, response.json["message"]) == (400, NOT_A_PACKER)


# ---- who sees it --------------------------------------------------------------------------------


def test_only_the_packer_it_was_sent_to_sees_it_waiting(ravi, sita, staff, make_invoice):
    sent = make_invoice(staff["ravi"]["id"]).json["id"]
    anyone = make_invoice().json["id"]

    assert to_pack(ravi) == [sent, anyone]
    assert to_pack(sita) == [anyone]
    assert sita.get(f"/api/invoices/{sent}").status_code == 404
    mine = next(row for row in ravi.get("/api/invoices/to-pack").json["items"] if row["id"] == sent)
    assert (mine["sentToMe"], mine["sentToPacker"]) == (True, "Ravi Kumar")


def test_another_packer_cant_start_it_or_get_it_from_pack_next(ravi, sita, staff, make_invoice):
    sent = make_invoice(staff["ravi"]["id"]).json["id"]

    assert start(sita, sent).status_code == 404
    nothing = sita.post("/api/invoices/to-pack/next")
    assert (nothing.status_code, nothing.json["code"]) == (404, "nothing_to_pack")

    assert ravi.post("/api/invoices/to-pack/next").json["id"] == sent
    assert finish(ravi, sent).json["packedBy"] == "Ravi Kumar"
    assert ravi.get("/api/invoices").json["items"][0]["id"] == sent  # their packed invoices


def test_the_owner_and_managers_still_see_and_pack_it(api, meena, staff, make_invoice):
    sent = make_invoice(staff["ravi"]["id"]).json["id"]

    assert sent in to_pack(api) and sent in to_pack(meena)
    assert meena.get(f"/api/invoices/{sent}").json["sentToPacker"] == "Ravi Kumar"
    assert start(meena, sent).json["packingStatus"] == "InProgress"


def test_a_packer_isnt_told_which_other_packer_it_went_to(api, sita, staff, make_invoice):
    sent = make_invoice(staff["ravi"]["id"]).json["id"]
    api.put(f"/api/users/{staff['ravi']['id']}", {"displayName": "Ravi Kumar", "isActive": False})

    row = next(row for row in sita.get("/api/invoices/to-pack").json["items"] if row["id"] == sent)

    assert (row["sentToPacker"], row["sentToMe"]) == (None, False)


@pytest.mark.parametrize("change", [{"isActive": False}, {"role": "Accountant"}])
def test_it_opens_to_every_packer_once_its_packer_is_no_longer_an_active_packer(api, sita, staff, make_invoice, change):
    sent = make_invoice(staff["ravi"]["id"]).json["id"]

    api.put(f"/api/users/{staff['ravi']['id']}", {"displayName": "Ravi Kumar", **change})

    assert to_pack(sita) == [sent]
    assert start(sita, sent).status_code == 200


# ---- the order's status follows its packing --------------------------------------------------------


def order_status(api, invoice: dict) -> str:
    return api.get(f"/api/orders/{invoice['orderId']}").json["status"]


def test_an_offline_order_is_invoiced_then_packing_in_progress_then_fulfilled(api, ravi, make_invoice):
    invoice = make_invoice().json
    assert (order_status(api, invoice), invoice["status"]) == ("Invoiced", "Invoiced")

    assert start(ravi, invoice["id"]).status_code == 200
    assert order_status(api, invoice) == "PackingInProgress"
    listed = next(o for o in api.get("/api/orders?status=PackingInProgress").json["items"] if o["id"] == invoice["orderId"])
    assert listed["orderNumber"] == invoice["orderNumber"]

    assert finish(ravi, invoice["id"]).status_code == 200
    assert order_status(api, invoice) == "Fulfilled"
    assert api.get(f"/api/invoices/{invoice['id']}").json["status"] == "Accepted"  # packed: no one else accepts it


@pytest.mark.parametrize("who", ["packer", "manager"])
def test_stopping_or_releasing_puts_it_back_to_invoiced(api, ravi, meena, make_invoice, who):
    invoice = make_invoice().json
    start(ravi, invoice["id"])

    stopper = ravi if who == "packer" else meena
    assert stopper.post(f"/api/invoices/{invoice['id']}/packing/stop").status_code == 200

    assert order_status(api, invoice) == "Invoiced"


def test_pack_next_and_take_over_mark_it_packing_too(api, ravi, meena, make_invoice):
    invoice = make_invoice().json

    assert ravi.post("/api/invoices/to-pack/next").json["id"] == invoice["id"]
    assert order_status(api, invoice) == "PackingInProgress"
    assert meena.post(f"/api/invoices/{invoice['id']}/packing/take-over").status_code == 200
    assert order_status(api, invoice) == "PackingInProgress"
    assert finish(meena, invoice["id"]).status_code == 200
    assert order_status(api, invoice) == "Fulfilled"


def test_cancelling_an_invoice_being_packed_cancels_its_order(api, ravi, make_invoice):
    invoice = make_invoice().json
    start(ravi, invoice["id"])

    assert api.post(f"/api/invoices/{invoice['id']}/cancel", {"reason": "Wrong retailer"}).status_code == 200

    assert order_status(api, invoice) == "Cancelled"


def test_a_portal_order_follows_packing_too(app, api, ravi):
    from conftest import connect_retailer
    from test_ledger import send_invoice
    connect_retailer(app, api.supplier["id"], None)
    sent = send_invoice(app, api)

    assert start(ravi, sent["id"]).status_code == 200
    assert order_status(api, sent) == "PackingInProgress"
    assert ravi.post(f"/api/invoices/{sent['id']}/packing/stop").status_code == 200
    assert order_status(api, sent) == "Invoiced"
    start(ravi, sent["id"])
    finish(ravi, sent["id"])

    assert order_status(api, sent) == "Fulfilled"
    assert api.get(f"/api/invoices/{sent['id']}").json["status"] == "Invoiced"  # only the retailer accepts it


# ---- Send to Packer: after the invoice was created ---------------------------------------------

ONLY_PACKABLE = "Only an Invoiced invoice, or an Accepted one whose order isn't fulfilled yet, can be sent to a packer."


def send(who, invoice_id, packer_id):
    return who.post(f"/api/invoices/{invoice_id}/send-to-packer", {"packerId": packer_id})


def test_an_issued_invoice_is_sent_to_a_packer_after_it_was_created(api, ravi, sita, staff, make_invoice):
    invoice = make_invoice().json  # any packer
    assert to_pack(sita) == [invoice["id"]]

    sent = send(api, invoice["id"], staff["ravi"]["id"])

    assert sent.status_code == 200, sent.json
    assert (sent.json["sentToPacker"], sent.json["status"], sent.json["packingStatus"]) == ("Ravi Kumar", "Invoiced", "Waiting")
    assert (to_pack(ravi), to_pack(sita)) == ([invoice["id"]], [])
    assert api.get(f"/api/invoices/{invoice['id']}").json["sentToPacker"] == "Ravi Kumar"


def test_it_goes_to_another_packer_or_back_to_any_packer(api, ravi, sita, staff, make_invoice):
    invoice = make_invoice(staff["ravi"]["id"]).json

    assert send(api, invoice["id"], staff["sita"]["id"]).json["sentToPacker"] == "Sita Devi"
    assert (to_pack(ravi), to_pack(sita)) == ([], [invoice["id"]])
    assert send(api, invoice["id"], None).json["sentToPacker"] is None
    assert to_pack(ravi) == to_pack(sita) == [invoice["id"]]
    assert api.post(f"/api/invoices/{invoice['id']}/send-to-packer", {}).json["sentToPacker"] is None  # left out: any


@pytest.mark.parametrize("role", ["Manager", "Accountant"])
def test_whoever_creates_invoices_sends_them_to_a_packer(api, client, staff, make_invoice, role):
    add_user(api, email="neha@acme.example", role=role, name="Neha Jain")
    sender = login(client, "neha@acme.example", STAFF_PASSWORD)
    invoice = make_invoice().json

    assert send(sender, invoice["id"], staff["ravi"]["id"]).json["sentToPacker"] == "Ravi Kumar"


def test_a_packer_cant_send_one_on(ravi, staff, make_invoice):
    invoice = make_invoice(staff["ravi"]["id"]).json

    assert send(ravi, invoice["id"], staff["sita"]["id"]).status_code == 403


@pytest.mark.parametrize("who", ["meena", "nobody"])
def test_it_goes_only_to_an_active_packer_of_the_business(api, staff, make_invoice, who):
    invoice = make_invoice(staff["ravi"]["id"]).json

    response = send(api, invoice["id"], {"meena": staff["meena"]["id"], "nobody": 99_999}[who])

    assert (response.status_code, response.json["message"]) == (400, NOT_A_PACKER)
    assert api.get(f"/api/invoices/{invoice['id']}").json["sentToPacker"] == "Ravi Kumar"


def test_a_sent_invoice_is_sent_to_a_packer_too(app, api, ravi, sita, staff):
    """A connected retailer's invoice: it goes to one Packer as an offline one does; its order isn't changed."""
    from conftest import connect_retailer
    from test_ledger import send_invoice
    connect_retailer(app, api.supplier["id"], None)
    online = send_invoice(app, api)
    assert to_pack(sita) == [online["id"]]

    sent = send(api, online["id"], staff["ravi"]["id"])

    assert sent.status_code == 200, sent.json
    assert (sent.json["sentToPacker"], sent.json["status"], sent.json["packingStatus"]) == ("Ravi Kumar", "Invoiced", "Waiting")
    assert (to_pack(ravi), to_pack(sita)) == ([online["id"]], [])
    assert start(sita, online["id"]).status_code == 404  # not hers to pack
    assert send(api, online["id"], None).json["sentToPacker"] is None
    assert to_pack(sita) == [online["id"]]
    assert order_status(api, online) == "Invoiced"


def test_only_an_invoice_no_one_is_packing_that_can_be_packed_is_sent(app, api, ravi, sita, meena, staff, make_invoice):
    from conftest import connect_retailer
    from test_ledger import send_invoice
    being_packed, packed, cancelled = (make_invoice().json for _ in range(3))
    start(ravi, being_packed["id"])
    start(sita, packed["id"])
    finish(sita, packed["id"])
    api.post(f"/api/invoices/{cancelled['id']}/cancel", {"reason": "Wrong retailer"})
    connect_retailer(app, api.supplier["id"], None)
    # Sent to a connected retailer, who accepts it: it is still to be packed. One accepted when acceptance fulfilled
    # the order isn't.
    accepted, fulfilled = send_invoice(app, api), send_invoice(app, api, number="ORD-0002")
    with app.app_context():
        for invoice in (accepted, fulfilled):
            db.session.add(InvoiceAcceptance(invoice_id=invoice["id"], retailer_id=1))
            db.session.get(Invoice, invoice["id"]).status = InvoiceStatus.ACCEPTED
        db.session.get(Order, fulfilled["orderId"]).status = OrderStatus.FULFILLED
        db.session.commit()
    # The test client's requests run in the fixture's app context, so they share its session; drop what it loaded
    # before the commit above (the order, still Invoice Sent), as a real request's fresh session would. Whether that
    # stale order was still in its identity map depended on when garbage collection ran.
    db.session.expire_all()

    refused ={name: send(api, invoice["id"], staff["sita"]["id"]) for name, invoice in
               {"being packed": being_packed, "packed": packed, "cancelled": cancelled, "fulfilled": fulfilled}.items()}

    assert {name: (r.status_code, r.json["message"]) for name, r in refused.items()} == {
        "being packed": (409, f"Packing is already in progress for invoice {being_packed['invoiceNumber']}."),
        "packed": (409, f"Invoice {packed['invoiceNumber']} has already been packed."),
        "cancelled": (400, ONLY_PACKABLE),
        "fulfilled": (400, ONLY_PACKABLE),
    }
    assert send(api, accepted["id"], staff["sita"]["id"]).json["sentToPacker"] == "Sita Devi"
    assert send(api, 99_999, None).status_code == 404
    # Released, it can go to someone else.
    assert meena.post(f"/api/invoices/{being_packed['id']}/packing/stop").status_code == 200
    assert send(api, being_packed["id"], staff["sita"]["id"]).json["sentToPacker"] == "Sita Devi"


def test_a_lapsed_reservation_is_dropped_when_it_is_sent(app, api, ravi, staff, make_invoice):
    from test_invoice_packing import age_reservation
    invoice = make_invoice().json
    start(ravi, invoice["id"])
    age_reservation(app, invoice["id"])
    assert order_status(api, invoice) == "PackingInProgress"

    sent = send(api, invoice["id"], staff["sita"]["id"])

    assert (sent.status_code, sent.json["packingBy"], sent.json["packingStatus"]) == (200, None, "Waiting")
    assert order_status(api, invoice) == "Invoiced"
    assert finish(ravi, invoice["id"]).status_code == 409  # no longer theirs to finish
