"""Averaging rules shared by the simulator DAS and the collector.

One place for "when is an average valid, and which flag does it get when it is not":

- a 1-minute value is valid when valid samples / samples reach minute.min_valid_fraction
- a 15-minute value is valid with at least block_min_valid_count valid minutes (12 of 15)
- a 1-hour value is valid with at least hour.min_valid_blocks valid blocks (3 of 4)

Only U items with a number count as valid; the average is the mean of those. When the
result is not valid, it takes the most common non-U flag among its items (F when none).
Items are (value, flag) pairs.
"""
from __future__ import annotations

from collections import Counter
from typing import Optional

VALID, FAULT = "U", "F"


def _valid_values(items) -> list:
    return [v for v, flag in items if flag == VALID and v is not None]


def _invalid_flag(items) -> str:
    counts = Counter(flag for _, flag in items if flag != VALID)
    return counts.most_common(1)[0][0] if counts else FAULT


def minute_average(samples: list, min_valid_fraction: float,
                   expected: Optional[int] = None) -> tuple:
    """(value, flag) of one minute's samples. `expected` (samples a minute should have,
    when known) is used as the denominator if more than were received, so a minute with
    most polls missing is not valid."""
    if not samples:
        return None, FAULT
    valid = _valid_values(samples)
    total = max(len(samples), expected or 0)
    if valid and len(valid) / total >= min_valid_fraction:
        return sum(valid) / len(valid), VALID
    return None, _invalid_flag(samples)


def block_average(minutes: list, min_valid_count: int) -> tuple:
    """(value, flag) of one block's 1-minute values."""
    valid = _valid_values(minutes)
    if valid and len(valid) >= min_valid_count:
        return sum(valid) / len(valid), VALID
    return None, _invalid_flag(minutes)


def hour_average(blocks: list, min_valid_blocks: int) -> tuple:
    """(value, flag, valid block count) of one hour's 15-minute values."""
    valid = _valid_values(blocks)
    if valid and len(valid) >= min_valid_blocks:
        return sum(valid) / len(valid), VALID, len(valid)
    return None, _invalid_flag(blocks), len(valid)
