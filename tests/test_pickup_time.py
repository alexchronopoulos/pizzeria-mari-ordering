"""Follow the actual custom email link in a different browser."""

import base64
import hmac
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from test_square import SquareFixture, csrf

from app import create_app
from app.startup_performance import prepare_app_for_serving

NY = ZoneInfo("America/New_York")
AT = datetime(2026, 8, 6, 16, tzinfo=NY)
TARGET = "2026-08-06T17:00:00-04:00"
FRIDAY = "2026-08-07T17:00:00-04:00"


class PickupSquare(SquareFixture):
    def __init__(self):
        super().__init__()
        self.writes = []
        self.other_payments = []
        self.target = TARGET
        self.failure = None
        self.emails = []
        self.sent = threading.Event()
        self.payment = {
            "id": "PAYMENT",
            "created_at": (AT - timedelta(hours=2)).isoformat(),
            "total_money": {"amount": 3348, "currency": "USD"},
            "order_id": "SQUARE_ORDER_12345678",
            "status": "COMPLETED",
            "location_id": "LOCATION",
        }

    def __call__(self, request):
        path = request.url.path
        if path == "/v2/payments/PAYMENT":
            return httpx.Response(200, json={"payment": self.payment})
        if path == "/v2/payments":
            return httpx.Response(
                200, json={"payments": [self.payment, *self.other_payments]}
            )
        if path == "/v2/orders/SQUARE_ORDER_12345678":
            order = self.created_order
            if request.method == "GET":
                if self.failure == "read":
                    raise httpx.ReadTimeout("offline")
                return httpx.Response(200, json={"order": order})
            assert request.method == "PUT"
            body = json.loads(request.content)
            self.writes.append(body)
            assert set(body) == {"order", "idempotency_key"}
            assert body["order"] == {
                "version": order["version"],
                "fulfillments": [
                    {"uid": "pickup", "pickup_details": {"pickup_at": self.target}}
                ],
            }
            if self.failure == "conflict":
                return httpx.Response(409, json={})
            if self.failure != "ignored":
                order["version"] += 1
                order["fulfillments"][0]["pickup_details"]["pickup_at"] = (
                    datetime.fromisoformat(self.target).astimezone(UTC).isoformat()
                )
            if self.failure == "lost":
                raise httpx.ReadTimeout("lost response")
            return httpx.Response(200, json={"order": order})
        return super().__call__(request)


def setup(enabled=True, *, choices=None, **overrides):
    square = PickupSquare()

    def resend(request):
        square.emails.append(request)
        square.sent.set()
        return httpx.Response(200, json={"id": "message"})

    app = create_app(
        {
            "TESTING": True,
            "DEMO_MODE": False,
            "PICKUP_TIME_CHANGES_ENABLED": enabled,
            "SQUARE_LOCATION_ID": "LOCATION",
            "SECRET_KEY": "local-test-only",
            "PUBLIC_BASE_URL": "https://orders.example.test",
            "SQUARE_ACCESS_TOKEN": "test",
            "SQUARE_HTTP_TRANSPORT": httpx.MockTransport(square),
            "TEST_NOW": AT - timedelta(hours=2),
            "CONFIRMATION_EMAILS_ENABLED": True,
            "RESEND_API_KEY": "mail-test",
            "RESEND_FROM": "orders@example.com",
            "SQUARE_WEBHOOK_SIGNATURE_KEY": "hook-test",
            "RESEND_HTTP_TRANSPORT": httpx.MockTransport(resend),
            **overrides,
        }
    )
    client = app.test_client()
    token = csrf(client)
    assert (
        client.post(
            "/api/cart",
            json={"item_id": "VAR_PLAIN", "quantity": 2},
            headers={"X-CSRF-Token": token},
        ).status_code
        == 201
    )
    response = client.post(
        "/checkout",
        data={
            "csrf_token": token,
            "verification_total_cents": "2808",
            "first_name": "Alex",
            "last_name": "Customer",
            "email": "alex@example.com",
            "phone": "5185550100",
            "notes": "Allergy",
            **(choices or {}),
        },
    )
    assert response.status_code == 303
    body = json.loads(
        next(
            req.content
            for req in square.requests
            if req.url.path == "/v2/online-checkout/payment-links"
        )
    )
    order = square.created_order
    order.update(state="OPEN", tenders=[{"payment_id": "PAYMENT"}])
    app.extensions["square_commerce"].invalidate_capacity()
    order["fulfillments"][0].update(uid="pickup", state="RESERVED")
    assert order["fulfillments"][0]["pickup_details"]["note"] == "Allergy"
    assert "payment_note" not in body and not square.emails
    square.browser = client
    for item in order["line_items"]:
        item["name"] = "Plain & <Basil>"
    return app, square, body


