"""Sends paid from outside Wise (Pix, a bank transfer) pass through the balance: in and out (D17). Made up (D3)."""
from __future__ import annotations

import copy
import json
from decimal import Decimal

import pytest

from securo_wise.client import Response
from securo_wise.errors import NeedsAuth, RateLimited, WiseError
from securo_wise.mapping import NEEDS_REVIEW_TAG
from tests.fake_wise import FakeWise, load
from tests.test_sync_state import BUSINESS_FEED, LATER, ids, run

PAYMENTS = "/2026Q4/transfers/{}/payments"
SEND = {"id": "send-1", "type": "TRANSFER", "resource": {"type": "TRANSFER", "id": "90000077"},
        "title": "<strong>Example Host</strong>", "description": "Sent", "primaryAmount": "50 EUR", "secondaryAmount": "306.40 BRL",
        "status": "COMPLETED", "createdOn": "2026-11-12T10:00:00.000Z", "updatedOn": "2026-11-12T10:00:00.000Z"}
SENT = "wise:10000002:send-1"
ARRIVED = SENT + ":in"
LOOKUP = PAYMENTS.format(90000077)


def routes(*methods: str, status: str = "COMPLETED") -> dict:
    made = load()
    made[BUSINESS_FEED]["activities"].insert(0, {**SEND, "status": status})
    made[LOOKUP] = [{"id": n, "method": m, "amount": 306.4, "currency": "BRL"} for n, m in enumerate(methods)]
    return made


def rows(data: dict) -> dict[str, dict]:
    return {t["external_id"]: t for a in data["accounts"] for t in a["transactions"]}


def moved(row: dict) -> tuple:
    return row["type"], row["amount"], row["currency"], row["date"], row["status"]


@pytest.mark.parametrize(("method", "words"), [
    ("PIX", "pix"), ("BANK_TRANSFER", "bank transfer"), ("CARD", "card"),
    ("DEBIT_CARD", "debit card"), ("CREDIT_CARD", "credit card"),
])
def test_a_send_paid_from_outside_wise_arrives_and_leaves(method, words):
    _, data, _ = run(routes(method))
    arrived, sent = rows(data)[ARRIVED], rows(data)[SENT]
    assert moved(arrived) == ("credit", "306.4", "BRL", "2026-11-12", "posted")
    assert moved(sent) == ("debit", "306.4", "BRL", "2026-11-12", "posted")
    # The prefix files the arrival under Transfers (D8); the send keeps who got the money.
    assert (arrived["description"], arrived["payee"]) == (f"Wise: added by {words}", None)
    assert "Example Host" not in json.dumps(arrived)
    assert (sent["description"], sent["payee"]) == ("Example Host", "Example Host")
    assert arrived["raw_data"]["paid_by"] == sent["raw_data"]["paid_by"] == method


def test_the_balance_still_adds_up_with_a_send_paid_from_outside():
    _, data, _ = run(routes("PIX"))
    for account in data["accounts"]:
        total = sum(Decimal(t["amount"]) * (1 if t["type"] == "credit" else -1) for t in account["transactions"])
        assert total == Decimal(account["balance"]), account["name"]


def test_a_send_paid_from_a_balance_is_still_one_debit_on_it():
    _, data, _ = run(routes("BALANCE"))
    assert moved(rows(data)[SENT]) == ("debit", "306.4", "BRL", "2026-11-12", "posted")
    assert ARRIVED not in rows(data) and "paid_by" not in rows(data)[SENT]["raw_data"]


@pytest.mark.parametrize("method", ["PIX", "BANK_TRANSFER"])
def test_mixed_funding_credits_only_the_outside_share_even_after_a_restart(method):
    made = routes("BALANCE", method)
    made[LOOKUP][0]["amount"], made[LOOKUP][1]["amount"] = 100, 206.40
    state, data, _ = run(made)
    arrived, sent = rows(data)[ARRIVED], rows(data)[SENT]
    assert moved(arrived)[:3] == ("credit", "206.4", "BRL")
    assert moved(sent)[:3] == ("debit", "306.4", "BRL")
    assert Decimal(sent["amount"]) - Decimal(arrived["amount"]) == Decimal("100")
    assert arrived["raw_data"]["paid_by"] == method
    assert "Example Host" not in json.dumps(arrived)
    _, again, fake = run(made, json.loads(json.dumps(state)), now=LATER)
    assert LOOKUP not in fake.requests
    assert [rows(again)[i] for i in (SENT, ARRIVED)] == [sent, arrived]


