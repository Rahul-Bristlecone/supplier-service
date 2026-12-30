"""notifications/: GET api/notifications, POST api/notifications/read and POST api/notifications/clear (who sees which
rows, the read and cleared markers), and where this service writes them: a Packer's packing (invoices/packing.py), low
stock (inventory/service.py) and a Salesman's payment (ledger/routes.py). The retailer service writes the order_placed
and invoice_accepted rows; these tests add them directly."""

import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import event, select

from supplier_service.auth.roles import Permission, Role
from supplier_service.common.base_model import naive_utcnow
from supplier_service.extensions.database import db
from supplier_service.invoices.models import Invoice
from supplier_service.invoices.schemas import InvoiceLineInput
from supplier_service.invoices.service import send_invoice
from supplier_service.ledger.models import LedgerEntry
from supplier_service.ledger.service import business_today
from supplier_service.notifications.models import NotificationKind as Kind, SupplierNotification
from supplier_service.notifications.service import MAX_ITEMS, audiences
from supplier_service.orders.models import Order, OrderStatus
from supplier_service.retailers.models import RetailerSettings

from .conftest import signed_in_user
from .factories import (
    inventory_of, make_category, make_circle, make_order, make_product, make_retailer, make_user, offline_account,
    reloaded,
)

URL = "/api/notifications"
READ = "/api/notifications/read"
CLEAR = "/api/notifications/clear"
# A row of each audience, as the kinds written for it.
ONE_OF_EACH = {
    Kind.ORDER_PLACED: Permission.ORDERS_VIEW,
    Kind.INVOICE_ACCEPTED: Permission.INVOICES_VIEW,
    Kind.PACKING_STARTED: Permission.PACKING_MANAGE,
    Kind.LOW_STOCK: Permission.STOCK_VIEW,
    Kind.PAYMENT_RECORDED: Permission.SALESMAN_PAYMENTS,
}


def notification(supplier, kind=Kind.ORDER_PLACED, audience=Permission.ORDERS_VIEW, *, at=None, actor=None,
                 title="New order ORD-0001", message="Green Valley Mart ordered 1 product, ₹125.00.",
                 **about) -> SupplierNotification:
    row = SupplierNotification(
        supplier_id=supplier.id, kind=kind, audience=audience, title=title, message=message,
        actor_user_id=actor.id if actor is not None else None, created_at=at or naive_utcnow(), **about,
    )
    db.session.add(row)
    db.session.commit()
    return row


def added_on(user, when: datetime):
    """The user as if added at `when`: before they read any, rows after it are unread."""
    user.created_at = when
    db.session.commit()
    return user


def feed(call, who=None) -> dict:
    response = call("GET", URL, as_=who)
    assert response.status_code == 200, response.json
    return response.json


def read(call, up_to, who=None):
    return call("POST", READ, {"upTo": up_to}, as_=who)


def clear(call, up_to, who=None):
    return call("POST", CLEAR, {"upTo": up_to}, as_=who)


def stamp(at: datetime) -> str:
    """A naive UTC time as createdAt gives it."""
    return at.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")


def written(supplier, *kinds) -> list[SupplierNotification]:
    """The supplier's rows (of these kinds), oldest first, as the database has them."""
    db.session.expire_all()
    stmt = select(SupplierNotification).where(SupplierNotification.supplier_id == supplier.id)
    if kinds:
        stmt = stmt.where(SupplierNotification.kind.in_(kinds))
    return db.session.scalars(stmt.order_by(SupplierNotification.id)).all()


# -- GET api/notifications -----------------------------------------------------------------------------------------


def test_expiry_migration_preserves_existing_alerts_and_prevents_duplicates():
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = _migration("0044")
    with sa.create_engine("sqlite://").begin() as connection:
        connection.exec_driver_sql("CREATE TABLE products (supplier_id INTEGER, expiry_date DATE)")
        connection.exec_driver_sql("CREATE TABLE supplier_notifications (product_id INTEGER)")
        connection.exec_driver_sql("INSERT INTO supplier_notifications VALUES (1), (1)")
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            sql = "INSERT INTO supplier_notifications VALUES (1, '2026-12-18|B1') ON CONFLICT DO NOTHING"
            assert connection.exec_driver_sql(sql).rowcount == 1
            assert connection.exec_driver_sql(sql).rowcount == 0
            migration.downgrade()
        assert connection.exec_driver_sql("SELECT * FROM supplier_notifications").all() == [(1,)] * 3


def test_expiry_window_stock_permissions_and_deduplication(call, supplier, other_supplier):
    today = business_today()
    for code, days in [("TODAY", 0), ("SOON", 30), ("LATER", 31), ("PAST", -1),
                       ("EMPTY", 1), ("INACTIVE", 1), ("OTHER", 1)]:
        product = make_product(other_supplier if code == "OTHER" else supplier, code,
                               active=code != "INACTIVE", stock=0 if code == "EMPTY" else 12)
        product.expiry_date = today + timedelta(days=days)
        product.expiry_type = "UseBy"
        product.batch_number = "B1"
    db.session.commit()
    packer = make_user(supplier, Role.PACKER)
    assert feed(call, packer)["items"] == []
    assert not written(supplier, Kind.EXPIRING_SOON)
    result = feed(call)
    assert result["unreadCount"] == 2
    assert {item["productCode"] for item in result["items"]} == {"TODAY", "SOON"}
    for item in result["items"]:
        assert item["kind"] == "expiring_soon"
        assert item["productId"] and "batch B1. Use by:" in item["message"]
    assert feed(call) == result
    assert not written(other_supplier, Kind.EXPIRING_SOON)
    assert clear(call, result["items"][0]["createdAt"]).status_code == 204
    assert not feed(call)["items"]