def webhook(app, square, event_type="payment.updated", key="hook-test", **changes):
    path = "/webhooks/square/payment"
    data = json.dumps(
        {
            "type": event_type,
            "data": {"object": {"payment": {**square.payment, **changes}}},
        }
    ).encode()
    url = app.config["PUBLIC_BASE_URL"] + path
    signature = base64.b64encode(
        hmac.digest(key.encode(), url.encode() + data, "sha256")
    )
    return app.test_client().post(
        path,
        data=data,
        content_type="application/json",
        headers={"x-square-hmacsha256-signature": signature.decode()},
    )


def delivered(app, square):
    square.sent.clear()
    assert webhook(app, square).status_code == 204
    assert square.sent.wait(3)
    return json.loads(square.emails[-1].content)


def open_link(app, square):
    email = delivered(app, square)
    assert email["to"] == ["alex@example.com"]
    assert email["reply_to"] == "hello@pizzeriamari.com"
    assert "Plain &amp; &lt;Basil&gt;" in email["html"]
    raw = square.created_order["fulfillments"][0]["pickup_details"]["pickup_at"]
    expected = (
        datetime.fromisoformat(raw).astimezone(NY).strftime("%A, %B %-d at %-I:%M %p")
    )
    assert expected in email["text"] and "$33.48" in email["text"]
    link = re.search(
        r'href="(https://orders.example.test/pickup#[^"]+)"', email["html"]
    )[1]
    assert link in email["text"] and "alex@" not in link
    client = app.test_client()
    page = client.get("/pickup")
    assert page.headers["Referrer-Policy"] == "no-referrer"
    assert "no-store" in page.headers["Cache-Control"]
    assert "location.hash" in page.text and "history.replaceState" in page.text
    with client.session_transaction() as session:
        return client, {
            "csrf_token": session["csrf_token"],
            "token": link.split("#")[1],
        }


@pytest.fixture
def shop():
    app, square, _ = setup()
    client, fields = open_link(app, square)
    return client, square, fields


def review(shop, target=TARGET):
    client, square, fields = shop
    square.target = target
    page = client.post("/pickup", data={**fields, "day": target[:10], "target": target})
    assert page.status_code == 200 and "Confirm new pickup" in page.text
    assert (
        datetime.fromisoformat(target).strftime("%A, %B %-d at %-I:%M %p") in page.text
    )
    assert not square.writes
    return {
        **fields,
        "review": re.search(r'name="review" value="([^"]+)"', page.text)[1],
    }


def counts(client):
    app = client.application
    return app.extensions["square_commerce"].pizza_counts_by_slot(
        variation_ids={"VAR_PLAIN"}, now=app.config["TEST_NOW"]
    )


