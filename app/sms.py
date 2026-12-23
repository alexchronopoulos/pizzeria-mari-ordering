"""Square webhooks only. No dashboard connections, polling or checkout I/O."""
from __future__ import annotations

import base64
import hmac
import logging
import re
import threading
from datetime import UTC, datetime, timedelta

import httpx
from flask import Blueprint, current_app, request

from .confirmations import ADDRESS, ORDER_ID, REFERENCE
from .operations import log_event
from .pickup_time import Unavailable, sms_change_link, verified_payments
from .routes import SMS_CONSENT_VERSION, _normalize_phone, _now, sms_binding

sms = Blueprint("sms", __name__)
SQUARE_PATH = "/webhooks/square/sms"
REPLY_PATH = "/webhooks/twilio/incoming"
ORDER_EVENTS = {"order.updated", "order.fulfillment.updated"}
PAYMENT_EVENTS = {"payment.created", "payment.updated"}


def configure_sms(app, env):
    for name in ("SMS_ENABLED", "SMS_ORDER_CONFIRMATION", "SMS_ORDER_READY", "SMS_ORDER_PICKUP_CHANGE",
                 "SMS_ORDER_FEEDBACK", "SMS_ALLOW_ALL", "PICKUP_LOCK_ON_RESERVED"):
        app.config[name] = env.get(name, "").strip().lower() == "true"
    app.config["SMS_DRY_RUN"] = env.get("SMS_DRY_RUN", "").strip().lower() != "false"
    for name in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_MESSAGING_SERVICE_SID",
                 "TWILIO_SYNC_SERVICE_SID", "TWILIO_PHONE_NUMBER", "SMS_ONLY_TO",
                 "SQUARE_SMS_WEBHOOK_SIGNATURE_KEY"):
        app.config[name] = env.get(name, "").strip()
    app.config["SMS_FEEDBACK_DELAY_MINUTES"] = env.get("SMS_FEEDBACK_DELAY_MINUTES", "60")
    # At most one request doing provider I/O across both webhooks per worker.
    app.extensions["sms_slot"] = threading.BoundedSemaphore(1)
    app.extensions["sms_preview"] = {}
    app.register_blueprint(sms)


def _permitted(phone):
    cfg = current_app.config
    pilot = cfg["SMS_ONLY_TO"]
    return bool(re.fullmatch(r"\+1[0-9]{10}", phone)) and (
        phone == pilot if pilot else (
            cfg["SMS_ALLOW_ALL"] is True and cfg["SQUARE_ENVIRONMENT"] == "production"
        )
    )


class Skip(Exception):
    """A fixed, non-sensitive reason for acknowledging without sending."""


def _checked_recipient(order, details, purpose):
    meta = order.get("metadata") or {}
    if not meta.get("sms_binding"):
        raise Skip("missing_consent_metadata")
    if (meta.get("sms_consent_version") not in {"1", SMS_CONSENT_VERSION}
            or meta.get("sms_consent_source") != "web_checkout"):
        raise Skip("invalid_consent_metadata")
    if meta.get(purpose) != "true":
        raise Skip("not_opted_in")
    try:
        phone = _normalize_phone(details["recipient"]["phone_number"])
        tag = sms_binding(order["reference_id"], phone, meta)
        if not hmac.compare_digest(tag, meta["sms_binding"]):
            raise Skip("consent_binding_mismatch")
        if not _permitted(phone):
            raise Skip("recipient_not_permitted")
        return phone
    except (KeyError, ValueError, TypeError, AttributeError):
        raise Skip("invalid_consent_metadata") from None


def _recipient(order, details, purpose):
    try:
        return _checked_recipient(order, details, purpose)
    except Skip:
        return None


def _age(value):
    return (_now().astimezone(UTC) - datetime.fromisoformat(value)).total_seconds()


def _fresh(value):
    try:
        return -60 <= _age(value) < 600
    except (ValueError, TypeError):
        return False


class Retry(Exception):
    """No send attempted. Ask Square to redeliver the webhook."""