def test_expiry_alert_on_calendar_change_and_new_batch(call, supplier, monkeypatch):
    today = business_today()
    product = make_product(supplier)
    product.expiry_type = "BestBefore"
    product.expiry_date = today + timedelta(days=31)
    db.session.commit()
    assert not feed(call)["items"]
    monkeypatch.setattr("supplier_service.notifications.expiry.business_today", lambda: today + timedelta(days=1))
    assert "Best before" in feed(call)["items"][0]["message"]
    product.batch_number = "B2"
    db.session.commit()
    assert len(feed(call)["items"]) == 2
    product.expiry_date = today + timedelta(days=20)
    db.session.commit()
    assert len(feed(call)["items"]) == 3


def test_the_list_gives_each_notification_as_written_and_counts_the_unread(call, supplier):
    added_on(signed_in_user(supplier), datetime(2026, 12, 1))
    make_retailer(supplier)
    order = make_order(supplier, [(make_product(supplier, "COLA", stock=50), 1, "125.00")])
    row = notification(supplier, at=datetime(2026, 12, 6, 10, 15), order_id=order.id)

    response = call("GET", URL)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"  # the app asks every 30 seconds
    assert response.json == {
        "items": [{
            "id": str(row.id), "kind": "order_placed", "title": "New order ORD-0001",
            "message": "Green Valley Mart ordered 1 product, ₹125.00.", "createdAt": "2026-12-06T10:15:00Z",
            "orderId": order.id, "invoiceId": None, "productId": None, "productCode": None, "ledgerAccountId": None,
        }],
        "unreadCount": 1,
    }


def test_signed_out_is_401(call):
    assert call("GET", URL, signed_in=False).status_code == 401
    assert call("POST", READ, {"upTo": "2026-12-06T10:15:00Z"}, signed_in=False).status_code == 401


def test_newest_first_the_newest_50_and_every_unread_counted(call, supplier):
    added_on(signed_in_user(supplier), datetime(2026, 11, 1))
    start = datetime(2026, 12, 1)
    for n in range(MAX_ITEMS + 5):
        notification(supplier, at=start + timedelta(minutes=n), title=f"New order ORD-{n:04d}")
    notification(supplier, at=start + timedelta(minutes=10), title="Same time, written later")

    body = feed(call)

    titles = [item["title"] for item in body["items"]]
    assert len(titles) == MAX_ITEMS and body["unreadCount"] == MAX_ITEMS + 6
    assert titles[0] == "New order ORD-0054" and titles[-1] == "New order ORD-0006"
    assert [item["createdAt"] for item in body["items"]] == sorted((i["createdAt"] for i in body["items"]), reverse=True)
    # The same time: the row written later first.
    assert titles.index("Same time, written later") == titles.index("New order ORD-0010") - 1


@pytest.mark.parametrize("role, seen", [
    (Role.OWNER, {Kind.ORDER_PLACED, Kind.INVOICE_ACCEPTED, Kind.PACKING_STARTED, Kind.LOW_STOCK,
                  Kind.PAYMENT_RECORDED}),
    (Role.MANAGER, {Kind.ORDER_PLACED, Kind.INVOICE_ACCEPTED, Kind.PACKING_STARTED, Kind.LOW_STOCK,
                    Kind.PAYMENT_RECORDED}),
    (Role.RECEPTIONIST, {Kind.ORDER_PLACED, Kind.INVOICE_ACCEPTED, Kind.LOW_STOCK}),
    (Role.ACCOUNTANT, {Kind.ORDER_PLACED, Kind.INVOICE_ACCEPTED, Kind.LOW_STOCK}),
    (Role.PACKER, set()),
    (Role.SALESMAN, set()),
])
def test_each_role_sees_the_rows_of_what_it_may_see(call, supplier, role, seen):
    circle = make_circle(supplier) if role == Role.SALESMAN else None
    user = added_on(make_user(supplier, role, circle=circle), datetime(2026, 11, 1))
    for kind, audience in ONE_OF_EACH.items():
        notification(supplier, kind, audience, at=datetime(2026, 12, 1))

    body = feed(call, user)

    assert {item["kind"] for item in body["items"]} == seen
    assert body["unreadCount"] == len(seen)
    assert set(audiences(role)) == {ONE_OF_EACH[kind] for kind in seen}


def test_no_one_is_told_what_they_did_themselves(call, supplier):
    manager = added_on(make_user(supplier, Role.MANAGER, name="Meera Iyer"), datetime(2026, 11, 1))
    added_on(signed_in_user(supplier), datetime(2026, 11, 1))
    notification(supplier, Kind.LOW_STOCK, Permission.STOCK_VIEW, actor=manager, title="Low stock: Cola")
    notification(supplier, title="New order ORD-0001")  # no actor: the retailer service's

    mine, theirs = feed(call, manager), feed(call)

    assert [item["title"] for item in mine["items"]] == ["New order ORD-0001"] and mine["unreadCount"] == 1
    assert {item["title"] for item in theirs["items"]} == {"Low stock: Cola", "New order ORD-0001"}
    assert theirs["unreadCount"] == 2


