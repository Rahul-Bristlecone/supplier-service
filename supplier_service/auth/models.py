import re
from datetime import datetime, timezone
from sqlalchemy import UniqueConstraint, false
from sqlalchemy.orm import deferred
from supplier_service.common.base_model import BaseModel
from supplier_service.extensions.database import db

PRIVACY_POLICY_VERSION_MAX_LENGTH = 32


class Supplier(BaseModel):
    __tablename__ = "suppliers"
    __table_args__ = (
        UniqueConstraint("email", name="uq_suppliers_email"),
        UniqueConstraint("supplier_code", name="uq_suppliers_supplier_code"),
    )
    id = db.Column(db.Integer, primary_key=True)
    supplier_code = db.Column(db.String(32), unique=True, nullable=False, index=True)
    company_name = db.Column(db.String(255), nullable=False)
    trading_currency = db.Column(db.String(3), nullable=False, default="INR", server_default="INR")
    upi_id = db.Column(db.String(129))
    upi_merchant_name = db.Column(db.String(30))
    contact_person = db.Column(db.String(255), nullable=False)
    email = db.Column(db.String(255), nullable=False, unique=True, index=True)
    phone = db.Column(db.String(50), nullable=False)
    address = db.Column(db.Text, nullable=False)
    state = db.Column(db.String(120), nullable=False)
    city = db.Column(db.String(120), nullable=False)
    country = db.Column(db.String(120), nullable=False)
    postal_code = db.Column(db.String(30), nullable=False)
    gst_number = db.Column(db.String(50), nullable=True)
    # Deactivates the whole business: none of its users can sign in. (A user's own is_active is SupplierUser's.)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    # When the supplier proved the email address with a code (auth/email_codes.py); NULL while the registration is
    # pending, which keeps the supplier from signing in and out of the retailers' directory. Naive UTC.
    billing_started_at = db.Column(db.DateTime(timezone=True), nullable=True)
    email_verified_at = db.Column(db.DateTime, nullable=True)
    # The business logo uploaded at registration (auth/logo.py), or both NULL. Deferred: every authenticated request
    # loads the supplier, and only GET /api/supplier/profile/logo needs the bytes.
    logo = deferred(db.Column(db.LargeBinary, nullable=True))
    logo_content_type = db.Column(db.String(20), nullable=True)  # image/png or image/jpeg
    # The consent given at registration (migration 0026): the version of the GodaamPe Privacy Policy the owner accepted
    # (e.g. "2026-11-23"), when (naive UTC), and whether they asked for promotional offers and new product launches.
    # NULL, NULL and false for suppliers registered before registration asked. No response includes them, except the
    # owner's own data export (export/service.py).
    privacy_policy_version = db.Column(db.String(PRIVACY_POLICY_VERSION_MAX_LENGTH), nullable=True)
    privacy_policy_accepted_at = db.Column(db.DateTime, nullable=True)
    marketing_opt_in = db.Column(db.Boolean, nullable=False, default=False, server_default=false())
    # When the owner closed the business with Delete My Data (deletion/service.py, migration 0027), naive UTC; NULL
    # while it trades. A closed supplier is deactivated, keeps only what its tax records name it by (code, company
    # name, GST number, address), and is in neither of the retailer service's views.
    deleted_at = db.Column(db.DateTime, nullable=True)

    # The user who registered the business (auth/roles.py). Every supplier has exactly one.
    owner = db.relationship(
        "SupplierUser",
        primaryjoin="and_(Supplier.id == SupplierUser.supplier_id, SupplierUser.role == 'Owner')",
        uselist=False, viewonly=True,
    )

    @staticmethod
    def generate_supplier_code(company_name: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9]", "", (company_name or "").strip()).upper()
        prefix = cleaned[:4].ljust(4, "X") if cleaned else "GDP"
        today = datetime.now(timezone.utc).strftime("%Y%m%d")
        return f"GDP-{prefix}-{today}"


