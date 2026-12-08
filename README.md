# Inventory Management System

A Python and PostgreSQL inventory project for a grocery store. Manage products, stock, and sales from the FastAPI dashboard or the command-line menu. Prices are in Pakistani rupees (PKR).

## Start a fresh clone with Docker Compose

From the repository in PowerShell, copy the example only if you have no `.env` yet. Set `COMPOSE_DB_PASSWORD` to a new password. The Compose app uses the private `db` service and the `inventory_demo` database in a project-scoped volume. PostgreSQL has no published host port. The `PG*` values in `.env` still configure the separate PowerShell setup.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose up --build --wait
```

Open [the dashboard on port 8002](http://127.0.0.1:8002/admin), or set `COMPOSE_APP_PORT` to another free port. To add fictional demo products, run `docker compose exec app python demo_data.py`. Re-running it skips the products it already created. Demo opening stock has unknown purchase cost.

On a fresh volume, PostgreSQL runs `schema.sql`, then `categories.sql`, then numbered migrations `001` through `009`. The app waits for the resulting schema to be ready. The init scripts run once on that volume. `docker compose down` stops the services and keeps the volume. For a separate smoke test, use a fresh project name such as `docker compose -p inventory-smoke up --build --wait` and give it a free app port.

## Run locally with PowerShell

## Requirements

- Python 3.10 or later
- A running PostgreSQL server

From the project folder in PowerShell, install the Python dependencies.

```powershell
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

## Set up PostgreSQL

Edit `.env` with your PostgreSQL connection details. The example uses `localhost:5432`, the `inventory_db` database, and the `postgres` role. Set `PGPASSWORD` to your local PostgreSQL password.

For a new installation, create `inventory_db` in pgAdmin or use these commands in PowerShell with the PostgreSQL command-line tools on your `PATH`.

```powershell
createdb -h localhost -p 5432 -U postgres inventory_db
```

Load the base schema into an empty database from PowerShell.

```powershell
psql -h localhost -p 5432 -U postgres -d inventory_db -v ON_ERROR_STOP=1 -f schema.sql
```

On a fresh database, continue with `categories.sql` and the numbered migrations `001` through `009` in order. `sales_dashboard.sql` and `product_constraints.sql` are older upgrades whose changes are already in the base schema.

For existing installations with the `products.unit` column, apply [sales_dashboard.sql](sales_dashboard.sql) if the database still needs decimal sales quantities or sale retry keys. Fresh installations already have these in the base schema.

```powershell
psql -h localhost -p 5432 -U postgres -d inventory_db -v ON_ERROR_STOP=1 -f sales_dashboard.sql
```

For both new and existing installations, run the category migration after creating the products table. It imports existing category names and makes categories available before their first product is added.

```powershell
psql -h localhost -p 5432 -U postgres -d inventory_db -v ON_ERROR_STOP=1 -f categories.sql
psql -h localhost -p 5432 -U postgres -d inventory_db -v ON_ERROR_STOP=1 -f migrations/001_stock_movements.sql
```

The stock movement migration starts history from installation. Earlier sales remain in Sales history and Sales Reports.

Apply the supplier and purchasing migrations in order, skipping any migration already applied to this database.

```powershell
psql -h localhost -p 5432 -U postgres -d inventory_db -v ON_ERROR_STOP=1 -f migrations/002_suppliers.sql
psql -h localhost -p 5432 -U postgres -d inventory_db -v ON_ERROR_STOP=1 -f migrations/003_purchase_orders.sql
```

Apply the sales returns migration after the stock movement migration. It restores the original sale unit from linked sale movements where available.

```powershell
psql -h localhost -p 5432 -U postgres -d inventory_db -v ON_ERROR_STOP=1 -f migrations/004_sales_returns.sql
```

Stop the dashboard and CLI during the schema upgrade. After `004`, apply the FIFO cost migration once.

```powershell
psql -h localhost -p 5432 -U postgres -d inventory_db -v ON_ERROR_STOP=1 -f migrations/005_fifo_costs.sql
```

