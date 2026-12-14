from flask import Flask, render_template, request, session, redirect, abort, jsonify
from datetime import datetime
from functools import wraps
import os
import uuid
import psycopg2
import psycopg2.extras
from urllib.parse import parse_qs, urlparse
from dotenv import load_dotenv

load_dotenv()  # reads .env in the project root (if present) into os.environ

from petpooja_client import PetPoojaClient, PetPoojaError
from menu_sync import normalize_petpooja_menu, build_restaurant_menu, load_category_map

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-in-production")

# PostgreSQL connection string, e.g.
# postgresql://user:password@host:5432/dbname
# On Azure, this is the connection string for an Azure Database for
# PostgreSQL flexible server instance. Required — there is no SQLite
# fallback, since a local file isn't safe to rely on once this app runs on
# Azure App Service (its local disk isn't guaranteed to persist/sync across
# restarts or multiple instances).
DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is not set. Point it at a PostgreSQL connection string, "
        "e.g. postgresql://user:password@host:5432/dbname"
    )
# Set explicitly (rather than relying on the debug= kwarg passed to app.run())
# so the settlement-poller startup check below sees the right value even
# though it runs at import time, before app.run() is ever called — this
# matters for gunicorn (Phase 8), which imports this module and never calls
# app.run() at all. Set FLASK_DEBUG=0 in production (e.g. on Render).
app.debug = os.environ.get("FLASK_DEBUG", "1") == "1"

# Shared secret for the /admin/* routes (menu sync, settlement poll trigger).
# Set ADMIN_TOKEN as a real env var before deploying — with no token
# configured we fall back to blocking access entirely rather than leaving
# these routes wide open (see require_admin_token below).
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN")

# Public base URL of this app (e.g. "https://bobby-da-dhaba.onrender.com" or
# the Azure App Service URL) — required so Save Order requests can include a
# working callback_url for PetPooja's status webhook. Must be reachable from
# the public internet (not localhost) once credentials are real.
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")


def require_admin_token(view_func):
    """Guards /admin/* routes with a shared-secret token, since this app has
    no manager/owner login of its own. Pass it as either the `token` query
    param or an `X-Admin-Token` header."""
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not ADMIN_TOKEN:
            abort(503, description="ADMIN_TOKEN is not configured on the server.")

        supplied = request.args.get("token") or request.headers.get("X-Admin-Token")

        if supplied != ADMIN_TOKEN:
            abort(401, description="Invalid or missing admin token.")

        return view_func(*args, **kwargs)

    return wrapped


class _PGCursorWrapper:
    """
    Wraps a psycopg2 cursor so the rest of this file — originally written
    against sqlite3 — keeps working unchanged: "?" placeholders are
    translated to psycopg2's "%s" style, and .lastrowid is populated from a
    "RETURNING id" clause (psycopg2/Postgres has no native lastrowid).
    """

    def __init__(self, cursor):
        self._cursor = cursor
        self.lastrowid = None

    def execute(self, sql, params=()):
        pg_sql = sql.replace("?", "%s")
        self._cursor.execute(pg_sql, params)
        if "RETURNING ID" in pg_sql.upper():
            row = self._cursor.fetchone()
            self.lastrowid = row["id"] if row else None
        return self

    def executemany(self, sql, seq_of_params):
        self._cursor.executemany(sql.replace("?", "%s"), seq_of_params)
        return self

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    def __iter__(self):
        return iter(self._cursor)


class _PGConnectionWrapper:
    """
    Thin sqlite3.Connection-shaped wrapper around a psycopg2 connection:
    dict-like rows (via RealDictCursor), "?" placeholders, and the same
    context-manager contract (commit on success, rollback on exception) —
    plus closing the connection on exit, since psycopg2 (unlike sqlite3)
    doesn't do that implicitly and connections aren't reused across requests.
    """

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        cursor = _PGCursorWrapper(self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor))
        return cursor.execute(sql, params)

    def executemany(self, sql, seq_of_params):
        cursor = _PGCursorWrapper(self._conn.cursor())
        return cursor.executemany(sql, seq_of_params)

    def executescript(self, script):
        # psycopg2 sends a parameter-free execute() as one simple-query-
        # protocol request, which (unlike the extended protocol used when
        # parameters are bound) supports multiple ";"-separated statements —
        # equivalent to sqlite3's executescript() for our plain DDL.
        with self._conn.cursor() as cur:
            cur.execute(script)

    def commit(self):
        self._conn.commit()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self._conn.commit()
        else:
            self._conn.rollback()
        self._conn.close()
        return False


def get_db_connection():
    return _PGConnectionWrapper(psycopg2.connect(DATABASE_URL))


def get_existing_columns(conn, table_name):
    """Postgres equivalent of SQLite's PRAGMA table_info(), used by the
    migration checks in init_db() below."""
    rows = conn.execute(
        "SELECT column_name AS name FROM information_schema.columns WHERE table_name = ?",
        (table_name,)
    ).fetchall()
    return {row["name"] for row in rows}


