from datetime import date, datetime, timedelta

from conftest import connect_retailer, place_order

from supplier_service.extensions.database import db


def today(api) -> date:
    """The business day (BUSINESS_TIMEZONE), as the API sees it."""
    return date.fromisoformat(api.get("/api/ledger/summary").json["date"][:10])


def send_invoice(app, api, number="ORD-0001", retailer_id=1, quantity=2, price=50) -> dict:
    """An order from a connected retailer, invoiced in full (GST on: 2 × 50 → 118)."""
    product = api.product(f"P{number[-4:]}", stock=100)
    order_id = place_order(app, api.supplier["id"], retailer_id, [(product["id"], quantity, price)], number=number)
    lines = [{"orderLineId": line["id"], "invoicedQuantity": line["quantity"]} for line in api.get(f"/api/orders/{order_id}").json["lines"]]
    sent = api.post("/api/invoices", {"orderId": order_id, "lines": lines})
    assert sent.status_code == 201, sent.json
    return sent.json


def offline_retailer(api, name="Shree Kirana Stores") -> dict:
    created = api.post("/api/ledger/accounts", {"name": name, "contactPerson": "Mohan Lal", "phone": "+91 98220 11111"})
    assert created.status_code == 201, created.json
    return created.json


def record(api, account_id: int, kind: str, amount, day: date, **fields) -> dict:
    created = api.post(f"/api/ledger/accounts/{account_id}/entries", {"type": kind, "date": day.isoformat(), "amount": amount, **fields})
    assert created.status_code == 201, created.json
    return created.json


def statement(api, account_id: int, start: date, end: date) -> dict:
    return api.get(f"/api/ledger/accounts/{account_id}/statement?from={start.isoformat()}&to={end.isoformat()}").json


def test_online_retailers_get_an_account_and_their_invoices_post_to_it(app, api):
    connect_retailer(app, api.supplier["id"], None)
    invoice = send_invoice(app, api)

    [account] = api.get("/api/ledger/accounts").json["items"]
    assert (account["name"], account["isOnline"], account["retailerId"], account["retailerCode"]) == ("Green Valley Mart", True, 1, "RTL-000001")
    assert (account["phone"], account["balance"], account["lastPaymentDate"], account["lastPaymentAmount"]) == ("+91 90000 10000", 118, None, None)
    assert (account["openingBalance"], account["openingBalanceDate"]) == (None, None)

    day = today(api)
    [entry] = statement(api, account["id"], day, day)["entries"]
    assert (entry["kind"], entry["reference"], entry["debit"], entry["credit"], entry["balance"]) == ("OnlineOrder", invoice["invoiceNumber"], 118, 0, 118)
    assert (entry["id"], entry["invoiceId"], entry["canVoid"]) == (None, invoice["id"], False)
    assert entry["description"] == "Online order ORD-0001"


def test_offline_retailer_entries_make_up_the_balance(api):
    day = today(api)
    shop = offline_retailer(api)
    assert (shop["isOnline"], shop["retailerId"], shop["contactPerson"], shop["balance"]) == (False, None, "Mohan Lal", 0)
    assert api.post("/api/ledger/accounts", {"name": "shree kirana stores"}).status_code == 409

    record(api, shop["id"], "OpeningBalance", 1000, day - timedelta(days=3))
    record(api, shop["id"], "OfflineOrder", 500.5, day - timedelta(days=1), reference="B-17")
    record(api, shop["id"], "Payment", 50, day - timedelta(days=2), paymentMode="Cash")
    payment = record(api, shop["id"], "Payment", 300, day, paymentMode="Upi", collectedBy="Ravi", reference="UPI-9921")
    assert (payment["kind"], payment["debit"], payment["credit"]) == ("Payment", 0, 300)
    assert payment["description"] == "Payment (UPI), collected by Ravi"
    record(api, shop["id"], "Payment", 25, day, paymentMode="Cash")
    # Payment details are kept for payments only.
    order = record(api, shop["id"], "OfflineOrder", 99.5, day, paymentMode="Cash", collectedBy="Ravi")
    assert (order["paymentMode"], order["collectedBy"], order["description"]) == (None, "", "Offline order")

    account = api.get("/api/ledger/accounts").json["items"][0]
    assert account["balance"] == 1225
    # The last day money came in, and all of that day's payments.
    assert (account["lastPaymentDate"], account["lastPaymentAmount"]) == (f"{day.isoformat()}T00:00:00", 325)
    assert (account["openingBalance"], account["openingBalanceDate"]) == (1000, f"{(day - timedelta(days=3)).isoformat()}T00:00:00")


def test_entries_are_validated(api):
    day = today(api)
    shop = offline_retailer(api)
    url = f"/api/ledger/accounts/{shop['id']}/entries"

    def message(body):
        response = api.post(url, {"date": day.isoformat(), "amount": 10, **body})
        assert response.status_code == 400
        return response.json["message"]

    assert message({"type": "Payment"}) == "Choose how the payment was made."
    assert message({"type": "OfflineOrder", "amount": 0}) == "amount must be greater than 0."
    assert message({"type": "OfflineOrder", "amount": 0.004}) == "Amount must be greater than zero."
    assert message({"type": "OfflineOrder", "date": (day + timedelta(days=1)).isoformat()}) == "The date can't be in the future."
    assert message({"type": "Refund"}).startswith("type:")
    assert message({"type": "Payment", "paymentMode": "Card"}).startswith("paymentMode:")

    record(api, shop["id"], "OpeningBalance", 100, day)
    assert message({"type": "OpeningBalance"}) == "This retailer already has an opening balance. Void it to enter a different one."
    assert api.post("/api/ledger/accounts/999/entries", {"type": "OfflineOrder", "date": day.isoformat(), "amount": 1}).status_code == 404


