"""users/: the owner adds, edits, deactivates and resets the passwords of the business's users."""

import pytest
from sqlalchemy import select

from supplier_service.auth.models import SupplierSession, SupplierUser
from supplier_service.auth.roles import Role
from supplier_service.auth.sessions import REVOKED_DEACTIVATED, REVOKED_PASSWORD_RESET, start_session
from supplier_service.extensions.database import db

from .factories import make_user, reloaded

PASSWORD = "Secret123"
NEW_USER = {"displayName": "Ravi Kumar", "email": "Ravi@Acme.example", "role": "packer", "password": PASSWORD}


def sessions_of(user: SupplierUser) -> list[SupplierSession]:
    db.session.expire_all()
    return list(db.session.scalars(select(SupplierSession).filter_by(user_id=user.id)))


# -- listing ---------------------------------------------------------------------------------------


def test_the_owner_comes_first_then_users_by_name(call, supplier, other_supplier):
    make_user(supplier, Role.PACKER, name="zara Shah")
    make_user(supplier, Role.ACCOUNTANT, name="Arjun Mehta")
    make_user(other_supplier, Role.MANAGER, name="Another Business")

    users = call("GET", "/api/users").json

    assert [(u["displayName"], u["role"]) for u in users] == [
        ("Asha Verma", "Owner"), ("Arjun Mehta", "Accountant"), ("zara Shah", "Packer"),
    ]
    assert set(users[0]) == {
        "id", "email", "displayName", "role", "circleId", "circleName", "isActive", "createdAtUtc", "lastSignInAtUtc",
    }
    assert (users[0]["circleId"], users[0]["circleName"]) == (None, None)  # only a Salesman has one
    assert users[0]["createdAtUtc"].endswith("Z") and users[0]["lastSignInAtUtc"] is None


# -- adding ----------------------------------------------------------------------------------------


def test_the_owner_adds_a_user_who_can_sign_in_at_once(call, supplier, client):
    response = call("POST", "/api/users", NEW_USER)

    assert response.status_code == 201
    body = response.json
    assert (body["displayName"], body["email"], body["role"], body["isActive"]) == (
        "Ravi Kumar", "ravi@acme.example", "Packer", True,
    )
    user = db.session.get(SupplierUser, body["id"])
    assert user.supplier_id == supplier.id and user.check_password(PASSWORD)
    # Staff don't verify their email: the owner's verified business covers them.
    login = client.post("/api/auth/login", json={"email": "ravi@acme.example", "password": PASSWORD})
    assert login.status_code == 200 and login.json["user"]["role"] == "Packer"
    assert login.json["firstOwnerLogin"] is False


@pytest.mark.parametrize("role", ["Manager", "Packer", "Receptionist", "Accountant"])
def test_any_staff_role_can_be_given(call, role):
    assert call("POST", "/api/users", {**NEW_USER, "role": role}).json["role"] == role


@pytest.mark.parametrize("role", ["Owner", "Boss", "", None])
def test_a_new_user_is_never_an_owner_or_an_unknown_role(call, role):
    response = call("POST", "/api/users", {**NEW_USER, "role": role})
    assert (response.status_code, response.json["message"]) == (
        400, "A new user can be a Manager, Packer, Receptionist, Accountant or Salesman.",
    )


def test_an_email_any_user_has_is_taken_even_at_another_supplier(call, supplier, other_supplier):
    taken = make_user(other_supplier).email
    for email in (taken, supplier.email, taken.upper()):
        response = call("POST", "/api/users", {**NEW_USER, "email": email})
        assert (response.status_code, response.json["message"]) == (409, "An account with this email already exists.")


@pytest.mark.parametrize("field, value, message", [
    ("password", "short", "Password must be at least 8 characters and include upper-case, lower-case and a number."),
    ("email", "not-an-email", "Enter a valid email address."),
    ("displayName", "   ", None),
])
def test_a_new_user_is_checked_like_a_registration(call, field, value, message):
    response = call("POST", "/api/users", {**NEW_USER, field: value})
    assert response.status_code == 400
    if message is not None:
        assert message in response.json["message"]


# -- editing ---------------------------------------------------------------------------------------


def test_the_owner_renames_a_user_and_changes_their_role(call, supplier):
    packer = make_user(supplier, Role.PACKER)

    response = call("PUT", f"/api/users/{packer.id}", {"displayName": "Ravi K.", "role": "Manager", "isActive": True})

    assert (response.json["displayName"], response.json["role"]) == ("Ravi K.", "Manager")
    assert reloaded(packer).role == Role.MANAGER


def test_a_role_change_applies_to_the_users_next_request(call, supplier):
    accountant = make_user(supplier, Role.ACCOUNTANT)
    assert call("POST", "/api/invoices", {}, as_=accountant).status_code != 403

    call("PUT", f"/api/users/{accountant.id}", {"displayName": "Arjun", "role": "Packer"})

    # The same token: the role is read on every request.
    assert call("POST", "/api/invoices", {}, as_=accountant).status_code == 403


