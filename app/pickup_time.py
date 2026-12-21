"""Same-day time changes from Square's hosted payment confirmation only."""

from __future__ import annotations

import hashlib
import logging
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta

from flask import Blueprint, current_app, render_template, request, url_for
from itsdangerous import (
    BadData,
    Signer,
    URLSafeTimedSerializer,
    base64_decode,
    base64_encode,
)
from werkzeug.exceptions import BadRequest

from .operations import log_event
from .routes import _csrf_token, _date_choices, _menu, _now, _require_csrf, _slots
from .square import CHECKOUT_REFERENCE_PREFIX, SquareAPIError, SquareConfigurationError

pickup_time = Blueprint("pickup_time", __name__, url_prefix="/pickup")
HELP = "We couldn’t verify this pickup for online changes. Please contact us."
CUTOFF = "Both pickup times must be more than 45 minutes away."
CHANGED = (
    "This order has changed since your receipt was issued. Please contact us for help."
)
FULL = (
    "That time is no longer available. Reopen your receipt link to choose another time."
)


class Unavailable(Exception):
    pass


def _check(condition, message=HELP):
    if not condition:
        raise Unavailable(message)


def _enabled():
    config = current_app.config
    return (
        config["PICKUP_TIME_CHANGES_ENABLED"]
        and config["ORDERING_ENABLED"]
        and not config["DEMO_MODE"]
    )


def _signer():
    return Signer(
        current_app.secret_key, salt="mari-pickup-time-v1", digest_method=hashlib.sha256
    )


def _early(at):
    return at.timestamp() - _now().timestamp() > 45 * 60


def payment_note(attempt_id, at, pizzas):
    # The order ID doesn't exist until after CreatePaymentLink. Bind to the
    # site-generated UUID in reference_id and the original scheduled instant.
    if not _enabled() or not _early(at):
        return None
    data = (
        uuid.UUID(attempt_id).bytes
        + int(at.timestamp()).to_bytes(8)
        + pizzas.to_bytes(4)
    )
    token = _signer().sign(base64_encode(data)).decode()
    link = (
        current_app.config["PUBLIC_BASE_URL"]
        + url_for("pickup_time.change")
        + "#"
        + token
    )
    note = "Change pickup time once (same day, more than 45 min ahead):\n" + link
    return note if len(note) <= 500 else None


def _decode(token, zone):
    data = base64_decode(_signer().unsign(token))
    _check(len(data) == 28)
    reference = CHECKOUT_REFERENCE_PREFIX + uuid.UUID(bytes=data[:16]).hex
    at = datetime.fromtimestamp(int.from_bytes(data[16:24]), zone)
    _check(_early(at), CUTOFF)
    _check(at.date().isoformat() in {d["iso"] for d in _date_choices()})
    return reference, at, int.from_bytes(data[24:])


def _fulfillment(order, at):
    (pickup,) = order["fulfillments"]
    details = pickup["pickup_details"]
    instant = datetime.fromisoformat(details["pickup_at"])
    _check(
        order["state"] == "OPEN"
        and type(order["version"]) is int
        and pickup["type"] == "PICKUP"
        and pickup["uid"]
        and pickup["state"] in {"PROPOSED", "RESERVED"}
        and details["schedule_type"] == "SCHEDULED"
        and instant.tzinfo is not None
    )
    _check(instant.timestamp() == at.timestamp(), CHANGED)
    return pickup["uid"]


def _paid_pickup(commerce, order_id, reference, at):
    order = commerce.client.retrieve_order(order_id)
    _check(
        order["id"] == order_id
        and order["reference_id"] == reference
        and order["location_id"] == commerce.location_id
        and not order.get("returns")
    )
    uid = _fulfillment(order, at)
    (tender,) = order["tenders"]
    payment_id = commerce._payment_id(tender)
    _check(payment_id)
    payment = commerce.client.retrieve_payment(payment_id)
    _check(
        payment["id"] == payment_id
        and payment["order_id"] == order_id
        and payment["location_id"] == commerce.location_id
        and payment["status"] == "COMPLETED"
        and not payment.get("refund_ids")
        and payment.get("refunded_money", {}).get("amount", 0) == 0
    )
    return uid, order["version"], payment_id


