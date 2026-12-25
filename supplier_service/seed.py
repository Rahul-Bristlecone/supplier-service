"""`flask seed-demo`: the desktop client's mock data set (Services/Mock/MockDatabase.cs), in Postgres.

Also inserts 14 demo retailers (codes RTL-D00001...) into the retailer schema."""

import random
from datetime import datetime, time, timedelta
from decimal import Decimal

import click
from flask.cli import with_appcontext
from sqlalchemy import DateTime, bindparam, inspect, select, text
from werkzeug.security import generate_password_hash

from supplier_service.auth.models import Supplier, SupplierUser
from supplier_service.auth.roles import Role
from supplier_service.catalogue.models import Category, Product
from supplier_service.circles.models import Circle, CircleLocation
from supplier_service.common.base_model import naive_utcnow, utcnow
from supplier_service.extensions.database import db
from supplier_service.inventory.models import ReferenceType, TransactionType
from supplier_service.inventory.service import new_inventory, record_movement
from supplier_service.invoices.schemas import InvoiceLineInput
from supplier_service.invoices.service import send_invoice
from supplier_service.orders.models import OrderStatus
from supplier_service.orders.service import create_order, reject_order
from supplier_service.pricing.models import STANDARD_GROUP, PriceGroup, ProductPrice
from supplier_service.retailers import connection_codes
from supplier_service.retailers.models import (
    Retailer,
    RetailerPriceGroup,
    RetailerSettings,
    RetailerStatus,
    SupplierConnection,
)

DEMO_EMAIL = "demo@supplier.com"
DEMO_PASSWORD = "Password@123"
# The demo business's staff, one per role (auth/roles.py), all with DEMO_PASSWORD. The owner is DEMO_EMAIL, Asha Verma.
# The desktop client's demo data (Services/Mock/MockDatabase.cs) has the same accounts.
DEMO_STAFF = (
    ("manager@supplier.com", "Meera Iyer", Role.MANAGER),
    ("packer@supplier.com", "Ravi Kumar", Role.PACKER),
    ("reception@supplier.com", "Sunita Rao", Role.RECEPTIONIST),
    ("accounts@supplier.com", "Arjun Mehta", Role.ACCOUNTANT),
    ("sales@supplier.com", "Vikram Singh", Role.SALESMAN),  # works DEMO_CIRCLE
)
# The demo's one circle and its locations: every other retailer is in it, and it is the demo Salesman's round.
DEMO_CIRCLE = ("Pune Central", "Maharashtra", ("Shivajinagar", "Deccan"))

CATEGORIES = [
    ("Beverages", None), ("Soft Drinks", "Beverages"), ("Juices", "Beverages"),
    ("Snacks", None), ("Chips", "Snacks"), ("Dairy", None), ("Household", None),
]
PRICE_GROUPS = [("Standard", Decimal("1.00")), ("Gold", Decimal("0.95")), ("Platinum", Decimal("0.90"))]
# GST rates (%) other than the default 18 for the demo products of these categories, so invoices show more than one.
CATEGORY_GST_RATES = {"Dairy": Decimal("5"), "Juices": Decimal("5")}
CATALOGUE = [
    ("Cola 500ml", "Bottle", "Soft Drinks"), ("Lemon Soda 500ml", "Bottle", "Soft Drinks"),
    ("Orange Fizz 1L", "Bottle", "Soft Drinks"), ("Mango Juice 1L", "Carton", "Juices"),
    ("Apple Juice 1L", "Carton", "Juices"), ("Mixed Fruit Juice 200ml", "Pack", "Juices"),
    ("Salted Chips 100g", "Pack", "Chips"), ("Masala Chips 100g", "Pack", "Chips"),
    ("Cheese Puffs 80g", "Pack", "Snacks"), ("Roasted Peanuts 250g", "Pack", "Snacks"),
    ("Whole Milk 1L", "Carton", "Dairy"), ("Butter 500g", "Block", "Dairy"),
    ("Cheddar Cheese 200g", "Block", "Dairy"), ("Plain Yogurt 400g", "Cup", "Dairy"),
    ("Dish Soap 750ml", "Bottle", "Household"), ("Laundry Detergent 2kg", "Pack", "Household"),
    ("Paper Towels 6pk", "Pack", "Household"), ("Mineral Water 1L", "Bottle", "Beverages"),
    ("Green Tea 25 bags", "Box", "Beverages"), ("Instant Coffee 200g", "Jar", "Beverages"),
    ("Energy Drink 250ml", "Can", "Soft Drinks"), ("Tonic Water 300ml", "Bottle", "Soft Drinks"),
    ("Coconut Water 330ml", "Carton", "Juices"), ("Tortilla Chips 200g", "Pack", "Chips"),
    ("Trail Mix 300g", "Pack", "Snacks"), ("Cream 250ml", "Carton", "Dairy"),
    ("Glass Cleaner 500ml", "Bottle", "Household"), ("Trash Bags 30ct", "Roll", "Household"),
    ("Sparkling Water 500ml", "Bottle", "Beverages"), ("Iced Tea 500ml", "Bottle", "Beverages"),
]
RETAILERS = [
    "Green Valley Mart", "City Fresh Grocers", "Metro Supermarket", "Daily Needs Store", "Sunrise Retail",
    "Harbor Foods", "Corner Basket", "Urban Pantry", "Value Hub", "Family Mart", "Prime Provisions",
    "Lakeside Stores", "Hilltop Grocers", "Royal Retail",
]
CITIES = [("Pune", "411005"), ("Mumbai", "400050"), ("Nashik", "422005"), ("Nagpur", "440012")]
STREETS = [
    "MG Road, Shivaji Nagar", "FC Road, Deccan", "Linking Road, Bandra West",
    "College Road, Gangapur", "Wardha Road, Dhantoli", "Station Road, Camp",
]