def test_production_move_from_noon_leaves_second_order_alone():
    app, square, _ = setup()
    now = datetime(2026, 12, 23, 10, 40, tzinfo=NY)
    app.config.update(
        TEST_NOW=now,
        PICKUP_SCHEDULE={"2026-12-23": (("12:00", "13:00", 1),)},
    )
    noon = now.replace(hour=12, minute=0).isoformat()
    target = now.replace(hour=12, minute=45).isoformat()
    one = now.replace(hour=13, minute=0).isoformat()
    square.payment["created_at"] = now.isoformat()
    first = square.created_order
    first["created_at"] = now.isoformat()
    first["line_items"] = first["line_items"][:1]
    details = first["fulfillments"][0]["pickup_details"]
    details["pickup_at"] = noon
    square.other_payments.append(
        {**square.payment, "id": "SECOND_PAYMENT", "order_id": "SECOND_ORDER"}
    )
    square.orders.append(
        {
            "id": "SECOND_ORDER",
            "reference_id": "PMOC-" + "b" * 32,
            "tenders": [{"payment_id": "SECOND_PAYMENT"}],
            "state": "OPEN",
            "location_id": first["location_id"],
            "line_items": first["line_items"],
            "fulfillments": [
                {"type": "PICKUP", "pickup_details": {**details, "pickup_at": one}}
            ],
        }
    )
    prepare_app_for_serving(app, version=app.config["APP_VERSION"])
    client, fields = open_link(app, square)
    assert counts(client) == {noon: 1, one: 1}
    options = client.post("/pickup", data=fields)
    assert target in options.text and one not in options.text
    data = review((client, square, fields), target)
    before = len(square.requests)
    result = client.post("/pickup", data=data)
    assert result.status_code == 200 and "Pickup updated" in result.text
    assert "Wednesday, December 23 at 12:45 PM" in result.text
    assert any(r.url.path == "/v2/catalog/list" for r in square.requests[before:])
    assert len(square.writes) == 1
    assert counts(client) == {target: 1, one: 1}
    drain(app)
    assert len(square.emails) == 2


def test_time_only_and_capacity_refresh(shop):
    client, square, fields = shop
    assert counts(client) == {AT.isoformat(): 2}
    page = client.post("/pickup", data=fields)
    assert (
        TARGET in page.text and FRIDAY in page.text and AT.isoformat() not in page.text
    )
    assert "Alex Customer" not in page.text and "alex@" not in page.text
    assert not square.writes
    data = review(shop)
    result = client.post("/pickup", data=data)
    assert result.status_code == 200 and "Pickup updated" in result.text
    assert "5:00 PM" in result.text and "4:00 PM" in result.text
    assert counts(client) == {TARGET: 2}
    for form in (data, fields):
        assert client.post("/pickup", data=form).status_code == 409
    assert len(square.writes) == 1
    assert (
        square.created_order["fulfillments"][0]["pickup_details"]["note"] == "Allergy"
    )


def test_late_checkout_return_shows_updated_pickup(shop):
    client, square, _ = shop
    assert client.post("/pickup", data=review(shop)).status_code == 200
    with square.browser.session_transaction() as session:
        attempt = session["pending_square_checkout"]["attempt_id"]
    page = square.browser.get("/checkout/complete?attempt=" + attempt)
    assert page.status_code == 200 and "5:00 PM" in page.text
    assert "Order confirmed" in page.text


def test_no_link_for_close_pickups():
    app, square, _ = setup()
    app.config["TEST_NOW"] = AT - timedelta(minutes=45)
    assert "/pickup#" not in delivered(app, square)["html"]


def test_review_cannot_cross_browsers(shop):
    client, square, _ = shop
    data = review(shop)
    stranger = client.application.test_client()
    stranger.get("/pickup")
    with stranger.session_transaction() as s:
        data["csrf_token"] = s["csrf_token"]
    assert stranger.post("/pickup", data=data).status_code == 409
    assert not square.writes


def test_disabled_and_preview():
    app, square, body = setup(False)
    assert "payment_note" not in body
    assert app.test_client().get("/pickup").status_code == 403
    assert not square.writes
    app, square, body = setup()
    before = len(square.requests)
    client, fields = open_link(app, square)
    assert client.get("/pickup").status_code == 200
    assert len(square.requests) == before and not square.writes
    assert client.post("/pickup", data={"token": fields["token"]}).status_code == 400
    fields["token"] = "X" + fields["token"][2:]
    assert client.post("/pickup", data=fields).status_code == 400
    assert len(square.requests) == before


