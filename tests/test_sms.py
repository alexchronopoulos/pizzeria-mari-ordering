"""Provider contracts: no calls to the Service Dashboard or live accounts."""
import base64
import hmac
import json
import re
from datetime import UTC, timedelta
from urllib.parse import parse_qsl

import httpx
import pytest
from test_pickup_time import delivered, review, setup

from app.sms import REPLY_PATH, SQUARE_PATH

PHONE = "+15185550100"
BOTH = {"sms_order_updates": "2", "sms_feedback": "2"}


class Twilio:
    def __init__(self):
        self.claims = set()
        self.messages = []
        self.failure = None

    def __call__(self, req):
        fields = dict(parse_qsl(req.content.decode()))
        assert req.method == "POST" and req.headers["Authorization"].startswith("Basic ")
        if req.url.host == "sync.twilio.com":
            assert fields["Data"] == "{}" and PHONE not in str(fields)
            if self.failure == "sync":
                return httpx.Response(500)
            if fields["UniqueName"] in self.claims:
                return httpx.Response(409)
            self.claims.add(fields["UniqueName"])
            return httpx.Response(201)
        assert req.url.host == "api.twilio.com"
        self.messages.append(fields)
        if self.failure == "message":
            raise httpx.ReadTimeout("response lost")
        return httpx.Response(201, json={"sid": "SM" + "1"*32})


def shop(choices=BOTH, **overrides):
    twilio = Twilio()
    config = dict(
        SMS_ENABLED=True, SMS_DRY_RUN=False, SMS_ONLY_TO=PHONE, SMS_CONSENT_ENABLED=True,
        SMS_ORDER_CONFIRMATION=True, SMS_ORDER_READY=True, SMS_ORDER_FEEDBACK=True,
        SQUARE_SMS_WEBHOOK_SIGNATURE_KEY="sms-test", TWILIO_ACCOUNT_SID="AC"+"a"*32,
        TWILIO_AUTH_TOKEN="token", TWILIO_PHONE_NUMBER="+18005550123",
        TWILIO_SYNC_SERVICE_SID="IS"+"b"*32, TWILIO_MESSAGING_SERVICE_SID="MG"+"c"*32,
        TWILIO_HTTP_TRANSPORT=httpx.MockTransport(twilio),
    )
    app, square, _ = setup(choices=choices, **{**config, **overrides})
    assert not twilio.messages and not twilio.claims
    return app, square, twilio


def fire(app, square, kind="payment.updated", key="sms-test", **changes):
    order = square.created_order
    if kind.startswith("payment"):
        obj = {"payment": {**square.payment, **changes}}
    else:
        obj = {kind.replace(".", "_"): {
            "order_id": order["id"], "location_id": "LOCATION", "version": order["version"],
            "fulfillment_update": [{"fulfillment_uid": "pickup", "old_state": "RESERVED",
                                    "new_state": order["fulfillments"][0]["state"]}],
            **changes,
        }}
    event = {"type": kind, "created_at": app.config["TEST_NOW"].isoformat(),
             "data": {"object": obj}}
    data = json.dumps(event).encode()
    signed = (app.config["PUBLIC_BASE_URL"] + SQUARE_PATH).encode() + data
    sig = base64.b64encode(hmac.digest(key.encode(), signed, "sha256")).decode()
    return app.test_client().post(SQUARE_PATH, data=data, content_type="application/json",
        headers={"x-square-hmacsha256-signature": sig}).status_code


def test_paid_once_and_sms_link_works_across_browsers():
    app, sq, tw = shop()
    assert fire(app, sq, "payment.created") == 204
    assert fire(app, sq) == 204
    message, = tw.messages
    assert message["To"] == PHONE and "STOP" in message["Body"]
    token = re.search(r"/pickup#(s\.\S+)", message["Body"])[1]
    client = app.test_client()
    client.get("/pickup")
    with client.session_transaction() as session:
        fields = {"csrf_token": session["csrf_token"], "token": token}
    bad = client.post("/pickup", data={**fields, "token": token+"A"})
    assert "Unable to confirm" in bad.text
    form = review((client, sq, fields))
    client.post("/pickup", data=form)
    assert len(sq.writes) == 1
    assert "Unable to confirm" in client.post("/pickup", data=fields).text


