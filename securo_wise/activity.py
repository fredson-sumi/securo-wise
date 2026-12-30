"""One item of Wise's activities feed, parsed (D5). See docs/wise-api.md for where each rule comes from.

The feed gives amounts as display text ("1,204.85 USD", "<positive>+ 500 BRL</positive>").
Parsing is strict: a format not seen before fails the sync with the format
(digits masked) in the message, rather than turning into a wrong amount.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone, tzinfo
from decimal import Decimal
from typing import Any

from securo_wise import i18n
from securo_wise.errors import WiseError

_TAG = re.compile(r"</?[a-z]+>")
#: A payment Wise funded from several balances names their currencies, with no amounts.
_SPLIT = re.compile(r"[A-Z]{3}(?:, [A-Z]{3})+")
_AMOUNT = re.compile(r"(?P<sign>\+\s*)?(?P<number>\d{1,3}(?:,\d{3})*(?:\.\d+)?)\s(?P<currency>[A-Z]{3})")

#: Feed status -> contract status; None: the activity moved no money (yet), leave it out (D10).
STATUS = {
    "COMPLETED": "posted",
    "IN_PROGRESS": "pending",
    "UPCOMING": None,  # scheduled, nothing has moved
    "REQUIRES_ATTENTION": None,  # "Waiting for you to pay", "Sending paused": unfunded
    "CANCELLED": None,
}


#: Money the person adds to a balance from outside Wise.
DEPOSIT = "BALANCE_DEPOSIT"


@dataclass(frozen=True)
class Amount:
    value: Decimal
    currency: str


@dataclass(frozen=True)
class Activity:
    id: str
    type: str
    resource_type: str
    resource_id: str
    title: str  # tags removed
    description: str
    primary: Amount
    secondary: Amount | None
    incoming: bool
    status: str | None  # "posted", "pending", or None when it moved no money
    day: date
    #: The balances' currencies when Wise paid it from several, with no amount for each (D15).
    paid_from: tuple[str, ...] = ()
    #: On a deposit, what the person paid from outside Wise, when the feed says it. No balance moved by it (D16).
    paid: Amount | None = None

    @property
    def balance_amount(self) -> Amount:
        """What the balance moved by: the secondary amount when there is one, else the primary."""
        return self.secondary or self.primary


def masked(text: str) -> str:
    return re.sub(r"\d", "9", text)


def parse_amount(text: str) -> tuple[Amount, bool]:
    """`"<positive>+ 1,234.50 USD</positive>"` -> (Amount(1234.50, USD), incoming=True)."""
    incoming = "<positive>" in text
    bare = _TAG.sub("", text).strip()
    match = _AMOUNT.fullmatch(bare)
    if match is None or bool(match.group("sign")) != incoming:
        raise WiseError(i18n.text("errors.activity.unknownAmount", format=repr(masked(text))))
    return Amount(Decimal(match.group("number").replace(",", "")), match.group("currency")), incoming


def plain(text: str) -> str:
    """A title without its markup: "<strong>Example Coffee</strong>" -> "Example Coffee"."""
    return re.sub(r"\s+", " ", _TAG.sub("", text or "")).strip()


def parse(item: dict[str, Any], zone: tzinfo = timezone.utc) -> Activity:
    """One feed item, dated by its calendar day in `zone`, the workspace's timezone (D12)."""
    status_text = str(item.get("status") or "")
    if status_text not in STATUS:
        raise WiseError(i18n.text("errors.activity.unknownStatus", status=repr(status_text)))
    created = str(item.get("createdOn") or "")  # a UTC timestamp
    try:
        moment = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        raise WiseError(i18n.text("errors.activity.unknownDate", format=repr(masked(created)))) from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    day = moment.astimezone(zone).date()
    primary, incoming = parse_amount(str(item.get("primaryAmount") or ""))
    secondary_text = str(item.get("secondaryAmount") or "")
    secondary = None
    paid_from: tuple[str, ...] = ()
    paid = None
    split = _TAG.sub("", secondary_text).strip()
    if _SPLIT.fullmatch(split):
        paid_from = tuple(re.findall(r"[A-Z]{3}", split))
    elif secondary_text:
        secondary, secondary_in = parse_amount(secondary_text)
        if item.get("type") == DEPOSIT and incoming and not secondary_in:
            # Paid from a bank outside Wise: only the primary reached a balance (D16).
            paid = secondary
            secondary = None
        elif secondary_in != incoming:
            raise WiseError(i18n.text("errors.activity.directionsDisagree", format=repr(masked(secondary_text))))
    resource = item.get("resource") or {}
    return Activity(
        id=str(item["id"]),
        type=str(item.get("type") or ""),
        resource_type=str(resource.get("type") or ""),
        resource_id=str(resource.get("id") or ""),
        title=plain(str(item.get("title") or "")),
        description=plain(str(item.get("description") or "")),
        primary=primary,
        secondary=secondary,
        incoming=incoming,
        status=STATUS[status_text],
        day=day,
        paid_from=paid_from,
        paid=paid,
    )