If your database is already at `002`, apply `003`, `004`, then `005` before starting the updated app. The FIFO migration starts cost tracking from the upgrade. It records existing on-hand stock as unknown cost and leaves historical sales without cost allocations.

After `005`, apply these migrations in order. If the product barcode table already exists from `006`, start at `007`.

```powershell
psql -h localhost -p 5432 -U postgres -d inventory_db -v ON_ERROR_STOP=1 -f migrations/006_product_barcodes.sql
psql -h localhost -p 5432 -U postgres -d inventory_db -v ON_ERROR_STOP=1 -f migrations/007_pos_receipts.sql
psql -h localhost -p 5432 -U postgres -d inventory_db -v ON_ERROR_STOP=1 -f migrations/008_cash_register.sql
psql -h localhost -p 5432 -U postgres -d inventory_db -v ON_ERROR_STOP=1 -f migrations/009_pos_discounts.sql
```

Bulk label printing shares the product barcode and checkout schema and needs no separate migration.

## Load sample inventory (optional)

Use the following command if your checkout includes `seed_inventory.py`.

```powershell
python seed_inventory.py
```

The seed script adds 200 Pakistani grocery products across 10 categories, with 20 products per category and a few low-stock items. Product names include selling units, such as `Masoor dal (500 g)`. A quantity of `30` for that product means 30 packets, and minimum stock uses the same unit.

The script matches products by full name and category, ignoring capitalization and surrounding spaces. It skips existing matches and reports the inserted, existing, and verified counts for each category.

## Run the command-line menu

```powershell
python main.py
```

| Option | Action |
| --- | --- |
| 1 | Add a product with a price, quantity, minimum stock, and optional category |
| C | Add a category |
| 2 | View products and their IDs |
| 3 | Update a product by ID |
| 4 | Add stock by product ID |
| 5 | Remove stock by product ID |
| 6 | Delete a product that has no recorded sales |
| 7 | Record a sale by product ID and quantity |
| H | View a product’s stock movement history |
| 8 | Exit |

When adding a product, enter the price as a number such as `190.00` and choose a stock unit. Kilograms allow three decimal places, dozens allow whole and half values, and pieces must be whole. At the category prompt, type an existing category name, enter a new one, or leave it blank.

The sale option saves the current unit price and deducts the quantity in one transaction. It accepts a positive quantity up to the available stock.

## Run the web dashboard

In a separate PowerShell window from the project folder, start the development server.

```powershell
python -m uvicorn admin_app:app --host 127.0.0.1 --port 8000 --reload
```