def test_another_businesss_notifications_are_not_listed(call, supplier, other_supplier):
    notification(other_supplier, title="Theirs")

    assert feed(call) == {"items": [], "unreadCount": 0}
    assert feed(call, other_supplier)["items"][0]["title"] == "Theirs"


# -- the read marker -----------------------------------------------------------------------------------------------


def test_a_new_user_has_nothing_unread_from_before_they_were_added(call, supplier):
    now = naive_utcnow()
    user = added_on(make_user(supplier, Role.MANAGER), now - timedelta(days=1))
    notification(supplier, at=now - timedelta(days=2), title="Before")
    notification(supplier, at=now - timedelta(hours=1), title="After")

    body = feed(call, user)

    assert [item["title"] for item in body["items"]] == ["After", "Before"]  # listed, but only one unread
    assert body["unreadCount"] == 1
    assert reloaded(user).notifications_read_at is None


def test_marking_read_moves_the_marker_forward_and_never_back(call, supplier):
    now = naive_utcnow()
    owner = added_on(signed_in_user(supplier), now - timedelta(days=10))
    times = [now - timedelta(days=days) for days in (3, 2, 1)]
    for at in times:
        notification(supplier, at=at)

    assert read(call, stamp(times[1])).status_code == 204
    assert (reloaded(owner).notifications_read_at, feed(call)["unreadCount"]) == (times[1], 1)

    assert read(call, stamp(times[0])).status_code == 204  # a stale window: the marker stays
    assert (reloaded(owner).notifications_read_at, feed(call)["unreadCount"]) == (times[1], 1)

    assert read(call, stamp(times[2])).status_code == 204
    assert (reloaded(owner).notifications_read_at, feed(call)["unreadCount"]) == (times[2], 0)


def test_marking_read_before_the_user_was_added_changes_nothing(call, supplier):
    now = naive_utcnow()
    owner = added_on(signed_in_user(supplier), now - timedelta(days=1))

    assert read(call, stamp(now - timedelta(days=2))).status_code == 204

    assert reloaded(owner).notifications_read_at is None


def test_the_marker_is_never_later_than_now(call, supplier):
    owner = added_on(signed_in_user(supplier), naive_utcnow() - timedelta(days=1))
    before = naive_utcnow()

    assert read(call, stamp(before + timedelta(days=1))).status_code == 204

    marker = reloaded(owner).notifications_read_at
    assert before <= marker <= naive_utcnow()
    notification(supplier, at=marker + timedelta(seconds=1))  # written after the request
    assert feed(call)["unreadCount"] == 1


def test_a_time_with_an_offset_is_kept_as_utc(call, supplier):
    owner = added_on(signed_in_user(supplier), naive_utcnow() - timedelta(days=10))
    at = (naive_utcnow() - timedelta(days=1)).replace(microsecond=0)
    india = at.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=5, minutes=30)))

    assert read(call, india.isoformat()).status_code == 204

    assert reloaded(owner).notifications_read_at == at


def test_each_person_has_their_own_marker(call, supplier):
    now = naive_utcnow()
    manager = added_on(make_user(supplier, Role.MANAGER), now - timedelta(days=10))
    added_on(signed_in_user(supplier), now - timedelta(days=10))
    notification(supplier, at=now - timedelta(days=1))

    read(call, stamp(now))

    assert (feed(call)["unreadCount"], feed(call, manager)["unreadCount"]) == (0, 1)
    assert reloaded(manager).notifications_read_at is None


@pytest.mark.parametrize("body", [
    {}, {"upTo": None}, {"upTo": ""}, {"upTo": "  "}, {"upTo": "yesterday"}, {"upTo": "2026-13-01T00:00:00Z"},
    {"upTo": 1765000000}, {"upTo": ["2026-12-06T10:15:00Z"]},
])
def test_marking_read_needs_a_time(call, supplier, body):
    owner = added_on(signed_in_user(supplier), datetime(2026, 11, 1))

    response = call("POST", READ, body)

    assert response.status_code == 400
    assert response.json["message"] == "Send the time of the newest notification read."
    assert reloaded(owner).notifications_read_at is None


def test_packers_and_salesmen_may_mark_read_too(call, supplier):
    packer = added_on(make_user(supplier, Role.PACKER), naive_utcnow() - timedelta(days=1))

    assert read(call, stamp(naive_utcnow()), packer).status_code == 204
    assert reloaded(packer).notifications_read_at is not None


# -- Clear All: the cleared marker ---------------------------------------------------------------------------------


def test_clearing_empties_the_list_and_newer_ones_still_appear(call, supplier):
    now = naive_utcnow()
    owner = added_on(signed_in_user(supplier), now - timedelta(days=10))
    times = [now - timedelta(days=days) for days in (3, 2, 1)]
    for at in times:
        notification(supplier, at=at)

    assert clear(call, stamp(times[-1])).status_code == 204

    assert feed(call) == {"items": [], "unreadCount": 0}
    assert reloaded(owner).notifications_cleared_at == times[-1]
    notification(supplier, at=times[-1] + timedelta(seconds=1), title="Newer")
    body = feed(call)
    assert ([item["title"] for item in body["items"]], body["unreadCount"]) == (["Newer"], 1)


