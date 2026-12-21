# DigitalOcean production deployment

## Optional same-day time change pilot

`PICKUP_TIME_CHANGES_ENABLED` defaults to `false`. No dashboard update or extra mail service is required. Use one instance with one threaded worker and a stable secret. Treat the entire link as private: anyone with the receipt or access to the Square payment note can use it. Don't log request bodies, forward links or publish screenshots of them.

1. Enable `PICKUP_TIME_CHANGES_ENABLED=true` in a test deployment with Square Orders read/write, Payments read, and a public HTTPS origin. Check a new hosted payment scheduled well over 45 minutes ahead. This is not part of the separate gift-card flow.
2. Use your own order for a controlled email pilot. The Square **payment note** must preserve the full URL, including the # and everything after it. The existing first-item pickup note is separate. Verify actual email delivery, formatting, tapping and copy/paste on another device; automated tests simulate Square, not its email renderer. If the link is stripped or unreadable, disable the switch.
3. Review a different available time on the same date. Check that nothing changes until confirmation. After confirmation, check Square's scheduled pickup, both slots on the site and the dashboard after sync. Check that reopening the link cannot move the changed pickup. No replacement email is sent; original receipt text and printed notes are unchanged.
4. Setting the switch to false disables both issuance and use. The ordering pause also blocks changes. For `pickup_time_not_confirmed`, inspect the live Square pickup before retrying: a timed-out write may have succeeded. A live availability check cannot reserve capacity against simultaneous external writes or customers still paying at Square.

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

It should report version `0.19.2` and `ordering_enabled: false`. The home page should show the Square fallback link.

Then run the Sandbox test matrix and these controlled Production transactions at the unadvertised URL:

1. Hosted card payment with a tip.
2. Order fully covered by a Square gift card.
3. Split gift-card/card order.

Verify every order, pickup time, item, modifier, tax, discount, payment, and receipt in Square and the Pizzeria Mari Production Dashboard. Rehearse one DigitalOcean rollback.

## 5. Open or pause ordering

Set `ORDERING_ENABLED=true` and redeploy to open ordering. Set it back to `false` to pause new checkouts and show the existing Square Online fallback.

Monitor `/health` every minute during service and alert on deployment failures, restarts, or HTTP errors. Soft-launch to trusted regulars before replacing the public Square Online link.
