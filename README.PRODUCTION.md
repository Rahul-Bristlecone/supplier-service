# Supplier Service: Production Release Guide

_Last updated: 25 December 2026._

## Cart holds and confirmed orders

1. Pause writes in both services. Back up the database and review pending orders against stock. Revision 0045 recalculates reserved units for products with pending orders, including older online orders. Resolve any pre-existing shortages before promising more stock.
2. With the Retailer schema already migrated, run `flask db upgrade` in Supplier-Service. Check revision 0047 (head), the refreshed `public.retailer_products` view and grants to `retailer_svc`. Revision 0045 is the cart-hold change; the current head also includes later supplier schema changes. For a new installation, run the retailer migrations and repeat the supplier upgrade to refresh the shared views. If the supplier login cannot grant access, apply the updated `Retailer-Service/sql/02_supplier_access.sql` as the database owner.
3. Set `CART_HOLD_MINUTES` in Retailer-Service (default 15, range 1–1440). Deploy the two services together before resuming writes. Existing carts start without holds. An explicit change or checkout will check stock. Deploy updated clients for the countdown and inventory breakdown.
4. Verify stock using two retailer accounts. A hold reduces what the second account can order. Removing the line releases it. No scheduled expiry process is required.

For rollback, pause ordering and restore a consistent service and database snapshot. Dropping the holds table discards active holds and does not reverse any confirmed orders.

How to deploy, configure, upgrade and run the supplier service in production. For local development see
[README.md](README.md); for how the service is built and how requests flow through it see
[ARCHITECTURE.md](ARCHITECTURE.md).

| | |
|---|---|
| Package | `supplier-service` 0.1.0 (`pyproject.toml`) |
| Database revision | `0047` (head): `flask db current` should print `0047 (head)` after an upgrade |
| Runtime | Python 3.11+ (developed on 3.13), PostgreSQL, a WSGI server behind an HTTPS reverse proxy |
| Clients | Supplier portal in the GodaamPe app (`../src/Portals/Supplier`) |
| Tests | 2,050 passed, 2 skipped (PostgreSQL only), 1 expected failure (24 Dec 2026) |

---

## 1. Resolve before the first production release

These are open items, not configuration. Each one needs a decision or a change before real suppliers use the system.

| # | Item | Why it matters | What to do |
|---|---|---|---|
| 1 | **Retailer orders don't reserve stock** | The retailer service places orders by inserting rows straight into `supplier.orders` and `supplier.order_items` (its `sql/02_supplier_access.sql` grants it that). This skips `orders/service.py:create_order`, the code that reserves stock. So a pending retailer order sets nothing aside: the supplier's "available" figure is too high, and two shops can order the last units. Sending the invoice still checks stock on hand, so nothing ships that isn't there. | Decide where reservation happens: for example, the retailer service calls a supplier endpoint that uses `create_order`, or the reservation is made another way. |
| 2 | **Product image storage** | Images are files on the server's disk (`UPLOAD_FOLDER/products`). That only works with one server, has no CDN, and is lost with the machine. `IMAGE_STORAGE` supports only `local`. | Add an Azure Blob (or S3) backend in `catalogue/storage.py` with a CDN in front. Nothing else changes (database column, API, desktop app). Until then: one server, and back up the folder. |
| 3 | **Login rate limiting** | The service has none, so `POST /api/auth/login` can be brute-forced. Emailed codes allow 5 guesses each and one email a minute per supplier, but every registration sends an email, so `register` can be used to send many. | Rate-limit `/api/auth/login`, `/api/auth/register`, `/api/auth/refresh`, `/api/auth/verify-email` (and `/resend`) and `/api/auth/password-reset/*` at the reverse proxy or API gateway, per client address. |
| 4 | **Access token lifetime** | The desktop app renews its access token with the refresh token, so the token can be short. An access token isn't checked against its session, so after sign-out or a password change it works until it expires. An `.env` made before the app refreshed may still set `JWT_EXPIRES_HOURS=8`. | Remove `JWT_EXPIRES_HOURS` and keep `JWT_ACCESS_EXPIRES_MINUTES=15`. Roll out the app version that refreshes first: an older app signs its user out whenever the access token expires. |
| 5 | **Phone photos rejected** | Many phones save JPEGs that carry extra pictures (MPO, e.g. "Ultra HDR"). Pillow reads them as `MPO`, and the upload check rejects them as "not a valid PNG or JPEG image". | Decide whether to accept them (fix `_checked_thumbnail` in `catalogue/images.py`). A strict `xfail` test, `test_a_jpeg_carrying_extra_pictures_is_accepted`, tracks it. |
| 6 | **`requirements.txt` is a legacy list** | It can diverge from the authoritative dependency list in `pyproject.toml`. | Install from `pyproject.toml` (`pip install .`); update or regenerate `requirements.txt` when dependencies change. |
| 7 | **Email delivery** | New suppliers must verify their email with an emailed code before they can sign in, and password resets are emailed. Without `MAIL_SMTP_HOST` nothing is sent: the emails, codes included, go to the service's log, so nobody can register or reset a password. | Get an SMTP account (your mail provider, or a transactional service such as Amazon SES, SendGrid or Azure Communication Services), set the `MAIL_*` settings (§4), and set up SPF/DKIM for the `MAIL_FROM` domain so the emails aren't marked as spam. |

---

## 2. What you are deploying

```
Desktop app ──HTTPS──▶ reverse proxy (TLS, limits) ──HTTP──▶ supplier service (waitress / gunicorn)
                                                                 │            │
                                                                 ▼            ▼
                                                      PostgreSQL (shared)   product image files
                                                      supplier · retailer · public schemas
```