def test_clearing_up_to_one_keeps_the_newer_ones(call, supplier):
    """A notification written after the list was shown, before Clear All: it was never seen, so it stays."""
    now = naive_utcnow()
    added_on(signed_in_user(supplier), now - timedelta(days=10))
    notification(supplier, at=now - timedelta(days=2), title="Seen")
    notification(supplier, at=now - timedelta(days=1), title="Not yet seen")

    clear(call, stamp(now - timedelta(days=2)))

    body = feed(call)
    assert ([item["title"] for item in body["items"]], body["unreadCount"]) == (["Not yet seen"], 1)


def test_what_is_cleared_is_read(call, supplier):
    now = naive_utcnow()
    owner = added_on(signed_in_user(supplier), now - timedelta(days=10))
    notification(supplier, at=now - timedelta(days=1))

    clear(call, stamp(now - timedelta(days=1)))

    assert reloaded(owner).notifications_read_at == now - timedelta(days=1)


def test_clearing_never_takes_either_marker_back(call, supplier):
    now = naive_utcnow()
    owner = added_on(signed_in_user(supplier), now - timedelta(days=10))
    times = [now - timedelta(days=days) for days in (3, 2, 1)]
    for at in times:
        notification(supplier, at=at)
    read(call, stamp(times[2]))
    clear(call, stamp(times[1]))
    assert (reloaded(owner).notifications_cleared_at, reloaded(owner).notifications_read_at) == (times[1], times[2])

    assert clear(call, stamp(times[0])).status_code == 204  # a stale window: both stay

    assert (reloaded(owner).notifications_cleared_at, reloaded(owner).notifications_read_at) == (times[1], times[2])
    assert [item["createdAt"] for item in feed(call)["items"]] == [stamp(times[2])]


def test_the_cleared_marker_is_never_later_than_now(call, supplier):
    owner = added_on(signed_in_user(supplier), naive_utcnow() - timedelta(days=1))
    before = naive_utcnow()

    assert clear(call, stamp(before + timedelta(days=1))).status_code == 204

    marker = reloaded(owner).notifications_cleared_at
    assert before <= marker <= naive_utcnow()
    notification(supplier, at=marker + timedelta(seconds=1))  # written after the request
    assert len(feed(call)["items"]) == 1


def test_a_cleared_time_with_an_offset_is_kept_as_utc(call, supplier):
    owner = added_on(signed_in_user(supplier), naive_utcnow() - timedelta(days=10))
    at = (naive_utcnow() - timedelta(days=1)).replace(microsecond=0)
    india = at.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=5, minutes=30)))

    assert clear(call, india.isoformat()).status_code == 204

    assert reloaded(owner).notifications_cleared_at == at


def test_clearing_is_each_persons_own(call, supplier):
    now = naive_utcnow()
    manager = added_on(make_user(supplier, Role.MANAGER), now - timedelta(days=10))
    added_on(signed_in_user(supplier), now - timedelta(days=10))
    notification(supplier, at=now - timedelta(days=1), title="For both")

    clear(call, stamp(now))

    assert feed(call)["items"] == []
    body = feed(call, manager)
    assert ([item["title"] for item in body["items"]], body["unreadCount"]) == (["For both"], 1)
    assert (reloaded(manager).notifications_cleared_at, reloaded(manager).notifications_read_at) == (None, None)
    assert len(written(supplier)) == 1  # the row itself stays


@pytest.mark.parametrize("body", [
    {}, {"upTo": None}, {"upTo": ""}, {"upTo": "  "}, {"upTo": "yesterday"}, {"upTo": "2026-13-01T00:00:00Z"},
    {"upTo": 1765000000}, {"upTo": ["2026-12-06T10:15:00Z"]},
])
def test_clearing_needs_a_time(call, supplier, body):
    owner = added_on(signed_in_user(supplier), datetime(2026, 11, 1))

    response = call("POST", CLEAR, body)

    assert response.status_code == 400
    assert response.json["message"] == "Send the time of the newest notification cleared."
    assert (reloaded(owner).notifications_cleared_at, reloaded(owner).notifications_read_at) == (None, None)


def test_clearing_signed_out_is_401(call):
    assert call("POST", CLEAR, {"upTo": "2026-12-06T10:15:00Z"}, signed_in=False).status_code == 401


def test_packers_and_salesmen_may_clear_too(call, supplier):
    packer = added_on(make_user(supplier, Role.PACKER), naive_utcnow() - timedelta(days=1))

    assert clear(call, stamp(naive_utcnow()), packer).status_code == 204
    assert reloaded(packer).notifications_cleared_at is not None


# -- packing: what a Packer does -----------------------------------------------------------------------------------


@pytest.fixture
def cola(supplier):
    return make_product(supplier, "COLA", name="Cola 500ml", stock=50)


@pytest.fixture
def offline_invoice(call, supplier, cola, fixed_rates) -> Invoice:
    """An offline retailer's Issued invoice, waiting to be packed."""
    shop = offline_account(supplier, "Shree Kirana Stores")
    body = call("POST", f"/api/ledger/accounts/{shop.id}/invoices",
                {"lines": [{"productId": cola.id, "quantity": 2, "unitPrice": "40.00"}]}).json
    return db.session.get(Invoice, body["id"])


