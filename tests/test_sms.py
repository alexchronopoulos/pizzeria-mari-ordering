"""Provider contracts: no calls to the Service Dashboard or live accounts."""
import base64
import hmac
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl

import httpx
import pytest
from test_pickup_time import AT, FRIDAY, TARGET, delivered, drain, open_link, review, setup

from app.sms import REPLY_PATH, SQUARE_PATH
from app.routes import sms_binding
from app.operations import StructuredLogFormatter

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
        SMS_ORDER_PICKUP_CHANGE=True,
        SQUARE_SMS_WEBHOOK_SIGNATURE_KEY="sms-test", TWILIO_ACCOUNT_SID="AC"+"a"*32,
        TWILIO_AUTH_TOKEN="token", TWILIO_PHONE_NUMBER="+18005550123",
        TWILIO_SYNC_SERVICE_SID="IS"+"b"*32, TWILIO_MESSAGING_SERVICE_SID="MG"+"c"*32,
        TWILIO_HTTP_TRANSPORT=httpx.MockTransport(twilio),
    )
    app, square, _ = setup(choices=choices, **{**config, **overrides})
    assert not twilio.messages and not twilio.claims
    return app, square, twilio


def fire(app, square, kind="payment.updated", key="sms-test", *, event_time=None, **changes):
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
    event = {"type": kind, "created_at": event_time or app.config["TEST_NOW"].isoformat(),
             "data": {"object": obj}}
    data = json.dumps(event).encode()
    signed = (app.config["PUBLIC_BASE_URL"] + SQUARE_PATH).encode() + data
    sig = base64.b64encode(hmac.digest(key.encode(), signed, "sha256")).decode()
    return app.test_client().post(SQUARE_PATH, data=data, content_type="application/json",
        headers={"x-square-hmacsha256-signature": sig}).status_code


@pytest.fixture(autouse=True)
def capture_app_logs(monkeypatch):
    # Production-startup tests may have disabled propagation on Flask's shared logger.
    monkeypatch.setattr(logging.getLogger("app"), "propagate", True)


def sms_logs(caplog):
    return [json.loads(StructuredLogFormatter().format(record)) for record in caplog.records
            if getattr(record, "event_name", "").startswith("sms_")]


@pytest.mark.parametrize("old,version,updated,created", [
    ("RESERVED", 17, "18:00:50.063", "18:00:50.25"),
    ("PROPOSED", 15, "18:10:37.963", "18:10:38.18"),
])
def test_ready_without_timestamp_uses_signed_transition_once(caplog, old, version, updated, created):
    app, sq, tw = shop(SMS_DRY_RUN=True)
    caplog.set_level(logging.INFO, logger=app.logger.name)
    order = sq.created_order
    order["version"] = version
    pickup, = order["fulfillments"]
    pickup["state"] = "PREPARED"
    assert "ready_at" not in pickup["pickup_details"]
    app.config["TEST_NOW"] = datetime.fromisoformat(f"2026-12-23T{created}Z") + timedelta(seconds=3)
    fields = dict(state="OPEN", updated_at=f"2026-12-23T{updated}Z",
                  event_time=f"2026-12-23T{created}Z", created_at="2026-12-23T15:18:26Z",
                  fulfillment_update=[dict(fulfillment_uid="pickup", old_state=old, new_state="PREPARED")])
    for _ in range(2):
        assert fire(app, sq, "order.fulfillment.updated", **fields) == 204
    assert fire(app, sq, "order.updated", **fields) == 204
    logs = sms_logs(caplog)
    preview, = [entry for entry in logs if entry["event"] == "sms_preview"]
    assert preview["kind"] == "ready" and preview["ready_time_source"] == "fulfillment_updated_at"
    assert [entry["reason"] for entry in logs if entry["event"] == "sms_skipped"] == [
        "duplicate_notification", "missing_ready_at"]
    assert all(entry["square_order_id"] == order["id"] for entry in logs)
    assert not tw.claims and not tw.messages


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


def order_update(app, sq, **overrides):
    fields = {"state": "OPEN", "updated_at": app.config["TEST_NOW"].isoformat(), **overrides}
    return fire(app, sq, "order.updated", **fields)


@pytest.mark.parametrize("target,display", [(TARGET, "Thu 08/06 at 5:00 PM"), (FRIDAY, "Fri 08/07 at 5:00 PM")])
def test_pickup_change_only_after_square_confirms_once(target, display):
    app, sq, tw = shop()
    assert fire(app, sq) == 204
    assert "Up to 4 msgs" in tw.messages[0]["Body"]
    client, fields = open_link(app, sq)
    form = review((client, sq, fields), target)
    version = sq.created_order["version"]
    assert order_update(app, sq) == 204
    assert "Pickup updated" in client.post("/pickup", data=form).text
    drain(app)
    assert len(sq.emails) == 2
    assert order_update(app, sq, version=version) == 204  # delayed pre-change event
    assert fire(app, sq) == 204
    assert len(tw.messages) == 1
    for _ in range(2):
        assert order_update(app, sq) == 204
    _, changed = tw.messages
    assert changed["To"] == PHONE and "ScheduleType" not in changed
    assert "Pickup updated to " + display in changed["Body"]
    assert "STOP" in changed["Body"] and "/pickup#" not in changed["Body"]
    pickup, = sq.created_order["fulfillments"]
    pickup["state"] = "PREPARED"
    assert fire(app, sq, "order.fulfillment.updated", state="OPEN",
                updated_at=app.config["TEST_NOW"].isoformat()) == 204
    assert len(tw.messages) == 3 and "ready for pickup" in tw.messages[-1]["Body"]