def test_a_voided_entry_stays_listed_but_stops_counting(api, other_api):
    day = today(api)
    shop = offline_retailer(api)
    record(api, shop["id"], "OfflineOrder", 500, day)
    wrong = record(api, shop["id"], "Payment", 5000, day, paymentMode="Cash")

    assert api.post(f"/api/ledger/entries/{wrong['id']}/void", {"reason": " "}).json["message"] == "reason is required."
    assert other_api.post(f"/api/ledger/entries/{wrong['id']}/void", {"reason": "typo"}).status_code == 404
    voided = api.post(f"/api/ledger/entries/{wrong['id']}/void", {"reason": "Typed 5000 instead of 500"}).json
    assert (voided["isVoided"], voided["voidReason"], voided["canVoid"]) == (True, "Typed 5000 instead of 500", False)
    assert api.post(f"/api/ledger/entries/{wrong['id']}/void", {"reason": "again"}).json["message"] == "This entry is already voided."

    # Voiding the opening balance allows a new one.
    opening = record(api, shop["id"], "OpeningBalance", 50, day)
    api.post(f"/api/ledger/entries/{opening['id']}/void", {"reason": "Wrong retailer"})
    record(api, shop["id"], "OpeningBalance", 70, day)

    listed = statement(api, shop["id"], day, day)
    assert [(e["kind"], e["isVoided"], e["balance"]) for e in listed["entries"]] == [
        ("OpeningBalance", True, None), ("OpeningBalance", False, 70), ("OfflineOrder", False, 570), ("Payment", True, None),
    ]
    assert (listed["totalDebit"], listed["totalCredit"], listed["closingBalance"]) == (570, 0, 570)
    assert (listed["account"]["openingBalance"], listed["account"]["lastPaymentAmount"]) == (70, None)  # voided ones don't show


def test_statement_carries_the_balance_into_the_chosen_dates(app, api):
    connect_retailer(app, api.supplier["id"], None)
    send_invoice(app, api)  # 118, today
    account = api.get("/api/ledger/accounts").json["items"][0]
    day = today(api)
    record(api, account["id"], "OpeningBalance", 1000, day - timedelta(days=5))
    record(api, account["id"], "OfflineOrder", 200, day - timedelta(days=2))
    record(api, account["id"], "Payment", 400, day - timedelta(days=1), paymentMode="Cash")

    listed = statement(api, account["id"], day - timedelta(days=2), day)
    assert (listed["from"], listed["to"]) == (f"{(day - timedelta(days=2)).isoformat()}T00:00:00", f"{day.isoformat()}T00:00:00")
    assert listed["openingBalance"] == 1000
    assert [(e["kind"], e["debit"], e["credit"], e["balance"]) for e in listed["entries"]] == [
        ("OfflineOrder", 200, 0, 1200), ("Payment", 0, 400, 800), ("OnlineOrder", 118, 0, 918),
    ]
    assert (listed["totalDebit"], listed["totalCredit"], listed["closingBalance"]) == (318, 400, 918)
    assert listed["account"]["balance"] == 918

    backwards = api.get(f"/api/ledger/accounts/{account['id']}/statement?from={day.isoformat()}&to={(day - timedelta(days=1)).isoformat()}")
    assert backwards.json["message"] == "The To date can't be before the From date."
    assert api.get(f"/api/ledger/accounts/{account['id']}/statement?from=yesterday").json["message"] == "from: enter a valid date."


def test_the_whole_history_starts_at_the_first_entry(app, api):
    """all=true (the app's Retailer Ledger): everything up to today, nothing owed before; from is the first entry's day."""
    connect_retailer(app, api.supplier["id"], None)
    invoice = send_invoice(app, api)  # 118, today
    account = api.get("/api/ledger/accounts").json["items"][0]
    day = today(api)
    record(api, account["id"], "OpeningBalance", 1000, day - timedelta(days=400))
    record(api, account["id"], "Payment", 400, day - timedelta(days=40), paymentMode="Upi", reference="UTR 1")

    listed = api.get(f"/api/ledger/accounts/{account['id']}/statement?all=true&from={day.isoformat()}").json
    assert (listed["from"], listed["to"]) == (f"{(day - timedelta(days=400)).isoformat()}T00:00:00", f"{day.isoformat()}T00:00:00")
    assert [(e["kind"], e["orderNumber"], e["invoiceNumber"], e["balance"]) for e in listed["entries"]] == [
        ("OpeningBalance", None, None, 1000), ("Payment", None, None, 600), ("OnlineOrder", "ORD-0001", invoice["invoiceNumber"], 718),
    ]
    assert (listed["openingBalance"], listed["totalDebit"], listed["totalCredit"], listed["closingBalance"]) == (0, 1118, 400, 718)

    # Up to a day (the app's To date with no From): the whole history to what was owed at the end of that day.
    yesterday = day - timedelta(days=1)
    up_to = api.get(f"/api/ledger/accounts/{account['id']}/statement?all=true&to={yesterday.isoformat()}").json
    assert (up_to["from"], up_to["to"]) == (f"{(day - timedelta(days=400)).isoformat()}T00:00:00", f"{yesterday.isoformat()}T00:00:00")
    assert [(e["kind"], e["balance"]) for e in up_to["entries"]] == [("OpeningBalance", 1000), ("Payment", 600)]
    assert (up_to["openingBalance"], up_to["closingBalance"]) == (0, 600)

    shop = offline_retailer(api)
    empty = api.get(f"/api/ledger/accounts/{shop['id']}/statement?all=true").json
    assert (empty["from"], empty["entries"], empty["closingBalance"]) == (f"{day.isoformat()}T00:00:00", [], 0)


