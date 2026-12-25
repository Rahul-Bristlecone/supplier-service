"""Email verification and password reset through the API: register, sign in, verify-email (+ resend) and
password-reset (request, confirm). auth/routes.py, auth/email_codes.py and common/mail.py."""

import re
import smtplib
from base64 import b64encode
from datetime import timedelta
from io import BytesIO

import pytest
from PIL import Image
from sqlalchemy import select

from conftest import PASSWORD, emailed_code, outbox, register, registration
from supplier_service.auth.models import Supplier, SupplierEmailCode, SupplierSession, SupplierUser
from supplier_service.auth.schemas import PASSWORD_MESSAGE
from supplier_service.extensions.database import db

EMAIL = "acme@example.com"
NEW_PASSWORD = "Newpass@123"

INVALID_CODE = {
    "message": "The code is wrong or has expired. Check the latest email we sent, or send a new code.",
    "code": "invalid_code",
}
ALREADY_VERIFIED = {"message": "This email address is already verified. Sign in to continue.", "code": "already_verified"}
TOO_MANY_REQUESTS = {
    "message": "We sent a code less than a minute ago. Check your email, or try again in a minute.",
    "code": "too_many_requests",
}
EMAIL_NOT_SENT = {
    "message": "We couldn't send the email just now. Please try again in a few minutes.", "code": "email_not_sent",
}


def not_verified(message: str) -> dict:
    return {"message": f"Verify your email address to finish registering. {message}", "code": "email_not_verified"}


CODE_SENT = not_verified(f"We've sent a code to {EMAIL}.")
CODE_PENDING = not_verified(f"Enter the code we sent to {EMAIL}.")
SEND_FAILED = not_verified("Use Resend Code to get a code.")


# -- helpers ---------------------------------------------------------------------------------------


def post(client, path: str, body: dict):
    return client.post(f"/api/auth/{path}", json=body)


def register_pending(client, **fields):
    r = post(client, "register", registration(**fields))
    assert r.status_code == 201, r.json
    return r


def sign_in(client, password=PASSWORD, email=EMAIL):
    return post(client, "login", {"email": email, "password": password})


def verify(client, code: str, email=EMAIL):
    return post(client, "verify-email", {"email": email, "code": code})


def confirm_reset(client, code: str, password=NEW_PASSWORD, email=EMAIL):
    return post(client, "password-reset/confirm", {"email": email, "code": code, "newPassword": password})


def wrong(code: str) -> str:
    """Another six-digit code."""
    return f"{(int(code) + 1) % 1_000_000:06d}"


def supplier_row(email=EMAIL) -> Supplier:
    db.session.expire_all()  # requests commit in their own sessions
    return db.session.scalar(select(Supplier).filter_by(email=email))


def stored_codes() -> list[SupplierEmailCode]:
    db.session.expire_all()
    return list(db.session.scalars(select(SupplierEmailCode).order_by(SupplierEmailCode.id)))


def time_passes(**delta) -> None:
    """Moves every code's timestamps back, as if `delta` had gone by."""
    for row in stored_codes():
        row.created_at -= timedelta(**delta)
        row.expires_at -= timedelta(**delta)
    db.session.commit()


def break_mail(app, monkeypatch) -> None:
    """From now on every email fails: the SMTP server refuses the connection."""
    def refuse(*args, **kwargs):
        raise ConnectionRefusedError("No connection could be made because the target machine actively refused it")

    monkeypatch.setattr(smtplib, "SMTP", refuse)
    monkeypatch.setitem(app.config, "MAIL_BACKEND", "smtp")
    monkeypatch.setitem(app.config, "MAIL_SMTP_HOST", "smtp.example.invalid")


@pytest.fixture
def codes_in_order(monkeypatch):
    """Codes are issued as 111111, 222222, 333333, ... instead of at random."""
    numbers = iter(range(111111, 1_000_000, 111111))
    monkeypatch.setattr("supplier_service.auth.email_codes.secrets.randbelow", lambda _: next(numbers))


# -- registering -----------------------------------------------------------------------------------