def _event(event, trace):
    kind = event.get("type")
    if kind not in ORDER_EVENTS | PAYMENT_EVENTS:
        return None
    trace["webhook_type"] = kind
    data = event["data"]["object"]
    obj = data["payment" if kind in PAYMENT_EVENTS else kind.replace(".", "_")]
    if ORDER_ID.fullmatch(obj.get("order_id") or ""):
        trace["square_order_id"] = obj["order_id"]
    transitions = None
    updated_at = None
    if kind in PAYMENT_EVENTS:
        if (obj["status"] != "COMPLETED" or obj.get("refund_ids")
                or not obj.get("order_id") or not obj.get("id")
                or not -60 <= _age(obj["created_at"]) < 1800):
            raise Skip("ineligible_payment_event")
        payment_id = obj["id"]
    else:
        if not -60 <= _age(event["created_at"]) < 3600:
            raise Skip("stale_event")
        payment_id = None
        if _fresh(event["created_at"]):
            updated_at = obj.get("updated_at")
        if kind == "order.fulfillment.updated":
            transitions = {
                (change["fulfillment_uid"], change["new_state"]): change.get("old_state")
                for change in obj.get("fulfillment_update", [])
                if change.get("new_state") in {"PREPARED", "COMPLETED"}
                and change.get("old_state") != change.get("new_state")
            }
            if not transitions:
                raise Skip("no_notifiable_transition")
    if obj["location_id"] != current_app.config["SQUARE_LOCATION_ID"]:
        raise Skip("location_mismatch")
    if not ORDER_ID.fullmatch(obj["order_id"]):
        raise ValueError
    return payment_id, obj.get("version") if not payment_id else None, transitions, obj.get("state"), updated_at