def test_day_book_shows_what_each_retailer_owed_ordered_and_paid(app, api):
    connect_retailer(app, api.supplier["id"], None)
    send_invoice(app, api)  # 118 online, today
    day = today(api)
    online = next(a for a in api.get("/api/ledger/accounts/all").json if a["isOnline"])
    shop = offline_retailer(api)
    new_shop = offline_retailer(api, "Laxmi General")
    offline_retailer(api, "Nothing Owed Mart")

    record(api, online["id"], "OfflineOrder", 50, day)  # a phone order from an onboarded retailer
    record(api, shop["id"], "OpeningBalance", 1000, day - timedelta(days=10))
    record(api, shop["id"], "OfflineOrder", 300, day)
    record(api, shop["id"], "Payment", 400, day, paymentMode="Cash")
    record(api, new_shop["id"], "OpeningBalance", 250, day)  # carried over from the paper ledger today

    book = api.get(f"/api/ledger/daybook?date={day.isoformat()}").json
    assert book["date"] == f"{day.isoformat()}T00:00:00"
    rows = {row["name"]: row for row in book["rows"]}
    assert list(rows) == ["Green Valley Mart", "Laxmi General", "Shree Kirana Stores"]  # nothing owed or done: not listed
    columns = ("openingBalance", "onlineOrders", "offlineOrders", "payments", "closingBalance")
    assert [rows["Green Valley Mart"][c] for c in columns] == [0, 118, 50, 0, 168]
    assert [rows["Laxmi General"][c] for c in columns] == [250, 0, 0, 0, 250]
    assert [rows["Shree Kirana Stores"][c] for c in columns] == [1000, 0, 300, 400, 900]
    assert rows["Shree Kirana Stores"]["accountId"] == shop["id"] and rows["Shree Kirana Stores"]["isOnline"] is False
    assert book["totals"] == {"openingBalance": 1250, "onlineOrders": 118, "offlineOrders": 350, "payments": 400, "closingBalance": 1318}

    # The day before: only the older opening balance.
    earlier = api.get(f"/api/ledger/daybook?date={(day - timedelta(days=1)).isoformat()}").json
    assert [(r["name"], r["openingBalance"], r["closingBalance"]) for r in earlier["rows"]] == [("Shree Kirana Stores", 1000, 1000)]

    summary = api.get("/api/ledger/summary").json
    assert (summary["accountCount"], summary["accountsWithDues"], summary["totalDue"]) == (4, 3, 1318)
    assert (summary["todayOrders"], summary["todayPayments"]) == (468, 400)


def test_an_invoice_counts_on_the_business_day_it_was_sent(app, api):
    """Business days are India time by default: 20:00 UTC on 3 Nov is 01:30 on 4 Nov."""
    connect_retailer(app, api.supplier["id"], None)
    invoice = send_invoice(app, api)
    from supplier_service.invoices.models import Invoice

    with app.app_context():
        db.session.get(Invoice, invoice["id"]).invoice_date = datetime(2026, 11, 3, 20, 0)
        db.session.commit()

    def online_orders(day: str):
        return [row["onlineOrders"] for row in api.get(f"/api/ledger/daybook?date={day}").json["rows"]]

    assert online_orders("2026-11-04") == [118]
    assert online_orders("2026-11-03") == []
    account = api.get("/api/ledger/accounts").json["items"][0]
    [entry] = statement(api, account["id"], date(2026, 11, 1), date(2026, 11, 30))["entries"]
    assert entry["date"] == "2026-11-04T00:00:00"


def test_linking_an_onboarded_retailer_joins_their_history(app, api):
    day = today(api)
    shop = offline_retailer(api, "Green Valley Kirana")
    record(api, shop["id"], "OpeningBalance", 1000, day - timedelta(days=30))
    api.put(f"/api/ledger/accounts/{shop['id']}", {"name": "Green Valley Kirana", "notes": "Pays on Saturdays"})

    # They onboard as Green Valley Mart, order online and pay against the new account before anyone links them.
    connect_retailer(app, api.supplier["id"], None)
    send_invoice(app, api)
    online = next(a for a in api.get("/api/ledger/accounts").json["items"] if a["isOnline"])
    record(api, online["id"], "Payment", 100, day, paymentMode="Cash")

    assert api.post(f"/api/ledger/accounts/{shop['id']}/link", {"retailerId": 2}).json["message"] == "Retailer not found among your connected retailers."
    linked = api.post(f"/api/ledger/accounts/{shop['id']}/link", {"retailerId": 1}).json
    assert (linked["id"], linked["isOnline"], linked["name"], linked["notes"], linked["balance"]) == (shop["id"], True, "Green Valley Mart", "Pays on Saturdays", 1018)
    assert [a["id"] for a in api.get("/api/ledger/accounts").json["items"]] == [shop["id"]]
    entries = statement(api, shop["id"], day - timedelta(days=30), day)["entries"]
    assert [e["kind"] for e in entries] == ["OpeningBalance", "OnlineOrder", "Payment"]  # same day: in the order they happened

    assert api.post(f"/api/ledger/accounts/{shop['id']}/link", {"retailerId": 1}).json["message"] == "This retailer is already online."
    edit = api.put(f"/api/ledger/accounts/{shop['id']}", {"name": "Renamed"})
    assert edit.json["message"] == "An online retailer's details come from their own profile."