def test_failed_change_is_silent_and_sms_outage_cannot_undo_move():
    app, sq, tw = shop()
    client, fields = open_link(app, sq)
    form = review((client, sq, fields))
    sq.failure = "conflict"
    assert "Pickup updated" not in client.post("/pickup", data=form).text
    assert order_update(app, sq) == 204 and not tw.claims
    sq.failure = None
    tw.failure = "sync"
    assert "Pickup updated" in client.post("/pickup", data=form).text
    assert order_update(app, sq) == 503
    drain(app)
    assert len(sq.emails) == 2 and not tw.messages
    tw.failure = None
    assert order_update(app, sq) == 204 and len(tw.messages) == 1


def test_prior_consent_keeps_original_notifications_only():
    app, sq, tw = shop()
    order = sq.created_order
    meta = order["metadata"]
    meta["sms_consent_version"] = "1"
    with app.app_context():
        meta["sms_binding"] = sms_binding(order["reference_id"], PHONE, meta)
    assert fire(app, sq) == 204
    assert "Up to 3 msgs" in tw.messages[0]["Body"]
    pickup, = order["fulfillments"]
    pickup["pickup_details"]["pickup_at"] = FRIDAY
    assert order_update(app, sq) == 204 and len(tw.messages) == 1
    pickup["state"] = "PREPARED"
    pickup["pickup_details"]["ready_at"] = app.config["TEST_NOW"].isoformat()
    assert order_update(app, sq) == 204 and len(tw.messages) == 2


@pytest.mark.parametrize("choices", [{}, {"sms_feedback": "2"}, {"sms_order_updates": "2"}])
def test_pickup_change_preview_checks_consent_payment_and_freshness(choices, caplog):
    app, sq, tw = shop(choices, SMS_DRY_RUN=True)
    caplog.set_level(logging.INFO, logger=app.logger.name)
    details = sq.created_order["fulfillments"][0]["pickup_details"]
    details["pickup_at"] = AT.astimezone(UTC).isoformat()
    assert order_update(app, sq) == 204
    details["pickup_at"] = FRIDAY
    now = app.config["TEST_NOW"]
    assert order_update(app, sq, updated_at=(now - timedelta(minutes=11)).isoformat()) == 204
    assert order_update(app, sq, key="forged") == 403
    sq.payment["status"] = "FAILED"
    assert order_update(app, sq) == 204
    sq.payment["status"] = "COMPLETED"
    app.config["SMS_ORDER_PICKUP_CHANGE"] = False
    assert order_update(app, sq) == 204
    assert not app.extensions["sms_preview"]
    app.config["SMS_ORDER_PICKUP_CHANGE"] = True
    assert order_update(app, sq) == 204
    assert order_update(app, sq) == 204
    logs = sms_logs(caplog)
    assert [e["kind"] for e in logs if e["event"] == "sms_preview"] == (
        ["pickup_change"] if "sms_order_updates" in choices else [])
    assert not tw.messages and not tw.claims
    assert PHONE not in str(logs) and "/pickup#" not in str(logs)
    if not choices:
        assert logs[-1]["reason"] == "missing_consent_metadata"
    if "sms_order_updates" in choices:
        assert any(e.get("reason") == "payment_not_verified" for e in logs)


def test_missing_ready_time_requires_recent_matching_transition_and_paid_order(caplog):
    app, sq, tw = shop()
    caplog.set_level(logging.INFO, logger=app.logger.name)
    now = app.config["TEST_NOW"]
    pickup, = sq.created_order["fulfillments"]
    pickup["state"] = "PREPARED"
    stale = (now - timedelta(minutes=10)).isoformat()
    for override in ({"updated_at": stale}, {"event_time": stale}, {"updated_at": "invalid"},
                     {"version": 0}, {"state": "CANCELED"},
                     {"fulfillment_update": [{"fulfillment_uid": "pickup", "old_state": "FAILED",
                                              "new_state": "PREPARED"}]}):
        assert fire(app, sq, "order.fulfillment.updated",
                    **{"state": "OPEN", "updated_at": now.isoformat(), **override}) == 204
    for value in (stale, "bad", ""):
        pickup["pickup_details"]["ready_at"] = value
        assert fire(app, sq, "order.fulfillment.updated", state="OPEN", updated_at=now.isoformat()) == 204
    del pickup["pickup_details"]["ready_at"]
    sq.payment["status"] = "PENDING"
    assert fire(app, sq, "order.fulfillment.updated", state="OPEN", updated_at=now.isoformat()) == 204
    assert sms_logs(caplog)[-1]["reason"] == "payment_not_verified"
    assert not tw.claims


