"""The Notes page (notes/routes.py): dated notes about retailers, for the roles that see the ledger, each on the
retailers they see there."""

import re
from datetime import datetime

import pytest
from sqlalchemy import func, select

from supplier_service.auth.roles import NOT_ALLOWED, Role
from supplier_service.extensions.database import db
from supplier_service.ledger.models import LedgerAccount
from supplier_service.notes.models import RetailerNote
from supplier_service.notes.routes import DESCRIPTION_MAX

from .factories import make_circle, make_retailer, make_user, offline_account

URL = "/api/notes"
STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z")
FORBIDDEN = {"message": NOT_ALLOWED, "code": "forbidden"}


@pytest.fixture
def shop(supplier) -> int:
    """An offline retailer's account id."""
    return offline_account(supplier, "Shree Kirana Stores").id


@pytest.fixture
def mart(call, supplier) -> int:
    """Green Valley Mart, connected online: its account id, as Retailer Balances creates it."""
    make_retailer(supplier, 1)
    return next(a["id"] for a in call("GET", "/api/ledger/accounts/all").json if a["name"] == "Green Valley Mart")


def add(call, account_id: int, description: str = "Pays on Saturdays.", **kw) -> dict:
    response = call("POST", URL, {"accountId": account_id, "description": description}, **kw)
    assert response.status_code == 201, response.json
    return response.json


def stored(account_id: int, description: str, added: datetime, edited: datetime | None = None) -> int:
    """A note written straight to the table, with the times given."""
    note = RetailerNote(account_id=account_id, description=description, created_at=added, edited_at=edited)
    db.session.add(note)
    db.session.commit()
    return note.id


def note_count() -> int:
    return db.session.scalar(select(func.count()).select_from(RetailerNote))


# -- adding, listing, editing and deleting -------------------------------------------------------------------------


def test_a_note_is_added_for_a_retailer_and_says_when(call, shop):
    added = add(call, shop, "  Pays on Saturdays.\nCall before 10 am.  ")

    assert {k: v for k, v in added.items() if k not in ("id", "createdAt")} == {
        "accountId": shop, "retailerName": "Shree Kirana Stores", "description": "Pays on Saturdays.\nCall before 10 am.",
        "editedAt": None,
    }
    assert STAMP.fullmatch(added["createdAt"])
    assert call("GET", URL).json == [added]


def test_an_online_retailers_note_has_their_own_name(call, mart):
    assert add(call, mart)["retailerName"] == "Green Valley Mart"


def test_the_latest_added_or_edited_comes_first(call, shop, mart):
    first = stored(shop, "First", datetime(2026, 11, 1, 9))
    second = stored(mart, "Second", datetime(2026, 11, 2, 9))
    edited = stored(shop, "Edited since", datetime(2026, 10, 1, 9), edited=datetime(2026, 11, 3, 9))
    same_time = stored(shop, "Same time, added later", datetime(2026, 11, 1, 9))

    listed = call("GET", URL).json

    assert [n["id"] for n in listed] == [edited, second, same_time, first]
    assert [(n["createdAt"], n["editedAt"]) for n in listed][:2] == [
        ("2026-10-01T09:00:00Z", "2026-11-03T09:00:00Z"), ("2026-11-02T09:00:00Z", None),
    ]


def test_editing_changes_the_retailer_and_description_and_says_when(call, shop, mart):
    added = add(call, shop)

    edited = call("PUT", f"{URL}/{added['id']}", {"accountId": mart, "description": " Moved to the new shop. "})

    assert edited.status_code == 200, edited.json
    assert (edited.json["accountId"], edited.json["retailerName"], edited.json["description"]) == (
        mart, "Green Valley Mart", "Moved to the new shop.",
    )
    assert edited.json["createdAt"] == added["createdAt"]
    assert STAMP.fullmatch(edited.json["editedAt"])
    assert call("GET", URL).json == [edited.json]


def test_saving_a_note_unchanged_isnt_an_edit(call, shop):
    added = add(call, shop, "Pays on Saturdays.")

    saved = call("PUT", f"{URL}/{added['id']}", {"accountId": shop, "description": "Pays on Saturdays.  "})

    assert saved.json == added


def test_a_deleted_note_is_gone(call, shop):
    kept, gone = add(call, shop, "Kept"), add(call, shop, "Gone")

    deleted = call("DELETE", f"{URL}/{gone['id']}")

    assert (deleted.status_code, deleted.data) == (204, b"")
    assert call("GET", URL).json == [kept]
    assert call("DELETE", f"{URL}/{gone['id']}").status_code == 404
    assert call("PUT", f"{URL}/{gone['id']}", {"accountId": shop, "description": "Back?"}).status_code == 404


# -- what a note needs ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("body, message", [
    ({"description": "Pays on Saturdays."}, "Choose a retailer."),
    ({"accountId": None, "description": "Pays on Saturdays."}, "Choose a retailer."),
    ({"accountId": "SHOP"}, "Enter a description."),
    ({"accountId": "SHOP", "description": None}, "Enter a description."),
    ({"accountId": "SHOP", "description": " \n "}, "Enter a description."),
    ({"accountId": "SHOP", "description": "x" * (DESCRIPTION_MAX + 1)}, "The description can be at most 2,000 characters."),
    ({"accountId": 999999, "description": "Pays on Saturdays."}, "Retailer not found."),
    ({"accountId": "SHOP", "description": 12}, "description: Input should be a valid string."),
])
def test_a_note_needs_one_of_your_retailers_and_a_description(call, shop, body, message):
    body = {key: shop if value == "SHOP" else value for key, value in body.items()}
    note = add(call, shop, "Before")

    added = call("POST", URL, body)
    edited = call("PUT", f"{URL}/{note['id']}", body)

    assert (added.status_code, added.json["message"]) == (400, message)
    assert (edited.status_code, edited.json["message"]) == (400, message)
    assert call("GET", URL).json == [note]


