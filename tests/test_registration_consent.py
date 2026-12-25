"""Registration's consent: the GodaamPe Privacy Policy accepted in the app (required) and the promotional offers tick
box (optional), kept on the supplier and shown only in the owner's Export My Data. auth/schemas.py RegisterRequest,
auth/routes.py register, migration 0026."""

import json
from datetime import datetime

import pytest
from sqlalchemy import func, select

from conftest import PASSWORD, outbox, registration, verify_email
from supplier_service.auth.models import Supplier, SupplierEmailCode, SupplierUser
from supplier_service.common.base_model import naive_utcnow
from supplier_service.extensions.database import db
from supplier_service.pricing.models import PriceGroup

EMAIL = "acme@example.com"
REFUSED_POLICY = {"message": "Accept the privacy policy to register."}
REFUSED_OPT_IN = {"message": "marketingOptIn must be true or false."}


def post_registration(client, body: dict):
    return client.post("/api/auth/register", json=body)


def without_version(**fields) -> dict:
    body = registration(**fields)
    del body["privacyPolicyVersion"]
    return body


def supplier_row(email=EMAIL) -> Supplier:
    db.session.expire_all()  # requests commit in their own sessions
    return db.session.scalar(select(Supplier).filter_by(email=email))


def consent(supplier: Supplier) -> tuple:
    return supplier.privacy_policy_version, supplier.privacy_policy_accepted_at, supplier.marketing_opt_in


def assert_nothing_registered(app) -> None:
    for model in (Supplier, SupplierUser, PriceGroup, SupplierEmailCode):
        assert db.session.scalar(select(func.count()).select_from(model)) == 0, model.__name__
    assert outbox(app) == []


@pytest.fixture
def clock(monkeypatch):
    """Registration's clock: set clock.now to the time the next registration is accepted at."""
    class Clock:
        now = datetime(2026, 11, 23, 9, 30)

    monkeypatch.setattr("supplier_service.auth.routes.naive_utcnow", lambda: Clock.now)
    return Clock


# -- recorded ---------------------------------------------------------------------------------------------------------


def test_registering_records_the_policy_accepted_and_when(app, client):
    before = naive_utcnow()
    r = post_registration(client, registration(privacyPolicyVersion="  2026-11-23 ", marketingOptIn=True))
    after = naive_utcnow()

    assert (r.status_code, r.json) == (201, {"email": EMAIL, "verificationEmailSent": True})  # the response as before
    version, accepted_at, opt_in = consent(supplier_row())
    assert (version, opt_in) == ("2026-11-23", True)
    assert accepted_at.tzinfo is None and before <= accepted_at <= after  # the service's clock, naive UTC


def test_the_accepted_time_is_registrations_clock(app, client, clock):
    assert post_registration(client, registration()).status_code == 201
    assert supplier_row().privacy_policy_accepted_at == datetime(2026, 11, 23, 9, 30)


@pytest.mark.parametrize("extra", [{}, {"marketingOptIn": False}], ids=["omitted", "false"])
def test_marketing_is_off_unless_ticked(app, client, extra):
    assert post_registration(client, registration(**extra)).status_code == 201
    assert supplier_row().marketing_opt_in is False


# -- refused, before anything is saved or sent ------------------------------------------------------------------------


@pytest.mark.parametrize("body", [
    pytest.param(without_version(), id="missing"),
    pytest.param(registration(privacyPolicyVersion=None), id="null"),
    pytest.param(registration(privacyPolicyVersion=""), id="empty"),
    pytest.param(registration(privacyPolicyVersion="   "), id="blank"),
    pytest.param(registration(privacyPolicyVersion=20261123), id="number"),
    pytest.param(registration(privacyPolicyVersion=True), id="boolean"),
    pytest.param(registration(privacyPolicyVersion="v" * 33), id="33 characters"),
    pytest.param(without_version(marketingOptIn=True), id="missing, opted in"),
])
def test_registration_without_the_policy_accepted_is_refused(app, client, body):
    r = post_registration(client, body)
    assert (r.status_code, r.json) == (400, REFUSED_POLICY)
    assert_nothing_registered(app)


@pytest.mark.parametrize("opt_in", ["yes", 1, "true", 0, None])
def test_a_marketing_opt_in_that_isnt_true_or_false_is_refused(app, client, opt_in):
    r = post_registration(client, registration(marketingOptIn=opt_in))
    assert (r.status_code, r.json) == (400, REFUSED_OPT_IN)
    assert_nothing_registered(app)


def test_a_32_character_version_is_accepted(app, client):
    assert post_registration(client, registration(privacyPolicyVersion="v" * 32)).status_code == 201
    assert supplier_row().privacy_policy_version == "v" * 32


# -- registering again ------------------------------------------------------------------------------------------------


def test_registering_again_replaces_a_pending_registrations_consent(app, client, clock):
    post_registration(client, registration(privacyPolicyVersion="2026-11-01", marketingOptIn=True))
    clock.now = datetime(2026, 11, 24, 18, 5)

    r = post_registration(client, registration(privacyPolicyVersion="2026-11-23"))

    assert r.status_code == 201
    assert consent(supplier_row()) == ("2026-11-23", datetime(2026, 11, 24, 18, 5), False)
    assert db.session.scalar(select(func.count(Supplier.id))) == 1  # the same row, updated


def test_a_refused_registration_leaves_a_pending_one_as_it_was(app, client):
    post_registration(client, registration(marketingOptIn=True))
    first, sent = consent(supplier_row()), len(outbox(app))

    for body in (without_version(company="Zenith Supplies"), registration(company="Zenith Supplies", marketingOptIn=1)):
        assert post_registration(client, body).status_code == 400

    supplier = supplier_row()
    assert (consent(supplier), supplier.company_name) == (first, "Acme Traders")
    assert len(outbox(app)) == sent


def test_a_verified_supplier_keeps_its_consent(app, client):
    post_registration(client, registration(marketingOptIn=True))
    verify_email(client, EMAIL)
    first = consent(supplier_row())

    r = post_registration(client, registration(privacyPolicyVersion="2026-12-01"))

    assert r.status_code == 409
    assert consent(supplier_row()) == first


# -- private ----------------------------------------------------------------------------------------------------------


def test_the_consent_is_in_no_response(app, client):
    version = "policy-v7"
    responses = [post_registration(client, registration(privacyPolicyVersion=version, marketingOptIn=True)).json,
                 verify_email(client, EMAIL)]
    signed_in = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json
    headers = {"Authorization": f"Bearer {signed_in['token']}"}
    profile = client.get("/api/supplier/profile", headers=headers).json
    responses += [
        signed_in,
        profile,
        client.put("/api/supplier/profile", json=profile, headers=headers).json,
        client.get("/api/auth/me", headers=headers).json,
        client.post("/api/auth/refresh", json={"refreshToken": signed_in["refreshToken"]}).json,
        client.post("/api/users", json={"displayName": "Ravi Kumar", "email": "ravi@acme.example", "role": "Packer",
                                         "password": "Packer123"}, headers=headers).json,
        client.get("/api/users", headers=headers).json,
    ]

    sent = json.dumps(responses).lower()
    for word in ("privacy", "policy", "marketing", "consent", "optin", version):
        assert word not in sent
    assert consent(supplier_row())[0] == version  # kept all the same; adding staff didn't change it
