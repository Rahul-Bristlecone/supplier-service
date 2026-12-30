from flask import Blueprint, Response
from sqlalchemy import select

from supplier_service.auth import email_codes, upi
from supplier_service.auth.email_codes import email_not_sent, invalid_code, too_many_requests
from supplier_service.auth.logo import SHAPE as LOGO_SHAPE
from supplier_service.auth.models import Supplier, SupplierSession, SupplierUser
from supplier_service.auth.roles import Permission, Role, requires
from supplier_service.auth.schemas import (
    BUSINESS_NAME_LOCKED,
    DUPLICATE_EMAIL,
    ChangePasswordRequest,
    EmailRequest,
    LoginRequest,
    LogoRequest,
    ProfileRequest,
    RefreshRequest,
    RegisterRequest,
    ResetPasswordRequest,
    VerifyEmailRequest,
    profile_json,
    user_json,
)
from supplier_service.auth.sessions import (
    REVOKED_PASSWORD_CHANGE,
    REVOKED_PASSWORD_RESET,
    end_session,
    refresh_session,
    refresh_token,
    revoke_other_sessions,
    start_session,
)
from supplier_service.common.base_model import naive_utcnow
from supplier_service.common.errors import ApiError
from supplier_service.common.http import iso_timestamp, parse_body
from supplier_service.common.security import (
    auth_required, current_session_id, current_supplier, current_user, issue_token,
)
from supplier_service.extensions.database import db
from supplier_service.pricing.models import STANDARD_GROUP, PriceGroup

bp = Blueprint("auth", __name__, url_prefix="/api")

# Sign-in with the right password before the email is verified (403 email_not_verified), by what happened to the code.
NOT_VERIFIED_CODE_SENT = "Verify your email address to finish registering. We've sent a code to {email}."
NOT_VERIFIED_SEND_FAILED = "Verify your email address to finish registering. Use Resend Code to get a code."
NOT_VERIFIED_CODE_PENDING = "Verify your email address to finish registering. Enter the code we sent to {email}."
ALREADY_VERIFIED = "This email address is already verified. Sign in to continue."
USER_DEACTIVATED = "Your account has been deactivated. Ask the owner of your business."


@bp.get("/billing")
@auth_required
def billing_status():
    from supplier_service.billing import status

    return status(current_supplier(), current_user().role == "Owner"), 200, {"Cache-Control": "no-store"}


@bp.post("/auth/login")
def login():
    """Any of a supplier's users, by their own email and password."""
    body = parse_body(LoginRequest)
    user = _user_by_email(body.email)
    if user is None or not user.check_password(body.password):
        raise ApiError(401, "Invalid email or password.")
    supplier = user.supplier
    if not supplier.is_active:
        raise ApiError(403, "This supplier account has been deactivated.")
    if not user.is_active:
        raise ApiError(403, USER_DEACTIVATED, code="user_deactivated")
    if supplier.email_verified_at is None:
        # No session until the email is proven: send a code (unless one went out moments ago) for the app's verify step.
        # Only the owner exists while the registration is pending.
        if email_codes.sent_recently(user, email_codes.VERIFY):
            message = NOT_VERIFIED_CODE_PENDING
        elif email_codes.issue_and_send(user, email_codes.VERIFY):
            message = NOT_VERIFIED_CODE_SENT
        else:
            message = NOT_VERIFIED_SEND_FAILED
        raise ApiError(403, message.format(email=user.email), code="email_not_verified")
    # Serialize simultaneous first logins across devices without locking during password verification.
    first_owner_login = False
    if user.role == Role.OWNER and user.last_sign_in_at is None:
        db.session.refresh(user, attribute_names=["last_sign_in_at"], with_for_update=True)
        first_owner_login = user.last_sign_in_at is None
    user.last_sign_in_at = naive_utcnow()
    payload = _signed_in(start_session(user), first_owner_login=first_owner_login)
    db.session.commit()
    return payload


@bp.post("/auth/refresh")
def refresh():
    """A new access token and refresh token for a refresh token; the one sent stops working."""
    body = parse_body(RefreshRequest)
    payload = _signed_in(refresh_session(body.refresh_token))
    db.session.commit()
    return payload


@bp.post("/auth/logout")
def logout():
    """Ends the refresh token's session. Needs no access token, so a client whose access token expired can still
    sign out; the access token itself keeps working until it expires."""
    body = parse_body(RefreshRequest)
    end_session(body.refresh_token)
    db.session.commit()
    return "", 204


def _signed_in(session: SupplierSession, *, first_owner_login: bool = False) -> dict:
    """Login and refresh responses: the client's LoginResponse. `user` carries the role, so a client that refreshes
    learns of a role change."""
    token, expires_at = issue_token(session.user, session.public_id)
    return {
        "firstOwnerLogin": first_owner_login,
        "token": token,
        "expiresAt": iso_timestamp(expires_at),
        "refreshToken": refresh_token(session),
        "refreshTokenExpiresAt": iso_timestamp(session.expires_at),
        "supplier": profile_json(session.supplier),
        "user": user_json(session.user),
    }