def init_db():
    with get_db_connection() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tables (
                id SERIAL PRIMARY KEY,
                table_number INTEGER NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'AVAILABLE' CHECK (status IN ('AVAILABLE', 'OCCUPIED')),
                occupied_since TEXT,
                customer_name TEXT,
                customer_phone TEXT,
                created_at TEXT NOT NULL DEFAULT TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
                updated_at TEXT NOT NULL DEFAULT TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
            );

            CREATE TABLE IF NOT EXISTS table_cart_items (
                id SERIAL PRIMARY KEY,
                table_id INTEGER NOT NULL,
                item_name TEXT NOT NULL,
                unit_price INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                instructions TEXT,
                created_at TEXT NOT NULL DEFAULT TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
                FOREIGN KEY (table_id) REFERENCES tables(id)
            );

            CREATE TABLE IF NOT EXISTS kots (
                id SERIAL PRIMARY KEY,
                kot_number INTEGER UNIQUE,
                table_id INTEGER NOT NULL,
                kot_type TEXT NOT NULL CHECK (kot_type IN ('NEW TABLE', 'RUNNING TABLE')),
                payment_status TEXT NOT NULL DEFAULT 'UNPAID' CHECK (payment_status IN ('UNPAID', 'PAID')),
                petpooja_order_id TEXT,
                client_order_id TEXT UNIQUE,
                kitchen_status TEXT,
                push_status TEXT NOT NULL DEFAULT 'PENDING' CHECK (push_status IN ('PENDING', 'SENT', 'FAILED', 'CANCELLED')),
                push_error TEXT,
                created_at TEXT NOT NULL DEFAULT TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'),
                FOREIGN KEY (table_id) REFERENCES tables(id)
            );

            CREATE TABLE IF NOT EXISTS kot_items (
                id SERIAL PRIMARY KEY,
                kot_id INTEGER NOT NULL,
                item_name TEXT NOT NULL,
                unit_price INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                instructions TEXT,
                FOREIGN KEY (kot_id) REFERENCES kots(id)
            );

            CREATE TABLE IF NOT EXISTS counters (
                name TEXT PRIMARY KEY,
                value INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS petpooja_items (
                petpooja_item_id TEXT PRIMARY KEY,
                petpooja_category_id TEXT,
                petpooja_category_name TEXT,
                name TEXT NOT NULL,
                price REAL NOT NULL,
                is_veg INTEGER NOT NULL DEFAULT 1,
                active INTEGER NOT NULL DEFAULT 1,
                synced_at TEXT NOT NULL DEFAULT TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
            );
            """
        )
        conn.execute(
            "INSERT INTO counters (name, value) VALUES ('takeaway_token', 0) ON CONFLICT (name) DO NOTHING"
        )

        # Migrations for columns added after the original DB was created —
        # CREATE TABLE IF NOT EXISTS above won't add columns to a pre-existing table.
        existing_table_cols = get_existing_columns(conn, "tables")
        if "customer_name" not in existing_table_cols:
            conn.execute("ALTER TABLE tables ADD COLUMN customer_name TEXT")
        if "customer_phone" not in existing_table_cols:
            conn.execute("ALTER TABLE tables ADD COLUMN customer_phone TEXT")
        if "parent_order_id" not in existing_table_cols:
            # PetPooja's order_id returned for the FIRST KOT of a dine-in
            # session. Every later KOT for the same table sends this back
            # as kot_info.kot.parent_order_id so PetPooja compiles all KOTs
            # into a single final bill instead of separate bills per order.
            conn.execute("ALTER TABLE tables ADD COLUMN parent_order_id TEXT")

        existing_kot_cols = get_existing_columns(conn, "kots")
        if "petpooja_order_id" not in existing_kot_cols:
            conn.execute("ALTER TABLE kots ADD COLUMN petpooja_order_id TEXT")
        if "client_order_id" not in existing_kot_cols:
            conn.execute("ALTER TABLE kots ADD COLUMN client_order_id TEXT")
        if "kitchen_status" not in existing_kot_cols:
            conn.execute("ALTER TABLE kots ADD COLUMN kitchen_status TEXT")
        if "push_status" not in existing_kot_cols:
            conn.execute("ALTER TABLE kots ADD COLUMN push_status TEXT NOT NULL DEFAULT 'PENDING'")
        if "push_error" not in existing_kot_cols:
            conn.execute("ALTER TABLE kots ADD COLUMN push_error TEXT")

        conn.commit()


init_db()

petpooja_client = PetPoojaClient()


def save_petpooja_items_to_db(normalized_items):
    with get_db_connection() as conn:
        conn.executemany(
            """
            INSERT INTO petpooja_items
                (petpooja_item_id, petpooja_category_id, petpooja_category_name, name, price, is_veg, active, synced_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'))
            ON CONFLICT(petpooja_item_id) DO UPDATE SET
                petpooja_category_id = excluded.petpooja_category_id,
                petpooja_category_name = excluded.petpooja_category_name,
                name = excluded.name,
                price = excluded.price,
                is_veg = excluded.is_veg,
                active = excluded.active,
                synced_at = TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
            """,
            [
                (
                    item["petpooja_item_id"],
                    item["petpooja_category_id"],
                    item["petpooja_category_name"],
                    item["name"],
                    item["price"],
                    1 if item["is_veg"] else 0,
                    1 if item["active"] else 0,
                )
                for item in normalized_items
            ]
        )
        conn.commit()


def load_petpooja_items_from_db():
    with get_db_connection() as conn:
        rows = conn.execute("SELECT * FROM petpooja_items").fetchall()

    return [
        {
            "petpooja_item_id": row["petpooja_item_id"],
            "petpooja_category_id": row["petpooja_category_id"] or "",
            "petpooja_category_name": row["petpooja_category_name"] or "",
            "name": row["name"],
            "price": row["price"],
            "is_veg": bool(row["is_veg"]),
            "active": bool(row["active"]),
        }
        for row in rows
    ]


def ingest_petpooja_menu_push(raw_json):
    """
    Processes one "Push Menu" webhook call from PetPooja (see
    /petpooja/push-menu route). PetPooja calls OUR server with the full menu
    whenever it changes in their system — there is no endpoint for us to
    pull/fetch it on demand (the old Fetch Menu API is deprecated).

    Returns (normalized_items, raw_categories_seen) so the route/admin tools
    can report which PetPooja category ids still need mapping in
    category_map.json.
    """
    normalized_items = normalize_petpooja_menu(raw_json)
    save_petpooja_items_to_db(normalized_items)

    raw_categories_seen = sorted({
        (item["petpooja_category_id"], item["petpooja_category_name"])
        for item in normalized_items
        if item["petpooja_category_id"]
    })

    return normalized_items, raw_categories_seen


def build_active_menu():
    """
    Builds the menu the app should render right now:
      1. If we have any locally cached PetPooja items (from a previous
         successful sync) AND category_map.json maps at least one category,
         merge PetPooja items on top of the fallback menu category-by-category.
      2. Otherwise, use the original hardcoded FALLBACK_MENU untouched — this
         keeps local development working before PetPooja is wired up.
    """
    category_map = load_category_map()
    category_map = {k: v for k, v in category_map.items() if not k.startswith("_")}

    cached_items = load_petpooja_items_from_db()

    menu = {key: list(items) for key, items in FALLBACK_MENU.items()}

    if cached_items and any(category_map.values()):
        petpooja_menu = build_restaurant_menu(cached_items, category_map)
        for category_key, items in petpooja_menu.items():
            if items:
                menu[category_key] = items

    return menu


def refresh_menu_globals():
    global restaurant_menu, MENU_LOOKUP, MENU_LOOKUP_ITEMS
    restaurant_menu = build_active_menu()
    MENU_LOOKUP = {
        item["name"]: item["price"]
        for category_items in restaurant_menu.values()
        for item in category_items
    }
    MENU_LOOKUP_ITEMS = {
        item["name"]: item
        for category_items in restaurant_menu.values()
        for item in category_items
    }


def get_or_create_table_id(table_number):
    table_key = (table_number or "").strip()

    if not table_key:
        return None

    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT id FROM tables WHERE table_number = ?",
            (table_key,)
        ).fetchone()

        if row:
            return row["id"]

        cursor = conn.execute(
            "INSERT INTO tables (table_number) VALUES (?) RETURNING id",
            (table_key,)
        )
        conn.commit()

        return cursor.lastrowid


def get_table_customer_info(table_id):
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT customer_name, customer_phone FROM tables WHERE id = ?",
            (table_id,)
        ).fetchone()

    if not row:
        return None

    if not row["customer_name"] or not row["customer_phone"]:
        return None

    return {"name": row["customer_name"], "phone": row["customer_phone"]}


def is_table_occupied_by_other(table_id, table_key):
    """
    True when this table is already OCCUPIED by a DIFFERENT guest's session
    than the one making the current request. We identify "this guest's own
    session" via the `table` value stored in their browser's session cookie
    (set the moment they first claimed this table) — so the original party
    can keep using their own table freely, while a different device trying
    to claim an already-occupied table gets blocked and told to check with
    the manager, instead of silently overwriting the current guest's name/
    phone/cart.
    """
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT status FROM tables WHERE id = ?", (table_id,)
        ).fetchone()

    is_occupied = bool(row) and row["status"] == "OCCUPIED"
    is_same_browser_session = session.get("table") == table_key

    return is_occupied and not is_same_browser_session


def mark_table_occupied(table_id):
    """Claims a table for the current guest the moment they enter their
    table number/name/phone — before any order is even placed — so a
    second device can't also claim the same physical table in the gap
    before the first KOT is pushed to PetPooja."""
    with get_db_connection() as conn:
        conn.execute(
            """
            UPDATE tables
            SET status = 'OCCUPIED',
                occupied_since = COALESCE(occupied_since, TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'))
            WHERE id = ?
            """,
            (table_id,)
        )
        conn.commit()


def save_table_customer_info(table_id, name, phone):
    with get_db_connection() as conn:
        conn.execute(
            """
            UPDATE tables
            SET customer_name = ?, customer_phone = ?, updated_at = TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
            WHERE id = ?
            """,
            (name, phone, table_id)
        )
        conn.commit()


def clear_table_customer_info(table_id):
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE tables SET customer_name = NULL, customer_phone = NULL WHERE id = ?",
            (table_id,)
        )
        conn.commit()


def resolve_table_value():
    table = request.form.get("table")

    if not table:
        table = request.args.get("table")

    if not table and request.referrer:
        ref_query = parse_qs(urlparse(request.referrer).query)
        table_from_ref = ref_query.get("table", [None])[0]
        if table_from_ref:
            table = table_from_ref

    if not table:
        # Per-browser fallback (session cookie) instead of a shared global,
        # so one customer's table never leaks into another customer's session.
        table = session.get("table")

    table = (table or "").strip() or None

    if table:
        session["table"] = table

    return table


def get_table_cart_items(table_id):
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT
                id,
                item_name AS name,
                unit_price AS price,
                quantity,
                COALESCE(instructions, '') AS instructions
            FROM table_cart_items
            WHERE table_id = ?
            ORDER BY id ASC
            """,
            (table_id,)
        ).fetchall()

    return [dict(row) for row in rows]


def format_table_timestamp(value):
    if not value:
        return ""

    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").strftime("%d %b %Y, %I:%M %p")
    except (ValueError, TypeError):
        return value


def describe_order_status(payment_status, push_status):
    """
    Translates internal bookkeeping fields (payment_status/push_status) into a
    single customer-friendly status — customers should never see internal
    jargon like "NEW TABLE"/"RUNNING TABLE" (that's just KOT print grouping)
    or raw enum values.
    """
    if push_status == "CANCELLED":
        return {"label": "Cancelled", "emoji": "❌", "tone": "cancelled"}
    if push_status == "FAILED":
        return {"label": "Confirm with counter", "emoji": "⚠️", "tone": "warning"}
    if push_status == "PENDING":
        return {"label": "Confirming with kitchen", "emoji": "⏳", "tone": "warning"}
    if payment_status == "PAID":
        return {"label": "Paid", "emoji": "💰", "tone": "paid"}
    return {"label": "Sent to kitchen", "emoji": "✅", "tone": "sent"}


def get_table_order_history(table_id):
    with get_db_connection() as conn:
        kot_rows = conn.execute(
            """
            SELECT
                k.id,
                k.kot_number,
                k.payment_status,
                k.push_status,
                k.created_at,
                COALESCE(SUM(ki.unit_price * ki.quantity), 0) AS total
            FROM kots k
            LEFT JOIN kot_items ki ON ki.kot_id = k.id
            WHERE k.table_id = ?
              AND k.created_at >= (
                  SELECT COALESCE(occupied_since, '9999-12-31 23:59:59')
                  FROM tables
                  WHERE id = k.table_id
              )
            GROUP BY k.id, k.kot_number, k.payment_status, k.push_status, k.created_at
            ORDER BY k.id ASC
            """,
            (table_id,)
        ).fetchall()

        orders = []

        for kot in kot_rows:
            item_rows = conn.execute(
                """
                SELECT item_name, quantity, COALESCE(instructions, '') AS instructions
                FROM kot_items
                WHERE kot_id = ?
                ORDER BY id ASC
                """,
                (kot["id"],)
            ).fetchall()

            orders.append({
                "order_id": kot["kot_number"],
                "status": describe_order_status(kot["payment_status"], kot["push_status"]),
                "time": format_table_timestamp(kot["created_at"]),
                "total": float(kot["total"]),
                "items": [
                    {
                        "name": item["item_name"],
                        "quantity": item["quantity"],
                        "instructions": item["instructions"]
                    }
                    for item in item_rows
                ]
            })

    return orders


def get_table_bill_summary(table_id):
    with get_db_connection() as conn:
        unpaid_rows = conn.execute(
            """
            SELECT
                k.id,
                k.kot_number,
                k.created_at,
                COALESCE(SUM(ki.unit_price * ki.quantity), 0) AS total
            FROM kots k
            LEFT JOIN kot_items ki ON ki.kot_id = k.id
            WHERE k.table_id = ? AND k.payment_status = 'UNPAID'
            GROUP BY k.id, k.kot_number, k.created_at
            ORDER BY k.id ASC
            """,
            (table_id,)
        ).fetchall()

    orders = [
        {
            "order_id": row["kot_number"],
            "time": format_table_timestamp(row["created_at"]),
            "total": float(row["total"])
        }
        for row in unpaid_rows
    ]

    food_total = sum(order["total"] for order in orders)
    gst = round(food_total * 0.05, 2)
    grand_total = round(food_total + gst, 2)
    rounded_total = round(grand_total)

    return {
        "orders": orders,
        "food_total": food_total,
        "gst": gst,
        "grand_total": grand_total,
        "rounded_total": rounded_total,
    }


def settle_and_clear_table(table_id):
    """
    Called when PetPooja's "Table Close" callback (/close) tells us the
    manager has finished and settled this table's bill in POS — confirmed by
    PetPooja to fire even with no request_bill/bill_settlement call from our
    side (see petpooja_callback_close() below). Marks all of the table's
    KOTs PAID and resets the table so the next customer who enters this
    table number gets a clean menu with no leftover orders/bill/customer
    info from the previous guest.
    """
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE kots SET payment_status = 'PAID' WHERE table_id = ? AND payment_status = 'UNPAID'",
            (table_id,)
        )
        conn.execute(
            "DELETE FROM table_cart_items WHERE table_id = ?",
            (table_id,)
        )
        conn.execute(
            """
            UPDATE tables
            SET status = 'AVAILABLE', occupied_since = NULL, customer_name = NULL, customer_phone = NULL,
                parent_order_id = NULL, updated_at = TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
            WHERE id = ?
            """,
            (table_id,)
        )
        conn.commit()


# --- PetPooja POS callbacks (Dine-In Orders API, confirmed by Ajaysinh
# Solanki Dec 2025) — PetPooja pushes these to our callback_url (see
# build_dinein_kot_payload) whenever the POS side changes a KOT/table's
# status; we never poll. Field names are PLACEHOLDER (sandbox payloads not
# received yet) — we read a few common key variants defensively, same
# pattern as menu_sync.py's _first_present(), so a small schema difference
# doesn't crash the route.
def _callback_value(payload, keys, default=None):
    for key in keys:
        if key in payload and payload[key] not in (None, ""):
            return payload[key]
    return default


def _find_table_id_by_table_no(table_no):
    table_key = str(table_no or "").strip()
    if not table_key:
        return None
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT id FROM tables WHERE table_number = ?", (table_key,)
        ).fetchone()
    return row["id"] if row else None


