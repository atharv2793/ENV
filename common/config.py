

"""Simulator plant configuration (stations, parameter templates, simulation settings).
Real sites do not use this file; they use config/sites and config/devices."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml

# Status codes used by the simulator and the database
STATUS_VALID = "U"          # Usable
STATUS_CALIBRATION = "C"    # Calibration (span)
STATUS_MAINTENANCE = "M"    # Maintenance
STATUS_FAULT = "F"          # Faulty / no data
STATUS_ZERO = "Z"           # Zero calibration
STATUS_DRIFT = "D"          # Calibration drift (post-calibration recovery)
VALID_STATUS_CODES = frozenset({"U", "C", "Z", "M", "D", "F"})


@dataclass(frozen=True)
class ParameterConfig:
    name: str
    param_id: str
    analyser_id: str
    unit: str
    baseline: float
    min_val: float
    max_val: float
    calib_value: float
    noise_sd: float
    drift_sd: float
    reversion: float
    load_follow: bool


@dataclass(frozen=True)
class StationConfig:
    station_id: str
    monitoring_type: str            # "STACK" or "EFFLUENT"
    params: tuple


@dataclass(frozen=True)
class Channel:
    index: int
    channel_no: str                 # "01".."99"
    station: StationConfig
    param: ParameterConfig


@dataclass(frozen=True)
class CalibrationEvent:
    station_id: str
    start_s: int
    duration_s: int
    recovery_s: int
    kind: str = "SPAN"              # "ZERO" or "SPAN"


@dataclass(frozen=True)
class SimulationConfig:
    poll_seconds: int
    gap_probability: float
    outage_probability_per_minute: float
    outage_seconds: tuple
    calibration_events: tuple
    seed: Optional[int]
    das_mode: str = "das_averages"      # das_averages | instant | period_15m | period_1h | period_n
    status_encoding: str = "code"       # code | bits
    das_period_minutes: int = 0         # period_n: publish averages every N minutes


@dataclass(frozen=True)
class PlantConfig:
    name: str
    timezone: str
    simulation: SimulationConfig
    stations: tuple
    channels: tuple


def _make_param(p: dict, prefix: str) -> ParameterConfig:
    return ParameterConfig(
        name=p["name"],
        param_id=p["param_id"],
        analyser_id=f"{prefix}_{p['analyser']}",
        unit=p["unit"],
        baseline=float(p["baseline"]),
        min_val=float(p["min"]),
        max_val=float(p["max"]),
        calib_value=float(p["calib"]),
        noise_sd=float(p.get("noise", 0.0)),
        drift_sd=float(p.get("drift", 0.0)),
        reversion=float(p.get("reversion", 0.02)),
        load_follow=bool(p.get("load_follow", False)),
    )


def load_plant_config(path: str | Path) -> PlantConfig:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))

    stations = []
    for s in raw["stations"]:
        params = tuple(_make_param(p, s["analyser_prefix"]) for p in raw["templates"][s["template"]])
        stations.append(StationConfig(
            station_id=s["id"],
            monitoring_type=s["type"],
            params=params,
        ))

    channels = []
    for st in stations:
        for p in st.params:
            idx = len(channels)
            channels.append(Channel(index=idx, channel_no=f"{idx + 1:02d}", station=st, param=p))
    if len(channels) > 99:
        raise ValueError("channel numbers are two digits, so the maximum is 99 channels")

    sim = raw["simulation"]
    events = tuple(
        CalibrationEvent(
            station_id=e["station"],
            start_s=int(e["start_s"]),
            duration_s=int(e["duration_s"]),
            recovery_s=int(e.get("recovery_s", 30)),
            kind=str(e.get("kind", "SPAN")).upper(),
        )
        for e in sim.get("calibration_schedule", [])
    )
    simulation = SimulationConfig(
        poll_seconds=int(sim["poll_seconds"]),
        gap_probability=float(sim["gap_probability"]),
        outage_probability_per_minute=float(sim["outage_probability_per_minute"]),
        outage_seconds=(int(sim["outage_seconds"][0]), int(sim["outage_seconds"][1])),
        calibration_events=events,
        seed=sim.get("seed"),
        das_mode=str(sim.get("das_mode", "das_averages")),
        status_encoding=str(sim.get("status_encoding", "code")),
        das_period_minutes=int(sim.get("das_period_minutes") or 0),
    )

    return PlantConfig(
        name=raw["plant"]["name"],
        timezone=raw["plant"]["timezone"],
        simulation=simulation,
        stations=tuple(stations),
        channels=tuple(channels),
    )