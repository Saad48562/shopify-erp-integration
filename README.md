# Shopify ERP Integration

A small Flask application that receives Shopify order webhooks, stores orders
in SQLite, and deducts the matching products from ERP inventory.

## What this project demonstrates

- Flask REST endpoints for listing and updating inventory.
- A dashboard endpoint that turns the SQLite records into data for the React app.
- Shopify webhook signature verification with HMAC-SHA256.
- Order deduplication so Shopify retries cannot deduct stock twice.
- Atomic order processing: an invalid item or insufficient stock leaves the
  whole order and inventory unchanged.
- Automated tests for the security and inventory behavior.

## Run locally (Windows PowerShell)

1. Open PowerShell in this project folder.
2. Create and activate a virtual environment:

   ```powershell
   py -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

3. Install Flask:

   ```powershell
   py -m pip install -r requirements.txt
   ```

4. Run the tests:

   ```powershell
   py -m unittest discover -s tests -v
   ```

5. Configure the signing secret for the Shopify app that sends the webhook.
   Keep this secret private; do not put it in source code or commit it:

   ```powershell
   $env:SHOPIFY_WEBHOOK_SECRET = "your-app-webhook-signing-secret"
   ```

6. Create the local database, add sample products, and start the API:

   ```powershell
   py seed_db.py
   py app.py
   ```

   The API listens at `http://127.0.0.1:5000`. The signing-secret environment
   variable is only set for the current PowerShell window; set it again in a
   new window before starting the app. If `py` is not recognized on your
   computer, replace `py` with `python` in these commands.

7. Start the React dashboard in a second terminal. In the
   `Admin-Dashboard-React-main` folder, run `npm ci` and then `npm start`.
   The dashboard reads `GET http://127.0.0.1:5000/api/dashboard` and refreshes
   its data every five seconds.

For a Shopify webhook to reach a local development server, you need a secure
tunnel such as ngrok and must configure Shopify to send order-created events
to `https://<your-tunnel-host>/shopify/order`. Do not expose the endpoint
without configuring the webhook signing secret.

## API endpoints

### `GET /inventory`

Returns the inventory as rows containing `id`, `name`, `sku`, `stock_qty`, and
`location`.

### `GET /api/dashboard`

Returns orders and inventory in the format used by the React dashboard. It
includes order totals and counts, customer names, order items, current stock,
and units sold. Local React development is allowed from `localhost:3000` and
`127.0.0.1:3000`.

### `POST /inventory/update`

Sets the stock quantity for an existing SKU. The quantity must be a
non-negative integer.

```json
{
  "sku": "SKU-CR-001",
  "qty": 110
}
```

### `POST /shopify/order`

Accepts a Shopify order payload. Shopify must include the
`X-Shopify-Hmac-Sha256` header, computed from the exact raw request body using
the configured `SHOPIFY_WEBHOOK_SECRET`.

```json
{
  "id": 123456789,
  "line_items": [
    {
      "sku": "SKU-CR-001",
      "quantity": 2
    }
  ]
}
```

Each item needs a known SKU and a positive integer quantity. An order with an
unknown SKU is rejected; an order that exceeds available stock is rejected.
Both cases leave the database unchanged. Re-delivery of an already processed
order returns a successful response marked `"duplicate": true` without
deducting stock again. Shopify's `total_price` is saved for dashboard revenue,
and the customer's name is shown when Shopify includes it.

The existing product records do not include prices, so the dashboard shows a
dash for those prices. Revenue comes from the order's `total_price` or its
line-item prices. Existing orders have no saved total, so their revenue appears
as zero.

## Database

The SQLite database is `erp.db` beside `app.py` by default. Set `DATABASE_PATH`
to use a different file. `python seed_db.py` adds the sample products if the
products table is empty. The app creates its tables when started.

Orders and inventory changes are committed together. The `processed_orders`
table records Shopify order IDs for safe duplicate detection and is populated
from existing orders when the app initializes its schema.