- **One Python process (or a few workers)** serving the Flask app `wsgi:app`. It is stateless apart from product image
  files, so more workers need no sticky sessions.
- **A PostgreSQL database shared with the retailer service.** This service owns the `supplier` schema. It reads the
  retailer service's `retailer` schema and writes one column there (`supplier_connections.status`, for block/activate).
  In the other direction, the retailer service reads suppliers, products and balances through three views in `public`, inserts
  orders into `supplier.orders` / `supplier.order_items`, and updates order and invoice statuses.
- **A folder of product images** (`UPLOAD_FOLDER/products`), served by the service itself at `/media/products/<file>`.

Deploy the whole `supplier-service` folder: `supplier_service/` (the code), `migrations/` (database changes),
`wsgi.py` (server entry point), `pyproject.toml` (dependencies). `tests/` is needed only to run the tests.

---

## 3. Requirements

| Component | Requirement |
|---|---|
| Python | 3.11 or newer (developed and tested on 3.13) |
| PostgreSQL | The database the retailer service uses; its `retailer` schema must exist. Local development uses PostgreSQL 17. |
| WSGI server | Windows: `waitress`. Linux: `gunicorn`. Neither is a dependency of the package; install one. |
| Reverse proxy | Terminates HTTPS; must allow request bodies of at least 3 MB (image uploads). |
| Disk | Space for product images until image storage moves to the cloud (each upload ≤ 2 MB, plus a small thumbnail). |

---

## 4. Configuration

All settings are environment variables. `wsgi.py` also reads a `.env` file in the working folder, but variables
already set in the environment win, so prefer real environment variables or your platform's secret store.

### Settings

| Variable | Required | Default | Production guidance |
|---|---|---|---|
| `DATABASE_URL` | **Yes** | `postgresql+psycopg2://supplier:supplier@localhost:5432/supplier_service` | The shared database. PostgreSQL URL schemes, including provider-supplied driver suffixes, are normalized to Psycopg 2. |
| `JWT_SECRET_KEY` | **Yes** | none (startup fails) | At least 32 random characters: `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Same value on every instance. Changing it signs everyone out. Keep it in a secret store. |
| `JWT_EXPIRES_HOURS` | No | unset | Leave unset. The older, hours-based access token lifetime, used only when `JWT_ACCESS_EXPIRES_MINUTES` is unset (see §1, item 4). |
| `JWT_ACCESS_EXPIRES_MINUTES` | No | unset (15 minutes if both are unset) | `15`. Access token lifetime; the desktop app renews the token with its refresh token. It takes precedence over `JWT_EXPIRES_HOURS`. |
| `REFRESH_TOKEN_IDLE_DAYS` | No | `7` | A sign-in ends if its refresh token isn't used for this long. |
| `REFRESH_TOKEN_MAX_DAYS` | No | `30` | A sign-in never lasts longer than this. |
| `GST_RATE` | No | `0.18` | Only the rate invoices sent before migration 0042 were charged at, to report their `taxRate`. New invoices charge each product's own GST rate. |
| `BUSINESS_UTC_OFFSET` | No | `+05:30` | The supplier's business day for ledger dates, as `+HH:MM` / `-HH:MM`. A bad value stops startup. |
| `PUBLIC_BASE_URL` | **Yes, behind a proxy** | unset | The public HTTPS origin, e.g. `https://supplier-api.example.com`. Image URLs are built from it. Unset, they use the address the service sees (e.g. `http://127.0.0.1:5000`), which clients can't load. |
| `UPLOAD_FOLDER` | Recommended | `<service folder>/uploads` | A folder outside the deployment, so releases don't replace it. Images go in its `products` subfolder. |
| `IMAGE_STORAGE` | No | `local` | Only `local` exists today (§1, item 2). |
| `MAIL_SMTP_HOST` | **Yes** | unset | The SMTP server that sends verification and password reset codes. Unset, emails are written to the log instead and never reach anyone (§1, item 7). |
| `MAIL_SMTP_PORT` | No | `587` | `587` for STARTTLS, `465` for implicit TLS. |
| `MAIL_SMTP_SECURITY` | No | `starttls` | `starttls`, `ssl` (implicit TLS, port 465) or `none` (never in production). Anything else stops startup. |
| `MAIL_SMTP_USERNAME`, `MAIL_SMTP_PASSWORD` | Usually | unset | The SMTP login; the service logs in only when a username is set. Keep the password in a secret store. |
| `MAIL_FROM` | **Yes, with SMTP** | `GodaamPe <no-reply@localhost>` | The From header, e.g. `GodaamPe <no-reply@example.com>`: an address your SMTP account may send as, on a domain with SPF/DKIM. |
| `MAIL_TIMEOUT_SECONDS` | No | `10` | How long to wait for the SMTP server. The request that sends the email waits too. |
| `MAIL_BACKEND` | No | `smtp` when `MAIL_SMTP_HOST` is set, else `log` | Forces `smtp` or `log`. `smtp` without `MAIL_SMTP_HOST` stops startup. |
| `EMAIL_CODE_TTL_MINUTES` | No | `15` | How long an emailed code works. The email says so. |
| `EMAIL_CODE_RESEND_SECONDS` | No | `60` | Wait before another code for the same supplier and purpose (sign-in, resend, reset request). The app's messages say "a minute", so keep it at about that. |
| `EMAIL_CODE_MAX_ATTEMPTS` | No | `5` | Wrong guesses after which a code stops working. |
| `HOST`, `PORT`, `FLASK_DEBUG` | **Never in production** | | Used only by `python run.py`, the development server. |

### Fixed limits (in `config.py`, not configurable)

