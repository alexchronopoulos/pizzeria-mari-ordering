"""Post-payment notifications. No checkout view imports or invokes this sender."""

from __future__ import annotations

import base64
import hmac
import logging
import re
import threading
from datetime import datetime
from time import sleep

import httpx
from flask import Blueprint, current_app, render_template, request

from .operations import log_event
from .routes import _now
from .square import SquareAPIError

confirmations = Blueprint("confirmations", __name__)
ENDPOINT = "/webhooks/square/payment"
ADDRESS = re.compile(r"[^@<>,;:\s\"\\]+@[^@<>,;:\s\"\\]+\.[^@<>,;:\s\"\\]+")
REFERENCE = re.compile(r"PM(OC|GC)-[0-9a-f]{32}")
ORDER_ID = re.compile(r"[a-zA-Z0-9_-]{1,192}")


@confirmations.post(ENDPOINT)
def payment_event():
    app = current_app._get_current_object()
    cfg = app.config
    if not cfg["CONFIRMATION_EMAILS_ENABLED"] or cfg["DEMO_MODE"]:
        return "", 204
    key = cfg["SQUARE_WEBHOOK_SIGNATURE_KEY"]
    if not key or not cfg["PUBLIC_BASE_URL"].startswith("https://"):
        return "", 503
    notification_url = cfg["PUBLIC_BASE_URL"] + ENDPOINT
    expected = base64.b64encode(
        hmac.digest(
            key.encode(), notification_url.encode() + request.get_data(), "sha256"
        )
    )
    supplied = request.headers.get("x-square-hmacsha256-signature", "").encode()
    if not hmac.compare_digest(expected, supplied):
        return "", 403

    event = request.get_json(silent=True)
    if not isinstance(event, dict):
        return "", 400
    if event.get("type") not in {"payment.created", "payment.updated"}:
        return "", 204
    try:
        payment = event["data"]["object"]["payment"]
        if (
            payment["status"] != "COMPLETED"
            or payment["location_id"] != cfg["SQUARE_LOCATION_ID"]
            or payment.get("refund_ids")
            or not payment.get("order_id")
        ):
            return "", 204
        order_id, payment_id = payment["order_id"], payment["id"]
        if not ORDER_ID.fullmatch(order_id) or not payment_id:
            return "", 400
        # Reject old events AND new events about old payments, even after
        # Resend's 24-hour idempotency window expires.
        age = (_now() - datetime.fromisoformat(payment["created_at"])).total_seconds()
        if not -300 <= age < 12 * 3600:
            return "", 204
    except (KeyError, ValueError, TypeError, AttributeError):
        return "", 400

    if not cfg["RESEND_API_KEY"] or not ADDRESS.fullmatch(cfg["RESEND_FROM"]):
        log_event(
            app.logger, "confirmation_configuration_incomplete", level=logging.WARNING
        )
        return "", 503

    # Never wait for mail or queue an unbounded backlog on the web server.
    # Square retries if both slots are busy or the thread can't start.
    return ("", 204) if _start(app, _confirm, order_id, payment_id) else ("", 503)


def _start(app, job, order_id, *args):
    slots = app.extensions["confirmation_workers"]
    if not slots.acquire(blocking=False):
        return False
    try:
        threading.Thread(
            target=_worker,
            args=(app, job, order_id, args),
            name="pickup-confirmation",
            daemon=True,
        ).start()
    except (RuntimeError, OSError):
        slots.release()
        return False
    return True


def _recipient(order):
    (pickup,) = order["fulfillments"]
    address = pickup["pickup_details"]["recipient"]["email_address"].strip()
    pilot = current_app.config["CONFIRMATION_ONLY_TO"]
    if ADDRESS.fullmatch(address) and (
        not pilot or pilot.casefold() == address.casefold()
    ):
        return address
    return None


def notify_pickup_change(order, original, target, key):
    """Best effort only, after a verified Square update. Never issue a new link."""
    reason = "unconfigured_or_busy"
    try:
        app = current_app._get_current_object()
        cfg = app.config
        if not cfg["CONFIRMATION_EMAILS_ENABLED"] or cfg["DEMO_MODE"]:
            return False
        address = _recipient(order)
        if not address:
            return False
        if (
            cfg["RESEND_API_KEY"]
            and ADDRESS.fullmatch(cfg["RESEND_FROM"])
            and _start(
                app, _send, order["id"], order, address, target, None, original, key
            )
        ):
            return True
    except Exception as exc:  # noqa: BLE001 - notification is outside the successful move
        reason = type(exc).__name__
    log_event(
        current_app.logger,
        "pickup_email_not_queued",
        level=logging.WARNING,
        square_order_id=order["id"],
        reason=reason,
    )
    return False


class NotReady(Exception):
    """Square may deliver a payment before its order is fully updated."""


