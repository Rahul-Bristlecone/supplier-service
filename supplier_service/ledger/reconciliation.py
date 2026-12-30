"""Read-only reconciliation. The original ledger entries remain the only source of money."""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select

from supplier_service.extensions.database import db
from supplier_service.invoices.models import Invoice
from supplier_service.ledger.models import EntryType, LedgerAccount, LedgerEntry
from supplier_service.ledger.service import ZERO, business_day, sent_invoices

# Online and billed offline orders use the invoice ID. Legacy charges use the ledger entry ID.
Target = tuple[int | None, int | None]


@dataclass(frozen=True)
class Reconciliation:
    balance: Decimal
    paid: dict[Target, Decimal]
    remaining: dict[Target, Decimal]


def reconcile(account: LedgerAccount) -> Reconciliation:
    """Reserve explicit payments first, then apply the shared credit pool oldest first.

    Use every business day, regardless of the statement filter. A voided debit releases its
    payment to the pool. Excess credit stays on account and covers future charges.
    """
    charges = []
    directed = defaultdict(lambda: ZERO)
    credits = ZERO
    entries = db.session.execute(
        select(LedgerEntry.id, LedgerEntry.entry_type, LedgerEntry.entry_date, LedgerEntry.created_at,
               LedgerEntry.amount, LedgerEntry.invoice_id, LedgerEntry.payment_invoice_id, LedgerEntry.payment_order_id)
        .where(LedgerEntry.account_id == account.id, LedgerEntry.voided_at.is_(None))
    )
    for entry in entries:
        if entry.entry_type == EntryType.PAYMENT:
            credits += entry.amount
            if entry.payment_invoice_id or entry.payment_order_id:
                directed[entry.payment_invoice_id, entry.payment_order_id] += entry.amount
            continue
        opening = entry.entry_type == EntryType.OPENING_BALANCE
        target = (entry.invoice_id, None) if entry.invoice_id else (None, entry.id)
        key = (entry.entry_date, not opening, entry.created_at.replace(tzinfo=None), 0, entry.id)
        charges.append((key, target, entry.amount))

    if account.retailer_id is not None:
        online = db.session.execute(
            select(Invoice.id, Invoice.invoice_date, Invoice.grand_total)
            .where(Invoice.supplier_id == account.supplier_id, Invoice.retailer_id == account.retailer_id,
                   sent_invoices())
        )
        for invoice in online:
            key = (business_day(invoice.invoice_date), True, invoice.invoice_date.replace(tzinfo=None), 1, invoice.id)
            charges.append((key, (invoice.id, None), invoice.grand_total))

    paid = {target: min(amount, directed.get(target, ZERO)) for _, target, amount in charges}
    pool = credits - sum(paid.values(), ZERO)
    remaining = {}
    for _, target, amount in sorted(charges):
        applied = min(pool, amount - paid[target])
        pool -= applied
        paid[target] += applied
        remaining[target] = amount - paid[target]
    return Reconciliation(sum(remaining.values(), ZERO) - pool, paid, remaining)
