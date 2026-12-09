import base64
from contextlib import contextmanager
import hashlib
import hmac
import math
import os
import sqlite3

from flask import Flask, jsonify, request


app = Flask(__name__)
FRONTEND_ORIGINS = {
    "http://localhost:3000",
    "http://127.0.0.1:3000",
}
app.config["DATABASE"] = os.environ.get(
    "DATABASE_PATH", os.path.join(os.path.dirname(__file__), "erp.db")
)


@contextmanager
def get_db():
    connection = sqlite3.connect(app.config["DATABASE"], timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def init_db():
    with get_db() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT,
                sku TEXT UNIQUE,
                stock_qty INTEGER,
                location TEXT,
                price REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shopify_order_id TEXT,
                status TEXT,
                created_at TEXT,
                customer TEXT NOT NULL DEFAULT 'Shopify customer',
                total REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS order_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER,
                product_id INTEGER,
                qty INTEGER,
                FOREIGN KEY (order_id) REFERENCES orders(id),
                FOREIGN KEY (product_id) REFERENCES products(id),
                CHECK (qty > 0)
            );
            CREATE TABLE IF NOT EXISTS processed_orders (
                shopify_order_id TEXT PRIMARY KEY,
                order_id INTEGER NOT NULL UNIQUE,
                FOREIGN KEY (order_id) REFERENCES orders(id)
            );
            """
        )
        product_columns = {
            column["name"]
            for column in connection.execute("PRAGMA table_info(products)")
        }
        if "price" not in product_columns:
            connection.execute(
                "ALTER TABLE products ADD COLUMN price REAL NOT NULL DEFAULT 0"
            )

        order_columns = {
            column["name"] for column in connection.execute("PRAGMA table_info(orders)")
        }
        if "customer" not in order_columns:
            connection.execute(
                "ALTER TABLE orders ADD COLUMN customer TEXT NOT NULL "
                "DEFAULT 'Shopify customer'"
            )
        if "total" not in order_columns:
            connection.execute(
                "ALTER TABLE orders ADD COLUMN total REAL NOT NULL DEFAULT 0"
            )

        connection.execute(
            """
            INSERT OR IGNORE INTO processed_orders (shopify_order_id, order_id)
            SELECT shopify_order_id, MIN(id)
            FROM orders
            WHERE shopify_order_id IS NOT NULL
            GROUP BY shopify_order_id
            """
        )


init_db()


@app.after_request
def add_cors_headers(response):
    origin = request.headers.get("Origin")
    if origin in FRONTEND_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Vary"] = "Origin"
    return response


class OrderProcessingError(Exception):
    def __init__(self, message, status_code):
        super().__init__(message)
        self.status_code = status_code


def valid_order_payload(data):
    if not isinstance(data, dict):
        return None, None, "Request body must be a JSON object."

    order_id = data.get("id")
    if isinstance(order_id, bool) or not isinstance(order_id, (str, int)):
        return None, None, "Order id must be a non-empty string or integer."
    order_id = str(order_id).strip()
    if not order_id:
        return None, None, "Order id must be a non-empty string or integer."

    line_items = data.get("line_items")
    if not isinstance(line_items, list) or not line_items:
        return None, None, "line_items must be a non-empty list."

    validated_items = []
    for item in line_items:
        if not isinstance(item, dict):
            return None, None, "Each line item must be a JSON object."
        sku = item.get("sku")
        if not isinstance(sku, str) or not sku.strip():
            return None, None, "Each line item must have a non-empty SKU."
        quantity = item.get("quantity")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            return None, None, "Each line item quantity must be a positive integer."
        validated_items.append({"sku": sku.strip(), "quantity": quantity})

    return order_id, validated_items, None


def get_order_total(data, line_items):
    try:
        if data.get("total_price") is not None:
            if isinstance(data["total_price"], bool):
                return None
            total = float(data["total_price"])
        else:
            total = 0
            for item in line_items:
                price = item.get("price", 0)
                if isinstance(price, bool):
                    return None
                total += float(price) * item["quantity"]
    except (TypeError, ValueError):
        return None

    if not math.isfinite(total) or total < 0:
        return None
    return total


def get_customer_name(data):
    customer = data.get("customer")
    if not isinstance(customer, dict):
        return "Shopify customer"

    name = " ".join(
        part.strip()
        for part in (customer.get("first_name"), customer.get("last_name"))
        if isinstance(part, str) and part.strip()
    )
    if name:
        return name

    email = customer.get("email")
    if isinstance(email, str) and email.strip():
        return email.strip()
    return "Shopify customer"


@app.route("/inventory", methods=["GET"])
def get_inventory():
    with get_db() as connection:
        products = connection.execute(
            "SELECT id, name, sku, stock_qty, location FROM products"
        ).fetchall()
    return jsonify([tuple(product) for product in products])


@app.route("/api/dashboard", methods=["GET"])
def get_dashboard():
    with get_db() as connection:
        products = connection.execute(
            """
            SELECT
                p.id,
                p.name,
                p.sku,
                p.stock_qty,
                p.price,
                COALESCE((
                    SELECT SUM(item.qty)
                    FROM order_items AS item
                    JOIN orders AS related_order ON related_order.id = item.order_id
                    WHERE item.product_id = p.id
                      AND UPPER(related_order.status) != 'CANCELLED'
                ), 0) AS sold
            FROM products AS p
            ORDER BY p.id
            """
        ).fetchall()
        orders = connection.execute(
            """
            SELECT id, shopify_order_id, customer, status, created_at, total
            FROM orders
            ORDER BY created_at DESC, id DESC
            """
        ).fetchall()
        items = connection.execute(
            """
            SELECT order_items.order_id, products.name, order_items.qty
            FROM order_items
            JOIN products ON products.id = order_items.product_id
            ORDER BY order_items.id
            """
        ).fetchall()

    items_by_order = {}
    for item in items:
        items_by_order.setdefault(item["order_id"], []).append(
            {"product": item["name"], "quantity": item["qty"]}
        )

    dashboard_orders = []
    for order in orders:
        status = order["status"] or "NEW"
        if status.upper() == "NEW":
            status = "Processing"
        else:
            status = status.title()

        dashboard_orders.append(
            {
                "id": str(order["shopify_order_id"] or order["id"]),
                "customer": order["customer"] or "Shopify customer",
                "date": order["created_at"],
                "status": status,
                "total": float(order["total"] or 0),
                "items": items_by_order.get(order["id"], []),
            }
        )

    active_orders = [
        order
        for order in dashboard_orders
        if order["status"].lower() != "cancelled"
    ]
    dashboard_products = [
        {
            "id": str(product["id"]),
            "name": product["name"] or "",
            "sku": product["sku"] or "",
            "stock": product["stock_qty"] or 0,
            "price": float(product["price"] or 0),
            "sold": product["sold"] or 0,
        }
        for product in products
    ]

    return jsonify(
        {
            "revenue": sum(order["total"] for order in active_orders),
            "order_count": len(active_orders),
            "orders": dashboard_orders,
            "products": dashboard_products,
        }
    )


@app.route("/inventory/update", methods=["POST"])
def update_inventory():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object."}), 400

    sku = data.get("sku")
    quantity = data.get("qty")
    if not isinstance(sku, str) or not sku.strip():
        return jsonify({"error": "sku must be a non-empty string."}), 400
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
        return jsonify({"error": "qty must be a non-negative integer."}), 400

    with get_db() as connection:
        cursor = connection.execute(
            "UPDATE products SET stock_qty = ? WHERE sku = ?",
            (quantity, sku.strip()),
        )
        if cursor.rowcount == 0:
            return jsonify({"error": "Product SKU was not found."}), 404

    return jsonify({"message": "Inventory updated"})


@app.route("/shopify/order", methods=["POST"])
def shopify_order_webhook():
    secret = os.environ.get("SHOPIFY_WEBHOOK_SECRET")
    if not secret:
        return jsonify({"error": "Webhook signing secret is not configured."}), 503

    provided_signature = request.headers.get("X-Shopify-Hmac-Sha256", "")
    try:
        provided_signature = provided_signature.encode("ascii")
    except UnicodeEncodeError:
        return jsonify({"error": "Invalid Shopify webhook signature."}), 401
    expected_signature = base64.b64encode(
        hmac.new(
            secret.encode("utf-8"),
            request.get_data(),
            hashlib.sha256,
        ).digest()
    )
    if not hmac.compare_digest(expected_signature, provided_signature):
        return jsonify({"error": "Invalid Shopify webhook signature."}), 401

    order_id, line_items, validation_error = valid_order_payload(
        request.get_json(silent=True)
    )
    if validation_error:
        return jsonify({"error": validation_error}), 400
    data = request.get_json(silent=True)
    total = get_order_total(data, data["line_items"])
    if total is None:
        return jsonify({"error": "Order total must be a non-negative number."}), 400
    customer = get_customer_name(data)

    try:
        with get_db() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing_order = connection.execute(
                "SELECT order_id FROM processed_orders WHERE shopify_order_id = ?",
                (order_id,),
            ).fetchone()
            if existing_order:
                return jsonify(
                    {"message": "Order already processed.", "duplicate": True}
                ), 200

            stock_by_sku = {}
            for item in line_items:
                sku = item["sku"]
                if sku not in stock_by_sku:
                    product = connection.execute(
                        "SELECT id, stock_qty FROM products WHERE sku = ?", (sku,)
                    ).fetchone()
                    if product is None:
                        raise OrderProcessingError(
                            "Product SKU was not found: {}.".format(sku), 422
                        )
                    quantity_in_stock = product["stock_qty"]
                    if (
                        isinstance(quantity_in_stock, bool)
                        or not isinstance(quantity_in_stock, int)
                        or quantity_in_stock < 0
                    ):
                        raise OrderProcessingError(
                            "Inventory quantity is invalid for SKU: {}.".format(sku),
                            409,
                        )
                    stock_by_sku[sku] = {
                        "product_id": product["id"],
                        "stock_qty": quantity_in_stock,
                    }

                stock = stock_by_sku[sku]
                if stock["stock_qty"] < item["quantity"]:
                    raise OrderProcessingError(
                        "Insufficient stock for SKU: {}.".format(sku), 409
                    )
                stock["stock_qty"] -= item["quantity"]

            cursor = connection.execute(
                """
                INSERT INTO orders
                    (shopify_order_id, status, created_at, customer, total)
                VALUES (?, ?, datetime('now'), ?, ?)
                """,
                (order_id, "NEW", customer, total),
            )
            erp_order_id = cursor.lastrowid

            for sku, stock in stock_by_sku.items():
                connection.execute(
                    "UPDATE products SET stock_qty = ? WHERE id = ?",
                    (stock["stock_qty"], stock["product_id"]),
                )

            for item in line_items:
                connection.execute(
                    """
                    INSERT INTO order_items (order_id, product_id, qty)
                    VALUES (?, ?, ?)
                    """,
                    (
                        erp_order_id,
                        stock_by_sku[item["sku"]]["product_id"],
                        item["quantity"],
                    ),
                )

            connection.execute(
                """
                INSERT INTO processed_orders (shopify_order_id, order_id)
                VALUES (?, ?)
                """,
                (order_id, erp_order_id),
            )
    except OrderProcessingError as error:
        return jsonify({"error": str(error)}), error.status_code

    return jsonify({"message": "Order saved to ERP and stock updated"})


if __name__ == "__main__":
    app.run(debug=False)
