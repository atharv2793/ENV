"""Loads a state's OCEMS rules from config/states/<state>.yaml.
Thresholds, block length and the O2 limit come from the state file, not from code."""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import yaml

STATES_DIR = Path(__file__).resolve().parent.parent / "config" / "states"
REQUIRED_FLAGS = ("valid", "calibration_span", "calibration_zero", "maintenance", "drift", "fault")
DB_FLAG_CODES = frozenset("UCZMDF")   # the database check constraints are built on these


@dataclass(frozen=True)
class StateRules:
    state: str
    timezone: str
    flags: dict
    minute_min_valid_fraction: float
    block_minutes: int
    block_min_valid_fraction: float
    block_grace_minutes: int
    o2_fault_limit: float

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


def load_state_rules(path) -> StateRules:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"state rules file not found: {p}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}

    flags = {k: str(v) for k, v in (raw.get("flags") or {}).items()}
    missing = [k for k in REQUIRED_FLAGS if k not in flags]
    if missing:
        raise ValueError(f"{p}: missing flags {missing}")
    codes = [flags[k] for k in REQUIRED_FLAGS]
    if len(codes) != 6 or set(codes) != DB_FLAG_CODES:
        raise ValueError(f"{p}: flag codes must be exactly {sorted(DB_FLAG_CODES)}; "
                         "changing them requires a database schema change")

    block = raw["block"]
    if block.get("align") != "clock":
        raise ValueError(f"{p}: only block.align: clock is supported")
    minutes = int(block["minutes"])
    if minutes <= 0 or 60 % minutes != 0:
        raise ValueError(f"{p}: block.minutes must divide 60")
    block_frac = float(block["min_valid_fraction"])
    if not 0 < block_frac <= 1:
        raise ValueError(f"{p}: block.min_valid_fraction must be in (0, 1]")

    return StateRules(
        state=str(raw["state"]),
        timezone=str(raw["timezone"]),
        flags=flags,
        minute_min_valid_fraction=float(raw["minute"]["min_valid_fraction"]),
        block_minutes=minutes,
        block_min_valid_fraction=block_frac,
        block_grace_minutes=int(block.get("grace_minutes", 2)),
        o2_fault_limit=float(raw["o2_correction"]["fault_limit"]),
    )


def load_state(name: str) -> StateRules:
    """'CPCB_MPCB' -> config/states/cpcb_mpcb.yaml"""
    return load_state_rules(STATES_DIR / f"{name.lower()}.yaml")


def list_state_files() -> list[Path]:
    """All state rule files in config/states (one file per state board)."""
    if not STATES_DIR.exists():
        return []
    return sorted(list(STATES_DIR.glob("*.yaml")) + list(STATES_DIR.glob("*.yml")))


def list_state_metadata() -> list[dict]:
    """Return [{name, file, board, geographic_states, timezone}] for every state file."""
    out = []
    for path in list_state_files():
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception:
            raw = {}
        geo = raw.get("geographic_states") or raw.get("states") or raw.get("geography") or []
        if isinstance(geo, str):
            geo = [geo]
        out.append({
            "name": str(raw.get("state") or path.stem.upper()),
            "file": str(path),
            "board": str(raw.get("board") or raw.get("state_board") or ""),
            "geographic_states": [str(x) for x in geo],
            "timezone": str(raw.get("timezone") or ""),
        })
    return out


def match_state_for_geography(geographic_state: str) -> str | None:
    """Map a company's geographic state (e.g. 'Karnataka') to a state rule file key.

    State files declare `geographic_states: [Karnataka]`; matching is case-insensitive.
    Returns the rules key (e.g. 'CPCB_KSPCB') or None when no file covers that state.
    """
    key = " ".join(str(geographic_state or "").strip().lower().split())
    if not key:
        return None
    for entry in list_state_metadata():
        candidates = [entry["name"], entry["board"], *entry["geographic_states"]]
        for cand in candidates:
            if " ".join(str(cand).strip().lower().split()) == key:
                return entry["name"]
    return None