def _plan(trace, payment_id, version, transitions, event_state, updated_at):
    order_id = trace["square_order_id"]
    cfg = current_app.config
    commerce = current_app.extensions["square_commerce"]
    order = commerce.client.retrieve_order(order_id)
    if (order.get("id") != order_id or order.get("location_id") != commerce.location_id
            or not REFERENCE.fullmatch(order.get("reference_id") or "")
            or order.get("returns") or order.get("state") == "CANCELED"):
        raise Skip("ineligible_order")
    if version and order["version"] < version:
        raise Retry
    if payment_id and (order.get("state") == "DRAFT" or not order.get("tenders")):
        raise Retry
    if order.get("state") not in {"OPEN", "COMPLETED"} or len(order.get("fulfillments", [])) != 1:
        raise Skip("ineligible_fulfillment")
    pickup = order["fulfillments"][0]
    details = pickup.get("pickup_details") or {}
    if pickup.get("type") != "PICKUP" or details.get("schedule_type") != "SCHEDULED":
        raise Skip("not_scheduled_pickup")
    state = pickup.get("state")
    transition = (pickup.get("uid"), state)
    if transitions is not None and transition not in transitions:
        raise Skip("fulfillment_state_mismatch")
    current_version = type(version) is int and version > 0 and version == order["version"]
    if event_state != order["state"]:
        updated_at = None
    send_at = None
    if payment_id:
        if state not in {"PROPOSED", "RESERVED"}:
            raise Skip("fulfillment_state_mismatch")
        kind = "confirmation"
    elif state == "PREPARED" and order["state"] == "OPEN":
        kind = "ready"
        trace["kind"] = kind
        if details.get("ready_at") is not None:
            trace["ready_time_source"] = "ready_at"
            if not _fresh(details["ready_at"]):
                raise Skip("stale_or_invalid_ready_at")
        else:
            # A generic order edit cannot prove when the pickup became ready.
            if (not current_version or not transitions or not updated_at
                    or transitions[transition] not in {"PROPOSED", "RESERVED"}):
                raise Skip("missing_ready_at")
            trace["ready_time_source"] = "fulfillment_updated_at"
            if not _fresh(updated_at):
                raise Skip("stale_or_invalid_transition")
    elif state in {"PROPOSED", "RESERVED"} and order["state"] == "OPEN":
        kind = "pickup_change"
        if (trace["webhook_type"] != "order.updated" or not current_version
                or not _fresh(updated_at) or not order["reference_id"].startswith("PMOC-")):
            raise Skip("no_current_pickup_update")
    elif state == "COMPLETED":
        kind = "feedback"
        trace["kind"] = kind
        if details.get("expired_at") or details.get("canceled_at"):
            raise Skip("pickup_expired_or_canceled")
        picked_up_at = details.get("picked_up_at")
        if picked_up_at is None:
            # A closed order alone (e.g. a gift card payment) isn't a handoff.
            # Accept only the signed transition from boxed to picked up.
            if (not current_version or order["state"] != "COMPLETED"
                    or not transitions or transitions[transition] != "PREPARED"
                    or not pickup.get("uid") or details.get("auto_complete_duration")
                    or not updated_at):
                raise Skip("missing_picked_up_at")
            if not _fresh(updated_at):
                raise Skip("stale_or_invalid_transition")
            picked_up_at = updated_at
            trace["pickup_time_source"] = "fulfillment_updated_at"
        else:
            trace["pickup_time_source"] = "picked_up_at"
        minutes = int(cfg["SMS_FEEDBACK_DELAY_MINUTES"])
        try:
            age = _age(picked_up_at)
        except (ValueError, TypeError):
            raise Skip("invalid_picked_up_at") from None
        if not 16 <= minutes <= 1440 or not -60 <= age <= minutes * 60 - 930:
            raise Skip("outside_feedback_window")
        send_at = datetime.fromisoformat(picked_up_at).astimezone(UTC) + timedelta(minutes=minutes)
    else:
        raise Skip("fulfillment_state_mismatch")
    trace["kind"] = kind
    if not cfg["SMS_ORDER_" + kind.upper()]:
        raise Skip("notification_disabled")
    phone = _checked_recipient(order, details, "sms_feedback" if kind == "feedback" else "sms_order_updates")
    at = datetime.fromisoformat(details["pickup_at"])
    if not at.tzinfo:
        raise Skip("invalid_pickup_time")
    at = at.astimezone(commerce.timezone)
    meta = order["metadata"]
    original = str(int(at.timestamp())) == meta["sms_original_at"]
    if payment_id and (at <= _now() or not original):
        raise Skip("confirmation_superseded")
    if kind == "pickup_change":
        if meta["sms_consent_version"] != SMS_CONSENT_VERSION:
            raise Skip("prior_consent_version")
        if original or at <= _now():
            raise Skip("no_new_pickup_time")
    if not order.get("tenders"):
        raise Skip("payment_not_verified")
    if payment_id and payment_id not in {commerce._payment_id(t) for t in order["tenders"]}:
        raise Retry
    payments = verified_payments(commerce, order)
    if kind == "confirmation":
        link = sms_change_link(order, at, payments)
        body = f"Pizzeria Mari: Confirmed for {at:%a %m/%d %-I:%M %p}."
        if link:
            body += f" Change pickup: {link}"
        limit = (2 if meta["sms_consent_version"] == "1" else 3) + (meta["sms_feedback"] == "true")
        body += f" Up to {limit} msgs/order. Msg & data rates may apply. HELP for help. Reply STOP to opt out."
    elif kind == "pickup_change":
        body = (f"Pizzeria Mari: Pickup updated to {at:%a %m/%d at %-I:%M %p}. "
                "625 River St, Troy, NY. Reply STOP to opt out.")
    elif kind == "ready":
        body = "Pizzeria Mari: Your order is ready for pickup at 625 River St, Troy, NY. Thanks for ordering! Reply STOP to opt out."
    else:
        body = "Pizzeria Mari: Thanks for ordering! How was everything? Reply to this text to share private feedback with us. Reply STOP to opt out."
    return phone, body, send_at


def _auth():
    cfg = current_app.config
    account = cfg["TWILIO_ACCOUNT_SID"]
    token = cfg["TWILIO_AUTH_TOKEN"]
    if not re.fullmatch(r"AC[0-9a-fA-F]{32}", account) or not token:
        raise Retry
    return account, token