def _mark_kot_push_status(petpooja_order_id, push_status, kitchen_status=None, push_error=None):
    """Updates the local KOT row(s) matching a PetPooja order/parent_order id,
    looked up by whichever id we stored when the KOT was originally pushed."""
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE kots SET push_status = ?, kitchen_status = ?, push_error = ? WHERE petpooja_order_id = ?",
            (push_status, kitchen_status, push_error, str(petpooja_order_id)),
        )
        conn.commit()


def handle_petpooja_callback_confirm(payload):
    """KOT Confirmed from POS — only relevant when save_kot's acceptance_mode
    was MANUAL; the order is now truly accepted by the kitchen."""
    order_id = _callback_value(payload, ["order_id", "parent_order_id"])
    if order_id:
        _mark_kot_push_status(order_id, "SENT", kitchen_status="ACCEPTED")
    return {"status": "ok"}


def handle_petpooja_callback_reject(payload):
    """KOT Rejected from POS (e.g. manager rejects a MANUAL-mode order)."""
    order_id = _callback_value(payload, ["order_id", "parent_order_id"])
    reason = _callback_value(payload, ["rejection_reason", "reason"], "")
    if order_id:
        _mark_kot_push_status(order_id, "FAILED", kitchen_status="REJECTED", push_error=reason)
    return {"status": "ok"}


