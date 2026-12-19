"""Securo calls `plugin.sync(params, context)` in its plugin runner.

- `context.secrets["token"]`: the person's read-only Wise API token
- `context.securo["timezone"]`: the IANA name of the workspace's timezone,
  which dates each transaction (D12)

`sync` returns `{"state": ..., "data": ...}`: `data` holds the records for
Securo to write as a connected bank. Securo keeps the returned `state` only
once it has written the records, so a sync that fails reads the same
activity again.

`params["state"]` is what the last sync returned (`{}` the first time) (D11):

- `profiles[<id>]`, one per Wise profile:
  - while its history is first read: `started` (when that began) and
    `cursor` (the feed page to continue from; absent means the start);
  - once read to the end: `since`, the time of the last complete read.
    Later syncs re-read the feed from `since` less `OVERLAP`, which is
    how pending activity that completed or was cancelled is seen again.
- `pending`: transactions sent as pending, by external id, as
  `[account, type, currency, description]`, so one Wise cancels can be
  sent again as a posted zero (the contract has no way to delete) (D10).
  Rows marked for review add `"review"` so a cancellation can clear
  the instruction to check them (D15, D17).
- `paid_by`: by transfer id, the verified funding of posted sends (D17).
  Once every profile is read, only the sends that read saw are kept.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from securo_wise import activity, funding, mapping, payload
from securo_wise.client import API, Http, OutOfTime, WiseClient
from securo_wise.errors import NeedsAuth, RateLimited, WiseError

#: Wise tokens are short; anything this long is a paste gone wrong.
MAX_TOKEN_LENGTH = 4096
#: Seconds of Wise requests per call: Securo stops a plugin call at 60.
CALL_BUDGET = 45.0
BALANCE_TYPES = "STANDARD,SAVINGS"
ACTIVITY_PAGE = 100
#: Securo refuses a reply with more than 20,000 transactions; an activity makes at most 2.
MAX_TRANSACTIONS = 20_000 - 2 * ACTIVITY_PAGE
#: How far back a later sync re-reads, so pending activity is seen settling or cancelled.
OVERLAP = timedelta(days=30)


def token(context: Any) -> str:
    """The token from the connection's secrets, or `NeedsAuth` saying what is wrong with it."""
    value = str((getattr(context, "secrets", None) or {}).get("token") or "").strip()
    if not value:
        raise NeedsAuth("The Wise API token is missing.")  # the only credential (D1)
    if len(value) > MAX_TOKEN_LENGTH or any(ch.isspace() for ch in value):
        raise NeedsAuth("That doesn't look like a Wise API token: paste the token alone.")
    return value


