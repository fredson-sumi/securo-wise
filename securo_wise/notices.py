"""What a sync tells the person through Securo's notifications (D18).

Securo shows each one in the plugin's words beside its name, in the person's
language, and tells it once per `key` however often it comes back. So the
plugin returns it on every sync that reads the payment, and keeps no record
of what it told. The words are in `locales/`.
"""
from __future__ import annotations

from datetime import date
from hashlib import sha256
from typing import Any

from securo_wise import i18n
from securo_wise.activity import Activity
from securo_wise.mapping import NEEDS_REVIEW_TAG
from securo_wise.payload import profile_label

#: The manifest's `contributes.notifications` key. Fixed once shipped: people's preferences are kept under it.
NEEDS_REVIEW = "needs-review"
#: Securo drops what a call returns past this many.
MAX_PER_CALL = 20
#: Securo cuts a text at 300 characters; a longer name would push what to do out of it.
MAX_NAME = 100


def needs_review(activity: Activity, record: dict[str, Any]) -> dict[str, Any]:
    """One payment tagged for review, linked to its transaction. No amounts: Securo's privacy mode can't hide them."""
    name = record["description"]
    if len(name) > MAX_NAME:
        name = name[:MAX_NAME - 1].rstrip() + "…"
    if not activity.paid_from:
        key = "notifications.needsReview.sendDoesNotAddUp"  # (D17)
    elif activity.incoming:
        key = "notifications.needsReview.returnedToSeveral"
    else:
        key = "notifications.needsReview.paidFromSeveral"
    return {
        "kind": NEEDS_REVIEW,
        # Securo takes 100 characters, and an external id can be longer.
        "key": sha256(record["external_id"].encode()).hexdigest(),
        "text": i18n.texts(key, name=name),
        "link": {"transaction": record["external_id"]},
    }


def history(profile: dict[str, Any]) -> dict[str, Any]:
    """One for all the older payments a profile's first read found, so connecting doesn't fill the bell."""
    return {
        "kind": NEEDS_REVIEW,
        "key": f"history:{profile['id']}",
        "text": i18n.texts("notifications.needsReview.history", account=profile_label(profile), tag=NEEDS_REVIEW_TAG),
        "link": {"connection": True},
    }


def more(newest: date) -> dict[str, Any]:
    """One for what doesn't fit in a call, at most once a month, by the day of the newest left out."""
    return {
        "kind": NEEDS_REVIEW,
        "key": f"more:{newest:%Y-%m}",
        "text": i18n.texts("notifications.needsReview.more", tag=NEEDS_REVIEW_TAG),
        "link": {"connection": True},
    }
