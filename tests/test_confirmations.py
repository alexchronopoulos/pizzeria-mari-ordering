"""Exercise the payment webhook independently of the checkout browser."""

import threading

import httpx
import pytest
from test_pickup_time import delivered, setup, webhook


def drained(app):
    slots = app.extensions["confirmation_workers"]
    assert slots.acquire(timeout=3)
    assert slots.acquire(timeout=3)
    slots.release()
    slots.release()


def check_order(square, body):
    path = body["checkout_options"]["redirect_url"].removeprefix(
        "https://orders.example.test"
    )
    page = square.browser.get(path)
    assert page.status_code == 200
    assert "Order confirmed" in page.text and "12345678" in page.text
    with square.browser.session_transaction() as session:
        assert "cart" not in session and "pending_square_checkout" not in session
    assert not square.writes


@pytest.mark.parametrize(
    "settings, expected",
    [
        ({"CONFIRMATION_EMAILS_ENABLED": False}, 204),
        ({"RESEND_API_KEY": ""}, 503),
        ({"RESEND_FROM": "invalid"}, 503),
        ({"SQUARE_WEBHOOK_SIGNATURE_KEY": ""}, 503),
    ],
)
def test_disabled_or_incomplete_does_not_affect_checkout(settings, expected):
    app, square, body = setup(**settings)
    assert webhook(app, square).status_code == expected
    check_order(square, body)
    assert not square.emails


def test_checkout_completes_even_when_all_workers_are_stuck():
    barrier = threading.Barrier(3)
    release = threading.Event()

    def stuck(request):
        barrier.wait(timeout=3)
        assert release.wait(5)
        return httpx.Response(403)

    app, square, body = setup(RESEND_HTTP_TRANSPORT=httpx.MockTransport(stuck))
    try:
        for _ in range(2):
            assert webhook(app, square).status_code == 204
        barrier.wait(timeout=3)
        assert webhook(app, square).status_code == 503
        check_order(square, body)
    finally:
        release.set()
    drained(app)


@pytest.mark.parametrize(
    "failure, tries", [(403, 1), (429, 3), (503, 3), ("timeout", 3), ("crash", 1)]
)
def test_send_failures_are_isolated_and_redacted(failure, tries, monkeypatch, caplog):
    requests = []

    def broken(request):
        requests.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("private details")
        if failure == "crash":
            raise RuntimeError("private details")
        return httpx.Response(failure, text="private details")

    monkeypatch.setattr("app.confirmations.sleep", lambda seconds: None)
    app, square, body = setup(RESEND_HTTP_TRANSPORT=httpx.MockTransport(broken))
    assert webhook(app, square).status_code == 204
    drained(app)
    assert len(requests) == tries
    assert len({r.headers["idempotency-key"] for r in requests}) == 1
    assert "confirmation_failed" in caplog.text
    for secret in ("private details", "alex@example.com", "/pickup#", "mail-test"):
        assert secret not in caplog.text
    check_order(square, body)


def test_events_use_same_order_key_and_contents_even_without_browser_return():
    app, square, _ = setup(CONFIRMATION_ONLY_TO="Alex@example.com")
    for event in ("payment.created", "payment.updated", "payment.updated"):
        assert webhook(app, square, event).status_code == 204
        drained(app)
    assert len(square.emails) == 3
    assert len({request.content for request in square.emails}) == 1
    for req in square.emails:
        assert req.url == "https://api.resend.com/emails"
        assert req.headers["authorization"] == "Bearer mail-test"
        assert (
            req.headers["idempotency-key"]
            == "mari-confirm/sandbox/SQUARE_ORDER_12345678"
        )


def test_signature_and_event_filters():
    app, square, _ = setup()
    before = len(square.requests)
    assert webhook(app, square, key="incorrect").status_code == 403
    assert (
        app.test_client().post("/webhooks/square/payment", json={}).status_code == 403
    )
    for values in [
        {"event_type": "payment.failed"},
        {"location_id": "OTHER"},
        {"created_at": "2026-08-04T14:00:00Z"},
        {"refund_ids": ["id"]},
        *({"status": s} for s in ["PENDING", "APPROVED", "FAILED", "CANCELED"]),
    ]:
        assert webhook(app, square, **values).status_code == 204
    drained(app)
    assert not square.emails and not square.writes
    assert len(square.requests) == before


@pytest.mark.parametrize(
    "reason",
    [
        "pilot",
        "not_online",
        "declined",
        "underpaid",
        "refunded",
        "mismatch",
        "draft",
        "canceled",
        "bad_address",
        "owed",
        "unknown_event_payment",
    ],
)
def test_only_send_for_matching_fully_paid_storefront_orders(reason, monkeypatch):
    monkeypatch.setattr("app.confirmations.sleep", lambda seconds: None)
    app, square, _ = setup()
    order = square.created_order
    recipient = order["fulfillments"][0]["pickup_details"]["recipient"]
    if reason == "pilot":
        app.config["CONFIRMATION_ONLY_TO"] = "other@example.com"
    if reason == "not_online":
        order.pop("reference_id")
    if reason == "declined":
        square.payment["status"] = "FAILED"
    if reason == "underpaid":
        square.payment["total_money"]["amount"] = 1
    if reason == "refunded":
        square.payment["refunded_money"] = {"amount": 1}
    if reason == "mismatch":
        square.payment["order_id"] = "other"
    if reason == "draft":
        order["state"] = "DRAFT"
    if reason == "canceled":
        order["state"] = "CANCELED"
    if reason == "bad_address":
        recipient["email_address"] = "a@example.com,b@example.com"
    if reason == "owed":
        order["net_amount_due_money"] = {"amount": 1}
    assert (
        webhook(
            app,
            square,
            status="COMPLETED",
            order_id=order["id"],
            id="other" if reason == "unknown_event_payment" else "PAYMENT",
        ).status_code
        == 204
    )
    drained(app)
    assert not square.emails and not square.writes


@pytest.mark.parametrize("reason", ["disabled", "gift", "prepared", "paused"])
def test_confirmation_without_edit_access(reason):
    app, square, _ = setup(enabled=reason != "disabled")
    if reason == "gift":
        square.created_order.update(reference_id="PMGC-" + "a" * 32, state="COMPLETED")
    if reason == "prepared":
        square.created_order["fulfillments"][0]["state"] = "PREPARED"
    if reason == "paused":
        app.config["ORDERING_ENABLED"] = False
    email = delivered(app, square)
    for part in (email["html"], email["text"]):
        assert "4:00 PM" in part and "/pickup#" not in part