def _worker(app, job, order_id, args):
    try:
        with app.app_context():
            for attempt in range(3):
                try:
                    job(order_id, *args)
                    return
                except (
                    NotReady,
                    SquareAPIError,
                    httpx.RequestError,
                    httpx.HTTPStatusError,
                ) as exc:
                    if isinstance(exc, httpx.HTTPStatusError):
                        code = exc.response.status_code
                        if code < 500 and code not in {408, 429, 409}:
                            raise
                    if attempt == 2:
                        raise
                    sleep(2 ** (attempt + 1))
    except Exception as exc:  # noqa: BLE001 - isolate and redact worker failures
        # No exception text, addresses, links, request or provider bodies in logs.
        log_event(
            app.logger,
            "confirmation_failed",
            level=logging.WARNING,
            square_order_id=order_id,
            error_type=type(exc).__name__,
            status=getattr(getattr(exc, "response", None), "status_code", None),
        )
    finally:
        app.extensions["confirmation_workers"].release()


def _confirm(order_id, payment_id):
    from .pickup_time import Unavailable, change_link, verified_payments

    commerce = current_app.extensions["square_commerce"]
    order = commerce.client.retrieve_order(order_id)
    if (
        order["id"] != order_id
        or order["location_id"] != commerce.location_id
        or not REFERENCE.fullmatch(order.get("reference_id") or "")
        or order.get("returns")
        or order["state"] == "CANCELED"
    ):
        return
    if order["state"] == "DRAFT" or not order.get("tenders"):
        raise NotReady
    if order["state"] not in {"OPEN", "COMPLETED"}:
        return
    (pickup,) = order["fulfillments"]
    if pickup["type"] != "PICKUP" or pickup["state"] not in {
        "PROPOSED",
        "RESERVED",
        "PREPARED",
    }:
        return
    details = pickup["pickup_details"]
    when = datetime.fromisoformat(details["pickup_at"])
    if not when.tzinfo or when <= _now() or details.get("schedule_type") != "SCHEDULED":
        return
    when = when.astimezone(commerce.timezone)
    address = _recipient(order)
    if not address:
        return
    try:
        payments = verified_payments(commerce, order)
    except Unavailable as exc:
        raise NotReady from exc
    if payment_id not in payments:
        raise NotReady

    _send(order_id, order, address, when, change_link(order, when, payments))


def _send(order_id, order, address, when, link, original=None, change_key=None):
    cfg = current_app.config
    code = order_id[-8:].upper()
    date = when.strftime("%A, %B %-d at %-I:%M %p")
    previous = original.strftime("%A, %B %-d at %-I:%M %p") if original else None
    subject = "Pickup updated" if previous else "Order confirmed"
    event = f"mari-pickup/{change_key}" if previous else "mari-confirm"
    total = f"${order['total_money']['amount'] / 100:.2f}"
    text = (
        f"Pizzeria Mari · {subject} · #{code}\n\nPickup: {date}\n"
        f"625 River St, Troy, NY\nOrder total: {total}\n\n"
    )
    if previous:
        text += f"This replaces your previous pickup on {previous}. Your items and payment are unchanged.\n\n"
    if link:
        text += (
            "Change your pickup date or time once. Both times must be more "
            f"than 45 minutes away. Keep this link private:\n{link}\n\n"
        )
    text += "Need help? Reply to this email, email hello@pizzeriamari.com or message @pizzeria_mari."
    try:
        with current_app.open_resource(
            "static/images/pizzeria-mari-logo-cream.png"
        ) as image:
            logo = base64.b64encode(image.read()).decode("ascii")
    except OSError:
        logo = None
    payload = {
        "from": f"Pizzeria Mari <{cfg['RESEND_FROM']}>",
        "to": [address],
        "reply_to": "hello@pizzeriamari.com",
        "subject": f"{subject} · Pizzeria Mari · {date}",
        "text": text,
        "html": render_template(
            "order_email.html",
            previous=previous,
            logo=bool(logo),
            code=code,
            date=date,
            total=total,
            items=order["line_items"],
            link=link,
        ),
    }
    if logo:
        payload["attachments"] = [
            {
                "filename": "pizzeria-mari.png",
                "content_id": "mari-logo",
                "content": logo,
            }
        ]
    with httpx.Client(timeout=5, transport=cfg.get("RESEND_HTTP_TRANSPORT")) as client:
        response = client.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {cfg['RESEND_API_KEY']}",
                "Idempotency-Key": f"{event}/{cfg['SQUARE_ENVIRONMENT']}/{order_id}",
            },
            json=payload,
        )
        # Same order, different content (e.g., an earlier send offered a
        # link and a later notification arrived within the cutoff).
        if (
            response.status_code == 409
            and response.json().get("name") == "invalid_idempotent_request"
        ):
            return
        response.raise_for_status()
    log_event(current_app.logger, "confirmation_accepted", square_order_id=order_id)