@pytest.fixture
def packer(supplier):
    return make_user(supplier, Role.PACKER, name="Kabir Das")


@pytest.fixture
def manager(supplier):
    return make_user(supplier, Role.MANAGER, name="Meera Iyer")


def pack(call, invoice, action, who):
    response = call("POST", f"/api/invoices/{invoice.id}/packing/{action}", as_=who)
    assert response.status_code == 200, response.json
    return response


def as_written(row: SupplierNotification) -> tuple:
    return (row.kind, row.audience, row.title, row.message, row.actor_user_id, row.invoice_id, row.order_id,
            row.product_id)


def test_a_packer_starting_stopping_and_finishing_tells_the_owner_and_managers(call, supplier, offline_invoice, packer):
    number = offline_invoice.invoice_number

    pack(call, offline_invoice, "start", packer)
    pack(call, offline_invoice, "stop", packer)
    pack(call, offline_invoice, "start", packer)
    pack(call, offline_invoice, "finish", packer)

    started = (Kind.PACKING_STARTED, Permission.PACKING_MANAGE, f"Packing started: {number}",
               "Kabir Das started packing the invoice for Shree Kirana Stores.", packer.id, offline_invoice.id, None,
               None)
    assert [as_written(row) for row in written(supplier)] == [
        started,
        (Kind.PACKING_STOPPED, Permission.PACKING_MANAGE, f"Packing stopped: {number}",
         "Kabir Das stopped packing the invoice for Shree Kirana Stores. It is waiting to be packed again.", packer.id,
         offline_invoice.id, None, None),
        started,
        (Kind.PACKING_FINISHED, Permission.PACKING_MANAGE, f"Packing finished: {number}",
         "Kabir Das finished packing the invoice for Shree Kirana Stores.", packer.id, offline_invoice.id, None, None),
    ]
    assert [item["kind"] for item in feed(call)["items"]] == [
        "packing_finished", "packing_started", "packing_stopped", "packing_started",
    ]
    assert feed(call)["items"][0]["invoiceId"] == offline_invoice.id


def test_pack_next_counts_as_starting(call, supplier, offline_invoice, packer):
    response = call("POST", "/api/invoices/to-pack/next", as_=packer)

    assert response.status_code == 200 and response.json["id"] == offline_invoice.id
    assert [(row.kind, row.title, row.actor_user_id) for row in written(supplier)] == [
        (Kind.PACKING_STARTED, f"Packing started: {offline_invoice.invoice_number}", packer.id),
    ]


def test_an_online_retailers_invoice_names_the_retailers_business(call, supplier, cola, packer, fixed_rates):
    make_retailer(supplier, name="Green Valley Mart")
    order = make_order(supplier, [(cola, 2, "40.00")])
    invoice = send_invoice(order, [InvoiceLineInput(order_line_id=order.items[0].id, invoiced_quantity=2)])
    db.session.commit()

    pack(call, invoice, "start", packer)

    assert [row.message for row in written(supplier)] == [
        "Kabir Das started packing the invoice for Green Valley Mart.",
    ]


@pytest.mark.parametrize("who", ["owner", "manager"])
def test_the_owner_or_a_manager_packing_writes_nothing(call, supplier, offline_invoice, manager, who):
    user = manager if who == "manager" else None

    pack(call, offline_invoice, "start", user)
    pack(call, offline_invoice, "stop", user)
    pack(call, offline_invoice, "start", user)
    pack(call, offline_invoice, "finish", user)

    assert reloaded(offline_invoice).packed_at is not None
    assert written(supplier) == []


def test_releasing_or_taking_over_a_packers_packing_writes_nothing_more(call, supplier, offline_invoice, packer,
                                                                        manager):
    pack(call, offline_invoice, "start", packer)
    pack(call, offline_invoice, "stop", manager)  # released
    pack(call, offline_invoice, "start", packer)
    pack(call, offline_invoice, "take-over", manager)
    pack(call, offline_invoice, "finish", manager)

    assert [(row.kind, row.actor_user_id) for row in written(supplier)] == [
        (Kind.PACKING_STARTED, packer.id), (Kind.PACKING_STARTED, packer.id),
    ]


def test_a_failed_start_writes_nothing(call, supplier, offline_invoice, packer):
    other = make_user(supplier, Role.PACKER, name="Mohan Lal")
    pack(call, offline_invoice, "start", packer)

    assert call("POST", f"/api/invoices/{offline_invoice.id}/packing/start", as_=other).status_code == 409

    assert [row.actor_user_id for row in written(supplier)] == [packer.id]


# -- low stock -----------------------------------------------------------------------------------------------------


def adjust(call, product, kind, quantity, who=None):
    response = call("POST", f"/api/inventory/{product.id}/adjust", {"type": kind, "quantity": quantity}, as_=who)
    assert response.status_code == 200, response.json
    return response.json


def low_stock_messages(supplier) -> list[str]:
    return [row.message for row in written(supplier, Kind.LOW_STOCK)]


