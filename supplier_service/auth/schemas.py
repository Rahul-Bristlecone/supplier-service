import re
from datetime import datetime
from typing import Annotated

from pydantic import BeforeValidator, Field, field_validator

from supplier_service.auth.logo import Logo, parse_logo
from supplier_service.auth.models import PRIVACY_POLICY_VERSION_MAX_LENGTH, Supplier, SupplierUser
from supplier_service.common.http import OptionalText, RequestSchema, Text, iso_timestamp

# Same rules the desktop client validates with (the Supplier portal's ViewModels/Forms/AccountForms.cs).
PASSWORD_RULE = re.compile(r"^(?=.*[a-z])(?=.*[A-Z])(?=.*\d).{8,}$")
PASSWORD_MESSAGE = "Password must be at least 8 characters and include upper-case, lower-case and a number."
PHONE_RULE = re.compile(r"^[+0-9\-\s()]{7,20}$")
GST_RULE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
POSTAL_RULE = re.compile(r"^[A-Za-z0-9\- ]{3,10}$")
EMAIL_RULE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Emails are unique across every supplier's users: registering or adding a user with one that's taken.
DUPLICATE_EMAIL = "An account with this email already exists."
# Registration's consent fields, the same in every GodaamPe service: a missing or unusable privacy policy version, and
# a marketingOptIn that isn't a JSON boolean.
PRIVACY_POLICY_REQUIRED = "Accept the privacy policy to register."
MARKETING_OPT_IN_NOT_BOOLEAN = "marketingOptIn must be true or false."


def _lower(value: str) -> str:
    return value.lower()


def _email(value: str) -> str:
    # .invalid is reserved and never receives mail (RFC 2606). Delete My Data gives deleted accounts emails there
    # (deletion/service.py), so no one may take one first.
    if not EMAIL_RULE.fullmatch(value) or value.lower().endswith(".invalid"):
        raise ValueError("Enter a valid email address.")
    return value.lower()


def _password(value: str) -> str:
    if not PASSWORD_RULE.fullmatch(value):
        raise ValueError(PASSWORD_MESSAGE)
    return value


def _privacy_policy_version(value: object) -> str:
    """The version as accepted, trimmed. Runs before pydantic's own checks (and on a missing field, as None), so every
    unusable value gets the one message instead of pydantic's wording."""
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= PRIVACY_POLICY_VERSION_MAX_LENGTH:
        raise ValueError(PRIVACY_POLICY_REQUIRED)
    return value.strip()


def _strict_boolean(value: object) -> bool:
    """Only JSON true or false: not 0/1, "true" or null, which pydantic's lax bool would accept or word its own way."""
    if not isinstance(value, bool):
        raise ValueError(MARKETING_OPT_IN_NOT_BOOLEAN)
    return value


class LoginRequest(RequestSchema):
    email: Text = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1)

    _lower_email = field_validator("email")(_lower)


class RefreshRequest(RequestSchema):
    """Body of refresh and logout. No length limit: anything that isn't a refresh token gets the same 401."""

    refresh_token: Text = Field(min_length=1)


# The company name is set when registering and never changed afterwards.
BUSINESS_NAME_LOCKED = "The business name can't be changed after registering."


