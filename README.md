# Inventory Management System

## Dependencies

- **Docker Compose:** Docker Desktop with the `docker compose` command.
- **Manual Windows setup:** Python and PostgreSQL, with `createdb` and `psql` on your PATH. Python 3.13 and PostgreSQL 18 match the Docker setup. Install the Python packages from [requirements.txt](requirements.txt) with `python -m pip install -r requirements.txt`.
- **Browser:** Google Chrome for the dashboard steps below.

## How to run

**Open the project folder and create `.env`**

In Command Prompt (CMD), replace the example path with your clone location and run the following commands.

```cmd
cd /d "C:\path\to\Inventory_Management"
if not exist .env copy .env.example .env
notepad .env
```

PowerShell users can use these commands.

```powershell
Set-Location 'C:\path\to\Inventory_Management'
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

**Docker Compose**

1. Start Docker Desktop. In `.env`, replace `COMPOSE_DB_PASSWORD=replace-with-a-separate-compose-password` with your own password and save the file.
2. Run this in the project folder from CMD or PowerShell. Compose creates and initializes PostgreSQL on the first run.

   ```cmd
   docker compose up --build --wait
   ```

3. In CMD, open the dashboard in Chrome. If you changed `COMPOSE_APP_PORT` in `.env`, use that port in the URL.

   ```cmd
   start "" chrome "http://127.0.0.1:8002/admin"
   ```

**Manual Windows setup**

1. Start your local PostgreSQL service. In `.env`, replace `PGPASSWORD=replace-with-your-local-password` with your PostgreSQL password and save the file. The commands below use the example settings `PGHOST=localhost`, `PGPORT=5432`, `PGUSER=postgres`, and `PGDATABASE=inventory_db`. If you change them, use the same values in the commands.
2. Install the packages and create a new database from CMD or PowerShell. Enter your PostgreSQL password when prompted.

   ```cmd
   python -m pip install -r requirements.txt
   createdb -h localhost -p 5432 -U postgres inventory_db
   ```

3. Load the schema and migrations once, in order. Enter your PostgreSQL password when prompted. Continue to step 4 after `psql` finishes successfully.

   **CMD**

   ```cmd
   psql -h localhost -p 5432 -U postgres -d inventory_db -v ON_ERROR_STOP=1 ^
     -f sql/schema.sql ^
     -f sql/categories.sql ^
     -f migrations/001_stock_movements.sql ^
     -f migrations/002_suppliers.sql ^
     -f migrations/003_purchase_orders.sql ^
     -f migrations/004_sales_returns.sql ^
     -f migrations/005_fifo_costs.sql ^
     -f migrations/006_product_barcodes.sql ^
     -f migrations/007_pos_receipts.sql ^
     -f migrations/008_cash_register.sql ^
     -f migrations/009_pos_discounts.sql ^
     -f migrations/010_stock_batches.sql ^
     -f migrations/011_batch_tracking_links.sql ^
     -f migrations/012_taxes_and_discount_presets.sql ^
     -f migrations/013_document_numbers.sql ^
     -f migrations/014_staff_and_audit.sql ^
     -f migrations/015_payment_integration.sql ^
     -f migrations/016_physical_stock_counts.sql ^
     -f migrations/017_locations_and_transfers.sql ^
     -f migrations/018_payment_connections.sql ^
     -f migrations/019_staff_location_permissions.sql
   ```

   **PowerShell**

   ```powershell
   $migrations = Get-ChildItem migrations -Filter '*.sql' -File | Sort-Object Name
   $sqlFiles = @('sql/schema.sql', 'sql/categories.sql') + @($migrations.FullName)
   $fileArgs = foreach ($file in $sqlFiles) { '-f'; $file }
   psql -h localhost -p 5432 -U postgres -d inventory_db -v ON_ERROR_STOP=1 @fileArgs
   ```

4. Start FastAPI from the project folder in CMD or PowerShell. For later runs, start here once PostgreSQL is running.

   ```cmd
   python -m uvicorn admin_app:app --host 127.0.0.1 --port 8000
   ```

5. Keep FastAPI running and open the dashboard in Chrome from a second CMD window.

   ```cmd
   start "" chrome "http://127.0.0.1:8000/admin"
   ```

**Create the first owner once, then sign in**

Choose the command for your setup. The script prompts for the password without echoing it and requires at least 12 characters.

```cmd
docker compose exec app python staff.py owner
```

```cmd
python staff.py owner
```

Sign in as Owner with the username `owner`. In **Staff accounts**, create staff logins and assign stock locations to Cashiers and Managers.

Run the inventory CLI with `python main.py` for manual setup or `docker compose exec app python main.py` inside Compose.

For test payment configuration and the checkout, notification, and refund endpoints, see [Payment API](PAYMENTS.md).
