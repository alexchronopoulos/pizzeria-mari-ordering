# DigitalOcean production deployment

## 1. Create the app

Connect the Git repository and deploy the `master` branch as one App Platform web service. Use:

```bash
gunicorn --config gunicorn.conf.py run:app
```

Configure the HTTP health check as `/health`. One instance is appropriate for the expected traffic.

## 2. Add environment variables

Copy the production values from `.env.example` into App Platform's encrypted environment variables. At minimum:

```dotenv
DEMO_MODE=false
FLASK_DEBUG=false
SECRET_KEY=one-stable-random-value-at-least-32-characters
ORDERING_ENABLED=false
FALLBACK_ORDERING_URL=https://your-existing-square-online-site.example
SQUARE_ENVIRONMENT=production
SQUARE_CATALOG_ENABLED=true
SQUARE_LOCATION_ID=your-production-location-id
SQUARE_ACCESS_TOKEN=your-production-access-token
SQUARE_APPLICATION_ID=your-production-application-id
PUBLIC_BASE_URL=https://order.pizzeriamari.com
PIZZA_CART_LIMIT=3
PIZZA_SLOT_CAPACITY=3
CART_TOTAL_LIMIT=8
PICKUP_SCHEDULE=
SPECIAL_SERVICE_DATES=
SPECIAL_SERVICE_CATEGORIES=
```

Keep `SECRET_KEY` unchanged across deployments. Leave `ORDERING_ENABLED=false` through private Production testing.

### SMS registration (no message delivery)

Leave `SMS_CONSENT_ENABLED=false` or unset in production. Review the privacy
policy and terms against actual business practices before publishing. The
following public pages work without a cart, even with ordering paused:

- https://order.pizzeriamari.com/sms-opt-in — preview of the checkout web form, not a signup endpoint
- https://order.pizzeriamari.com/privacy — Privacy Policy
- https://order.pizzeriamari.com/sms-terms — SMS Terms of Service

For registration, describe the preview as pre-launch. On a private Square
sandbox deployment, set `SMS_CONSENT_ENABLED=true` to test the actual checkout.
Each checkbox is independent, optional and initially clear. Selecting either
adds both choices, source, timestamp and notice version to private order
metadata, using the existing pickup contact. The flag does not send texts.
Keep notice versions in Git and increment `SMS_CONSENT_VERSION` for wording changes.

Before a future SMS launch, verify the metadata and original recipient survive
payment on both hosted and gift-card orders using the same Square application.
Never infer permission from a phone number, a previous order, or a draft.
Missing or unverifiable consent must suppress SMS. Implement and test payment
verification, number binding, opt-out handling, HELP, duplicate suppression
and reply forwarding before enabling the program for customers.

`PICKUP_SCHEDULE` is optional. For App Platform, enter raw JSON without shell or
`.env` quote characters. The complete format and examples are in `README.md`.
Changing it creates a new deployment; verify the displayed pickup days, times,
and capacities before setting `ORDERING_ENABLED=true`.

`SPECIAL_SERVICE_DATES` and `SPECIAL_SERVICE_CATEGORIES` are also optional, but
must be configured together. The complete setup and September 21 Pizza Friends
example are in `README.md`.

## 3. Keep DNS in Route 53

In DigitalOcean, open **Networking → Domains → Add domain**, enter `order.pizzeriamari.com`, and choose **You manage your domain**. DigitalOcean displays the target.

Create this Route 53 record:

| Route 53 field | Value |
| --- | --- |
| Record name | `order.pizzeriamari.com` |
| Record type | `CNAME` |
| Value | The `*.ondigitalocean.app` target DigitalOcean displays |
| TTL | `300` during rollout |

Wait for DigitalOcean to show the domain and managed TLS certificate as active. `PUBLIC_BASE_URL` must be that exact HTTPS origin with no path or trailing slash.

## 4. Verify the private deployment

Check health:

```bash
curl --fail --show-error https://order.pizzeriamari.com/health
```

It should report version `0.19.7` and `ordering_enabled: false`. The home page should show the Square fallback link.

Then run the Sandbox test matrix and these controlled Production transactions at the unadvertised URL:

1. Hosted card payment with a tip.
2. Order fully covered by a Square gift card.
3. Split gift-card/card order.

Verify every order, pickup time, item, modifier, tax, discount, payment, and receipt in Square and the Pizzeria Mari Production Dashboard. Rehearse one DigitalOcean rollback.

## 5. Open or pause ordering

Set `ORDERING_ENABLED=true` and redeploy to open ordering. Set it back to `false` to pause new checkouts and show the existing Square Online fallback.

