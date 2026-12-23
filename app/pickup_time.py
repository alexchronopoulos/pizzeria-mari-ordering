"""One pickup date/time change from a signed Pizzeria Mari email."""

from __future__ import annotations

import base64
import hmac
import json
import logging
import uuid
from contextlib import nullcontext
from datetime import date, datetime

from flask import Blueprint, current_app, render_template, request
from itsdangerous import BadData, URLSafeSerializer, URLSafeTimedSerializer
from werkzeug.exceptions import BadRequest

from .confirmations import notify_pickup_change
from .operations import log_event
from .routes import (
    _csrf_token,
    _date_choices,
    _item_pickup_availability_error,
    _menu,
    _now,
    _require_csrf,
    _slots,
)
from .square import CHECKOUT_REFERENCE_PREFIX, SquareAPIError, SquareConfigurationError

pickup_time = Blueprint("pickup_time", __name__, url_prefix="/pickup")
HELP = "We couldn’t verify this pickup for online changes. Please contact us."
CUTOFF = "Both pickup times must be more than 45 minutes away."
CHANGED = "This order has changed since your confirmation email was issued. Please contact us for help."
FULL = "That time is no longer available. Reopen your confirmation email link to choose another time."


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
        and config["PUBLIC_BASE_URL"].startswith("https://")
        and not config["DEMO_MODE"]
    )


def _signer():
    return URLSafeSerializer(current_app.secret_key, salt="mari-email-pickup-v1")


def _early(at):
    return at.timestamp() - _now().timestamp() > 45 * 60


def _adjustable(pickup):
    # RESERVED can already be present when an order arrives. Only use it
    # as a hard stop if the merchant explicitly enables that policy.
    return pickup["state"] == "PROPOSED" or (
        pickup["state"] == "RESERVED"
        and not current_app.config["PICKUP_LOCK_ON_RESERVED"]
    )


def verified_payments(commerce, order):
    """Re-read each tender. An OPEN order or an authorization isn't payment."""
    total = order["total_money"]
    _check(total["currency"] == "USD" and total["amount"] > 0)
    _check(
        not order.get("returns")
        and order.get("net_amount_due_money", {}).get("amount", 0) == 0
    )
    paid = 0
    ids = set()
    for tender in order["tenders"]:
        pid = commerce._payment_id(tender)
        _check(pid and pid not in ids)
        payment = commerce.client.retrieve_payment(pid)
        _check(
            payment["id"] == pid
            and payment["order_id"] == order["id"]
            and payment["location_id"] == commerce.location_id
            and payment["status"] == "COMPLETED"
            and not payment.get("refund_ids")
            and payment.get("refunded_money", {}).get("amount", 0) == 0
        )
        money = payment.get("total_money") or payment["amount_money"]
        _check(money["currency"] == "USD" and money["amount"] > 0)
        paid += money["amount"]
        ids.add(pid)
    _check(paid >= total["amount"])
    return ids


def _fingerprint(order, payments):
    # Bind to this recipient, fulfillment, tender and basket without putting
    # the buyer's email address or item details in the link.
    (pickup,) = order["fulfillments"]
    identity = [
        order["reference_id"],
        order["location_id"],
        pickup["uid"],
        pickup["pickup_details"]["recipient"]["email_address"],
        sorted(payments),
        order["line_items"],
        order["total_money"],
    ]
    return hmac.digest(
        current_app.secret_key.encode(),
        b"pickup-identity:" + json.dumps(identity, sort_keys=True).encode(),
        "sha256",
    ).hex()


def change_link(order, at, payments):
    (pickup,) = order["fulfillments"]
    if not (
        _enabled()
        and _early(at)
        and order["state"] == "OPEN"
        and order["reference_id"].startswith(CHECKOUT_REFERENCE_PREFIX)
        and len(payments) == 1
        and pickup.get("uid")
        and _adjustable(pickup)
    ):
        return None
    token = _signer().dumps(
        [order["id"], at.isoformat(), _fingerprint(order, payments)]
    )
    return current_app.config["PUBLIC_BASE_URL"] + "/pickup#" + token


def sms_change_link(order, at, payments):
    """Compact signed fragment. Never shorten via a third-party redirect."""
    if not change_link(order, at, payments):
        return None
    data = (int(at.timestamp()).to_bytes(4, "big")
            + bytes.fromhex(_fingerprint(order, payments))[:16]
            + order["id"].encode("ascii"))
    signature = hmac.digest(current_app.secret_key.encode(), b"sms-pickup:" + data, "sha256")[:16]
    token = base64.urlsafe_b64encode(data + signature).decode().rstrip("=")
    return current_app.config["PUBLIC_BASE_URL"] + "/pickup#s." + token


