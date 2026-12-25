from supplier_service.common.base_model import BaseModel
from supplier_service.extensions.database import db


class RetailerNote(BaseModel):
    """A note the supplier keeps about a retailer (the app's Notes page): free text, and when it was added (created_at)
    and last edited (edited_at; null until it is).

    A note belongs to the retailer's ledger account, so online and offline retailers both have them (migration 0034).
    Linking an offline retailer to an online one keeps the offline account and deletes the online one: its notes move
    with its entries (ledger/routes.py:link_account). A deleted note is gone for good; closing the business deletes
    them all (deletion/service.py).
    """

    __tablename__ = "retailer_notes"
    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("ledger_accounts.id"), nullable=False, index=True)
    description = db.Column(db.Text, nullable=False)
    edited_at = db.Column(db.DateTime, nullable=True)
