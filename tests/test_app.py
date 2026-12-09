import atexit
import base64
import hashlib
import hmac
import json
import os
import tempfile
import unittest


_test_directory = tempfile.TemporaryDirectory()
os.environ["DATABASE_PATH"] = os.path.join(_test_directory.name, "import.db")
atexit.register(_test_directory.cleanup)

import app as shopify_app


class ShopifyIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.database = os.path.join(_test_directory.name, "test.db")
        if os.path.exists(self.database):
            os.remove(self.database)
        shopify_app.app.config.update(TESTING=True, DATABASE=self.database)
        shopify_app.init_db()
        shopify_app.os.environ["SHOPIFY_WEBHOOK_SECRET"] = "test-webhook-secret"
        self.client = shopify_app.app.test_client()
        with shopify_app.get_db() as connection:
            connection.execute(
                """
                INSERT INTO products (name, sku, stock_qty, location)
                VALUES (?, ?, ?, ?)
                """,
                ("Classic Rug", "SKU-CR-001", 5, "A1-01"),
            )

    def tearDown(self):
        shopify_app.os.environ.pop("SHOPIFY_WEBHOOK_SECRET", None)
        if os.path.exists(self.database):
            os.remove(self.database)

    def signed_webhook(self, payload, secret="test-webhook-secret"):
        body = json.dumps(payload).encode("utf-8")
        signature = base64.b64encode(
            hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
        ).decode("ascii")
        return self.client.post(
            "/shopify/order",
            data=body,
            content_type="application/json",
            headers={"X-Shopify-Hmac-Sha256": signature},
        )

    def test_signed_order_saves_order_and_decreases_inventory(self):
        response = self.signed_webhook(
            {"id": 101, "line_items": [{"sku": "SKU-CR-001", "quantity": 2}]}
        )

        self.assertEqual(response.status_code, 200)
        inventory = self.client.get("/inventory").get_json()
        self.assertEqual(inventory[0][3], 3)
        with shopify_app.get_db() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 1
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM order_items").fetchone()[0],
                1,
            )

    def test_duplicate_order_does_not_decrease_inventory_twice(self):
        payload = {
            "id": 102,
            "line_items": [{"sku": "SKU-CR-001", "quantity": 2}],
        }

        first_response = self.signed_webhook(payload)
        duplicate_response = self.signed_webhook(payload)

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(duplicate_response.status_code, 200)
        self.assertTrue(duplicate_response.get_json()["duplicate"])
        self.assertEqual(self.client.get("/inventory").get_json()[0][3], 3)
        with shopify_app.get_db() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 1
            )

    def test_existing_order_ids_are_backfilled_for_duplicate_detection(self):
        with shopify_app.get_db() as connection:
            connection.executemany(
                """
                INSERT INTO orders (shopify_order_id, status, created_at)
                VALUES (?, ?, datetime('now'))
                """,
                [("108", "NEW"), ("108", "NEW")],
            )

        shopify_app.init_db()
        response = self.signed_webhook(
            {"id": 108, "line_items": [{"sku": "SKU-CR-001", "quantity": 1}]}
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["duplicate"])
        self.assertEqual(self.client.get("/inventory").get_json()[0][3], 5)
        with shopify_app.get_db() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 2
            )

    def test_invalid_signature_is_rejected_without_processing_order(self):
        response = self.signed_webhook(
            {"id": 103, "line_items": [{"sku": "SKU-CR-001", "quantity": 1}]},
            secret="wrong-secret",
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.client.get("/inventory").get_json()[0][3], 5)

    def test_webhook_is_disabled_when_signing_secret_is_missing(self):
        shopify_app.os.environ.pop("SHOPIFY_WEBHOOK_SECRET", None)

        response = self.signed_webhook(
            {"id": 106, "line_items": [{"sku": "SKU-CR-001", "quantity": 1}]}
        )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.client.get("/inventory").get_json()[0][3], 5)

    def test_invalid_quantity_and_insufficient_stock_leave_order_unprocessed(self):
        invalid_quantity = self.signed_webhook(
            {"id": 104, "line_items": [{"sku": "SKU-CR-001", "quantity": True}]}
        )
        insufficient_stock = self.signed_webhook(
            {"id": 105, "line_items": [{"sku": "SKU-CR-001", "quantity": 6}]}
        )
        unknown_sku = self.signed_webhook(
            {"id": 107, "line_items": [{"sku": "UNKNOWN", "quantity": 1}]}
        )

        self.assertEqual(invalid_quantity.status_code, 400)
        self.assertEqual(insufficient_stock.status_code, 409)
        self.assertEqual(unknown_sku.status_code, 422)
        self.assertEqual(self.client.get("/inventory").get_json()[0][3], 5)
        with shopify_app.get_db() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0
            )

    def test_inventory_update_validates_quantity_and_sku(self):
        invalid_quantity = self.client.post(
            "/inventory/update",
            json={"sku": "SKU-CR-001", "qty": -1},
        )
        missing_product = self.client.post(
            "/inventory/update",
            json={"sku": "UNKNOWN", "qty": 10},
        )

        self.assertEqual(invalid_quantity.status_code, 400)
        self.assertEqual(missing_product.status_code, 404)
        self.assertEqual(self.client.get("/inventory").get_json()[0][3], 5)

    def test_dashboard_returns_orders_and_inventory_for_react(self):
        self.signed_webhook(
            {
                "id": 109,
                "customer": {"first_name": "Ava", "last_name": "Johnson"},
                "total_price": "25.50",
                "line_items": [{"sku": "SKU-CR-001", "quantity": 2}],
            }
        )
        with shopify_app.get_db() as connection:
            cursor = connection.execute(
                """
                INSERT INTO orders
                    (shopify_order_id, status, created_at, customer, total)
                VALUES (?, ?, datetime('now'), ?, ?)
                """,
                ("110", "CANCELLED", "Noah Smith", 99),
            )
            connection.execute(
                """
                INSERT INTO order_items (order_id, product_id, qty)
                VALUES (?, ?, ?)
                """,
                (cursor.lastrowid, 1, 1),
            )

        response = self.client.get(
            "/api/dashboard", headers={"Origin": "http://localhost:3000"}
        )
        data = response.get_json()
        shopify_order = next(
            order for order in data["orders"] if order["id"] == "109"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["Access-Control-Allow-Origin"], "http://localhost:3000"
        )
        self.assertEqual(data["revenue"], 25.5)
        self.assertEqual(data["order_count"], 1)
        self.assertEqual(len(data["orders"]), 2)
        self.assertEqual(shopify_order["customer"], "Ava Johnson")
        self.assertEqual(shopify_order["status"], "Processing")
        self.assertEqual(
            shopify_order["items"],
            [{"product": "Classic Rug", "quantity": 2}],
        )
        self.assertEqual(data["products"][0]["stock"], 3)
        self.assertEqual(data["products"][0]["sold"], 2)
        self.assertEqual(len(self.client.get("/inventory").get_json()[0]), 5)


if __name__ == "__main__":
    unittest.main()
