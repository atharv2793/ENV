"""Period codes shared by the reader, the ingester and (later) reports.

A DAS can publish averages every N minutes, where N divides one hour evenly:
2, 3, 4, 5, 6, 10, 12, 15, 20, 30 or 60. The code of a period is "1m", "<N>m" or "1h"
(60 minutes is always "1h", never "60m").

Where each DAS period is stored:
- 1m  -> minute_values         (as before)
- 15m -> das_block_values      (as before)
- 1h  -> hourly_values         (migration 003)
- any other N -> das_period_values (migration 004)
"""
from __future__ import annotations

# Every N a DAS may publish averages for (das_type period_n). Divides 60, so every period
# starts on the same clock slots each hour.
DAS_PERIOD_CHOICES = (2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60)

PERIOD_1MIN = "1m"
PERIOD_15MIN = "15m"
PERIOD_1HOUR = "1h"


def period_code(minutes: int) -> str:
    """'1m', '<N>m' or '1h' for a period length in minutes."""
    minutes = int(minutes)
    if minutes == 60:
        return PERIOD_1HOUR
    if minutes == 1 or minutes in DAS_PERIOD_CHOICES:
        return f"{minutes}m"
    raise ValueError(f"unsupported period of {minutes} minutes "
                     f"(allowed: 1 or {', '.join(map(str, DAS_PERIOD_CHOICES))})")


def period_minutes(code: str) -> int:
    """Length in minutes of a period code; ValueError for an unknown code."""
    text = str(code)
    if text == PERIOD_1HOUR:
        return 60
    if text.endswith("m") and text[:-1].isdigit():
        minutes = int(text[:-1])
        if minutes == 1 or (minutes in DAS_PERIOD_CHOICES and minutes != 60):
            return minutes
    raise ValueError(f"unknown period {code!r}")


def is_period(code: str) -> bool:
    try:
        period_minutes(code)
    except ValueError:
        return False
    return True


def is_other_period(code: str) -> bool:
    """A DAS period with no table of its own before migration 004 (not 1m, 15m or 1h)."""
    return is_period(code) and code not in (PERIOD_1MIN, PERIOD_15MIN, PERIOD_1HOUR)


# ---- report periods ---------------------------------------------------------------------
# What reports offer, finest first. A period is available only when it equals, or is a
# whole multiple of, what the DAS sends (owner decision 2026-12-23: never estimated).
REPORT_PERIODS = ("1m", "15m", "30m", "1h", "8h", "1d", "1mo", "1y")
REPORT_MINUTES = {"1m": 1, "15m": 15, "30m": 30, "1h": 60, "8h": 480, "1d": 1440}
REPORT_LABELS = {"1m": "1-minute", "15m": "15-minute", "30m": "30-minute", "1h": "1-hour",
                 "8h": "8-hour", "1d": "1-day", "1mo": "1-month", "1y": "1-year"}


def period_label(code: str) -> str:
    if code in REPORT_LABELS:
        return REPORT_LABELS[code]
    return f"{period_minutes(code)}-minute"


def report_available(code: str, das_minutes: int) -> bool:
    """Can this report period be made honestly from values of das_minutes?"""
    if code in ("1mo", "1y"):
        return 1440 % das_minutes == 0
    if code not in REPORT_MINUTES:                 # the DAS's own N-minute period
        return period_minutes(code) == das_minutes
    return REPORT_MINUTES[code] % das_minutes == 0


def unavailable_reason(code: str, das_minutes: int):
    """Why a report period cannot be shown for this DAS, or None when it can."""
    if report_available(code, das_minutes):
        return None
    sends = period_label(period_code(das_minutes))
    if REPORT_MINUTES.get(code, 0) < das_minutes:
        return (f"{period_label(code)} values are not available: this DAS sends "
                f"{sends} values, and a shorter period cannot be made from them.")
    return (f"{period_label(code)} values are not available: this DAS sends {sends} values, "
            f"which do not fit evenly into {period_label(code)} periods.")


def report_periods(das_minutes: int) -> list:
    """Every period a report can offer for this DAS (available or not), finest first. The
    DAS's own period is added when it is not one of the standard ones (e.g. 10-minute)."""
    own = period_code(das_minutes)
    out = list(REPORT_PERIODS)
    if own not in out:
        out.insert(1, own)
    return out