def test_several_external_payments_make_one_credit_and_the_fee_is_counted_once():
    made = routes("PIX", "BANK_TRANSFER", "PIX")
    made[BUSINESS_FEED]["activities"][0]["primaryAmount"] = "300 BRL"
    for payment, amount in zip(made[LOOKUP], [0.1, 0.2, 306.1]):
        payment["amount"] = amount
    _, data, _ = run(made)
    arrived, sent = rows(data)[ARRIVED], rows(data)[SENT]
    assert arrived["amount"] == sent["amount"] == "306.4"
    assert arrived["description"] == "Wise: added by bank transfer and pix"
    assert sent["raw_data"]["fee"] == "6.4" and "fee" not in arrived["raw_data"]


@pytest.mark.parametrize(("primary", "outside"), [("300 BRL", 200), ("307 BRL", 206.4)])
def test_a_missing_or_negative_fee_is_not_assigned_to_either_payer(primary, outside):
    made = routes("BALANCE", "PIX")
    made[BUSINESS_FEED]["activities"][0]["primaryAmount"] = primary
    made[LOOKUP][0]["amount"], made[LOOKUP][1]["amount"] = 100, outside
    state, data, _ = run(made)
    assert "90000077" not in state["paid_by"] and ARRIVED not in rows(data)
    assert rows(data)[SENT]["amount"] == "0" and NEEDS_REVIEW_TAG in rows(data)[SENT]["notes"]


def test_outside_parts_that_add_up_to_more_than_the_send_are_flagged():
    made = routes("BALANCE", "PIX")
    made[BUSINESS_FEED]["activities"][0]["secondaryAmount"] = "100 BRL"
    made[LOOKUP][0]["amount"], made[LOOKUP][1]["amount"] = 60, 50
    state, data, _ = run(made)
    assert rows(data)[SENT]["amount"] == "0" and NEEDS_REVIEW_TAG in rows(data)[SENT]["notes"]
    assert ARRIVED not in rows(data) and "90000077" not in state["paid_by"]


@pytest.mark.parametrize(("change", "methods"), [
    ({"amount": 306.39}, ("BALANCE",)), ({"amount": 306.41}, ("BALANCE",)), ({"currency": "EUR"}, ("BALANCE",)),
    ({"amount": None}, ("BALANCE",)), ({"amount": 100, "currency": "USD"}, ("BALANCE", "BALANCE")),
])
def test_a_send_paid_only_from_the_balance_keeps_its_full_debit_when_the_details_dont_add_up(change, methods):
    # Nothing came from outside, so no credit is in doubt. It isn't remembered: the next sync asks again.
    made = routes(*methods)
    made[LOOKUP][0].update(change)
    state, data, _ = run(made)
    assert moved(rows(data)[SENT]) == ("debit", "306.4", "BRL", "2026-11-12", "posted")
    assert ARRIVED not in rows(data) and "notes" not in rows(data)[SENT]
    assert "90000077" not in state["paid_by"]
    _, _, fake = run(made, state, now=LATER)
    assert LOOKUP in fake.requests


@pytest.mark.parametrize("methods", [("BALANCE",), ()])
def test_a_total_below_what_was_sent_is_only_doubtful_for_an_outside_part(methods):
    made = routes(*methods)
    made[BUSINESS_FEED]["activities"][0]["primaryAmount"] = "307 BRL"
    state, data, _ = run(made)
    assert rows(data)[SENT]["amount"] == "306.4" and ARRIVED not in rows(data)
    assert "90000077" not in state["paid_by"]


def test_an_empty_response_is_not_remembered_even_for_a_posted_send():
    state, data, _ = run(routes())
    assert rows(data)[SENT]["amount"] == "306.4" and ARRIVED not in rows(data)
    _, again, fake = run(routes("PIX"), state, now=LATER)
    assert LOOKUP in fake.requests and ARRIVED in rows(again)


def test_a_send_paid_from_outside_in_a_currency_the_profile_never_held_is_left_out():
    made = routes("CARD")
    made[BUSINESS_FEED]["activities"][0]["secondaryAmount"] = "45.10 GBP"
    made[LOOKUP][0].update(amount=45.1, currency="GBP")
    _, data, _ = run(made)
    _, without, _ = run(load())
    assert data == without


