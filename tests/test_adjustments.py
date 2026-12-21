"""Exercise the real checkout return, signed cookies, forms and Square HTTP bodies."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import create_app
from app.menu import MenuItem, MenuSnapshot

NY = ZoneInfo("America/New_York")
AT = datetime(2026, 12, 24, 17, tzinfo=NY)
LATER = "2026-12-25T17:00:00-05:00"


def usd(cents):
    return {"amount": cents, "currency": "USD"}


class Square:
    def __init__(self):
        self.pickup = {
            "uid": "pickup",
            "type": "PICKUP",
            "state": "RESERVED",
            "pickup_details": {
                "schedule_type": "SCHEDULED",
                "pickup_at": AT.isoformat(),
                "note": "Allergy",
            },
        }
        self.order = {
            "id": "abc12345678",
            "reference_id": "PMOC-abc",
            "location_id": "L",
            "created_at": "2026-12-20T12:00:00Z",
            "state": "OPEN",
            "version": 3,
            "fulfillments": [self.pickup],
            "tenders": [{"payment_id": "P"}],
            "line_items": [
                {
                    "uid": uid,
                    "name": "Pizza",
                    "quantity": "1",
                    "catalog_object_id": "pizza",
                    "total_money": usd(cents),
                    "modifiers": [{"name": mod}],
                }
                for uid, cents, mod in [
                    ("a", 2700, "Pepperoni"),
                    ("b", 2160, "Uncut"),
                    ("c", 2160, "Uncut"),
                ]
            ],
        }
        self.payment = {
            "id": "P",
            "version_token": "v1",
            "location_id": "L",
            "order_id": self.order["id"],
            "status": "COMPLETED",
            "total_money": usd(8020),
            "tip_money": usd(1000),
            "source_type": "CARD",
            "card_details": {"status": "CAPTURED", "card": {"card_brand": "VISA"}},
        }
        self.writes = []
        self.refunds = {}
        self.extra = []
        self.fail = None
        self.refund_status = "COMPLETED"

    def __call__(self, req):
        path = req.url.path
        if path == "/v2/orders/search":
            return httpx.Response(200, json={"orders": [self.order, *self.extra]})
        if req.method == "GET":
            if self.fail == "read":
                raise httpx.ReadTimeout("offline")
            if path == "/v2/orders/abc12345678":
                return httpx.Response(200, json={"order": self.order})
            if path.startswith("/v2/refunds/"):
                return httpx.Response(
                    200, json={"refund": self.refunds[path.split("/")[-1]]}
                )
            assert path == "/v2/payments/P"
            return httpx.Response(200, json={"payment": self.payment})
        body = json.loads(req.content)
        assert body["idempotency_key"] not in [
            w["idempotency_key"] for w in self.writes
        ]
        self.writes.append(body)
        if path == "/v2/orders/abc12345678":
            assert req.method == "PUT"
            order = body["order"]
            assert "line_items" not in order
            assert order["version"] == self.order["version"]
            (patch,) = order["fulfillments"]
            assert patch["uid"] == self.pickup["uid"]
            if self.fail == "claim" or (self.fail == "finish" and self.refunds):
                return httpx.Response(409, json={})
            if self.fail == "ignored":
                return httpx.Response(200, json={"order": self.order})
            self.order["version"] += 1
            if "state" in order:
                assert order["state"] == "COMPLETED" and patch["state"] == "CANCELED"
                self.pickup["state"] = patch["state"]
                self.order["state"] = order["state"]
            for name in ("metadata", "pickup_details"):
                if name in patch:
                    self.pickup.setdefault(name, {}).update(patch[name])
            return httpx.Response(200, json={"order": self.order})
        assert path == "/v2/refunds" and req.method == "POST"
        assert (
            body["payment_id"] == "P"
            and body["payment_version_token"] == self.payment["version_token"]
        )
        assert self.pickup["metadata"]["pm_review_v1"] == body["idempotency_key"]
        if self.fail == "rejected":
            return httpx.Response(400, json={})
        rid = f"r{len(self.refunds)}"
        refund = {**body, "id": rid, "status": self.refund_status}
        self.refunds[rid] = refund
        self.order["version"] += 1
        self.payment["version_token"] += "x"
        self.payment["refund_ids"] = list(self.refunds)
        self.payment["refunded_money"] = usd(
            sum(r["amount_money"]["amount"] for r in self.refunds.values())
        )
        if self.fail == "lost":
            raise httpx.ReadTimeout("reply lost")
        return httpx.Response(200, json={"refund": refund})


class Menu:
    item = MenuItem(
        id="pizza",
        name="Pizza",
        category="pizza",
        category_label="Pies",
        capacity_category="pizza",
        price_cents=9999,
        description="",
        catalog_object_id="pizza",
    )

    def snapshot(self):
        return MenuSnapshot((), (self.item,))


def setup():
    square = Square()
    app = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test",
            "DEMO_MODE": False,
            "PUBLIC_BASE_URL": "https://shop.example.test",
            "SQUARE_LOCATION_ID": "L",
            "SQUARE_ACCESS_TOKEN": "test",
            "SQUARE_HTTP_TRANSPORT": httpx.MockTransport(square),
            "ORDER_CHANGES_ENABLED": True,
            "TEST_NOW": AT - timedelta(hours=2),
        }
    )
    app.extensions["menu_provider"] = Menu()
    client = app.test_client()
    with client.session_transaction() as s:
        s["pending_square_checkout"] = {
            "order_id": square.order["id"],
            "attempt_id": "abc",
            "mode": "hosted",
            "customer_name": "Buyer",
            "customer_email": "buyer@example.test",
            "service_at": AT.isoformat(),
        }
    return client, square


@pytest.fixture
def shop():
    client, square = setup()
    result = client.get("/checkout/complete?attempt=abc")
    assert (
        "Manage order" in result.text
        and result.headers["Cache-Control"] == "private, no-store"
    )
    url = re.search(r'href="(/orders/\w+)"', result.text)[1]
    assert url in client.get("/orders/").text
    page = client.get(url)
    assert page.status_code == 200 and "Pepperoni" in page.text and LATER in page.text
    with client.session_transaction() as s:
        csrf = s["csrf_token"]
    return client, square, url, {"csrf_token": csrf, "version": "3"}


def review(shop, action="cancel", **extra):
    client, _, url, fields = shop
    result = client.post(url, data={**fields, "action": action, **extra})
    assert result.status_code == 200 and "Review changes" in result.text
    return {
        "csrf_token": fields["csrf_token"],
        "review": re.search(r'name="review" value="([^"]+)"', result.text)[1],
    }


def check_help(response):
    for text in ["hello@pizzeriamari.com", "@pizzeria_mari", "reply to your receipt"]:
        assert text in response.text


def counts(client):
    return client.application.extensions["square_commerce"].pizza_counts_by_slot(
        variation_ids={"pizza"}, now=client.application.config["TEST_NOW"]
    )


def test_remove_then_cancel_remaining_balance_and_tip(shop):
    client, square, url, fields = shop
    assert counts(client) == {AT.isoformat(): 3}
    data = review(shop, "remove", remove=["a", "b"])
    assert not square.writes
    result = client.post(
        url, data={**data, "amount": 1, "action": "cancel", "remove": "c"}
    )
    assert (
        result.status_code == 200
        and "Order updated" in result.text
        and "$48.60" in result.text
    )
    assert square.refunds["r0"]["amount_money"] == usd(4860)
    assert counts(client) == {AT.isoformat(): 1}
    assert square.pickup["pickup_details"]["note"] == "Allergy"
    assert "Pepperoni" not in client.get(url).text
    fields["version"] = str(square.order["version"])
    result = client.post(url, data=review(shop))
    assert "Order canceled" in result.text and "$31.60" in result.text
    assert square.refunds["r1"]["amount_money"] == usd(3160)
    assert counts(client) == {}
    assert client.post(url, data=data).status_code == 409


def test_reschedule_refreshes_capacity_and_keeps_notes(shop):
    client, square, url, _ = shop
    assert counts(client) == {AT.isoformat(): 3}
    data = review(shop, "move", target=LATER)
    result = client.post(url, data=data)
    assert "Order updated" in result.text and "December 25" in result.text
    assert counts(client) == {LATER: 3}
    assert not square.refunds and len(square.writes) == 1
    assert square.pickup["pickup_details"]["note"] == "Allergy"
    assert client.post(url, data=data).status_code == 409


@pytest.mark.parametrize("delta", [-60, 0, 44, 45, 46])
def test_cutoff_checked_at_submit(shop, delta):
    client, square, url, _ = shop
    data = review(shop)
    client.application.config["TEST_NOW"] = AT - timedelta(minutes=delta)
    result = client.post(url, data=data)
    if delta > 45:
        assert "Order canceled" in result.text and square.refunds["r0"][
            "amount_money"
        ] == usd(8020)
    else:
        assert result.status_code == 409 and "45 minutes" in result.text
        check_help(result)
        assert not square.writes


@pytest.mark.parametrize(
    "problem", ["full", "expired", "day", "special", "time", "disabled"]
)
def test_new_slot_revalidated(shop, problem):
    from dataclasses import replace

    client, square, url, _ = shop
    data = review(shop, "move", target=LATER)
    app = client.application
    provider = app.extensions["menu_provider"]
    if problem == "full":
        square.extra.append(
            {
                "state": "OPEN",
                "fulfillments": [
                    {"type": "PICKUP", "pickup_details": {"pickup_at": LATER}}
                ],
                "line_items": [{"catalog_object_id": "pizza", "quantity": "1"}],
            }
        )
    if problem == "expired":
        provider.item = replace(provider.item, to_date=AT.date())
    if problem == "day":
        provider.item = replace(provider.item, days_available=(3,))
    if problem == "special":
        app.config.update(
            SPECIAL_SERVICE_DATES={datetime.fromisoformat(LATER).date()},
            SPECIAL_SERVICE_CATEGORIES=["Pizza Friends"],
        )
    if problem == "time":
        app.config["SERVICE_HOURS"] = {}
    if problem == "disabled":
        app.config["ORDER_CHANGES_ENABLED"] = False
    result = client.post(url, data=data)
    assert result.status_code in (403, 409) and not square.writes
    check_help(result)


@pytest.mark.parametrize(
    "failure", ["claim", "ignored", "lost", "finish", "rejected", "read"]
)
def test_failures_do_not_confirm_or_refund_twice(shop, failure):
    client, square, url, _ = shop
    data = review(shop, "remove", remove=["a"])
    square.fail = failure
    result = client.post(url, data=data)
    assert result.status_code in (409, 502) and "Order updated" not in result.text
    check_help(result)
    if failure in {"lost", "finish", "rejected"}:
        square.fail = None
        assert client.post(url, data=data).status_code == 409
        assert "previous change" in client.get(url).text
    assert len(square.refunds) == int(failure in {"lost", "finish"})
    assert counts(client) == {AT.isoformat(): 3}


@pytest.mark.parametrize("status", ["PENDING", "REJECTED", "FAILED"])
def test_refund_outcomes(shop, status):
    client, square, url, _ = shop
    square.refund_status = status
    result = client.post(url, data=review(shop, "remove", remove=["b"]))
    if status == "PENDING":
        assert result.status_code == 200 and "still pending" in result.text
        assert counts(client) == {AT.isoformat(): 2}
    else:
        assert result.status_code == 502 and counts(client) == {AT.isoformat(): 3}
        check_help(result)
    assert client.get(url).status_code == 409


@pytest.mark.parametrize(
    "condition",
    [
        "version",
        "payment_version",
        "price",
        "reference",
        "location",
        "paid",
        "closed",
        "boxed",
        "foreign",
        "split",
        "gift",
        "pending",
        "refund",
        "amount",
        "tender",
        "before",
    ],
)
def test_stale_ineligible_and_mismatched_order(shop, condition):
    client, square, url, _ = shop
    data = review(shop)
    if condition == "version":
        square.order["version"] += 1
    elif condition == "payment_version":
        square.payment["version_token"] = "new"
    elif condition == "price":
        square.order["line_items"][0]["total_money"] = usd(1)
    elif condition == "reference":
        square.order["reference_id"] = "PMOC-fake"
    elif condition == "location":
        square.order["location_id"] = "other"
    elif condition == "paid":
        square.payment["status"] = "FAILED"
    elif condition == "closed":
        square.order["state"] = "COMPLETED"
    elif condition == "boxed":
        square.pickup["state"] = "PREPARED"
    elif condition == "foreign":
        square.payment["order_id"] = "other"
    elif condition == "split":
        square.order["tenders"].append({"id": "another"})
    elif condition == "gift":
        square.payment["card_details"]["card"]["card_brand"] = "SQUARE_GIFT_CARD"
    elif condition == "pending":
        square.payment["status"] = "APPROVED"
    elif condition == "refund":
        square.payment["refunded_money"] = usd(1)
    elif condition == "amount":
        square.payment["total_money"]["currency"] = "CAD"
    elif condition == "tender":
        square.payment["id"] = "other"
    elif condition == "before":
        square.pickup["pickup_details"]["pickup_at"] = (
            AT - timedelta(minutes=80)
        ).isoformat()
    resp = client.post(url, data=data)
    assert resp.status_code == 409 and not square.writes
    check_help(resp)


def test_cannot_access_someone_elses_order_or_forge_form(shop):
    client, square, url, fields = shop
    data = review(shop)
    stranger = client.application.test_client()
    assert stranger.get(url).status_code == 403
    assert stranger.post(url, data=data).status_code == 403
    stranger.set_cookie("mari_orders", client.get_cookie("mari_orders").value + "x")
    assert stranger.get(url).status_code == 403
    assert client.get("/orders/12345678").status_code == 403
    assert client.post(url, data={**data, "csrf_token": "no"}).status_code == 400
    assert client.post(url, data={**data, "review": "not-signed"}).status_code == 400
    for invalid in (["a", "b", "c"], ["a", "a"], ["x"], []):
        assert (
            client.post(
                url, data={**fields, "action": "remove", "remove": invalid}
            ).status_code
            == 409
        )
    assert not square.writes


def test_destination_exactly_45_minutes_away_is_blocked(shop):
    client, square, url, fields = shop
    client.application.config["TEST_NOW"] = AT - timedelta(minutes=105)
    target = (AT - timedelta(hours=1)).isoformat()
    assert target not in client.get(url).text
    result = client.post(url, data={**fields, "action": "move", "target": target})
    assert result.status_code == 409 and not square.writes


def test_existing_unrelated_cart_does_not_affect_order(shop):
    client, square, url, _ = shop
    with client.session_transaction() as session:
        session["cart"] = [{"item_id": "archived", "quantity": 2}]
    assert LATER in client.get(url).text
    assert client.post(url, data=review(shop, "move", target=LATER)).status_code == 200
    assert not square.refunds
    with client.session_transaction() as session:
        assert session["cart"] == [{"item_id": "archived", "quantity": 2}]


def test_cannot_remove_same_item_twice_or_replay_after_restart(shop):
    client, square, url, fields = shop
    data = review(shop, "remove", remove=["a"])
    assert client.post(url, data=data).status_code == 200
    fields["version"] = str(square.order["version"])
    assert (
        client.post(url, data={**fields, "action": "remove", "remove": "a"}).status_code
        == 409
    )
    app = create_app(
        {
            **client.application.config,
            "SQUARE_HTTP_TRANSPORT": httpx.MockTransport(square),
        }
    )
    other = app.test_client()
    for name in ("session", "mari_orders"):
        other.set_cookie(name, client.get_cookie(name).value)
    assert other.post(url, data=data).status_code == 409
    assert len(square.refunds) == 1


def test_competing_reviews_only_one_wins(shop):
    client, square, url, _ = shop
    forms = [review(shop, "remove", remove=[uid]) for uid in ("a", "b")]

    def submit(form):
        other = client.application.test_client()
        for name in ("mari_orders", "session"):
            other.set_cookie(name, client.get_cookie(name).value)
        return other.post(url, data=form).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, forms)) == [200, 409]
    assert len(square.refunds) == 1
    assert counts(client) == {AT.isoformat(): 2}


@pytest.mark.parametrize("problem", ["failed", "different", "disabled", "pending"])
def test_no_access_grant_without_matching_paid_checkout(problem):
    client, square = setup()
    if problem == "different":
        square.order["reference_id"] = "PMOC-other"
    if problem == "disabled":
        client.application.config["ORDER_CHANGES_ENABLED"] = False
    if problem in ("failed", "pending"):
        square.payment["status"] = problem.upper()
    result = client.get("/checkout/complete?attempt=abc")
    assert (
        "Manage order" not in result.text and client.get_cookie("mari_orders") is None
    )
    assert not square.writes