def handle_petpooja_callback_cancel(payload):
    """KOT Cancelled from POS (e.g. "Table Moved", item unavailable, etc.)."""
    order_id = _callback_value(payload, ["order_id", "parent_order_id"])
    reason = _callback_value(payload, ["rejection_reason", "reason"], "")
    if order_id:
        _mark_kot_push_status(order_id, "CANCELLED", kitchen_status="CANCELLED", push_error=reason)
    return {"status": "ok"}


def handle_petpooja_callback_close(payload):
    """
    Table Close from POS — fires when the manager settles/closes a table's
    bill directly in POS (confirmed by PetPooja: this still fires even with
    no request_bill/bill_settlement call from our side). This is our real
    "clear the table" signal — replaces the old /admin/settle-table-only
    manual-fallback-driven approach.
    """
    table_no = _callback_value(payload, ["table_no", "TableNo"])
    table_id = _find_table_id_by_table_no(table_no)

    if table_id:
        settle_and_clear_table(table_id)
        print(f"[petpooja-callback] table_no={table_no} closed in POS — cleared locally")
    else:
        print(f"[petpooja-callback] /close received for unknown table_no={table_no}: {payload}")

    return {"status": "ok"}

# FALLBACK MENU DATA — used until PetPooja is synced & category_map.json is filled in.
FALLBACK_MENU = {
   "veg_soups": [
{"name": "Sweet Corn Soup Veg", "price": 99},
{"name": "Hot N Sour Veg", "price": 99},
{"name": "Lemon Coriander Soup", "price": 99},
{"name": "Noodles Soup Veg", "price": 99},
{"name": "Veg Manchow Soup", "price": 99}
],

"veg_starters": [
{"name": "Aloo 65", "price": 169},
{"name": "Honey Chilli Potato", "price": 199},
{"name": "Gobi Manchurian", "price": 189},
{"name": "Chilli Babycorn", "price": 229},
{"name": "Babycorn 65", "price": 229},
{"name": "Paneer 65", "price": 249},
{"name": "Chilli Paneer", "price": 249},
{"name": "Veg Manchurian", "price": 189},
{"name": "Chilli Gobi", "price": 179},
{"name": "Golden Crispy Corn", "price": 249},
{"name": "Paneer Majestic", "price": 259},
{"name": "Chilli Mushroom", "price": 239},
{"name": "Onion Rings", "price": 179},
{"name": "Creamy Paneer", "price": 169}
],

"veg_tikka": [
{"name": "Paneer Tikka", "price": 299}
],

"veg_curries": [
{"name": "Mix Veg Curry", "price": 189},
{"name": "Jeera Wale Aloo", "price": 189},
{"name": "Aloo Gobi", "price": 189},
{"name": "Gobi Mutter", "price": 189},
{"name": "Shahi Paneer", "price": 329},
{"name": "Paneer Butter Masala", "price": 249},
{"name": "Paneer Lababdar", "price": 249},
{"name": "Malai Kofta", "price": 229},
{"name": "Dum Aloo", "price": 299},
{"name": "Paneer Tikka Masala", "price": 329},
{"name": "Paneer Bhurji", "price": 329},
{"name": "Kaju Paneer", "price": 329},
{"name": "Mutter Paneer", "price": 249},
{"name": "Kadhai Paneer", "price": 249},
{"name": "Kaju Tomato", "price": 289}
],

"dal": [
{"name": "Tomato Dal", "price": 149},
{"name": "Dal Fry", "price": 149},
{"name": "Tadka Wali Dal", "price": 179}
],

"veg_biryani": [
{"name": "Veg Biryani", "price": 229},
{"name": "Paneer Biryani", "price": 249},
{"name": "Mushroom Biryani", "price": 249},
{"name": "Kaju Biryani", "price": 259}
],

"veg_chinese": [
{"name": "Veg Noodles", "price": 159},
{"name": "Veg Fried Rice", "price": 169},
{"name": "Veg Schezwan Noodles", "price": 169},
{"name": "Veg Schezwan Rice", "price": 179},
{"name": "Veg Chilli Garlic Rice", "price": 179},
{"name": "Paneer Fried Rice", "price": 199},
{"name": "Kaju Rice", "price": 199},
{"name": "Kaju Paneer Fried Rice", "price": 249}
],

"veg_combos": [
{"name": "Veg Fried Rice + Veg Manchurian Gravy", "price": 269},
{"name": "Veg Noodles + Veg Manchurian Gravy", "price": 269}
],

"veg_rice": [
{"name": "Plain Rice", "price": 99},
{"name": "Jeera Rice", "price": 159},
{"name": "Green Peas Pulao", "price": 179},
{"name": "Curd Rice", "price": 179}
],

"veg_parathas": [
{"name": "Aloo Paratha", "price": 119},
{"name": "Onion Paratha", "price": 119},
{"name": "Paneer Paratha", "price": 179},
{"name": "Gobi Paratha", "price": 119},
{"name": "Lachha Paratha", "price": 119}
],
"nonveg_soups": [
{"name": "Chicken Sweet Corn Soup", "price": 139},
{"name": "Chicken Noodles Soup", "price": 139},
{"name": "Chicken Hot N Sour Soup", "price": 139},
{"name": "Chicken Manchow Soup", "price": 139},
{"name": "Chicken Corn Soup", "price": 139}
],

"chicken_starters": [

{"name": "Chicken 65", "price":289},
{"name": "Chicken Lollipop", "price": 289},
{"name": "Drums of Heaven", "price": 289},
{"name": "Chicken Manchurian", "price": 289},
{"name": "Chicken Majestic", "price": 299},
{"name": "Pepper Chicken", "price": 299},
{"name": "Chicken 555", "price": 299},
{"name": "Spicy Fried Chicken", "price": 299},
{"name": "Chilli Chicken", "price": 269},
{"name": "Dragon Chicken", "price": 299},
{"name": "Hakka Chilli Chicken", "price": 299}


],

"egg_starters": [

{"name": "Chilli Egg", "price": 179},
{"name": "Egg 65", "price": 179},
{"name": "Egg Manchurian", "price": 189}


],

"nonveg_tikka": [

{"name": "Tandoori Chicken Half", "price": 319},
{"name": "Tandoori Chicken Full", "price": 579},
{"name": "Chicken Tikka", "price": 389}


],

"sea_food": [


{"name": "Chilli Fish", "price": 329},
{"name": "Apollo Fish", "price": 329},
{"name": "Fish Finger", "price": 329},
{"name": "Butter Garlic Prawns", "price": 349},
{"name": "Fried Prawns", "price": 349},
{"name": "Chilli Prawns", "price": 349},
{"name": "Golden Fried Prawns", "price": 349},
{"name": "Salt & Pepper Prawns", "price": 349}


],

"chicken_curries": [


{"name": "Chicken Tari Wala", "price": 299},
{"name": "Rara Chicken", "price": 299},
{"name": "Kadai Chicken", "price": 329},
{"name": "Punjabi Butter Chicken", "price": 329},
{"name": "Chicken Masala", "price": 299},
{"name": "Chicken Tikka Masala", "price": 329},
{"name": "Chicken Patyala", "price": 329},
{"name": "Chicken Roganjosh", "price": 299},
{"name": "Chicken Curry", "price": 299},
{"name": "Butter Chicken", "price": 329}


],

"egg_curries": [


{"name": "Egg Curry", "price": 159},
{"name": "Egg Bhurji", "price": 169}


],

"biryani": [


{"name": "Egg Biryani", "price": 219},
{"name": "Chicken Dum Biryani", "price": 289},
{"name": "Chicken Tikka Biryani", "price": 289},
{"name": "Chicken 65 Biryani", "price": 289},
{"name": "Chicken Fry Piece Biryani", "price": 289},
{"name": "Lollipop Biryani", "price": 299},
{"name": "Tandoori Biryani", "price": 299},
{"name": "Fish Biryani", "price": 299},
{"name": "Prawn Biryani", "price": 329},
{"name": "Special Chicken Biryani", "price": 369}


],

"nonveg_chinese": [


{"name": "Egg Noodles", "price": 179},
{"name": "Egg Schezwan Noodles", "price": 189},
{"name": "Chicken Noodles", "price": 189},
{"name": "Chicken Schezwan Noodles", "price": 209},
{"name": "Prawn Noodles", "price": 249},
{"name": "Mix Non Veg Noodles", "price": 299},
{"name": "Egg Fried Rice", "price": 179},
{"name": "Chicken Fried Rice", "price": 199},
{"name": "Chicken Schezwan Rice", "price": 209},
{"name": "Chicken Chilli Garlic Rice", "price": 199},
{"name": "Mixed Non Veg Fried Rice", "price": 299}


],

"nonveg_combos": [


{"name": "Chicken Fried Rice + Chicken Manchurian", "price": 329},
{"name": "Chicken Noodles + Chicken Manchurian", "price": 329}


],

"nonveg_rice": [


{"name": "Plain Rice", "price": 99},
{"name": "Jeera Rice", "price": 159},
{"name": "Green Peas Pulao", "price": 179},
{"name": "Curd Rice", "price": 179}


],

"nonveg_parathas": [

{"name": "Chicken Keema Paratha", "price": 179}

],
"rotis": [

{"name": "Plain Pulka", "price": 25},
{"name": "Butter Pulka", "price": 30},
{"name": "Plain Tandoori Roti", "price": 35},
{"name": "Butter Tandoori Roti", "price": 40},
{"name": "Plain Naan", "price": 45},
{"name": "Butter Naan", "price": 50},
{"name": "Plain Garlic Naan", "price": 55},
{"name": "Butter Garlic Naan", "price": 60}


],

"chopsuey": [


{"name": "Veg Chinese Chopsuey", "price": 259},
{"name": "Veg American Chopsuey", "price": 259},
{"name": "Veg Dragon Chopsuey", "price": 259},
{"name": "Chicken Chinese Chopsuey", "price": 299},
{"name": "Chicken American Chopsuey", "price": 299},
{"name": "Chicken Dragon Chopsuey", "price": 299}


],

"jumbo": [


{"name": "Chicken Family Pack", "price": 579},
{"name": "Chicken Biryani Jumbo Pack", "price": 1099},
{"name": "Veg Biryani Jumbo Pack", "price": 899}


],

"beverages": [

{"name": "Cool Drink 250ml", "price": 20},
{"name": "Sweet Lassi", "price": 69},
{"name": "Butter Milk", "price": 49},
{"name": "Water Bottle", "price": 20},
{"name": "Lemonade", "price": 59}


],

"papad": [

{"name": "Roasted Amritsari Papad", "price": 39},
{"name": "Masala Roasted Amritsari Papad", "price": 59}


]


}

