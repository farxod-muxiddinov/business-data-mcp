"""Demo database for a fictional online home-goods store.

Everything here is generated with a fixed seed, so tests and the recorded demo
are reproducible. No real people or companies.
"""
from __future__ import annotations

import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE customers (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL, phone TEXT NOT NULL,
  city TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE products (
  id INTEGER PRIMARY KEY, sku TEXT UNIQUE NOT NULL, name TEXT NOT NULL, category TEXT NOT NULL,
  price REAL NOT NULL, stock INTEGER NOT NULL, reorder_level INTEGER NOT NULL
);
CREATE TABLE orders (
  id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id),
  status TEXT NOT NULL CHECK (status IN ('pending','shipped','delivered','cancelled')),
  created_at TEXT NOT NULL, total REAL NOT NULL
);
CREATE TABLE order_items (
  order_id INTEGER NOT NULL REFERENCES orders(id), product_id INTEGER NOT NULL REFERENCES products(id),
  qty INTEGER NOT NULL, unit_price REAL NOT NULL
);
CREATE TABLE tickets (
  id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id),
  order_id INTEGER REFERENCES orders(id), subject TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('open','waiting_on_customer','resolved')),
  priority TEXT NOT NULL CHECK (priority IN ('low','normal','high')),
  created_at TEXT NOT NULL, note TEXT NOT NULL DEFAULT ''
);
-- Internal tables: written only by the server's own code, never readable through run_sql.
CREATE TABLE action_requests (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, requested_by TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending_approval'
    CHECK (status IN ('pending_approval','approved','rejected')),
  created_at TEXT NOT NULL, decided_at TEXT, decided_by TEXT
);
"""

INTERNAL_TABLES = frozenset({"action_requests"})
PII_COLUMNS = frozenset({("customers", "email"), ("customers", "phone")})

FIRST = ["Olivia", "Liam", "Emma", "Noah", "Ava", "Elijah", "Sofia", "Lucas", "Mia", "Mateo", "Isla",
         "Kai", "Zara", "Omar", "Lena", "Arjun", "Nora", "Theo", "Yara", "Felix"]
LAST = ["Bennett", "Okoro", "Lindqvist", "Moreau", "Tanaka", "Haddad", "Novak", "Reyes", "Fischer",
        "Costa", "Walsh", "Iqbal", "Sato", "Kowalski", "Ibarra"]
CITIES = ["Austin", "Denver", "Portland", "Chicago", "Atlanta", "Seattle", "Boston", "Phoenix"]
PRODUCTS = [
    ("Kitchen", ["Cast Iron Skillet", "Chef Knife 8in", "Bamboo Cutting Board", "Pour-Over Kettle",
                 "Glass Storage Set", "Stand Mixer Bowl"]),
    ("Bedding", ["Linen Duvet Cover", "Wool Throw Blanket", "Memory Foam Pillow", "Cotton Sheet Set"]),
    ("Lighting", ["Rattan Pendant Lamp", "Brass Desk Lamp", "Smart LED Bulb 4-pack", "Floor Lamp Arc"]),
    ("Decor", ["Ceramic Vase Large", "Woven Wall Basket", "Oak Picture Frame", "Scented Candle Trio"]),
    ("Bath", ["Turkish Towel Set", "Teak Bath Mat", "Stone Soap Dish", "Waffle Robe"]),
    ("Outdoor", ["Acacia Planter Box", "String Lights 30ft"]),
]
SUBJECTS = ["Where is my order?", "Item arrived damaged", "Wrong size received", "Refund status",
            "Change delivery address", "Missing item in package", "Product question"]


def create_demo_db(path: str | Path, seed: int = 7) -> Path:
    """Create (or replace) the demo database at `path`."""
    path = Path(path)
    if path.exists():
        path.unlink()
    rnd = random.Random(seed)
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)

    start = date(2026, 9, 1)
    customers = []
    for i in range(1, 41):
        first, last = rnd.choice(FIRST), rnd.choice(LAST)
        customers.append((i, f"{first} {last}", f"{first.lower()}.{last.lower()}{i}@example.com",
                          f"+1-555-{rnd.randint(100, 999)}-{rnd.randint(1000, 9999)}", rnd.choice(CITIES),
                          (start - timedelta(days=rnd.randint(10, 400))).isoformat()))
    con.executemany("INSERT INTO customers VALUES (?,?,?,?,?,?)", customers)

    products, pid = [], 0
    for cat, names in PRODUCTS:
        for name in names:
            pid += 1
            price = round(rnd.uniform(14, 189), 2)
            reorder = rnd.choice([10, 15, 20])
            stock = rnd.choice([rnd.randint(0, reorder - 1), rnd.randint(reorder, 160), rnd.randint(reorder, 160)])
            products.append((pid, f"{cat[:3].upper()}-{pid:03d}", name, cat, price, stock, reorder))
    con.executemany("INSERT INTO products VALUES (?,?,?,?,?,?,?)", products)

    orders, items = [], []
    for oid in range(1001, 1321):
        day = start + timedelta(days=rnd.randint(0, 109))  # Sep 1 .. Dec 18
        age = (date(2026, 12, 19) - day).days
        status = ("pending" if age < 3 else "shipped" if age < 7 else
                  rnd.choices(["delivered", "cancelled"], [94, 6])[0])
        total = 0.0
        for p in rnd.sample(products, rnd.randint(1, 3)):
            qty = rnd.choice([1, 1, 1, 2, 3])
            items.append((oid, p[0], qty, p[4]))
            total += qty * p[4]
        orders.append((oid, rnd.randint(1, 40), status, day.isoformat(), round(total, 2)))
    con.executemany("INSERT INTO orders VALUES (?,?,?,?,?)", orders)
    con.executemany("INSERT INTO order_items VALUES (?,?,?,?)", items)

    tickets = []
    for tid in range(1, 26):
        o = rnd.choice(orders[-120:])
        tickets.append((tid, o[1], o[0], rnd.choice(SUBJECTS),
                        rnd.choices(["open", "waiting_on_customer", "resolved"], [5, 2, 3])[0],
                        rnd.choices(["low", "normal", "high"], [2, 5, 2])[0],
                        (date.fromisoformat(o[3]) + timedelta(days=rnd.randint(1, 6))).isoformat(), ""))
    con.executemany("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?)", tickets)
    con.commit()
    con.close()
    return path