def test_a_description_can_be_as_long_as_allowed(call, shop):
    assert len(add(call, shop, "x" * DESCRIPTION_MAX)["description"]) == DESCRIPTION_MAX


def test_another_suppliers_notes_and_retailers_arent_found(call, other_supplier, shop):
    note = add(call, shop)
    theirs = offline_account(other_supplier, "Elsewhere Stores").id

    assert call("GET", URL, as_=other_supplier).json == []
    assert call("PUT", f"{URL}/{note['id']}", {"accountId": theirs, "description": "Mine now"}, as_=other_supplier).status_code == 404
    assert call("DELETE", f"{URL}/{note['id']}", as_=other_supplier).status_code == 404
    refused = call("POST", URL, {"accountId": shop, "description": "Theirs"}, as_=other_supplier)
    assert (refused.status_code, refused.json["message"]) == (400, "Retailer not found.")
    moved = call("PUT", f"{URL}/{note['id']}", {"accountId": theirs, "description": "Moved"})
    assert (moved.status_code, moved.json["message"]) == (400, "Retailer not found.")
    assert call("GET", URL).json == [note]


# -- who may use them -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", [Role.MANAGER, Role.RECEPTIONIST, Role.ACCOUNTANT])
def test_the_roles_that_see_the_ledger_keep_notes(call, supplier, shop, role):
    staff = make_user(supplier, role)

    note = add(call, shop, as_=staff)
    edited = call("PUT", f"{URL}/{note['id']}", {"accountId": shop, "description": "Changed"}, as_=staff)

    assert edited.status_code == 200
    assert call("GET", URL).json == [edited.json]  # the owner sees what staff wrote, and the other way round
    assert call("DELETE", f"{URL}/{note['id']}", as_=staff).status_code == 204


def test_a_packer_has_no_notes(call, supplier, shop):
    packer = make_user(supplier, Role.PACKER)
    note = add(call, shop)

    for method, url, body in (
        ("GET", URL, None), ("POST", URL, {"accountId": shop, "description": "x"}),
        ("PUT", f"{URL}/{note['id']}", {"accountId": shop, "description": "x"}), ("DELETE", f"{URL}/{note['id']}", None),
    ):
        response = call(method, url, body, as_=packer)
        assert (response.status_code, response.json) == (403, FORBIDDEN), method
    assert note_count() == 1


def test_signed_out_is_401(call):
    assert call("GET", URL, signed_in=False).status_code == 401


def test_a_salesman_keeps_notes_only_on_their_circles_retailers(call, supplier):
    north, south = make_circle(supplier, "North Delhi"), make_circle(supplier, "South Delhi")
    salesman = make_user(supplier, Role.SALESMAN, name="Vikram Singh", circle=north)
    mine, other = offline_account(supplier, "Shree Kirana Stores"), offline_account(supplier, "Malviya Mart")
    mine.circle_id, other.circle_id = north.id, south.id
    db.session.commit()
    mine, other = mine.id, other.id
    on_mine, on_other = add(call, mine, "North"), add(call, other, "South")

    assert call("GET", URL, as_=salesman).json == [on_mine]
    assert call("PUT", f"{URL}/{on_other['id']}", {"accountId": mine, "description": "x"}, as_=salesman).status_code == 404
    assert call("DELETE", f"{URL}/{on_other['id']}", as_=salesman).status_code == 404
    refused = call("POST", URL, {"accountId": other, "description": "x"}, as_=salesman)
    assert (refused.status_code, refused.json["message"]) == (400, "Retailer not found.")
    moved = call("PUT", f"{URL}/{on_mine['id']}", {"accountId": other, "description": "x"}, as_=salesman)
    assert (moved.status_code, moved.json["message"]) == (400, "Retailer not found.")

    written = add(call, mine, "Collected on Monday", as_=salesman)
    assert call("DELETE", f"{URL}/{on_mine['id']}", as_=salesman).status_code == 204
    assert [n["id"] for n in call("GET", URL).json] == [written["id"], on_other["id"]]


# -- linking an offline retailer ------------------------------------------------------------------------------------


def test_linking_an_offline_retailer_keeps_both_accounts_notes(call, shop, mart):
    offline_note, online_note = add(call, shop, "Kept on paper"), add(call, mart, "Ordered online")

    linked = call("POST", f"/api/ledger/accounts/{shop}/link", {"retailerId": 1})

    assert linked.status_code == 200, linked.json
    assert db.session.get(LedgerAccount, mart) is None  # the online account gave its history to the offline one
    listed = {n["id"]: n for n in call("GET", URL).json}
    assert {(n["accountId"], n["retailerName"], n["description"]) for n in listed.values()} == {
        (shop, "Green Valley Mart", "Kept on paper"), (shop, "Green Valley Mart", "Ordered online"),
    }
    assert set(listed) == {offline_note["id"], online_note["id"]}
