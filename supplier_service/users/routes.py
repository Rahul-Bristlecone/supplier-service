"""The owner's user management: api/users. users/service.py has the rules."""

from flask import Blueprint
from pydantic import Field, field_validator

from supplier_service.auth.roles import Permission, check
from supplier_service.auth.schemas import _email, _password
from supplier_service.common.http import RequestSchema, Text, parse_body
from supplier_service.common.security import current_supplier, require_supplier
from supplier_service.users import service

bp = Blueprint("users", __name__, url_prefix="/api")


@bp.before_request
def _owner_only() -> None:
    require_supplier()
    check(Permission.USERS_MANAGE)


class CreateUserRequest(RequestSchema):
    display_name: Text = Field(min_length=1, max_length=255)
    email: Text = Field(min_length=1, max_length=255)
    role: str | None = None
    password: str = Field(min_length=1, max_length=128)
    circle_id: int | None = None  # a Salesman's circle; required for one

    _check_email = field_validator("email")(_email)
    _check_password = field_validator("password")(_password)


class UpdateUserRequest(RequestSchema):
    display_name: Text = Field(min_length=1, max_length=255)
    role: str | None = None
    is_active: bool | None = None
    circle_id: int | None = None  # a Salesman's circle; left out, they keep theirs


class ResetUserPasswordRequest(RequestSchema):
    new_password: str = Field(min_length=1, max_length=128)

    _check_password = field_validator("new_password")(_password)


@bp.get("/users")
def list_users():
    return service.list_users(current_supplier().id)


@bp.post("/users")
def create_user():
    body = parse_body(CreateUserRequest)
    return service.create_user(
        current_supplier().id, body.display_name, body.email, body.role, body.password, body.circle_id
    ), 201


@bp.put("/users/<int:user_id>")
def update_user(user_id: int):
    body = parse_body(UpdateUserRequest)
    return service.update_user(
        current_supplier().id, user_id, body.display_name, body.role, body.is_active, body.circle_id
    )


@bp.post("/users/<int:user_id>/reset-password")
def reset_password(user_id: int):
    body = parse_body(ResetUserPasswordRequest)
    service.reset_password(current_supplier().id, user_id, body.new_password)
    return "", 204