def _dispatch(trace, phone, body, send_at):
    order_id, kind = trace["square_order_id"], trace["kind"]
    cfg = current_app.config
    key = f"mari-{cfg['SQUARE_ENVIRONMENT']}-{kind}-{order_id}"
    if cfg["SMS_DRY_RUN"]:
        preview = current_app.extensions["sms_preview"]
        if key in preview:
            raise Skip("duplicate_notification")
        if len(preview) >= 2048:
            preview.pop(next(iter(preview)))
        preview[key] = True
        log_event(current_app.logger, "sms_preview", **trace,
                  scheduled=bool(send_at), characters=len(body))
        return
    account, token = _auth()
    service = cfg["TWILIO_MESSAGING_SERVICE_SID"]
    sync = cfg["TWILIO_SYNC_SERVICE_SID"]
    if not (re.fullmatch(r"MG[0-9a-fA-F]{32}", service)
            and re.fullmatch(r"IS[0-9a-fA-F]{32}", sync)
            and re.fullmatch(r"\+1[0-9]{10}", cfg["TWILIO_PHONE_NUMBER"])):
        raise Retry
    fields = {"To": phone, "Body": body, "MessagingServiceSid": service,
              "From": cfg["TWILIO_PHONE_NUMBER"]}
    if send_at:
        fields.update(ScheduleType="fixed", SendAt=send_at.strftime("%Y-%m-%dT%H:%M:%SZ"))
    else:
        fields["ValidityPeriod"] = "300"
    with httpx.Client(auth=(account, token), timeout=3,
                      transport=cfg.get("TWILIO_HTTP_TRANSPORT")) as client:
        # A unique create, not a read-then-write. No phone, body or link in Sync.
        claim = client.post(f"https://sync.twilio.com/v1/Services/{sync}/Documents",
                            data={"UniqueName": key, "Data": "{}", "Ttl": "1209600"})
        if claim.status_code == 409:
            raise Skip("duplicate_notification")
        if claim.status_code != 201:
            raise Retry
        # At most once: even on a lost response we cannot safely repeat the POST.
        try:
            result = client.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{account}/Messages.json",
                data=fields,
            )
            result.raise_for_status()
            sid = result.json()["sid"]
        except Exception as exc:
            log_event(current_app.logger, "sms_send_unconfirmed", level=logging.WARNING,
                      square_order_id=order_id, kind=kind, error_type=type(exc).__name__,
                      status=getattr(getattr(exc, "response", None), "status_code", None))
            return
        log_event(current_app.logger, "sms_accepted", **trace, message_sid=sid, scheduled=bool(send_at))


def _run(callback, *args):
    slot = current_app.extensions["sms_slot"]
    if not slot.acquire(blocking=False):
        return "", 503
    try:
        callback(*args)
    except Unavailable:
        return "", 204
    except Exception as exc:
        # Never log the webhook, recipient, message, private URL or API response.
        log_event(current_app.logger, "sms_processing_failed", level=logging.WARNING,
                  error_type=type(exc).__name__)
        return "", 503
    finally:
        slot.release()
    return "", 204


def _process(trace, *event):
    try:
        _dispatch(trace, *_plan(trace, *event))
    except Skip as exc:
        log_event(current_app.logger, "sms_skipped", reason=str(exc), **trace)
    except Unavailable:
        log_event(current_app.logger, "sms_skipped", reason="payment_not_verified", **trace)


@sms.post(SQUARE_PATH)
def square_event():
    cfg = current_app.config
    if cfg["DEMO_MODE"] or not cfg["SMS_ENABLED"] or not cfg["SMS_CONSENT_ENABLED"]:
        return "", 204
    key = cfg["SQUARE_SMS_WEBHOOK_SIGNATURE_KEY"]
    if not key or not cfg["PUBLIC_BASE_URL"].startswith("https://"):
        return "", 503
    signed = (cfg["PUBLIC_BASE_URL"] + SQUARE_PATH).encode() + request.get_data()
    expected = base64.b64encode(hmac.digest(key.encode(), signed, "sha256"))
    if not hmac.compare_digest(expected, request.headers.get("x-square-hmacsha256-signature", "").encode()):
        return "", 403
    trace = {}
    try:
        parsed = _event(request.get_json(silent=True), trace)
    except Skip as exc:
        log_event(current_app.logger, "sms_skipped", reason=str(exc), **trace)
        return "", 204
    except (KeyError, TypeError, ValueError, AttributeError):
        return "", 400
    if not parsed:
        return "", 204
    return _run(_process, trace, *parsed)