| Limit | Value |
|---|---|
| Largest request body | 3 MB (larger requests get 413) |
| Largest product image | 2 MB, and at most 25 megapixels once decoded |
| Thumbnail size | 256 px on the longer side (JPEG) |
| Refresh race grace period | 30 seconds (two refreshes with the same token at once both succeed) |
| Database connections | SQLAlchemy defaults: a pool of 5 per process plus up to 10 overflow, checked before use (`pool_pre_ping`): enough for a process's threads (4 under gunicorn, 8 under waitress, §6) |

---

## 5. Database

### Schemas

| Schema | Owner | This service |
|---|---|---|
| `supplier` | this service | Creates and migrates every table here (plus `alembic_version`). The retailer service also writes some of them: it inserts orders and order lines, and updates order and invoice status. |
| `retailer` | retailer service | Reads `retailers`, `supplier_connections`, `invoice_acceptances`, `order_deliveries`. Updates `supplier_connections.status`. Never creates, alters or drops anything. |
| `public` | shared | The three views the retailer service reads: `retailer_supplier_directory`, `retailer_products` and `retailer_ledger`. `flask db upgrade` creates and refreshes them (see *Shared views* below). |

### Roles (recommended)

Use one role to run migrations (owns the `supplier` schema; must own `public.retailer_products` if that view
exists) and a separate, smaller role for the running service. Example for the runtime role, with names to adjust:

```sql
GRANT USAGE ON SCHEMA supplier TO supplier_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA supplier TO supplier_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA supplier TO supplier_app;

GRANT USAGE ON SCHEMA retailer TO supplier_app;
-- Retailer accounts: only the columns this service reads (retailers/models.py, Retailer), not the password hash,
-- the logo or the privacy policy consent.
GRANT SELECT (id, retailer_code, business_name, contact_person, email, phone, address, city, state, country,
              postal_code, gst_number, created_at, updated_at) ON retailer.retailers TO supplier_app;
GRANT SELECT ON retailer.supplier_connections, retailer.invoice_acceptances, retailer.order_deliveries TO supplier_app;
GRANT UPDATE (status, updated_at) ON retailer.supplier_connections TO supplier_app;  -- block / activate
GRANT USAGE ON SEQUENCE retailer.order_number_seq TO supplier_app;  -- numbers offline orders in the portal's series
```

Grants on "all tables" only cover tables that exist. Re-run them after a release whose migration adds tables, or
set `ALTER DEFAULT PRIVILEGES` for the migration role.

`retailer.retailers` is granted column by column. A role that was granted the whole table by an earlier version of
this guide keeps it until it is revoked, so run `REVOKE SELECT ON retailer.retailers FROM supplier_app;` before the
column grant. The list must match the columns `Retailer` maps in `supplier_service/retailers/models.py`, less the
deferred `password_hash`, which is never read: loading a retailer selects every one of them, so a missing column
fails those requests with "permission denied". `tests/unit/test_retailer_grant.py` checks the two agree.

### Migrations

Run from the `supplier-service` folder, with `DATABASE_URL` pointing at the migration role. `JWT_SECRET_KEY` must
be set too: these commands start the app, which refuses to start without it.

```powershell
flask --app supplier_service db upgrade     # applies every pending migration; safe to run when there are none
flask --app supplier_service db current     # expect: 0047 (head)
```

On PostgreSQL the first run creates the `supplier` schema and keeps Alembic's version table in it.

Migration `0015` (email verification) adds `suppliers.email_verified_at` and marks every existing supplier verified
(with its registration time), so nobody already registered has to verify. It adds the `supplier_email_codes` table:
re-run the runtime role's grants afterwards (§5, *Roles*). It also makes `public.retailer_supplier_directory` list
verified suppliers only.

Migration `0016` (connection codes) adds `supplier_connection_codes`: retailers now connect with a one-time code the
supplier generates, not the supplier code. The upgrade's last step grants the retailer service's login SELECT and
`UPDATE (used_at, used_by_retailer_id)` on it (§5, *Shared views*); re-run the runtime role's grants too.

Migration `0017` (users and roles) adds `supplier_users` and makes each supplier's account its Owner, with the same
email and password, so everyone signs in as before. Sessions move to the owners (nobody is signed out).
`supplier_email_codes` is recreated per user, so a code emailed just before the upgrade stops working; `suppliers`
loses `password_hash`. Re-run the runtime role's grants afterwards (§5, *Roles*): `supplier_users` is new.

Migration `0018` (offline invoices) lets an invoice belong to an offline retailer's ledger account instead of an
order: `invoices.order_id` and `retailer_id` become nullable, with a check constraint that every invoice is one kind or
the other, and `invoices` gains `ledger_account_id`, `cancelled_at` and `cancel_reason`; `ledger_entries` gains
`invoice_id`. No new tables, so no new grants; the retailer service's access doesn't change.