def test_registering_leaves_the_supplier_pending_and_emails_a_code(app, client):
    r = post(client, "register", registration(email="Acme@Example.COM"))

    assert (r.status_code, r.json) == (201, {"email": EMAIL, "verificationEmailSent": True})  # no supplier code, no id
    [email] = outbox(app)
    assert email["to"] == EMAIL
    assert email["subject"] == "Your Supplier Portal verification code"
    code = re.fullmatch(r"(?s)Hello Asha Verma,\n\nYour Supplier Portal verification code is (\d{6})\.\n.*", email["body"])
    assert code, email["body"]
    assert email["body"] == (
        "Hello Asha Verma,\n"
        "\n"
        f"Your Supplier Portal verification code is {code.group(1)}.\n"
        "\n"
        "Enter it in GodaamPe to finish registering. It expires in 15 minutes.\n"
        "\n"
        "If you didn't register, you can ignore this email.\n"
        "\n"
        "GodaamPe\n"
    )
    # The same words in the HTML, under the GodaamPe logo (common/mail.py), with the code in bold.
    assert email["html_paragraphs"] == [
        "Hello Asha Verma,",
        f"Your Supplier Portal verification code is <strong>{code.group(1)}</strong>.",
        "Enter it in GodaamPe to finish registering. It expires in 15 minutes.",
        "If you didn't register, you can ignore this email.",
        "GodaamPe",
    ]
    assert supplier_row().email_verified_at is None
    [stored] = stored_codes()
    assert (stored.purpose, stored.attempts) == ("verify", 0)
    assert len(stored.code_hash) == 64 and code.group(1) not in stored.code_hash  # only a hash is kept


def test_a_failed_email_still_registers(app, client, monkeypatch):
    break_mail(app, monkeypatch)
    r = post(client, "register", registration())
    assert (r.status_code, r.json) == (201, {"email": EMAIL, "verificationEmailSent": False})
    assert supplier_row().email_verified_at is None
    assert stored_codes() == []  # nothing to enter, and no cooldown before a resend


def test_registering_again_replaces_a_pending_registration(app, client):
    png = BytesIO()
    Image.new("RGB", (8, 8), "teal").save(png, "PNG")
    register_pending(client, logo={"contentType": "image/png", "data": b64encode(png.getvalue()).decode()})
    first = supplier_row()

    r = post(client, "register", {**registration(company="Zenith Supplies"), "password": NEW_PASSWORD,
                                   "city": "Mumbai", "gstNumber": None})
    assert (r.status_code, r.json) == (201, {"email": EMAIL, "verificationEmailSent": True})

    supplier = supplier_row()
    assert supplier.id == first.id  # the same row, updated
    assert db.session.scalar(select(db.func.count(Supplier.id))) == 1
    assert (supplier.company_name, supplier.city, supplier.gst_number) == ("Zenith Supplies", "Mumbai", None)
    assert supplier.supplier_code == Supplier.generate_supplier_code("Zenith Supplies")  # follows the new name
    assert (supplier.logo, supplier.logo_content_type) == (None, None)  # sent without one this time
    assert len(stored_codes()) == 1 and len(outbox(app)) == 2

    verified = verify(client, emailed_code(app, EMAIL))
    assert verified.json == {"email": EMAIL, "supplierCode": supplier.supplier_code}
    assert sign_in(client).status_code == 401  # the first registration's password is gone
    signed_in = sign_in(client, NEW_PASSWORD)
    assert signed_in.status_code == 200
    assert signed_in.json["supplier"]["companyName"] == "Zenith Supplies"
    standard = client.get("/api/pricegroups", headers={"Authorization": f"Bearer {signed_in.json['token']}"}).json
    assert [group["name"] for group in standard] == ["Standard"]  # still exactly one


def test_registering_again_under_the_same_name_keeps_the_supplier_code(client):
    register_pending(client)
    register_pending(client)
    assert supplier_row().supplier_code == Supplier.generate_supplier_code("Acme Traders")  # not "...-2"


def test_a_verified_email_cannot_register_again(app, client):
    register(client)
    sent = len(outbox(app))
    r = post(client, "register", registration(company="Someone Else"))
    assert (r.status_code, r.json) == (409, {"message": "An account with this email already exists."})
    assert len(outbox(app)) == sent
    assert supplier_row().company_name == "Acme Traders"


# -- signing in before verifying -------------------------------------------------------------------


def test_signing_in_before_verifying_sends_a_new_code_once_the_cooldown_is_over(app, client):
    register_pending(client)
    time_passes(seconds=60)

    r = sign_in(client)
    assert (r.status_code, r.json) == (403, CODE_SENT)
    assert len(outbox(app)) == 2
    assert db.session.scalar(select(db.func.count(SupplierSession.id))) == 0  # no session

    # Within the cooldown nothing new is sent, and the code already sent still works.
    again = sign_in(client)
    assert (again.status_code, again.json) == (403, CODE_PENDING)
    assert len(outbox(app)) == 2
    assert verify(client, emailed_code(app, EMAIL)).status_code == 200
    assert sign_in(client).status_code == 200


