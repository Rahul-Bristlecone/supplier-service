"""Six-digit codes emailed to a supplier's user: to verify the business's email address after registering (the owner),
or to reset a forgotten password (anyone).

- One live code per (user, purpose): issuing another replaces it, with its attempts reset.
- Stored only as an HMAC-SHA256 under JWT_SECRET_KEY of "<purpose>:<user id>:<code>"; never logged (the log mail
  backend writes the email, code included, which is how local development reads it).
- A code lasts EMAIL_CODE_TTL_MINUTES and survives EMAIL_CODE_MAX_ATTEMPTS wrong guesses; after that it is dead even
  when right. A new one can be sent EMAIL_CODE_RESEND_SECONDS after the last (registration doesn't wait).
- A right code is deleted: it works once.

Every way a code can be wrong (none sent, expired, used up, mistyped, unknown email) gets the same answer,
invalid_code(), so the answer never tells which.
"""

import hashlib
import hmac
import re
import secrets
from datetime import timedelta
from html import escape

from flask import current_app
from sqlalchemy import delete, select

from supplier_service.auth.models import SupplierEmailCode, SupplierUser
from supplier_service.common.base_model import naive_utcnow
from supplier_service.common.errors import ApiError
from supplier_service.common.mail import send_email
from supplier_service.extensions.database import db

VERIFY = "verify"
RESET = "reset"

PRODUCT = "Supplier Portal"

_SUBJECTS = {
    VERIFY: f"Your {PRODUCT} verification code",
    RESET: f"Your {PRODUCT} password reset code",
}
# The emails' paragraphs, for the plain text and the HTML alike; the HTML shows {code} in bold.
_PARAGRAPHS = {
    VERIFY: (
        "Hello {name},",
        "Your {product} verification code is {code}.",
        "Enter it in GodaamPe to finish registering. It expires in {minutes} minutes.",
        "If you didn't register, you can ignore this email.",
        "GodaamPe",
    ),
    RESET: (
        "Hello {name},",
        "Your {product} password reset code is {code}.",
        "Enter it in GodaamPe to choose a new password. It expires in {minutes} minutes.",
        "If you didn't ask to reset your password, you can ignore this email. Your password has not changed.",
        "GodaamPe",
    ),
}

INVALID_CODE = "The code is wrong or has expired. Check the latest email we sent, or send a new code."
TOO_MANY_REQUESTS = "We sent a code less than a minute ago. Check your email, or try again in a minute."
EMAIL_NOT_SENT = "We couldn't send the email just now. Please try again in a few minutes."

_CODE = re.compile(r"[0-9]{6}")


def invalid_code() -> ApiError:
    return ApiError(400, INVALID_CODE, code="invalid_code")


def too_many_requests() -> ApiError:
    return ApiError(429, TOO_MANY_REQUESTS, code="too_many_requests")


def email_not_sent() -> ApiError:
    return ApiError(503, EMAIL_NOT_SENT, code="email_not_sent")


def sent_recently(user: SupplierUser, purpose: str) -> bool:
    """True while a code for this purpose was sent less than EMAIL_CODE_RESEND_SECONDS ago."""
    row = _code_row(user, purpose)
    cooldown = timedelta(seconds=current_app.config["EMAIL_CODE_RESEND_SECONDS"])
    return row is not None and naive_utcnow() - row.created_at < cooldown


def issue_and_send(user: SupplierUser, purpose: str) -> bool:
    """Creates or replaces the user's code for `purpose`, commits it, and emails it. Returns whether the email
    went out; when it didn't, the code is deleted again (and committed), so a failed send neither leaves a code
    behind nor starts the resend cooldown."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    now = naive_utcnow()
    row = _code_row(user, purpose)
    if row is None:
        row = SupplierEmailCode(user_id=user.id, purpose=purpose)
        db.session.add(row)
    row.code_hash = _hash(purpose, user.id, code)
    row.attempts = 0
    row.created_at = now
    row.expires_at = now + timedelta(minutes=current_app.config["EMAIL_CODE_TTL_MINUTES"])
    db.session.commit()

    subject, body, html_paragraphs = _email(user, purpose, code)
    if send_email(user.email, subject, body, html_paragraphs):
        return True
    db.session.delete(row)
    db.session.commit()
    return False


def check_code(user: SupplierUser, purpose: str, code: str) -> bool:
    """Whether `code` is the user's live code for `purpose`.

    Right: the code is deleted (in the caller's transaction, which commits it with whatever the code allowed).
    A wrong guess at a live code counts an attempt, committed here because the request is about to fail.
    Anything that isn't six digits (spaces aside) is wrong without counting an attempt.
    """
    code = "".join(code.split())
    if not _CODE.fullmatch(code):
        return False
    # Locked, so that guesses sent at the same moment take turns and each one counts.
    row = db.session.scalar(
        select(SupplierEmailCode).filter_by(user_id=user.id, purpose=purpose)
        .with_for_update().execution_options(populate_existing=True)
    )
    if row is None or row.expires_at <= naive_utcnow() or row.attempts >= current_app.config["EMAIL_CODE_MAX_ATTEMPTS"]:
        return False
    if not hmac.compare_digest(row.code_hash, _hash(purpose, user.id, code)):
        row.attempts += 1
        db.session.commit()
        return False
    db.session.delete(row)
    return True


def discard_codes(user: SupplierUser, purpose: str | None = None) -> None:
    """Deletes the user's code for `purpose` (None: all their codes), in the caller's transaction."""
    stmt = delete(SupplierEmailCode).where(SupplierEmailCode.user_id == user.id)
    if purpose is not None:
        stmt = stmt.where(SupplierEmailCode.purpose == purpose)
    db.session.execute(stmt)


def _code_row(user: SupplierUser, purpose: str) -> SupplierEmailCode | None:
    return db.session.scalar(select(SupplierEmailCode).filter_by(user_id=user.id, purpose=purpose))


def _hash(purpose: str, user_id: int, code: str) -> str:
    key = current_app.config["JWT_SECRET_KEY"].encode()
    return hmac.new(key, f"{purpose}:{user_id}:{code}".encode(), hashlib.sha256).hexdigest()


def _email(user: SupplierUser, purpose: str, code: str) -> tuple[str, str, list[str]]:
    """(subject, plain-text body, HTML paragraphs) of the email carrying `code`: the same words, with the code in bold
    and the user's name escaped in the HTML."""
    values = {
        "name": user.display_name, "product": PRODUCT, "code": code,
        "minutes": current_app.config["EMAIL_CODE_TTL_MINUTES"],
    }
    paragraphs = _PARAGRAPHS[purpose]
    body = "\n\n".join(paragraph.format(**values) for paragraph in paragraphs) + "\n"
    html_values = {key: escape(str(value)) for key, value in values.items()} | {"code": f"<strong>{code}</strong>"}
    html_paragraphs = [escape(paragraph, quote=False).format(**html_values) for paragraph in paragraphs]
    return _SUBJECTS[purpose], body, html_paragraphs