@bp.post("/auth/register")
def register():
    """A new supplier and its Owner (the person registering, named after the contact person), pending until the email
    is verified (POST api/auth/verify-email), which returns the supplier code. The body must say which privacy policy
    the person accepted; their consent is kept on the supplier. Registering again with the email of a pending
    supplier's owner replaces that registration, consent included (someone who mistyped or abandoned it starts again);
    any other user's email is taken."""
    body = parse_body(RegisterRequest)
    existing = _user_by_email(body.email)
    pending = existing if existing is not None and _is_pending_owner(existing) else None
    if existing is not None and pending is None:
        raise ApiError(409, DUPLICATE_EMAIL)
    if pending is None:
        supplier = Supplier(email=body.email, supplier_code=_unique_supplier_code(body.company_name))
        owner = SupplierUser(supplier=supplier, email=body.email, role=Role.OWNER, is_active=True)
    else:
        # Its supplier code was never shown to anyone, so it follows the new company name. Codes sent for the old
        # registration go too.
        owner = pending
        supplier = owner.supplier
        supplier.supplier_code = _unique_supplier_code(body.company_name, exclude=supplier)
        email_codes.discard_codes(owner)
    body.apply_to(supplier)
    supplier.logo = body.logo.data if body.logo is not None else None
    supplier.logo_content_type = body.logo.content_type if body.logo is not None else None
    body.apply_consent_to(supplier, accepted_at=naive_utcnow())
    owner.display_name = body.contact_person
    owner.set_password(body.password)
    if pending is None:
        db.session.add_all([supplier, owner])
        db.session.flush()
        # Every supplier starts with the Standard price group, which retailers use until assigned another.
        db.session.add(PriceGroup(
            supplier_id=supplier.id, group_name=STANDARD_GROUP, description="Default prices for every retailer",
            is_default=True,
        ))
    db.session.commit()
    sent = email_codes.issue_and_send(owner, email_codes.VERIFY)
    return {"email": supplier.email, "verificationEmailSent": sent}, 201


def _is_pending_owner(user: SupplierUser) -> bool:
    return user.role == Role.OWNER and user.supplier.email_verified_at is None


def _unique_supplier_code(company_name: str, exclude: Supplier | None = None) -> str:
    # generate_supplier_code() yields one code per 4-letter prefix per day; suffix same-day repeats.
    # `exclude`: a supplier whose own code doesn't count as taken (a pending registration being replaced).
    base = Supplier.generate_supplier_code(company_name)
    query = select(Supplier.supplier_code).where(Supplier.supplier_code.like(f"{base}%"))
    if exclude is not None:
        query = query.where(Supplier.id != exclude.id)
    taken = set(db.session.scalars(query))
    if base not in taken:
        return base
    suffix = 2
    while f"{base}-{suffix}" in taken:
        suffix += 1
    return f"{base}-{suffix}"


@bp.post("/auth/verify-email")
def verify_email():
    """Proves the email with the code sent at registration (or sign-in). Returns the supplier code; doesn't sign in."""
    body = parse_body(VerifyEmailRequest)
    user = _user_by_email(body.email)
    if user is None or user.role != Role.OWNER:
        raise invalid_code()
    supplier = user.supplier
    if supplier.email_verified_at is not None:
        raise ApiError(409, ALREADY_VERIFIED, code="already_verified")
    if not email_codes.check_code(user, email_codes.VERIFY, body.code):
        raise invalid_code()
    supplier.email_verified_at = naive_utcnow()
    supplier.billing_started_at = supplier.email_verified_at
    db.session.commit()
    return {"email": supplier.email, "supplierCode": supplier.supplier_code}


@bp.post("/auth/verify-email/resend")
def resend_verification():
    """A new verification code. 204 without sending for an unknown or already verified email, so the answer doesn't
    say which emails are registered."""
    body = parse_body(EmailRequest)
    user = _user_by_email(body.email)
    if user is not None and _is_pending_owner(user):
        _send_code(user, email_codes.VERIFY)
    return "", 204


@bp.post("/auth/password-reset/request")
def request_password_reset():
    """Emails a password reset code to any of a supplier's users, owner or staff. 204 without sending for an unknown
    email, a deactivated user or a deactivated supplier."""
    body = parse_body(EmailRequest)
    user = _user_by_email(body.email)
    if user is not None and _can_reset(user):
        _send_code(user, email_codes.RESET)
    return "", 204


def _send_code(user: SupplierUser, purpose: str) -> None:
    """Emails the user a new code for `purpose`: 429 within the resend cooldown, 503 when the email can't be sent."""
    if email_codes.sent_recently(user, purpose):
        raise too_many_requests()
    if not email_codes.issue_and_send(user, purpose):
        raise email_not_sent()


