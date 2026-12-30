"""Activities become transactions on the right accounts. Made-up fixtures only (D3)."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from securo_wise.activity import parse
from securo_wise.errors import WiseError
from securo_wise.mapping import NEEDS_REVIEW_TAG, OWN_BALANCES_PREFIX, Balances, transactions
from securo_wise.plugin import Wise
from tests.fake_wise import FakeWise, load

CONTEXT = SimpleNamespace(secrets={"token": "0000-fake-token"}, config={}, securo={})
EDGE = load("edge_cases.json")


def sync(routes: dict | None = None, context: SimpleNamespace = CONTEXT, **kwargs) -> dict:
    return Wise(http=FakeWise(routes), **kwargs).sync({"state": {}}, context)["data"]


def by_account(data: dict) -> dict[str, dict[str, tuple]]:
    return {
        a["external_id"]: {t["external_id"]: (t["type"], t["amount"], t["currency"], t["date"], t["status"])
                           for t in a["transactions"]}
        for a in data["accounts"]
    }


def test_each_activity_lands_once_on_its_balance_with_what_the_balance_moved():
    accounts = by_account(sync())
    assert accounts["wise:10000001:50000012"] == {
        "wise:10000001:activity-0001": ("debit", "1204.85", "USD", "2026-10-20", "posted"),  # sent, fee included
        "wise:10000001:activity-0002": ("credit", "1600", "USD", "2026-10-19", "posted"),
    }
    assert accounts["wise:10000002:50000021"] == {
        "wise:10000002:activity-0003": ("debit", "42.9", "USD", "2026-11-10", "posted"),  # card payment
        "wise:10000002:activity-0004": ("credit", "3250", "USD", "2026-11-03", "posted"),
        "wise:10000002:activity-0005": ("debit", "1600", "USD", "2026-10-19", "posted"),
        "wise:10000002:activity-0006": ("debit", "505.12", "USD", "2026-08-12", "posted"),  # USD -> BRL send
    }
    assert accounts["wise:10000002:50000022"] == {
        "wise:10000002:activity-0007": ("debit", "120", "BRL", "2026-06-05", "posted"),  # account details fee
        "wise:10000002:activity-0008": ("credit", "500", "BRL", "2026-08-01", "posted"),
    }
    assert accounts["wise:10000001:50000011"] == accounts["wise:10000002:50000023"] == {}  # fetched, none


def test_the_transactions_add_up_to_each_balance():
    # What held on the real account (docs/wise-api.md), held by the fixture too.
    data = sync()
    for account in data["accounts"]:
        total = sum(Decimal(t["amount"]) * (1 if t["type"] == "credit" else -1) for t in account["transactions"])
        assert total == Decimal(account["balance"]), account["name"]


def test_a_transaction_names_its_payee_and_where_it_came_from():
    data = sync()
    card = next(t for a in data["accounts"] for t in a["transactions"] if t["external_id"].endswith("activity-0003"))
    assert (card["description"], card["payee"], card["provider_category"]) == ("Example Coffee", "Example Coffee", "CARD_PAYMENT")
    assert card["raw_data"] == {"activity_type": "CARD_PAYMENT", "resource_type": "CARD_TRANSACTION"}


def _edge(index: int) -> list[tuple[str, tuple]]:
    return _edge_item(EDGE["activities"][index])


def _edge_item(item: dict) -> list[tuple[str, tuple]]:
    lookup = Balances(10000001, EDGE["balances"])
    return [(account, (t["external_id"], t["type"], t["amount"], t["currency"], t["description"], t["payee"]))
            for account, t in transactions(parse(item), lookup)]


def test_money_into_a_jar_leaves_the_currency_balance_and_reaches_the_jar():
    assert _edge(0) == [
        ("wise:10000001:51000001", ("wise:10000001:edge-0001", "debit", "40", "EUR", "Wise: moved EUR balance to Holiday Jar", None)),
        ("wise:10000001:51000004", ("wise:10000001:edge-0001:in", "credit", "40", "EUR", "Wise: moved EUR balance to Holiday Jar", None)),
    ]


def test_money_out_of_a_jar_goes_back_to_the_currency_balance():
    assert _edge(1) == [
        ("wise:10000001:51000004", ("wise:10000001:edge-0002", "debit", "15", "EUR", "Wise: moved Holiday Jar to EUR balance", None)),
        ("wise:10000001:51000001", ("wise:10000001:edge-0002:in", "credit", "15", "EUR", "Wise: moved Holiday Jar to EUR balance", None)),
    ]


def test_a_conversion_leaves_one_currency_and_arrives_in_the_other():
    assert _edge(2) == [
        ("wise:10000001:51000001", ("wise:10000001:edge-0003", "debit", "50", "EUR", "Wise: converted EUR to USD", None)),
        ("wise:10000001:51000002", ("wise:10000001:edge-0003:in", "credit", "54.62", "USD", "Wise: converted EUR to USD", None)),
    ]
    assert _edge(3)[0][0] == "wise:10000001:51000003" and _edge(3)[1][0] == "wise:10000001:51000001"  # GBP -> EUR


def test_unpaid_and_cancelled_transfers_move_no_money():
    assert _edge(4) == _edge(5) == _edge(6) == []


def test_a_large_send_keeps_every_digit():
    (_, record), = _edge(7)
    assert record[1:4] == ("debit", "1250412.8", "GBP")


def _deposit(**overrides) -> dict:
    return {"id": "deposit-1", "type": "BALANCE_DEPOSIT", "resource": {"type": "TRANSFER", "id": "91000009"},
            "title": "To <strong>EUR</strong>", "description": "Added", "primaryAmount": "<positive>+ 100 EUR</positive>",
            "secondaryAmount": "612.34 BRL", "status": "COMPLETED", "createdOn": "2026-11-18T21:40:00.000Z", **overrides}


def test_a_deposit_paid_in_another_currency_is_one_credit_for_what_was_added():
    # The profile has no BRL balance: what was paid came from outside Wise and needs none.
    (account, record), = transactions(parse(_deposit()), Balances(10000001, EDGE["balances"]))
    assert account == "wise:10000001:51000001"
    assert (record["type"], record["amount"], record["currency"], record["status"]) == ("credit", "100", "EUR", "posted")
    assert (record["raw_data"]["paid_amount"], record["raw_data"]["paid_currency"]) == ("612.34", "BRL")


def test_a_deposit_paid_in_a_currency_the_profile_holds_leaves_that_balance_alone():
    lookup = Balances(10000001, EDGE["balances"])
    (account, record), = transactions(parse(_deposit(secondaryAmount="85.10 GBP")), lookup)
    assert (account, record["type"], record["amount"], record["currency"]) == ("wise:10000001:51000001", "credit", "100", "EUR")


def test_a_deposit_wise_hasnt_received_or_cancelled_follows_its_status():
    lookup = Balances(10000001, EDGE["balances"])
    (_, record), = transactions(parse(_deposit(status="IN_PROGRESS")), lookup)
    assert record["status"] == "pending"
    assert transactions(parse(_deposit(status="CANCELLED")), lookup) == []


def test_a_deposit_paid_in_another_currency_doesnt_stop_the_rest_of_the_sync():
    routes = load()
    feed = routes["/v1/profiles/10000002/activities?size=100"]["activities"]
    before = by_account(sync())
    feed.insert(0, _deposit())
    after = by_account(sync(routes))
    assert after["wise:10000002:50000023"] == {"wise:10000002:deposit-1": ("credit", "100", "EUR", "2026-11-18", "posted")}
    assert {k: v for k, v in after.items() if k != "wise:10000002:50000023"} == {
        k: v for k, v in before.items() if k != "wise:10000002:50000023"}


def test_a_move_between_balances_it_cant_tell_apart_fails():
    two_jars = EDGE["balances"] + [{**EDGE["balances"][3], "id": 51000005, "name": "Car"}]
    with pytest.raises(WiseError, match="can't tell which one it came from"):
        transactions(parse(EDGE["activities"][1]), Balances(10000001, two_jars))
    jar_named_like_a_currency = EDGE["balances"][:3] + [{**EDGE["balances"][3], "name": "EUR"}]
    with pytest.raises(WiseError, match="can't tell apart"):
        transactions(parse(EDGE["activities"][1]), Balances(10000001, jar_named_like_a_currency))


def test_an_activity_in_a_currency_without_a_balance_fails():
    item = {**EDGE["activities"][7], "primaryAmount": "10 JPY", "secondaryAmount": ""}
    with pytest.raises(WiseError, match="no JPY balance"):
        transactions(parse(item), Balances(10000001, EDGE["balances"]))


def _paged_routes() -> dict:
    routes = load()
    feed = routes.pop("/v1/profiles/10000002/activities?size=100")["activities"]
    routes["/v1/profiles/10000002/activities?size=100"] = {"cursor": "page-2", "activities": feed[:4]}
    # The second page repeats the first page's last item, as a moving feed can.
    routes["/v1/profiles/10000002/activities?size=100&nextCursor=page-2"] = {"cursor": None, "activities": feed[3:]}
    return routes


def test_the_feed_is_read_to_its_last_page_and_a_repeated_item_counts_once():
    paged, whole = by_account(sync(_paged_routes())), by_account(sync())
    assert paged == whole


def test_running_out_of_time_keeps_what_was_read():
    now = [0.0]
    fake = FakeWise(_paged_routes())

    def http(url, headers, timeout):
        answer = fake(url, headers, timeout)
        if "/10000002/activities" in url and "nextCursor" not in url:
            now[0] = 100.0  # the deadline passes while the first business page arrives
        return answer

    data = Wise(http=http, clock=lambda: now[0]).sync({"state": {}}, CONTEXT)["data"]
    accounts = by_account(data)
    assert "wise:10000002:activity-0003" in accounts["wise:10000002:50000021"]  # from the first page
    assert "wise:10000002:activity-0008" not in accounts["wise:10000002:50000022"]  # on the page never read
    assert not any("nextCursor" in r for r in fake.requests)


def test_only_moves_between_own_balances_get_the_prefix_the_transfer_rule_matches():
    descriptions = [t["description"] for a in sync()["accounts"] for t in a["transactions"]]
    assert not any(d.startswith(OWN_BALANCES_PREFIX) for d in descriptions)  # payments, sends, fees: no
    moves = [record["description"] for i in range(4) for _, record in transactions(parse(EDGE["activities"][i]), Balances(1, EDGE["balances"]))]
    assert all(d.startswith(OWN_BALANCES_PREFIX) for d in moves)


def test_the_fee_of_a_same_currency_send_is_noted_but_the_amount_stays_whole():
    data = sync()
    sent = next(t for a in data["accounts"] for t in a["transactions"] if t["external_id"] == "wise:10000001:activity-0001")
    assert (sent["amount"], sent["raw_data"]["fee"]) == ("1204.85", "4.85")
    cross = next(t for a in data["accounts"] for t in a["transactions"] if t["external_id"] == "wise:10000002:activity-0006")
    assert "fee" not in cross["raw_data"]  # USD out, BRL sent: not comparable here


def test_an_auto_conversion_leaves_one_currency_and_arrives_in_the_other():
    # Wise converting to cover a payment: shaped like a conversion (issue #1).
    item = {**EDGE["activities"][2], "id": "edge-auto", "type": "AUTO_CONVERSION", "description": "Auto converted"}
    assert _edge_item(item) == [
        ("wise:10000001:51000001", ("wise:10000001:edge-auto", "debit", "50", "EUR", "Wise: converted EUR to USD", None)),
        ("wise:10000001:51000002", ("wise:10000001:edge-auto:in", "credit", "54.62", "USD", "Wise: converted EUR to USD", None)),
    ]


def test_a_closed_currency_still_takes_its_old_activity():
    # Closing a currency in Wise hides its balance; the plugin asks for hidden
    # balances, so old activity in that currency lands there (issue #1).
    routes = load()
    path = "/v4/profiles/10000002/balances?types=STANDARD,SAVINGS&includeHidden=true"
    hidden = {**routes[path][0], "id": 50000029, "currency": "NZD", "visible": False,
              "amount": {"value": 0, "currency": "NZD"}}
    routes[path] = [*routes[path], hidden]
    feed = routes["/v1/profiles/10000002/activities?size=100"]["activities"]
    spent = {**feed[0], "id": "activity-nzd-1", "primaryAmount": "20 NZD", "secondaryAmount": ""}
    topped = {**EDGE["activities"][2], "id": "activity-nzd-2", "type": "AUTO_CONVERSION",
              "title": "To <strong>NZD</strong>", "primaryAmount": "20 NZD", "secondaryAmount": "11.5 USD"}
    routes["/v1/profiles/10000002/activities?size=100"] = {**routes["/v1/profiles/10000002/activities?size=100"],
                                                          "activities": [*feed, spent, topped]}
    accounts = by_account(sync(routes))
    nzd = accounts["wise:10000002:50000029"]
    assert sorted(v[:3] for v in nzd.values()) == [("credit", "20", "NZD"), ("debit", "20", "NZD")]
    assert accounts["wise:10000002:50000021"]["wise:10000002:activity-nzd-2"][:3] == ("debit", "11.5", "USD")


def _with_split_payment(**changes) -> dict:
    """The business feed plus a 20 EUR card payment Wise funded from USD and EUR (issue #3)."""
    routes = load()
    path = "/v1/profiles/10000002/activities?size=100"
    feed = routes[path]["activities"]
    split = {**feed[0], "id": "activity-split", "resource": {"type": "CARD_TRANSACTION", "id": "80000009"},
             "title": "<strong>Example Shop</strong>", "primaryAmount": "20 EUR", "secondaryAmount": "USD, EUR",
             **changes}
    routes[path] = {**routes[path], "activities": [split, *feed]}
    return routes


def test_a_payment_from_several_balances_is_a_note_for_0_and_the_rest_still_syncs():
    data = sync(_with_split_payment())
    assert by_account(data) == {**by_account(sync()), "wise:10000002:50000023": {
        **by_account(sync())["wise:10000002:50000023"],
        "wise:10000002:activity-split": ("debit", "0", "EUR", "2026-11-10", "posted"),
    }}
    note = next(t for a in data["accounts"] for t in a["transactions"] if t["external_id"].endswith("activity-split"))
    assert (note["description"], note["payee"]) == ("Example Shop", "Example Shop")  # as Wise names it
    assert note["notes"] == (
        "Wise paid this 20 EUR from your USD and EUR balances and doesn't say how much came from each. "
        "Add each part by hand on its Wise balance; this row stays at 0. #wise-needs-review"
    )
    assert re.findall(r"#[\wÀ-ž-]+", note["notes"]) == [NEEDS_REVIEW_TAG]  # how Securo reads tags from notes
    assert note["raw_data"] == {"activity_type": "CARD_PAYMENT", "resource_type": "CARD_TRANSACTION",
                                "amount": "20", "currency": "EUR", "paid_from": ["USD", "EUR"]}


def test_a_note_goes_on_a_balance_it_was_paid_from_when_the_payment_currency_has_none():
    data = by_account(sync(_with_split_payment(primaryAmount="20 NZD", secondaryAmount="USD, NZD")))
    assert data["wise:10000002:50000021"]["wise:10000002:activity-split"][:3] == ("debit", "0", "USD")


def test_a_payment_from_several_balances_the_profile_lacks_fails():
    with pytest.raises(WiseError, match="no NZD balance"):
        sync(_with_split_payment(primaryAmount="20 NZD", secondaryAmount="JPY, NZD"))


def _split_note(data: dict) -> dict:
    return next(t for a in data["accounts"] for t in a["transactions"] if t["external_id"].endswith("activity-split"))


def test_a_pending_payment_from_several_balances_says_to_wait_and_its_cancel_says_there_is_nothing_to_add():
    now = lambda: datetime(2026, 11, 20, tzinfo=timezone.utc)  # the payment is inside the re-read window
    plugin = Wise(http=FakeWise(_with_split_payment(status="IN_PROGRESS")), now=now)
    first = plugin.sync({"state": {}}, CONTEXT)
    pending = _split_note(first["data"])
    assert pending["status"] == "pending"
    # It may still be cancelled: parts added now would stay behind as spending.
    assert pending["notes"] == (
        "Wise is paying this 20 EUR from your USD and EUR balances and doesn't say how much comes from each. "
        "Once Wise completes it, add each part by hand on its Wise balance; this row stays at 0. #wise-needs-review"
    )
    cancelled = Wise(http=FakeWise(_with_split_payment(status="CANCELLED")), now=now)
    note = _split_note(cancelled.sync({"state": first["state"]}, CONTEXT)["data"])
    assert (note["amount"], note["status"]) == ("0", "posted") and note["description"].endswith("(cancelled)")
    # Securo replaces the plugin's own notes with these, and keeps the category the row already has.
    assert note["notes"] == "Wise cancelled this payment, so there's nothing to add by hand."


def test_a_split_payment_cancelled_without_its_currencies_still_says_there_is_nothing_to_add():
    # The cancelled item may no longer name the balances: the pending state remembers.
    now = lambda: datetime(2026, 11, 20, tzinfo=timezone.utc)
    first = Wise(http=FakeWise(_with_split_payment(status="IN_PROGRESS")), now=now).sync({"state": {}}, CONTEXT)
    assert first["state"]["pending"]["wise:10000002:activity-split"][-1] == "review"
    second = Wise(http=FakeWise(_with_split_payment(status="CANCELLED", secondaryAmount="")), now=now).sync(
        {"state": first["state"]}, CONTEXT)
    assert _split_note(second["data"])["notes"] == "Wise cancelled this payment, so there's nothing to add by hand."


def test_a_cancelled_payment_sent_as_pending_without_a_split_gets_no_notes():
    now = lambda: datetime(2026, 11, 20, tzinfo=timezone.utc)
    first = Wise(http=FakeWise(_with_split_payment(status="IN_PROGRESS", secondaryAmount="")), now=now).sync({"state": {}}, CONTEXT)
    second = Wise(http=FakeWise(_with_split_payment(status="CANCELLED", secondaryAmount="")), now=now).sync(
        {"state": first["state"]}, CONTEXT)
    assert "notes" not in _split_note(second["data"])


def test_money_returned_to_several_balances_is_a_credit_worded_as_a_return():
    data = sync(_with_split_payment(primaryAmount="<positive>+ 20 EUR</positive>",
                                    secondaryAmount="<positive>USD, EUR</positive>"))
    note = _split_note(data)
    assert (note["type"], note["amount"], note["currency"]) == ("credit", "0", "EUR")
    assert note["notes"] == (
        "Wise returned this 20 EUR to your USD and EUR balances and doesn't say how much went to each. "
        "Add each part by hand on its Wise balance; this row stays at 0. #wise-needs-review"
    )


def test_money_on_its_way_back_to_several_balances_says_to_wait():
    note = _split_note(sync(_with_split_payment(primaryAmount="<positive>+ 20 EUR</positive>", status="IN_PROGRESS",
                                                secondaryAmount="<positive>USD, EUR</positive>")))
    assert note["notes"] == (
        "Wise is returning this 20 EUR to your USD and EUR balances and doesn't say how much goes to each. "
        "Once Wise completes it, add each part by hand on its Wise balance; this row stays at 0. #wise-needs-review"
    )


def test_three_balances_read_as_a_list():
    note = _split_note(sync(_with_split_payment(secondaryAmount="USD, BRL, EUR")))
    assert note["notes"].startswith("Wise paid this 20 EUR from your USD, BRL and EUR balances ")
    assert note["raw_data"]["paid_from"] == ["USD", "BRL", "EUR"]


def _context(zone_name: str) -> SimpleNamespace:
    return SimpleNamespace(secrets=CONTEXT.secrets, config={}, securo={"timezone": zone_name})


def _dates(data: dict) -> dict[str, str]:
    return {t["external_id"]: t["date"] for a in data["accounts"] for t in a["transactions"]}


def test_transactions_are_dated_in_the_workspace_s_timezone():
    utc = _dates(sync())
    tokyo = _dates(sync(context=_context("Asia/Tokyo")))
    assert utc["wise:10000002:activity-0003"] == "2026-11-10"  # 16:00 UTC
    assert tokyo["wise:10000002:activity-0003"] == "2026-11-11"  # 01:00 in Tokyo
    assert utc.keys() == tokyo.keys()


@pytest.mark.parametrize("zone_name", ["", "Not/A_Zone", "../etc/passwd", "UTC"])
def test_a_missing_or_unknown_timezone_dates_in_utc(zone_name):
    assert _dates(sync(context=_context(zone_name))) == _dates(sync())
