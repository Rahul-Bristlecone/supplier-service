"""Fixtures for unit tests. Row factories are in factories.py.

`app` here overrides tests/conftest.py's: every unit test shares one app (create_app() compiles ~60 URL rules,
about a quarter of a second, which would dominate a suite of small tests) but still gets freshly created
tables in a new app context. Like the API tests, it runs on in-memory SQLite unless TEST_DATABASE_URL is set.
"""

import os
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from conftest import _prepare_database  # tests/conftest.py (this file is unit.conftest, so no clash)
from sqlalchemy import select

from supplier_service import create_app
from supplier_service.auth import models as auth_models
from supplier_service.auth.models import Supplier, SupplierUser
from supplier_service.auth.roles import Role
from supplier_service.common.mail import outbox as mail_outbox
from supplier_service.common.security import issue_token
from supplier_service.config import utc_offset
from supplier_service.extensions.database import db

from .factories import JWT_SECRET, make_supplier


@pytest.fixture(scope="session")
def shared_app(tmp_path_factory):
    """The app every unit test uses. Outside the `app` fixture it has no tables: use it directly for helpers
    that only need the config or a request context. Change its config with monkeypatch.setitem (undone after
    each test); don't add routes to it."""
    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": os.environ.get("TEST_DATABASE_URL", "sqlite://"),
        "JWT_SECRET_KEY": JWT_SECRET,
        "UPLOAD_FOLDER": str(tmp_path_factory.mktemp("uploads")),
        "MAIL_BACKEND": "memory",  # emails go to the `outbox` fixture's list
    })
    with app.app_context():
        _prepare_database()  # once per engine: attaches the schemas (SQLite) or checks the database is empty
    return app


@pytest.fixture
def app(shared_app, tmp_path, monkeypatch):
    """The shared app with fresh tables, upload folder and mail outbox, inside an app context."""
    monkeypatch.setitem(shared_app.config, "UPLOAD_FOLDER", str(tmp_path / "uploads"))
    monkeypatch.setitem(shared_app.extensions, "mail_outbox", [])
    with shared_app.app_context():
        db.create_all()
        yield shared_app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def outbox(app) -> list[dict]:
    """The emails sent during the test ({"to", "subject", "body"}), oldest first."""
    return mail_outbox(app)


@pytest.fixture
def fixed_rates(app, monkeypatch):
    """Pins the settings that money and dates depend on, whatever the environment says."""
    monkeypatch.setitem(app.config, "GST_RATE", Decimal("0.18"))
    monkeypatch.setitem(app.config, "BUSINESS_TIMEZONE", utc_offset("+05:30"))


@pytest.fixture
def on_3_november(monkeypatch):
    """Supplier codes are dated 3 November 2026: it is 23:59 UTC (already the 4th in India)."""
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 3, 23, 59, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(auth_models, "datetime", FixedClock)


@pytest.fixture
def supplier(app):
    return make_supplier()


@pytest.fixture
def other_supplier(app):
    return make_supplier("Other Supplies")


def signed_in_user(who: Supplier | SupplierUser) -> SupplierUser:
    """Who a test signs in as: a user as given, or a supplier's owner. Read in the current session."""
    if isinstance(who, SupplierUser):
        return db.session.get(SupplierUser, who.id)
    return db.session.scalar(select(SupplierUser).filter_by(supplier_id=who.id, role=Role.OWNER))


@pytest.fixture
def call(app, supplier):
    """Calls an endpoint as `supplier`'s owner: call("GET", "/api/..."), call("PUT", url, json_body), or with
    as_=another supplier (its owner) or a user (factories.make_user), signed_in=False, or any other test-client argument
    (e.g. data= for a multipart upload).

    Each call gets its own app context, so like a real request it has its own database session, rolled back at the
    end unless the endpoint committed. Re-read rows afterwards (db.session.get(..., populate_existing=True)).
    """
    client = app.test_client()

    def send(method, url, json=None, *, as_=None, signed_in=True, **kw):
        headers = {"Authorization": f"Bearer {issue_token(signed_in_user(as_ or supplier))[0]}"} if signed_in else {}
        with app.app_context():
            return client.open(url, method=method, json=json, headers=headers, **kw)

    return send