@bp.post("/auth/password-reset/confirm")
def confirm_password_reset():
    """Sets a user's new password with the emailed reset code. The code proves the mailbox, so the owner of a pending
    supplier verifies it too. Every session of the user ends; doesn't sign in."""
    body = parse_body(ResetPasswordRequest)
    user = _user_by_email(body.email)
    if user is None or not _can_reset(user):
        raise invalid_code()
    if not email_codes.check_code(user, email_codes.RESET, body.code):
        raise invalid_code()
    user.set_password(body.new_password)
    if user.supplier.email_verified_at is None:
        user.supplier.email_verified_at = naive_utcnow()
        user.supplier.billing_started_at = user.supplier.email_verified_at
        email_codes.discard_codes(user, email_codes.VERIFY)
    revoke_other_sessions(user, keep=None, reason=REVOKED_PASSWORD_RESET)
    db.session.commit()
    return "", 204


def _can_reset(user: SupplierUser) -> bool:
    return user.is_active and user.supplier.is_active


def _user_by_email(email: str) -> SupplierUser | None:
    """Emails are stored lower-cased, and every request schema lower-cases the one sent."""
    return db.session.scalar(select(SupplierUser).filter_by(email=email))


@bp.post("/auth/change-password")
@auth_required
def change_password():
    body = parse_body(ChangePasswordRequest)
    user = current_user()
    if not user.check_password(body.current_password):
        raise ApiError(400, "Current password is incorrect.")
    if body.new_password == body.current_password:
        raise ApiError(400, "New password must differ from the current password.")
    user.set_password(body.new_password)
    # The user's sign-ins elsewhere (maybe by whoever knew the old password) can't refresh any more; this one goes on.
    revoke_other_sessions(user, keep=current_session_id(), reason=REVOKED_PASSWORD_CHANGE)
    db.session.commit()
    return "", 204


@bp.get("/auth/me")
@auth_required
def me():
    """The signed-in user, with their role: the client asks after resuming a saved sign-in."""
    return user_json(current_user())


@bp.get("/supplier/profile")
@auth_required
def get_profile():
    return profile_json(current_supplier())


@bp.get("/supplier/profile/upi")
@auth_required
@requires(Permission.PROFILE_EDIT)
def get_upi():
    return upi.details(current_supplier()), 200, {"Cache-Control": "no-store"}


@bp.post("/supplier/profile/upi/read")
@auth_required
@requires(Permission.PROFILE_EDIT)
def read_upi():
    return upi.read_qr(parse_body(upi.QrUpload).data), 200, {"Cache-Control": "no-store"}


@bp.put("/supplier/profile/upi")
@auth_required
@requires(Permission.PROFILE_EDIT)
def save_upi():
    body = parse_body(upi.UpiSetup)
    supplier = current_supplier()
    supplier.upi_id, supplier.upi_merchant_name = body.upi_id, body.merchant_name
    response = upi.details(supplier)
    db.session.commit()
    return response, 200, {"Cache-Control": "no-store"}


@bp.delete("/supplier/profile/upi")
@auth_required
@requires(Permission.PROFILE_EDIT)
def remove_upi():
    supplier = current_supplier()
    supplier.upi_id = supplier.upi_merchant_name = None
    db.session.commit()
    return "", 204


@bp.get("/supplier/profile/logo")
@auth_required
def get_logo():
    """The business's logo (sent at registration or changed on the Profile page), as the image itself; 404 when
    there is none."""
    supplier = current_supplier()
    if supplier.logo is None or supplier.logo_content_type is None:
        raise ApiError(404, "This supplier has no logo.")
    return Response(supplier.logo, mimetype=supplier.logo_content_type, headers={"Cache-Control": "no-store"})


@bp.put("/supplier/profile/logo")
@auth_required
@requires(Permission.PROFILE_EDIT)
def update_logo():
    """The owner's Change Logo: replaces the logo, checked as at registration (auth/logo.py). 204."""
    body = parse_body(LogoRequest)
    if body.logo is None:
        raise ApiError(400, LOGO_SHAPE)
    supplier = current_supplier()
    supplier.logo, supplier.logo_content_type = body.logo.data, body.logo.content_type
    db.session.commit()
    return "", 204


@bp.delete("/supplier/profile/logo")
@auth_required
@requires(Permission.PROFILE_EDIT)
def delete_logo():
    """The owner's Remove Logo: the business has no logo afterwards (GET answers 404). 204, also when it had none."""
    supplier = current_supplier()
    supplier.logo = supplier.logo_content_type = None
    db.session.commit()
    return "", 204


@bp.put("/supplier/profile")
@auth_required
@requires(Permission.PROFILE_EDIT)
def update_profile():
    body = parse_body(ProfileRequest)
    supplier = current_supplier()
    if body.company_name is not None and body.company_name != supplier.company_name:
        raise ApiError(400, BUSINESS_NAME_LOCKED)
    body.apply_to(supplier)
    db.session.commit()
    return profile_json(supplier)
