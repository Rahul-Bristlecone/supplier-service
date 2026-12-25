"""README.PRODUCTION.md › Roles grants this service SELECT on retailer.retailers column by column: exactly what it reads."""

import re
from pathlib import Path

from sqlalchemy import inspect

from supplier_service.retailers.models import Retailer

GUIDE = Path(__file__).resolve().parents[2] / "README.PRODUCTION.md"


def _granted_columns() -> set[str]:
    match = re.search(r"GRANT SELECT \(([^)]*)\)\s+ON retailer\.retailers TO supplier_app;", GUIDE.read_text(encoding="utf-8"))
    assert match, "README.PRODUCTION.md should grant SELECT on retailer.retailers column by column"
    return {column.strip() for column in match.group(1).split(",")}


def test_the_grant_covers_every_column_this_service_loads():
    """Loading a retailer selects every mapped column that isn't deferred: one missing from the grant fails it."""
    mapper = inspect(Retailer)
    loaded = {prop.columns[0].name for prop in mapper.column_attrs if not prop.deferred}

    assert _granted_columns() == loaded


def test_the_grant_leaves_out_the_password_hash_logo_and_consent():
    assert not _granted_columns() & {
        "password_hash", "logo", "logo_content_type",
        "privacy_policy_version", "privacy_policy_accepted_at", "marketing_opt_in",
    }
