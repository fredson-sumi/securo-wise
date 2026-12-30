"""What a sync tells the person: payments tagged for review, once each (D18). Made up (D3)."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from securo_wise import notices
from securo_wise import plugin as plugin_module
from securo_wise.i18n import LOCALES
from securo_wise.plugin import Wise
from tests.fake_wise import FakeWise, load
from tests.test_paid_outside import LOOKUP, SENT, routes as with_send
from tests.test_plugin import MANIFEST
from tests.test_sync_state import BUSINESS_FEED, CONTEXT, LATER, NOW

SPLIT = "wise:10000002:activity-split"


def with_split(**changes) -> dict:
    """The business feed plus a card payment Wise paid from two balances (D15)."""
    made = load()
    feed = made[BUSINESS_FEED]["activities"]
    feed.insert(0, {**feed[0], "id": "activity-split", "type": "CARD_PAYMENT",
                    "resource": {"type": "CARD_TRANSACTION", "id": "80000009"},
                    "title": "<strong>Example Shop</strong>", "primaryAmount": "20 EUR", "secondaryAmount": "USD, EUR",
                    "status": "COMPLETED", "createdOn": "2026-11-10T16:00:00.000Z", **changes})
    return made


def with_unreconciled_send(status: str = "COMPLETED") -> dict:
    """A send whose payments add up to less than it cost (D17)."""
    made = with_send("BALANCE", "PIX", status=status)
    made[LOOKUP][0]["amount"], made[LOOKUP][1]["amount"] = 100, 50
    return made


def sync(routes: dict, state: dict | None = None, now: datetime = NOW) -> tuple[dict, list[dict]]:
    result = Wise(http=FakeWise(routes), now=lambda: now).sync({"state": state or {}}, CONTEXT)
    return json.loads(json.dumps(result["state"])), result["notifications"]


def test_nothing_to_review_tells_nothing():
    assert sync(load())[1] == []


def test_a_payment_from_several_balances_is_told_with_a_link_to_its_transaction():
    (told,) = sync(with_split())[1]
    assert (told["kind"], told["link"]) == ("needs-review", {"transaction": SPLIT})
    assert told["text"]["en"] == ("Wise paid Example Shop from several balances and doesn't say how much came from each. "
                                  "Add each part by hand on its Wise balance.")
    assert "Example Shop" in told["text"]["pt-BR"]


def test_money_returned_to_several_balances_is_worded_as_a_return():
    (told,) = sync(with_split(primaryAmount="<positive>+ 20 EUR</positive>",
                              secondaryAmount="<positive>USD, EUR</positive>"))[1]
    assert told["text"]["en"].startswith("Wise returned money from Example Shop to several balances ")


def test_a_send_whose_payments_do_not_add_up_is_told():
    (told,) = sync(with_unreconciled_send())[1]
    assert told["link"] == {"transaction": SENT}
    assert told["text"]["en"] == ("Wise's details of how your transfer to Example Host was paid don't add up, "
                                  "so it's recorded as 0. Check it in Wise.")


def test_a_send_that_adds_up_later_is_no_longer_told():
    state, told = sync(with_unreconciled_send())
    assert told
    fixed = with_unreconciled_send()
    fixed[LOOKUP][1]["amount"] = 206.4
    assert sync(fixed, state, LATER)[1] == []


@pytest.mark.parametrize("routes", [with_split(status="IN_PROGRESS"), with_unreconciled_send("IN_PROGRESS")])
def test_a_pending_payment_is_not_told_until_wise_completes_it(routes):
    state, told = sync(routes)
    assert told == [] and state["pending"]
    for item in routes[BUSINESS_FEED]["activities"]:
        item["status"] = "COMPLETED"
    assert len(sync(routes, state, LATER)[1]) == 1


def test_a_pending_payment_wise_cancels_is_never_told():
    state, _ = sync(with_split(status="IN_PROGRESS"))
    assert sync(with_split(status="CANCELLED"), state, LATER)[1] == []


def test_later_syncs_tell_it_under_the_same_key():
    # Securo tells an event once per key; returning it again retries one Securo couldn't store.
    state, first = sync(with_split())
    assert sync(with_split(), state, LATER)[1] == first


def card(id: str, created: str, **changes) -> dict:
    """One more payment from two balances, for `paged` and the tests with many."""
    return {**with_split()[BUSINESS_FEED]["activities"][0], "id": id, "createdOn": created, **changes}


def links(told: list[dict]) -> list[str]:
    return [n["link"].get("transaction", n["key"]).removeprefix("wise:10000002:") for n in told]


def paged(*pages: list[dict]) -> dict:
    """The business feed as these pages, one item list each."""
    made = load()
    made[BUSINESS_FEED] = {"cursor": None, "activities": pages[0]}
    for n, items in enumerate(pages[1:], 1):
        previous = BUSINESS_FEED + (f"&nextCursor=page-{n}" if n > 1 else "")
        made[previous]["cursor"] = f"page-{n + 1}"
        made[BUSINESS_FEED + f"&nextCursor=page-{n + 1}"] = {"cursor": None, "activities": items}
    return made


#: The personal profile was read a moment ago, so a call's room goes to the business one's first read.
PERSONAL_READ = {"profiles": {"10000001": {"since": "2027-01-30T00:00:00.000Z"}}}


def test_older_payments_in_the_first_read_are_told_as_one():
    made = paged([card("old-1", "2026-08-01T10:00:00.000Z"), card("old-2", "2026-07-01T10:00:00.000Z"),
                  card("new", "2026-11-10T10:00:00.000Z")])
    told = sync(made)[1]
    assert links(told) == ["history:10000002", "new"]
    assert told[0]["link"] == {"connection": True}  # Securo has no link to a list
    assert told[0]["text"]["en"] == ("Some older payments in your Wise Business history need a check. "
                                     "To find them, clear the date filter on Transactions and search for #wise-needs-review.")


def test_older_payments_are_told_once_the_whole_history_is_read(monkeypatch):
    # Securo tells a key once: told after the first page, whoever checked then would never hear of the second.
    made = paged([card("old-1", "2026-08-01T10:00:00.000Z"), card("new", "2026-11-10T10:00:00.000Z")],
                 [card("plain", "2026-07-02T10:00:00.000Z", secondaryAmount="")])
    with monkeypatch.context() as limited:
        limited.setattr(plugin_module, "MAX_TRANSACTIONS", 1)
        state, told = sync(made, PERSONAL_READ)
    assert state["profiles"]["10000002"]["cursor"] == "page-2"
    assert links(told) == ["new"]  # a call that stops early still tells the recent ones
    state, told = sync(made, state, LATER)
    assert "since" in state["profiles"]["10000002"]
    assert links(told) == ["history:10000002"]  # though this page had none


def test_older_payments_are_told_again_for_30_days_in_case_securo_could_not_store_them():
    made = paged([card("old", "2026-08-01T10:00:00.000Z")])
    state, first = sync(made)
    for days in (1, 29):
        state, told = sync(made, state, NOW + timedelta(days=days))
        assert told == first
    state, told = sync(made, state, NOW + timedelta(days=30))
    assert told == [] and set(state["profiles"]["10000002"]) == {"since"}


def test_each_profile_tells_of_its_own_older_payments():
    # One opened later, after the first was told, must not be taken for it.
    made = load()
    old = card("old", "2026-08-01T10:00:00.000Z")
    for profile in ("10000001", "10000002"):
        feed = made[f"/v1/profiles/{profile}/activities?size=100"]
        feed["activities"] = [{**old, "primaryAmount": "20 USD", "secondaryAmount": "USD, BRL"}]
    told = sync(made)[1]
    assert links(told) == ["history:10000001", "history:10000002"]
    assert "your Wise history" in told[0]["text"]["en"] and "your Wise Business history" in told[1]["text"]["en"]


def test_a_first_read_that_takes_days_tells_no_payment_twice():
    # Old or not is by when the read began, which is where the next sync re-reads from.
    made = paged([], [card("oct-22", "2026-10-22T10:00:00.000Z")])
    begun = {"profiles": {"10000002": {"started": "2026-11-18T12:00:00.000Z", "cursor": "page-2"}}}
    state, first = sync(made, begun, NOW + timedelta(days=7))
    assert links(first) == ["oct-22"]
    assert sync(paged([card("oct-22", "2026-10-22T10:00:00.000Z")]), state, NOW + timedelta(days=7, hours=1))[1] == first


@pytest.mark.parametrize(("zone", "created", "told"), [
    ("UTC", "2026-10-19T00:30:00.000Z", ["edge"]),  # the first day of the 30
    ("UTC", "2026-10-18T23:30:00.000Z", ["history:10000002"]),
    ("Asia/Tokyo", "2026-10-18T23:30:00.000Z", ["edge"]),  # already the 19th there
])
def test_the_30_days_are_counted_in_the_workspaces_timezone(zone, created, told):
    context = SimpleNamespace(secrets=CONTEXT.secrets, config={}, securo={"timezone": zone})
    result = Wise(http=FakeWise(paged([card("edge", created)])), now=lambda: NOW).sync({"state": {}}, context)
    assert links(result["notifications"]) == told


def test_payments_past_what_securo_takes_share_one():
    many = [card(f"p-{n:02d}", f"2026-11-{n:02d}T10:00:00.000Z") for n in range(1, 17)]
    many += [card(f"q-{n:02d}", f"2026-10-{n:02d}T10:00:00.000Z") for n in range(22, 31)]
    old = card("old", "2026-08-01T10:00:00.000Z")
    state, told = sync(paged([old, *many]))
    newest = [f"p-{n:02d}" for n in range(16, 0, -1)] + ["q-30", "q-29"]
    assert links(told) == ["history:10000002", *newest, "more:2026-10"]
    assert len(told) == notices.MAX_PER_CALL
    assert sync(paged([old, *many]), state, NOW + timedelta(hours=1))[1] == told  # the same keys: nothing new to tell


def test_exactly_what_securo_takes_is_told_one_by_one():
    told = sync(paged([card(f"p-{n}", f"2026-11-{n % 9 + 1:02d}T10:00:00.000Z") for n in range(20)]))[1]
    assert len(told) == 20 and not any(link.startswith("more") for link in links(told))


def test_a_later_sync_tells_each_payment_however_old():
    # A connection left alone for months reads a window longer than 30 days.
    state = {"profiles": {p: {"since": "2026-08-01T00:00:00.000Z"} for p in ("10000001", "10000002")}}
    told = sync(with_split(createdOn="2026-08-20T10:00:00.000Z"), state)[1]
    assert [n["link"] for n in told] == [{"transaction": SPLIT}]


def test_the_newest_come_first():
    made = with_split(createdOn="2026-11-02T10:00:00.000Z")
    feed = made[BUSINESS_FEED]["activities"]
    feed.append({**feed[0], "id": "activity-split-2", "createdOn": "2026-11-12T10:00:00.000Z"})
    told = sync(made)[1]
    assert [n["link"]["transaction"] for n in told] == ["wise:10000002:activity-split-2", SPLIT]
    assert len({n["key"] for n in told}) == 2  # Securo would tell only one, though both are at the same shop


def test_what_is_told_fits_securos_limits_and_shows_no_amount():
    long = with_split(id="a" * 200, title=f"<strong>{'Shop ' * 80}</strong>")
    returned = with_split(title="x" * 400, primaryAmount="<positive>+ 20 EUR</positive>",
                          secondaryAmount="<positive>USD, EUR</positive>")
    send = with_unreconciled_send()
    send[BUSINESS_FEED]["activities"][0]["title"] = "x" * 400
    shared = [notices.history({"id": 10**18, "type": "BUSINESS"}), notices.more(date(2026, 11, 18))]
    told = shared + [n for made in (long, returned, send) for n in sync(made)[1]]
    assert len(told) == 5
    for notice in told:
        assert 0 < len(notice["key"]) <= 100
        assert set(notice["text"]) == set(LOCALES)
        assert all(len(text) <= 300 for text in notice["text"].values())
        assert "20 EUR" not in str(notice["text"]) and "306" not in str(notice["text"])


def test_the_manifest_declares_what_a_sync_tells_and_asks_for_a_securo_that_takes_it():
    declared = MANIFEST["contributes"]["notifications"]
    assert [(n["key"], n["mode"]) for n in declared] == [(notices.NEEDS_REVIEW, "event")]
    # An older Securo refuses a manifest with notifications.
    assert tuple(map(int, MANIFEST["min_securo_version"].split("."))) >= (0, 30, 0)
