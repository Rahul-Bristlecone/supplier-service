# Supplier Service: Architecture and Flows

How the supplier service is put together, and what happens inside it for each piece of business: signing in,
orders, invoices, stock, prices, the ledger and product images. Diagrams are [Mermaid](https://mermaid.js.org/)
(rendered by GitHub, Azure DevOps and most Markdown viewers).

Related: [README.md](README.md) (local development, design notes) ·
[README.PRODUCTION.md](README.PRODUCTION.md) (deployment) ·
[README.EXPLAINED.md](README.EXPLAINED.md) (plain-language overview).

**Contents:**
1. [System context](#1-system-context)
2. [Inside the service](#2-inside-the-service)
3. [Request lifecycle](#3-request-lifecycle)
4. [Data model](#4-data-model)
5. [Flows](#5-flows)
6. [Cross-cutting rules](#6-cross-cutting-rules)
7. [Testing](#7-testing)
8. [Endpoint map](#8-endpoint-map)
9. [Where to change things](#9-where-to-change-things)

---

## 1. System context

```mermaid
flowchart LR
    subgraph sup["Supplier side"]
        app["Supplier Portal desktop app<br/>WinUI 3 / .NET"]
    end
    subgraph ret["Retailer side (other system)"]
        rapp["Retailer apps"] --> rsvc["Retailer service"]
    end
    app -- "HTTPS, JSON under /api" --> proxy["Reverse proxy<br/>TLS, body limit, rate limits"]
    app -- "product image URLs" --> proxy
    proxy --> svc["Supplier service<br/>Flask app on waitress / gunicorn"]
    svc --> db[("PostgreSQL<br/>supplier · retailer · public schemas")]
    rsvc --> db
    svc --> files[("Product image files<br/>UPLOAD_FOLDER/products")]
```

- **The desktop app** is the only client. It talks JSON over HTTPS and sends a bearer token with every request.
- **The supplier service** (this repository folder) holds all the supplier-side business rules.
- **The retailer service** is a separate service (`retailer-service/` in this repository) sharing the same
  database. It owns the `retailer` schema: retailer accounts, their connections to suppliers, invoice acceptances and
  delivery addresses. It reads suppliers, the catalogue and retailers' balances through three views in the `public`
  schema. It also writes to
  supplier tables directly: it inserts orders, marks invoices accepted, marks the connection
  code a retailer connected with as used, and inserts the notifications of a new order and an accepted invoice (it
  can't read them). This service's
  `flask db upgrade` creates those views and grants it exactly that access, at the end of every upgrade
  (`supplier_service/retailers/shared_views.py`, called from `migrations/env.py`). The views must belong to the owner
  of the supplier tables, because a view runs with its owner's rights. The retailer service's
  `sql/02_supplier_access.sql` is an identical copy, which its tests use.
- **Product images** are files on disk today, behind a small storage interface (`catalogue/storage.py`), so they
  can move to blob storage plus a CDN without other changes.

What crosses the boundary between the two services, all in the shared database:

| Direction | Data | Where |
|---|---|---|
| Retailer → supplier | Retailer profiles, supplier connections (and their status) | `retailer.retailers`, `retailer.supplier_connections` |
| Retailer → supplier | New orders (status Pending), inserted directly. **No stock is reserved for them**: `orders/service.py:create_order`, which reserves, is skipped. | `supplier.orders`, `supplier.order_items` |
| Retailer → supplier | Delivery address chosen for an order | `retailer.order_deliveries` |
| Retailer → supplier | Invoice accepted: invoice status Accepted, plus an acceptance row (the order is left as it is: packing fulfils it) | `supplier.invoices.status`, `retailer.invoice_acceptances` |
| Supplier → retailer | Block / activate a retailer | `retailer.supplier_connections.status` |
| Supplier → retailer | Suppliers as retailers see them (verified ones only); the supplier code is their ID on orders and invoices | `public.retailer_supplier_directory` view |
| Supplier → retailer | One-time 6-digit connection codes the supplier generates; connecting marks the newest code with the digits used (`used_at`, `used_by_retailer_id`) | `supplier.supplier_connection_codes` |
| Supplier → retailer | Catalogue, prices, stock as each retailer sees them | `public.retailer_products` view |
| Supplier → retailer | What each retailer owes, line by line, as the ledger counts it (Balances in the Retailer Portal; no notes or void reasons) | `public.retailer_ledger` view |

---

## 2. Inside the service

### Layers

```mermaid
flowchart TD
    http["HTTP request"] --> routes["routes.py (Flask blueprints)<br/>one per area: endpoints, query strings"]
    routes --> schemas["schemas.py<br/>pydantic request models · JSON serializers"]
    routes --> services["service.py<br/>business rules shared by routes"]
    services --> models["models.py<br/>SQLAlchemy tables"]
    routes --> models
    models --> pg[("PostgreSQL")]
    common["common/<br/>security · http helpers · errors · JSON · BaseModel"] -.-> routes
    common -.-> services
```

- **Routes** stay thin. They authenticate (a blueprint-wide `before_request`), parse the body, call service
  functions, commit, and serialize.
- **Schemas** turn camelCase JSON into typed objects (validation errors become a 400 with one readable message) and
  turn models into the JSON the desktop app expects.
- **Services** hold rules that more than one endpoint needs: stock movements, invoicing, pricing, ledger totals,
  sessions, circles.
- **Models** map tables. Every table has `created_at` / `updated_at` (UTC) from `common/base_model.py`.

### Modules

| Module | Tables it owns | What it does |
|---|---|---|
| `auth/` | `suppliers`, `supplier_users`, `supplier_sessions`, `supplier_email_codes` | Register (the supplier and its Owner, with an optional business logo, `logo.py`, and the privacy policy consent), verify the email and reset the password with emailed codes (`email_codes.py`), sign in, refresh tokens (`sessions.py`), sign out, change password, profile and its logo; roles and permissions (`roles.py`) |
| `users/` | none (`supplier_users` is auth's) | The owner's user management: add staff with a role (a Salesman with their circle), rename, change role or circle, deactivate, reset a password |
| `catalogue/` | `categories`, `products`, `product_contents` | Categories (nested), products (a combo's contents among them), product images (`images.py`, `storage.py`), `/media` |
| `inventory/` | `inventory`, `inventory_transactions` | Stock levels; `service.py` is the only code that changes stock, and decides low stock (available at or below the product's `reorder_level`) for the app's red product codes; `combos.py` checks a combo's contents and packs and unpacks combos through it |
| `pricing/` | `price_groups`, `product_prices` | Price groups (Standard is built in), prices with effective dates, the price grid |
| `retailers/` | `retailer_price_groups`, `retailer_settings`, `supplier_connection_codes` | The supplier's retailers: price group, GST on/off, sales area, block/activate; the one-time codes retailers connect with (`connection_codes.py`); the views and grants for the retailer service (`shared_views.py`). Also maps the retailer schema's tables. |
| `orders/` | `orders`, `order_items` | Order list and detail, reject, Edit Order (product lookup, planned quantities) |
| `invoices/` | `invoices`, `invoice_lines` | Drafts and sending invoices: stock check, numbering, GST (`gst.py`: each product's rate, CGST + SGST or IGST) |
| `ledger/` | `ledger_accounts`, `ledger_entries` | What each retailer owes: entries, payments, statement, day book, summary; invoices for offline retailers' orders (`offline_invoices.py`) |
| `circles/` | `circles`, `circle_locations` | Sales areas: State → Circle → Location |
| `dashboard/` | none | Counts and the 15 most recent orders (pending first: the pending ones, then the rest, each read in index order) |
| `notifications/` | `supplier_notifications` | The Notifications page: each user's list of what their role may see, not caused by them, and their read and cleared markers (`supplier_users.notifications_read_at`, `notifications_cleared_at`: Clear All lists only what is newer). Rows are written in the same transaction as what they tell of: a Packer's packing (`invoices/packing.py`), low stock (`inventory/service.py`), and by the retailer service a new order and an accepted invoice |
| `export/` | none | Export My Data, the Owner only: the business's data as sheets of plain cells for the app's Excel workbook; any other role 403 |
| `deletion/` | none | Delete My Data, the Owner only: closes the business, every user anonymised (kept for the records that name them), keeping only its tax and accounting records; any other role 403. Bulk statements, one transaction |
| `common/` | none | Auth helpers, request parsing and paging, error responses, JSON provider, base model, sending email (`mail.py`) |
| `extensions/` | none | `db` (default schema `supplier`), `migrate`, Alembic filters that keep migrations out of other schemas |
| `seed.py` | none | `flask seed-demo`: demo data for development only |

### Startup (`create_app`)

1. Read settings from the environment (`config.py`), apply overrides (tests use these).
2. Check settings: `JWT_SECRET_KEY` must be at least 32 characters; `MAIL_BACKEND` must be `smtp` (with a
   `MAIL_SMTP_HOST` and a known `MAIL_SMTP_SECURITY`), `log` or `memory`; database URLs are used as configured;
   PostgreSQL sessions are pinned to UTC.
3. Install the JSON provider (money as numbers, dates as ISO strings).
4. Initialise SQLAlchemy and Flask-Migrate (with schema-aware Alembic options on PostgreSQL), import every model.
5. Register error handlers, then 11 blueprints (10 under `/api`, plus `/media`).
6. Add the `seed-demo` command and `GET /health`.

---

## 3. Request lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant App as Desktop app
    participant Route as Route (blueprint)
    participant Auth as require_supplier
    participant Schema as Request schema
    participant Svc as Service functions
    participant DB as PostgreSQL
    App->>Route: PUT /api/... with Bearer token and JSON body
    Route->>Auth: before_request
    Auth->>DB: load the user named in the token, with their supplier (one query)
    Auth-->>Route: g.supplier and g.user, or 401 "Your session has expired"
    Route->>Route: @requires(permission): the user's role allows it, or 403
    Route->>Schema: parse_body
    Schema-->>Route: typed request, or 400 with one message
    Route->>Svc: apply the business rules
    Svc->>DB: SELECT ... FOR UPDATE, INSERT, UPDATE
    Route->>DB: COMMIT
    Route-->>App: 200 JSON in camelCase
```

**Errors** always come back as `{ "message": "..." }`, plus `"code"` for the few the app must recognise:

| Raised | Response |
|---|---|
| `ApiError(status, message)` | That status and message (400 rule broken, 404 not found or not yours, 409 conflict, …) |
| `ApiError(status, message, code=...)` | The same, with `"code"`: `email_not_verified` (403), `user_deactivated` (403), `forbidden` (403, the role lacks the permission), `invalid_code` (400), `already_verified` (409), `too_many_requests` (429), `email_not_sent` (503) |
| Validation error in a request body | 400, one message naming the field, e.g. `amount must be greater than 0.` |
| A body that isn't JSON, or JSON nested too deeply to parse (`common/json_provider.py` turns the RecursionError into a ValueError) | Read as an empty body: 400 for the first required field |
| `IntegrityError` (two writers raced past a check) | 409 "This change conflicts with existing data. Refresh and try again.", with a rollback |
| Unknown URL / wrong method / body over 3 MB | 404 / 405 / 413 with a fixed message |
| Anything else | 500 "An unexpected error occurred." |

A request that fails doesn't commit, and its database session is discarded at the end of the request. So a rule that
fails halfway through leaves nothing behind. Deliberate exceptions: when a replaced refresh token is reused, the
session is revoked and committed before the 401; a wrong guess at an emailed code is counted and committed before the
400; and a code is committed before its email is sent (and deleted again if sending fails).

**Wire format:** camelCase keys; enums as strings; paged lists as `{ items, totalCount, page, pageSize }` (page from 1,
page size 1–200, default 20); money as JSON numbers; instants as ISO-8601 UTC ending in `Z`; calendar dates (price
effectivity, ledger days) as `YYYY-MM-DDT00:00:00` with no offset.

---

## 4. Data model

```mermaid
erDiagram
    SUPPLIERS ||--|{ SUPPLIER_USERS : "owner and staff"
    SUPPLIER_USERS ||--o{ SUPPLIER_SESSIONS : "signs in"
    SUPPLIER_USERS ||--o{ SUPPLIER_EMAIL_CODES : "is emailed"
    SUPPLIERS ||--o{ CATEGORIES : owns
    CATEGORIES ||--o{ CATEGORIES : "parent of"
    SUPPLIERS ||--o{ PRODUCTS : sells
    CATEGORIES ||--o{ PRODUCTS : groups
    PRODUCTS ||--o| INVENTORY : "stock level"
    PRODUCTS ||--o{ INVENTORY_TRANSACTIONS : "stock history"
    SUPPLIERS ||--o{ PRICE_GROUPS : defines
    PRICE_GROUPS ||--o{ PRODUCT_PRICES : contains
    PRODUCTS ||--o{ PRODUCT_PRICES : "priced in"
    SUPPLIERS ||--o{ ORDERS : receives
    ORDERS ||--|{ ORDER_ITEMS : lists
    ORDERS ||--o| INVOICES : "invoiced by"
    INVOICES ||--|{ INVOICE_LINES : lists
    SUPPLIERS ||--o{ LEDGER_ACCOUNTS : keeps
    LEDGER_ACCOUNTS ||--o{ LEDGER_ENTRIES : records
    LEDGER_ACCOUNTS ||--o{ ORDERS : "offline orders"
    LEDGER_ACCOUNTS ||--o{ INVOICES : "offline invoices"
    INVOICES ||--o| LEDGER_ENTRIES : "offline order"
    SUPPLIERS ||--o{ CIRCLES : "sales areas"
    CIRCLES ||--o{ CIRCLE_LOCATIONS : contains
    CIRCLES ||--o{ SUPPLIER_USERS : "a Salesman works"
    SUPPLIERS ||--o{ RETAILER_PRICE_GROUPS : assigns
    SUPPLIERS ||--o{ RETAILER_SETTINGS : configures
    SUPPLIERS ||--o{ SUPPLIER_CONNECTION_CODES : "invites retailers with"
    RETAILERS ||--o{ SUPPLIER_CONNECTIONS : "connects to suppliers"
```

`RETAILERS` and `SUPPLIER_CONNECTIONS` are in the retailer service's schema. The supplier schema refers to retailers by
id only (`orders.retailer_id`, `invoices.retailer_id`, `ledger_accounts.retailer_id`, `retailer_*.retailer_id`), with
no foreign keys across schemas.

| Schema | Owner | Contents |
|---|---|---|
| `supplier` | this service, via Alembic (`migrations/`, head `0040`) | every table above except the retailer ones, and `alembic_version` |
| `retailer` | retailer service | `retailers`, `supplier_connections`, `invoice_acceptances`, `order_deliveries`, … (mapped here, never migrated) |
| `public` | shared | views for the retailer side: `retailer_products`, `retailer_ledger` (what each online retailer owes, line by line), `retailer_supplier_directory` (verified suppliers only; a supplier closed with Delete My Data stays there, inactive and without email or phone, so retailers' orders and invoices keep the seller, and leaves `retailer_products`). Created and refreshed at the end of every `flask db upgrade` (`retailers/shared_views.py`); `retailer_products` waits until the retailer service's tables exist |

Conventions:
- Timestamps are stored as UTC in `timestamp without time zone` columns. PostgreSQL sessions run in UTC, so
  database `now()` agrees with Python.
- Money is `NUMERIC(12, 2)` (prices `NUMERIC(10, 2)`); Python uses `Decimal` throughout.
- Stock quantities are integers.
- Each entity belongs to one supplier, directly (`supplier_id`) or through its parent (an order item through its order).

---

## 5. Flows

### 5.1 Signing in and staying signed in

```mermaid
sequenceDiagram
    autonumber
    participant App as Desktop app
    participant API as Supplier service
    participant S as supplier_sessions
    App->>API: POST /api/auth/login (the user's email, password)
    API->>S: new session for the user, generation 0
    API-->>App: access token (JWT) + refresh token "session.0.signature" + profile + user (role)
    App->>API: any /api call with Bearer access token
    Note over API: checks signature, expiry, supplier and user,<br/>that both still exist and are active,<br/>and that the user's role allows the route
    App->>API: POST /api/auth/refresh (refresh token generation 0)
    API->>S: lock the row, generation 0 becomes 1
    API-->>App: new access token + refresh token "session.1.signature"
    App->>API: POST /api/auth/refresh with generation 0 again
    API->>S: stale generation outside the 30 s grace: revoke the session
    API-->>App: 401 "Your session has expired. Please sign in again."
```

- **Users**: everyone who signs in is a `supplier_users` row with a role: the Owner who registered, or staff the
  owner added (section 6, Authorization). A Salesman's row also names their circle (`circle_id`, migration 0033), loaded
  with the user on every request. A session belongs to one user.
- **Access token**: a JWT (HS256, signed with `JWT_SECRET_KEY`) carrying the supplier id (`sub`), the user id (`uid`),
  the user's email, the supplier code and session id. It isn't checked against the session, so it works until it
  expires even after sign-out; deactivating the user stops it at once (the user is loaded on every request).
- **Refresh token**: `<session public id>.<generation>.<HMAC-SHA256>`. The database stores only the current
  generation, no token. A sign-in lasts while it's refreshed at least every `REFRESH_TOKEN_IDLE_DAYS`, and at most
  `REFRESH_TOKEN_MAX_DAYS`.
- **Rotation and reuse**: each refresh returns a new refresh token, and the old one stops working. Presenting a replaced
  token counts as a copy and revokes the session. The exception: within 30 seconds of a rotation, the previous token
  gets the same new token back (two requests refreshing at once).
- **Sign-out** (`/api/auth/logout`) revokes the session. **Changing the password** revokes the user's other
  sessions; **resetting it** (5.1a), or the owner resetting it or deactivating the user, revokes all of them.
  **Signing in** clears that user's ended sessions.
- **Only verified suppliers sign in.** With the right password, a supplier whose email isn't verified gets a 403
  `email_not_verified` and no session (5.1a).
- **The desktop app renews silently**: a minute before the access token expires, and once after a 401, one renewal at
  a time. It signs the user out only when refresh is refused, so the access token stays short
  (`JWT_ACCESS_EXPIRES_MINUTES`, default 15; leave `JWT_EXPIRES_HOURS` unset).

### 5.1a Registering, verifying the email, resetting the password

```mermaid
sequenceDiagram
    autonumber
    participant App as Desktop app
    participant API as Supplier service
    participant C as supplier_email_codes
    participant Mail as SMTP server (or the log)
    App->>API: POST /api/auth/register (profile, password, logo?, privacyPolicyVersion, marketingOptIn?)
    Note over API: new supplier, or replaces a pending one with this email;<br/>consent recorded; email_verified_at stays NULL
    API->>C: code row for (supplier, "verify"): HMAC of the code, attempts 0, expires in 15 min
    API->>Mail: "Your Supplier Portal verification code" (code in the body)
    API-->>App: 201 { email, verificationEmailSent }
    App->>API: POST /api/auth/verify-email { email, code }
    API->>C: lock the row; compare HMACs (a wrong guess: attempts + 1, committed)
    API->>C: right: delete the row
    Note over API: email_verified_at = now
    API-->>App: 200 { email, supplierCode }
    App->>API: POST /api/auth/login
    API-->>App: 200 tokens (5.1)
```

- **Signing in before verifying** (right password, active supplier): no session; a new code is emailed unless one was
  sent less than `EMAIL_CODE_RESEND_SECONDS` ago; 403 `email_not_verified`, whose message says whether a code was just
  sent, was already sent, or couldn't be sent.
- **Resend** (`/api/auth/verify-email/resend`) and **reset request** (`/api/auth/password-reset/request`) answer 204
  without sending for an unknown email (and, for resend, a verified one; for reset, a deactivated supplier), so they
  don't reveal who is registered. Within the cooldown: 429 `too_many_requests`. Sending failed: 503 `email_not_sent`.
- **Reset confirm** (`/api/auth/password-reset/confirm`): the new password is checked first; then the `reset` code.
  The right code sets the password, verifies a pending supplier, and revokes every session (`password_reset`).
- **Codes** (`auth/email_codes.py`): six digits from `secrets.randbelow`, stored as `HMAC-SHA256(JWT_SECRET_KEY,
  "purpose:supplier id:code")`, one row per (supplier, purpose); a new code replaces the row and its attempts. A code
  dies after `EMAIL_CODE_TTL_MINUTES` or `EMAIL_CODE_MAX_ATTEMPTS` wrong guesses. Every wrong outcome, including an
  unknown email, is the same 400 `invalid_code`.
- **Sending** (`common/mail.py`): `MAIL_BACKEND` `smtp` (STARTTLS, implicit TLS or plain, per `MAIL_SMTP_SECURITY`),
  `log` (the default without `MAIL_SMTP_HOST`: the plain-text email is logged as a warning, for development), or
  `memory` (tests). A code is committed before its email goes out, and deleted again if sending fails, so a failed send
  leaves no code and no cooldown. An email is plain text with an HTML version (`multipart/alternative`): the GodaamPe
  logo with its tagline (`common/godaampe-logo.png`, embedded as an inline image; `eng/Generate-EmailLogo.ps1` makes
  it) above the same paragraphs, which `auth/email_codes.py` writes once for both, the code in bold.

### 5.2 An order's life

```mermaid
stateDiagram-v2
    state "Supplier Reject" as SupplierReject
    state "Invoice Sent" as InvoiceSent
    state "In-Transit" as InTransit
    state "Packing In Progress" as Packing
    [*] --> Pending: order placed
    [*] --> InvoiceSent: offline invoice created (Ledger)
    Pending --> SupplierReject: supplier rejects
    Pending --> InvoiceSent: supplier sends the invoice
    Pending --> Cancelled: retailer side
    Pending --> InTransit: older versions
    InvoiceSent --> InTransit: older versions
    InvoiceSent --> Packing: Start Packing
    Packing --> InvoiceSent: Stop Packing, Release
    Packing --> Fulfilled: Finish Packing
    InTransit --> Fulfilled: Finish Packing
    SupplierReject --> [*]
    Cancelled --> [*]
    Fulfilled --> [*]
```

Allowed moves are in `OrderStatus.ALLOWED_TRANSITIONS`. The supplier service rejects, sends the invoice, and moves the
order with its invoice's packing (`invoices/packing.py:follow_packing`); the retailer accepting the invoice doesn't
move it. The API shows statuses under the desktop app's names: `SupplierRejected`, `Invoiced`, `PackingInProgress`,
`InTransit`, `Pending`, `Fulfilled`, `Cancelled`. Invoices are reported `Invoiced` (sent, or an offline one), then
`Accepted` (the retailer accepted it, or an offline one is packed), or `Rejected` or `Cancelled`
(`invoices/schemas.py:api_status`).

**What each event does to stock** (`inventory/service.py`; every on-hand change is logged, so the log always adds up):

| Event | On hand | Reserved |
|---|---|---|
| Order recorded through `create_order` (demo seed) | — | + ordered quantity |
| Order placed from the retailer app (direct insert) | — | — *(nothing reserved today; see §1)* |
| Edit Order (draft saved) | — | — |
| Supplier rejects | — | − ordered quantity |
| Invoice sent | − quantity shipped (including extra and added products) | − ordered quantity (the whole reservation) |
| Manual adjustment (not for a combo: 400) | ± quantity; removal limited to what isn't reserved | — |
| Pack Combo, n packed (`inventory/combos.py`), and a new combo's Initial Stock n (`catalogue/routes.py:create_product`) | each part − its quantity in one × n (limited to what isn't reserved); the combo + n | — |
| Pack Combo, n unpacked | the combo − n (limited to what isn't reserved); each part + its quantity in one × n | — |

Available = on hand − reserved. Rows are locked in product order (`SELECT … FOR UPDATE`), so two writers can't
deadlock. Pack Combo locks the combo's product row first (`combos.py:lock_combo`), then the stock rows, and a change of
what's in the combo locks the same product row, so the two take turns.

### 5.3 From order to invoice (Edit Order, then Send)

```mermaid
sequenceDiagram
    autonumber
    participant App as Desktop app
    participant API as Supplier service
    participant DB as PostgreSQL
    App->>API: GET /api/orders/{id}/product-search?search=wat (as the supplier types)
    API-->>App: up to 20 products to add, each priced for this retailer, with stock
    App->>API: GET /api/orders/{id}/product-lookup?code=WATER (Enter on a code not among them)
    API-->>App: product, the price this retailer pays (or null), stock on hand
    App->>API: PUT /api/orders/{id}/invoiced-quantities (lines)
    API->>DB: save as invoice "DRAFT-{orderId}", status Draft
    API-->>App: order detail with planned quantities and prices
    App->>API: POST /api/invoices (orderId, lines)
    API->>DB: lock stock rows, check on hand for every product shipped
    API->>DB: lock the supplier row, take the next number
    API->>DB: fill lines and totals, release reservation, remove shipped stock
    API-->>App: 201 invoice INV-0001-202611-0001
```

Rules (`invoices/service.py`):
- **Lines**: each is an order line (by id) or a product the supplier adds (by code). An order line may ship 0, the
  ordered quantity, or more ("over-shipping"). An added product needs at least 1 and must be an active product that
  isn't on the order already.
- **Prices**: a line may carry its own price for this invoice only (rounded half-up to paise, above 0, at most
  99,999,999.99). Otherwise it keeps the order's price; an added product takes the price the retailer pays (§5.4).
- **Draft**: lines not sent keep their earlier planned quantity and price. Added products are replaced by the latest
  request. Drafts never appear in invoice lists or counts, can't be opened as invoices, and are deleted if the order is
  rejected.
- **Send**: lines left out ship 0. Nothing ships beyond stock on hand ("Cola: only 50 on hand."). A product with no
  stock record counts as 0 on hand.
- **Number**: `INV-{supplierId:0000}-{yyyymm}-{sequence:0000}`; the sequence restarts each month per supplier. The
  supplier row is locked while the number is taken.
- **GST** (`invoices/gst.py`), unless GST is off for that retailer or for this invoice: each line at its product's
  `gst_rate` (kept on the line as `invoice_lines.gst_rate`), the cartage at the highest rate on the invoice; per rate,
  CGST and SGST at half the rate each within the supplier's state, or IGST at the whole rate to another, each rounded
  half-up to paise. Interstate or not comes from the supplier's state (its GSTIN's code first) and the delivery
  address's, unless the invoice says (`supply_is_interstate`); the invoice stores `interstate` and the three amounts,
  and `tax_amount` is their total. The settings are read when the invoice is filled, so a sent invoice keeps its tax.
  `taxRate` is the lines' rate when they share one, else the tax as a share of what was taxed; an invoice from before
  migration 0042 (`interstate` NULL) reports `GST_RATE` when that explains its stored tax.

### 5.4 What a retailer pays

```mermaid
flowchart TD
    start["Price a product for a retailer"] --> assigned{"Retailer assigned<br/>to a price group?"}
    assigned -- yes --> groupPrice{"That group has a current<br/>price for the product?"}
    assigned -- no --> std{"Standard group has a<br/>current price?"}
    groupPrice -- yes --> useGroup["Use the group's price"]
    groupPrice -- no --> std
    std -- yes --> useStd["Use the Standard price"]
    std -- no --> none["No price: the supplier types one"]
```

"Current" means it started on or before now and hasn't ended before today. Every supplier gets a **Standard** group at
registration; it can't be deactivated. A group with retailers in it can't be deactivated either; move them first.
The same rule ("assigned group, else Standard") decides which group the retailer list shows and how the
`public.retailer_products` view prices the catalogue for the retailer side.

### 5.5 The ledger: what each retailer owes

**Balance** = opening balance + offline orders + online orders (sent invoices, GST included) − payments.
Voided entries don't count. A negative balance means the retailer paid in advance.

- **Accounts**: every connected or invoiced retailer gets an *online* account automatically the first time the ledger
  is listed (two requests creating it at once is harmless). The supplier adds *offline* retailers (not on the
  platform) with their own name and contact details. When an offline retailer onboards, **link** joins the two:
  the offline history and the online invoices share one balance, and the offline account's area moves to the
  retailer's settings if they have none.
- **Entries**: the supplier records an opening balance (one per account), offline orders and payments (with a payment
  mode). Entries are never deleted: a wrong one is **voided** with a reason and stays visible. No entry can be dated
  after today.
- **Offline invoices** (`ledger/offline_invoices.py`): for an offline account the supplier can invoice an order taken
  outside the portal instead of recording just its amount. It makes an order like a portal one, for the account
  (`ledger_account_id`, no `retailer_id`), numbered in the portal orders' series (the retailer service's
  `retailer.order_number_seq`), status `Invoice Sent` until its invoice is packed, and its invoice: the next number in
  the supplier's series, status `Issued` (`Accepted` in the API once packed), GST or none as the supplier chooses, delivered to the account's address. In the same transaction it
  records an `OfflineOrder` entry for the grand total (`invoice_id` links them) and takes the goods out of stock (no
  more than is available). Cancelling it (`POST /api/invoices/{id}/cancel`, or voiding its entry) marks the invoice
  and the order `Cancelled`, voids the entry and returns the stock.
- **Onboarding**: **link** also gives the account's offline orders and invoices the retailer's id, so they become the
  retailer's in the Retailer Portal too (the retailer service shows an `Issued` invoice as accepted). They still count
  once, through their entries: online totals and statements leave out invoices with a `ledger_account_id`.
- **Days** are business days in `BUSINESS_UTC_OFFSET` (India by default). An invoice counts on the business day it
  was sent.

```mermaid
sequenceDiagram
    autonumber
    participant App as Desktop app
    participant API as Supplier service
    App->>API: GET /api/ledger/accounts/{id}/payments?limit=10
    API-->>App: newest payments that count, totalCount, canEdit only on the first
    App->>API: PUT /api/ledger/entries/{entryId} (date, amount, mode, details)
    Note over API: only payments, only the last one that counts,<br/>same rules as recording, date not after today
    API-->>App: the corrected entry
```

- **Recent payments**: newest first by business day, then by when they were recorded. Default 10, at most 50.
- **Editing**: only the retailer's last payment that counts can be corrected in place; its type can't change, and every
  field is replaced (fields left out are cleared). Anything else is voided and re-entered.
- **Statement**: entries between two dates (default: this month so far) with a running balance, starting from what
  was owed before the first date. `all=true` (the app's Retailer Ledger) is the whole history up to `to`: `from` is
  ignored, nothing was owed before, and the response's `from` is the first line's day. Sent invoices appear as
  read-only lines; an invoiced offline order's entry carries its `invoiceId`. Orders carry `orderNumber` and
  `invoiceNumber` (null for an amount-only offline order and any other entry).
- **Day book**: one business day (default today), per retailer: owed at the start, orders and payments that day,
  owed at the end. An opening balance dated that day counts as owed at the start.
- **Summary**: retailers and total due for the same search and filters as the account list; today's orders and
  collections for the whole business.

### 5.6 Product images

```mermaid
sequenceDiagram
    autonumber
    participant App as Desktop app
    participant API as Supplier service
    participant Store as Image storage
    App->>API: POST /api/products/{id}/image (multipart "file")
    Note over API: .png / .jpg / .jpeg, at most 2 MB, header matches,<br/>decodes fully, at most 25 megapixels
    API->>Store: save original "{productId}-{uuid}.png|jpg"
    API->>Store: save 256 px JPEG "{productId}-{uuid}-thumb.jpg"
    API->>API: product.image_filename = new name, commit
    API->>Store: delete the previous image and thumbnail (best effort)
    API-->>App: product with imageUrl and thumbnailUrl
    App->>API: GET /media/products/{file} (no token)
    API-->>App: file, cached for a year
```

- If the commit fails, the new files are deleted and the old image stays.
- The thumbnail honours camera rotation, flattens transparency onto white and drops metadata such as GPS.
- Images uploaded before thumbnails existed get theirs on first request.
- URLs are absolute: `PUBLIC_BASE_URL` behind a proxy, otherwise the request's host.
- Known issue: JPEGs carrying extra pictures (MPO, common from phones) are rejected (see README.PRODUCTION.md §1).

### 5.7 Sales areas (circles)

A supplier divides its market into **circles**, each in one Indian state or union territory (e.g. "North Delhi" in
Delhi), and **locations** within them.
Retailers, connected or offline, are assigned a circle and optionally a location. Location names are unique per supplier,
so naming an existing location in another circle's editor moves it there, with its retailers. A location or circle in
use can't be removed; move its retailers first. The retailer list, the ledger list and the ledger summary can filter
by circle and location.

### 5.8 Connecting a retailer (one-time connection codes)

A retailer connects with a code the supplier generated for it, not with the supplier code. A code is 6 random digits.
Each code connects one retailer, once, within 24 hours, and generating a new code replaces the unused one
(`retailers/connection_codes.py`). Codes neither used nor replaced never share digits (a partial unique index), and
digits are issued again only 30 days after they were last issued, so the retailer service reads the newest row with
the digits typed. Six digits can be guessed, so the retailer service counts each code a retailer sends that no
supplier issued, and after 10 within an hour refuses every code from that retailer until the hour is up. It redeems
the code in the shared database:

```mermaid
sequenceDiagram
    participant S as Supplier (app)
    participant SS as Supplier service
    participant DB as Shared database
    participant RS as Retailer service
    participant R as Retailer (app)
    S->>SS: POST /api/retailers/connection-code
    SS->>DB: lock the supplier row, replace the unused codes, insert new digits (expire in 24 h)
    SS-->>S: 201 { code, expiresAtUtc }
    S-)R: the code, by message or email
    R->>RS: POST /api/retailers/me/suppliers { connectionCode }
    alt not 6 digits
        RS-->>R: 400 Invalid connection code (not counted)
    end
    RS->>DB: lock the retailer row, read its count of wrong codes
    alt 10 wrong codes within the hour
        RS-->>R: 429 Too many wrong codes (try again in N minutes)
    end
    RS->>DB: SELECT the newest code with those digits ... FOR UPDATE
    alt no such code, or its supplier is deactivated or unverified
        RS->>DB: count a wrong code (committed)
        RS-->>R: 404 Invalid connection code
    else already connected (the code stays unused), used, expired or replaced
        RS-->>R: 409 with the reason
    else
        RS->>DB: mark the code used and insert the connection, in one transaction
        RS-->>R: 201 the connection
    end
```

The row lock makes the second of two retailers sending the same code wait, then find it used. The supplier then sees
the retailer under **Retailers** (`retailer.supplier_connections`).

---

## 6. Cross-cutting rules

| Concern | Rule | Where |
|---|---|---|
| Tenancy | Every query is filtered by the signed-in user's supplier. Another supplier's ids answer 404, so their existence isn't revealed. | `current_supplier()` in every route |
| Authorization | Each user has one role (Owner, Manager, Packer, Receptionist, Accountant, Salesman). A route that needs a permission checks the role, read from the database on every request, and answers 403 `forbidden` otherwise; the invoice list, an invoice, circles and the profile are open to every role, limited by role inside (a Packer sees the invoices they pack; a Salesman none). A Salesman's ledger, and their circle list, cover only the circle the owner gave them (`auth/roles.py:ledger_circle`, `ledger/routes.py:_visible_rows`): another circle's account answers 404. The table is in `auth/roles.py` and the README; the client hides what a role can't use from the same table. | `@requires` on routes, `auth/roles.py`, `tests/unit/test_roles.py` |
| Concurrency | Rows that a write depends on are locked: stock (in product order), the supplier row while numbering invoices, the order being invoiced or rejected, the session being refreshed, the payment being edited, the emailed code being checked, the supplier and the user deleting their data, a combo's product row while it is packed, unpacked or its contents change (before its stock rows), the supplier row while a category is put under another. Lost uniqueness races become 409. | `with_for_update` in services and routes |
| Time | Stored in UTC. The business day comes from `BUSINESS_UTC_OFFSET`. Calendar dates from the client keep the day picked, with no shift into UTC. | `ledger/service.py`, `common/http.py` |
| Money | `Decimal` end to end, rounded half-up to paise, sent as JSON numbers | `invoices/service.py`, `common/json_provider.py` |
| Queries per request | A list or detail reads related rows in bulk (a join, an IN query, or an eager load: `joinedload`/`selectinload`), never one query per row, so its statement count doesn't grow with the data. The busiest lists' filter-and-sort pairs have composite indexes (migration 0024). The invoices to pack and Pack Next (a Packer's dashboard asks every minute) read a partial index of the invoices not packed yet, `packed_at IS NULL` (migration 0036), so they don't walk the packed history; invoices accepted before packing existed (migration 0022) still have `packed_at` NULL and stay in it, left out by status (their orders are `Fulfilled`). The dashboard's recent orders, pending first, are two index-ordered reads (the pending ones, then the rest) rather than a sort of every order. The retailer service's Orders list reads `orders (retailer_id, order_date, id)` (migration 0036). A summary of history, such as the Next up queue's record of each retailer, is counted and summed by the database in grouped queries, not by loading the rows (`orders/queue.py`; index on invoice lines by invoice and product, migration 0025). No cross-request caching: prices and stock are always read fresh. | `tests/unit/test_query_counts.py` |
| Statuses | The database keeps the schema's values; the API translates them to the desktop app's enum names | `orders/schemas.py`, `invoices/schemas.py` |
| Validation | One readable message per failed request, naming the field as the client sends it | `common/http.py:_describe` |
| Schema boundaries | Migrations never touch the `retailer` schema, and reflect only `supplier` | `extensions/database.py` |
| Account enumeration | Endpoints that send codes answer the same for unknown emails; every wrong code (or unknown email) gets the same `invalid_code` | `auth/routes.py`, `auth/email_codes.py` |

---

## 7. Testing

```
tests/
  conftest.py            fresh app + database per test; register (verifies via the emailed code)/login helpers;
                         emails go to the memory backend, read with outbox(app) / emailed_code(app, email)
  test_*.py              API tests: real HTTP calls through Flask's test client, one area per file
  unit/
    conftest.py          one shared app, fresh tables and mail outbox per test; `call` fixture (one request = one
                         session); `outbox` fixture
    factories.py         rows built directly (no HTTP, no password hashing); make_supplier(verified=False) for a
                         pending registration
    test_*_service.py    business rules called directly
    test_*_routes.py     endpoint edge cases the API tests don't reach
    test_query_counts.py SQL statements per request: adding rows mustn't add statements (no query per row)
```

- Runs on in-memory SQLite by default; `TEST_DATABASE_URL` runs it on an *empty* PostgreSQL database.
- As of 8 Dec 2026: 1,900 tests pass and 2 are skipped (they need PostgreSQL; 4 without the retailer service checked
  out beside this folder), plus one expected failure (the phone-JPEG issue for product images, a strict `xfail`;
  logos accept those JPEGs). When coverage was last measured (12 Nov 2026, before email verification), every line
  and branch of `supplier_service/` was run by at least one test. Injected bugs in the business rules were caught
  by the tests.

---

## 8. Endpoint map

🔓 = no sign-in needed. Everything else needs `Authorization: Bearer <access token>`.

| Area | Method and path | Purpose |
|---|---|---|
| Health | `GET /health` 🔓 | Database reachable |
| Auth | `POST /api/auth/register` 🔓 | New supplier, pending until verified, with its Standard price group and optional business logo (`{ contentType, data }`, base64 PNG/JPEG ≤ 512 KB). Emails a verification code; returns `{ email, verificationEmailSent }`. Replaces a pending registration with the same email |
| | `POST /api/auth/verify-email` 🔓 | `{ email, code }` → `{ email, supplierCode }`; 400 `invalid_code`, 409 `already_verified` |
| | `POST /api/auth/verify-email/resend` 🔓 | `{ email }` → 204; 429 `too_many_requests`, 503 `email_not_sent` |
| | `POST /api/auth/password-reset/request` 🔓 | `{ email }` → 204 (emails a reset code); 429, 503 as above |
| | `POST /api/auth/password-reset/confirm` 🔓 | `{ email, code, newPassword }` → 204; ends every session, verifies a pending supplier; 400 `invalid_code` |
| | `POST /api/auth/login` 🔓 | Tokens and profile; 403 `email_not_verified` (and a new code emailed) for a pending supplier |
| | `POST /api/auth/refresh` 🔓 | New token pair for a refresh token |
| | `POST /api/auth/logout` 🔓 | End the refresh token's session |
| | `POST /api/auth/change-password` | Also ends the other sessions |
| | `GET /api/auth/me` | The signed-in user and their role |
| | `GET`, `PUT /api/supplier/profile` | Company profile (`PUT`: Owner) |
| | `GET /api/supplier/profile/logo` | The business logo (sent at registration or changed since), as the image (`Cache-Control: no-store`); 404 when none |
| | `PUT /api/supplier/profile/logo` | Upload or replace the logo (`{ logo: { contentType, data } }`, the registration checks); 204. Owner |
| | `DELETE /api/supplier/profile/logo` | Remove the logo; 204, also when there was none. Owner |
| | `GET /api/supplier/profile/export?sections=` | Export My Data, Owner only: `{ sheets: [{ name, columns, rows }] }` in a fixed order, any of `account`, `users`, `products`, `inventory`, `retailers`, `orders`, `invoices`, `ledger` (default all). Any other role: 403 `forbidden` *Only the owner can export the business's data.*, whatever it asks for. 400 for an unknown section. 20 statements for everything |
| | `POST /api/supplier/profile/delete` | Delete My Data, Owner only: `{ password }` (the owner's own) → 204, and the token is refused from then on. Any other role: 403 `forbidden` *Only the owner can delete the business's data.*, before the body is read, changing nothing. The business closes for good (`suppliers.deleted_at`): every user is anonymised ("Former user", an `.invalid` placeholder email, no usable password), deactivated and signed out, personal data and business data no one needs are erased, pending orders are rejected, the tax and accounting records are kept, the retailer catalogue view drops it, and the directory view keeps only what names it as the seller. 400 *Enter your password to delete your data.* or *The password is incorrect.*, changing nothing. 32 statements, signing in included, whatever the data |
| Dashboard | `GET /api/dashboard` | Counts and recent orders |
| Categories | `GET /api/categories` · `GET /api/categories/all` · `POST /api/categories` · `PUT /api/categories/{id}` · `POST /api/categories/{id}/deactivate` | Search and paging on the list |
| Products | `GET /api/products` · `GET /api/products/all` · `POST /api/products` · `PUT /api/products/{id}` · `POST /api/products/{id}/deactivate` | List: `search`, `categoryId`, `status`, `sortBy` (name, category, uom, stock, status), `sortDir`; `all`: the active products for a combo's contents; `contents` on POST and PUT |
| | `POST /api/products/{id}/image` · `DELETE /api/products/{id}/image` | Multipart field `file` |
| Media | `GET /media/products/{file}` 🔓 | Image files, cached for a year |
| Inventory | `GET /api/inventory` · `GET /api/inventory/summary` · `POST /api/inventory/{productId}/adjust` · `POST /api/inventory/{productId}/pack` · `POST /api/inventory/{productId}/unpack` · `GET /api/inventory/{productId}/history` | Summary values stock at Standard prices; pack and unpack a combo |
| Pricing | `GET`, `POST /api/pricegroups` · `PUT /api/pricegroups/{id}` · `POST /api/pricegroups/{id}/deactivate` | Standard is listed first |
| | `GET /api/pricegroups/matrix` · `GET /api/pricegroups/{id}/prices` · `PUT`, `DELETE /api/pricegroups/{id}/prices/{productId}` | Grid of active products × groups; `effectiveFrom` defaults to today |
| Retailers | `GET /api/retailers` · `PUT /api/retailers/{id}/price-group` · `PUT /api/retailers/{id}/gst` · `PUT /api/retailers/{id}/area` · `POST /api/retailers/{id}/block` · `POST /api/retailers/{id}/activate` | List: `search`, `circleId`, `locationId` |
| | `GET`, `POST /api/retailers/connection-code` | The code a retailer connects with: `{ code, expiresAtUtc }` (nulls when none works); `POST` generates a new one (201) and replaces the unused one |
| Circles | `GET /api/circles/states` · `GET`, `POST /api/circles` · `PUT`, `DELETE /api/circles/{id}` | A circle with its locations |
| Orders | `GET /api/orders` · `GET /api/orders/{id}` · `POST /api/orders/{id}/reject` | List: `search`, `status`, `circleId`, `locationId` (the retailer's area; an unlinked offline order's ledger account's: `circles/service.py:in_area`, shared with invoices), `sortBy` (date, status), `sortDir` |
| | `GET /api/orders/{id}/product-search?search&limit` · `GET /api/orders/{id}/product-lookup?code=` · `PUT /api/orders/{id}/invoiced-quantities` | Edit Order: Add Line's suggestions and lookup, then save the draft |
| Invoices | `GET /api/invoices` · `GET /api/invoices/{id}` · `POST /api/invoices` | Sending turns the draft (if any) into the invoice; `gstApplicable` charges GST on it or not (null: the retailer's setting, which it doesn't change). The list includes offline invoices (`ledgerAccountId` filters one retailer's); `circleId`, `locationId` (as on orders: `circles/service.py:in_area`) and `status` (the label a row reports: Invoiced, Accepted, Rejected, Cancelled) filter it |
| | `POST /api/invoices/{id}/cancel` | Cancels an offline invoice: entry voided, stock returned |
| | `POST /api/invoices/{id}/send-to-packer` | Send to Packer: an invoice that can be packed (`packing.can_be_packed`) that no one is packing, to one active Packer or (null) any packer |
| | `GET /api/invoices/to-pack` · `POST /api/invoices/to-pack/next` · `POST /api/invoices/{id}/packing/start`, `/stop`, `/take-over`, `/finish` | Packing (`invoices/packing.py`): the invoices not packed yet (Invoiced, or Accepted while the order isn't fulfilled), oldest first; the order follows (Packing In Progress, then Fulfilled); Start reserves one for 2 hours, only its packer finishes or stops it, one at a time; the Owner and Managers take over or release. A Packer's `GET /api/invoices` is the ones they packed, without amounts |
| Ledger | `GET /api/ledger/accounts` · `GET /api/ledger/summary` | `search`, `circleId`, `locationId`, `type` (online, offline), `dues=true`; the list is in A/C No. order (`routes.py:account_number_order`: digits by value, so 2, 2A, 3, 10; no number last, by name), or `sortBy` balance or lastPayment with ties in that order |
| | `GET /api/ledger/accounts/all` · `POST /api/ledger/accounts` · `PUT /api/ledger/accounts/{id}` · `POST /api/ledger/accounts/{id}/link` | Offline accounts, and linking one to its online retailer |
| | `GET /api/ledger/accounts/{id}/statement?from=&to=&all=` · `GET /api/ledger/daybook?date=` | Running balance (`all=true`: the whole history); one day per retailer |
| | `POST /api/ledger/accounts/{id}/entries` · `POST /api/ledger/entries/{id}/void` | Record and void entries |
| | `GET /api/ledger/accounts/{id}/payments?limit=` · `PUT /api/ledger/entries/{id}` | Recent payments; correct the last one |
| | `GET /api/ledger/invoice-products?search=&limit=` · `POST /api/ledger/accounts/{id}/invoices` | Offline invoices: products with Standard price and availability; issue an invoice for an offline retailer |
| Notes | `GET`, `POST /api/notes` · `PUT`, `DELETE /api/notes/{id}` | Notes about retailers (a ledger account, online or offline): `ledger.view`, a Salesman's circle only; the latest added or edited first |
| Notifications | `GET /api/notifications` · `POST /api/notifications/read` · `POST /api/notifications/clear` | Any signed-in user: the newest 50 notifications their role may see and haven't cleared (`{ items, unreadCount }`), moving their read marker forward (`{ upTo }` → 204), and Clear All, moving their cleared marker (and read marker) forward (`{ upTo }` → 204). README.md › Notifications |
| Users | `GET`, `POST /api/users` · `PUT /api/users/{id}` · `POST /api/users/{id}/reset-password` | Owner only: the business's users and their roles |

---

## 9. Where to change things

| Change | Place |
|---|---|
| Move images to Azure Blob / S3 | Add a class next to `LocalImageStorage` in `catalogue/storage.py` and select it in `get_storage()` with `IMAGE_STORAGE`. Routes, the database and the app don't change. |
| Reserve stock for retailer orders | The retailer service inserts orders directly today. Route them through `orders/service.py:create_order` (for example from an endpoint the retailer service calls), which records the order and reserves stock. |
| The views the retailer service reads | `retailers/shared_views.py`, and the same change in the retailer service's `sql/02_supplier_access.sql` (`tests/unit/test_shared_views.py` compares them). `flask db upgrade` applies them. To rename, remove or reorder a view column, `DROP VIEW` in a migration first. |
| A new stock movement | Go through `inventory/service.py:record_movement`, never update `inventory` directly, so the history stays complete. |
| A new table or column | A model in the area's `models.py`, then `flask db migrate` and review the generated file (schema `supplier` on PostgreSQL). |
| A new table or column with personal or business data | Decide what Delete My Data does with it (`deletion/service.py`: erase, keep for the records, or anonymise) and what Export My Data shows of it (`export/service.py`). `tests/test_delete_my_data.py` searches every text column for the deleted people's details. |
| A new endpoint | The area's `routes.py`; request model and serializer in its `schemas.py`; scope every query to `current_supplier()`. |
| A new role, or a change to what a role may do | `auth/roles.py` (`ALLOWED`), the client's `Models/UserModels.cs` (`Permissions`), `tests/unit/test_roles.py` and the README's table. A new endpoint is open to every role until it has `@requires(...)`, and `test_roles.py` fails until it's listed there |
| A new setting | `config.py`, `.env.example`, and the table in README.PRODUCTION.md §4. |
| Email text, or another way to send email | The texts are in `auth/email_codes.py:_PARAGRAPHS` (one list for the plain text and the HTML); the HTML layout and the logo are in `common/mail.py`, and so is sending (add a backend next to `smtp`/`log`/`memory` and allow it in `config.py`). |
