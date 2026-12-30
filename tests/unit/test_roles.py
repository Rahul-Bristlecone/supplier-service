"""auth/roles.py: which role may call which route.

Every route the service has is listed in ROUTES, with the permission it needs (None: any signed-in user; OWNER: the
Owner alone, checked in the route itself), or in PUBLIC. A new route fails test_every_route_is_listed until someone
decides who may call it.
"""

import os
import re
from pathlib import Path

import pytest

from supplier_service.auth.roles import ALLOWED, NOT_ALLOWED, Permission, Role, allows, parse_role
from supplier_service.deletion.service import OWNER_ONLY as DELETE_OWNER_ONLY
from supplier_service.export.service import OWNER_ONLY as EXPORT_OWNER_ONLY

from .factories import make_user

P = Permission
# Export My Data and Delete My Data: no Permission (the matrix is the client's too), but the Owner's alone; every other
# role gets 403 forbidden with the route's own message.
OWNER = "Owner only"
OWNER_ONLY_MESSAGES = {
    ("GET", "/api/supplier/profile/export"): EXPORT_OWNER_ONLY,
    ("POST", "/api/supplier/profile/delete"): DELETE_OWNER_ONLY,
}

ROUTES: dict[tuple[str, str], str | None] = {
    ("GET", "/api/billing"): None,
    ("GET", "/api/auth/me"): None,
    ("POST", "/api/auth/change-password"): None,
    ("GET", "/api/supplier/profile"): None,
    ("GET", "/api/supplier/profile/logo"): None,
    ("GET", "/api/supplier/profile/upi"): P.PROFILE_EDIT,
    ("POST", "/api/supplier/profile/upi/read"): P.PROFILE_EDIT,
    ("PUT", "/api/supplier/profile/upi"): P.PROFILE_EDIT,
    ("DELETE", "/api/supplier/profile/upi"): P.PROFILE_EDIT,
    ("PUT", "/api/supplier/profile/logo"): P.PROFILE_EDIT,
    ("DELETE", "/api/supplier/profile/logo"): P.PROFILE_EDIT,
    ("PUT", "/api/supplier/profile"): P.PROFILE_EDIT,
    ("GET", "/api/supplier/profile/export"): OWNER,  # test_profile_export.py
    ("POST", "/api/supplier/profile/delete"): OWNER,  # it closes the business (test_delete_my_data.py)
    ("GET", "/api/dashboard"): P.ORDERS_VIEW,
    ("GET", "/api/categories"): P.CATALOGUE_VIEW,
    ("GET", "/api/categories/all"): P.CATALOGUE_VIEW,
    ("POST", "/api/categories"): P.CATALOGUE_EDIT,
    ("PUT", "/api/categories/<int:category_id>"): P.CATALOGUE_EDIT,
    ("POST", "/api/categories/<int:category_id>/deactivate"): P.CATALOGUE_EDIT,
    ("GET", "/api/products"): P.CATALOGUE_VIEW,
    ("GET", "/api/products/all"): P.CATALOGUE_VIEW,
    ("POST", "/api/products"): P.CATALOGUE_EDIT,
    ("PUT", "/api/products/<int:product_id>"): P.CATALOGUE_EDIT,
    ("POST", "/api/products/<int:product_id>/deactivate"): P.CATALOGUE_EDIT,
    ("POST", "/api/products/<int:product_id>/image"): P.CATALOGUE_EDIT,
    ("DELETE", "/api/products/<int:product_id>/image"): P.CATALOGUE_EDIT,
    ("GET", "/api/inventory"): P.STOCK_VIEW,
    ("GET", "/api/inventory/summary"): P.STOCK_VIEW,
    ("GET", "/api/inventory/<int:product_id>/lots"): P.STOCK_VIEW,
    ("GET", "/api/inventory/<int:product_id>/history"): P.STOCK_VIEW,
    ("POST", "/api/inventory/<int:product_id>/adjust"): P.STOCK_ADJUST,
    ("POST", "/api/inventory/<int:product_id>/receive"): P.STOCK_ADJUST,
    ("POST", "/api/inventory/<int:product_id>/pack"): P.STOCK_ADJUST,
    ("POST", "/api/inventory/<int:product_id>/unpack"): P.STOCK_ADJUST,
    ("GET", "/api/pricegroups"): P.PRICES_VIEW,
    ("GET", "/api/pricegroups/matrix"): P.PRICES_VIEW,
    ("GET", "/api/pricegroups/<int:group_id>/prices"): P.PRICES_VIEW,
    ("POST", "/api/pricegroups"): P.PRICES_EDIT,
    ("PUT", "/api/pricegroups/<int:group_id>"): P.PRICES_EDIT,
    ("POST", "/api/pricegroups/<int:group_id>/deactivate"): P.PRICES_EDIT,
    ("PUT", "/api/pricegroups/<int:group_id>/prices/<int:product_id>"): P.PRICES_EDIT,
    ("DELETE", "/api/pricegroups/<int:group_id>/prices/<int:product_id>"): P.PRICES_EDIT,
    ("GET", "/api/retailers"): P.RETAILERS_VIEW,
    ("PUT", "/api/retailers/<int:retailer_id>/price-group"): P.RETAILERS_MANAGE,
    ("PUT", "/api/retailers/<int:retailer_id>/gst"): P.RETAILERS_MANAGE,
    ("PUT", "/api/retailers/<int:retailer_id>/area"): P.RETAILERS_MANAGE,
    ("POST", "/api/retailers/<int:retailer_id>/block"): P.RETAILERS_MANAGE,
    ("POST", "/api/retailers/<int:retailer_id>/activate"): P.RETAILERS_MANAGE,
    ("GET", "/api/retailers/connection-code"): P.CONNECTION_CODES,
    ("POST", "/api/retailers/connection-code"): P.CONNECTION_CODES,
    ("GET", "/api/orders"): P.ORDERS_VIEW,
    ("GET", "/api/orders/queue"): P.ORDERS_VIEW,
    ("GET", "/api/orders/<int:order_id>"): P.ORDERS_VIEW,
    ("GET", "/api/orders/<int:order_id>/product-lookup"): P.ORDERS_EDIT,
    ("GET", "/api/orders/<int:order_id>/product-search"): P.ORDERS_EDIT,
    ("PUT", "/api/orders/<int:order_id>/invoiced-quantities"): P.ORDERS_EDIT,
    ("POST", "/api/orders/<int:order_id>/reject"): P.ORDERS_REJECT,
    ("GET", "/api/invoices"): None,  # a Packer gets only the invoices they packed
    ("GET", "/api/invoices/to-pack"): P.INVOICES_PACK,
    ("GET", "/api/invoices/<int:invoice_id>"): None,  # a Packer: theirs and those to pack (404 otherwise)
    ("POST", "/api/invoices/to-pack/next"): P.INVOICES_PACK,
    ("POST", "/api/invoices/<int:invoice_id>/packing/start"): P.INVOICES_PACK,
    ("POST", "/api/invoices/<int:invoice_id>/packing/stop"): P.INVOICES_PACK,  # someone else's: PACKING_MANAGE too
    ("POST", "/api/invoices/<int:invoice_id>/packing/take-over"): P.PACKING_MANAGE,
    ("POST", "/api/invoices/<int:invoice_id>/packing/finish"): P.INVOICES_PACK,
    ("POST", "/api/invoices"): P.INVOICES_SEND,
    ("POST", "/api/invoices/<int:invoice_id>/cancel"): P.INVOICES_SEND,
    ("GET", "/api/ledger/invoice-products"): P.INVOICES_SEND,
    ("GET", "/api/ledger/invoice-packers"): P.INVOICES_SEND,
    ("POST", "/api/ledger/accounts/<int:account_id>/invoices"): P.INVOICES_SEND,
    ("GET", "/api/ledger/accounts"): P.LEDGER_VIEW,
    ("GET", "/api/ledger/accounts/all"): P.LEDGER_VIEW,
    ("GET", "/api/ledger/products"): P.LEDGER_VIEW,
    ("GET", "/api/ledger/summary"): P.LEDGER_VIEW,
    ("GET", "/api/ledger/daybook"): P.LEDGER_VIEW,
    ("GET", "/api/ledger/accounts/<int:account_id>/statement"): P.LEDGER_VIEW,
    ("GET", "/api/ledger/accounts/<int:account_id>/payments"): P.LEDGER_VIEW,
    ("POST", "/api/ledger/accounts"): P.LEDGER_EDIT,
    ("PUT", "/api/ledger/accounts/<int:account_id>"): P.LEDGER_EDIT,
    ("POST", "/api/ledger/accounts/<int:account_id>/link"): P.LEDGER_EDIT,
    ("PUT", "/api/ledger/accounts/<int:account_id>/customization"): P.LEDGER_EDIT,
    ("POST", "/api/ledger/accounts/<int:account_id>/entries"): P.LEDGER_PAYMENT,  # anything but a payment: LEDGER_EDIT
    ("POST", "/api/ledger/entries/<int:entry_id>/void"): P.LEDGER_EDIT,
    ("PUT", "/api/ledger/entries/<int:entry_id>"): P.LEDGER_EDIT,
    # Send to Packer: who creates offline invoices chooses who packs them (test_send_to_packer.py).
    ("POST", "/api/invoices/<int:invoice_id>/send-to-packer"): P.INVOICES_SEND,
    # Notes about retailers: whoever sees the ledger, on the retailers they see there (test_notes.py).
    ("GET", "/api/notes"): P.LEDGER_VIEW,
    ("POST", "/api/notes"): P.LEDGER_VIEW,
    ("PUT", "/api/notes/<int:note_id>"): P.LEDGER_VIEW,
    ("DELETE", "/api/notes/<int:note_id>"): P.LEDGER_VIEW,
    # Notifications: everyone, each seeing the rows their role allows (test_notifications.py).
    ("GET", "/api/notifications"): None,
    ("POST", "/api/notifications/read"): None,
    ("POST", "/api/notifications/clear"): None,
    ("GET", "/api/circles"): None,  # a Salesman: only their circle
    ("GET", "/api/circles/states"): None,
    ("POST", "/api/circles"): P.CIRCLES_EDIT,
    ("PUT", "/api/circles/<int:circle_id>"): P.CIRCLES_EDIT,
    ("DELETE", "/api/circles/<int:circle_id>"): P.CIRCLES_EDIT,
    ("GET", "/api/users"): P.USERS_MANAGE,
    ("POST", "/api/users"): P.USERS_MANAGE,
    ("PUT", "/api/users/<int:user_id>"): P.USERS_MANAGE,
    ("POST", "/api/users/<int:user_id>/reset-password"): P.USERS_MANAGE,
}

