# Testing Stripe payments locally (manual check)

Automated tests never call Stripe (a fake gateway plus signed test webhooks). This is the manual end-to-end check with
Stripe's own **test mode**. The Stripe CLI is a developer tool, not a project dependency.

## One-time setup
1. Create a Stripe account and stay in **Test mode** (toggle in the dashboard).
2. Install the Stripe CLI (<https://docs.stripe.com/stripe-cli>; on Windows `scoop install stripe` or the zip from the
   releases page) and run `stripe login`.
3. In your local `.env` (never commit it): `MODULES=items,commerce` (or with `content,community`),
   `STORE_CURRENCIES=usd,eur`, `SHIPPING_FLAT_RATES=usd:500,eur:450`, and `STRIPE_SECRET_KEY=sk_test_...`
   (Dashboard > Developers > API keys).

## Run it
1. Start the backend (`cd backend; uv run fastapi dev app/main.py`, port 8000).
2. Forward Stripe's webhooks to it, in a second terminal:
   ```powershell
   stripe listen --forward-to localhost:8000/api/v1/commerce/stripe/webhook
   ```
   It prints `Ready! Your webhook signing secret is whsec_...`. Put that value in `.env` as `STRIPE_WEBHOOK_SECRET` and
   restart the backend (the secret changes every time you run `stripe listen --forward-to` on a new machine or login).
3. Create a product in the admin (physical, with stock, priced in usd), publish it, then start a checkout:
   ```powershell
   $body = '{"currency":"usd","lines":[{"variant_id":"<variant uuid>","quantity":1}]}'
   Invoke-RestMethod -Method Post -Uri http://localhost:8000/api/v1/commerce/checkout -ContentType application/json -Body $body
   ```
   The answer has `checkout_url` and `order_number`. Open the URL in a browser.
4. Pay with the test card **4242 4242 4242 4242**, any future expiry, any CVC, any postcode. Other useful cards:
   `4000 0000 0000 9995` (declined, insufficient funds), `4000 0025 0000 3155` (asks for 3-D Secure).
5. Check the result:
   - `stripe listen` shows `checkout.session.completed` answered `200`.
   - `GET /api/v1/commerce/checkout/<session_id>/status` (the id is in the success URL) says `paid`, as does the order in
     the admin API `GET /api/v1/commerce/admin/orders`.
   - The variant's stock went down by the quantity, and the hold is gone.
6. **Refund:** Dashboard > Payments > the payment > Refund (full or partial). The order becomes `refunded` or
   `partially_refunded` and `refunded_amount` is filled.
7. **Expiry:** start a checkout and close the page. `stripe trigger checkout.session.expired` sends a sample event (it
   refers to an unknown order, which is acknowledged and ignored). The real session expires by itself after
   `CHECKOUT_HOLD_MINUTES` (30 minutes by default); the stock hold stops counting at the same moment.

## Replaying and triggering events
- `stripe events resend evt_...` re-sends an event: the second delivery answers `200` and changes nothing (idempotency).
- `stripe trigger checkout.session.completed` sends a sample with unknown ids: it is acknowledged (`200`) and ignored.

## Troubleshooting
- Webhook answers **400 Invalid signature:** `STRIPE_WEBHOOK_SECRET` does not match the secret `stripe listen` printed
  (or a proxy changed the request body).
- Webhook answers **503:** `STRIPE_WEBHOOK_SECRET` is empty. Checkout answers 503: `STRIPE_SECRET_KEY` is empty.
- The paid order shows no email for a guest: the buyer's email comes from Stripe's `customer_details` on the completed
  session; check the event in the Stripe dashboard (Developers > Events).
