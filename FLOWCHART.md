# Supplier Portal: flow charts

These charts show how the portal's main jobs flow, from a supplier's point of view. They're drawn in [Mermaid](https://mermaid.js.org/), which GitHub and Azure DevOps render as pictures. In VS Code, install a Mermaid preview extension.

> For the screens and buttons, see the [User Guide](USER-GUIDE.md). For how the software is built, see the [Architecture](ARCHITECTURE.md).

| Chart | Shows |
|---|---|
| [1. Getting in](#1-getting-in) | Starting the app, registering, signing in, signing out |
| [2. Order to cash](#2-order-to-cash) | An order's journey, from the retailer's click to the payment |
| [3. Order statuses](#3-order-statuses) | Every status an order can have, and what changes it |
| [4. Stock](#4-stock) | How orders, invoices and adjustments move stock |
| [5. Ledger](#5-ledger) | How a retailer's pending amount goes up and down |
| [6. Prices and retailer settings](#6-prices-and-retailer-settings) | What decides the price and GST on an invoice |

---

## 1. Getting in

```mermaid
flowchart TD
    Start(["Open Supplier Portal"]) --> Saved{"Signed in on this PC<br/>and session still valid?"}
    Saved -- Yes --> Dash["Dashboard"]
    Saved -- No --> Login["Sign-in page"]

    Login --> HasAcct{"Have an account?"}
    HasAcct -- No --> Reg["Register:<br/>company, contact, email, password,<br/>phone, GSTIN, address"]
    Reg --> RegOk{"Details valid and<br/>email not already used?"}
    RegOk -- No --> RegFix["'Please check the following'<br/>lists what to fix"] --> Reg
    RegOk -- Yes --> Code["Your Supplier Code is shown:<br/>your ID on orders and invoices."] --> Login

    HasAcct -- Yes --> Creds["Enter email and password"]
    Creds --> CredOk{"Correct?"}
    CredOk -- No --> CredErr["'Invalid email or password.'"] --> Creds
    CredOk -- Yes --> Dash

    Dash --> Work["Use the portal"]
    Work --> Expired{"Session expired?"}
    Expired -- Yes --> ExpMsg["'Your session has expired.<br/>Please sign in again.'"] --> Login
    Work --> Logout["Logout › confirm Sign out"]
    Logout --> Out["Sign-in page: 'You have signed out.'<br/>Email filled in"]
```

---

## 2. Order to cash

What happens to one order, from the retailer placing it to the money arriving. The groups show who acts at each step.

```mermaid
flowchart TD
    subgraph Retailer["Retailer (Retailer Portal)"]
        Place(["Places an order"])
        Accept["Accepts the invoice"]
        Pays["Pays the supplier<br/>(cash, UPI, cheque, bank transfer)"]
    end

    subgraph Supplier["Supplier (Supplier Portal)"]
        Review{"Review the order<br/>Orders › Order detail"}
        Reject["Reject Order<br/>optional reason"]
        Edit["Edit Order (optional)<br/>change quantities or prices,<br/>add products"]
        Send["Send Invoice<br/>check quantities, prices, GST"]
        Pdf["Download the invoice PDF<br/>to print or email"]
        Record["Ledger › Record Payment"]
    end

    subgraph System["Supplier service (automatic)"]
        Pending["Order is <b>Pending</b><br/>ordered stock is reserved"]
        Rejected["Order is <b>Supplier Rejected</b><br/>reservation released<br/>retailer sees the reason"]
        StockOk{"Enough stock<br/>on hand?"}
        NotEnough["'Product: only X on hand.'<br/>nothing is sent"]
        Invoiced["Invoice <b>Sent</b>, order <b>Invoiced</b><br/>reservation released<br/>on-hand stock reduced"]
        Owes["Retailer's pending amount<br/>goes up by the invoice total"]
        Fulfilled["Invoice <b>Accepted</b>, order <b>Fulfilled</b><br/>retailer's order updated to match"]
        Paid["Pending amount goes down"]
    end

    Place --> Pending --> Review
    Review -- "Can't supply" --> Reject --> Rejected
    Review -- "Supply as ordered" --> Send
    Review -- "Supply differently" --> Edit --> Send
    Send --> StockOk
    StockOk -- No --> NotEnough --> Edit
    StockOk -- Yes --> Invoiced
    Invoiced --> Owes
    Invoiced --> Pdf
    Invoiced --> Accept --> Fulfilled
    Owes --> Pays --> Record --> Paid
```

Notes:
- **Edit Order** changes the invoice only. The retailer's order and your price groups stay as they were until the retailer accepts the invoice.
- **Generate Invoice** (Orders list) is a shorter route to *Send Invoice*. It lets you change quantities only.
- An invoice can't be withdrawn or changed after it's sent.

---

## 3. Order statuses

Every status an order can have, and what moves it on. These are the moves the supplier service allows (`supplier-service/supplier_service/orders/models.py`, `ALLOWED_TRANSITIONS`).

```mermaid
stateDiagram-v2
    state "Pending" as Pending
    state "Supplier Rejected" as Rejected
    state "Invoiced" as Invoiced
    state "In Transit" as InTransit
    state "Fulfilled" as Fulfilled
    state "Cancelled" as Cancelled

    [*] --> Pending: Retailer places the order
    Pending --> Rejected: Supplier rejects it (Supplier Portal)
    Pending --> Invoiced: Supplier sends the invoice (Supplier Portal)
    Pending --> InTransit: Marked in transit (outside this app)
    Pending --> Cancelled: Cancelled (outside this app)
    Invoiced --> InTransit: Marked in transit (outside this app)
    Invoiced --> Fulfilled: Retailer accepts the invoice
    InTransit --> Fulfilled: Retailer accepts the invoice
    Rejected --> [*]
    Cancelled --> [*]
    Fulfilled --> [*]
```

In Supplier Portal, every action on an order (Edit, Reject, Send or Generate Invoice) needs the order to be **Pending**. On any other order, the server answers *Only pending orders can be …*.

---

## 4. Stock

Each product has three numbers: **On Hand**, **Reserved** and **Available** (On Hand − Reserved).

```mermaid
flowchart LR
    New(["New product<br/>with initial stock"]) --> OnHand[("On Hand")]
    Adj["Inventory › Adjust Stock"] --> AdjType{"Added or removed?"}
    AdjType -- "Stock Added" --> OnHand
    AdjType -- "Stock Removed" --> AdjCheck{"No more than<br/>Available?"}
    AdjCheck -- Yes --> OnHand
    AdjCheck -- No --> AdjErr["Refused: reserved stock<br/>can't be removed"]

    Order(["Retailer places an order"]) --> Reserved[("Reserved")]
    Reserved -- "Order rejected" --> Released["Reservation released"]
    Reserved -- "Invoice sent" --> Ship["Reservation released and<br/>invoiced quantity taken off On Hand"]
    Ship --> OnHand
    OnHand -.-> Avail["Available =<br/>On Hand − Reserved"]
    Reserved -.-> Avail
```

Every change to On Hand is written to the product's **Inventory History**: opening stock, adjustments and invoices.

---

## 5. Ledger

A retailer's **pending amount** is: opening balance + invoices + offline orders − payments. A negative amount is an **advance**.

```mermaid
flowchart TD
    subgraph Up["Pending goes up"]
        Opening["Opening balance<br/>set once, when adding the retailer"]
        Inv["Invoice sent<br/>(online retailers)"]
        OffInv["Ledger › Create Invoice<br/>(offline retailer: products, quantities, prices;<br/>an ORD- order and its invoice; stock taken)"]
    end
    subgraph Down["Pending goes down"]
        Pay["Ledger › Record Payment<br/>date, amount, mode, collected by"]
    end

    Opening --> Bal[("Retailer's<br/>pending amount")]
    Inv --> Bal
    OffInv --> Bal
    OffInv -. "Cancel Invoice:<br/>no longer owed, stock back" .-> Bal
    Pay --> Bal

    Bal --> Boxes["Retailer Balances boxes:<br/>Total Pending, Retailers With Pending<br/>(follow the filters)"]
    Pay --> Today["Today's Collections<br/>(whole business)"]
    Inv --> TodayOrd["Today's Orders<br/>(whole business)"]
    OffInv --> TodayOrd

    Pay --> Fix{"Typed it wrong?"}
    Fix -- "It's the last payment" --> EditLast["Payments › Edit Last Payment"] --> Bal
    Fix -- "An older entry" --> NoEdit["Can't be changed in the app"]
```

Offline retailers are added in the ledger (**Add Retailer**), with an optional **A/C No.**: their number in your own ledger book. **Print** on Retailer Balances puts the retailers listed on a sheet for someone's round (their name at the top right, the total outstanding under the Outstanding Amount column). When one joins GodaamPe, **Link to Online Retailer** makes their balance, offline orders and invoices continue under their Retailer Portal account. Online retailers join with a one-time connection code you generate on **Profile**: one code per retailer, used once, within 24 hours.

---

## 6. Prices and retailer settings

How the price and GST on an invoice line are decided.

```mermaid
flowchart TD
    Line(["A line on the invoice"]) --> Changed{"Price changed in<br/>Edit Order?"}
    Changed -- Yes --> UseEdit["Use that price<br/>(this invoice only)"]
    Changed -- No --> Ordered{"Product the retailer<br/>ordered?"}
    Ordered -- Yes --> UseOrder["Use the order's price"]
    Ordered -- "No, added in Edit Order" --> Group{"Price in the retailer's<br/>price group?"}
    Group -- Yes --> UseGroup["Use the group's price"]
    Group -- No --> Type["Supplier types a price"]

    UseEdit --> Sub["Subtotal"]
    UseOrder --> Sub
    UseGroup --> Sub
    Type --> Sub
    Sub --> Gst{"GST charged?<br/>(the retailer's GST Applicable,<br/>unless the invoice says)"}
    Gst -- Yes --> Rate["Each line at its product's<br/>GST rate; the cartage<br/>at the highest"]
    Rate --> Where{"Delivery address in<br/>the supplier's state?<br/>(unless the invoice says)"}
    Where -- Yes --> Split["CGST + SGST,<br/>each half the rate"]
    Where -- No --> Igst["IGST at the rate"]
    Gst -- No --> NoGst["No GST"]
    Split --> Total(["Invoice total"])
    Igst --> Total
    NoGst --> Total
```

A retailer with no price group uses **Standard**. Changing a retailer's price group or GST setting, or a product's GST rate, affects new orders and invoices only.
