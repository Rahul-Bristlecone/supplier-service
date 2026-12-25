"""Notes: what the supplier wants to remember about a retailer, one dated note at a time (the app's Notes page).

A note is about a retailer the supplier keeps a ledger for, online or offline (their ledger account), so the roles that
see the ledger use them (LEDGER_VIEW), each for the retailers they see there: a Salesman only their circle's, as in the
ledger (ledger/routes.py:_visible_rows). Another circle's notes are missing from their list and answer 404, like another
supplier's. Whoever sees a note can edit or delete it.

A note says when it was added (createdAt) and, once edited, when it was last edited (editedAt). Saving it unchanged
isn't an edit.
"""

from flask import Blueprint
from sqlalchemy import func

from supplier_service.auth.roles import Permission, requires
from supplier_service.common.base_model import utcnow
from supplier_service.common.errors import ApiError, not_found
from supplier_service.common.http import RequestSchema, iso_timestamp, parse_body
from supplier_service.common.security import require_supplier
from supplier_service.extensions.database import db
from supplier_service.ledger.models import LedgerAccount
from supplier_service.ledger.routes import _visible_rows
from supplier_service.ledger.schemas import account_name
from supplier_service.notes.models import RetailerNote
from supplier_service.retailers.models import Retailer

bp = Blueprint("notes", __name__, url_prefix="/api")
bp.before_request(require_supplier)

DESCRIPTION_MAX = 2000
CHOOSE_RETAILER = "Choose a retailer."
RETAILER_NOT_FOUND = "Retailer not found."
DESCRIPTION_REQUIRED = "Enter a description."
DESCRIPTION_TOO_LONG = f"The description can be at most {DESCRIPTION_MAX:,} characters."


class NoteRequest(RequestSchema):
    account_id: int | None = None  # the retailer's ledger account (GET api/ledger/accounts/all lists them)
    description: str | None = None


def note_json(note: RetailerNote, account: LedgerAccount, retailer: Retailer | None) -> dict:
    return {
        "id": note.id,
        "accountId": account.id,
        "retailerName": account_name(account, retailer),
        "description": note.description,
        "createdAt": iso_timestamp(note.created_at),
        "editedAt": iso_timestamp(note.edited_at),
    }


@bp.get("/notes")
@requires(Permission.LEDGER_VIEW)
def list_notes():
    """Every note on the retailers the user sees, the latest added or edited first."""
    latest = func.coalesce(RetailerNote.edited_at, RetailerNote.created_at)
    rows = db.session.execute(_note_rows().order_by(latest.desc(), RetailerNote.id.desc()))
    return [note_json(note, account, retailer) for note, account, retailer in rows]


@bp.post("/notes")
@requires(Permission.LEDGER_VIEW)
def add_note():
    """{accountId, description} → the note, 201."""
    account, retailer, description = _parsed_note()
    note = RetailerNote(account_id=account.id, description=description)
    db.session.add(note)
    db.session.commit()
    return note_json(note, account, retailer), 201


@bp.put("/notes/<int:note_id>")
@requires(Permission.LEDGER_VIEW)
def edit_note(note_id: int):
    """{accountId, description}: the note's retailer and description. editedAt becomes now if either changed."""
    note = _owned_note(note_id)
    account, retailer, description = _parsed_note()
    if (account.id, description) != (note.account_id, note.description):
        note.account_id, note.description, note.edited_at = account.id, description, utcnow()
        db.session.commit()
    return note_json(note, account, retailer)


@bp.delete("/notes/<int:note_id>")
@requires(Permission.LEDGER_VIEW)
def delete_note(note_id: int):
    db.session.delete(_owned_note(note_id))
    db.session.commit()
    return "", 204


def _note_rows():
    """select(RetailerNote, LedgerAccount, Retailer | None): the notes on retailers the signed-in user may see."""
    return (
        _visible_rows()
        .join(RetailerNote, RetailerNote.account_id == LedgerAccount.id)
        .with_only_columns(RetailerNote, LedgerAccount, Retailer)
    )


def _owned_note(note_id: int) -> RetailerNote:
    """The note, if it is on a retailer the user sees; 404 otherwise (another supplier's, or another circle's)."""
    row = db.session.execute(_note_rows().where(RetailerNote.id == note_id)).first()
    if row is None:
        raise not_found()
    return row[0]


def _parsed_note() -> tuple[LedgerAccount, Retailer | None, str]:
    """The body's retailer (one the user sees) and its description, without spaces around it, checked."""
    body = parse_body(NoteRequest)
    description = (body.description or "").strip()
    if body.account_id is None:
        raise ApiError(400, CHOOSE_RETAILER)
    if not description:
        raise ApiError(400, DESCRIPTION_REQUIRED)
    if len(description) > DESCRIPTION_MAX:
        raise ApiError(400, DESCRIPTION_TOO_LONG)
    row = db.session.execute(_visible_rows().where(LedgerAccount.id == body.account_id)).first()
    if row is None:
        raise ApiError(400, RETAILER_NOT_FOUND)
    account, retailer, _, _ = row
    return account, retailer, description