def completed_pickup(**config):
    app, sq, tw = shop(**config)
    order = sq.created_order
    order.update(version=16, state="COMPLETED")
    pickup, = order["fulfillments"]
    pickup["state"] = "COMPLETED"
    assert "picked_up_at" not in pickup["pickup_details"]
    app.config["TEST_NOW"] = datetime.fromisoformat("2026-12-23T18:37:49Z")
    sq.payment["created_at"] = "2026-12-23T18:35:40Z"
    event = dict(state="COMPLETED", event_time="2026-12-23T18:37:47.335Z",
                 created_at="2026-12-23T18:35:40.407Z", updated_at="2026-12-23T18:37:47.241Z",
                 fulfillment_update=[dict(fulfillment_uid="pickup", old_state="PREPARED",
                                          new_state="COMPLETED")])
    return app, sq, tw, pickup["pickup_details"], event


def test_feedback_preview_from_boxed_to_picked_up_only(caplog):
    app, sq, tw, details, event = completed_pickup(SMS_DRY_RUN=True)
    caplog.set_level(logging.INFO, logger=app.logger.name)
    assert fire(app, sq, "order.updated", **event) == 204
    assert not app.extensions["sms_preview"]
    for _ in range(2):
        assert fire(app, sq, "order.fulfillment.updated", **event) == 204
    assert fire(app, sq) == 204
    logs = sms_logs(caplog)
    preview, = [entry for entry in logs if entry["event"] == "sms_preview"]
    assert preview["kind"] == "feedback" and preview["scheduled"] is True
    assert preview["pickup_time_source"] == "fulfillment_updated_at"
    assert [entry["reason"] for entry in logs if entry["event"] == "sms_skipped"] == [
        "missing_picked_up_at", "duplicate_notification", "fulfillment_state_mismatch"]
    assert not tw.claims and not tw.messages


def test_feedback_scheduled_once_from_handoff_not_order_creation_or_processing():
    app, sq, tw, details, event = completed_pickup()
    assert fire(app, sq, "order.fulfillment.updated", **event) == 204
    assert len(tw.messages) == 1
    details["picked_up_at"] = event["updated_at"]
    assert fire(app, sq, "order.updated", **event) == 204
    message, = tw.messages
    assert message["SendAt"] == "2026-12-23T19:37:47Z"
    assert message["ScheduleType"] == "fixed" and "private feedback" in message["Body"]


def test_feedback_fallback_requires_exact_recent_handoff():
    app, sq, tw, details, event = completed_pickup()
    stale = "2026-12-23T18:25:00Z"
    for override in ({"updated_at": stale}, {"updated_at": None}, {"updated_at": "bad"},
                     {"event_time": stale}, {"updated_at": "2026-12-23T18:40:00Z"},
                     {"state": "OPEN"}, {"version": 15}, {"version": None},
                     {"fulfillment_update": []}):
        assert fire(app, sq, "order.fulfillment.updated", **{**event, **override}) == 204
    for old, uid in (("PROPOSED", "pickup"), ("RESERVED", "pickup"), ("PREPARED", "other")):
        change = dict(fulfillment_uid=uid, old_state=old, new_state="COMPLETED")
        assert fire(app, sq, "order.fulfillment.updated", **{**event, "fulfillment_update": [change]}) == 204
    for key, value in (("picked_up_at", "bad"), ("picked_up_at", "2026-12-23T16:30:00Z"),
                       ("expired_at", stale), ("canceled_at", stale), ("auto_complete_duration", "PT1H")):
        details[key] = value
        assert fire(app, sq, "order.fulfillment.updated", **event) == 204
        del details[key]
    assert fire(app, sq, "order.fulfillment.updated", key="wrong", **event) == 403
    sq.created_order["state"] = "OPEN"
    assert fire(app, sq, "order.fulfillment.updated", **event) == 204
    assert not tw.claims and not tw.messages


@pytest.mark.parametrize("choices,enabled", [
    ({}, True), ({"sms_order_updates": "2"}, True), (BOTH, False), ({"sms_feedback": "2"}, True),
])
def test_feedback_fallback_still_requires_opt_in_and_verified_payment(choices, enabled):
    app, sq, tw, details, event = completed_pickup(choices=choices, SMS_ORDER_FEEDBACK=enabled)
    sq.payment["status"] = "PENDING"
    assert fire(app, sq, "order.fulfillment.updated", **event) == 204
    sq.payment.update(status="COMPLETED", refund_ids=["refund"])
    assert fire(app, sq, "order.fulfillment.updated", **event) == 204
    del sq.payment["refund_ids"]
    assert not tw.claims
    assert fire(app, sq, "order.fulfillment.updated", **event) == 204
    assert len(tw.messages) == int(enabled and "sms_feedback" in choices)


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
