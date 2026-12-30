from datetime import datetime, timezone
from functools import wraps

import jwt
from flask import current_app, g, request
from sqlalchemy.orm import joinedload

from supplier_service.auth.models import Supplier, SupplierUser
from supplier_service.common.errors import ApiError
from supplier_service.extensions.database import db

SESSION_EXPIRED = "Your session has expired. Please sign in again."
_ALGORITHM = "HS256"


def issue_token(user: SupplierUser, session_id: str | None = None) -> tuple[str, datetime]:
    """An access token for one of a supplier's users. "sub" is the supplier (every query is scoped to it) and "uid"
    the user. `session_id` is the sign-in it belongs to (auth/sessions.py); it's carried as "sid" so requests can tell
    their own session from the user's others. Access tokens aren't checked against the session, so signing out or
    revoking a session doesn't stop them before they expire."""
    issued = datetime.now(timezone.utc)
    expires = issued + current_app.config["JWT_EXPIRES"]
    claims = {
        "sub": str(user.supplier_id),
        "uid": str(user.id),
        "email": user.email,
        "supplierCode": user.supplier.supplier_code,
        "iat": issued,
        "exp": expires,
    }
    if session_id is not None:
        claims["sid"] = session_id
    return jwt.encode(claims, current_app.config["JWT_SECRET_KEY"], algorithm=_ALGORITHM), expires


def require_supplier() -> None:
    """Authenticates the bearer token and loads the supplier and the user into g. Usable as a before_request hook.

    401 when the token is invalid or expired, the supplier or the user is gone, deactivated or deleted (Delete My
    Data), or the user no longer belongs to the supplier. The user (and so the role) is read here on every request. A
    token from before users existed has no "uid": it was the supplier's only account, now its owner.
    """
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise ApiError(401, SESSION_EXPIRED)
    try:
        claims = jwt.decode(
            token, current_app.config["JWT_SECRET_KEY"], algorithms=[_ALGORITHM], options={"require": ["exp", "sub"]}
        )
        supplier_id = int(claims["sub"])
        user_id = int(claims["uid"]) if "uid" in claims else None
    except (jwt.PyJWTError, ValueError, TypeError):
        raise ApiError(401, SESSION_EXPIRED) from None
    if user_id is not None:
        # Every request needs both rows: one query, the supplier (and a Salesman's circle) joined to the user.
        user = db.session.get(
            SupplierUser, user_id, options=[joinedload(SupplierUser.supplier), joinedload(SupplierUser.circle)]
        )
        supplier = user.supplier if user is not None and user.supplier_id == supplier_id else None
    else:
        supplier = db.session.get(Supplier, supplier_id)
        user = supplier.owner if supplier is not None else None
    if supplier is None or not supplier.is_active or supplier.deleted_at is not None:
        raise ApiError(401, SESSION_EXPIRED)
    if user is None or user.supplier_id != supplier.id or not user.is_active or user.deleted_at is not None:
        raise ApiError(401, SESSION_EXPIRED)
    from supplier_service.billing import enforce
    enforce(supplier)
    g.supplier = supplier
    g.user = user
    g.session_id = claims.get("sid")  # None for tokens issued before sessions existed


def auth_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        require_supplier()
        return view(*args, **kwargs)

    return wrapper


def current_supplier() -> Supplier:
    return g.supplier


def current_user() -> SupplierUser:
    """The signed-in user (the supplier's owner or one of its staff)."""
    return g.user


def current_session_id() -> str | None:
    """The public id of the sign-in the request's access token came from."""
    return g.session_id