# No token needed.
PUBLIC = {
    ("POST", "/api/auth/login"), ("POST", "/api/auth/logout"), ("POST", "/api/auth/refresh"),
    ("POST", "/api/auth/register"), ("POST", "/api/auth/verify-email"), ("POST", "/api/auth/verify-email/resend"),
    ("POST", "/api/auth/password-reset/request"), ("POST", "/api/auth/password-reset/confirm"),
    ("GET", "/media/products/<filename>"), ("GET", "/health"),
}


def test_every_route_is_listed(shared_app):
    routes = {
        (method, rule.rule)
        for rule in shared_app.url_map.iter_rules() if rule.endpoint != "static"
        for method in rule.methods - {"HEAD", "OPTIONS"}
    }
    assert routes - PUBLIC == set(ROUTES)


def test_the_matrix_is_the_agreed_one():
    # The table agreed for this release (docs/supplier/USER-GUIDE.md shows it to users).
    O, M, Pk, R, A, S = Role.OWNER, Role.MANAGER, Role.PACKER, Role.RECEPTIONIST, Role.ACCOUNTANT, Role.SALESMAN
    assert ALLOWED == {
        P.CATALOGUE_VIEW: {O, M, Pk, R, A},
        P.CATALOGUE_EDIT: {O, M},
        P.STOCK_VIEW: {O, M, R, A},
        P.STOCK_ADJUST: {O, M},
        P.PRICES_VIEW: {O, M, A},
        P.PRICES_EDIT: {O, M},
        P.RETAILERS_VIEW: {O, M, R, A},
        P.RETAILERS_MANAGE: {O, M},
        P.ORDERS_VIEW: {O, M, R, A},
        P.ORDERS_EDIT: {O, M},
        P.ORDERS_REJECT: {O, M},
        P.INVOICES_VIEW: {O, M, R, A},
        P.INVOICES_SEND: {O, M, A},
        P.INVOICES_PACK: {O, M, Pk},
        P.PACKING_MANAGE: {O, M},
        P.LEDGER_VIEW: {O, M, R, A, S},
        P.LEDGER_EDIT: {O, M, R, A},
        P.LEDGER_PAYMENT: {O, M, R, A, S},
        P.SALESMAN_PAYMENTS: {O, M},
        P.CIRCLES_EDIT: {O, M},
        P.CONNECTION_CODES: {O},
        P.PROFILE_EDIT: {O},
        P.USERS_MANAGE: {O},
    }
    assert all(allows(O, permission) for permission in ALLOWED)