def test_stock_falling_to_the_reorder_level_tells_everyone_but_whoever_moved_it(call, supplier, manager):
    added_on(manager, datetime(2026, 11, 1))
    cola = make_product(supplier, "COLA", name="Cola 500ml", stock=15)  # reorder level 10

    adjust(call, cola, "StockRemoved", 5)

    owner = signed_in_user(supplier)
    assert [as_written(row) for row in written(supplier)] == [
        (Kind.LOW_STOCK, Permission.STOCK_VIEW, "Low stock: Cola 500ml",
         "COLA: 10 available, at or below its reorder level of 10.", owner.id, None, None, cola.id),
    ]
    assert feed(call)["items"] == []
    items = feed(call, manager)["items"]
    assert [(item["kind"], item["title"], item["productId"], item["productCode"]) for item in items] == [
        ("low_stock", "Low stock: Cola 500ml", cola.id, "COLA"),
    ]


def test_a_low_stock_item_gives_the_products_code_as_it_is_now(call, supplier):
    """The app finds the product in Inventory by its code: one changed since the row was written is the new one, not the
    one in the message."""
    cola = make_product(supplier, "COLA", name="Cola 500ml", stock=15)
    adjust(call, cola, "StockRemoved", 5, make_user(supplier, Role.MANAGER))
    cola.product_code = "COLA-500"
    db.session.commit()

    [item] = feed(call)["items"]

    assert (item["productId"], item["productCode"]) == (cola.id, "COLA-500")
    assert item["message"].startswith("COLA: ")


def test_low_stock_is_told_once_per_crossing(call, supplier):
    cola = make_product(supplier, "COLA", name="Cola 500ml", stock=15)

    adjust(call, cola, "StockRemoved", 4)  # 11: above
    assert low_stock_messages(supplier) == []
    adjust(call, cola, "StockRemoved", 1)  # 10: at the level
    adjust(call, cola, "StockRemoved", 3)  # 7: further down, already told
    adjust(call, cola, "StockAdded", 2)  # 9: still low
    assert low_stock_messages(supplier) == ["COLA: 10 available, at or below its reorder level of 10."]

    adjust(call, cola, "StockAdded", 10)  # 19: restocked
    adjust(call, cola, "StockRemoved", 12)  # 7: low again

    assert low_stock_messages(supplier) == [
        "COLA: 10 available, at or below its reorder level of 10.",
        "COLA: 7 available, at or below its reorder level of 10.",
    ]


def test_a_reservation_that_takes_it_low_tells_the_business(call, supplier):
    cola = make_product(supplier, "COLA", name="Cola 500ml", stock=12)
    make_retailer(supplier)

    make_order(supplier, [(cola, 5, "40.00")])  # as the retailer service would: no one signed in

    assert [(row.message, row.actor_user_id) for row in written(supplier)] == [
        ("COLA: 7 available, at or below its reorder level of 10.", None),
    ]
    assert [item["kind"] for item in feed(call)["items"]] == ["low_stock"]


def test_sending_or_rejecting_an_order_already_low_tells_nothing_more(call, supplier, fixed_rates):
    """Sending the invoice releases the reservation and then removes what is shipped: still low, nothing new."""
    cola = make_product(supplier, "COLA", name="Cola 500ml", stock=30)
    make_retailer(supplier)
    sent = make_order(supplier, [(cola, 15, "40.00")], number="ORD-0001")  # 15
    rejected = make_order(supplier, [(cola, 6, "40.00")], number="ORD-0002")  # 9: low
    assert len(low_stock_messages(supplier)) == 1

    send_invoice(sent, [InvoiceLineInput(order_line_id=sent.items[0].id, invoiced_quantity=15)])
    db.session.commit()
    assert call("POST", f"/api/orders/{rejected.id}/reject", {"reason": "Out of stock"}).status_code == 200

    assert inventory_of(cola).available_quantity == 15
    assert low_stock_messages(supplier) == ["COLA: 9 available, at or below its reorder level of 10."]


def test_shipping_more_than_ordered_can_take_it_low(supplier, fixed_rates):
    cola = make_product(supplier, "COLA", name="Cola 500ml", stock=20)
    make_retailer(supplier)
    order = make_order(supplier, [(cola, 5, "40.00")])  # 15 available

    send_invoice(order, [InvoiceLineInput(order_line_id=order.items[0].id, invoiced_quantity=12)])
    db.session.commit()

    assert low_stock_messages(supplier) == ["COLA: 8 available, at or below its reorder level of 10."]


def test_an_offline_invoice_that_takes_it_low_tells_the_business(call, supplier, fixed_rates):
    cola = make_product(supplier, "COLA", name="Cola 500ml", stock=15)
    shop = offline_account(supplier)

    response = call("POST", f"/api/ledger/accounts/{shop.id}/invoices",
                    {"lines": [{"productId": cola.id, "quantity": 6, "unitPrice": "40.00"}]})

    assert response.status_code == 201
    assert [(row.message, row.actor_user_id) for row in written(supplier)] == [
        ("COLA: 9 available, at or below its reorder level of 10.", signed_in_user(supplier).id),
    ]