def test_signing_in_right_after_registering_sends_nothing_new(app, client):
    register_pending(client)
    r = sign_in(client)
    assert (r.status_code, r.json) == (403, CODE_PENDING)
    assert len(outbox(app)) == 1


def test_signing_in_when_the_email_cant_be_sent_says_to_resend(app, client, monkeypatch):
    register_pending(client)
    time_passes(seconds=60)
    break_mail(app, monkeypatch)
    r = sign_in(client)
    assert (r.status_code, r.json) == (403, SEND_FAILED)
    assert stored_codes() == []


def test_the_password_is_checked_before_verification_comes_up(app, client):
    register_pending(client)
    time_passes(seconds=60)
    r = sign_in(client, password="Wrong@1234")
    assert (r.status_code, r.json) == (401, {"message": "Invalid email or password."})
    assert len(outbox(app)) == 1


def test_a_deactivated_pending_supplier_is_told_it_is_deactivated(app, client):
    register_pending(client)
    supplier = supplier_row()
    supplier.is_active = False
    db.session.commit()
    time_passes(seconds=60)
    r = sign_in(client)
    assert (r.status_code, r.json) == (403, {"message": "This supplier account has been deactivated."})
    assert len(outbox(app)) == 1


# -- verify-email ----------------------------------------------------------------------------------


def test_the_right_code_verifies_and_returns_the_supplier_code(app, client):
    register_pending(client)
    r = verify(client, emailed_code(app, EMAIL))

    supplier = supplier_row()
    assert (r.status_code, r.json) == (200, {"email": EMAIL, "supplierCode": supplier.supplier_code})  # no tokens
    assert supplier.supplier_code == Supplier.generate_supplier_code("Acme Traders")
    assert supplier.email_verified_at is not None
    assert stored_codes() == []  # a code works once

    signed_in = sign_in(client)
    assert signed_in.status_code == 200
    assert signed_in.json["supplier"]["supplierCode"] == supplier.supplier_code

    again = verify(client, "000000")
    assert (again.status_code, again.json) == (409, ALREADY_VERIFIED)


def test_the_email_and_code_are_tidied(app, client):
    register_pending(client)
    code = emailed_code(app, EMAIL)
    r = verify(client, f" {code[:3]} {code[3:]} ", email="  ACME@example.com ")
    assert r.status_code == 200, r.json


def test_a_wrong_code_counts_an_attempt(app, client):
    register_pending(client)
    code = emailed_code(app, EMAIL)

    r = verify(client, wrong(code))
    assert (r.status_code, r.json) == (400, INVALID_CODE)
    assert stored_codes()[0].attempts == 1
    assert supplier_row().email_verified_at is None
    assert verify(client, code).status_code == 200  # the right one still works


@pytest.mark.parametrize("typed", ["12345", "1234567", "abcdef", "", "12345x", "１２３４５６"])
def test_anything_but_six_digits_is_wrong_without_counting_an_attempt(app, client, typed):
    register_pending(client)
    r = verify(client, typed)
    assert (r.status_code, r.json) == (400, INVALID_CODE)
    assert stored_codes()[0].attempts == 0


def test_after_five_wrong_codes_even_the_right_one_fails(app, client):
    register_pending(client)
    code = emailed_code(app, EMAIL)
    for _ in range(5):
        assert verify(client, wrong(code)).json == INVALID_CODE
    assert stored_codes()[0].attempts == 5

    r = verify(client, code)
    assert (r.status_code, r.json) == (400, INVALID_CODE)
    assert stored_codes()[0].attempts == 5
    assert supplier_row().email_verified_at is None


def test_an_expired_code_fails(app, client):
    register_pending(client)
    code = emailed_code(app, EMAIL)
    time_passes(minutes=15)
    r = verify(client, code)
    assert (r.status_code, r.json) == (400, INVALID_CODE)
    assert stored_codes()[0].attempts == 0


def test_an_unknown_email_gets_the_same_answer(client):
    r = verify(client, "123456", email="nobody@example.com")
    assert (r.status_code, r.json) == (400, INVALID_CODE)


def test_a_new_code_replaces_the_previous_one(app, client, codes_in_order):
    register_pending(client)
    assert verify(client, "999999").status_code == 400  # one wrong guess at the first code
    time_passes(seconds=60)
    assert post(client, "verify-email/resend", {"email": EMAIL}).status_code == 204

    [stored] = stored_codes()
    assert stored.attempts == 0  # attempts start again
    assert verify(client, "111111").json == INVALID_CODE  # the first code
    assert verify(client, "222222").status_code == 200