def test_the_desktop_client_hides_by_the_same_table():
    """The Supplier portal's Models/UserModels.cs (this repository's src/Portals/Supplier) has the same matrix."""
    client = Path(os.environ.get(
        "SUPPLIER_CLIENT_DIR", Path(__file__).resolve().parents[3] / "src" / "Portals" / "Supplier"
    )) / "Models" / "UserModels.cs"
    if not client.is_file():
        pytest.skip(f"The Supplier portal isn't checked out at {client.parents[1]} (set SUPPLIER_CLIENT_DIR)")
    source = client.read_text(encoding="utf-8")
    names = dict(re.findall(r'Permission\.(\w+) => "([\w.]+)"', source))
    rows = re.findall(r"\[Permission\.(\w+)\] = \[([^\]]*)\]", source)

    client_table = {names[permission]: {role.strip().removeprefix("Roles.") for role in roles.split(",")}
                    for permission, roles in rows}

    assert client_table == {permission: set(roles) for permission, roles in ALLOWED.items()}


@pytest.mark.parametrize("role", Role.ALL)
@pytest.mark.parametrize("method, rule", sorted(ROUTES), ids=lambda value: value if isinstance(value, str) else None)
def test_each_role_is_refused_exactly_what_it_may_not_do(call, supplier, role, method, rule):
    user = supplier.owner if role == Role.OWNER else make_user(supplier, role)
    url = re.sub(r"<int:\w+>", "999999", rule)

    response = call(method, url, {} if method in ("POST", "PUT") else None, as_=user)

    permission = ROUTES[(method, rule)]
    if permission == OWNER:
        refused, message = role != Role.OWNER, OWNER_ONLY_MESSAGES[(method, rule)]
    else:
        refused, message = permission is not None and not allows(role, permission), NOT_ALLOWED
    # An allowed call may still fail (the ids don't exist, the body is empty), but never with 403.
    assert (response.status_code == 403) == refused, response.json
    if refused:
        assert response.json == {"message": message, "code": "forbidden"}


@pytest.mark.parametrize("text, expected", [
    ("Packer", Role.PACKER), (" packer ", Role.PACKER), ("ACCOUNTANT", Role.ACCOUNTANT), ("Boss", None), (None, None),
])
def test_roles_are_read_in_any_case(text, expected):
    assert parse_role(text) == expected


def test_an_unknown_permission_is_a_programming_error():
    from supplier_service.auth.roles import requires

    with pytest.raises(ValueError):
        requires("everything")