def test_an_account_number_is_the_suppliers_own_unique_and_searchable(app, api, other_api):
    shop = api.post("/api/ledger/accounts", {"name": "Shree Kirana Stores", "accountNo": " A-102 "}).json
    assert shop["accountNo"] == "A-102"
    assert offline_retailer(api, "Beta Mart")["accountNo"] == ""  # optional

    clash = api.post("/api/ledger/accounts", {"name": "Gamma Traders", "accountNo": "a-102"})
    assert (clash.status_code, clash.json["message"]) == (409, "Another retailer already has A/C No. a-102.")
    too_long = api.post("/api/ledger/accounts", {"name": "Gamma Traders", "accountNo": "1" * 21})
    assert too_long.status_code == 400
    mine = other_api.post("/api/ledger/accounts", {"name": "Mine", "accountNo": "A-102"})
    assert mine.status_code == 201  # numbers are per supplier

    # Saving the account keeps its own number; the edit can change or clear it.
    same = api.put(f"/api/ledger/accounts/{shop['id']}", {"name": "Shree Kirana Stores", "accountNo": "A-102"})
    assert (same.status_code, same.json["accountNo"]) == (200, "A-102")
    older_app = api.put(f"/api/ledger/accounts/{shop['id']}", {"name": "Shree Kirana Stores"})  # no accountNo: kept
    assert older_app.json["accountNo"] == "A-102"
    assert [a["name"] for a in api.get("/api/ledger/accounts?search=a-10").json["items"]] == ["Shree Kirana Stores"]
    changed = api.put(f"/api/ledger/accounts/{shop['id']}", {"name": "Shree Kirana Stores", "accountNo": "B-7"}).json
    assert changed["accountNo"] == "B-7"
    assert api.post("/api/ledger/accounts", {"name": "Gamma Traders", "accountNo": "A-102"}).status_code == 201  # freed
    cleared = api.put(f"/api/ledger/accounts/{shop['id']}", {"name": "Shree Kirana Stores", "accountNo": ""}).json
    assert cleared["accountNo"] == ""
    api.put(f"/api/ledger/accounts/{shop['id']}", {"name": "Shree Kirana Stores", "accountNo": "B-7"})

    # Linking keeps the account, so the number stays with the retailer once they are online.
    connect_retailer(app, api.supplier["id"], None)
    linked = api.post(f"/api/ledger/accounts/{shop['id']}/link", {"retailerId": 1}).json
    assert (linked["isOnline"], linked["accountNo"]) == (True, "B-7")


def area(item) -> tuple:
    return item["circleName"], item["locationName"]


def test_online_and_offline_retailers_are_in_circles(app, api, other_api):
    for retailer_id, name in ((1, "Green Valley Mart"), (2, "City Fresh Grocers")):
        connect_retailer(app, api.supplier["id"], None, retailer_id=retailer_id, name=name)
    north = api.post("/api/circles", {"name": "North", "locations": [{"name": "Karol Bagh"}, {"name": "Rohini"}]}).json
    karol_bagh, rohini = (location["id"] for location in north["locations"])
    api.put("/api/retailers/1/area", {"circleId": north["id"], "locationId": karol_bagh})

    shop = api.post("/api/ledger/accounts", {"name": "Shree Kirana", "circleId": north["id"], "locationId": rohini}).json
    assert (shop["circleId"], shop["locationId"], area(shop)) == (north["id"], rohini, ("North", "Rohini"))
    bad = api.post("/api/ledger/accounts", {"name": "Bad", "circleId": north["id"], "locationId": 999})
    assert (bad.status_code, bad.json["message"]) == (400, "Location not found.")
    assert api.post("/api/ledger/accounts", {"name": "Bad", "circleId": 999}).json["message"] == "Circle not found."
    edited = api.put(f"/api/ledger/accounts/{shop['id']}", {"name": "Shree Kirana", "circleId": north["id"]}).json
    assert area(edited) == ("North", None)
    cleared = api.put(f"/api/ledger/accounts/{shop['id']}", {"name": "Shree Kirana", "circleId": None, "locationId": rohini}).json
    assert area(cleared) == (None, None)
    api.put(f"/api/ledger/accounts/{shop['id']}", {"name": "Shree Kirana", "circleId": north["id"], "locationId": rohini})

    # Online accounts show their retailer's area; search matches circle and location names.
    areas = {a["name"]: area(a) for a in api.get("/api/ledger/accounts").json["items"]}
    assert areas == {"City Fresh Grocers": (None, None), "Green Valley Mart": ("North", "Karol Bagh"), "Shree Kirana": ("North", "Rohini")}

    def names(query):
        return [a["name"] for a in api.get(f"/api/ledger/accounts?{query}").json["items"]]

    assert names("search=north") == ["Green Valley Mart", "Shree Kirana"]
    assert names("search=rohini") == ["Shree Kirana"]
    assert names(f"circleId={north['id']}") == ["Green Valley Mart", "Shree Kirana"]
    assert names(f"locationId={karol_bagh}") == ["Green Valley Mart"]
    assert names("circleId=999") == []

    # Linking: the retailer keeps its own area; one without takes the offline account's.
    banner = api.post("/api/ledger/accounts", {"name": "Banner Stores", "circleId": north["id"], "locationId": rohini}).json
    linked = api.post(f"/api/ledger/accounts/{banner['id']}/link", {"retailerId": 2}).json
    assert area(linked) == ("North", "Rohini")
    assert area(next(r for r in api.get("/api/retailers").json["items"] if r["id"] == 2)) == ("North", "Rohini")
    wakad = api.post("/api/ledger/accounts", {"name": "Wakad Mart", "circleId": north["id"], "locationId": rohini}).json
    assert area(api.post(f"/api/ledger/accounts/{wakad['id']}/link", {"retailerId": 1}).json) == ("North", "Karol Bagh")
    # The linked accounts no longer count on their own: only the two retailers and Shree Kirana remain.
    circle = api.get("/api/circles").json[0]
    assert (circle["retailerCount"], [l["retailerCount"] for l in circle["locations"]]) == (3, [1, 2])

    day = today(api)
    record(api, shop["id"], "OfflineOrder", 10, day)
    [row] = api.get(f"/api/ledger/daybook?date={day.isoformat()}").json["rows"]
    assert (row["name"], row["circleId"], row["locationId"], area(row)) == ("Shree Kirana", north["id"], rohini, ("North", "Rohini"))