@pytest.mark.parametrize(("method", "amount"), [("PIX", 44), ("OPEN_BANKING", 45.10)])
def test_unverified_non_balance_send_without_a_source_balance_is_skipped_and_retried(method, amount):
    made = routes(method)
    made[BUSINESS_FEED]["activities"][0]["secondaryAmount"] = "45.10 GBP"
    made[LOOKUP][0].update(amount=amount, currency="GBP")
    state, data, _ = run(made)
    assert data == run(load())[1]  # the rest of the sync still lands on the right accounts
    assert "90000077" not in state["paid_by"]
    _, again, fake = run(made, state, now=LATER)
    assert LOOKUP in fake.requests and SENT not in rows(again) and ARRIVED not in rows(again)


@pytest.mark.parametrize("methods", [("BALANCE",), ("OPEN_BANKING", "BALANCE")])
def test_a_conflicting_balance_payment_is_not_silently_dropped(methods):
    made = routes(*methods)
    made[BUSINESS_FEED]["activities"][0]["secondaryAmount"] = "45.10 GBP"
    for part in made[LOOKUP]:
        part.update(amount=22, currency="GBP")
    with pytest.raises(WiseError, match="no GBP balance"):
        run(made)


@pytest.mark.parametrize(("activity_status", "status", "headers"), [
    ("COMPLETED", 403, {}), ("COMPLETED", 404, {}), ("COMPLETED", 403, {"x-2fa-approval": "made-up"}),
    ("IN_PROGRESS", 403, {}), ("IN_PROGRESS", 404, {}), ("IN_PROGRESS", 403, {"x-2fa-approval": "made-up"}),
])
def test_a_hidden_payment_is_retried_instead_of_being_cached_as_balance(activity_status, status, headers):
    made = routes(status=activity_status)
    fake = FakeWise(made)

    def http(url, sent, timeout):
        return Response(status, headers, b"{}") if url.endswith("/payments") else fake(url, sent, timeout)

    state, data, _ = run(made, http=http)
    assert rows(data)[SENT]["amount"] == "306.4" and ARRIVED not in rows(data)
    assert state["paid_by"] == {}
    _, second, fake = run(routes("PIX"), state, now=LATER)
    assert LOOKUP in fake.requests and rows(second)[ARRIVED]["amount"] == "306.4"


@pytest.mark.parametrize("trouble", [500, 503, 400, TimeoutError(), ConnectionResetError(), b"<html>"], ids=repr)
@pytest.mark.parametrize("activity_status", ["COMPLETED", "IN_PROGRESS"])
def test_a_failed_lookup_keeps_the_debit_and_the_rest_of_the_sync(activity_status, trouble):
    fake = FakeWise(routes(status=activity_status))

    def http(url, sent, timeout):
        if not url.endswith(LOOKUP):
            return fake(url, sent, timeout)
        if isinstance(trouble, Exception):
            raise trouble
        return Response(200, {}, trouble) if isinstance(trouble, bytes) else Response(trouble, {}, b"{}")

    state, data, _ = run({}, http=http)
    assert rows(data)[SENT]["amount"] == "306.4" and "notes" not in rows(data)[SENT]
    assert ids(data) == ids(run(load())[1]) | {SENT}  # everything else still arrives
    assert "90000077" not in state["paid_by"] and len(state["paid_by"]) == 3  # the other answers are kept
    _, second, fake = run(routes("PIX"), state, now=LATER)
    assert LOOKUP in fake.requests and rows(second)[ARRIVED]["amount"] == "306.4"