# Server-side price lookup (name -> price). Used to validate/derive prices
# for every add-to-cart request so a client can never submit its own price.
restaurant_menu = {}
MENU_LOOKUP = {}
MENU_LOOKUP_ITEMS = {}
refresh_menu_globals()


@app.route("/")
def home():
    return render_template("home.html")


@app.route("/dinein")
def dinein():
    return render_template("dinein.html")


@app.route("/dinein-start", methods=["POST"])
def dinein_start():
    table = (request.form.get("table") or "").strip()
    name = (request.form.get("name") or "").strip()
    phone = (request.form.get("phone") or "").strip()

    if not table or not name or not phone:
        return render_template(
            "dinein.html",
            error="Please fill in table number, name and phone to continue.",
            table=table, name=name, phone=phone
        )

    table_id = get_or_create_table_id(table)

    if is_table_occupied_by_other(table_id, table):
        return render_template(
            "dinein.html",
            error=f"Table {table} is currently occupied by another guest. Please check with the manager at the counter.",
            table="", name=name, phone=phone
        )

    session["table"] = table
    mark_table_occupied(table_id)
    save_table_customer_info(table_id, name, phone)

    return redirect(f"/menu?table={table}")


@app.route("/customerinfo")
def customerinfo():
    table = request.args.get("table", "")
    next_url = request.args.get("next", "/menu")
    return render_template("customerinfo.html", table=table, next_url=next_url)


