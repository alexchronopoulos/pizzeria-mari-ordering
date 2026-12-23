"""Follow the actual custom email link in a different browser."""

import base64
import hmac
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from test_square import SquareFixture, csrf

from app import create_app

NY = ZoneInfo("America/New_York")
AT = datetime(2026, 8, 6, 16, tzinfo=NY)
TARGET = "2026-08-06T17:00:00-04:00"


class PickupSquare(SquareFixture):
    def __init__(self):
        super().__init__()
        self.writes = []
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
            return httpx.Response(200, json={"payments": [self.payment]})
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
                    {"uid": "pickup", "pickup_details": {"pickup_at": TARGET}}
                ],
            }
            if self.failure == "conflict":
                return httpx.Response(409, json={})
            if self.failure != "ignored":
                order["version"] += 1
                order["fulfillments"][0]["pickup_details"]["pickup_at"] = (
                    "2026-08-06T21:00:00Z"
                )
            if self.failure == "lost":
                raise httpx.ReadTimeout("lost response")
            return httpx.Response(200, json={"order": order})
        return super().__call__(request)


def setup(enabled=True, **overrides):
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
    assert "4:00 PM" in email["text"] and "$33.48" in email["text"]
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


def review(shop):
    client, square, fields = shop
    page = client.post("/pickup", data={**fields, "target": TARGET})
    assert page.status_code == 200 and "Confirm new pickup time" in page.text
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


def test_time_only_and_capacity_refresh(shop):
    client, square, fields = shop
    assert counts(client) == {AT.isoformat(): 2}
    page = client.post("/pickup", data=fields)
    assert TARGET in page.text and AT.isoformat() not in page.text
    assert "Alex Customer" not in page.text and "alex@" not in page.text
    assert not square.writes
    data = review(shop)
    result = client.post("/pickup", data=data)
    assert result.status_code == 200 and "Pickup time changed" in result.text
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
    assert len(square.emails) == 1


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
    ["2026-08-07T17:00:00-04:00", AT.isoformat(), "2026-08-06T21:00:00-04:00", "bad"],
)
def test_reject_other_days_and_invalid_times(shop, target):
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
        early not in page.text and "3:15 PM" in page.text and "3:45 PM" not in page.text
    )
    assert client.post("/pickup", data={**fields, "target": early}).status_code == 409
    assert not square.writes


@pytest.mark.parametrize("failure", ["ignored", "lost", "conflict"])
def test_unconfirmed_update(shop, failure):
    client, square, _ = shop
    data = review(shop)
    square.failure = failure
    result = client.post("/pickup", data=data)
    assert result.status_code == 502 and "Pickup time changed" not in result.text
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
