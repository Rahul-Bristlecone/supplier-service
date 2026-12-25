"""supplier_service/retailers/connection_codes.py and its endpoints: the one-time codes a retailer connects with."""

import re
from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from supplier_service.common.base_model import naive_utcnow
from supplier_service.extensions.database import db
from supplier_service.retailers import connection_codes
from supplier_service.retailers.connection_codes import REUSE_AFTER, TTL, generate, live_code, new_code
from supplier_service.retailers.models import SupplierConnectionCode

from .factories import reloaded

URL = "/api/retailers/connection-code"
CODE = re.compile(r"^[0-9]{6}$")


def _digits(*codes):
    """A stand-in for new_code() or _free_code(now) that returns these, in order."""
    candidates = iter(codes)
    return lambda *_: next(candidates)


# -- the codes -------------------------------------------------------------------------------------


def test_a_code_is_six_random_digits():
    codes = [new_code() for _ in range(200)]

    assert all(CODE.match(code) for code in codes)
    assert len(set(codes)) > 190  # random: a repeat or two among 200 of a million is possible, more is not


def test_a_new_code_is_live_for_a_day(supplier):
    before = naive_utcnow()
    code = generate(supplier.id)

    assert live_code(supplier.id) == code
    assert TTL == timedelta(hours=24)
    assert before + TTL <= code.expires_at <= naive_utcnow() + TTL
    assert (code.used_at, code.replaced_at) == (None, None)


def test_generating_another_replaces_the_unused_code(supplier):
    first = generate(supplier.id)
    second = generate(supplier.id)

    assert live_code(supplier.id) == second
    assert first.code != second.code
    assert reloaded(first).replaced_at is not None


def test_a_used_code_is_not_live_and_is_kept_as_used(supplier):
    code = generate(supplier.id)
    code.used_at, code.used_by_retailer_id = naive_utcnow(), 7  # what the retailer service does when connecting
    db.session.commit()

    assert live_code(supplier.id) is None
    generate(supplier.id)
    assert reloaded(code).replaced_at is None  # used, not replaced


def test_an_expired_code_is_not_live(supplier):
    code = generate(supplier.id)
    code.expires_at = naive_utcnow() - timedelta(seconds=1)
    db.session.commit()

    assert live_code(supplier.id) is None


def test_generating_replaces_an_expired_unused_code_too(supplier):
    expired = generate(supplier.id)
    expired.expires_at = naive_utcnow() - timedelta(seconds=1)
    db.session.commit()

    generate(supplier.id)

    assert reloaded(expired).replaced_at is not None  # its digits are free again after REUSE_AFTER


def test_each_supplier_has_its_own_code(supplier, other_supplier):
    mine = generate(supplier.id)
    theirs = generate(other_supplier.id)

    assert (live_code(supplier.id), live_code(other_supplier.id)) == (mine, theirs)
    assert reloaded(mine).replaced_at is None


def test_digits_issued_recently_are_not_issued_again(supplier, other_supplier, monkeypatch):
    monkeypatch.setattr(connection_codes, "new_code", _digits("111111", "222222", "111111", "222222", "333333"))
    generate(supplier.id)  # 111111
    generate(supplier.id)  # 222222; 111111 is replaced, but was issued a moment ago

    assert generate(other_supplier.id).code == "333333"


def test_digits_are_issued_again_once_their_code_is_old_and_closed(supplier, other_supplier, monkeypatch):
    monkeypatch.setattr(connection_codes, "new_code", _digits("111111", "222222", "111111"))
    old = generate(supplier.id)
    generate(supplier.id)  # replaces 111111
    old = reloaded(old)
    old.created_at -= REUSE_AFTER
    db.session.commit()

    again = generate(other_supplier.id)

    assert again.code == "111111"
    assert REUSE_AFTER == timedelta(days=30)


def test_an_old_code_still_open_keeps_its_digits(supplier, other_supplier, monkeypatch):
    # Expired long ago, but neither used nor replaced: the supplier never generated another.
    monkeypatch.setattr(connection_codes, "new_code", _digits("111111", "111111", "222222"))
    old = generate(supplier.id)
    old.created_at -= REUSE_AFTER
    old.expires_at -= REUSE_AFTER
    db.session.commit()

    assert generate(other_supplier.id).code == "222222"


def test_two_open_codes_cannot_share_digits(supplier, other_supplier):
    taken = generate(supplier.id).code
    now = naive_utcnow()
    db.session.add(SupplierConnectionCode(supplier_id=other_supplier.id, code=taken, created_at=now, expires_at=now))

    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()


def test_digits_another_supplier_took_at_the_same_moment_are_tried_again(supplier, other_supplier, monkeypatch):
    monkeypatch.setattr(connection_codes, "new_code", _digits("111111", "222222"))
    previous, theirs = generate(supplier.id), generate(other_supplier.id)
    # Both suppliers' checks passed 222222 before either inserted: the unique index refuses this insert.
    monkeypatch.setattr(connection_codes, "_free_code", _digits("222222", "333333"))

    code = generate(supplier.id)

    assert code.code == "333333"
    assert live_code(supplier.id) == code
    assert reloaded(previous).replaced_at is not None
    assert live_code(other_supplier.id) == theirs


def test_generating_gives_up_when_the_digits_keep_being_taken(supplier, other_supplier, monkeypatch):
    taken = generate(other_supplier.id).code
    monkeypatch.setattr(connection_codes, "_free_code", lambda now: taken)

    with pytest.raises(IntegrityError):
        generate(supplier.id)
    assert live_code(supplier.id) is None


# -- the endpoints ---------------------------------------------------------------------------------


def test_no_code_until_one_is_generated(call):
    response = call("GET", URL)

    assert (response.status_code, response.json) == (200, {"code": None, "expiresAtUtc": None})


def test_generate_returns_the_new_code_and_get_shows_it_again(call):
    generated = call("POST", URL)
    shown = call("GET", URL)

    assert generated.status_code == 201
    assert CODE.match(generated.json["code"])
    assert generated.json["expiresAtUtc"].endswith("Z")
    assert shown.json == generated.json


def test_generating_again_gives_a_different_code(call):
    first = call("POST", URL).json["code"]
    second = call("POST", URL).json["code"]

    assert first != second
    assert call("GET", URL).json["code"] == second


def test_a_supplier_sees_only_its_own_code(call, other_supplier):
    call("POST", URL, as_=other_supplier)

    assert call("GET", URL).json["code"] is None


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_the_code_needs_a_signed_in_supplier(call, method):
    assert call(method, URL, signed_in=False).status_code == 401