class ProfileRequest(RequestSchema):
    # Optional on an update (the app sends the unchanged name back); update_profile refuses a different one.
    company_name: OptionalText = Field(default=None, max_length=255)
    contact_person: Text = Field(min_length=1, max_length=255)
    phone: Text = Field(min_length=1, max_length=50)
    address: Text = Field(min_length=1, max_length=1000)
    city: Text = Field(min_length=1, max_length=120)
    state: Text = Field(min_length=1, max_length=120)
    country: Text = Field(min_length=1, max_length=120)
    postal_code: Text = Field(min_length=1, max_length=30)
    gst_number: OptionalText = Field(default=None, max_length=50)

    @field_validator("phone")
    @classmethod
    def _phone(cls, value: str) -> str:
        if not PHONE_RULE.fullmatch(value):
            raise ValueError("Enter a valid phone number.")
        return value

    @field_validator("postal_code")
    @classmethod
    def _postal_code(cls, value: str) -> str:
        if not POSTAL_RULE.fullmatch(value):
            raise ValueError("Enter a valid postal code.")
        return value

    @field_validator("gst_number")
    @classmethod
    def _gst_number(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.upper()
        if not GST_RULE.fullmatch(value):
            raise ValueError("Enter a valid 15-character GSTIN (e.g. 27ABCDE1234F1Z5).")
        return value

    def apply_to(self, supplier: Supplier) -> None:
        """Everything but the company name, which only registration sets (RegisterRequest.apply_to)."""
        supplier.contact_person = self.contact_person
        supplier.phone = self.phone
        supplier.address = self.address
        supplier.city = self.city
        supplier.state = self.state
        supplier.country = self.country
        supplier.postal_code = self.postal_code
        supplier.gst_number = self.gst_number


TRADING_CURRENCIES = ("INR", "USD", "EUR", "GBP", "AED", "CAD", "AUD", "SGD")


class RegisterRequest(ProfileRequest):
    company_name: Text = Field(min_length=1, max_length=255)
    email: Text = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1, max_length=128)
    trading_currency: Text

    @field_validator("trading_currency")
    @classmethod
    def _currency(cls, value):
        if value not in TRADING_CURRENCIES:
            raise ValueError("Choose a supported default trading currency.")
        return value

    # Optional: {"contentType": "image/png" | "image/jpeg", "data": "<base64>"}; auth/logo.py has the rules.
    logo: Annotated[Logo | None, BeforeValidator(parse_logo)] = None
    # The privacy policy the person accepted in the app before registering (required), and the "Send me promotional
    # offers and new product launches" tick box (optional, unticked). Declared last: other fields' errors come first.
    privacy_policy_version: Annotated[str, BeforeValidator(_privacy_policy_version)] = Field(
        default=None, validate_default=True,  # so a missing version gets the consent message, not "is required"
    )
    marketing_opt_in: Annotated[bool, BeforeValidator(_strict_boolean)] = False

    _check_email = field_validator("email")(_email)
    _check_password = field_validator("password")(_password)

    def apply_to(self, supplier: Supplier) -> None:
        super().apply_to(supplier)
        supplier.company_name = self.company_name
        supplier.trading_currency = self.trading_currency

    def apply_consent_to(self, supplier: Supplier, accepted_at: datetime) -> None:
        """Records the consent on the supplier, replacing any from an earlier pending registration."""
        supplier.privacy_policy_version = self.privacy_policy_version
        supplier.privacy_policy_accepted_at = accepted_at
        supplier.marketing_opt_in = self.marketing_opt_in


class LogoRequest(RequestSchema):
    """Body of PUT api/supplier/profile/logo: the new logo, in the shape registration sends it (auth/logo.py).
    A missing or null logo is refused by the route (Remove Logo is DELETE)."""

    logo: Annotated[Logo | None, BeforeValidator(parse_logo)] = None


class ChangePasswordRequest(RequestSchema):
    current_password: str = Field(min_length=1)
    new_password: str = Field(min_length=1, max_length=128)

    _check_password = field_validator("new_password")(_password)


class EmailRequest(RequestSchema):
    """Body of verify-email/resend and password-reset/request."""

    email: Text = Field(min_length=1, max_length=255)

    _check_email = field_validator("email")(_email)


class VerifyEmailRequest(RequestSchema):
    """The email isn't format-checked and the code may be anything: either just fails to match (auth/email_codes.py)."""

    email: Text = Field(min_length=1)
    code: str = ""

    _lower_email = field_validator("email")(_lower)


class ResetPasswordRequest(RequestSchema):
    """Body of password-reset/confirm: VerifyEmailRequest plus the new password, which is declared first so that a
    weak one is the error reported, before the code is even looked at."""

    new_password: str = Field(min_length=1, max_length=128)
    email: Text = Field(min_length=1)
    code: str = ""

    _check_password = field_validator("new_password")(_password)
    _lower_email = field_validator("email")(_lower)


def profile_json(supplier: Supplier) -> dict:
    return {
        "id": supplier.id,
        "supplierCode": supplier.supplier_code,
        "tradingCurrency": supplier.trading_currency or "INR",
        "companyName": supplier.company_name,
        "contactPerson": supplier.contact_person,
        "email": supplier.email,
        "phone": supplier.phone,
        "address": supplier.address,
        "city": supplier.city,
        "state": supplier.state,
        "country": supplier.country,
        "postalCode": supplier.postal_code,
        "gstNumber": supplier.gst_number or "",
    }


def user_json(user: SupplierUser) -> dict:
    """A user as the API shows it: the login and refresh responses, GET api/auth/me, and api/users."""
    return {
        "id": user.id,
        "email": user.email,
        "displayName": user.display_name,
        "role": user.role,
        # A Salesman's circle (the ledger they see); null for every other role.
        "circleId": user.circle_id,
        "circleName": user.circle.name if user.circle_id is not None else None,
        "isActive": user.is_active,
        "createdAtUtc": iso_timestamp(user.created_at),
        "lastSignInAtUtc": iso_timestamp(user.last_sign_in_at),
    }
