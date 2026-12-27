"""Throttling helpers for the public loan API."""

from __future__ import annotations

from rest_framework.throttling import AnonRateThrottle


class LoanAnonRateThrottle(AnonRateThrottle):
    """Anonymous throttle with a safe default when InvenTree has no rate."""

    def get_rate(self):
        rates = getattr(self, "THROTTLE_RATES", None) or {}
        return rates.get(self.scope) or rates.get("anon") or "60/minute"