def test_raising_the_reorder_level_tells_nothing(call, supplier):
    category = make_category(supplier)
    cola = make_product(supplier, "COLA", name="Cola 500ml", stock=15, category=category)

    response = call("PUT", f"/api/products/{cola.id}", {
        "productCode": "COLA", "name": "Cola 500ml", "categoryId": category.id, "measurementType": "Count", "packageQuantity": 1, "packageUom": "Piece", "unitOfMeasure": "pcs",
        "status": "Active", "reorderLevel": 20,
    })

    assert response.status_code == 200 and response.json["isLowStock"] is True
    assert written(supplier) == []


def test_a_product_with_a_reorder_level_of_0_is_low_when_none_is_left(call, supplier):
    cola = make_product(supplier, "COLA", name="Cola 500ml", stock=3)
    cola.reorder_level = 0
    db.session.commit()

    adjust(call, cola, "StockRemoved", 2)
    assert written(supplier) == []
    adjust(call, cola, "StockRemoved", 1)

    assert low_stock_messages(supplier) == ["COLA: 0 available, at or below its reorder level of 0."]


def test_telling_of_low_stock_adds_no_query_per_line(app, call, supplier, fixed_rates):
    """The products come from the session, which holds them already: lines that go low cost no more SELECTs than
    lines that don't, however many there are, and their rows are inserted with the rest."""
    url = f"/api/ledger/accounts/{offline_account(supplier).id}/invoices"
    plenty = [make_product(supplier, f"PLENTY{n}", stock=100).id for n in range(3)]
    going_low = [make_product(supplier, f"LOW{n}", stock=12).id for n in range(3)]
    db.session.refresh(supplier)  # signing in reads it: not inside the first count only

    def statements(product_ids) -> list[str]:
        body = {"lines": [{"productId": product_id, "quantity": 5, "unitPrice": "10.00"} for product_id in product_ids]}
        seen = []

        def listener(conn, cursor, statement, parameters, context, executemany):
            seen.append(statement)

        event.listen(db.engine, "before_cursor_execute", listener)
        try:
            response = call("POST", url, body)
        finally:
            event.remove(db.engine, "before_cursor_execute", listener)
        assert response.status_code == 201, response.json
        return seen

    def selects(seen) -> int:
        return sum(statement.lstrip().upper().startswith("SELECT") for statement in seen)

    # Three lines, none low; one line going low; three lines, two going low.
    quiet, one, three = statements(plenty), statements(going_low[:1]), statements(going_low[1:] + plenty[:1])

    assert selects(quiet) == selects(one) == selects(three)
    assert len(low_stock_messages(supplier)) == 3
    assert [s.split("(")[0].strip() for s in one if "supplier_notifications" in s] == [
        "INSERT INTO supplier.supplier_notifications",
    ]
    assert not any("supplier_notifications" in s for s in quiet)


# -- payments: what a Salesman records -----------------------------------------------------------------------------


@pytest.fixture
def salesman(supplier):
    return make_user(supplier, Role.SALESMAN, name="Vikram Singh", circle=make_circle(supplier, "North Delhi"))


def in_circle_of(salesman, account):
    """An offline retailer's account, in the Salesman's circle (they see only its retailers)."""
    account.circle_id = salesman.circle_id
    db.session.commit()
    return account


def payment(amount=250, mode="Cash", **more) -> dict:
    return {"type": "Payment", "amount": amount, "date": str(business_today()), "paymentMode": mode, **more}


def pay(call, account_id, who=None, **body):
    response = call("POST", f"/api/ledger/accounts/{account_id}/entries", payment(**body), as_=who)
    assert response.status_code == 201, response.json
    return response.json


def test_a_salesmans_payment_tells_the_owner_and_managers(call, supplier, salesman, manager):
    shop = in_circle_of(salesman, offline_account(supplier, "Shree Kirana Stores"))
    others = [make_user(supplier, role) for role in (Role.RECEPTIONIST, Role.ACCOUNTANT, Role.PACKER)]

    entry = pay(call, shop.id, salesman, amount=112000.5, mode="BankTransfer")

    [row] = written(supplier)
    assert (row.kind, row.audience, row.title, row.message, row.actor_user_id, row.ledger_entry_id) == (
        Kind.PAYMENT_RECORDED, Permission.SALESMAN_PAYMENTS, "Payment recorded: Shree Kirana Stores",
        "Vikram Singh recorded a payment of ₹1,12,000.50 (Bank transfer) from Shree Kirana Stores.", salesman.id,
        entry["id"],
    )
    assert (row.order_id, row.invoice_id, row.product_id) == (None, None, None)
    for who in (None, manager):  # the owner, a manager
        [item] = feed(call, who)["items"]
        assert (item["kind"], item["title"], item["ledgerAccountId"]) == (
            "payment_recorded", "Payment recorded: Shree Kirana Stores", shop.id,
        )
        assert (item["orderId"], item["invoiceId"], item["productId"], item["productCode"]) == (None, None, None, None)
    for who in [*others, salesman]:
        assert feed(call, who) == {"items": [], "unreadCount": 0}


@pytest.mark.parametrize("mode, said", [("Cash", "Cash"), ("Upi", "UPI"), ("Cheque", "Cheque"), ("Other", "Other")])
def test_the_message_says_how_it_was_paid(call, supplier, salesman, mode, said):
    shop = in_circle_of(salesman, offline_account(supplier, "Shree Kirana Stores"))

    pay(call, shop.id, salesman, amount=250, mode=mode, reference="CHQ-1", collectedBy="Vikram")

    assert [row.message for row in written(supplier)] == [
        f"Vikram Singh recorded a payment of ₹250.00 ({said}) from Shree Kirana Stores.",
    ]