@pytest.mark.parametrize(
    "problem",
    [
        "failed",
        "pending",
        "canceled",
        "refund",
        "payment_order",
        "payment_location",
        "staff",
        "prepared",
        "closed",
        "other_reference",
        "recipient",
        "split",
        "cutoff",
        "full",
        "processing",
        "read",
        "disabled",
        "paused",
        "closed_day",
        "forged",
        "csrf",
    ],
)
def test_recheck_before_writing(shop, problem):
    client, square, _ = shop
    data = review(shop)
    app = client.application
    order = square.created_order
    if problem in ("failed", "pending", "canceled"):
        square.payment["status"] = problem.upper()
    if problem == "refund":
        square.payment["refunded_money"] = {"amount": 50}
    if problem == "payment_order":
        square.payment["order_id"] = "other"
    if problem == "payment_location":
        square.payment["location_id"] = "other"
    if problem == "staff":
        order["version"] += 1
    if problem == "prepared":
        order["fulfillments"][0]["state"] = "PREPARED"
    if problem == "closed":
        order["state"] = "COMPLETED"
    if problem == "other_reference":
        order["reference_id"] = "PMGC-abc"
    if problem == "recipient":
        order["fulfillments"][0]["pickup_details"]["recipient"]["email_address"] = (
            "changed@example.com"
        )
    if problem == "split":
        order["tenders"].append({"id": "another"})
    if problem == "cutoff":
        app.config["TEST_NOW"] = AT - timedelta(minutes=45)
    if problem in ("full", "processing"):
        extra = {
            "id": "other",
            "state": "OPEN",
            "line_items": [{"catalog_object_id": "VAR_PLAIN", "quantity": "2"}],
            "fulfillments": [
                {"type": "PICKUP", "pickup_details": {"pickup_at": TARGET}}
            ],
        }
        if problem == "processing":
            extra.update(reference_id="PMOC-new", tenders=[{"id": "processing"}])
        square.orders.append(extra)
    if problem == "read":
        square.failure = "read"
    if problem == "disabled":
        app.config["PICKUP_TIME_CHANGES_ENABLED"] = False
    if problem == "paused":
        app.config["ORDERING_ENABLED"] = False
    if problem == "closed_day":
        app.config["PICKUP_SCHEDULE"] = {"2026-08-06": ()}
    if problem == "forged":
        data["review"] = "tampered"
    if problem == "csrf":
        data["csrf_token"] = "wrong"
    result = client.post("/pickup", data=data)
    assert result.status_code in {400, 403, 409}
    assert not square.writes
    for text in (
        "hello@pizzeriamari.com",
        "@pizzeria_mari",
        "reply to your confirmation",
    ):
        assert text in result.text


@pytest.mark.parametrize(
    "target",
    [
        "2026-08-14T17:00:00-04:00",
        "2026-08-10T17:00:00-04:00",
        AT.isoformat(),
        "2026-08-06T21:00:00-04:00",
        "bad",
    ],
)
def test_reject_closed_or_out_of_window_days_and_invalid_times(shop, target):
    client, square, fields = shop
    result = client.post("/pickup", data={**fields, "target": target})
    assert result.status_code == 409 and not square.writes


def test_new_time_cutoff_and_overrides(shop):
    client, square, fields = shop
    app = client.application
    app.config["PICKUP_SCHEDULE"] = {
        "2026-08-06": (("15:00", "15:30", 2), ("15:45", "15:45", 1))
    }
    app.config["TEST_NOW"] = AT - timedelta(minutes=105)
    page = client.post("/pickup", data=fields)
    early = "2026-08-06T15:00:00-04:00"
    assert (
        early not in page.text
        and "2026-08-06T15:15:00-04:00" in page.text
        and "2026-08-06T15:45:00-04:00" not in page.text
    )
    assert client.post("/pickup", data={**fields, "target": early}).status_code == 409
    assert not square.writes