@app.route("/customerinfo", methods=["POST"])
def customerinfo_submit():
    table = (request.form.get("table") or "").strip()
    name = (request.form.get("name") or "").strip()
    phone = (request.form.get("phone") or "").strip()
    next_url = request.form.get("next") or f"/menu?table={table}"

    if not table or not name or not phone:
        return render_template(
            "customerinfo.html",
            table=table, next_url=next_url,
            error="Please fill in your name and phone to continue."
        )

    table_id = get_or_create_table_id(table)

    if is_table_occupied_by_other(table_id, table):
        return render_template(
            "customerinfo.html",
            table=table, next_url=next_url,
            error=f"Table {table} is currently occupied by another guest. Please check with the manager at the counter."
        )

    session["table"] = table
    mark_table_occupied(table_id)
    save_table_customer_info(table_id, name, phone)

    return redirect(next_url)


@app.route("/menu")
def menu():
    table = resolve_table_value()

    if table:
        get_or_create_table_id(table)

    return render_template(
        "menu.html",
        table=table,
        nav_active="menu"
    )


@app.route("/items")
def items():
    table = request.args.get("table")
    category = request.args.get("category")

    if category not in restaurant_menu:
        abort(404, description="Unknown menu category")

    return render_template(
        "items.html",
        table=table,
        category=category,
        items=restaurant_menu[category],
        nav_active="menu"
    )


@app.route("/itemdetails")
def itemdetails():
    name = request.args.get("name")

    item_data = MENU_LOOKUP_ITEMS.get(name)

    table = request.args.get("table")

    if item_data is None:
        abort(404, description="Unknown item")

    return render_template(
        "item_details.html",
        item=item_data,
        table=table,
        nav_active="menu"
    )


