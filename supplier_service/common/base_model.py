from datetime import datetime, timezone

from sqlalchemy import select

from supplier_service.extensions.database import db


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def naive_utcnow() -> datetime:
    """utcnow() without its time zone, as the DateTime columns store it."""
    return utcnow().replace(tzinfo=None)


class BaseModel(db.Model):
    """Abstract base for every table: audit timestamps (UTC)."""

    __abstract__ = True

    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


def clashes(row: db.Model, *conditions) -> bool:
    """Whether a row of `row`'s table other than `row` itself (once it has an id) meets every condition: the
    uniqueness check made before saving a new or changed row."""
    model = type(row)
    stmt = select(model.id).where(*conditions)
    if row.id is not None:
        stmt = stmt.where(model.id != row.id)
    return db.session.scalar(stmt) is not None