def zone(context: Any) -> tzinfo:
    """The workspace's timezone from Securo, or UTC when Securo names none this host knows (D12)."""
    name = str((getattr(context, "securo", None) or {}).get("timezone") or "").strip()
    if not name:
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def profiles_with_balances(wise: WiseClient) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Every profile the token can see, each with its balances."""
    profiles = wise.get("/v2/profiles")
    if not isinstance(profiles, list):
        raise WiseError("Wise answered /v2/profiles with something other than a list.")
    result = []
    for profile in profiles:
        # Hidden balances too: closing a currency in Wise only hides its balance,
        # and the feed keeps that currency's activity (issue #1, D6).
        balances = wise.get(f"/v4/profiles/{profile['id']}/balances",
                            {"types": BALANCE_TYPES, "includeHidden": "true"})
        if not isinstance(balances, list):
            raise WiseError("Wise answered /v4/profiles/{id}/balances with something other than a list.")
        result.append((profile, balances))
    return result


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class _Run:
    """One call's reading of the feed: what it found, and where each profile got to."""

    def __init__(self, wise: WiseClient, state: dict[str, Any], now: datetime, zone: tzinfo = timezone.utc) -> None:
        self.wise = wise
        self.now = now
        self.zone = zone
        self.profiles: dict[str, dict[str, Any]] = dict(state.get("profiles") or {})
        self.pending: dict[str, list] = dict(state.get("pending") or {})
        self.paid_by: dict[str, dict[str, Any]] = dict(state.get("paid_by") or {})
        self.sends: set[str] = set()  # the transfer ids this call came across
        self.advanced = False  # a new verified answer or a completed backfill page can be saved
        self.records: dict[str, dict[str, dict[str, Any]]] = {}
        self.count = 0
        self.stopped = False  # out of time, or the reply is full

    def state(self) -> dict[str, Any]:
        paid_by = self.paid_by if self.stopped else {k: v for k, v in self.paid_by.items() if k in self.sends}
        return {"profiles": self.profiles, "pending": self.pending, "paid_by": paid_by}

    def add(self, account_key: str, record: dict[str, Any]) -> None:
        records = self.records.setdefault(account_key, {})
        if record["external_id"] not in records:
            self.count += 1
        # A page boundary can repeat an item; Securo refuses a list with the same id twice.
        records[record["external_id"]] = record
        if record["status"] == "pending":
            sent = [account_key, record["type"], record["currency"], record["description"]]
            if mapping.NEEDS_REVIEW_TAG in record.get("notes", ""):
                sent.append("review")
            self.pending[record["external_id"]] = sent
        else:
            self.pending.pop(record["external_id"], None)

    def funding_for(self, item: activity.Activity) -> funding.Funding | None:
        """Look up each send. Only a posted, reconciled payment is final (D17)."""
        key, source = item.resource_id, item.balance_amount
        self.sends.add(key)
        doubtful = (not funding.valid_amount(source.value) or
                    (source.currency == item.primary.currency and source.value < item.primary.value))
        if item.status == "posted" and not doubtful:
            known = funding.cached(self.paid_by.get(key), key, source)
            if known is not None:
                return known
        try:
            payments = self.wise.get(f"/2026Q4/transfers/{key}/payments", optional=True)
        except NeedsAuth as exc:
            if exc.code != "sca_required":
                raise
            payments = None
        except WiseError:  # one failed lookup mustn't lose the rest of the sync: as if Wise hid the answer
            payments = None
        result = funding.reconcile(payments, source, doubtful=doubtful)
        if item.status == "posted" and result is not None and result.external is not None:
            self.paid_by[key] = result.cache(key, source)
            self.advanced = True
        else:
            self.paid_by.pop(key, None)
        return result

    def clear_missing(self, balances: mapping.Balances, item: activity.Activity, current: set[str],
                      previous: dict[str, Any] | None) -> None:
        """Omission leaves a synced row in Securo. Reverse a cancelled hold or removed funding credit."""
        for external_id in mapping.transaction_ids(balances.profile_id, item):
            if external_id in current:
                continue
            sent = self.pending.pop(external_id, None)
            funding_credit = item.type == mapping.TRANSFER and external_id.endswith(":in")
            if sent is not None:
                account_key, kind, currency, description, *marks = sent  # older states have no marks
            elif funding_credit and current and previous and previous.get("methods"):
                # A corrected source total invalidated a posted send's earlier credit.
                currency = previous.get("currency")
                if not isinstance(currency, str) or currency not in balances.standard:
                    continue
                account_key = balances.account(balances.standard[currency])
                kind, description, marks = "credit", f"{mapping.OWN_BALANCES_PREFIX}outside funding", []
            else:
                continue
            zero = {
                "external_id": external_id,
                "description": f"{description} (cancelled)"[:500],
                "amount": "0",
                "currency": currency,
                "date": item.day.isoformat(),
                "type": kind,
                "status": "posted",
                "provider_category": item.type[:100] or None,
                "payee": None if funding_credit else item.title[:200] or None,
                "raw_data": {"activity_type": item.type, "resource_type": item.resource_type, "cancelled": True},
            }
            if "review" in marks or item.paid_from:  # its notes asked for the parts by hand: none to add now (D15)
                zero["notes"] = mapping.CANCELLED_REVIEW_NOTES
            self.add(account_key, zero)

    def record(self, item: activity.Activity, balances: mapping.Balances) -> None:
        send = mapping.is_send(item)
        previous = self.paid_by.get(item.resource_id) if send else None
        payment = self.funding_for(item) if send and item.status is not None else None
        rows = mapping.transactions(item, balances, payment)
        if item.status is None or send:
            self.clear_missing(balances, item, {row["external_id"] for _, row in rows}, previous)
        for account_key, record in rows:
            self.add(account_key, record)

    def page(self, profile_id: Any, cursor: str | None, since: str | None) -> dict[str, Any]:
        """One page of the feed, or `OutOfTime` once the call's time or the reply's room runs out."""
        if self.count >= MAX_TRANSACTIONS:
            raise OutOfTime
        page = self.wise.get(f"/v1/profiles/{profile_id}/activities",
                             {"size": ACTIVITY_PAGE, "since": since, "nextCursor": cursor})
        if not isinstance(page, dict) or not isinstance(page.get("activities"), list):
            raise WiseError("Wise answered /v1/profiles/{id}/activities with something this plugin doesn't know.")
        return page

    def stop(self, key: str, started: str, cursor: str | None, backfilling: bool) -> None:
        """End this call's reading at the page `cursor` names, to continue from it next time."""
        self.stopped = True
        if backfilling:
            self.profiles[key] = {"started": started, **({"cursor": cursor} if cursor else {})}
        # an incremental read keeps its `since`: the whole window again next time

    def read(self, profile: dict[str, Any], balances: list[dict[str, Any]]) -> None:
        """Read one profile's feed as far as this call allows, and record where it got to."""
        key = str(profile["id"])
        lookup = mapping.Balances(profile["id"], balances)
        progress = dict(self.profiles.get(key) or {})
        backfilling = "since" not in progress
        if backfilling:
            started = progress.get("started") or _iso(self.now)
            cursor, since = progress.get("cursor"), None
        else:
            started = _iso(self.now)
            cursor, since = None, _iso(datetime.fromisoformat(progress["since"].replace("Z", "+00:00")) - OVERLAP)
        resumed = cursor is not None
        while True:
            try:
                page = self.page(profile["id"], cursor, since)
                resumed = False
                for item in page["activities"]:
                    self.record(activity.parse(item, self.zone), lookup)
            except RateLimited:
                if not self.advanced:  # replaying cached rows won't get any farther next time
                    raise
                return self.stop(key, started, cursor, backfilling)
            except OutOfTime:
                return self.stop(key, started, cursor, backfilling)
            except WiseError:
                if not resumed:
                    raise
                cursor, resumed = None, False  # a saved cursor Wise no longer takes: read from the start
                continue
            if backfilling:
                self.advanced = True
            cursor = page.get("cursor")
            if not cursor:
                self.profiles[key] = {"since": started}
                return


class Wise:
    def __init__(
        self,
        *,
        http: Http | None = None,
        api: str = API,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._http = http
        self._api = api
        self._clock = clock
        self._now = now

    def client(self, context: Any) -> WiseClient:
        return WiseClient(token(context), http=self._http, api=self._api,
                          deadline=self._clock() + CALL_BUDGET, clock=self._clock)

    def sync(self, params: dict[str, Any], context: Any) -> dict[str, Any]:
        wise = self.client(context)
        profiles = profiles_with_balances(wise)
        run = _Run(wise, dict(params.get("state") or {}), self._now(), zone(context))
        for profile, balances in profiles:
            if run.stopped:
                break  # the next sync continues with this profile
            run.read(profile, balances)
        transactions = {key: list(records.values()) for key, records in run.records.items()}
        return {"state": run.state(), "data": payload.build(profiles, transactions)}


plugin = Wise()