@app.route("/addtocart", methods=["POST"])
def addtocart():
    table = request.form.get("table")
    item_name = request.form.get("item_name")
    instructions = request.form.get("instructions")

    if item_name not in MENU_LOOKUP:
        abort(400, description="Unknown item")

    # Price is always looked up server-side from the menu — never trust the
    # client-submitted price, otherwise a crafted request could set any price.
    price = MENU_LOOKUP[item_name]

    try:
        quantity = int(request.form.get("quantity", ""))
    except (TypeError, ValueError):
        abort(400, description="Invalid quantity")

    if quantity <= 0:
        abort(400, description="Quantity must be positive")

    table_id = get_or_create_table_id(table)

    with get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO table_cart_items (table_id, item_name, unit_price, quantity, instructions)
            VALUES (?, ?, ?, ?, ?)
            """,
            (table_id, item_name, price, quantity, instructions)
        )
        conn.commit()

    table_cart = get_table_cart_items(table_id)
    grand_total = 0

    for item in table_cart:
        grand_total += item["price"] * item["quantity"]

    return render_template(
        "cart.html",
        cart=table_cart,
        grand_total=grand_total,
        table=table,
        nav_active="cart"
    )


@app.route("/cart")
def showcart():
    table = resolve_table_value()

    table_cart = []

    if table:
        table_id = get_or_create_table_id(table)
        table_cart = get_table_cart_items(table_id)

    grand_total = 0

    for item in table_cart:
        grand_total += item["price"] * item["quantity"]

    return render_template(
        "cart.html",
        cart=table_cart,
        grand_total=grand_total,
        table=table,
        nav_active="cart"
    )


@app.route("/deleteitem", methods=["POST"])
def deleteitem():
    item_name = request.form.get("item_name")
    table = resolve_table_value()

    table_cart = []

    if table:
        table_id = get_or_create_table_id(table)

        with get_db_connection() as conn:
            conn.execute(
                """
                DELETE FROM table_cart_items
                WHERE id = (
                    SELECT id
                    FROM table_cart_items
                    WHERE table_id = ? AND item_name = ?
                    ORDER BY id ASC
                    LIMIT 1
                )
                """,
                (table_id, item_name)
            )
            conn.commit()

        table_cart = get_table_cart_items(table_id)

    grand_total = 0

    for item in table_cart:
        grand_total += item["price"] * item["quantity"]

    return render_template(
        "cart.html",
        cart=table_cart,
        grand_total=grand_total,
        table=table,
        nav_active="cart"
    )


@app.route("/updatecartqty", methods=["POST"])
def updatecartqty():
    table = resolve_table_value()
    item_id = request.form.get("item_id")
    action = request.form.get("action")

    table_cart = []

    if table and item_id and action in ("inc", "dec"):
        table_id = get_or_create_table_id(table)

        with get_db_connection() as conn:
            if action == "inc":
                conn.execute(
                    """
                    UPDATE table_cart_items
                    SET quantity = quantity + 1
                    WHERE id = ? AND table_id = ?
                    """,
                    (item_id, table_id)
                )
            else:
                conn.execute(
                    """
                    UPDATE table_cart_items
                    SET quantity = quantity - 1
                    WHERE id = ? AND table_id = ? AND quantity > 1
                    """,
                    (item_id, table_id)
                )

            conn.commit()

        table_cart = get_table_cart_items(table_id)

    grand_total = 0

    for item in table_cart:
        grand_total += item["price"] * item["quantity"]

    return render_template(
        "cart.html",
        cart=table_cart,
        grand_total=grand_total,
        table=table,
        nav_active="cart"
    )


def build_dinein_kot_payload(table, customer_info, kot_number, table_cart, parent_order_id):
    """
    Builds the save_order payload for PetPooja's Dine-In API — the flow
    confirmed with PetPooja's integration contact for this project (see
    petpooja_client.py and PETPOOJA_SETUP.md for the full writeup). Field
    names come from PetPooja's "Generic Dine-in API (New Flow)" PDF.
    Item-level `id` is a PLACEHOLDER until our menu items are mapped to real
    PetPooja item ids (same category_map.json-style mapping used for menu sync).
    """
    callback_url = f"{PUBLIC_BASE_URL}/petpooja/callback" if PUBLIC_BASE_URL else ""

    kot_items = [
        {
            "id": item.get("petpooja_item_id", ""),  # PLACEHOLDER — real PetPooja item id once menu items are mapped
            "name": item["name"],
            "quantity": item["quantity"],
            "special_notes": item.get("instructions") or "",
            "total_price": item["price"] * item["quantity"],
        }
        for item in table_cart
    ]

    return {
        "outlet_id": petpooja_client.outlet_id,
        "platform_id": petpooja_client.platform_id,
        "platform_name": petpooja_client.platform_name,
        "kot_info": {
            "restaurant": {"rest_id": petpooja_client.rest_id},
            "customer": {
                "name": customer_info["name"],
                "mobile": customer_info["phone"],
                "address": "",
            },
            "kot": {
                "unique_id": str(kot_number),
                "order_type": "D",
                "table_no": table,
                "parent_order_id": parent_order_id or "",
                "no_of_persons": 1,  # PLACEHOLDER — not collected from the customer today
                "created_on": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "callback_url": callback_url,
            },
        },
        "kot_items": kot_items,
    }


def push_kot_to_petpooja(kot_id, table_id, table, customer_info, kot_number, table_cart):
    """
    Fire-and-record call to PetPooja's save_order (Dine-In flow) after the
    local KOT is already committed. Never raises — customer flow must not
    break if PetPooja is unreachable; push_status/push_error are stored so
    staff can be alerted instead.

    Takeaway orders ("TK..." tokens) are NOT pushed — the confirmed Dine-In
    API is table-based only; takeaway integration needs separate
    confirmation from PetPooja before wiring it up.
    """
    is_takeaway = table.upper().startswith("TK")

    if is_takeaway:
        push_status, petpooja_order_id, push_error = (
            "PENDING", None, "Takeaway push not yet confirmed with PetPooja — dine-in only for now"
        )
    elif not petpooja_client.is_configured():
        push_status, petpooja_order_id, push_error = "PENDING", None, "PetPooja credentials not configured yet"
    else:
        # parent_order_id is a THIRD-PARTY-generated session id (confirmed by
        # PetPooja's Dine-In API doc: "Third-party identifier representing
        # the complete dine-in session") — WE invent it once per table
        # session and resend it on every KOT, PetPooja does not return one
        # for us to reuse. Generate it now, before the first save_order call,
        # so even a failed/pending first KOT doesn't leave the session
        # without an id for the next KOT to share.
        with get_db_connection() as conn:
            parent_row = conn.execute(
                "SELECT parent_order_id FROM tables WHERE id = ?", (table_id,)
            ).fetchone()
        parent_order_id = parent_row["parent_order_id"] if parent_row else None

        if not parent_order_id:
            parent_order_id = f"BDD-{table_id}-{uuid.uuid4().hex[:12]}"
            with get_db_connection() as conn:
                conn.execute(
                    "UPDATE tables SET parent_order_id = ? WHERE id = ?",
                    (parent_order_id, table_id)
                )
                conn.commit()

        kot_payload = build_dinein_kot_payload(
            table, customer_info, kot_number, table_cart, parent_order_id
        )

        try:
            response = petpooja_client.save_kot(kot_payload)
            petpooja_order_id = str(response.get("order_id") or "")
            push_status, push_error = "SENT", None
        except PetPoojaError as exc:
            push_status, petpooja_order_id, push_error = "FAILED", None, str(exc)

    with get_db_connection() as conn:
        conn.execute(
            "UPDATE kots SET petpooja_order_id = ?, push_status = ?, push_error = ? WHERE id = ?",
            (petpooja_order_id, push_status, push_error, kot_id)
        )
        conn.commit()

    return push_status


@app.route("/placeorder", methods=["POST"])
def placeorder():
    table = resolve_table_value()

    if not table:
        return redirect("/menu")

    table_id = get_or_create_table_id(table)

    customer_info = get_table_customer_info(table_id)
    if not customer_info:
        return redirect(f"/customerinfo?table={table}&next=/cart%3Ftable%3D{table}")

    table_cart = get_table_cart_items(table_id)

    if not table_cart:
        return redirect(f"/cart?table={table}")

    total = 0

    for item in table_cart:
        total += item["price"] * item["quantity"]

    with get_db_connection() as conn:
        unpaid_count_row = conn.execute(
            """
            SELECT COUNT(*) AS count
            FROM kots
            WHERE table_id = ? AND payment_status = 'UNPAID'
            """,
            (table_id,)
        ).fetchone()

        unpaid_count = unpaid_count_row["count"]
        kot_type = "NEW TABLE" if unpaid_count == 0 else "RUNNING TABLE"

        next_kot_row = conn.execute(
            "SELECT COALESCE(MAX(kot_number), 100) + 1 AS next_kot FROM kots"
        ).fetchone()
        next_kot_number = next_kot_row["next_kot"]

        kot_cursor = conn.execute(
            """
            INSERT INTO kots (kot_number, table_id, kot_type, payment_status)
            VALUES (?, ?, ?, 'UNPAID')
            RETURNING id
            """,
            (next_kot_number, table_id, kot_type)
        )
        kot_id = kot_cursor.lastrowid

        conn.executemany(
            """
            INSERT INTO kot_items (kot_id, item_name, unit_price, quantity, instructions)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (
                    kot_id,
                    item["name"],
                    item["price"],
                    item["quantity"],
                    item["instructions"]
                )
                for item in table_cart
            ]
        )

        conn.execute(
            """
            UPDATE tables
            SET
                status = 'OCCUPIED',
                occupied_since = COALESCE(occupied_since, TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')),
                updated_at = TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
            WHERE id = ?
            """,
            (table_id,)
        )

        conn.execute(
            "DELETE FROM table_cart_items WHERE table_id = ?",
            (table_id,)
        )

        table_orders_rows = conn.execute(
            """
            SELECT
                k.kot_number AS order_id,
                COALESCE(SUM(ki.unit_price * ki.quantity), 0) AS total
            FROM kots k
            LEFT JOIN kot_items ki ON ki.kot_id = k.id
            WHERE k.table_id = ? AND k.payment_status = 'UNPAID'
            GROUP BY k.id, k.kot_number
            ORDER BY k.id ASC
            """,
            (table_id,)
        ).fetchall()

        conn.commit()

    table_orders = [dict(row) for row in table_orders_rows]

    table_food_total = 0

    for order in table_orders:
        table_food_total += order["total"]

    table_gst = round(table_food_total * 0.05, 2)
    table_total_with_gst = round(table_food_total + table_gst, 2)

    push_status = push_kot_to_petpooja(
        kot_id, table_id, table, customer_info, next_kot_number, table_cart
    )

    return render_template(
        "order_success.html",
        order_id=next_kot_number,
        table=table,
        total=total,
        table_orders=table_orders,
        table_food_total=table_food_total,
        table_gst=table_gst,
        table_total_with_gst=table_total_with_gst,
        push_status=push_status,
        nav_active="orders"
    )


@app.route("/orders")
def orders():
    table = resolve_table_value()

    if not table:
        return redirect("/menu")

    table_id = get_or_create_table_id(table)
    order_history = get_table_order_history(table_id)

    return render_template(
        "orders.html",
        table=table,
        orders=order_history,
        order_count=len(order_history),
        nav_active="orders"
    )


