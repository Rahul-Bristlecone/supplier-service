"""Staff accounts end to end: the owner adds them, they sign in with their own email, and their role decides what the
API lets them do. tests/unit/test_users.py and test_roles.py cover the rules in detail."""

from conftest import PASSWORD, PRIVACY_POLICY_VERSION, emailed_code, login, outbox, register
from supplier_service.auth.models import Supplier
from supplier_service.extensions.database import db

STAFF_PASSWORD = "Packer123"


def add_user(owner, email="ravi@acme.example", role="Packer", name="Ravi Kumar") -> dict:
    r = owner.post("/api/users", {"displayName": name, "email": email, "role": role, "password": STAFF_PASSWORD})
    assert r.status_code == 201, r.json
    return r.json


def test_a_staff_member_signs_in_to_the_owners_business(api, client):
    add_user(api)

    r = client.post("/api/auth/login", json={"email": "RAVI@acme.example", "password": STAFF_PASSWORD})

    assert r.status_code == 200, r.json
    assert r.json["supplier"]["id"] == api.supplier["id"]
    assert (r.json["user"]["displayName"], r.json["user"]["role"]) == ("Ravi Kumar", "Packer")
    packer = login(client, "ravi@acme.example", STAFF_PASSWORD)
    assert packer.get("/api/auth/me").json["email"] == "ravi@acme.example"
    assert packer.get("/api/invoices/to-pack").status_code == 200
    assert packer.get("/api/orders").status_code == 403
    assert packer.get("/api/retailers").status_code == 403


def test_refreshing_returns_the_user_with_their_current_role(api, client):
    user = add_user(api)
    signed_in = client.post("/api/auth/login", json={"email": "ravi@acme.example", "password": STAFF_PASSWORD}).json
    api.put(f"/api/users/{user['id']}", {"displayName": "Ravi Kumar", "role": "Accountant"})

    refreshed = client.post("/api/auth/refresh", json={"refreshToken": signed_in["refreshToken"]})

    assert refreshed.status_code == 200
    assert refreshed.json["user"]["role"] == "Accountant"


def test_staff_see_the_profile_but_only_the_owner_edits_it(api, client):
    add_user(api, role="Manager")
    manager = login(client, "ravi@acme.example", STAFF_PASSWORD)
    profile = manager.get("/api/supplier/profile").json

    edited = manager.put("/api/supplier/profile", {**profile, "city": "Mumbai"})

    assert profile["companyName"] == "Acme Traders"
    assert edited.status_code == 403
    assert api.put("/api/supplier/profile", {**profile, "city": "Mumbai"}).status_code == 200


def test_a_staff_member_resets_a_forgotten_password_by_email(app, api, client):
    add_user(api)

    assert client.post("/api/auth/password-reset/request", json={"email": "ravi@acme.example"}).status_code == 204
    code = emailed_code(app, "ravi@acme.example")
    confirmed = client.post("/api/auth/password-reset/confirm",
                            json={"email": "ravi@acme.example", "code": code, "newPassword": "Fresh1234"})

    assert confirmed.status_code == 204
    assert outbox(app)[-1]["body"].startswith("Hello Ravi Kumar,")
    login(client, "ravi@acme.example", "Fresh1234")
    login(client)  # the owner's password is untouched


def test_changing_a_staff_password_leaves_the_owner_signed_in(api, client):
    add_user(api)
    owner_session = client.post("/api/auth/login", json={"email": "acme@example.com", "password": PASSWORD}).json
    packer = login(client, "ravi@acme.example", STAFF_PASSWORD)

    changed = packer.post("/api/auth/change-password", {"currentPassword": STAFF_PASSWORD, "newPassword": "Packer456"})

    assert changed.status_code == 204
    assert client.post("/api/auth/refresh", json={"refreshToken": owner_session["refreshToken"]}).status_code == 200


def test_only_an_owner_verifies_the_business_email(app, api, client):
    add_user(api)
    sent = len(outbox(app))

    resend = client.post("/api/auth/verify-email/resend", json={"email": "ravi@acme.example"})
    verify = client.post("/api/auth/verify-email", json={"email": "ravi@acme.example", "code": "123456"})

    assert resend.status_code == 204 and len(outbox(app)) == sent  # nothing to verify, nothing sent
    assert (verify.status_code, verify.json["code"]) == (400, "invalid_code")


def test_a_staff_members_email_cant_register_a_business(api, client):
    add_user(api)
    r = client.post("/api/auth/register", json={
        "companyName": "Ravi Traders", "contactPerson": "Ravi", "email": "ravi@acme.example", "password": PASSWORD,
        "phone": "+91 98765 43210", "address": "1 Road", "city": "Pune", "state": "Maharashtra", "country": "India",
        "postalCode": "411001", "tradingCurrency": "INR", "privacyPolicyVersion": PRIVACY_POLICY_VERSION,
    })
    assert (r.status_code, r.json["message"]) == (409, "An account with this email already exists.")


def test_a_deactivated_business_stops_its_staff_too(app, api, client):
    add_user(api)
    with app.app_context():
        db.session.get(Supplier, api.supplier["id"]).is_active = False
        db.session.commit()

    r = client.post("/api/auth/login", json={"email": "ravi@acme.example", "password": STAFF_PASSWORD})

    assert (r.status_code, r.json["message"]) == (403, "This supplier account has been deactivated.")


def test_registering_makes_the_contact_person_the_owner(client):
    register(client, email="new@example.com", company="New Traders")
    owner = login(client, "new@example.com")

    [user] = owner.get("/api/users").json

    assert (user["email"], user["displayName"], user["role"]) == ("new@example.com", "Asha Verma", "Owner")