def test_accounts_list_searches_sorts_and_stays_private(app, api, other_api):
    day = today(api)
    small, big = offline_retailer(api, "Alpha Stores"), offline_retailer(api, "Beta Mart")
    offline_retailer(api, "Gamma Traders")
    record(api, small["id"], "OfflineOrder", 10, day)
    record(api, big["id"], "OfflineOrder", 900, day)

    assert [a["name"] for a in api.get("/api/ledger/accounts").json["items"]] == ["Alpha Stores", "Beta Mart", "Gamma Traders"]
    by_dues = api.get("/api/ledger/accounts?sortBy=balance&pageSize=2").json
    assert ([a["name"] for a in by_dues["items"]], by_dues["totalCount"]) == (["Beta Mart", "Alpha Stores"], 3)
    assert [a["name"] for a in api.get("/api/ledger/accounts?search=mart").json["items"]] == ["Beta Mart"]

    assert other_api.get("/api/ledger/accounts").json["items"] == []
    assert other_api.get(f"/api/ledger/accounts/{big['id']}/statement").status_code == 404
    assert other_api.put(f"/api/ledger/accounts/{big['id']}", {"name": "Mine"}).status_code == 404
    assert other_api.post("/api/ledger/accounts", {"name": "Beta Mart"}).status_code == 201  # names are per supplier


def test_the_accounts_list_is_in_account_number_order(api):
    """Numbers by their value, so 2A comes after 2 and 10 after both; letters ignore case. Retailers without a number
    come last, by name. A column sort keeps equal rows in that order."""
    day = today(api)
    for name, number in (
        ("Zed Stores", ""), ("Hari Traders", "10"), ("Bajrang H/W", "2A"), ("Ayush Sanitary", ""),
        ("Shiva Electrical", "2"), ("Mittal Paints", "a-10"), ("Om Traders", "A-9"), ("Kumar & Sons", "3"),
    ):
        created = api.post("/api/ledger/accounts", {"name": name, "accountNo": number})
        assert created.status_code == 201, created.json
        if name in ("Hari Traders", "Shiva Electrical"):
            record(api, created.json["id"], "OfflineOrder", 100, day)

    def numbers(query=""):
        return [(a["accountNo"], a["name"]) for a in api.get(f"/api/ledger/accounts?{query}").json["items"]]

    assert numbers() == [
        ("2", "Shiva Electrical"), ("2A", "Bajrang H/W"), ("3", "Kumar & Sons"), ("10", "Hari Traders"),
        ("A-9", "Om Traders"), ("a-10", "Mittal Paints"), ("", "Ayush Sanitary"), ("", "Zed Stores"),
    ]
    assert [n for n, _ in numbers("sortBy=balance")] == ["2", "10", "2A", "3", "A-9", "a-10", "", ""]
    assert [n for n, _ in numbers("pageSize=3&page=2")] == ["10", "A-9", "a-10"]


def east_and_west(app, api) -> tuple[dict, dict, int]:
    """Four retailers in two circles; returns (East, West, East's Laxmi Nagar location id).

    Green Valley Mart (online, East / Laxmi Nagar) owes 100, Alpha Stores (offline, East) 400, Beta Mart (offline,
    no circle) 0, Gamma Traders (offline, West, never paid) 0. Today: Green Valley Mart's 118 invoice."""
    day = today(api)
    connect_retailer(app, api.supplier["id"], None)
    east = api.post("/api/circles", {"name": "East", "locations": [{"name": "Laxmi Nagar"}]}).json
    laxmi_nagar = east["locations"][0]["id"]
    west = api.post("/api/circles", {"name": "West"}).json
    api.put("/api/retailers/1/area", {"circleId": east["id"], "locationId": laxmi_nagar})
    send_invoice(app, api)  # Green Valley Mart owes 118
    [green] = api.get("/api/ledger/accounts").json["items"]
    alpha = api.post("/api/ledger/accounts", {"name": "Alpha Stores", "circleId": east["id"]}).json
    beta = offline_retailer(api, "Beta Mart")
    api.post("/api/ledger/accounts", {"name": "Gamma Traders", "circleId": west["id"]})  # never paid, owes 0
    record(api, alpha["id"], "OfflineOrder", 500, day - timedelta(days=3))
    record(api, alpha["id"], "Payment", 100, day - timedelta(days=1), paymentMode="Cash")  # owes 400
    record(api, beta["id"], "OfflineOrder", 300, day - timedelta(days=3))
    record(api, beta["id"], "Payment", 300, day - timedelta(days=2), paymentMode="Upi")  # owes 0
    record(api, green["id"], "Payment", 18, day - timedelta(days=1), paymentMode="Cash")  # owes 100
    return east, west, laxmi_nagar


def test_accounts_list_filters_and_sorts_by_column(app, api):
    east, _, laxmi_nagar = east_and_west(app, api)

    def names(query=""):
        return [a["name"] for a in api.get(f"/api/ledger/accounts?{query}").json["items"]]

    alpha_beta_gamma_green = ["Alpha Stores", "Beta Mart", "Gamma Traders", "Green Valley Mart"]
    assert names() == alpha_beta_gamma_green
    assert names("sortDir=desc") == alpha_beta_gamma_green[::-1]
    # Equal balances stay A-Z both ways; with no sortDir, balance is largest first.
    assert names("sortBy=balance&sortDir=asc") == ["Beta Mart", "Gamma Traders", "Green Valley Mart", "Alpha Stores"]
    assert names("sortBy=balance&sortDir=desc") == ["Alpha Stores", "Green Valley Mart", "Beta Mart", "Gamma Traders"]
    assert names("sortBy=balance") == names("sortBy=balance&sortDir=desc")
    # By day, then that day's amount; never paid is last both ways.
    assert names("sortBy=lastPayment&sortDir=asc") == ["Beta Mart", "Green Valley Mart", "Alpha Stores", "Gamma Traders"]
    assert names("sortBy=lastPayment&sortDir=desc") == ["Alpha Stores", "Green Valley Mart", "Beta Mart", "Gamma Traders"]

    # The online account matches on its retailer's circle and location.
    assert names(f"circleId={east['id']}") == ["Alpha Stores", "Green Valley Mart"]
    assert names(f"locationId={laxmi_nagar}") == ["Green Valley Mart"]
    assert names("type=online") == ["Green Valley Mart"]
    assert names("type=offline") == ["Alpha Stores", "Beta Mart", "Gamma Traders"]
    assert names("dues=true") == ["Alpha Stores", "Green Valley Mart"]
    assert names(f"circleId={east['id']}&type=offline&dues=true") == ["Alpha Stores"]
    assert names("search=mart&dues=true") == ["Green Valley Mart"]
    paged = api.get("/api/ledger/accounts?dues=true&sortBy=balance&sortDir=asc&pageSize=1&page=2").json
    assert ([a["name"] for a in paged["items"]], paged["totalCount"]) == (["Alpha Stores"], 2)
    assert api.get("/api/ledger/summary").json["accountCount"] == 4  # no filters: every retailer