def test_codes_are_zero_padded(app, client, monkeypatch):
    monkeypatch.setattr("supplier_service.auth.email_codes.secrets.randbelow", lambda _: 42)
    register_pending(client)
    assert emailed_code(app, EMAIL) == "000042"
    assert verify(client, "000042").status_code == 200


def test_verify_email_needs_an_email(client):
    r = post(client, "verify-email", {"code": "123456"})
    assert (r.status_code, r.json) == (400, {"message": "email is required."})


# -- verify-email/resend ---------------------------------------------------------------------------


def test_resending_waits_for_the_cooldown(app, client):
    register_pending(client)

    r = post(client, "verify-email/resend", {"email": EMAIL})
    assert (r.status_code, r.json) == (429, TOO_MANY_REQUESTS)
    assert len(outbox(app)) == 1

    time_passes(seconds=60)
    r = post(client, "verify-email/resend", {"email": "Acme@Example.com"})
    assert (r.status_code, r.data) == (204, b"")
    assert len(outbox(app)) == 2 and outbox(app)[-1]["subject"] == "Your Supplier Portal verification code"


def test_resending_to_an_unknown_or_verified_email_sends_nothing(app, client):
    assert post(client, "verify-email/resend", {"email": "nobody@example.com"}).status_code == 204
    assert outbox(app) == []

    register(client)
    sent = len(outbox(app))
    assert post(client, "verify-email/resend", {"email": EMAIL}).status_code == 204
    assert len(outbox(app)) == sent


def test_a_failed_resend_leaves_no_code_behind(app, client, monkeypatch):
    register_pending(client)
    time_passes(seconds=60)
    break_mail(app, monkeypatch)

    r = post(client, "verify-email/resend", {"email": EMAIL})
    assert (r.status_code, r.json) == (503, EMAIL_NOT_SENT)
    assert stored_codes() == []
    # ...and starts no cooldown: trying again straight away tries to send again.
    assert post(client, "verify-email/resend", {"email": EMAIL}).json == EMAIL_NOT_SENT


@pytest.mark.parametrize("path", ["verify-email/resend", "password-reset/request"])
@pytest.mark.parametrize("body, message", [
    ({}, "email is required."),
    ({"email": "   "}, "email is required."),
    ({"email": "not-an-email"}, "Enter a valid email address."),
])
def test_asking_for_a_code_needs_a_valid_email(client, path, body, message):
    r = post(client, path, body)
    assert (r.status_code, r.json) == (400, {"message": message})


# -- password reset --------------------------------------------------------------------------------


def test_resetting_the_password(app, client):
    register(client)
    sessions = [sign_in(client).json["refreshToken"] for _ in range(2)]

    r = post(client, "password-reset/request", {"email": "ACME@example.com"})
    assert (r.status_code, r.data) == (204, b"")
    email = outbox(app)[-1]
    assert (email["to"], email["subject"]) == (EMAIL, "Your Supplier Portal password reset code")
    code = emailed_code(app, EMAIL)
    assert email["body"] == (
        "Hello Asha Verma,\n"
        "\n"
        f"Your Supplier Portal password reset code is {code}.\n"
        "\n"
        "Enter it in GodaamPe to choose a new password. It expires in 15 minutes.\n"
        "\n"
        "If you didn't ask to reset your password, you can ignore this email. Your password has not changed.\n"
        "\n"
        "GodaamPe\n"
    )
    assert email["html_paragraphs"] == [
        "Hello Asha Verma,",
        f"Your Supplier Portal password reset code is <strong>{code}</strong>.",
        "Enter it in GodaamPe to choose a new password. It expires in 15 minutes.",
        "If you didn't ask to reset your password, you can ignore this email. Your password has not changed.",
        "GodaamPe",
    ]
    assert sign_in(client).status_code == 200  # asking changes nothing yet

    r = confirm_reset(client, code)
    assert (r.status_code, r.data) == (204, b"")
    db.session.expire_all()
    assert set(db.session.scalars(select(SupplierSession.revoked_reason))) == {"password_reset"}  # all three
    for refresh_token in sessions:  # every session ended, not just some
        assert client.post("/api/auth/refresh", json={"refreshToken": refresh_token}).status_code == 401
    assert sign_in(client).status_code == 401
    assert sign_in(client, NEW_PASSWORD).status_code == 200
    assert confirm_reset(client, code, password="Another@123").json == INVALID_CODE  # a code works once