def _decode(token, zone):
    if token.startswith("s."):
        try:
            raw = base64.b64decode(token[2:] + "=" * (-len(token[2:]) % 4),
                                   altchars=b"-_", validate=True)
            data, signature = raw[:-16], raw[-16:]
            expected = hmac.digest(current_app.secret_key.encode(), b"sms-pickup:" + data, "sha256")[:16]
            canonical = base64.urlsafe_b64encode(raw).decode().rstrip("=")
            if (len(data) <= 20 or canonical != token[2:]
                    or not hmac.compare_digest(expected, signature)):
                raise BadData("Invalid SMS token")
            at = datetime.fromtimestamp(int.from_bytes(data[:4], "big"), zone)
            _check(_early(at), CUTOFF)
            return data[20:].decode("ascii"), at, data[4:20]
        except ValueError as exc:
            raise BadData("Invalid SMS token") from exc
    order_id, when, fingerprint = _signer().loads(token)
    at = datetime.fromisoformat(when).astimezone(zone)
    _check(_early(at), CUTOFF)
    # A new closure can remove the original day from the menu. It must
    # still be possible to move out of it, but never into a closed day.
    return order_id, at, fingerprint


def _fulfillment(order, at):
    (pickup,) = order["fulfillments"]
    details = pickup["pickup_details"]
    instant = datetime.fromisoformat(details["pickup_at"])
    _check(
        order["state"] == "OPEN"
        and type(order["version"]) is int
        and pickup["type"] == "PICKUP"
        and pickup["uid"]
        and _adjustable(pickup)
        and details["schedule_type"] == "SCHEDULED"
        and instant.tzinfo is not None
    )
    _check(instant.timestamp() == at.timestamp(), CHANGED)
    return pickup["uid"]


def _paid_pickup(commerce, order_id, fingerprint, at, menu):
    order = commerce.client.retrieve_order(order_id)
    _check(
        order["id"] == order_id
        and order["reference_id"].startswith(CHECKOUT_REFERENCE_PREFIX)
        and order["location_id"] == commerce.location_id
    )
    uid = _fulfillment(order, at)
    _check(len(order["tenders"]) == 1, CHANGED)
    payments = verified_payments(commerce, order)
    expected = _fingerprint(order, payments)
    if isinstance(fingerprint, bytes):
        expected = bytes.fromhex(expected)[:16]
    _check(len(payments) == 1 and hmac.compare_digest(expected, fingerprint), CHANGED)
    pizzas = 0
    items = menu.items_by_id
    purchased = {}
    pizza_ids = menu.pizza_catalog_object_ids
    _check(order["line_items"] and pizza_ids)
    for line in order["line_items"]:
        item = line["catalog_object_id"]
        _check(item and item in items)
        purchased[item] = items[item]
        qty = int(line["quantity"])
        _check(qty > 0 and str(qty) == line["quantity"])
        if item in pizza_ids:
            pizzas += qty
    return uid, order, pizzas, purchased.values()


def _options(original, menu, counts, pizzas, items):
    """Use the storefront's service calendar, paid items and a single counts snapshot."""
    choices = {}
    for day in _date_choices():
        # These items have already been purchased. Enforce date rules for
        # every line without requiring a second unit of inventory.
        if any(_item_pickup_availability_error(item, day["iso"]) for item in items):
            continue
        slots = _slots(
            date.fromisoformat(day["iso"]), menu, counts, required_pizzas=max(1, pizzas)
        )
        times = {
            slot["iso"]: slot["time"]
            for slot in slots
            if slot["available"]
            and slot["iso"] != original.isoformat()
            and _early(datetime.fromisoformat(slot["iso"]))
        }
        if times:
            choices[day["iso"]] = {"label": day["long"], "times": times}
    return choices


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
        order_id, original, fingerprint = _decode(token, commerce.timezone)
        signer = URLSafeTimedSerializer(current_app.secret_key, salt="mari-time-review")
        confirming = "review" in request.form
        review = (
            signer.loads(request.form["review"], max_age=600) if confirming else None
        )
        # One threaded Gunicorn worker. Serialize final reads through the PUT.
        lock = current_app.extensions["pickup_time_lock"]
        with lock if confirming else nullcontext():
            # Check for catalog rule changes made while the customer was
            # reviewing, even if the storefront's menu cache is still warm.
            menu = (
                current_app.extensions["menu_provider"].fresh_snapshot()
                if confirming
                else _menu()
            )
            # Always bypass the storefront's five-second capacity cache.
            counts = commerce._fetch_pizza_counts(
                variation_ids=menu.pizza_catalog_object_ids, now=_now(), for_move=True
            )
            uid, order, pizzas, items = _paid_pickup(
                commerce, order_id, fingerprint, original, menu
            )
            version = order["version"]
            _check(_early(original), CUTOFF)
            choices = _options(original, menu, counts, pizzas, items)
            if not confirming and "target" not in request.form:
                return _page(token=token, original=original, choices=choices)
            choice = review["target"] if confirming else request.form["target"]
            day = choice[:10]
            _check(day in choices and choice in choices[day]["times"], FULL)
            if not confirming:
                _check(request.form.get("day", day) == day, FULL)
            target = datetime.fromisoformat(choice)
            expected = {
                "token": token,
                "order": order_id,
                "uid": uid,
                "version": version,
                "pizzas": pizzas,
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
        queued = notify_pickup_change(order, original, target, key)
        return _page(success=True, original=original, target=target, queued=queued)
    except (BadData, BadRequest):
        return _page(
            error="Invalid or expired link or review. Reopen the link in your confirmation email."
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