def test_the_summary_follows_the_list_filters(app, api):
    """Total pending and retailers with pending are for the retailers the list shows; today's figures stay
    business-wide. Sorting and paging don't change it."""
    east, west, laxmi_nagar = east_and_west(app, api)

    def summary(query=""):
        s = api.get(f"/api/ledger/summary?{query}").json
        return s["accountCount"], s["accountsWithDues"], s["totalDue"]

    assert summary() == (4, 2, 500)
    assert summary(f"circleId={east['id']}") == (2, 2, 500)  # Alpha Stores 400, Green Valley Mart 100
    assert summary(f"circleId={west['id']}") == (1, 0, 0)  # Gamma Traders owes nothing
    assert summary(f"locationId={laxmi_nagar}") == (1, 1, 100)
    assert summary("type=online") == (1, 1, 100)
    assert summary("type=offline") == (3, 1, 400)
    assert summary("dues=true") == (2, 2, 500)
    assert summary("search=mart") == (2, 1, 100)  # Beta Mart 0, Green Valley Mart 100
    assert summary(f"circleId={east['id']}&type=offline&dues=true") == (1, 1, 400)
    assert summary("search=nobody") == (0, 0, 0)
    assert summary("sortBy=balance&sortDir=asc&page=2&pageSize=1") == summary()

    # An opted-in page gets identical rows and totals, including off-page dues and empty results.
    for query in ("sortBy=balance&page=2&pageSize=1", "sortBy=lastPayment", "search=absent",
                  f"circleId={east['id']}&type=offline&dues=true", f"locationId={laxmi_nagar}", "type=online"):
        combined = api.get(f"/api/ledger/accounts?{query}&includeSummary=true").json
        assert combined.pop("summary") == api.get(f"/api/ledger/summary?{query}").json
        assert combined == api.get(f"/api/ledger/accounts?{query}").json

    # Each filter's totals match the list it filters.
    for query in (f"circleId={east['id']}", "type=offline", "search=mart"):
        listed = api.get(f"/api/ledger/accounts?{query}&pageSize=100").json["items"]
        dues = [a["balance"] for a in listed if a["balance"] > 0]
        assert summary(query) == (len(listed), len(dues), sum(dues))

    everyone = api.get("/api/ledger/summary").json
    west_only = api.get(f"/api/ledger/summary?circleId={west['id']}").json
    assert (west_only["todayOrders"], west_only["todayPayments"]) == (everyone["todayOrders"], everyone["todayPayments"]) == (118, 0)


def test_payments_lists_the_latest_first_and_only_the_last_can_be_edited(api, other_api):
    day = today(api)
    shop = offline_retailer(api)
    record(api, shop["id"], "OfflineOrder", 5000, day - timedelta(days=20))
    # Twelve payments on different days, two on the latest day; one more is voided and doesn't count.
    for n in range(11):
        record(api, shop["id"], "Payment", 100 + n, day - timedelta(days=12 - n), paymentMode="Cash")
    record(api, shop["id"], "Payment", 300, day, paymentMode="Upi", reference="UPI-1")
    voided = record(api, shop["id"], "Payment", 999, day, paymentMode="Cash")
    api.post(f"/api/ledger/entries/{voided['id']}/void", {"reason": "Typo"})
    last = record(api, shop["id"], "Payment", 250, day, paymentMode="Cheque", reference="CHQ-7")

    listed = api.get(f"/api/ledger/accounts/{shop['id']}/payments").json
    assert listed["totalCount"] == 13
    payments = listed["payments"]
    assert len(payments) == 10
    # Newest day first; the same day, the later recorded first.
    assert [p["credit"] for p in payments[:4]] == [250, 300, 110, 109]
    assert [p["canEdit"] for p in payments] == [True] + [False] * 9
    assert (payments[0]["id"], payments[0]["kind"], payments[0]["reference"], payments[0]["paymentMode"]) == (last["id"], "Payment", "CHQ-7", "Cheque")
    assert payments[0]["recordedAt"] is not None

    assert len(api.get(f"/api/ledger/accounts/{shop['id']}/payments?limit=3").json["payments"]) == 3
    assert len(api.get(f"/api/ledger/accounts/{shop['id']}/payments?limit=500").json["payments"]) == 13
    assert other_api.get(f"/api/ledger/accounts/{shop['id']}/payments").status_code == 404
    empty = offline_retailer(api, name="New Shop")
    assert api.get(f"/api/ledger/accounts/{empty['id']}/payments").json == {"payments": [], "totalCount": 0}