class SupplierUser(BaseModel):
    """Someone who signs in to a supplier's portal: its Owner (who registered the business) or a member of staff the
    owner added. auth/roles.py has the roles and what each may do; users/service.py how the owner manages them.

    Emails are unique across all suppliers' users and stored lower-cased. The business's own email (suppliers.email,
    shown to retailers) is the owner's at registration.
    """

    __tablename__ = "supplier_users"
    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id", ondelete="CASCADE"), nullable=False, index=True)
    email = db.Column(db.String(255), nullable=False, unique=True)
    display_name = db.Column(db.String(255), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False)  # one of roles.Role.ALL
    # False: the user can't sign in, and their sessions have ended. The owner is always active, until the business
    # is closed.
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    last_sign_in_at = db.Column(db.DateTime, nullable=True)  # naive UTC
    # When the user deleted their data (deletion/service.py, migration 0027), naive UTC. The row stays, because
    # past records point at it, as "Former user" with an email that can't be real and no usable password; the
    # Users page leaves it out and it can't be changed again.
    deleted_at = db.Column(db.DateTime, nullable=True)
    # A Salesman's circle: the only retailers whose ledger they see (auth/roles.py:ledger_circle). The owner sets it on
    # the Users page; null for every other role. A circle can't be deleted while a user has it (circles/service.py).
    circle_id = db.Column(db.Integer, db.ForeignKey("circles.id"), nullable=True, index=True)
    # The user's read marker on the Notifications page (notifications/service.py, migration 0037), naive UTC: the
    # notifications after it are unread. NULL until they first open the page, meaning since they were added
    # (created_at). It only moves forward.
    notifications_read_at = db.Column(db.DateTime, nullable=True)
    # The user's cleared marker (Clear All on the Notifications page, migration 0043), naive UTC: only the notifications
    # after it are listed. NULL: nothing cleared. It only moves forward, and takes the read marker with it.
    notifications_cleared_at = db.Column(db.DateTime, nullable=True)

    supplier = db.relationship(Supplier)
    circle = db.relationship("Circle")

    def set_password(self, password: str) -> None:
        from werkzeug.security import generate_password_hash
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        from werkzeug.security import check_password_hash
        return check_password_hash(self.password_hash, password)


class SupplierSession(BaseModel):
    """One user's sign-in. Its refresh token changes on every refresh; auth/sessions.py has the rules.

    No token is stored: tokens are signed, and this row only says which generation is the current one.
    Timestamps are naive UTC, like the rest of the schema.
    """

    __tablename__ = "supplier_sessions"
    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("supplier_users.id", ondelete="CASCADE"), nullable=False, index=True)
    # Names the session inside its tokens. Random rather than the row id, so ids can't be enumerated.
    public_id = db.Column(db.String(32), nullable=False, unique=True)
    # Bumped by every refresh; only the token for the current generation can be refreshed.
    generation = db.Column(db.Integer, nullable=False, default=0)
    token_issued_at = db.Column(db.DateTime, nullable=False)  # when the current generation was issued
    expires_at = db.Column(db.DateTime, nullable=False)  # when the current refresh token stops working
    revoked_at = db.Column(db.DateTime, nullable=True)
    revoked_reason = db.Column(db.String(20), nullable=True)  # one of sessions.REVOKED_*

    supplier = db.relationship(Supplier)
    user = db.relationship(SupplierUser)


class SupplierEmailCode(db.Model):
    """The live code emailed to a user for one purpose (verify the business's email: the owner; reset the password:
    anyone); at most one per purpose. auth/email_codes.py has the rules. The code itself isn't stored, only an HMAC.

    Timestamps are naive UTC, like the rest of the schema. created_at is when the code was sent, which the resend
    cooldown is measured from; a newer code for the same purpose replaces the row's values.
    """

    __tablename__ = "supplier_email_codes"
    __table_args__ = (
        UniqueConstraint("user_id", "purpose", name="uq_supplier_email_codes_user_id_purpose"),
    )
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("supplier_users.id", ondelete="CASCADE"), nullable=False)
    purpose = db.Column(db.String(16), nullable=False)  # one of email_codes.VERIFY, email_codes.RESET
    code_hash = db.Column(db.String(64), nullable=False)
    attempts = db.Column(db.Integer, nullable=False, default=0, server_default="0")  # wrong guesses so far
    expires_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False)