def test_an_online_retailers_payment_names_the_retailers_business(call, supplier, salesman):
    make_retailer(supplier, name="Green Valley Mart")
    db.session.add(RetailerSettings(supplier_id=supplier.id, retailer_id=1, circle_id=salesman.circle_id))
    db.session.commit()
    [account] = call("GET", "/api/ledger/accounts/all").json  # as the owner: the online account is created

    pay(call, account["id"], salesman, amount=500)

    assert [(row.title, row.message) for row in written(supplier)] == [(
        "Payment recorded: Green Valley Mart",
        "Vikram Singh recorded a payment of ₹500.00 (Cash) from Green Valley Mart.",
    )]
    assert feed(call)["items"][0]["ledgerAccountId"] == account["id"]


@pytest.mark.parametrize("role", [Role.OWNER, Role.MANAGER, Role.RECEPTIONIST, Role.ACCOUNTANT])
def test_a_payment_anyone_else_records_writes_nothing(call, supplier, role):
    shop = offline_account(supplier)
    who = None if role == Role.OWNER else make_user(supplier, role)

    pay(call, shop.id, who)

    assert written(supplier) == []


def test_only_payments_are_told(call, supplier, salesman):
    """A Salesman records nothing but payments; the Owner's opening balance and offline order aren't told either."""
    shop = in_circle_of(salesman, offline_account(supplier))
    url, day = f"/api/ledger/accounts/{shop.id}/entries", str(business_today())

    opening = call("POST", url, {"type": "OpeningBalance", "amount": 500, "date": day})
    refused = call("POST", url, {"type": "OfflineOrder", "amount": 90, "date": day}, as_=salesman)

    assert (opening.status_code, refused.status_code) == (201, 403)
    assert written(supplier) == []


def test_a_refused_payment_writes_nothing(call, supplier, salesman):
    shop = in_circle_of(salesman, offline_account(supplier))
    elsewhere = offline_account(supplier, "Malviya Mart")  # in no circle: not the Salesman's
    url = f"/api/ledger/accounts/{shop.id}/entries"

    responses = [
        call("POST", f"/api/ledger/accounts/{elsewhere.id}/entries", payment(), as_=salesman),
        call("POST", url, payment(amount=0), as_=salesman),
        call("POST", url, {**payment(), "paymentMode": None}, as_=salesman),
    ]

    assert [response.status_code for response in responses] == [404, 400, 400]
    assert written(supplier) == []


def test_the_ledger_opened_is_the_one_the_payment_is_in_now(call, supplier, salesman):
    """Linking an offline retailer to their online account moves the online account's entries to the offline one and
    deletes the online one (ledger/routes.py:link_account): the notification then opens the account the payment is
    in."""
    make_retailer(supplier, name="Green Valley Mart")
    db.session.add(RetailerSettings(supplier_id=supplier.id, retailer_id=1, circle_id=salesman.circle_id))
    db.session.commit()
    [online] = call("GET", "/api/ledger/accounts/all").json
    entry = pay(call, online["id"], salesman)
    shop = offline_account(supplier, "Green Valley (paper ledger)")

    assert call("POST", f"/api/ledger/accounts/{shop.id}/link", {"retailerId": 1}).status_code == 200

    assert db.session.get(LedgerEntry, entry["id"], populate_existing=True).account_id == shop.id
    [item] = feed(call)["items"]
    assert item["ledgerAccountId"] == shop.id
    assert item["message"].endswith("from Green Valley Mart.")  # as it was written


# -- rejecting an order dates the rejection (the retailer's notification of it) ------------------------------------


def test_a_retailers_rejected_orders_have_an_index_of_their_own():
    """The retailer service's notifications read a retailer's rejected orders every 30 seconds: a partial index holds
    only those. Its condition is the status the code stores, the same in the model and in migration 0037."""
    index = next(i for i in Order.__table__.indexes if i.name == "ix_orders_retailer_id_rejected_at_rejected")
    condition = f"status = '{OrderStatus.SUPPLIER_REJECT}'"

    assert [column.name for column in index.columns] == ["retailer_id", "rejected_at"]
    assert str(index.dialect_options["postgresql"]["where"]) == str(index.dialect_options["sqlite"]["where"]) == condition
    migration = _migration("0037")
    assert (migration.REJECTED_ORDERS, migration.REJECTED) == (index.name, condition)


def _migration(revision: str):
    path = next((Path(__file__).resolve().parents[2] / "migrations" / "versions").glob(f"{revision}_*.py"))
    spec = importlib.util.spec_from_file_location(f"migration_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_rejecting_an_order_records_when(call, supplier):
    make_retailer(supplier)
    order = make_order(supplier, [(make_product(supplier, "COLA", stock=50), 1, "40.00")])
    before = naive_utcnow()

    assert call("POST", f"/api/orders/{order.id}/reject", {"reason": "Out of stock"}).status_code == 200

    order = reloaded(order)
    assert order.status == OrderStatus.SUPPLIER_REJECT
    assert before <= order.rejected_at <= naive_utcnow()
