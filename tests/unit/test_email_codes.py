"""auth/email_codes.py: issuing, storing and checking the emailed codes. The API tests (tests/test_email_verification.py)
cover the endpoints; these cover the rules underneath and the settings that change them."""

import hashlib
import hmac
from datetime import timedelta

import pytest
from sqlalchemy import select

from supplier_service.auth import email_codes
from supplier_service.auth.models import SupplierEmailCode
from supplier_service.extensions.database import db

from .factories import JWT_SECRET, make_supplier, make_user


@pytest.fixture
def pending(app):
    """The owner of a pending registration, who is sent the verification code."""
    return make_supplier(verified=False).owner


@pytest.fixture
def fixed_code(monkeypatch):
    monkeypatch.setattr("supplier_service.auth.email_codes.secrets.randbelow", lambda _: 123456)
    return "123456"


def stored(user, purpose=email_codes.VERIFY) -> SupplierEmailCode | None:
    db.session.expire_all()
    return db.session.scalar(select(SupplierEmailCode).filter_by(user_id=user.id, purpose=purpose))


def test_only_an_hmac_of_purpose_user_and_code_is_stored(pending, fixed_code, outbox):
    assert email_codes.issue_and_send(pending, email_codes.VERIFY) is True

    expected = hmac.new(JWT_SECRET.encode(), f"verify:{pending.id}:123456".encode(), hashlib.sha256).hexdigest()
    assert stored(pending).code_hash == expected
    assert "123456" in outbox[0]["body"]


def test_codes_are_separate_per_purpose_and_per_user(pending, fixed_code, outbox):
    other = make_supplier("Other Supplies", verified=False).owner
    email_codes.issue_and_send(pending, email_codes.VERIFY)
    email_codes.issue_and_send(other, email_codes.VERIFY)

    assert stored(pending).code_hash != stored(other).code_hash  # same digits, different user
    assert email_codes.check_code(pending, email_codes.RESET, "123456") is False  # no reset code was sent
    assert email_codes.check_code(other, email_codes.VERIFY, "123456") is True
    db.session.commit()
    assert stored(other) is None and stored(pending) is not None


def test_issuing_again_replaces_the_code_and_its_attempts(pending, monkeypatch, outbox):
    codes = iter([111111, 222222])
    monkeypatch.setattr("supplier_service.auth.email_codes.secrets.randbelow", lambda _: next(codes))
    email_codes.issue_and_send(pending, email_codes.VERIFY)
    assert email_codes.check_code(pending, email_codes.VERIFY, "999999") is False
    assert stored(pending).attempts == 1

    email_codes.issue_and_send(pending, email_codes.VERIFY)
    row = stored(pending)
    assert row.attempts == 0
    assert db.session.scalar(select(db.func.count(SupplierEmailCode.id))) == 1
    assert email_codes.check_code(pending, email_codes.VERIFY, "111111") is False
    assert email_codes.check_code(pending, email_codes.VERIFY, "222222") is True


def test_the_settings_change_lifetime_cooldown_and_attempts(app, pending, fixed_code, monkeypatch, outbox):
    monkeypatch.setitem(app.config, "EMAIL_CODE_TTL_MINUTES", 30)
    monkeypatch.setitem(app.config, "EMAIL_CODE_RESEND_SECONDS", 10)
    monkeypatch.setitem(app.config, "EMAIL_CODE_MAX_ATTEMPTS", 2)

    email_codes.issue_and_send(pending, email_codes.VERIFY)
    row = stored(pending)
    assert row.expires_at - row.created_at == timedelta(minutes=30)
    assert "It expires in 30 minutes." in outbox[0]["body"]

    assert email_codes.sent_recently(pending, email_codes.VERIFY) is True
    row.created_at -= timedelta(seconds=10)
    db.session.commit()
    assert email_codes.sent_recently(pending, email_codes.VERIFY) is False

    for _ in range(2):
        assert email_codes.check_code(pending, email_codes.VERIFY, "000000") is False
    assert email_codes.check_code(pending, email_codes.VERIFY, "123456") is False  # used up after 2


def test_nothing_sent_means_no_cooldown(pending):
    assert email_codes.sent_recently(pending, email_codes.VERIFY) is False
    assert email_codes.sent_recently(pending, email_codes.RESET) is False


def test_a_failed_send_takes_the_replaced_code_with_it(app, pending, monkeypatch, outbox):
    email_codes.issue_and_send(pending, email_codes.VERIFY)
    monkeypatch.setattr(email_codes, "send_email", lambda *args: False)

    assert email_codes.issue_and_send(pending, email_codes.VERIFY) is False
    assert stored(pending) is None


def test_discarding_codes(pending, outbox):
    email_codes.issue_and_send(pending, email_codes.VERIFY)
    email_codes.issue_and_send(pending, email_codes.RESET)

    email_codes.discard_codes(pending, email_codes.RESET)
    db.session.commit()
    assert (stored(pending, email_codes.VERIFY) is not None, stored(pending, email_codes.RESET)) == (True, None)

    email_codes.discard_codes(pending)
    db.session.commit()
    assert stored(pending, email_codes.VERIFY) is None


def test_the_email_greets_the_user_by_name(pending, fixed_code, outbox):
    email_codes.issue_and_send(pending, email_codes.RESET)
    [email] = outbox
    assert email["to"] == pending.email
    assert email["subject"] == "Your Supplier Portal password reset code"
    assert email["body"].startswith("Hello Asha Verma,\n\nYour Supplier Portal password reset code is 123456.\n")


def test_a_staff_members_code_goes_to_them_by_their_own_name(supplier, fixed_code, outbox):
    packer = make_user(supplier, name="Ravi Kumar")
    email_codes.issue_and_send(packer, email_codes.RESET)
    [email] = outbox
    assert email["to"] == packer.email
    assert email["body"].startswith("Hello Ravi Kumar,\n")
    assert stored(packer, email_codes.RESET) is not None and stored(supplier.owner, email_codes.RESET) is None
