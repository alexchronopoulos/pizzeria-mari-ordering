"""Buyer changes for paid, single-card Square hosted pickups."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from flask import Blueprint, current_app, render_template, request
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.exceptions import BadRequest

from .operations import log_event
from .routes import (
    _csrf_token,
    _date_choices,
    _item_pickup_availability_error,
    _money,
    _now,
    _require_csrf,
    _slots,
)
from .square import CHECKOUT_REFERENCE_PREFIX, SquareAPIError, removed_lines

adjustments = Blueprint("adjustments", __name__, url_prefix="/orders")
COOKIE = "mari_orders"
LIFETIME = 14 * 86400
CUTOFF = 45 * 60
CONTACT = (
    "We couldn’t verify this order for online changes. Please contact us for help."
)
STALE = "The order or payment changed. Reopen your order before making another change."
TOO_LATE = (
    "Online changes close 45 minutes before pickup. This order is past that cutoff."
)


class Blocked(Exception):
    pass


def _require(condition, message=CONTACT):
    if not condition:
        raise Blocked(message)


def _signer(purpose):
    return URLSafeTimedSerializer(current_app.secret_key, salt="mari-orders-" + purpose)


def _grants():
    if (
        not current_app.config["ORDER_CHANGES_ENABLED"]
        or current_app.config["DEMO_MODE"]
    ):
        return {}
    try:
        entries = _signer("access").loads(
            request.cookies.get(COOKIE, ""), max_age=LIFETIME
        )
    except BadData:
        return {}
    return {
        key: value for key, value in entries.items() if value[2] > _now().timestamp()
    }


@adjustments.app_context_processor
def links():
    return {"managed_orders": _grants()}


def remember_order(response, pending, order, payments):
    """Only called on the signed checkout return. No bearer secrets in URLs."""
    ref = CHECKOUT_REFERENCE_PREFIX + pending["attempt_id"].replace("-", "")
    if not (
        current_app.config["ORDER_CHANGES_ENABLED"]
        and not current_app.config["DEMO_MODE"]
        and pending.get("mode", "hosted") == "hosted"
        and order.get("id") == pending["order_id"]
        and order.get("reference_id") == ref
        and order.get("location_id") == current_app.config["SQUARE_LOCATION_ID"]
        and len(payments) == 1
        and payments[0].get("status") == "COMPLETED"
        and payments[0].get("source_type") == "CARD"
        and payments[0].get("order_id") == order["id"]
    ):
        return None
    grants = _grants()
    key = hashlib.sha256(order["id"].encode()).hexdigest()[:16]
    grants[key] = [order["id"], ref, _now().timestamp() + LIFETIME]
    response.set_cookie(
        COOKIE,
        _signer("access").dumps(dict(list(grants.items())[-8:])),
        secure=current_app.config["SESSION_COOKIE_SECURE"],
        httponly=True,
        samesite="Lax",
        max_age=LIFETIME,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return key


def _time(value):
    parsed = datetime.fromisoformat(value)
    _require(parsed.tzinfo is not None)
    return parsed.astimezone(ZoneInfo(current_app.config["TIMEZONE"]))


def _early(at):
    return at.timestamp() - _now().timestamp() > CUTOFF


def _cents(money):
    _require(
        money["currency"] == "USD"
        and type(money["amount"]) is int
        and money["amount"] >= 0
    )
    return money["amount"]


@dataclass
class Pickup:
    order: dict
    fulfillment: dict
    payment: dict
    at: datetime
    lines: dict
    removed: set[str]
    balance: int

    @property
    def version(self):
        return self.order["version"]

    @property
    def code(self):
        return self.order["id"][-8:].upper()


def _load(commerce, grant):
    order_id, ref, _ = grant
    order = commerce.client.retrieve_order(order_id)
    _require(
        order["id"] == order_id
        and order["location_id"] == commerce.location_id
        and order["reference_id"] == ref
        and ref.startswith(CHECKOUT_REFERENCE_PREFIX)
    )
    (fulfillment,) = order["fulfillments"]
    _require(fulfillment["type"] == "PICKUP" and fulfillment["uid"])
    details = fulfillment["pickup_details"]
    at = _time(details["pickup_at"])
    _require(_early(at), TOO_LATE)
    _require(
        order["state"] == "OPEN"
        and type(order["version"]) is int
        and fulfillment["state"] in {"PROPOSED", "RESERVED"}
        and details.get("schedule_type") == "SCHEDULED"
    )
    _require(
        not _in_progress(fulfillment),
        "A previous change needs review. Please contact us before trying again.",
    )
    _require(len(order["tenders"]) == 1 and not order.get("returns"))
    (payment,) = commerce._payments_for_order(order)
    _require(
        payment["id"] == commerce._payment_id(order["tenders"][0])
        and payment["order_id"] == order_id
        and payment["location_id"] == commerce.location_id
        and payment["status"] == "COMPLETED"
        and payment["source_type"] == "CARD"
        and not commerce._is_gift_card_payment(payment)
        and payment["card_details"]["status"] == "CAPTURED"
        and payment["version_token"]
    )
    total = _cents(payment["total_money"])
    tip = _cents(payment["tip_money"]) if "tip_money" in payment else 0
    lines = {line["uid"]: line for line in order["line_items"]}
    _require(
        lines
        and len(lines) == len(order["line_items"])
        and all(
            uid and line["quantity"] == "1" and line["name"]
            for uid, line in lines.items()
        )
    )
    _require(sum(_cents(line["total_money"]) for line in lines.values()) + tip == total)
    removed = removed_lines(fulfillment)
    _require(removed < lines.keys())
    prior = sum(_cents(lines[uid]["total_money"]) for uid in removed)
    refunded = _cents(payment["refunded_money"]) if "refunded_money" in payment else 0
    _require(refunded == prior and refunded < total)
    # A pending or unrelated staff refund must not be mistaken for one of ours.
    verified = 0
    for refund_id in payment.get("refund_ids", []):
        refund = commerce.client.request("GET", f"/v2/refunds/{refund_id}")["refund"]
        _require(
            refund["id"] == refund_id
            and refund["payment_id"] == payment["id"]
            and refund["status"] == "COMPLETED"
            and refund.get("reason") == "Mari: items removed"
        )
        verified += _cents(refund["amount_money"])
    _require(verified == prior and bool(payment.get("refund_ids")) == bool(removed))
    if removed:
        _require(
            fulfillment["metadata"]["pm_refund_v1"] in payment.get("refund_ids", [])
        )
    return Pickup(
        order,
        fulfillment,
        payment,
        at,
        {uid: line for uid, line in lines.items() if uid not in removed},
        removed,
        total - prior,
    )


def _in_progress(fulfillment):
    return (fulfillment.get("metadata") or {}).get("pm_review_v1") not in (None, "done")


def _choices(commerce, pickup, *, refresh=False):
    provider = current_app.extensions["menu_provider"]
    menu = (
        getattr(provider, "fresh_snapshot", provider.snapshot)()
        if refresh
        else provider.snapshot()
    )
    by_id = menu.items_by_id
    items = [by_id.get(line.get("catalog_object_id")) for line in pickup.lines.values()]
    if not all(items) or not current_app.config["ORDERING_ENABLED"]:
        return {}
    needed = max(1, sum(item.capacity_category == "pizza" for item in items))
    counts = commerce._fetch_pizza_counts(
        variation_ids=menu.pizza_catalog_object_ids, now=_now(), strict=True
    )
    choices = {}
    for day in _date_choices():
        for slot in _slots(
            date.fromisoformat(day["iso"]), menu, counts, required_pizzas=needed
        ):
            at = _time(slot["iso"])
            if (
                at == pickup.at
                or not _early(at)
                or slot["remaining"] < needed
                or at.timestamp()
                >= _time(pickup.order["created_at"]).timestamp() + LIFETIME
            ):
                continue
            if any(_item_pickup_availability_error(item, at) for item in items):
                continue
            choices[slot["iso"]] = at.strftime("%A, %b %-d at %-I:%M %p")
    return choices


@dataclass(frozen=True)
class Change:
    action: str
    target: str
    uids: tuple[str, ...]
    cents: int

    def marker(self, pickup):
        value = json.dumps(
            sorted(pickup.removed.union(self.uids)), separators=(",", ":")
        )
        _require(len(value) <= 255)
        return value


def _plan(commerce, pickup, action, target, uids, *, confirming):
    if action == "move":
        _require(
            not uids and target in _choices(commerce, pickup, refresh=confirming),
            "That pickup time isn't available for these items. Choose another time.",
        )
        return Change(action, target, (), 0)
    if action == "cancel":
        _require(not target and not uids)
        return Change(action, "", tuple(pickup.lines), pickup.balance)
    _require(
        action == "remove"
        and not target
        and uids
        and len(set(uids)) == len(uids)
        and set(uids) < pickup.lines.keys(),
        "Select items to remove. To remove everything, choose Cancel order.",
    )
    cents = sum(_cents(pickup.lines[uid]["total_money"]) for uid in uids)
    _require(0 < cents < pickup.balance)
    change = Change(action, "", tuple(sorted(uids)), cents)
    change.marker(pickup)
    return change


def _write(client, order, fulfillment, patch, *, close=False):
    # Never reuse a successful update response as a fresh claim on this order.
    sparse = {
        "version": order["version"],
        "fulfillments": [{"uid": fulfillment["uid"], **patch}],
    }
    if close:
        sparse["state"] = "COMPLETED"
    result = client.request(
        "PUT",
        f"/v2/orders/{order['id']}",
        json_body={
            "order": sparse,
            "idempotency_key": str(uuid.uuid4()),
        },
    )["order"]
    (updated,) = result["fulfillments"]
    _require(
        result["id"] == order["id"]
        and result["version"] > order["version"]
        and updated["uid"] == fulfillment["uid"]
    )
    return result, updated


def _apply(commerce, pickup, change):
    client = commerce.client
    order, fulfillment, payment = pickup.order, pickup.fulfillment, pickup.payment
    _require(_early(pickup.at), TOO_LATE)
    if change.action == "move":
        _require(_early(_time(change.target)), TOO_LATE)
        result, updated = _write(
            client, order, fulfillment, {"pickup_details": {"pickup_at": change.target}}
        )
        _require(
            result["state"] == "OPEN"
            and updated["state"] == fulfillment["state"]
            and _time(updated["pickup_details"]["pickup_at"]) == _time(change.target)
            and removed_lines(updated) == pickup.removed
        )
        return None

    # Persist a compare-and-set claim in Square BEFORE moving money. If a worker
    # dies, a refund fails, or a response is lost, block further buyer changes.
    claim = str(uuid.uuid4())
    intent = {
        "pm_review_v1": claim,
        "pm_intent_v1": "cancel"
        if change.action == "cancel"
        else change.marker(pickup),
    }
    claimed, active = _write(client, order, fulfillment, {"metadata": intent})
    _require(all(active["metadata"].get(k) == v for k, v in intent.items()))
    _require(
        claimed["state"] == "OPEN"
        and active["state"] == fulfillment["state"]
        and _time(active["pickup_details"]["pickup_at"]) == pickup.at
        and removed_lines(active) == pickup.removed
    )
    log_event(
        current_app.logger,
        "order_refund_requested",
        square_order_id=order["id"],
        action=change.action,
        amount_cents=change.cents,
    )
    _require(_early(pickup.at), TOO_LATE)
    amount = {"amount": change.cents, "currency": "USD"}
    refund = client.request(
        "POST",
        "/v2/refunds",
        json_body={
            "payment_id": payment["id"],
            "amount_money": amount,
            "payment_version_token": payment["version_token"],
            "idempotency_key": claim,
            "reason": "Mari: items removed"
            if change.action == "remove"
            else "Mari: pickup canceled",
        },
    )["refund"]
    _require(
        refund["id"]
        and refund["payment_id"] == payment["id"]
        and refund["amount_money"] == amount
        and refund["status"] in {"PENDING", "COMPLETED"}
    )
    log_event(
        current_app.logger,
        "order_refund_submitted",
        square_order_id=order["id"],
        refund_id=refund["id"],
        status=refund["status"],
    )

    # Square may advance the order version on refund. Verify the claim and
    # current pickup again before finalizing the kitchen change.
    latest = client.retrieve_order(order["id"])
    (active,) = latest["fulfillments"]
    _require(
        latest["id"] == order["id"]
        and latest["state"] == "OPEN"
        and latest["version"] >= claimed["version"]
        and active["uid"] == fulfillment["uid"]
        and active["state"] == fulfillment["state"]
        and _time(active["pickup_details"]["pickup_at"]) == pickup.at
        and active["metadata"]["pm_review_v1"] == claim
        and removed_lines(active) == pickup.removed
    )
    metadata = {
        "pm_review_v1": "done",
        "pm_intent_v1": "done",
        "pm_refund_v1": refund["id"],
    }
    if change.action == "cancel":
        result, updated = _write(
            client,
            latest,
            active,
            {"state": "CANCELED", "metadata": metadata},
            close=True,
        )
        _require(updated["state"] == "CANCELED" and result["state"] == "COMPLETED")
    else:
        metadata["pm_removed_v1"] = change.marker(pickup)
        result, updated = _write(client, latest, active, {"metadata": metadata})
        _require(
            result["state"] == "OPEN"
            and updated["state"] == fulfillment["state"]
            and _time(updated["pickup_details"]["pickup_at"]) == pickup.at
            and all(updated["metadata"].get(k) == v for k, v in metadata.items())
            and removed_lines(updated) == pickup.removed.union(change.uids)
        )
    return refund["status"]


def _page(**kwargs):
    return render_template(
        "adjustments.html", csrf_token=_csrf_token(), money=_money, **kwargs
    )


@adjustments.after_request
def private(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@adjustments.get("/")
def index():
    return _page(listing=True)


@adjustments.route("/<key>", methods=["GET", "POST"])
def manage(key):
    grant = _grants().get(key)
    if not grant:
        return _page(error="Open this order in the browser used at checkout."), 403
    commerce = current_app.extensions["square_commerce"]
    writing = False
    try:
        if request.method == "POST":
            _require_csrf()
        confirming = request.method == "POST" and "review" in request.form
        # Production runs one threaded Gunicorn worker. Serialize confirmations
        # through the final live capacity check and Square's versioned write.
        with (
            current_app.extensions["order_change_lock"] if confirming else nullcontext()
        ):
            pickup = _load(commerce, grant)
            if request.method == "GET":
                return _page(pickup=pickup, choices=_choices(commerce, pickup))
            signer = _signer("review")
            if confirming:
                reviewed = signer.loads(request.form["review"], max_age=600)
                _require(
                    reviewed["key"] == key and reviewed["version"] == pickup.version,
                    STALE,
                )
                action, target, uids = (
                    reviewed["action"],
                    reviewed["target"],
                    reviewed["uids"],
                )
            else:
                _require(request.form.get("version") == str(pickup.version), STALE)
                action = request.form.get("action")
                target = request.form.get("target", "")
                uids = request.form.getlist("remove")
            change = _plan(
                commerce, pickup, action, target, uids, confirming=confirming
            )
            fingerprint = hashlib.sha256(
                pickup.payment["version_token"].encode()
            ).hexdigest()
            expected = {
                "key": key,
                "version": pickup.version,
                "action": action,
                "target": target,
                "uids": list(uids),
                "cents": change.cents,
                "payment": fingerprint,
                "csrf": _csrf_token(),
                "at": pickup.at.isoformat(),
            }
            when = _time(target) if target else pickup.at
            if not confirming:
                return _page(
                    pickup=pickup,
                    change=change,
                    when=when,
                    review=signer.dumps(expected),
                )
            _require(reviewed == expected, STALE)
            writing = True
            try:
                status = _apply(commerce, pickup, change)
            finally:
                commerce.invalidate_capacity()
            log_event(
                current_app.logger,
                "order_change_confirmed",
                square_order_id=grant[0],
                action=action,
            )
            return _page(
                pickup=pickup,
                change=change,
                when=when,
                success=True,
                refund_status=status,
            )
    except (BadData, BadRequest):
        return _page(error="This review expired or is invalid. Reopen your order."), 400
    except (
        Blocked,
        SquareAPIError,
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        OverflowError,
    ) as exc:
        if writing:
            log_event(
                current_app.logger,
                "order_change_needs_review",
                level=logging.ERROR,
                square_order_id=grant[0],
                action=action,
                error_type=type(exc).__name__,
            )
            return _page(
                error="We couldn’t confirm every step. Your order or refund may have changed. Please don’t retry. Contact us with your confirmation number.",
                code=grant[0][-8:].upper(),
            ), 502
        return _page(error=str(exc) if isinstance(exc, Blocked) else CONTACT), 409