Monitor `/health` every minute during service and alert on deployment failures, restarts, or HTTP errors. Soft-launch to trusted regulars before replacing the public Square Online link.

## 6. Optional pickup confirmations

Leave your current checkout, Square receipts, ordering status, Fastmail MX
records and stable SECRET_KEY alone. No settings are required to deploy with
this feature off. Start on a separate Sandbox deployment if possible.

1. In [Resend](https://resend.com/domains), verify a sending subdomain such as
   `notify.pizzeriamari.com`. Publish only the DNS records Resend provides for
   this subdomain. Disable open and click tracking. Create a sending-only API
   key restricted to that domain. Replies go to hello@pizzeriamari.com.
2. In the [Square Developer Console](https://developer.squareup.com/apps),
   select the app and environment that serve checkout. Create a webhook
   subscription for **payment.created** and **payment.updated**, using the
   app's Square API version. The notification URL must exactly match
   `PUBLIC_BASE_URL` plus `/webhooks/square/payment` (no trailing slash):
   `https://order.pizzeriamari.com/webhooks/square/payment` in production.
   Use the subscription's signature key, not the Square access token.
3. Set these runtime variables on the ordering web service. Replace the
   pilot address with an inbox you control. Encrypt both keys; do not paste
   them into GitHub or logs. Redeploy.

```dotenv
CONFIRMATION_EMAILS_ENABLED=true
PICKUP_TIME_CHANGES_ENABLED=true
CONFIRMATION_ONLY_TO=your-own-address@example.com
RESEND_FROM=orders@notify.pizzeriamari.com
RESEND_API_KEY=replace-with-sending-key
SQUARE_WEBHOOK_SIGNATURE_KEY=replace-with-signature-key
```

4. Only orders with a matching Square pickup recipient qualify during this
   pilot. No mail is redirected. Even Sandbox sends real email if configured!
   Use your address for a paid hosted checkout with two available times more
   than 45 minutes away on different dates. Square test notifications alone cannot generate a
   real confirmation. Check the normal checkout and Square receipt, one
   custom email, then open the button on another device. Review without
   submitting; verify nothing moved. Confirm once, check the new fulfillment
   in Square, Service Dashboard and both storefront slot counts, and verify
   the link can't move it again. Check the cream logo in both messages and
   the new date and time in the “Pickup updated” email (no new edit link).
   The original receipt, line-item note and email retain the original time.
5. Clear `CONFIRMATION_ONLY_TO` and redeploy only when ready for all customers.
   To stop new emails set `CONFIRMATION_EMAILS_ENABLED=false`. To disable
   changes (including existing links), set `PICKUP_TIME_CHANGES_ENABLED=false`.
   Neither switch changes ordering. Turning off email alone preserves issued links.

### Scope and failure handling

- Only verified, fully paid PMOC/PMGC scheduled pickups at the configured
  location qualify. Gift-card, split, prepared and closed orders get no edit
  button. A link is a private bearer credential. Only an open, single-payment
  hosted order with a proposed or reserved pickup can move. Both times must
  be over 45 minutes away. Each destination must be open within the current
  ordering window, fit the whole order, and meet the Days_Available, To_Date
  and special-service rules for every item. The capacity lookup covers both
  booking windows so a moved order doesn't age out before pickup.
  A review expires after 10 minutes. The final
  versioned update changes only the fulfillment timestamp. If Square's answer
  is uncertain, verify in Square before changing anything else.
- Keep one instance and one threaded worker. Moves are serialized in process,
  with fresh Square order search and capacity checks. Square cannot atomically
  reserve capacity across orders; a concurrent payment or delayed Square sync
  can still race a move. Check slot counts during the pilot.
- A successful self-service change starts a separate background email using
  the same Resend settings, pilot filter and email switch. No additional
  webhook is needed. A failed send never reverses the new pickup. If workers
  are full the update email is skipped and logged as `pickup_email_not_queued`.
- Delivery is best effort, not a durable queue. Square can retry busy (503)
  webhooks. Accepted events run in up to two background threads with three
  attempts for transient errors. A restart after acknowledgment or prolonged
  failure can lose an email. Events for payments older than 12 hours are
  ignored. Duplicate events use the same [Resend idempotency key](https://resend.com/docs/dashboard/emails/idempotency-keys)
  per order. Watch for `confirmation_configuration_incomplete`,
  `confirmation_failed`, `confirmation_accepted`, `pickup_time_changed` and
  `pickup_time_not_confirmed`. Check Square webhook history for rejected
  requests and Resend for actual delivery/bounces. Never retry a payment
  because an email is missing.