def test_direct_square_ready_and_completed_without_dashboard():
    app, sq, tw = shop()
    order = sq.created_order
    now = app.config["TEST_NOW"]
    pickup, = order["fulfillments"]
    details = pickup["pickup_details"]
    assert fire(app, sq, "order.updated") == 204
    assert not tw.messages
    pickup["state"] = "PREPARED"
    details["ready_at"] = now.isoformat()
    assert fire(app, sq, "order.updated") == 204
    assert "ready for pickup" in tw.messages[0]["Body"]
    assert fire(app, sq, "order.fulfillment.updated") == 204
    assert fire(app, sq) == 204
    order["state"] = pickup["state"] = "COMPLETED"
    assert fire(app, sq, "order.updated") == 204
    assert len(tw.messages) == 1
    details["picked_up_at"] = now.isoformat()
    assert fire(app, sq, "order.fulfillment.updated") == 204
    assert fire(app, sq, "order.updated") == 204
    assert len(tw.messages) == 2
    msg = tw.messages[1]
    assert msg["ScheduleType"] == "fixed" and "private feedback" in msg["Body"]
    assert msg["SendAt"] == (now + timedelta(hours=1)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

@pytest.mark.parametrize("choices,expected", [
    ({}, []), ({"sms_feedback": "2"}, ["feedback"]),
    ({"sms_order_updates": "2"}, ["Confirmed", "ready"]),
])
def test_independent_opt_ins(choices, expected):
    app, sq, tw = shop(choices)
    pickup, = sq.created_order["fulfillments"]
    assert fire(app, sq) == 204
    for state, field in [("PREPARED", "ready_at"), ("COMPLETED", "picked_up_at")]:
        pickup["state"] = state
        pickup["pickup_details"][field] = app.config["TEST_NOW"].isoformat()
        assert fire(app, sq, "order.updated") == 204
    assert len(tw.messages) == len(expected)
    assert all(word in msg["Body"] for word, msg in zip(expected, tw.messages))


@pytest.mark.parametrize("version,updates,feedback,expected", [
    ("1", "true", "false", ["Confirmed"]),
    ("1", "false", "true", ["private feedback"]),
    ("1", "true", "true", ["Confirmed", "private feedback"]),
    ("unknown", "true", "true", []),
])
def test_existing_orders_keep_only_their_original_permissions(version, updates, feedback, expected):
    from app.routes import sms_binding

    app, sq, tw = shop()
    order = sq.created_order
    meta = order["metadata"]
    meta.update(sms_consent_version=version, sms_order_updates=updates, sms_feedback=feedback)
    with app.app_context():
        meta["sms_binding"] = sms_binding(order["reference_id"], PHONE, meta)
    assert fire(app, sq) == 204
    pickup, = order["fulfillments"]
    pickup["state"] = order["state"] = "COMPLETED"
    pickup["pickup_details"]["picked_up_at"] = app.config["TEST_NOW"].isoformat()
    assert fire(app, sq, "order.updated") == 204
    assert len(tw.messages) == len(expected)
    assert all(word in msg["Body"] for word, msg in zip(expected, tw.messages))


def test_no_sends_on_untrusted_unpaid_or_changed_orders():
    app, sq, tw = shop()
    assert fire(app, sq, key="hook-test") == 403
    assert fire(app, sq, location_id="OTHER") == 204
    for state in ["APPROVED", "PENDING", "CANCELED", "FAILED"]:
        assert fire(app, sq, status=state) == 204
        sq.payment["status"] = state
        assert fire(app, sq, status="COMPLETED") == 204
    sq.payment.update(status="COMPLETED", refund_ids=["refund"])
    assert fire(app, sq, refund_ids=[]) == 204
    del sq.payment["refund_ids"]
    sq.created_order["fulfillments"][0]["pickup_details"]["recipient"]["phone_number"] = "+15185550101"
    app.config["SMS_ONLY_TO"] = "+15185550101"
    assert fire(app, sq) == 204
    assert not tw.messages and not tw.claims


def test_stale_ready_and_mismatched_fulfillment():
    app, sq, tw = shop()
    pickup, = sq.created_order["fulfillments"]
    pickup["state"] = "PREPARED"
    pickup["pickup_details"]["ready_at"] = app.config["TEST_NOW"].isoformat()
    assert fire(app, sq, "order.fulfillment.updated", fulfillment_update=[
        {"fulfillment_uid": "other", "new_state": "PREPARED"}]) == 204
    app.config["TEST_NOW"] += timedelta(minutes=12)
    assert fire(app, sq, "order.updated") == 204
    assert not tw.claims


def test_preview_pilot_and_sandbox_no_live_sends():
    app, sq, tw = shop(SMS_DRY_RUN=True)
    assert fire(app, sq) == 204
    assert app.extensions["sms_preview"]
    for cfg in ({"SMS_ONLY_TO": ""}, {"SMS_ONLY_TO": "+15185550101"},
                {"SMS_ONLY_TO": "", "SMS_ALLOW_ALL": True}, {"SMS_ENABLED": False}):
        app.config.update(SMS_DRY_RUN=False, **cfg)
        assert fire(app, sq) == 204
    assert not tw.claims


def test_sms_backpressure_or_outage_does_not_break_email_or_duplicate():
    app, sq, tw = shop()
    with app.extensions["sms_slot"]:
        assert fire(app, sq) == 503
        assert delivered(app, sq)["to"] == ["alex@example.com"]
    tw.failure = "sync"
    assert fire(app, sq) == 503
    assert not tw.messages
    tw.failure = "message"
    assert fire(app, sq) == 204
    assert fire(app, sq) == 204
    assert len(tw.messages) == 1


def reply(app, body, secret="token", **changes):
    cfg = app.config
    form = dict(AccountSid=cfg["TWILIO_ACCOUNT_SID"], From=PHONE,
                To=cfg["TWILIO_PHONE_NUMBER"], Body=body, MessageSid="SM"+"a"*32)
    form.update(changes)
    raw = cfg["PUBLIC_BASE_URL"] + REPLY_PATH + "".join(k + form[k] for k in sorted(form))
    sig = base64.b64encode(hmac.digest(secret.encode(), raw.encode(), "sha1")).decode()
    return app.test_client().post(REPLY_PATH, data=form, headers={"X-Twilio-Signature": sig}).status_code


def test_private_replies_and_provider_keywords():
    app, sq, tw = shop()
    assert reply(app, "Good", secret="forged") == 403
    assert reply(app, "Good", To="+18005550111") == 403
    for keyword in ["STOP", "help", "  Start "]:
        assert reply(app, keyword) == 204
    assert reply(app, "special keyword", OptOutType="STOP") == 204
    assert not sq.emails
    assert reply(app, "Great pie!") == 204
    msg = json.loads(sq.emails[0].content)
    assert msg["to"] == ["hello@pizzeriamari.com"]
    assert "Great pie!" in msg["text"] and PHONE in msg["text"]
    assert "Possible match:" in msg["text"] and "Plain & <Basil>" in msg["text"]
    assert sq.emails[0].headers["Idempotency-Key"].endswith("SM"+"a"*32)
    sq.orders = [sq.created_order]
    assert reply(app, "Thank you", MessageSid="SM"+"b"*32) == 204
    assert "Possible match" not in json.loads(sq.emails[1].content)["text"]
    assert not tw.messages
