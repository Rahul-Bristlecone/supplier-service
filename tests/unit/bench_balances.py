"""Opt-in balances benchmark. Run with TEST_DATABASE_URL=sqlite:// and pytest -q -s tests/unit/bench_balances.py."""

import tracemalloc
from datetime import date
from statistics import median
from time import perf_counter

from sqlalchemy import event

from supplier_service.common.security import issue_token
from supplier_service.extensions.database import db
from supplier_service.ledger.models import EntryType, LedgerAccount, LedgerEntry

from .conftest import signed_in_user


def _measure(run, expected):
    assert run() == expected  # Warm up and verify both representations before measuring.
    timings = []
    for _ in range(7):
        start = perf_counter()
        assert run() == expected
        timings.append(1000 * (perf_counter() - start))

    statements = 0

    def count(*args):
        nonlocal statements
        statements += 1

    event.listen(db.engine, "before_cursor_execute", count)
    try:
        tracemalloc.start()
        assert run() == expected
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
        event.remove(db.engine, "before_cursor_execute", count)
    return round(median(timings), 2), peak, statements


def test_benchmark(app, supplier):
    client = app.test_client()
    accounts = [
        LedgerAccount(supplier_id=supplier.id, name=f"Shop {i}", account_no=str(i + 1))
        for i in range(2000)
    ]
    db.session.add_all(accounts)
    db.session.flush()
    entries = [(EntryType.OPENING_BALANCE, 500, None), (EntryType.PAYMENT, 50, "Cash")]
    db.session.add_all([
        LedgerEntry(account_id=account.id, entry_date=date(2026, 12, 1), entry_type=kind, amount=amount, payment_mode=mode)
        for account in accounts for kind, amount, mode in entries
    ])
    db.session.commit()
    headers = {"Authorization": f"Bearer {issue_token(signed_in_user(supplier))[0]}"}

    def get(url):
        # Give each request its own ORM session, like the API.
        with app.app_context():
            response = client.get(url, headers=headers)
            assert response.status_code == 200
            return response.json

    def read(suffix, combined):
        page = get("/api/ledger/accounts?page=1&pageSize=20" + ("&includeSummary=true" if combined else "") + suffix)
        summary = page.pop("summary") if combined else get("/api/ledger/summary?dues=false" + suffix)
        assert summary["accountCount"] == page["totalCount"] == (1 if suffix else 2000)
        assert summary["totalDue"] == 450 * page["totalCount"]
        return page, summary

    for suffix in ("", "&search=Shop%201234"):
        expected = read(suffix, False)
        for combined in (False, True):
            ms, peak, statements = _measure(lambda: read(suffix, combined), expected)
            print(suffix or "all", "combined" if combined else "separate", f"{ms} ms, {peak} bytes, {statements} SQL")
