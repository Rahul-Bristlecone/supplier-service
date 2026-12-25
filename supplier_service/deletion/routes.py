from typing import Annotated

from flask import Blueprint
from pydantic import BeforeValidator, Field

from supplier_service.common.http import RequestSchema, parse_body
from supplier_service.common.security import auth_required, current_supplier, current_user
from supplier_service.deletion import service

bp = Blueprint("deletion", __name__, url_prefix="/api")


def _entered(value: object) -> str:
    """The password as typed (not trimmed: spaces may be part of it). Runs before pydantic's own checks (and on a
    missing field, as None), so every unusable value gets the one message."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(service.PASSWORD_REQUIRED)
    return value


class DeleteMyDataRequest(RequestSchema):
    password: Annotated[str, BeforeValidator(_entered)] = Field(default=None, validate_default=True)


@bp.post("/supplier/profile/delete")
@auth_required
def delete_my_data():
    """Delete My Data (the Profile page), for the Owner only, confirmed with their own password: it closes the business
    (service.py has what goes and what stays). 204; the token sent is refused from the next request. 403 forbidden for
    any other role, before the body is read; 400 with no password or a wrong one. Either way nothing changes."""
    service.require_owner(current_user())
    body = parse_body(DeleteMyDataRequest)
    service.delete_my_data(current_supplier().id, current_user().id, body.password)
    return "", 204