def test_a_reset_request_for_an_unknown_or_deactivated_email_sends_nothing(app, client):
    assert post(client, "password-reset/request", {"email": "nobody@example.com"}).status_code == 204
    register(client)
    supplier = supplier_row()
    supplier.is_active = False
    db.session.commit()
    sent = len(outbox(app))
    assert post(client, "password-reset/request", {"email": EMAIL}).status_code == 204
    assert len(outbox(app)) == sent
    assert all(email["subject"] != "Your Supplier Portal password reset code" for email in outbox(app))


def test_reset_requests_wait_for_the_cooldown(app, client):
    register(client)
    assert post(client, "password-reset/request", {"email": EMAIL}).status_code == 204
    r = post(client, "password-reset/request", {"email": EMAIL})
    assert (r.status_code, r.json) == (429, TOO_MANY_REQUESTS)
    time_passes(seconds=60)
    assert post(client, "password-reset/request", {"email": EMAIL}).status_code == 204


def test_a_failed_reset_email_leaves_no_code_behind(app, client, monkeypatch):
    register(client)
    break_mail(app, monkeypatch)
    r = post(client, "password-reset/request", {"email": EMAIL})
    assert (r.status_code, r.json) == (503, EMAIL_NOT_SENT)
    assert stored_codes() == []


def test_the_verification_and_reset_cooldowns_are_separate(app, client):
    register_pending(client)  # a verification code just went out
    assert post(client, "password-reset/request", {"email": EMAIL}).status_code == 204


def test_a_weak_new_password_is_refused_before_the_code_is_checked(app, client):
    register(client)
    post(client, "password-reset/request", {"email": EMAIL})
    code = emailed_code(app, EMAIL)

    r = confirm_reset(client, wrong(code), password="weak")
    assert (r.status_code, r.json) == (400, {"message": PASSWORD_MESSAGE})
    assert stored_codes()[0].attempts == 0
    r = post(client, "password-reset/confirm", {"email": EMAIL, "code": code})
    assert (r.status_code, r.json) == (400, {"message": "newPassword is required."})


def test_a_wrong_reset_code_changes_nothing(app, client):
    register(client)
    signed_in = sign_in(client).json
    post(client, "password-reset/request", {"email": EMAIL})
    code = emailed_code(app, EMAIL)

    r = confirm_reset(client, wrong(code))
    assert (r.status_code, r.json) == (400, INVALID_CODE)
    assert stored_codes()[0].attempts == 1
    assert sign_in(client).status_code == 200
    assert client.post("/api/auth/refresh", json={"refreshToken": signed_in["refreshToken"]}).status_code == 200
    assert confirm_reset(client, code).status_code == 204


def test_a_reset_needs_a_reset_code(app, client):
    register_pending(client)
    verification_code = emailed_code(app, EMAIL)
    assert confirm_reset(client, verification_code).json == INVALID_CODE
    assert confirm_reset(client, "123456", email="nobody@example.com").json == INVALID_CODE


def test_a_deactivated_supplier_cannot_reset_with_a_code_sent_before(app, client):
    register(client)
    post(client, "password-reset/request", {"email": EMAIL})
    supplier = supplier_row()
    supplier.is_active = False
    db.session.commit()
    assert confirm_reset(client, emailed_code(app, EMAIL)).json == INVALID_CODE
    assert supplier_row().owner.check_password(PASSWORD)


def test_resetting_the_password_verifies_a_pending_supplier(app, client):
    register_pending(client)
    assert post(client, "password-reset/request", {"email": EMAIL}).status_code == 204

    assert confirm_reset(client, emailed_code(app, EMAIL)).status_code == 204
    assert supplier_row().email_verified_at is not None
    assert stored_codes() == []  # the verification code went too
    assert sign_in(client, NEW_PASSWORD).status_code == 200
    assert verify(client, "123456").json == ALREADY_VERIFIED

def test_the_html_escapes_the_users_name(app):
    from supplier_service.auth.email_codes import VERIFY, _email

    _, body, html_paragraphs = _email(SupplierUser(display_name="Asha <b>Verma</b> & Co"), VERIFY, "123456")

    assert body.startswith("Hello Asha <b>Verma</b> & Co,\n")  # plain text: as typed
    assert html_paragraphs[0] == "Hello Asha &lt;b&gt;Verma&lt;/b&gt; &amp; Co,"
    assert html_paragraphs[1] == "Your Supplier Portal verification code is <strong>123456</strong>."
