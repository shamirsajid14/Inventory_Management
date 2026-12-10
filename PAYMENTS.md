# Payment API

The bundled provider simulates card and wallet payments in PKR. Cash continues to work through the existing checkout endpoint. The payment API also accepts cash-only and split allocations. The browser labels simulated payments as test payments.

| Method | Test support | Verified live integration |
|---|---|---|
| Cash | Recorded at the counter | No external provider required |
| Card | Approval, decline, timeout, late confirmation and refund | None |
| Wallet | Approval, decline, timeout, late confirmation and refund | None |

## Configuration

Set `PAYMENT_MODE=test` for development. The test adapter has no merchant account or terminal credentials. Setting `PAYMENT_MODE=live` disables test card and wallet payments. No live provider is registered.

`PAYMENT_HOLD_SECONDS` defaults to 120. Holds release when they expire. An approval after expiry or after the register can no longer settle the checkout is reversed through the provider. A reversal awaiting confirmation is visible as `refund_pending`. For a split checkout that does not complete, the cashier handles any physical cash at the counter. Only cash applied to completed receipts and cash from completed returns enters register reconciliation.

Set `PAYMENT_TEST_WEBHOOK_SECRET` to a test-only secret to enable legacy test webhooks. Keep provider credentials and notification secrets in deployment environment variables or a secret store. Card numbers, CVVs and PINs belong in a provider-controlled terminal or hosted payment page.

Managers and owners can save and test Sandbox connections in **Payment Settings**. For saved credentials, put a Fernet key in `PAYMENT_SETTINGS_KEY` in your deployment environment or secret store. To generate one locally, run `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` and store the output securely. Keep the key available while archived revisions may still receive callbacks or refunds. Saved values are encrypted, and leaving an input blank preserves its value. Replacing credentials creates a disabled revision that requires a fresh test before enabling. Existing payments retain their original revision.

Checkout uses the enabled saved connection for each configured method. Methods with no saved setup retain the development simulator when `PAYMENT_MODE=test`. For a saved connection, use the webhook path shown in Payment Settings or append the payment's `connection_revision_id` to `/api/payments/webhooks/test/`. The environment webhook secret applies to legacy attempts without a saved connection. A connection test checks the simulator without creating a purchase.

## Endpoints

Use a signed-in cashier, manager or owner for checkout endpoints. Refund endpoints require a manager or owner. FastAPI also describes the request schemas at `/docs`.

| Method and path | Purpose |
|---|---|
| `POST /admin/checkout/quote` | Quote the cart, discounts and tax at its location. |
| `POST /admin/checkout` | Complete the existing cash sale. |
| `POST /api/payments/checkouts` | Reserve stock, save attempts, and start settlement. Reuse the same request ID with the same inputs on retry. |
| `GET /api/payments/checkouts/{id}` | Read the attempt statuses and saved receipt URL. |
| `POST /api/payments/checkouts/{id}/check` | Recheck unresolved attempts and finish settlement or reversal. |
| `POST /api/payments/webhooks/test` | Receive a signed test-provider event. |
| `POST /api/payments/webhooks/test/{revision_id}` | Receive a signed event using the saved credential revision. |
| `POST /api/payments/refunds` | Request a full or partial return for a sale on a payment API receipt. |
| `GET /api/payments/refunds/{id}` | Read the return number, status, tax and payment breakdown. |
| `POST /api/payments/refunds/{id}/check` | Retry pending refunds with their original provider references. |

The API takes monetary values as decimal strings. Pass an existing product, its batch when required, the current register shift, and the selected location. Use an allocation per method. These allocations must equal the server quote. Optional `cash_tendered` can exceed the **cash** allocation to account for change. A payment checkout starts as pending and issues its receipt only after every allocation is confirmed.

```json
{
  "request_id": "795afa66-74a4-4e5d-9169-22e42dde3e4e",
  "shift_id": 1,
  "location_id": 1,
  "expected_total": "100.00",
  "items": [{"product_id": 1, "quantity": "1"}],
  "payments": [
    {"method": "cash", "amount": "40.00"},
    {"method": "card", "amount": "60.00", "provider": "test", "scenario": "approve"}
  ],
  "cash_tendered": "50.00"
}
```

Test scenarios are `approve`, `decline`, `timeout` (unresolved until notification), and `late` (the test adapter confirms on a check after 10 seconds). Use either a signed notification or the check endpoint to settle the existing attempt.

The test webhook expects a hexadecimal HMAC-SHA256 of the **exact raw JSON body** in `X-Test-Signature`. Use the checkout UUID, the attempt UUID, the stored amount and currency, and the provider reference returned by that attempt. An example event has the following shape.

```json
{
  "event_id": "51444d42-7e28-4691-975e-907efd3384a6",
  "checkout_id": "795afa66-74a4-4e5d-9169-22e42dde3e4e",
  "attempt_id": "65cc7a78-dc4e-4649-a48b-0f24f7552025",
  "amount": "60.00",
  "currency": "PKR",
  "status": "confirmed",
  "provider_reference": "test-65cc7a78-dc4e-4649-a48b-0f24f7552025"
}
```

A refund request takes `request_id`, `sale_id`, `quantity`, `condition` (`resellable` or `damaged`) and `reason`. An optional `amounts` object allocates the refund to specific methods, for example `{"card":"25.00"}`. When it is omitted, the system uses remaining cash, card and wallet balances in that order. The saved sale determines the refund and tax. The payment ledger enforces the original amounts per method, including refunds in progress.

## Adding a provider

1. Obtain the provider's official integration documentation, sandbox access, merchant credentials, and terminal ID if the provider uses one. Add the credentials under provider-specific environment variables or deployment secrets.
2. Implement the adapter protocol in `inventory_app/payments/providers.py`. Send the internal attempt or refund UUID as the provider idempotency key, check the provider's authoritative state after timeouts, and map its results to the checkout statuses. Keep the provider call outside a database transaction.
3. Add the provider's documented notification authenticator and parser. Normalize the authenticated notification into an event with its immutable ID, checkout and attempt references, amount, currency and status. Route it through the same matching and settlement logic.
4. Register the provider for its supported modes only after sandbox verification. Confirm the behavior of duplicate callbacks, delayed approvals after reservations expire, reconciliation, and refunds before enabling live traffic.
