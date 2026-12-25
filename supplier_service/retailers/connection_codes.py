"""One-time connection codes: how a supplier lets one retailer connect.

- The supplier generates a code on its Profile page and gives it to one retailer, who enters it on the Retailer
  Portal's Connect Supplier page. The retailer service redeems it (retailer-service connections/service.py): it marks
  the code used in the transaction that creates the connection, so a code connects one retailer, once.
- At most one live code per supplier: generating another replaces the supplier's unused one, which stops working at
  once.
- A code works for TTL (24 hours) after it was generated.
- Codes are 6 random digits (000000 to 999999), easy to read out and type. The code alone identifies its supplier, so:
  - Two codes that are neither used nor replaced never share digits. The partial unique index
    uq_supplier_connection_codes_open_code enforces it, so two suppliers generating at the same moment can't both get
    the same digits.
  - Digits are issued again only REUSE_AFTER (30 days) after they were last issued. A million values would run out if
    they were never reused, and a retailer who types a month-old code isn't connected to a stranger.
  - The retailer service reads the newest row with the digits typed. Used, replaced and expired rows are kept.
- Six digits can be guessed, so the retailer service refuses a retailer's codes for a while after too many wrong ones
  (retailer-service connections/service.py).

The supplier code (suppliers.supplier_code) stays the supplier's public ID on orders and invoices, and no longer
connects anyone.
"""

import secrets
from datetime import datetime, timedelta

from sqlalchemy import exists, select, update
from sqlalchemy.exc import IntegrityError

from supplier_service.auth.models import Supplier
from supplier_service.common.base_model import naive_utcnow
from supplier_service.common.http import iso_timestamp
from supplier_service.extensions.database import db
from supplier_service.retailers.models import SupplierConnectionCode

DIGITS = 6
TTL = timedelta(hours=24)
REUSE_AFTER = timedelta(days=30)
# Tries at the insert when another supplier took the same digits between our check and our insert: once is already
# about a one-in-a-million chance.
_INSERT_TRIES = 3


def live_code(supplier_id: int) -> SupplierConnectionCode | None:
    """The supplier's code that still works: not used, not replaced, not expired. None when it has none."""
    return db.session.scalar(
        select(SupplierConnectionCode).where(_live(supplier_id, naive_utcnow())).order_by(SupplierConnectionCode.id.desc())
    )


def generate(supplier_id: int) -> SupplierConnectionCode:
    """A new code for the supplier, committed. Its unused codes, live or expired, are replaced and stop working."""
    tries = 0
    while True:
        now = naive_utcnow()
        # Two generates at once (a double click) would otherwise each replace the old code and leave two live ones.
        db.session.execute(select(Supplier.id).where(Supplier.id == supplier_id).with_for_update())
        # Expired ones too: an unused code holds its digits under the unique index until it is used or replaced.
        db.session.execute(update(SupplierConnectionCode).where(_open(supplier_id)).values(replaced_at=now))
        code = SupplierConnectionCode(supplier_id=supplier_id, code=_free_code(now), created_at=now, expires_at=now + TTL)
        db.session.add(code)
        try:
            db.session.commit()
            return code
        except IntegrityError:
            # Another supplier's code took the same digits after _free_code looked. Start again; the rollback undid
            # the replace above too.
            db.session.rollback()
            tries += 1
            if tries == _INSERT_TRIES:
                raise


def code_json(code: SupplierConnectionCode | None) -> dict:
    """The API's view of a live code; both values are null when the supplier has none."""
    return {
        "code": code.code if code else None,
        "expiresAtUtc": iso_timestamp(code.expires_at) if code else None,
    }


def _open(supplier_id: int):
    """The supplier's codes that are neither used nor replaced, expired or not."""
    return (
        (SupplierConnectionCode.supplier_id == supplier_id)
        & SupplierConnectionCode.used_at.is_(None)
        & SupplierConnectionCode.replaced_at.is_(None)
    )


def _live(supplier_id: int, now: datetime):
    return _open(supplier_id) & (SupplierConnectionCode.expires_at > now)


def _free_code(now: datetime) -> str:
    """Random digits no code holds: none issued in the last REUSE_AFTER, and none still open (an old, expired code
    whose supplier never generated another)."""
    while True:
        code = new_code()
        taken = exists().where(
            SupplierConnectionCode.code == code,
            (SupplierConnectionCode.created_at > now - REUSE_AFTER)
            | (SupplierConnectionCode.used_at.is_(None) & SupplierConnectionCode.replaced_at.is_(None)),
        )
        if not db.session.scalar(select(taken)):
            return code


def new_code() -> str:
    return f"{secrets.randbelow(10 ** DIGITS):0{DIGITS}d}"
