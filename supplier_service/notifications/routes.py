"""GET api/notifications, POST api/notifications/read and POST api/notifications/clear, for every signed-in user:
each sees the rows their role allows (service.py), so a Packer or a Salesman gets an empty list."""

from datetime import datetime, timezone
from typing import Annotated

from flask import Blueprint, jsonify
from pydantic import BeforeValidator, Field

from supplier_service.common.http import RequestSchema, parse_body
from supplier_service.common.security import current_user, require_supplier
from supplier_service.notifications import service
from supplier_service.notifications.expiry import check_expiry
from supplier_service.auth.roles import Permission, allows

bp = Blueprint("notifications", __name__, url_prefix="/api")
bp.before_request(require_supplier)


def _parsed(value: object) -> datetime | None:
    """An ISO-8601 time ("2026-12-07T10:15:00Z", as createdAt is written) as naive UTC; one without an offset is
    UTC. None when it isn't one."""
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
        return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed
    return None


def _instant(message: str):
    """A validator for upTo: the time, else ValueError(message). Runs before pydantic's own checks (and on a missing
    field, as None), so every unusable value gets the one message."""
    def check(value: object) -> datetime:
        parsed = _parsed(value)
        if parsed is None:
            raise ValueError(message)
        return parsed
    return check


class ReadRequest(RequestSchema):
    up_to: Annotated[datetime, BeforeValidator(_instant(service.NOT_UPDATED))] = Field(default=None, validate_default=True)


class ClearRequest(RequestSchema):
    up_to: Annotated[datetime, BeforeValidator(_instant(service.NOT_CLEARED))] = Field(default=None, validate_default=True)


@bp.get("/notifications")
def list_notifications():
    """{items: [{id, kind, title, message, createdAt, orderId, invoiceId, productId, productCode, ledgerAccountId}],
    unreadCount}, newest first."""
    user = current_user()
    if allows(user.role, Permission.STOCK_VIEW):
        check_expiry(user.supplier_id)
    response = jsonify(service.feed(user))
    response.headers["Cache-Control"] = "no-store"  # the app asks every 30 seconds: always the current list
    return response


@bp.post("/notifications/read")
def mark_read():
    """{upTo}: the createdAt of the newest notification the person has seen. 204; the read marker never goes back."""
    body = parse_body(ReadRequest)
    service.mark_read(current_user(), body.up_to)
    return "", 204


@bp.post("/notifications/clear")
def clear():
    """{upTo}: the createdAt of the newest notification the person cleared (Clear All). 204: the list then holds only
    newer ones, for this person only; the cleared marker never goes back, and what is cleared is read."""
    body = parse_body(ClearRequest)
    service.clear(current_user(), body.up_to)
    return "", 204
