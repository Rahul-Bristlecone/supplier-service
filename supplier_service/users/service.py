"""The owner manages the business's users (auth/roles.py has the roles).

- The owner adds staff with a name, email, role (one of Role.STAFF) and a first password the owner tells them. Staff
  don't verify their email; any user can reset a forgotten password with an emailed code (auth/routes.py).
- A Salesman also gets one of the business's circles: the retailers whose ledger they see. The owner chooses it when
  adding them and can change it later; the Salesman can't. Any other role has none: giving a Salesman another role
  clears it.
- The owner can rename a user, change a staff member's role, and deactivate or reactivate them. The owner's own role
  and active flag never change: a business has exactly one owner.
- Deactivating a user ends their sessions at once (their next request is 401, so the app returns to sign-in); a role
  change applies to their next request. The owner can also set a new password for anyone, which ends that user's
  sessions too.
- Emails are unique across every supplier's users.
- A user who deleted their data (Delete My Data, deletion/service.py) is gone from here: not listed, and 404 like
  another supplier's user. Their row stays only because past records point at it.
"""

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from supplier_service.auth.models import SupplierUser
from supplier_service.auth.roles import Role, parse_role
from supplier_service.auth.schemas import DUPLICATE_EMAIL, user_json
from supplier_service.auth.sessions import REVOKED_DEACTIVATED, REVOKED_PASSWORD_RESET, revoke_other_sessions
from supplier_service.circles.models import Circle
from supplier_service.common.errors import ApiError
from supplier_service.extensions.database import db

STAFF_ROLES = "A new user can be a Manager, Packer, Receptionist, Accountant or Salesman."
ONE_OWNER = "A business has one owner. Choose Manager, Packer, Receptionist, Accountant or Salesman."
OWNER_FIXED = "The owner can't be given another role or deactivated."
ROLE_CHOICE = "Choose Manager, Packer, Receptionist, Accountant or Salesman."
CIRCLE_REQUIRED = "Choose the circle this Salesman works."
CIRCLE_NOT_FOUND = "Circle not found."
NOT_FOUND = "User not found."


def list_users(supplier_id: int) -> list[dict]:
    """The owner first, then by name."""
    users = db.session.scalars(
        select(SupplierUser)
        .options(selectinload(SupplierUser.circle))
        .where(SupplierUser.supplier_id == supplier_id, SupplierUser.deleted_at.is_(None))
        .order_by(case((SupplierUser.role == Role.OWNER, 0), else_=1), func.lower(SupplierUser.display_name), SupplierUser.id)
    ).all()
    return [user_json(user) for user in users]


def create_user(
    supplier_id: int, display_name: str, email: str, role_text: str, password: str, circle_id: int | None = None
) -> dict:
    """circle_id: a Salesman's circle (required for one); ignored for any other role."""
    role = parse_role(role_text, Role.STAFF)
    if role is None:
        raise ApiError(400, STAFF_ROLES)
    circle_id = _checked_circle(supplier_id, role, circle_id)
    if db.session.scalar(select(SupplierUser.id).where(SupplierUser.email == email)) is not None:
        raise ApiError(409, DUPLICATE_EMAIL)
    user = SupplierUser(
        supplier_id=supplier_id, email=email, display_name=display_name, role=role, is_active=True, circle_id=circle_id
    )
    user.set_password(password)
    db.session.add(user)
    try:
        db.session.commit()
    except IntegrityError:  # the same email added at the same moment
        db.session.rollback()
        raise ApiError(409, DUPLICATE_EMAIL) from None
    return user_json(user)


def update_user(
    supplier_id: int, user_id: int, display_name: str, role_text: str | None, is_active: bool | None,
    circle_id: int | None = None,
) -> dict:
    """A missing role or is_active keeps the current one; a missing circle_id keeps a Salesman's circle."""
    user = _require_user(supplier_id, user_id)
    role = user.role
    if role_text is not None:
        role = parse_role(role_text)
        if role is None:
            raise ApiError(400, OWNER_FIXED if user.role == Role.OWNER else ROLE_CHOICE)
    active = user.is_active if is_active is None else is_active

    if user.role == Role.OWNER:
        if role != Role.OWNER or not active:
            raise ApiError(400, OWNER_FIXED)
    elif role == Role.OWNER:
        raise ApiError(400, ONE_OWNER)
    circle_id = _checked_circle(supplier_id, role, circle_id if circle_id is not None else user.circle_id)

    user.display_name = display_name
    user.role = role
    user.circle_id = circle_id
    if user.is_active and not active:
        revoke_other_sessions(user, keep=None, reason=REVOKED_DEACTIVATED)
    user.is_active = active
    db.session.commit()
    return user_json(user)


def reset_password(supplier_id: int, user_id: int, new_password: str) -> None:
    """A new password the owner tells the user; their sessions end, so they sign in again with it."""
    user = _require_user(supplier_id, user_id)
    user.set_password(new_password)
    revoke_other_sessions(user, keep=None, reason=REVOKED_PASSWORD_RESET)
    db.session.commit()


def _checked_circle(supplier_id: int, role: str, circle_id: int | None) -> int | None:
    """The circle a user with `role` keeps: a Salesman's must be one of the business's circles; others have none."""
    if role != Role.SALESMAN:
        return None
    if circle_id is None:
        raise ApiError(400, CIRCLE_REQUIRED)
    if db.session.scalar(select(Circle.id).filter_by(id=circle_id, supplier_id=supplier_id)) is None:
        raise ApiError(400, CIRCLE_NOT_FOUND)
    return circle_id


def _require_user(supplier_id: int, user_id: int) -> SupplierUser:
    user = db.session.get(SupplierUser, user_id)
    if user is None or user.supplier_id != supplier_id or user.deleted_at is not None:
        raise ApiError(404, NOT_FOUND)
    return user
