"""Data rules: how DAS 1-minute and 15-minute values are validated.

One universal file, config/data_rules.yaml, for every site in any country: status flags,
the 1-minute validity threshold, the block length and the block validity threshold. The
timezone comes from the site (onboarding Step 1), not from this file.

Older site files still carry ``state: CPCB_MPCB``; that value is no longer used.
(The module keeps its old name so existing imports keep working.)
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DATA_RULES_FILE = Path(__file__).resolve().parent.parent / "config" / "data_rules.yaml"
RULES_NAME = "UNIVERSAL"
REQUIRED_FLAGS = ("valid", "calibration_span", "calibration_zero", "maintenance", "drift", "fault")
DB_FLAG_CODES = frozenset("UCZMDF")   # the database check constraints are built on these

# Longer periods the collector builds (and month / year worked out in reports). Each is valid
# when this share of its pieces is valid. Defaults: 75 %, like the 15-minute block.
#   1h  only when made from N-minute DAS values (from 15-min blocks: hour.min_valid_blocks)
#   30m from 1-min, 15-min or N-minute values
#   8h  from 1-hour values, fixed windows 00-08, 08-16, 16-24 (site time)
#   1d  from 1-hour values
#   1mo / 1y from daily values (calendar month / year)
BUILT_PERIODS = ("30m", "1h", "8h", "1d", "1mo", "1y")
DEFAULT_PERIOD_FRACTION = 0.75


@dataclass(frozen=True)
class DataRules:
    name: str
    timezone: str
    flags: dict
    minute_min_valid_fraction: float
    block_minutes: int
    block_min_valid_fraction: float
    block_grace_minutes: int
    hour_min_valid_blocks: int = 3
    period_fractions: dict = field(default_factory=dict)   # code -> min valid fraction

    def period_fraction(self, code: str) -> float:
        return float(self.period_fractions.get(code, DEFAULT_PERIOD_FRACTION))

    def period_min_valid(self, code: str, expected: int) -> int:
        """Valid pieces a period needs: fraction x expected, rounded up (0.75 x 24 = 18)."""
        return max(1, math.ceil(round(self.period_fraction(code) * expected, 9)))

    @property
    def blocks_per_hour(self) -> int:
        return 60 // self.block_minutes

    @property
    def state(self) -> str:          # older name, still used in log lines
        return self.name

    @property
    def summary(self) -> str:
        return (f"{self.block_minutes}-min blocks, valid with ≥ {self.block_min_valid_count} of "
                f"{self.block_minutes} valid minutes")

    @property
    def valid_code(self) -> str:
        return self.flags["valid"]

    @property
    def fault_code(self) -> str:
        return self.flags["fault"]

    @property
    def block_min_valid_count(self) -> int:
        """Minimum valid minutes in a block, rounded up (0.75 x 15 = 11.25 -> 12)."""
        return math.ceil(round(self.block_min_valid_fraction * self.block_minutes, 9))


StateRules = DataRules     # older name


def rules_from_dict(raw: dict, timezone: str = "UTC", name: str = RULES_NAME, where: str = "data rules") -> DataRules:
    raw = raw or {}
    flags = {k: str(v) for k, v in (raw.get("flags") or {}).items()}
    missing = [k for k in REQUIRED_FLAGS if k not in flags]
    if missing:
        raise ValueError(f"{where}: missing flags {missing}")
    codes = [flags[k] for k in REQUIRED_FLAGS]
    if len(codes) != 6 or set(codes) != DB_FLAG_CODES:
        raise ValueError(f"{where}: flag codes must be exactly {sorted(DB_FLAG_CODES)}; "
                         "changing them requires a database schema change")

    block = raw.get("block") or {}
    if block.get("align", "clock") != "clock":
        raise ValueError(f"{where}: only block.align: clock is supported")
    minutes = int(block.get("minutes", 15))
    if minutes <= 0 or 60 % minutes != 0:
        raise ValueError(f"{where}: block.minutes must divide 60")
    block_frac = float(block.get("min_valid_fraction", 0.75))
    if not 0 < block_frac <= 1:
        raise ValueError(f"{where}: block.min_valid_fraction must be in (0, 1]")
    minute_frac = float((raw.get("minute") or {}).get("min_valid_fraction", 0.75))
    if not 0 < minute_frac <= 1:
        raise ValueError(f"{where}: minute.min_valid_fraction must be in (0, 1]")

    hour_blocks = int((raw.get("hour") or {}).get("min_valid_blocks", 3))
    if not 1 <= hour_blocks <= 60 // minutes:
        raise ValueError(f"{where}: hour.min_valid_blocks must be 1-{60 // minutes}")

    fractions = {}
    for code, opts in ((raw.get("periods") or {})).items():
        code = str(code)
        if code not in BUILT_PERIODS:
            raise ValueError(f"{where}: periods.{code} is not one of {list(BUILT_PERIODS)}")
        frac = float((opts or {}).get("min_valid_fraction", DEFAULT_PERIOD_FRACTION))
        if not 0 < frac <= 1:
            raise ValueError(f"{where}: periods.{code}.min_valid_fraction must be in (0, 1]")
        fractions[code] = frac

    return DataRules(
        name=name,
        timezone=str(timezone or "UTC"),
        flags=flags,
        minute_min_valid_fraction=minute_frac,
        block_minutes=minutes,
        block_min_valid_fraction=block_frac,
        block_grace_minutes=int(block.get("grace_minutes", 2)),
        hour_min_valid_blocks=hour_blocks,
        period_fractions=fractions,
    )


def load_rules_file(path, timezone: str = "UTC") -> DataRules:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"data rules file not found: {p}")
    return rules_from_dict(yaml.safe_load(p.read_text(encoding="utf-8")) or {}, timezone, where=str(p))


def load_data_rules(timezone: str = "UTC") -> DataRules:
    """The universal data rules, with the site's timezone."""
    return load_rules_file(DATA_RULES_FILE, timezone)


def load_state(_name=None, timezone: str = "UTC") -> DataRules:
    """Older entry point: the site's old state value is ignored (one universal rule set)."""
    return load_data_rules(timezone)


load_state_rules = load_rules_file      # older name