def test_the_last_payment_can_be_corrected(api, other_api):
    day = today(api)
    shop = offline_retailer(api)
    order = record(api, shop["id"], "OfflineOrder", 1000, day - timedelta(days=5))
    older = record(api, shop["id"], "Payment", 200, day - timedelta(days=3), paymentMode="Cash")
    last = record(api, shop["id"], "Payment", 300, day, paymentMode="Cash", collectedBy="Ravi")
    url = f"/api/ledger/entries/{last['id']}"
    body = {"date": day.isoformat(), "amount": 350, "paymentMode": "Upi", "reference": "UPI-77", "collectedBy": "Ravi", "notes": "Recounted"}

    def message(entry_id, **changes):
        response = api.put(f"/api/ledger/entries/{entry_id}", {**body, **changes})
        assert response.status_code == 400, response.json
        return response.json["message"]

    assert message(older["id"]) == "Only the last payment can be edited."
    assert message(order["id"]) == "Only payments can be edited."
    assert message(last["id"], amount=0.004) == "Amount must be greater than zero."
    assert message(last["id"], date=(day + timedelta(days=1)).isoformat()) == "The date can't be in the future."
    assert message(last["id"], paymentMode=None).startswith("paymentMode:")
    assert other_api.put(url, body).status_code == 404
    assert api.put("/api/ledger/entries/9999", body).status_code == 404

    saved = api.put(url, body)
    assert saved.status_code == 200, saved.json
    assert (saved.json["credit"], saved.json["paymentMode"], saved.json["reference"], saved.json["notes"]) == (350, "Upi", "UPI-77", "Recounted")
    account = api.get("/api/ledger/accounts").json["items"][0]
    assert (account["balance"], account["lastPaymentAmount"]) == (450, 350)
    assert api.get("/api/ledger/summary").json["todayPayments"] == 350

    # Moved before the older payment, it's no longer the last: the older one is.
    moved = api.put(url, {**body, "date": (day - timedelta(days=4)).isoformat()})
    assert moved.status_code == 200
    payments = api.get(f"/api/ledger/accounts/{shop['id']}/payments").json["payments"]
    assert [(p["id"], p["canEdit"]) for p in payments] == [(older["id"], True), (last["id"], False)]
    assert message(last["id"]) == "Only the last payment can be edited."

    # A voided payment can't be edited either.
    api.post(f"/api/ledger/entries/{older['id']}/void", {"reason": "Duplicate"})
    assert api.get(f"/api/ledger/accounts/{shop['id']}/payments").json["payments"][0]["id"] == last["id"]
    assert message(older["id"]) == "Only the last payment can be edited."


def test_payment_reminder_interval_is_optional_validated_and_retained(app, api):
    connect_retailer(app, api.supplier["id"], None)
    [account] = api.get("/api/ledger/accounts").json["items"]
    assert account["paymentReminderDays"] == 0
    url = f"/api/ledger/accounts/{account['id']}/customization"
    for invalid in (True, False, "30", 1, -1, 45, 30.5):
        assert api.put(url, {"paymentReminderDays": invalid}).status_code == 400
    for days in (30, 60, 90, 180, 0):
        assert api.put(url, {"paymentReminderDays": days}).json["paymentReminderDays"] == days
        assert api.put(url, {"showShipTo": True}).json["paymentReminderDays"] == days
        assert api.get("/api/ledger/accounts").json["items"][0]["paymentReminderDays"] == days


def test_invoice_allocations_are_per_retailer_and_count_once(app, api, other_api):
    connect_retailer(app, api.supplier["id"], None)
    invoice = send_invoice(app, api)
    [account] = api.get("/api/ledger/accounts").json["items"]
    aid = account["id"]
    url = f"/api/ledger/accounts/{aid}"
    day = today(api)
    pay = {"date": day.isoformat(), "paymentMode": "Upi", "amount": 18}
    fields = dict(pay, type="Payment", paymentInvoiceId=invoice["id"])
    assert not account["perInvoicePayments"]
    assert api.post(url + "/entries", fields).status_code == 400
    assert api.put(url + "/customization", {"perInvoicePayments": "true"}).status_code == 400
    assert api.put(url + "/customization", {"perInvoicePayments": True}).json["perInvoicePayments"]
    assert api.put(url + "/customization", {"showShipTo": True}).json["perInvoicePayments"]
    assert other_api.post(url + "/entries", fields).status_code == 404
    assert api.post(url + "/entries", dict(fields, paymentOrderId=1)).status_code == 400
    assert api.post(url + "/entries", dict(fields, type="OfflineOrder")).status_code == 400
    first = api.post(url + "/entries", fields)
    assert first.status_code == 201, first.json
    assert first.json["paymentFor"] == invoice["invoiceNumber"]
    assert statement(api, aid, day, day)["entries"][0]["paidAmount"] == 18
    assert api.post(url + "/entries", dict(fields, amount=100.01)).status_code == 400
    last = api.post(url + "/entries", dict(fields, amount=100)).json
    assert api.post(url + "/entries", fields).status_code == 409
    result = statement(api, aid, day, day)
    assert result["entries"][0]["paidAmount"] == 118
    assert result["closingBalance"] == result["account"]["balance"] == 0
    edit = f"/api/ledger/entries/{last['id']}"
    assert api.put(edit, dict(pay, amount=101)).status_code == 400
    assert api.put(edit, pay).status_code == 200
    assert statement(api, aid, day, day)["entries"][0]["paidAmount"] == 36
    assert api.post(edit + "/void", {"reason": "Correction"}).status_code == 200
    assert statement(api, aid, day, day)["entries"][0]["paidAmount"] == 18


