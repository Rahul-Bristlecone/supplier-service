"""Who may do what in a supplier's portal.

Every user belongs to one supplier and has one role. The Owner registered the business, can do everything, and is the
only one who manages users and edits the business profile; there is exactly one, who can't be deactivated or given
another role. The owner gives staff one of STAFF.

The role is read from the database on every request (common/security.py), so a change applies to the user's next
request. A permission is checked with `requires(...)` on a route; anything without one is open to every signed-in
user: the invoice list and an invoice (limited without INVOICES_VIEW, below), the profile, circles (the area filters
use them; a Salesman gets only theirs), and the user's own password. Export My Data and Delete My Data are the Owner's
alone, without a permission: their routes refuse every other role (export/service.py, deletion/service.py). The
desktop client hides what a role can't use, from the same table (its Models/UserModels.cs); this one is what counts.

A Packer packs: they see the invoices waiting to be packed (invoices/routes.py:invoices_to_pack), start and finish
packing one (invoices/packing.py), and see the catalogue. Without INVOICES_VIEW the invoice list holds only the
invoices they packed, and an invoice opens only while it waits to be packed (and isn't sent to another Packer) or once
they packed it. Those invoices come whole, prices and totals included, so they can print them; only who else is
packing is left out. They don't see orders, stock, price groups or the dashboard's figures.

A Salesman collects payments on a round: they see only the Ledger, and in it only the retailers of the one circle
the owner gave them (SupplierUser.circle_id, set on the Users page; they can't change it). ledger_circle() is that
circle, and ledger/routes.py limits every ledger read and write to it. They record payments (LEDGER_PAYMENT) and
nothing else: no catalogue, orders, invoices, stock or other circles. Each payment a Salesman records is told to the
roles allowed SALESMAN_PAYMENTS, the Owner and Managers (notifications/service.py); no route checks that permission.
"""

from functools import wraps

from flask import g

from supplier_service.common.errors import ApiError


class Role:
    OWNER = "Owner"
    MANAGER = "Manager"
    PACKER = "Packer"
    RECEPTIONIST = "Receptionist"
    ACCOUNTANT = "Accountant"
    SALESMAN = "Salesman"  # works one circle's ledger: SupplierUser.circle_id

    ALL = (OWNER, MANAGER, PACKER, RECEPTIONIST, ACCOUNTANT, SALESMAN)
    STAFF = (MANAGER, PACKER, RECEPTIONIST, ACCOUNTANT, SALESMAN)


class Permission:
    CATALOGUE_VIEW = "catalogue.view"  # categories and products
    CATALOGUE_EDIT = "catalogue.edit"  # add, edit, deactivate categories and products; product images
    STOCK_VIEW = "stock.view"  # stock levels, the stock summary and a product's stock history
    STOCK_ADJUST = "stock.adjust"
    PRICES_VIEW = "prices.view"  # price groups and the price grid
    PRICES_EDIT = "prices.edit"
    RETAILERS_VIEW = "retailers.view"
    RETAILERS_MANAGE = "retailers.manage"  # a retailer's price group, GST, area; block and activate
    ORDERS_VIEW = "orders.view"  # orders, the Next up queue, and the dashboard (its figures and recent orders)
    ORDERS_EDIT = "orders.edit"  # Edit Order: the quantities to invoice, product lookup
    ORDERS_REJECT = "orders.reject"
    INVOICES_VIEW = "invoices.view"  # every invoice; without it, only the ones the user packed (and those to pack)
    INVOICES_SEND = "invoices.send"
    INVOICES_PACK = "invoices.pack"  # the invoices waiting to be packed; start, stop and finish packing one
    PACKING_MANAGE = "packing.manage"  # release or take over someone else's packing (invoices/packing.py)
    LEDGER_VIEW = "ledger.view"
    LEDGER_EDIT = "ledger.edit"  # accounts, entries (opening balances), voids, editing the last payment
    LEDGER_PAYMENT = "ledger.payment"  # record a payment
    SALESMAN_PAYMENTS = "ledger.salesman_payments"  # be told of each payment a Salesman records (a notification)
    CIRCLES_EDIT = "circles.edit"
    CONNECTION_CODES = "connection_codes"  # see and generate the code a retailer connects with
    PROFILE_EDIT = "profile.edit"  # the business's details
    USERS_MANAGE = "users.manage"