| Address | What it shows |
| --- | --- |
| [/admin](http://127.0.0.1:8000/admin) | Inventory totals, low-stock shortcut, and product tools |
| [/admin/products](http://127.0.0.1:8000/admin/products) | Search, filter, sort, and manage products |
| [/admin/stock](http://127.0.0.1:8000/admin/stock) | Stock levels and adjustment forms |
| [/admin/sales](http://127.0.0.1:8000/admin/sales) | Sale history, line discounts, returns, and refunds in PKR |
| [/admin/checkout](http://127.0.0.1:8000/admin/checkout) | Product scanning and lookup, cart, cash payment, and saved receipts |
| [/admin/register](http://127.0.0.1:8000/admin/register) | Open and close a cash register shift, reconcile cash, and review previous shifts |
| [/admin/products/labels](http://127.0.0.1:8000/admin/products/labels) | Select and print QR labels on A4 sheets or as single labels |
| [/admin/sales/reports](http://127.0.0.1:8000/admin/sales/reports) | Gross sales, refunds, net sales, known cost of goods sold, and gross profit by day and product, with CSV export |
| [/admin/suppliers](http://127.0.0.1:8000/admin/suppliers) | Suppliers and linked products |
| [/admin/purchase-orders](http://127.0.0.1:8000/admin/purchase-orders) | Purchase order drafts, expected deliveries, and receiving |
| [/admin/reorder-suggestions](http://127.0.0.1:8000/admin/reorder-suggestions) | Stock-based reorder suggestions, manual review, and incoming delivery exceptions |
| [/api/products](http://127.0.0.1:8000/api/products) | JSON with `Total` and `Products`. Prices are strings with two decimal places |
| [/docs](http://127.0.0.1:8000/docs) | Interactive API documentation |

From a product row, choose **Manage** to see details and open stock, sale, or deletion forms. Change stock through **Add stock**, **Remove stock**, or **Record sale**. The edit form shows the stock unit and current quantity for reference.

Choose **Add category** beside **Add product** to save a category on its own. In the **Add product** form, you can also enter a category name and choose **Add category** to save it and keep filling in the product. Both the dashboard and CLI reuse existing names regardless of capitalization or surrounding spaces.

Choose **Manage**, then **Stock History**, to see signed movements, notes, and the stock balance after each change. The **Low stock** filter opens the restock queue. Its **Restock** action starts with the amount needed to reach minimum stock.

In **Sales History**, choose **Return**, enter the quantity, condition, and reason, then preview the refund before confirming. Resellable returns add stock and appear in **Stock History**. Damaged returns leave stock on hand unchanged. Refunds are recorded locally using the sale’s original price. The app rounds the cumulative refund to paisa so partial returns add up to the displayed sale total when all items are returned. Older sales without a recorded unit or price appear for review before a refund can be recorded.

In **Suppliers**, link products to an active supplier. In **Purchase Orders**, create a draft for that supplier and add the quantities and purchase costs per unit. Confirm the draft to mark it **Ordered**. On the order page, enter the amount that arrived for each item in **This delivery** and choose **Record delivery**. Each delivery increases stock and records a restock movement. The order stays **Partially received** until every item is complete.

Open **Reorder Suggestions** and select a product to review its forecast or enter a manual order quantity. Choose an active linked supplier and recalculate to use its lead time. The forecast uses the previous 28 completed days in Pakistan time, with at least 14 days of verified continuous availability and at least 3 eligible days with sales. The forecast uses minimum stock as safety stock. Confirmed or partially received orders from any supplier count toward incoming stock when their remaining quantity is due within the selected lead-time window, including today. Overdue and undated shipments appear separately.

Review the quantity and enter a purchase cost to create a draft purchase order. Reorder Suggestions uses the existing stock, sales, supplier, and purchase order tables and requires no additional migration.

### Gross profit and cost coverage

Each purchase delivery adds a cost layer at the purchase order's unit cost. Sales and stock removals consume the oldest available layers first, including unknown-cost layers. Initial stock for a new product and manual stock additions or upward corrections have unknown cost.

Returns use the original sale allocations in the order they were used. A damaged return records a refund and uses up its share of the original allocations. It leaves inventory and cost of goods sold unchanged. A resellable return adds the returned quantity as new available stock at its original cost and reverses that cost of goods sold. A resellable return with unknown original cost restocks at unknown cost.

The date filter includes both endpoints in Pakistan time. Gross sales count on the sale date. Refunds and any related cost reversal count on the return date. Complete gross profit equals net sales less cost of goods sold. Partial profit includes the portions of sales with both a valid price and a known cost, the matching portions of resellable refunds, and all damaged-item refunds. The report prorates sale or refund amounts by known-cost quantity for mixed-cost transactions. It shows profit as unavailable when none of the selected activity can be valued. Daily and product subtotals round to paisa independently.

### Checkout, shifts, discounts, and labels

1. In **Products → Print Labels**, search or filter by category, select products, and enter the number of copies. The preview offers an A4 sheet or one 65 × 45 mm label per page. Choose **Print or save as PDF** and use actual size to keep label dimensions.
2. In **Register**, open a shift with starting cash. In **Checkout**, use **Scan with camera**, scan using a keyboard-mode scanner, or type a code and press Enter. Camera access requires a secure browser context and permission. The code field stays available when camera access fails or no code is read.
3. New QR codes encode `product:<id>` and print the same numeric ID underneath. In **Barcode or QR code** mode, a bare numeric code matches a registered barcode first. Use **Product ID** mode for the printed number when it overlaps a registered barcode. Existing QR codes and barcodes retain their exact spelling, including leading zeros.
4. Set quantities, optionally apply one fixed PKR or percentage discount per line, and enter cash tendered. Confirm once and print the saved receipt. Choose **Standard** for A4 or **Narrow (80 mm)** for a receipt roll. Set `STORE_NAME` and `STORE_CONTACT` in `.env` and restart the app to change the receipt header.
5. Choose **Reprint** in **Recent receipts**, or find the receipt by number in **Sales History**. The search lists every item on the receipt and shows returned and returnable quantities. **All sales** restores the full history, including sales without a POS receipt.
6. For a POS refund, choose **Return** in **Sales History** and confirm during an open shift. Partial refunds use the amount paid after discounts and round cumulatively. Product-dashboard and CLI sales have no cash tender recorded, so they stay outside register reconciliation. Reports and CSV show discounts on the sale date. Net sales equal gross sales less discounts and refunds.
7. In **Register**, enter counted cash and close the shift. Expected cash is starting cash plus POS cash sales less POS refunds in that shift. The difference is counted cash minus expected cash.

## Run integration tests

Configure `.env` as above and use a PostgreSQL role with permission to create a database. The tests create and remove a uniquely named `inventory_test_*` database using the base schema and migrations. FastAPI’s test client runs requests in-process.

```powershell
python -B -m pytest -p no:cacheprovider
```

To include the browser workflow test, install Playwright and use an installed Edge or Chrome channel.

```powershell
python -m pip install playwright
$env:INVENTORY_BROWSER_CHANNEL = "msedge"
python -B -m pytest -p no:cacheprovider tests/test_checkout_browser.py
```

## Project files

| File | Purpose |
| --- | --- |
| [main.py](main.py) | Command-line prompts and menu |
| [models.py](models.py) | PostgreSQL queries for products, stock, and sales |
| [database.py](database.py) | PostgreSQL connection helper |
| [admin_app.py](admin_app.py) | FastAPI app and product routes |
| [reorder.py](reorder.py) | Stock availability, demand forecasts, and reorder calculations |
| [templates](templates/) | Jinja2 pages and product action forms |
| [static](static/) | Dashboard styles and interactions |
| [sales_dashboard.sql](sales_dashboard.sql) | Existing database migration for decimal sales and safe sale retries |
| [categories.sql](categories.sql) | Shared category list and registration of categories entered on products |
| [schema.sql](schema.sql) | Base schema for fresh installations |
| [migrations/001_stock_movements.sql](migrations/001_stock_movements.sql) | Stock movement history and sale-date index |
| [migrations/003_purchase_orders.sql](migrations/003_purchase_orders.sql) | Purchase orders, line items, and delivery records |
| [migrations/004_sales_returns.sql](migrations/004_sales_returns.sql) | Original sale units, return refunds, and linked stock movements |
| [migrations/005_fifo_costs.sql](migrations/005_fifo_costs.sql) | FIFO layers, sale allocations, and return allocations |
| [costing.py](costing.py) | FIFO consumption and restocking at original cost |
| [reports.py](reports.py) | Shared daily, product, and overall gross profit totals for HTML and CSV |
| [pos.py](pos.py), [cash_register.py](cash_register.py) | Atomic checkout, saved receipts, and cash reconciliation |
| [qr_labels.py](qr_labels.py), [static/checkout.js](static/checkout.js) | QR label generation and camera or keyboard entry. Camera decoding uses [jsQR 1.4.0](https://github.com/cozmo/jsQR). |
| [tests](tests/) | PostgreSQL integration suite |
| [product_constraints.sql](product_constraints.sql) | Adds the price and stock checks to an existing `products` table that lacks them |
