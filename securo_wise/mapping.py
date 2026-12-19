"""Activities become contract transactions on the right balance's account.

One-sided activities (card payments, transfers, deposits, fees...) move one
balance by their balance-side amount: on the real account, adding these up
per currency gave Wise's balances exactly (D5). A send paid from outside Wise
also has a credit for the money that came in to pay it (D17). `INTERBALANCE`
activities (conversions and Jar moves) and `AUTO_CONVERSION` activities (Wise
converting to cover a payment) move two balances: a debit on the source and a
credit on the destination, which the title names ("To <Jar name>" / "To EUR") (D7).

An activity the plugin can't place on exactly one balance fails the sync,
naming why: a guess would put money on the wrong account. The exception is a
payment Wise funded from several balances without saying how much came from
each: it becomes a row for 0, tagged, whose notes ask the person to add the amounts (D15).
"""
from __future__ import annotations

from typing import Any, Iterable

from securo_wise.activity import Activity
from securo_wise.errors import WiseError
from securo_wise.funding import Funding
from securo_wise.payload import account_id, number

INTERBALANCE = "INTERBALANCE"
AUTO_CONVERSION = "AUTO_CONVERSION"
#: Activity types that move money between two of the person's own balances.
MOVES = (INTERBALANCE, AUTO_CONVERSION)
TRANSFER = "TRANSFER"


def is_send(activity: Activity) -> bool:
    """A transfer the person sent, for one amount: it may have been paid from outside Wise (D17)."""
    return (activity.type == TRANSFER and activity.resource_type == TRANSFER and not activity.incoming
            and not activity.paid_from and activity.resource_id.isdigit())


def transaction_id(profile_id: Any, activity: Activity, suffix: str = "") -> str:
    """`wise:<profile>:<activity>` (`:in` for the credit side of a move). Fixed once shipped (D4)."""
    return f"wise:{profile_id}:{activity.id}{suffix}"


class Balances:
    """A profile's balances, looked up the ways the feed refers to them."""

    def __init__(self, profile_id: Any, balances: list[dict[str, Any]]) -> None:
        self.profile_id = profile_id
        self.standard = {b["currency"]: b for b in balances if b.get("type") == "STANDARD"}
        self.jars = [b for b in balances if b.get("type") == "SAVINGS"]

    def account(self, balance: dict[str, Any]) -> str:
        return account_id(self.profile_id, balance["id"])

    def standard_for(self, currency: str, activity: Activity) -> dict[str, Any]:
        balance = self.standard.get(currency)
        if balance is None:
            raise WiseError(f"A Wise {activity.type} activity moved {currency}, but the profile has no {currency} balance.")
        return balance

    def named(self, name: str, activity: Activity) -> dict[str, Any]:
        """The balance a move's title names: a Jar's name, or a currency code for that currency's balance."""
        jars = [b for b in self.jars if (b.get("name") or "").strip() == name]
        is_currency = name in self.standard
        if len(jars) + is_currency != 1:
            raise WiseError(
                f"A Wise {activity.type} activity names a balance ({len(jars)} Jars and "
                f"{int(is_currency)} currency balances match its name) this plugin can't tell apart."
            )
        return jars[0] if jars else self.standard[name]

    def other_in_currency(self, balance: dict[str, Any], activity: Activity) -> dict[str, Any]:
        """For a move within one currency: the one other balance in that currency."""
        others = [b for b in [*self.standard.values(), *self.jars]
                  if b["currency"] == balance["currency"] and b["id"] != balance["id"]]
        if len(others) != 1:
            raise WiseError(
                f"A Wise {activity.type} activity moved money within {balance['currency']}, which has "
                f"{len(others) + 1} balances: this plugin can't tell which one it came from."
            )
        return others[0]


#: Every move between the person's own balances, and the money that arrives to
#: pay a send from outside Wise (D17), is described with this prefix, and the
#: manifest's rule files those under Securo's Transfers category, which keeps
#: them out of spending and income. Securo pairs a transfer only when both legs
#: have the same amount, which a conversion's legs never do (D8).
OWN_BALANCES_PREFIX = "Wise: "