_O, _M, _P, _R, _A, _S = Role.OWNER, Role.MANAGER, Role.PACKER, Role.RECEPTIONIST, Role.ACCOUNTANT, Role.SALESMAN

# The roles allowed each permission. Keep it the same as the client's Models/UserModels.cs (Permissions).
ALLOWED: dict[str, frozenset[str]] = {
    Permission.CATALOGUE_VIEW: frozenset({_O, _M, _P, _R, _A}),
    Permission.CATALOGUE_EDIT: frozenset({_O, _M}),
    Permission.STOCK_VIEW: frozenset({_O, _M, _R, _A}),
    Permission.STOCK_ADJUST: frozenset({_O, _M}),
    Permission.PRICES_VIEW: frozenset({_O, _M, _A}),
    Permission.PRICES_EDIT: frozenset({_O, _M}),
    Permission.RETAILERS_VIEW: frozenset({_O, _M, _R, _A}),
    Permission.RETAILERS_MANAGE: frozenset({_O, _M}),
    Permission.ORDERS_VIEW: frozenset({_O, _M, _R, _A}),
    Permission.ORDERS_EDIT: frozenset({_O, _M}),
    Permission.ORDERS_REJECT: frozenset({_O, _M}),
    Permission.INVOICES_VIEW: frozenset({_O, _M, _R, _A}),
    Permission.INVOICES_SEND: frozenset({_O, _M, _A}),
    Permission.INVOICES_PACK: frozenset({_O, _M, _P}),
    Permission.PACKING_MANAGE: frozenset({_O, _M}),
    Permission.LEDGER_VIEW: frozenset({_O, _M, _R, _A, _S}),  # a Salesman: their circle's retailers only
    Permission.LEDGER_EDIT: frozenset({_O, _M, _R, _A}),
    Permission.LEDGER_PAYMENT: frozenset({_O, _M, _R, _A, _S}),
    Permission.SALESMAN_PAYMENTS: frozenset({_O, _M}),
    Permission.CIRCLES_EDIT: frozenset({_O, _M}),
    Permission.CONNECTION_CODES: frozenset({_O}),  # on the owner's Profile page; staff see only their own account there
    Permission.PROFILE_EDIT: frozenset({_O}),
    Permission.USERS_MANAGE: frozenset({_O}),
}

NOT_ALLOWED = "You don't have permission to do that. Ask the owner of your business."


def allows(role: str, permission: str) -> bool:
    return role in ALLOWED[permission]


def ledger_circle() -> int | None:
    """The one circle the signed-in user's ledger is limited to: a Salesman's (0, matching no circle, if they somehow
    have none); None for everyone else, who sees every retailer."""
    if g.user.role != Role.SALESMAN:
        return None
    return g.user.circle_id or 0


def parse_role(value, allowed=Role.ALL) -> str | None:
    """The role named by `value` (any case), or None when it isn't one of `allowed`."""
    text = value.strip().lower() if isinstance(value, str) else ""
    return next((role for role in allowed if role.lower() == text), None)


def check(permission: str) -> None:
    """403 unless the signed-in user's role allows `permission`. Call after the request is authenticated."""
    if not allows(g.user.role, permission):
        raise ApiError(403, NOT_ALLOWED, code="forbidden")


def requires(permission: str):
    """A route decorator: check(permission) before the view. The blueprint (or auth_required) authenticates first."""
    if permission not in ALLOWED:
        raise ValueError(f"Unknown permission {permission!r}")

    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            check(permission)
            return view(*args, **kwargs)

        return wrapper

    return decorator