@pytest.mark.parametrize("failure", ["ignored", "lost", "conflict"])
def test_unconfirmed_update(shop, failure):
    client, square, _ = shop
    data = review(shop)
    square.failure = failure
    result = client.post("/pickup", data=data)
    assert result.status_code == 502 and "Pickup updated" not in result.text
    assert len(square.emails) == 1
    assert "before trying again" in result.text
    assert len(square.writes) == 1
    if failure == "lost":
        assert client.post("/pickup", data=data).status_code == 409
        assert len(square.writes) == 1


def test_duplicate_submissions(shop):
    client, square, _ = shop
    data = review(shop)
    session = client.get_cookie("session").value

    def confirm(_):
        browser = client.application.test_client()
        browser.set_cookie("session", session)
        return browser.post("/pickup", data=data).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(confirm, range(2))) == [200, 409]
    assert len(square.writes) == 1
    drain(client.application)
    assert len(square.emails) == 2


def drain(app):
    slots = app.extensions["confirmation_workers"]
    assert slots.acquire(timeout=3)
    assert slots.acquire(timeout=3)
    slots.release()
    slots.release()


def test_change_day_and_send_replacement(shop):
    client, square, fields = shop
    app = client.application
    prepare_app_for_serving(app, version=app.config["APP_VERSION"])
    data = review(shop, FRIDAY)
    assert len(square.emails) == 1
    assert counts(client) == {AT.isoformat(): 2}
    page = client.post("/pickup", data=data)
    assert page.status_code == 200 and "Pickup updated" in page.text
    assert "Friday, August 7 at 5:00 PM" in page.text
    assert counts(client) == {FRIDAY: 2}
    assert client.post("/pickup", data=fields).status_code == 409
    drain(client.application)
    first, changed = square.emails
    assert changed.headers["idempotency-key"] != first.headers["idempotency-key"]
    assert changed.headers["idempotency-key"].startswith("mari-pickup/")
    for req in (first, changed):
        email = json.loads(req.content)
        assert email["to"] == ["alex@example.com"]
        assert "All pickup times are local" not in email["html"]
        assert 'src="cid:mari-logo"' in email["html"]
        (attachment,) = email["attachments"]
        assert attachment["content_id"] == "mari-logo"
        with client.application.open_resource(
            "static/images/pizzeria-mari-logo-cream.png"
        ) as logo:
            assert base64.b64decode(attachment["content"]) == logo.read()
    assert "Pickup updated" in email["subject"]
    for part in ("html", "text"):
        assert "Friday, August 7 at 5:00 PM" in email[part]
        assert "Thursday, August 6 at 4:00 PM" in email[part]
        assert "/pickup#" not in email[part]


@pytest.mark.parametrize("reason", ["closure", "restriction", "special", "capacity"])
def test_destination_revalidated_after_review(shop, reason):
    client, square, _ = shop
    app = client.application
    prepare_app_for_serving(app, version=app.config["APP_VERSION"])
    data = review(shop, FRIDAY)
    if reason == "closure":
        app.config["PICKUP_SCHEDULE"] = {"2026-08-07": ()}
    if reason == "restriction":
        square.day_availability["ITEM_PLAIN"] = ("Thursday",)
    if reason == "special":
        app.config.update(
            SPECIAL_SERVICE_DATES={datetime.fromisoformat(FRIDAY).date()},
            SPECIAL_SERVICE_CATEGORIES=("Pizza Friends",),
        )
    if reason == "capacity":
        square.orders.append(
            {
                "state": "OPEN",
                "id": "other",
                "line_items": [{"catalog_object_id": "VAR_PLAIN", "quantity": "2"}],
                "fulfillments": [
                    {"type": "PICKUP", "pickup_details": {"pickup_at": FRIDAY}}
                ],
            }
        )
    result = client.post("/pickup", data=data)
    assert (
        result.status_code == 409 and "That time is no longer available" in result.text
    )
    drain(app)
    assert not square.writes and len(square.emails) == 1