@pytest.mark.parametrize("bad", [
    {"something": "else"}, [None], [{}], [{"method": "PIX", "currency": "BRL"}],
    [{"method": "PIX", "currency": "EUR", "amount": 306.4}],
    [{"method": "PIX", "currency": "BRL", "amount": 306.39}],
    [{"method": "FUTURE_METHOD", "currency": "BRL", "amount": 306.4}],
    [{"id": 1, "method": "PIX", "currency": "BRL", "amount": 153.2}] * 2,
    [{"method": "BALANCE", "currency": "BRL", "amount": 100}, {"method": "PIX", "currency": "USD", "amount": 206.4}],
])
def test_unreconciled_payments_are_flagged_at_zero_then_retried(bad):
    made = routes()
    made[LOOKUP] = bad
    state, data, _ = run(made)
    record = rows(data)[SENT]
    assert ARRIVED not in rows(data) and record["amount"] == "0"
    assert NEEDS_REVIEW_TAG in record["notes"] and "306" not in record["notes"]
    assert ids(data) == ids(run(load())[1]) | {SENT}
    _, again, fake = run(routes("PIX"), state, now=LATER)
    assert LOOKUP in fake.requests and "notes" not in rows(again)[SENT]
    assert rows(again)[SENT]["amount"] == rows(again)[ARRIVED]["amount"] == "306.4"


@pytest.mark.parametrize("bad", [True, 0, -1, None, "306.4", float("nan"), float("inf")])
def test_a_bad_part_cannot_be_hidden_in_a_mixed_payment(bad):
    made = routes("PIX", "BALANCE")
    made[LOOKUP][0]["amount"] = bad
    if isinstance(bad, int):
        made[LOOKUP][1]["amount"] = 306.4 - bad
    _, data, _ = run(made)
    assert rows(data)[SENT]["amount"] == "0" and ARRIVED not in rows(data)


def test_an_auth_failure_on_the_optional_lookup_is_still_an_auth_failure():
    made = routes()
    made[LOOKUP] = {"_status": 401}
    with pytest.raises(NeedsAuth):
        run(made)


def test_a_change_to_the_feed_amount_invalidates_a_verified_answer():
    state, _, _ = run(routes("PIX"))
    made = routes("BALANCE")
    made[BUSINESS_FEED]["activities"][0]["secondaryAmount"] = "250 BRL"
    made[LOOKUP][0]["amount"] = 250
    _, data, fake = run(made, state, now=LATER)
    assert LOOKUP in fake.requests and rows(data)[ARRIVED]["amount"] == "0"
    assert rows(data)[SENT]["amount"] == "250"


@pytest.mark.parametrize("partial", ["NaN", "0", "306.4", "10.123456789", "unknown", 200])
def test_invalid_partial_amounts_in_the_cache_force_a_lookup(partial):
    state, _, _ = run(routes("PIX"))
    state["paid_by"]["90000077"]["partial"] = partial
    _, data, fake = run(routes("PIX"), state, now=LATER)
    assert LOOKUP in fake.requests and rows(data)[ARRIVED]["amount"] == "306.4"


def test_only_sends_are_looked_up_and_each_once():
    state, _, fake = run(routes("PIX"))
    asked = [r for r in fake.requests if r.endswith("/payments")]
    assert sorted(asked) == sorted(set(asked))
    feeds = [a for key in load() if "/activities" in key for a in load()[key]["activities"]] + [SEND]
    assert set(asked) == {PAYMENTS.format(a["resource"]["id"]) for a in feeds
                          if a["type"] == "TRANSFER" and not a["primaryAmount"].startswith("<positive>")}
    _, data, again = run(routes("PIX"), state, now=LATER)
    assert PAYMENTS.format(90000077) not in again.requests  # remembered
    assert {SENT, ARRIVED} <= ids(data)


def test_a_payment_wise_hasnt_recorded_yet_is_asked_for_again():
    state, data, _ = run(routes(status="IN_PROGRESS"))
    assert rows(data)[SENT]["status"] == "pending" and ARRIVED not in rows(data)
    state, data, _ = run(routes("PIX"), state, now=LATER)
    assert rows(data)[SENT]["status"] == rows(data)[ARRIVED]["status"] == "posted"
    assert state["pending"] == {}


def test_a_pending_send_paid_from_outside_that_wise_cancels_is_zeroed_on_both_sides():
    made = routes("PIX", "BALANCE", status="IN_PROGRESS")
    made[LOOKUP][0]["amount"], made[LOOKUP][1]["amount"] = 206.4, 100
    state, data, _ = run(made)
    assert rows(data)[SENT]["status"] == rows(data)[ARRIVED]["status"] == "pending"
    assert "Example Host" not in str(state["pending"][ARRIVED])
    state, data, _ = run(routes("PIX", status="CANCELLED"), state, now=LATER)
    assert [(rows(data)[i]["amount"], rows(data)[i]["status"]) for i in (SENT, ARRIVED)] == [("0", "posted")] * 2
    assert "Example Host" not in json.dumps(rows(data)[ARRIVED])
    assert rows(data)[ARRIVED]["payee"] is None
    assert state["pending"] == {}