def test_offline_invoice_can_only_be_paid_via_its_invoice_and_only_while_active(api):
    account = offline_retailer(api)
    another = offline_retailer(api, "Other shop")
    url = f"/api/ledger/accounts/{account['id']}"
    other_url = f"/api/ledger/accounts/{another['id']}"
    product = api.product("BILL", stock=5)
    invoice = api.post(url + "/invoices", {"lines": [{"productId": product["id"], "quantity": 1, "unitPrice": 25}]}).json
    for path in (url, other_url):
        api.put(path + "/customization", {"perInvoicePayments": True})
    day = today(api)
    [order] = statement(api, account["id"], day, day)["entries"]
    data = {"type": "Payment", "date": day.isoformat(), "amount": 5, "paymentMode": "Cash"}
    assert api.post(url + "/entries", dict(data, paymentOrderId=order["id"])).status_code == 400
    data["paymentInvoiceId"] = invoice["id"]
    assert api.post(other_url + "/entries", data).status_code == 400
    payment = api.post(url + "/entries", data).json
    assert payment["paymentFor"] == invoice["invoiceNumber"]
    assert api.get(url + "/payments").json["payments"][0]["paymentInvoiceId"] == invoice["id"]
    assert api.post(f"/api/ledger/entries/{payment['id']}/void", {"reason": "Reversed"}).status_code == 200
    assert statement(api, account["id"], day, day)["entries"][0]["paidAmount"] == 0
    assert api.post(f"/api/invoices/{invoice['id']}/cancel", {"reason": "Returned"}).status_code == 200
    assert api.post(url + "/entries", data).status_code == 400


def test_offline_order_payment_reconciles_bulk_payments_across_date_filters(api):
    day = today(api)
    prior = day - timedelta(days=1)
    aid = offline_retailer(api)["id"]
    url = f"/api/ledger/accounts/{aid}"
    order = record(api, aid, "OfflineOrder", 90, prior, reference="B-7")
    record(api, aid, "Payment", 5, day, paymentMode="Cash")
    other = record(api, offline_retailer(api, "Another")["id"], "OfflineOrder", 90, prior)
    api.put(url + "/customization", {"perInvoicePayments": True})
    data = {"type": "Payment", "date": day.isoformat(), "amount": 40, "paymentMode": "Cash"}
    for bad in (other["id"], 999999):
        assert api.post(url + "/entries", dict(data, paymentOrderId=bad)).status_code == 400
    assert api.post(url + "/entries", dict(data, paymentOrderId=order["id"])).json["paymentFor"] == "B-7"
    result = statement(api, aid, prior, prior)
    assert result["entries"][0]["paidAmount"] == 45
    assert result["closingBalance"] == 90 and result["account"]["balance"] == 45
    api.put(url + "/customization", {"perInvoicePayments": False})
    assert "paidAmount" not in statement(api, aid, prior, prior)["entries"][0]
    assert api.post(url + "/entries", data).status_code == 201
    api.put(url + "/customization", {"perInvoicePayments": True})
    assert statement(api, aid, prior, prior)["entries"][0]["paidAmount"] == 85


def test_bulk_before_toggle_and_stale_or_excess_invoice_payments(api):
    day = today(api)
    aid = offline_retailer(api)["id"]
    url = f"/api/ledger/accounts/{aid}"
    record(api, aid, "OpeningBalance", 6000, day)
    order = record(api, aid, "OfflineOrder", 4000, day)
    bulk = record(api, aid, "Payment", 8000, day, paymentMode="Cash", expectedBalance=10000)
    payment = {"type": "Payment", "date": day.isoformat(), "paymentMode": "Cash", "amount": 4000}
    for enabled in (True, False, True):
        api.put(url + "/customization", {"perInvoicePayments": enabled})
        result = statement(api, aid, day, day)
        assert result["closingBalance"] == 2000
        assert result["totalCredit"] == 8000
        assert len(result["entries"]) == 3
        assert result["entries"][2]["id"] == bulk["id"]
        if enabled:
            assert result["entries"][1]["paidAmount"] == 2000
    invoice = dict(payment, paymentOrderId=order["id"])
    assert api.post(url + "/entries", invoice).status_code == 400
    assert api.post(url + "/entries", dict(invoice, amount=1000, expectedBalance=2000)).status_code == 201
    assert api.post(url + "/entries", dict(invoice, amount=1000, expectedBalance=2000)).status_code == 409
    assert api.post(url + "/entries", dict(payment, amount=1000, expectedBalance=2000)).status_code == 409
    assert api.post(url + "/entries", dict(payment, amount=1000, expectedBalance=1000)).status_code == 201
    assert api.post(url + "/entries", invoice).status_code == 409
    result = statement(api, aid, day, day)
    assert result["closingBalance"] == 0 and result["entries"][1]["paidAmount"] == 4000


def test_direct_payments_survive_bulk_reversal_and_advance_covers_future_orders(api):
    day = today(api)
    prior = day - timedelta(days=1)
    aid = offline_retailer(api)["id"]
    url = f"/api/ledger/accounts/{aid}"
    first = record(api, aid, "OfflineOrder", 100, prior)
    second = record(api, aid, "OfflineOrder", 60, day)
    api.put(url + "/customization", {"perInvoicePayments": True})
    record(api, aid, "Payment", 20, day, paymentMode="Cash", paymentOrderId=second["id"])
    bulk = record(api, aid, "Payment", 120, day, paymentMode="Cash")
    def paid():
        return [r["paidAmount"] for r in statement(api, aid, prior, day)["entries"] if "paidAmount" in r]
    assert paid() == [100, 40]
    assert api.post(f"/api/ledger/entries/{bulk['id']}/void", {"reason": "Reversed"}).status_code == 200
    assert paid() == [0, 20]
    advance = record(api, aid, "Payment", 170, day, paymentMode="Cash", expectedBalance=140)
    assert statement(api, aid, prior, day)["closingBalance"] == -30
    record(api, aid, "OfflineOrder", 80, day)
    assert paid() == [100, 60, 30]
    edit = {"date": day.isoformat(), "paymentMode": "Cash", "amount": 50}
    assert api.put(f"/api/ledger/entries/{advance['id']}", edit).status_code == 200
    assert paid() == [50, 20, 0]
    assert api.post(f"/api/ledger/entries/{first['id']}/void", {"reason": "Returned"}).status_code == 200
    assert paid() == [60, 10]