def test_date_options_check_every_line_and_same_hour_on_different_dates():
    app, square, _ = setup()
    square.created_order["line_items"].append(
        {"catalog_object_id": "VAR_DESSERT", "quantity": "1"}
    )
    square.day_availability["ITEM_DESSERT"] = ("Thursday", "Saturday")
    app.extensions["menu_provider"]._cached = None
    client, fields = open_link(app, square)
    page = client.post("/pickup", data=fields)
    assert 'value="2026-08-07"' not in page.text
    assert 'value="2026-08-08"' in page.text
    assert "2026-08-08T16:00:00-04:00" in page.text
    assert client.post("/pickup", data={**fields, "target": FRIDAY}).status_code == 409
    assert not square.writes


def test_to_date_is_inclusive_and_blocks_later_pickup(shop, monkeypatch):
    client, square, fields = shop
    catalog = square._catalog_objects

    def with_end_date():
        objects = catalog()
        pizza = next(obj for obj in objects if obj["id"] == "ITEM_PLAIN")
        pizza["custom_attribute_values"] = {"To_Date": {"string_value": "2026-08-07"}}
        return objects

    monkeypatch.setattr(square, "_catalog_objects", with_end_date)
    client.application.extensions["menu_provider"]._cached = None
    page = client.post("/pickup", data=fields)
    assert FRIDAY in page.text and "2026-08-08T16:00" not in page.text
    invalid = {**fields, "target": "2026-08-08T16:00:00-04:00"}
    assert client.post("/pickup", data=invalid).status_code == 409
    assert not square.writes


def test_move_earlier_from_closed_date_to_custom_day():
    app, square, _ = setup()
    square.created_order["fulfillments"][0]["pickup_details"]["pickup_at"] = FRIDAY
    app.config["PICKUP_SCHEDULE"] = {
        "2026-08-07": (),
        "2026-08-06": (("17:00", "17:00", 2),),
    }
    client, fields = open_link(app, square)
    page = client.post("/pickup", data=fields)
    assert FRIDAY not in page.text and TARGET in page.text
    data = review((client, square, fields))
    assert client.post("/pickup", data=data).status_code == 200
    assert counts(client) == {TARGET: 2}


@pytest.mark.parametrize("reason", ["disabled", "pilot", "busy", "timeout", "startup"])
def test_email_failure_or_filter_never_invalidates_move(shop, reason, monkeypatch):
    client, square, _ = shop
    app = client.application
    drain(app)
    attempts = []

    def fail(request):
        attempts.append(request.headers["idempotency-key"])
        raise httpx.ReadTimeout("unreachable")

    monkeypatch.setattr("app.confirmations.sleep", lambda seconds: None)
    app.config["RESEND_HTTP_TRANSPORT"] = httpx.MockTransport(fail)
    if reason == "disabled":
        app.config["CONFIRMATION_EMAILS_ENABLED"] = False
    if reason == "pilot":
        app.config["CONFIRMATION_ONLY_TO"] = "other@example.com"
    if reason == "busy":
        app.extensions["confirmation_workers"] = threading.BoundedSemaphore(0)
    if reason == "startup":

        def broken(*args):
            raise RuntimeError("unavailable")

        monkeypatch.setattr("app.confirmations._start", broken)
    page = client.post("/pickup", data=review(shop, FRIDAY))
    assert page.status_code == 200 and "Pickup updated" in page.text
    assert counts(client) == {FRIDAY: 2} and len(square.writes) == 1
    if reason != "busy":
        drain(app)
    if reason == "timeout":
        assert len(attempts) == 3 and len(set(attempts)) == 1
    else:
        assert not attempts and "We’re sending" not in page.text