def test_settlement_can_change_the_method_and_clear_an_earlier_pending_credit():
    state, _, _ = run(routes("PIX", status="IN_PROGRESS"))
    state, second, fake = run(routes("BALANCE"), state, now=LATER)
    assert LOOKUP in fake.requests and state["pending"] == {}
    assert moved(rows(second)[ARRIVED]) == ("credit", "0", "BRL", "2026-11-12", "posted")
    assert rows(second)[SENT]["amount"] == "306.4"
    assert "Example Host" not in json.dumps(rows(second)[ARRIVED])
    _, third, _ = run(routes("BALANCE"), state, now=LATER)
    assert ARRIVED not in rows(third)


def test_what_is_remembered_stays_within_the_window_later_syncs_read():
    state, _, _ = run(routes("PIX"))
    assert len(state["paid_by"]) == 4
    assert "Example Host" not in json.dumps(state) and "306.4" not in json.dumps(state)
    made = routes("PIX")
    made[BUSINESS_FEED]["activities"].pop(0)
    state, _, _ = run(made, state, now=LATER)
    assert len(state["paid_by"]) == 2
    _, _, fake = run(routes("PIX"), state, now=LATER)
    assert LOOKUP in fake.requests


def test_rate_limit_on_first_lookup_reaches_securo():
    made = routes("PIX")
    made[PAYMENTS.format(90000004)] = {"_status": 429}
    with pytest.raises(RateLimited):
        run(made)


def test_replaying_already_cached_sends_is_not_progress_on_a_rate_limit():
    made = routes("PIX")
    made[LOOKUP] = {"_status": 429}
    state, first, _ = run(made)  # the first profile finished and its funding was saved
    assert ids(first) and not any(i.startswith("wise:10000002:") for i in ids(first))
    assert len(state["paid_by"]) == 1
    with pytest.raises(RateLimited):
        run(made, state, now=LATER)
    _, data, fake = run(routes("PIX"), state, now=LATER)
    assert ARRIVED in rows(data) and PAYMENTS.format(90000004) not in fake.requests


def test_rate_limit_fetching_the_next_page_keeps_the_completed_page():
    made = routes("PIX")
    path = BUSINESS_FEED + "&nextCursor=last"
    made[BUSINESS_FEED]["cursor"] = "last"
    made[path] = {"_status": 429}
    state, first, _ = run(made)
    assert ARRIVED in rows(first) and state["profiles"]["10000002"]["cursor"] == "last"
    with pytest.raises(RateLimited):
        run(made, state, now=LATER)
    made[path] = {"activities": []}
    after, _, fake = run(made, state, now=LATER)
    assert path in fake.requests and "since" in after["profiles"]["10000002"]


@pytest.mark.parametrize("trouble", ["time", "rate"])
def test_running_out_among_the_lookups_keeps_the_answers_and_the_page(trouble):
    made = routes("PIX", "BALANCE")
    made[LOOKUP][0]["amount"], made[LOOKUP][1]["amount"] = 206.4, 100
    now, fake, allowed = [0.0], FakeWise(copy.deepcopy(made)), [2]

    def http(url, sent, timeout):
        if url.endswith("/payments"):
            if allowed[0] == 0 and trouble == "rate":
                return Response(429, {}, b"{}")
            allowed[0] -= 1
            if allowed[0] == 0 and trouble == "time":
                now[0] = 1000.0
        return fake(url, sent, timeout)

    state, first, _ = run(made, http=http, clock=lambda: now[0])
    assert "since" not in state["profiles"].get("10000002", {})
    assert len(state["paid_by"]) == 2
    state, second, fake = run(made, state, now=LATER)
    assert "since" in state["profiles"]["10000002"]
    assert PAYMENTS.format(90000077) not in fake.requests
    _, whole, _ = run(made)
    assert ids(first) | ids(second) == ids(whole)
    assert rows(first)[ARRIVED] == rows(second)[ARRIVED] == rows(whole)[ARRIVED]
    assert rows(second)[ARRIVED]["amount"] == "206.4"