Migration `0019` (offline orders) gives offline invoices orders: `orders.retailer_id` becomes nullable and `orders`
gains `ledger_account_id`; every invoice has an order again. Offline invoices made under 0018 get an order each,
numbered from `retailer.order_number_seq`, so when there are any, the migration role needs `USAGE` on that sequence
(the retailer service's migration creates it); without the sequence it numbers after the highest `ORD-` in use. The
running service needs `USAGE` on it too (§5, *Roles*), or creating an offline invoice fails.

Migration `0020` (reorder level) adds `products.reorder_level` (10 for existing products): the app shows a product's
code in red when its available stock is at or below it. No new tables or grants.

Migration `0021` (cartage) adds `invoices.cartage` (0 for existing invoices). The retailer service reads that column
for the retailer's invoice, so run this migration before you restart a retailer service of the same release.

Migration `0022` (packing) adds `invoices.packed_by_user_id` (a foreign key to `supplier_users`) and
`invoices.packed_at`: who marked an invoice packed, and when. Existing invoices aren't packed. No new tables or grants;
the retailer service doesn't read them.

Migration `0023` (packing reservations) adds `invoices.packing_by_user_id` (a foreign key to `supplier_users`) and
`invoices.packing_started_at`: who started packing an invoice, and when (Start Packing reserves it for 2 hours).
Invoices already packed get their packer and packing time as both. No new tables or grants.

Migration `0024` (query indexes) adds six composite indexes and changes nothing else: on `orders` (supplier, order
date; supplier, status), `invoices` (supplier, invoice date; retailer, invoice date), `ledger_entries` (account, entry
date) and `inventory_transactions` (product, created). They serve the order, invoice and to-pack lists, the dashboard
and Next up queue, ledger statements and stock history (and the retailer service's invoice list). Each `CREATE INDEX`
blocks writes to its table while it builds, inside the upgrade's transaction: moments at today's sizes, so run it in
the release's maintenance stop (step 5 below). No new tables or grants.

Migration `0025` (invoice line product index) adds one composite index, `invoice_lines` (invoice, product), and
changes nothing else. The Next up queue, which the Supplier Portal's widget asks for every 2 minutes, adds up each
queued retailer's invoiced units by matching each order item to its invoice line by product; the index keeps that a
lookup rather than a search through every invoice that has the product. Its `CREATE INDEX` blocks writes to
`invoice_lines` while it builds, like 0024's. No new tables or grants.

Migration `0026` (registration consent) adds three columns to `suppliers` and changes nothing else:
`privacy_policy_version` (the GodaamPe Privacy Policy version accepted at registration), `privacy_policy_accepted_at`
(when) and `marketing_opt_in` (whether the person asked for promotional offers and new product launches; server
default false). Existing suppliers get NULL, NULL and false. Registration now refuses a body without
`privacyPolicyVersion` (400), so deploy this release together with the desktop app that sends it. No new tables or
grants; the views the retailer service reads don't include the new columns.

Migration `0027` (Delete My Data) adds two nullable columns and changes nothing else: `suppliers.deleted_at` (when the
owner closed the business with Delete My Data, which deletes every user's data with it) and `supplier_users.deleted_at`
(when a user's data was deleted; before Delete My Data became the owner's alone, staff could delete their own). Both
are NULL for existing rows. It also replaces both shared views in place, keeping their columns, types and grants:
`retailer_supplier_directory` keeps a closed supplier, because retailers' orders and invoices name the seller through
it, but gives NULL for its `contact_email` and `contact_phone`; `retailer_products` leaves a closed supplier's
products out (it now joins `supplier.suppliers`). Where a view doesn't exist yet, the refresh at the end of the upgrade
creates it. No new tables or grants: the runtime role already has `DELETE` on the supplier tables and
`UPDATE (status, updated_at)` on `retailer.supplier_connections`, which closing a business uses. Deploy this release
with the desktop app that has the Delete My Data button; an older app simply doesn't offer it.

Migration `0030` (HSN codes and e-way bill numbers) adds three nullable columns and changes nothing else:
`categories.hsn_code` and `invoice_lines.hsn_code` (4 to 8 digits; an invoice line keeps the code its product's
category gave it when invoiced) and `invoices.e_way_bill_number` (12 digits, from Generate Invoice, Send Invoice or
Create Invoice). Existing rows get NULL: no category has an HSN code until someone sets one, and earlier invoices print
the HSN Code column blank and E-Way Bill No. as "-". No new tables or grants; the views the retailer service reads don't
include the new columns, and the retailer service doesn't read them. An older app ignores the new fields, so a category
saved from it loses its HSN code: release the desktop app with this version.

Migration `0031` (A/C No.) adds one nullable column and changes nothing else: `ledger_accounts.account_no`, the
retailer's number in the supplier's own ledger book (up to 20 characters, unique per supplier ignoring case, checked by
the API). Existing accounts get NULL: none. No new tables or grants, and the retailer service doesn't read it. An older
app doesn't send `accountNo`, and the API then keeps the number, so editing a retailer from it doesn't clear one.

Migration `0032` (6-digit connection codes) makes new connection codes 6 random digits instead of `XXXX-XXXX-XXXX`.
It drops the unique constraint on `supplier_connection_codes.code` (digits are issued again 30 days after they were last
issued) and adds a plain index on `code` and the partial unique index `uq_supplier_connection_codes_open_code` (codes
neither used nor replaced never share digits). It also marks every code not yet used or replaced as replaced, so after
the upgrade each supplier's **Profile** shows no code until it generates a 6-digit one, and a retailer typing an old
code is told it has expired. Used rows keep their old codes. No new tables or grants. Release it with retailer-service's
migration `0008` (which limits wrong codes) and this version of the desktop app: older Retailer Portals can't type a
6-digit code.

Migration `0033` (the Salesman role) adds one nullable column and changes nothing else: `supplier_users.circle_id`
(indexed, a foreign key to `circles`), a Salesman's circle. Existing users get NULL: every role but Salesman has none.
The role itself is a value of `supplier_users.role`, so it needs no schema change. A Salesman sees only that circle's
ledger and records its payments; they can't see the catalogue, which now needs `catalogue.view` (every other role has
it). No new tables or grants, and the retailer service doesn't read the column. Release the desktop app with this
version: an older app doesn't offer the role, and doesn't hide the pages a Salesman can't use (the service refuses them).

Migration `0034` (notes about retailers) adds one table and changes nothing else: `retailer_notes` (a ledger account,
the description, when it was added and last edited), for the app's Notes page. The retailer service doesn't read it,
so it needs no grant. An older app has no Notes page; nothing else changes for it.

Migration `0035` (where Bill To prints) adds one column and changes nothing else: `ledger_accounts.bill_to_position`,
`'Right'` (the default, so every retailer's invoices print as before) or `'Left'`, set in the app's Customize Retailer ›
Printing and sent with the invoice detail. The retailer service doesn't read it. An older app doesn't offer the choice
and prints Bill To on the right; saving Customize Retailer from it leaves the column as it was.

Migration `0036` (to-pack and retailer order indexes) adds two indexes and changes nothing else:
- `invoices (supplier_id, invoice_date, id) WHERE packed_at IS NULL`, a partial index of the invoices no one has
  finished packing. The invoices to pack (a Packer's dashboard asks for them every minute) and Pack Next read it oldest
  first, instead of walking every invoice the supplier has ever packed through 0024's index on the same columns (kept
  for the invoice list). It also holds the invoices that will never be packed: drafts, cancelled and rejected ones,
  and those retailers accepted before `0022` (packing), when accepting fulfilled the order: their `packed_at` stayed
  NULL. The to-pack queries still leave those out by status, as before; they only cost the index a little space.
- `orders (retailer_id, order_date, id)`: the retailer service's Orders list, a retailer's orders newest first. The
  table is this service's, so the index is declared and migrated here; the retailer service works without it, only
  more slowly for a retailer with many orders.

Each `CREATE INDEX` blocks writes to its table while it builds, like 0024's: run it in the release's maintenance stop.
No new tables or grants.

Migration `0037` (notifications) adds one table, two columns, one index and two grants:
- `supplier_notifications`: what the app's Notifications page lists (a new order, an accepted invoice, a Packer's
  packing, low stock), with its index on `(supplier_id, created_at, id)`. Written by this service and, for a new order
  and an accepted invoice, by the retailer service, which may only insert rows (`GRANT INSERT` on the table and
  `USAGE` on `supplier_notifications_id_seq`, granted by the shared-views step below; the retailer service's
  `sql/02_supplier_access.sql` has them too). The retailer service's release that places orders and accepts invoices
  with notifications needs this migration and the grants first: upgrade this service, then deploy it.
- `supplier_users.notifications_read_at`, each user's read marker, set to the migration's time for every existing
  user, so nothing from before the release shows as unread.
- `orders.rejected_at`, when the supplier rejected the order, set to `updated_at` for the orders already rejected.
  The retailer service dates its *order rejected* notifications by it.
- `ix_orders_retailer_id_rejected_at_rejected`, a partial index on `orders (retailer_id, rejected_at)` holding only
  the rejected orders (`WHERE status = 'Supplier Reject'`): the retailer service looks up a retailer's recent
  rejections on every poll of its notifications, and this keeps that from reading the retailer's other orders. It is
  small (rejected orders only), but like any `CREATE INDEX` it blocks writes to `orders` while it builds.

The table starts empty, and the two `UPDATE`s touch every user and every rejected order once: quick, but run them in
the maintenance stop with the rest. An older app has no Notifications page; nothing else changes for it.

Migration `0038` (product batch and expiry) adds three nullable columns to `products`: `batch_number`, `expiry_type`
and `expiry_date`, with no default and no backfill, so PostgreSQL changes only the catalogue (no table rewrite). An
older app doesn't send them, and an update that leaves them out keeps them. No new grants.

Migration `0039` (payment notifications) adds one nullable column to `supplier_notifications`, `ledger_entry_id`, with a
foreign key to `ledger_entries`: the payment a `payment_recorded` notification tells of (a Salesman recorded it; the
Owner and Managers are told). No default and no backfill, so PostgreSQL changes only the catalogue; adding the foreign
key checks the table's existing rows, all null. The retailer service's inserts name their columns and leave it null:
its grants are unchanged, and it can keep running through the upgrade. An older app lists the new kind as it lists any
it doesn't know, without opening it.

Migration `0040` (combos) creates one table, `product_contents`: what's in a combo the business packs from other
products (`combo_product_id`, `part_product_id`, `quantity`; unique per combo and part, both foreign keys to
`products`, and an index on `part_product_id`). It starts empty and touches no existing table. The retailer service
doesn't read it: a retailer orders a combo like any product, so its grants are unchanged and it can keep running
through the upgrade. An older app shows a combo as an ordinary product, without Pack Combo; editing a product there
leaves its contents as they are (it doesn't send them).

Migration `0043` (Clear All on the Notifications page) adds one nullable column and changes nothing else:
`supplier_users.notifications_cleared_at`, each user's cleared marker. NULL for every user, so every list stays as it
was until someone uses Clear All. Upgrade before starting this release: it reads the column whenever it loads a user,
so without it every signed-in request fails. The retailer service doesn't read it, so its grants are unchanged and it can keep
running through the upgrade. An older app has no Clear All; it lists what the service sends, so a user who cleared in
the new app sees the cleared list there too.

Migration `0047` removes `products.mrp` and `products.cost_price`. Migration `0046` first copied those existing
product values into the initial legacy inventory lots; those lot values remain in place. MRP and cost are now optional
lot data entered on stock receipt, and a blank receipt value remains NULL rather than inheriting a product default.
Downgrading 0047 recreates the nullable product columns and fills them from each product's latest received lot.

### Shared views

The retailer service reads suppliers, products and retailers' balances only through three views,
`public.retailer_supplier_directory`, `public.retailer_products` and `public.retailer_ledger`. Without them it fails with
`relation "public.retailer_supplier_directory" does not exist` (or `retailer_ledger`, on Balances).

**`flask db upgrade` creates them.** At the end of every upgrade that reaches the newest revision on PostgreSQL, it
creates or updates the views and grants the retailer service's `retailer_svc` login its access (the views; inserting
orders and notifications; updating order and invoice status). This happens in its own transaction after the migrations, and also when
there was nothing to migrate. The statements are in `supplier_service/retailers/shared_views.py`. The retailer
service's `sql/02_supplier_access.sql` holds an identical copy; a test compares them.

`retailer_supplier_directory` lists only suppliers whose email is verified (`suppliers.email_verified_at IS NOT
NULL`): a registration that is still pending isn't a supplier retailers can connect to.

The products view also reads the retailer service's `retailer.supplier_connections`. So on a new database:

1. **Retailer service, as the database admin:** `sql/01_retailer_schema.sql` creates the `retailer_svc` login and the
   `retailer` schema.
2. **Retailer service:** `flask --app wsgi db upgrade` creates the retailer tables.
3. **Supplier service:** `flask --app supplier_service db upgrade` creates the supplier tables, then the views and
   the grants.

The supplier service can go first instead. It then creates only the directory view and logs a warning
(`Skipped view public.retailer_products: …`). Run its `flask db upgrade` once more after the retailer migration.

Things to know:
- Run `flask db upgrade` as the owner of the supplier tables. Views run with their owner's rights; the retailer
  service's own login can't read the supplier tables, and mustn't be able to.
- `CREATE OR REPLACE VIEW` can only add columns at the end. A migration that renames, removes or reorders a view
  column must `DROP VIEW` first; the refresh at the end of the upgrade creates it again.
- `flask db upgrade --sql` (offline SQL) doesn't include the views: run `sql/02_supplier_access.sql` after it.

> **Never run `flask seed-demo` against production.** It creates a demo supplier with a published password
> (`demo@supplier.com` / `Password@123`) and 14 fake retailers in the retailer service's schema.

---

## 6. Install and run

### Docker (Linux)

Build the image from the service directory. The runtime stage contains the installed production dependencies and service
code only; it runs as UID 10001 and has a Docker health check on `/health`.

```sh
docker build -t supplier-service:local .
docker run --rm --env-file .env supplier-service:local flask --app wsgi db upgrade
docker run --rm --env-file .env -p 5000:8000 \
  --mount type=volume,source=supplier-media,target=/app/uploads supplier-service:local
```

Run the migration command once for each release, before starting the new image; containers do not migrate at startup.
The media volume keeps product images across container replacement. Back it up with the database. Set `DATABASE_URL` to
a database hostname reachable from the container (`localhost` means the container itself). The `.env` command above is
for a local deployment; provide production secrets through the runtime's secret manager, never the image or build
arguments.

### GitHub Actions deployment

`.github/workflows/ci-cd.yml` runs the full test suite and builds, health-checks and scans the Docker image on pushes and
pull requests. A push to the repository's default branch publishes
`<DOCKER_USERNAME>/<DOCKER_REPOSITORY>:supplier-service-<commit-sha>` to Docker Hub, then updates
`backend/supplier-service/deployment.yaml` on `main` in `Rahul-Bristlecone/godaampe-infra`.
The checkout steps seed a valid SHA-256 workspace with the matching `origin` and an empty initial commit; otherwise
`actions/checkout` would recreate it with its SHA-1 default.

Configure repository secrets `DOCKER_USERNAME`, `DOCKERHUB_TOKEN` and `DEPLOY_TOKEN`, plus the repository variable
`DOCKER_REPOSITORY` (the Docker Hub repository name without the username). Set `DOCKER_USERNAME` to your Docker Hub
username and `DOCKERHUB_TOKEN` to a Docker Hub access token with permission to push images. In GitHub, add them under
**Settings → Secrets and variables → Actions**. `DEPLOY_TOKEN` needs permission to push to the infrastructure
repository. Its deployment manifest must already use
`<DOCKER_USERNAME>/<DOCKER_REPOSITORY>` as the image repository. The workflow deliberately fails if the manifest or
matching image is missing; it does not silently create or guess deployment configuration. Database migrations are
handled by the infrastructure deployment process, which must apply them before rolling out the image.

### Windows (waitress)

```powershell
cd supplier-service
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install .
pip install waitress

waitress-serve --listen=127.0.0.1:5000 --threads=8 wsgi:app
```

### Linux (gunicorn)

```bash
cd supplier-service
python3 -m venv .venv && . .venv/bin/activate
pip install . gunicorn

gunicorn --workers 4 --worker-class gthread --threads 4 --bind 127.0.0.1:5000 wsgi:app
```

Threads (`gthread`), not gunicorn's default sync workers: a request can wait up to `MAIL_TIMEOUT_SECONDS` (10 s) on
the mail server (registration, password reset), and with sync workers each such wait holds a whole process. 4
processes of 4 threads serve 16 requests at once; each process's database pool (5, plus up to 10 overflow) covers its
threads. The service keeps no per-process state between requests (sessions, codes and reservations are in the
database), so threads need nothing else; waitress above is threaded too.

Run the server from the `supplier-service` folder (where `wsgi.py` is), under a service manager that starts it at
boot and restarts it if it stops: for example a Windows service wrapper such as NSSM, or systemd on Linux.

Do **not** use `python run.py` or `flask run` in production. They start Flask's development server, and with
`FLASK_DEBUG=1` its interactive debugger, which lets anyone who can reach it run code on the server.

---

## 7. Reverse proxy and HTTPS

The service speaks plain HTTP and should listen on `127.0.0.1` only. Put a reverse proxy in front of it (IIS with
ARR, nginx, Azure App Service / Front Door, …) that:

- **Terminates HTTPS** and forwards to `http://127.0.0.1:5000`.
- **Allows request bodies of at least 3 MB.** Defaults are often lower (nginx: 1 MB, so set `client_max_body_size 3m;`).
- **Rate-limits sign-in**: `/api/auth/login`, `/api/auth/register`, `/api/auth/refresh`, `/api/auth/verify-email`,
  `/api/auth/verify-email/resend`, `/api/auth/password-reset/request`, `/api/auth/password-reset/confirm`.
- **Writes access logs.** The service itself logs only warnings and errors, not each request.

Set `PUBLIC_BASE_URL` to the proxy's public origin, so image URLs point at it.

Paths that need no sign-in: `/health`, `/media/products/*`, `/api/auth/login`, `/api/auth/register`,
`/api/auth/refresh`, `/api/auth/logout`, `/api/auth/verify-email`, `/api/auth/verify-email/resend`,
`/api/auth/password-reset/request`, `/api/auth/password-reset/confirm`. Everything else under `/api` needs
`Authorization: Bearer <token>`.

`/media/products/*` responses carry a one-year cache header. File names are new for every upload, so a proxy or
CDN can cache them safely.

---

## 8. Point the desktop app at production

In `SupplierPortal/appsettings.json` (copied next to the app's executable):

```json
{ "Api": { "SupplierServiceBaseUrl": "https://supplier-api.example.com/", "TimeoutSeconds": 30, "UseMockBackend": false } }
```

Keep the trailing `/`. The `SUPPLIER_PORTAL_API_URL` environment variable, if set to a valid URL, overrides the
file. The app's Settings page shows which backend it is using.

---

## 9. Release checklist

1. **Test the build** on the release commit:
   ```powershell
   pip install ".[dev]"
   pytest                     # expect: all passed, 1 xfailed
   ```
   Optionally also against an *empty* PostgreSQL database: set `TEST_DATABASE_URL` and run `pytest` again. The
   tests create and drop every table, so pytest refuses a database that has any.
2. **Back up** the database and the image folder (§11).
3. **Deploy** the new `supplier-service` folder. Keep `UPLOAD_FOLDER` and the environment settings outside it.
4. **Install** dependencies: `pip install .` (and the WSGI server, if it's a new environment).
5. **Stop** the service. This avoids old code running against a newer database.
6. **Migrate**: `flask --app supplier_service db upgrade`, then `db current` shows `0047 (head)`. The output ends
   includes `Created or updated view(s): public.retailer_supplier_directory, public.retailer_products, public.retailer_ledger.` If it warns
   that it skipped `retailer_products`, see §5, *Shared views*. If the release adds tables (0015 adds
   `supplier_email_codes`, 0016 `supplier_connection_codes`, 0017 `supplier_users`), re-run the runtime role's grants
   (§5, *Roles*).
7. **Start** the service. For the release that brings email verification, set the `MAIL_*` settings first (§4).
8. **Smoke test**:
   - `GET https://<host>/health` returns `200 {"status": "ok"}` (this also checks the database connection).
   - Sign in from the desktop app; the dashboard loads. After 0017, sign in as an owner and open **Users**.
   - Open a product that has an image; the picture loads (if it doesn't, check `PUBLIC_BASE_URL`).
   - Ask for a password reset code for an account whose mailbox you can read; the email arrives within a minute.
9. **Watch the logs** for the first hour (§11).

### Rollback

- **Code**: redeploy the previous folder and restart.
- **Database**: the safest path is restoring the backup from step 2. Every migration also has a downgrade
  (`flask --app supplier_service db downgrade <revision>`), but a downgrade can drop data that the newer version
  stored. For example, going back below `0027` drops when suppliers were closed and users deleted with Delete My
  Data: their rows stay anonymised and nobody can sign in with them, but the retailers' directory view shows closed
  suppliers' placeholder email (and empty phone) again, their remaining products (inactive, unpriced) are back in the
  catalogue view, and deleted users are back on their owners' Users page. Below `0043` drops what each user cleared
  with Clear All (their cleared notifications are listed again, read). Below `0040` drops what's in every combo
  (the combos stay as products, with the stock packed so far, and can no longer be packed or unpacked). Below `0039` drops which payment each
  Salesman's payment notification is about (the notifications stay, and the app no longer opens them). Below `0038` drops every product's batch
  number and expiry. Below `0037` deletes every notification,
  every user's read marker and when each order was rejected (and the rejected orders' index); roll the retailer service back to its release before
  notifications first, since it reads `orders.rejected_at` and writes notifications. Below `0036` drops two indexes and nothing
  else (the to-pack list and the retailer service's Orders list get slower). Below `0035` drops where each retailer's Bill To
  prints (they all print on the right again). Below `0034` deletes every note about
  retailers (export them first: Export My Data, Ledger). Below `0033` drops Salesmen's circles: give
  every Salesman another role on the Users page first, because older code doesn't know the role and allows them
  nothing. Below `0032` restores the unique constraint
  on connection codes, which fails once two codes share digits (delete or renumber the older rows first). Below `0026` drops the privacy policy consent and marketing choice recorded at
  registration; below `0019` deletes offline orders (their invoices keep their lines); below `0018`
  deletes every offline invoice (their ledger entries stay as plain
  offline orders); below `0017` deletes every staff account (owners keep their passwords on the
  supplier row) and the emailed codes; below `0016` drops the connection codes; below `0015` drops the emailed codes and the record of who verified their email,
  and the older code has no verification check, so registrations still pending become ordinary accounts that can
  sign in. Below `0014` drops the logos suppliers sent at registration, and below `0013` drops `supplier_sessions`,
  which signs everyone out.

---

## 10. Security checklist

- [ ] `JWT_SECRET_KEY`: random, at least 32 characters, from a secret store, the same on every instance.
- [ ] `MAIL_SMTP_HOST` is set (otherwise verification codes are written to the log), `MAIL_SMTP_SECURITY` isn't
      `none`, and `MAIL_SMTP_PASSWORD` comes from a secret store.
- [ ] HTTPS only. The desktop app's URL starts with `https://`.
- [ ] The service listens on `127.0.0.1` (or a private network) only; the proxy is the only way in.
- [ ] Sign-in endpoints are rate-limited at the proxy.
- [ ] The development server and `FLASK_DEBUG` are never used.
- [ ] `flask seed-demo` has not been run; the demo account doesn't exist.
- [ ] The runtime database role has only the grants in §5.
- [ ] Backups of the database and the image folder are scheduled and a restore has been tried.

Behaviour to be aware of:

- **Access tokens can't be revoked.** Signing out, a password change or reset, or a revoked session stops
  *refresh*, but an access token already issued keeps working until it expires (8 hours with today's setting).
- **A password reset ends every session** of the supplier (a password change ends all but the current one).
- **Codes are stored as HMACs** under `JWT_SECRET_KEY`, never in clear; rotating the key invalidates codes already
  sent. Asking for a code (resend, password reset) answers the same for an unknown email as for a known one, and
  every wrong code gets the same answer. Registration still says when a *verified* account has the email (409).
- **A copied refresh token signs everyone out of that session.** Using a refresh token that has already been
  replaced (outside the 30-second grace period) revokes the session. Both the copy's holder and the real user must
  sign in again. A warning is logged.
- **Product images are public by URL.** The media route needs no sign-in because the app's image control can't send
  a token. File names contain a random 32-character id, so they can't be guessed.
- **Every query is scoped to the signed-in supplier.** Another supplier's ids answer 404, not 403.

---

## 11. Operations

### Health check

`GET /health` returns `{"status": "ok"}` after running `select 1` on the database. Point the load balancer or
uptime monitor at it. If the database is unreachable it fails with HTTP 500.

### Logs

The service writes Python `logging` warnings to standard error. Capture the WSGI server's output. Messages to
watch for:

| Message | Meaning |
|---|---|
| `Refresh token reused: session … revoked.` | A replaced refresh token was used. Possibly a copied token, possibly a client bug. |
| `Integrity error: …` | Two requests changed the same data at once. The second got 409 "This change conflicts with existing data". |
| `Email not sent: MAIL_SMTP_HOST is not set. To: … Subject: …` | No SMTP server is configured: the whole email, code included, was logged instead of sent. Expected in development; in production, set `MAIL_SMTP_HOST` (and treat the logs as holding live codes). |
| `Email to … (…) not sent through host:port.` (with a traceback) | The SMTP server refused or couldn't be reached. The user got "We couldn't send the email just now" (or, at registration, `verificationEmailSent: false`). Check the `MAIL_*` settings and the provider. |
| `Could not delete product image …` / `Could not create thumbnail …` | A file operation failed. The request still succeeded; a stray file may be left behind. |

### Backups

- **Database**: the whole shared database, coordinated with the retailer service team, since orders and invoices
  refer to retailer ids in the `retailer` schema.
- **Images**: the `UPLOAD_FOLDER/products` folder, with the same schedule. A database restored without its image
  files shows products whose pictures don't load.
- **Delete My Data** removes data from the live database and image folder at once, but backups keep it until they
  expire. The privacy policy promises removal from active systems within 30 days, so keep backups no longer than
  that, or apply deletions again after restoring an older backup (the `deleted_at` columns record what was deleted,
  but not the data it replaced: restoring brings that back).

### Scaling

- More threads or workers on one server: no changes needed, up to 15 threads per process (its pool's 5 plus 10
  overflow; a thread beyond that waits up to 30 s for a connection, then fails).
- More than one server: needs shared image storage first (§1, item 2), and the same `JWT_SECRET_KEY` everywhere.
- Each worker process keeps its own pool of up to 15 database connections. Size PostgreSQL's `max_connections`
  for all workers on all servers, plus the retailer service.

### Rotating `JWT_SECRET_KEY`

Change it on every instance and restart. Every access token and refresh token stops working, so all users must
sign in again. Do it outside working hours.

---

## 12. Known limitations

- Orders placed from the retailer app don't reserve stock (§1, item 1).
- Product images live on local disk only (§1, item 2).
- No rate limiting on sign-in (§1, item 3).
- No endpoint to list a supplier's sign-ins or end one from another device. A password change ends all the others.
- A registration that is never verified stays in `supplier.suppliers` (it can't sign in and retailers can't see it)
  until its email registers again; nothing deletes abandoned registrations.
- A supplier's email address can't be changed, so there is no re-verification.
- A supplier closed with Delete My Data stays in `public.retailer_supplier_directory` (inactive, without email or
  phone), so that retailers' orders and invoices keep the seller's name, code, address and GSTIN. The retailer service
  lists a retailer's suppliers from that view, so a closed one still shows there, as blocked, until the retailer
  service leaves inactive suppliers out of that list.
- Sending an email happens inside the request, so a slow SMTP server slows registration, sign-in of a pending
  supplier, resend and reset requests (up to `MAIL_TIMEOUT_SECONDS`).
- Order statuses `In-Transit`, `Fulfilled` and `Cancelled` are set by the retailer side, not here.
- Invoice status `Rejected` (set by the retailer side) isn't in the desktop app's status list yet.
- Stock is whole numbers. The app's form accepts decimals, and the service rejects them.
