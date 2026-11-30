"""Local unlimited quota shim (no billing/credit gates in public edition)."""
from __future__ import annotations

from flask import Response, session


class QuotaReservation:
    """No-op reservation returned by ``reserve_quota`` in local mode."""

    __slots__ = ("feature_name", "info", "user_id")

    def __init__(self, feature_name: str, info: dict, user_id: int) -> None:
        self.feature_name = feature_name
        self.info = info
        self.user_id = user_id

    @property
    def credits_used(self) -> int:
        return 0

    def refund(self, detail: str) -> None:  # noqa: ARG002
        return


def reserve_quota(
    limit_key: str,
    *,
    credit_cost_key: str | None = None,  # noqa: ARG001
    feature_name: str | None = None,
) -> tuple[QuotaReservation, tuple[Response, int] | None]:
    """Always grant access in local single-user mode."""
    feature = feature_name or limit_key
    info = {"source": "local_unlimited", "credits_used": 0}
    user_id = session.get("user_id") or 1
    return QuotaReservation(feature, info, user_id), None


def enforce_daily_cap(
    limit_key: str,  # noqa: ARG001
    *,
    label: str | None = None,  # noqa: ARG001
) -> tuple[Response, int] | None:
    """No daily fair-use caps in local single-user mode."""
    return None