def test_leaving_out_role_and_active_keeps_them(call, supplier):
    packer = make_user(supplier, Role.PACKER)
    body = call("PUT", f"/api/users/{packer.id}", {"displayName": "Ravi"}).json
    assert (body["role"], body["isActive"]) == ("Packer", True)


def test_deactivating_ends_the_users_sessions_and_stops_their_token(call, supplier):
    packer = make_user(supplier, Role.PACKER)
    start_session(packer)
    db.session.commit()

    body = call("PUT", f"/api/users/{packer.id}", {"displayName": "Ravi", "isActive": False}).json

    assert body["isActive"] is False
    assert [s.revoked_reason for s in sessions_of(packer)] == [REVOKED_DEACTIVATED]
    assert call("GET", "/api/dashboard", as_=packer).status_code == 401


def test_a_deactivated_user_can_be_reactivated(call, supplier, client):
    packer = make_user(supplier, Role.PACKER, active=False, password=PASSWORD)
    refused = client.post("/api/auth/login", json={"email": packer.email, "password": PASSWORD})

    call("PUT", f"/api/users/{packer.id}", {"displayName": "Ravi", "isActive": True})
    db.session.expire_all()  # the test client shares this test's session, which still holds the old row

    assert (refused.status_code, refused.json) == (
        403, {"message": "Your account has been deactivated. Ask the owner of your business.", "code": "user_deactivated"},
    )
    assert client.post("/api/auth/login", json={"email": packer.email, "password": PASSWORD}).status_code == 200


@pytest.mark.parametrize("body", [
    {"displayName": "Asha", "role": "Manager"},
    {"displayName": "Asha", "isActive": False},
    {"displayName": "Asha", "role": "Boss"},
])
def test_the_owners_role_and_active_flag_never_change(call, supplier, body):
    response = call("PUT", f"/api/users/{supplier.owner.id}", body)
    assert (response.status_code, response.json["message"]) == (400, "The owner can't be given another role or deactivated.")


def test_the_owner_can_rename_themselves(call, supplier):
    assert call("PUT", f"/api/users/{supplier.owner.id}", {"displayName": "Asha V."}).json["displayName"] == "Asha V."


def test_no_one_else_can_be_made_an_owner(call, supplier):
    packer = make_user(supplier, Role.PACKER)
    response = call("PUT", f"/api/users/{packer.id}", {"displayName": "Ravi", "role": "owner"})
    assert (response.status_code, response.json["message"]) == (
        400, "A business has one owner. Choose Manager, Packer, Receptionist, Accountant or Salesman.",
    )


def test_an_unknown_role_lists_the_choices(call, supplier):
    packer = make_user(supplier, Role.PACKER)
    response = call("PUT", f"/api/users/{packer.id}", {"displayName": "Ravi", "role": "Boss"})
    assert (response.status_code, response.json["message"]) == (
        400, "Choose Manager, Packer, Receptionist, Accountant or Salesman.",
    )


@pytest.mark.parametrize("method, suffix, body", [
    ("PUT", "", {"displayName": "X"}),
    ("POST", "/reset-password", {"newPassword": "NewSecret1"}),
])
def test_another_suppliers_user_is_not_found(call, other_supplier, method, suffix, body):
    theirs = make_user(other_supplier)
    response = call(method, f"/api/users/{theirs.id}{suffix}", body)
    assert (response.status_code, response.json["message"]) == (404, "User not found.")


# -- resetting a password --------------------------------------------------------------------------


def test_the_owner_sets_a_new_password_and_the_users_sessions_end(call, supplier, client):
    packer = make_user(supplier, Role.PACKER, password=PASSWORD)
    start_session(packer)
    db.session.commit()

    response = call("POST", f"/api/users/{packer.id}/reset-password", {"newPassword": "NewSecret1"})

    assert response.status_code == 204
    assert [s.revoked_reason for s in sessions_of(packer)] == [REVOKED_PASSWORD_RESET]
    assert client.post("/api/auth/login", json={"email": packer.email, "password": PASSWORD}).status_code == 401
    assert client.post("/api/auth/login", json={"email": packer.email, "password": "NewSecret1"}).status_code == 200


def test_a_reset_password_follows_the_password_rule(call, supplier):
    packer = make_user(supplier)
    response = call("POST", f"/api/users/{packer.id}/reset-password", {"newPassword": "weak"})
    assert response.status_code == 400


# -- only the owner --------------------------------------------------------------------------------


@pytest.mark.parametrize("role", Role.STAFF)
def test_staff_cant_manage_users(call, supplier, role):
    response = call("GET", "/api/users", as_=make_user(supplier, role))
    assert response.status_code == 403