def _write(commerce, order_id, uid, version, target, key):
    try:
        updated = commerce.client.request(
            "PUT",
            f"/v2/orders/{order_id}",
            json_body={
                "idempotency_key": key,
                "order": {
                    "version": version,
                    "fulfillments": [
                        {
                            "uid": uid,
                            "pickup_details": {"pickup_at": target.isoformat()},
                        }
                    ],
                },
            },
        )["order"]
        _check(
            updated["id"] == order_id
            and updated["version"] > version
            and _fulfillment(updated, target) == uid
        )
    finally:
        commerce.invalidate_capacity()


def _page(**fields):
    return render_template("pickup_time.html", csrf_token=_csrf_token(), **fields)


@pickup_time.after_request
def private(response):
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


@pickup_time.route("", methods=["GET", "POST"])
def change():
    if not _enabled():
        return _page(
            error="Online pickup changes are unavailable. Please contact us."
        ), 403
    if request.method == "GET":
        # A plain GET never reads an order or writes to Square.
        return _page(start=True)

    writing = False
    commerce = current_app.extensions["square_commerce"]
    try:
        _require_csrf()
        token = request.form["token"]
        reference, original, pizzas = _decode(token, commerce.timezone)
        signer = URLSafeTimedSerializer(current_app.secret_key, salt="mari-time-review")
        confirming = "review" in request.form
        review = (
            signer.loads(request.form["review"], max_age=600) if confirming else None
        )
        # One threaded Gunicorn worker. Serialize final reads through the PUT.
        lock = current_app.extensions["pickup_time_lock"]
        with lock if confirming else nullcontext():
            menu = _menu()
            _check(not pizzas or menu.pizza_catalog_object_ids)
            since = _now() - timedelta(days=10)
            orders = commerce.client.search_orders(
                location_id=commerce.location_id, created_after=since
            )
            (match,) = [
                order for order in orders if order.get("reference_id") == reference
            ]
            order_id = match["id"]
            _check(order_id and match["location_id"] == commerce.location_id)
            counts = commerce.count_orders(
                orders, menu.pizza_catalog_object_ids, since, for_move=True
            )
            uid, version, payment = _paid_pickup(
                commerce, order_id, reference, original
            )
            _check(_early(original), CUTOFF)
            slots = _slots(
                original.date(), menu, counts, required_pizzas=max(1, pizzas)
            )
            choices = {
                slot["iso"]: slot["time"]
                for slot in slots
                if slot["available"]
                and slot["iso"] != original.isoformat()
                and _early(datetime.fromisoformat(slot["iso"]))
            }
            if not confirming and "target" not in request.form:
                return _page(token=token, original=original, choices=choices)
            choice = review["target"] if confirming else request.form["target"]
            _check(choice in choices, FULL)
            target = datetime.fromisoformat(choice)
            expected = {
                "token": token,
                "order": order_id,
                "uid": uid,
                "version": version,
                "payment": payment,
                "target": choice,
                "csrf": _csrf_token(),
            }
            if not confirming:
                return _page(
                    token=token,
                    original=original,
                    target=target,
                    review=signer.dumps(expected),
                )
            _check(review == expected, CHANGED)
            _check(_early(original) and _early(target), CUTOFF)
            key = str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL, f"mari-time:{order_id}:{version}:{choice}"
                )
            )
            writing = True
            _write(commerce, order_id, uid, version, target, key)
            log_event(
                current_app.logger,
                "pickup_time_changed",
                square_order_id=order_id,
                pickup_at=choice,
            )
            return _page(success=True, original=original, target=target)
    except (BadData, BadRequest):
        return _page(
            error="Invalid or expired link or review. Reopen the link in your receipt."
        ), 400
    except (
        Unavailable,
        SquareAPIError,
        SquareConfigurationError,
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
        OverflowError,
        OSError,
    ) as exc:
        if writing:
            log_event(
                current_app.logger,
                "pickup_time_not_confirmed",
                level=logging.WARNING,
                square_order_id=order_id,
                error_type=type(exc).__name__,
            )
            return _page(
                error="We couldn’t confirm the new time. It may have changed. Please contact us before trying again."
            ), 502
        return _page(error=str(exc) if isinstance(exc, Unavailable) else HELP), 409