#: The manifest's rule files payments with this tag in the notes under
#: Needs review. The same in every language (D15, D17).
NEEDS_REVIEW_TAG = "#wise-needs-review"


def _label(balance: dict[str, Any]) -> str:
    if balance.get("type") == "SAVINGS":
        return f"{(balance.get('name') or 'Jar').strip()} Jar"
    return f"{balance['currency']} balance"


def own_balances_description(source: dict[str, Any], destination: dict[str, Any]) -> str:
    """"Wise: converted EUR to USD", "Wise: moved EUR balance to Holiday Jar"."""
    if source["currency"] != destination["currency"]:
        return f"{OWN_BALANCES_PREFIX}converted {source['currency']} to {destination['currency']}"
    return f"{OWN_BALANCES_PREFIX}moved {_label(source)} to {_label(destination)}"


def _record(external_id: str, activity: Activity, value, currency: str, kind: str, description: str) -> dict[str, Any]:
    return {
        "external_id": external_id,
        "description": (description or activity.type or "Wise")[:500],
        "amount": number(value),
        "currency": currency,
        "date": activity.day.isoformat(),
        "type": kind,
        "status": activity.status,
        "provider_category": activity.type[:100] or None,
        "payee": activity.title[:200] or None,
        "raw_data": {"activity_type": activity.type, "resource_type": activity.resource_type},
    }


def transaction_ids(profile_id: Any, activity: Activity) -> list[str]:
    """Every id an activity can produce, whatever its status: to find one sent earlier as pending."""
    return [transaction_id(profile_id, activity), transaction_id(profile_id, activity, ":in")]


def transactions(activity: Activity, balances: Balances, funding: Funding | None = None) -> list[tuple[str, dict[str, Any]]]:
    """(account external id, contract transaction) pairs for one activity; none when it moved no money.

    A send keeps its full debit. Credit only the verified outside part (D17).
    """
    if activity.status is None:
        return []
    if activity.paid_from:
        return [_needs_review(activity, balances)]
    if activity.type in MOVES:
        return _move(activity, balances)
    moved = activity.balance_amount
    if funding is not None and moved.currency not in balances.standard:
        # No account for a pass-through or a review row. Leave unverified amounts uncached (D17).
        if funding.external == moved.value or funding.reported_only_non_balance:
            return []
    balance = balances.standard_for(moved.currency, activity)
    kind = "credit" if activity.incoming else "debit"
    if funding and funding.external is None:
        review = _record(transaction_id(balances.profile_id, activity), activity, 0, moved.currency, kind, activity.title)
        review["notes"] = ("Wise's payment details could not be reconciled with this transfer. "
                           f"Check the funding in Wise. This row stays at zero until verified. {NEEDS_REVIEW_TAG}")
        return [(balances.account(balance), review)]
    record = _record(transaction_id(balances.profile_id, activity), activity, moved.value, moved.currency, kind, activity.title)
    fee = _fee(activity)
    if fee is not None:
        record["raw_data"]["fee"] = number(fee)
    if activity.paid is not None:  # a deposit's cost outside Wise, for reference (D16)
        record["raw_data"].update({"paid_amount": number(activity.paid.value), "paid_currency": activity.paid.currency})
    if not funding or not funding.external:
        return [(balances.account(balance), record)]
    words = listing(method.replace("_", " ").lower() for method in funding.methods)
    arrived = _record(transaction_id(balances.profile_id, activity, ":in"), activity, funding.external, moved.currency, "credit",
                      f"{OWN_BALANCES_PREFIX}added by {words}")
    arrived["payee"] = None  # the person's own money, from their bank
    for leg in (record, arrived):
        leg["raw_data"]["paid_by"] = "+".join(funding.methods)
    return [(balances.account(balance), arrived), (balances.account(balance), record)]