@click.command("seed-demo")
@with_appcontext
def seed_demo_command() -> None:
    """Create the demo supplier (demo@supplier.com / Password@123, and one staff account per role) with catalogue,
    retailers and orders."""
    if db.session.scalar(select(Supplier.id).filter_by(email=DEMO_EMAIL)) is not None:
        click.echo(f"{DEMO_EMAIL} already exists; nothing to do.")
        return
    supplier = seed_demo()
    db.session.commit()
    # A retailer can connect with this one, once, for a day; the Profile page generates the next.
    code = connection_codes.generate(supplier.id)
    click.echo(f"Seeded {DEMO_EMAIL} / {DEMO_PASSWORD} (supplier code {supplier.supplier_code}).")
    click.echo("Staff, same password: " + ", ".join(f"{email} ({role})" for email, _, role in DEMO_STAFF) + ".")
    click.echo(f"Connection code for one retailer: {code.code} (works once, for 24 hours).")


def seed_demo() -> Supplier:
    rng = random.Random(42)
    password_hash = generate_password_hash(DEMO_PASSWORD)
    today = datetime.combine(utcnow().date(), time.min)

    supplier = Supplier(
        email=DEMO_EMAIL, supplier_code=Supplier.generate_supplier_code("Acme Distribution Pvt Ltd"),
        company_name="Acme Distribution Pvt Ltd", contact_person="Asha Verma", phone="+91 98765 43210",
        address="42 Industrial Estate, Phase II", city="Pune", state="Maharashtra", country="India",
        postal_code="411001", gst_number="27ABCDE1234F1Z5",
        email_verified_at=naive_utcnow(),  # demo accounts are verified: they can sign in at once
    )
    db.session.add(supplier)
    db.session.flush()
    users = {
        role: SupplierUser(
            supplier_id=supplier.id, email=email, display_name=name, role=role, is_active=True,
            password_hash=password_hash,
        )
        for email, name, role in ((DEMO_EMAIL, supplier.contact_person, Role.OWNER), *DEMO_STAFF)
    }
    db.session.add_all(users.values())

    circle_name, state, location_names = DEMO_CIRCLE
    circle = Circle(supplier_id=supplier.id, name=circle_name, state=state)
    db.session.add(circle)
    db.session.flush()
    locations = [CircleLocation(supplier_id=supplier.id, circle_id=circle.id, name=name) for name in location_names]
    db.session.add_all(locations)
    db.session.flush()
    users[Role.SALESMAN].circle_id = circle.id

    categories: dict[str, Category] = {}
    for name, parent in CATEGORIES:
        categories[name] = Category(supplier_id=supplier.id, category_name=name, parent_category=categories.get(parent))
        db.session.add(categories[name])

    groups = [
        PriceGroup(supplier_id=supplier.id, group_name=name, description=f"{name} tier pricing", is_default=name == STANDARD_GROUP)
        for name, _ in PRICE_GROUPS
    ]
    db.session.add_all(groups)
    db.session.flush()

    products, inventories, prices = [], {}, {}
    for index, (name, uom, category) in enumerate(CATALOGUE, start=1):
        product = Product(
            supplier_id=supplier.id, product_code=f"P{index:04d}", product_name=name,
            description=f"{name} – supplier catalogue item.", category=categories[category], unit_of_measure=uom,
            gst_rate=CATEGORY_GST_RATES.get(category, Decimal("18")),
        )
        db.session.add(product)
        db.session.flush()
        products.append(product)

        inventory = new_inventory(product.id)
        db.session.add(inventory)
        record_movement(
            inventory, TransactionType.STOCK_ADDED, rng.randint(40, 599),
            reference_type=ReferenceType.OPENING_STOCK, remarks="Opening stock",
        )
        inventories[product.id] = inventory

        base_price = Decimal(rng.randint(20, 899)) / 10
        for group, (_, factor) in zip(groups, PRICE_GROUPS):
            unit_price = (base_price * factor).quantize(Decimal("0.01"))
            prices[group.id, product.id] = unit_price
            db.session.add(ProductPrice(
                price_group_id=group.id, product_id=product.id, unit_price=unit_price,
                effective_from=today - timedelta(days=90),
            ))

    # Retailers belong to the retailer service. The demo creates its own (ids come from that schema's
    # sequence, so they can't collide with real retailers) and connects them to the demo supplier.
    retailers, group_of = [], {}
    for index, name in enumerate(RETAILERS, start=1):
        city, pin = CITIES[(index - 1) % len(CITIES)]
        retailer = Retailer(
            retailer_code=f"RTL-D{index:05d}", business_name=name, contact_person=f"{name} Manager",
            email=f"orders@{name.replace(' ', '').lower()}.example", password_hash=password_hash,
            phone=f"+91 90000 {10000 + (index - 1) * 137}",
            address=f"{index * 7 % 90 + 10}, {STREETS[index % len(STREETS)]}", city=city, state="Maharashtra",
            country="India", postal_code=pin, gst_number=f"27RTL{index:02d}34F1Z{index % 9 + 1}",
        )
        db.session.add(retailer)
        db.session.flush()
        group_of[retailer.id] = groups[(index - 1) % len(groups)]
        db.session.add(SupplierConnection(
            retailer_id=retailer.id, supplier_id=supplier.id,
            status=RetailerStatus.BLOCKED if index == 10 else RetailerStatus.ACTIVE,
            connected_at=today - timedelta(days=rng.randint(30, 400)),
        ))
        db.session.add(RetailerPriceGroup(
            supplier_id=supplier.id, retailer_id=retailer.id, price_group_id=group_of[retailer.id].id,
        ))
        if index % 2:  # in the demo circle, at its locations in turn
            location = locations[(index // 2) % len(locations)]
            db.session.add(RetailerSettings(
                supplier_id=supplier.id, retailer_id=retailer.id, circle_id=circle.id, location_id=location.id,
            ))
        retailers.append(retailer)
    db.session.flush()
    _mark_retailers_verified(retailers)

    for i in range(24):
        retailer = rng.choice(retailers)
        order_date = today - timedelta(days=24 - i)
        picked = list({p.id: p for p in (rng.choice(products) for _ in range(rng.randint(1, 4)))}.values())
        order = create_order(
            supplier, retailer_id=retailer.id, order_number=f"ORD-{order_date:%Y%m}-{i + 1:04d}",
            order_date=order_date,
            lines=[(p, rng.randint(5, 59), prices[group_of[retailer.id].id, p.id]) for p in picked],
        )
        db.session.flush()
        if i < 8:
            lines = [
                InvoiceLineInput(
                    order_line_id=item.id,
                    invoiced_quantity=min(item.quantity, inventories[item.product_id].on_hand_quantity),
                )
                for item in order.items
            ]
            invoice = send_invoice(order, lines)
            if i < 2:  # the packer has packed the two oldest; the other six are waiting to be packed
                db.session.flush()
                finished = naive_utcnow()  # the invoices are dated now too
                invoice.packing_by_user_id = invoice.packed_by_user_id = users[Role.PACKER].id
                invoice.packing_started_at, invoice.packed_at = finished - timedelta(minutes=25), finished
                order.status = OrderStatus.FULFILLED  # packing fulfils the order (invoices/packing.py:follow_packing)
        elif i < 11:
            reject_order(order, "Out of stock for requested delivery window.")
        db.session.flush()
    return supplier


def _mark_retailers_verified(retailers: list[Retailer]) -> None:
    """The demo retailers sign in to the Retailer Portal with the demo password, so their email counts as verified.

    retailers.email_verified_at belongs to the retailer service's schema, which this service doesn't map: it is set
    only when that service's migration has added it (on a database it hasn't, the migration backfills them)."""
    table = Retailer.__table__
    columns = inspect(db.session.connection()).get_columns(table.name, schema=table.schema)
    if not any(column["name"] == "email_verified_at" for column in columns):
        return
    db.session.execute(
        text(f"UPDATE {table.schema}.{table.name} SET email_verified_at = :now WHERE id IN :ids")
        .bindparams(bindparam("now", type_=DateTime(timezone=True)), bindparam("ids", expanding=True)),
        {"now": utcnow(), "ids": [retailer.id for retailer in retailers]},
    )