@app.route("/bill")
def bill():
    table = resolve_table_value()

    if not table:
        return redirect("/menu")

    table_id = get_or_create_table_id(table)
    bill_data = get_table_bill_summary(table_id)

    return render_template(
        "bill.html",
        table=table,
        orders=bill_data["orders"],
        food_total=bill_data["food_total"],
        gst=bill_data["gst"],
        grand_total=bill_data["grand_total"],
        rounded_total=bill_data["rounded_total"],
        nav_active="bill"
    )


@app.route("/veg")
def veg():

    table = request.args.get("table")

    return render_template(
        "veg.html",
        table=table
    )


@app.route("/nonveg")
def nonveg():

    table = request.args.get("table")

    return render_template(
        "nonveg.html",
        table=table
    )

@app.route("/takeaway")
def takeaway():
    return render_template("takeaway.html")


@app.route("/takeaway-start", methods=["POST"])
def takeaway_start():
    name = (request.form.get("name") or "").strip()
    phone = (request.form.get("phone") or "").strip()

    if not name or not phone:
        return render_template(
            "takeaway.html",
            error="Please fill in your name and phone to continue.",
            name=name, phone=phone
        )

    # Persisted, atomic counter in Postgres instead of an in-memory global —
    # avoids duplicate tokens under concurrent requests or after a restart.
    # UPDATE ... RETURNING does the read-increment-write in one atomic
    # statement, so there's no separate SELECT-then-UPDATE race window
    # (unlike the old SQLite "BEGIN IMMEDIATE" + SELECT + UPDATE approach).
    with get_db_connection() as conn:
        row = conn.execute(
            "UPDATE counters SET value = value + 1 WHERE name = 'takeaway_token' RETURNING value"
        ).fetchone()
        next_value = row["value"]
        conn.commit()

    token = f"TK{next_value:03d}"
    table_id = get_or_create_table_id(token)
    save_table_customer_info(table_id, name, phone)

    return redirect(f"/menu?table={token}")


@app.route("/petpooja/callback/add", methods=["POST"])
def petpooja_callback_add():
    """KOT Added from POS — confirms PetPooja's mapping of our order; per the
    PDF we should respond with our own order_id so PetPooja can echo it back."""
    payload = request.get_json(silent=True) or {}
    order_id = _callback_value(payload, ["order_id", "parent_order_id"])
    return jsonify({"status": "ok", "order_id": order_id})


@app.route("/petpooja/callback/confirm", methods=["POST"])
def petpooja_callback_confirm():
    payload = request.get_json(silent=True) or {}
    return jsonify(handle_petpooja_callback_confirm(payload))


@app.route("/petpooja/callback/reject", methods=["POST"])
def petpooja_callback_reject():
    payload = request.get_json(silent=True) or {}
    return jsonify(handle_petpooja_callback_reject(payload))


@app.route("/petpooja/callback/cancel", methods=["POST"])
def petpooja_callback_cancel():
    payload = request.get_json(silent=True) or {}
    return jsonify(handle_petpooja_callback_cancel(payload))


@app.route("/petpooja/callback/edit", methods=["POST"])
def petpooja_callback_edit():
    """KOT Edited from POS — logged for now; we don't change local totals
    since the manager edits items directly in POS, not in our app."""
    payload = request.get_json(silent=True) or {}
    print(f"[petpooja-callback] KOT edited in POS: {payload}")
    return jsonify({"status": "ok"})


@app.route("/petpooja/callback/bill", methods=["POST"])
def petpooja_callback_bill():
    """Send Bill — POS's final compiled bill (all KOTs for the table) once
    the manager prints it. We just log it for now; our own bill screen
    keeps showing our locally-tracked totals until this is wired up to
    replace them."""
    payload = request.get_json(silent=True) or {}
    print(f"[petpooja-callback] bill received: {payload}")
    return jsonify({"status": "ok"})


@app.route("/petpooja/callback/close", methods=["POST"])
def petpooja_callback_close():
    payload = request.get_json(silent=True) or {}
    return jsonify(handle_petpooja_callback_close(payload))


@app.route("/petpooja/push-menu", methods=["POST"])
def petpooja_push_menu():
    """
    Webhook PetPooja calls whenever the restaurant's menu changes in their
    system (the real "Push Menu" API — the old pull-based Fetch Menu API is
    deprecated). No admin token required since PetPooja itself calls this,
    but PetPooja's own restID in the payload is checked against ours so a
    stray/forged call can't overwrite the menu.
    """
    payload = request.get_json(silent=True) or {}

    restaurants = payload.get("restaurants", [])
    incoming_rest_id = restaurants[0].get("restaurantid") if restaurants else None

    if petpooja_client.rest_id and incoming_rest_id and str(incoming_rest_id) != str(petpooja_client.rest_id):
        return jsonify({"success": "0", "message": "restaurantid mismatch"}), 403

    normalized_items, raw_categories_seen = ingest_petpooja_menu_push(payload)
    refresh_menu_globals()

    category_map = load_category_map()
    unmapped_ids = {cat_id for cat_id, _ in raw_categories_seen} - {
        str(pid) for ids in category_map.values() for pid in ids
    }

    if unmapped_ids:
        print(f"[petpooja-menu] unmapped category ids: {sorted(unmapped_ids)} — add them to category_map.json")

    return jsonify({"success": "1", "items_synced": len(normalized_items)})


@app.route("/admin/settle-table", methods=["POST"])
@require_admin_token
def admin_settle_table():
    """
    Manual safety-net for staff to force-clear a table — the primary signal
    is now the /petpooja/callback/close webhook (confirmed to fire even on
    fully-manual POS settlement). Keep this as a fallback in case a callback
    is missed/delayed.
    """
    table = (request.form.get("table") or request.args.get("table") or "").strip()

    if not table:
        return jsonify({"status": "error", "message": "table is required"}), 400

    table_id = get_or_create_table_id(table)
    settle_and_clear_table(table_id)

    return jsonify({"status": "ok", "table": table})


@app.route("/admin/menu-status")
@require_admin_token
def admin_menu_status():
    """
    Read-only visibility into the last menu push received from PetPooja —
    useful since menu sync is now inbound-only (no manual pull trigger).
    """
    cached_items = load_petpooja_items_from_db()
    category_map = load_category_map()

    raw_categories_seen = sorted({
        (item["petpooja_category_id"], item["petpooja_category_name"])
        for item in cached_items
        if item["petpooja_category_id"]
    })
    unmapped_ids = {cat_id for cat_id, _ in raw_categories_seen} - {
        str(pid) for ids in category_map.values() for pid in ids
    }

    return jsonify({
        "status": "ok",
        "items_cached": len(cached_items),
        "raw_categories_seen": [
            {"category_id": cid, "category_name": cname} for cid, cname in raw_categories_seen
        ],
        "unmapped_category_ids": sorted(unmapped_ids),
        "note": (
            "Menu sync is inbound-only: PetPooja calls /petpooja/push-menu whenever "
            "their menu changes. Add any unmapped_category_ids to category_map.json "
            "under the matching our_category_key, then wait for (or ask PetPooja to "
            "resend) the next push."
        )
    })



if __name__ == "__main__":
    app.run(debug=app.debug)