def _needs_review(activity: Activity, balances: Balances) -> tuple[str, dict[str, Any]]:
    """A payment from several balances: a tagged row for 0, on the payment currency's balance if it has one (D15).

    The row keeps the activity's own id, so later syncs update it rather than add another.
    """
    currencies = [activity.primary.currency, *activity.paid_from]
    balance = next((balances.standard[c] for c in currencies if c in balances.standard), None)
    if balance is None:
        balance = balances.standard_for(activity.primary.currency, activity)  # fails, naming the currency
    paid = f"{number(activity.primary.value)} {activity.primary.currency}"
    record = _record(transaction_id(balances.profile_id, activity), activity, 0, balance["currency"],
                     "credit" if activity.incoming else "debit", activity.title)
    # The description stays the merchant's name, as on any card payment; what to do goes in the notes.
    record["notes"] = review_notes(activity)
    record["raw_data"].update({"amount": number(activity.primary.value), "currency": activity.primary.currency,
                               "paid_from": list(activity.paid_from)})
    return balances.account(balance), record


def listing(items: Iterable[str]) -> str:
    """"USD", "USD and NZD", "USD, NZD and EUR"."""
    items = list(items)
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def review_notes(activity: Activity) -> str:
    """What to do about a payment from several balances, by its direction and whether it completed (D15).

    A pending one may still be cancelled, so it says to wait before adding the parts.
    """
    paid = f"{number(activity.primary.value)} {activity.primary.currency}"
    balances = f"{listing(activity.paid_from)} balances"
    pending = activity.status == "pending"
    if activity.incoming:
        moved = f"{'is returning' if pending else 'returned'} this {paid} to your {balances}"
        part = f"{'goes' if pending else 'went'} to each"
    else:
        moved = f"{'is paying' if pending else 'paid'} this {paid} from your {balances}"
        part = f"{'comes' if pending else 'came'} from each"
    todo = ("Once Wise completes it, add each part by hand on its Wise balance" if pending
            else "Add each part by hand on its Wise balance")
    return f"Wise {moved} and doesn't say how much {part}. {todo}; this row stays at 0. {NEEDS_REVIEW_TAG}"


#: The notes of a payment from several balances that Wise cancelled (D15). Without
#: the tag: there is nothing left to add. Securo keeps the category it already has.
CANCELLED_REVIEW_NOTES = "Wise cancelled this payment, so there's nothing to add by hand."


def _fee(activity: Activity):
    """Wise's fee on a same-currency send: what left the balance less what was sent (D9).

    One transaction keeps the whole amount (it is one movement of the balance);
    the fee goes in `raw_data` for reference. On a cross-currency send the
    two amounts are in different currencies, so the fee isn't known here.
    """
    if activity.incoming or activity.secondary is None or activity.secondary.currency != activity.primary.currency:
        return None
    fee = activity.secondary.value - activity.primary.value
    return fee if fee >= 0 else None


def _move(activity: Activity, balances: Balances) -> list[tuple[str, dict[str, Any]]]:
    if activity.incoming:
        raise WiseError(f"A Wise {activity.type} activity came marked as incoming, which this plugin hasn't seen.")
    name = activity.title.removeprefix("To ").strip()
    if name == activity.title:
        raise WiseError(f"A Wise {activity.type} activity has a title this plugin doesn't know.")
    destination = balances.named(name, activity)
    if activity.primary.currency != destination["currency"]:
        raise WiseError(f"A Wise {activity.type} activity arrived in a currency other than its destination's.")
    if activity.secondary is not None and activity.secondary.currency != activity.primary.currency:
        source = balances.standard_for(activity.secondary.currency, activity)  # a conversion
    else:
        source = balances.other_in_currency(destination, activity)  # into or out of a Jar
    left = activity.balance_amount
    description = own_balances_description(source, destination)
    out = _record(transaction_id(balances.profile_id, activity), activity, left.value, left.currency, "debit", description)
    arrived = _record(transaction_id(balances.profile_id, activity, ":in"), activity, activity.primary.value,
                      activity.primary.currency, "credit", description)
    for record in (out, arrived):
        record["payee"] = None  # money between the person's own balances has no payee
    return [(balances.account(source), out), (balances.account(destination), arrived)]
