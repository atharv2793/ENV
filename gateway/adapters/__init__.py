"""Modbus adapters: each one reads one kind of DAS and returns standard Readings.

- das_averages (default; every current site): the DAS publishes its own 1-minute values
  (and 15-minute / 1-hour values when it has them)
- instant: the DAS shows live values; the adapter makes the 1-minute averages
- period_15m / period_1h / period_n: the DAS publishes only 15-minute, only 1-hour or
  only N-minute values

The collector picks one per device profile (device das_type).
"""
from __future__ import annotations

from common.device_profile import DAS_INSTANT, DAS_PERIOD_15M, DAS_PERIOD_1H, DAS_PERIOD_N, SiteProfile
from gateway.adapters.das_averages import DasAveragesAdapter
from gateway.adapters.instant import InstantAdapter

__all__ = ["DasAveragesAdapter", "InstantAdapter", "make_adapter"]


def make_adapter(profile: SiteProfile, rules=None):
    """The adapter for a site's device (das_type; missing means das_averages)."""
    if profile.das_type == DAS_INSTANT:
        fraction = rules.minute_min_valid_fraction if rules is not None else 0.75
        return InstantAdapter(profile, fraction)
    if profile.das_type in (DAS_PERIOD_15M, DAS_PERIOD_1H, DAS_PERIOD_N):
        from gateway.adapters.period import PeriodAdapter
        return PeriodAdapter(profile)
    return DasAveragesAdapter(profile)
