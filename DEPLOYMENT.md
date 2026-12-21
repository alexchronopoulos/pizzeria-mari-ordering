# DigitalOcean production deployment

## Customer order changes

Leave `ORDER_CHANGES_ENABLED=false` until verified. The catalog improvements do not need this flag.

1. Deploy the companion Service Dashboard reader first. Both servers must use the **same Square developer application**, seller, location and environment. Private fulfillment metadata is not shared across app IDs. Check Orders and Payments read/write access. Use separate sandbox and production credentials.
2. In isolated Sandbox deployments enable `ORDER_CHANGES_ENABLED=true`. Use the documented single-worker, single-instance setup. Place a tipped, taxed, discounted hosted card order with multiple pizzas, modifiers and a note. Return to the site. Verify the button and My orders, then verify a second browser cannot open the URL.
3. Move to a valid slot on another day. Verify the old and new dashboard days and availability, full slots, restricted days and 45-minute cutoff. A live capacity recheck serializes moves in this worker, but is not a reservation against simultaneous external or in-flight purchases.
4. Remove one item. Check the exact refund in Square, the remaining ticket and capacity in both services after refresh, and visibility of `pm_removed_v1` in SearchOrders. The original Square sale, receipt and any separate printers still list the original items. Prepare from the updated Service Dashboard. Reconcile tracked inventory manually as needed.
5. After the partial refund completes, cancel the rest. Verify a single remaining-balance refund including tip, canceled fulfillment, no walk-in ticket and restored slot. Repeat with a full cancellation. Do not enable production if any step differs.
6. Monitor `order_change_needs_review` and `order_refund_submitted`. Check pending refunds in Square until settled; later failures require manual follow-up. On interrupted writes, inspect the payment, refund IDs, original lines and fulfillment metadata (`pm_intent_v1` holds the proposed cumulative removal list or cancel). Verify before preparing, reimbursing or changing the ticket. Never blindly retry. Resolve directly with the customer and reconcile the kitchen ticket and capacity; leave ambiguous orders locked to online edits.

Switch back to `false` to halt new changes. Keep both readers installed for existing adjusted pickups. No database migration or additional email service is required.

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

It should report version `0.19.0` and `ordering_enabled: false`. The home page should show the Square fallback link.

Then run the Sandbox test matrix and these controlled Production transactions at the unadvertised URL:

1. Hosted card payment with a tip.
2. Order fully covered by a Square gift card.
3. Split gift-card/card order.

Verify every order, pickup time, item, modifier, tax, discount, payment, and receipt in Square and the Pizzeria Mari Production Dashboard. Rehearse one DigitalOcean rollback.

## 5. Open or pause ordering

Set `ORDERING_ENABLED=true` and redeploy to open ordering. Set it back to `false` to pause new checkouts and show the existing Square Online fallback.

Monitor `/health` every minute during service and alert on deployment failures, restarts, or HTTP errors. Soft-launch to trusted regulars before replacing the public Square Online link.