def _context(phone):
    """Only attribute a reply when exactly one recent paid pickup matches."""
    commerce = current_app.extensions["square_commerce"]
    now = _now().astimezone(UTC)
    result = commerce.client.request("POST", "/v2/orders/search", json_body={
        "location_ids": [commerce.location_id], "limit": 500,
        "query": {"filter": {
            "state_filter": {"states": ["OPEN", "COMPLETED"]},
            "date_time_filter": {"updated_at": {"start_at": (now - timedelta(days=2)).isoformat()}},
        }, "sort": {"sort_field": "UPDATED_AT", "sort_order": "DESC"}},
    })
    if result.get("cursor"):
        return ""
    matches = []
    for order in result.get("orders", []):
        if (order.get("location_id") != commerce.location_id
                or not REFERENCE.fullmatch(order.get("reference_id") or "")
                or len(order.get("fulfillments", [])) != 1):
            continue
        pickup = order["fulfillments"][0]
        details = pickup.get("pickup_details", {})
        if (pickup.get("type") == "PICKUP" and pickup.get("state") not in {"CANCELED", "FAILED"}
                and any(_recipient(order, details, flag) == phone
                        for flag in ("sms_order_updates", "sms_feedback"))):
            matches.append((order, details))
    if len(matches) != 1:
        return ""
    order, details = matches[0]
    verified_payments(commerce, order)
    recipient = details["recipient"]
    lines = [f"Possible match: #{order['id'][-8:]} - {recipient.get('display_name', '')}"]
    for key, label in (("pickup_at", "Scheduled"), ("picked_up_at", "Picked up")):
        if details.get(key):
            when = datetime.fromisoformat(details[key]).astimezone(commerce.timezone)
            lines.append(f"{label}: {when:%a %m/%d %-I:%M %p}")
    for item in order["line_items"]:
        lines.append(f"{item['quantity']} x {item['name']}")
    return "\n".join(lines)


def _forward(phone, sid, body):
    cfg = current_app.config
    if not cfg["RESEND_API_KEY"] or not ADDRESS.fullmatch(cfg["RESEND_FROM"]):
        raise Retry
    try:
        context = _context(phone)
    except Exception:
        context = ""
    with httpx.Client(timeout=5, transport=cfg.get("RESEND_HTTP_TRANSPORT")) as client:
        response = client.post(
            "https://api.resend.com/emails",
            headers={"Authorization": "Bearer " + cfg["RESEND_API_KEY"],
                     "Idempotency-Key": "mari-sms-inbound/" + sid},
            json={"from": f"Pizzeria Mari <{cfg['RESEND_FROM']}>",
                  "to": ["hello@pizzeriamari.com"], "subject": "Pizzeria Mari | SMS reply",
                  "text": f"From: {phone}\n{context}\n\nCustomer message:\n{body}"},
        )
        if response.status_code == 409 and response.json().get("name") == "invalid_idempotent_request":
            return
        response.raise_for_status()


@sms.post(REPLY_PATH)
def incoming():
    cfg = current_app.config
    if cfg["DEMO_MODE"] or not cfg["SMS_ENABLED"] or cfg["SMS_DRY_RUN"]:
        return "", 204
    try:
        account, token = _auth()
    except Retry:
        return "", 503
    if not cfg["PUBLIC_BASE_URL"].startswith("https://") or not cfg["TWILIO_PHONE_NUMBER"]:
        return "", 503
    form = request.form
    if (request.query_string or request.mimetype != "application/x-www-form-urlencoded"
            or any(len(form.getlist(key)) != 1 for key in form)):
        return "", 400
    signed = cfg["PUBLIC_BASE_URL"] + REPLY_PATH + "".join(k + form[k] for k in sorted(form))
    expected = base64.b64encode(hmac.digest(token.encode(), signed.encode(), "sha1"))
    if (not hmac.compare_digest(expected, request.headers.get("X-Twilio-Signature", "").encode())
            or form.get("AccountSid") != account or form.get("To") != cfg["TWILIO_PHONE_NUMBER"]):
        return "", 403
    sid = form.get("MessageSid", "")
    phone = form.get("From", "")
    body = form.get("Body", "").strip()
    if not re.fullmatch(r"(SM|MM)[0-9a-fA-F]{32}", sid):
        return "", 400
    if (not _permitted(phone) or not body or form.get("OptOutType")
            or body.upper() in {"HELP", "INFO", "START", "UNSTOP", "STOP", "STOPALL",
                                "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "REVOKE", "OPTOUT"}):
        return "", 204
    return _run(_forward, phone, sid, body)
