"""Reconcile a send with Wise's completed payments, in the source currency (D17)."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any

from securo_wise.activity import Amount
from securo_wise.payload import number


EXTERNAL_METHODS = {"PIX", "BANK_TRANSFER", "CARD", "DEBIT_CARD", "CREDIT_CARD"}


def _fingerprint(transfer_id: str, source: Amount) -> str:
    """Detect changes without copying every transfer's total into the sync state."""
    return sha256(f"{transfer_id}:{source.currency}:{number(source.value)}".encode()).hexdigest()


def valid_amount(amount: Decimal) -> bool:
    """A positive amount that fits the host contract without rounding."""
    return amount.is_finite() and 0 < amount < 10**13 and Decimal(number(amount)) == amount


@dataclass(frozen=True)
class Funding:
    """The part to credit. Zero means balance only, None means the payments need review."""

    external: Decimal | None
    methods: tuple[str, ...] = ()
    # An unresolved send may have no source account. This flag never authorizes a credit.
    reported_only_non_balance: bool = False

    def cache(self, transfer_id: str, source: Amount) -> dict[str, Any]:
        """Only a mixed payment needs an amount to reconstruct the credit."""
        assert self.external is not None
        entry = {"source": _fingerprint(transfer_id, source), "methods": list(self.methods), "currency": source.currency}
        if 0 < self.external < source.value:
            entry["partial"] = number(self.external)
        return entry


REVIEW = Funding(None)


def cached(value: Any, transfer_id: str, source: Amount) -> Funding | None:
    """The verified answer saved for this send, or None when there is none for this amount."""
    if not isinstance(value, dict) or value.get("currency") != source.currency:
        return None
    if value.get("source") != _fingerprint(transfer_id, source):
        return None
    methods = value.get("methods")
    if not isinstance(methods, list) or not all(isinstance(m, str) and m in EXTERNAL_METHODS for m in methods):
        return None
    external = source.value if methods else Decimal(0)
    if "partial" in value:
        if not methods or not isinstance(value["partial"], str):
            return None
        try:
            external = Decimal(value["partial"])
        except InvalidOperation:
            return None
        if not valid_amount(external) or external >= source.value:
            return None
    return Funding(external, tuple(methods))


def reconcile(payments: Any, source: Amount, *, doubtful: bool = False) -> Funding | None:
    """None keeps the full debit, unverified. An inconsistent breakdown must never generate a guessed credit.

    `doubtful` is a total the feed itself contradicts: no outside part can be checked against it.
    """
    if payments is None or payments == []:
        return None
    if not isinstance(payments, list):
        return REVIEW
    result = REVIEW if doubtful else _breakdown(payments, source)
    if result.external is not None:
        return result
    methods = [p.get("method") if isinstance(p, dict) else None for p in payments]
    if all(method == "BALANCE" for method in methods):
        return None  # nothing came from outside, so there is no credit to doubt
    if all(isinstance(method, str) and method.strip().upper() not in ("", "BALANCE") for method in methods):
        return Funding(None, reported_only_non_balance=True)
    return result


def _breakdown(payments: list[Any], source: Amount) -> Funding:
    """Validate the complete payment list before allocating an amount."""
    total = external = Decimal(0)
    methods: set[str] = set()
    seen: set[int] = set()
    for payment in payments:
        if not isinstance(payment, dict) or payment.get("currency") != source.currency:
            return REVIEW
        if "id" in payment:
            key = payment["id"]
            if type(key) is not int or key in seen:
                return REVIEW
            seen.add(key)
        method, raw = payment.get("method"), payment.get("amount")
        # WiseClient decodes JSON numbers as int or Decimal. Reject booleans and text.
        if isinstance(raw, bool) or not isinstance(raw, (int, Decimal)):
            return REVIEW
        amount = Decimal(raw)
        if not valid_amount(amount) or amount > source.value:
            return REVIEW
        total += amount
        if method == "BALANCE":
            continue
        if not isinstance(method, str) or method not in EXTERNAL_METHODS:
            return REVIEW
        methods.add(method)
        external += amount
    # The feed includes any fee. Don't assign a missing fee to one of several payers.
    if total != source.value:
        return REVIEW
    return Funding(external, tuple(sorted(methods)))
