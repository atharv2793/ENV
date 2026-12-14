"""Plant process model: mean-reverting readings, load-correlated stack gases,
sensor noise, calibration windows, post-calibration recovery and communication outages."""
from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Optional

from common.config import (
    PlantConfig,
    STATUS_CALIBRATION,
    STATUS_FAULT,
    STATUS_MAINTENANCE,
    STATUS_VALID,
)


@dataclass
class RawSample:
    value: Optional[float]   # None = no data
    hint: str                # sensor-side status: U, C, M or D


class PlantSimulator:
    def __init__(self, plant: PlantConfig):
        self.plant = plant
        self.cfg = plant.simulation
        self.rng = random.Random(self.cfg.seed)
        self.t = 0.0  # simulated seconds

        # True (noise-free) process value per channel
        self.true = {ch.index: ch.param.baseline for ch in plant.channels}

        # Communication outage end time per station
        self.outage_until = {st.station_id: -1.0 for st in plant.stations}

        # Flow channel per station, used to correlate stack gases with load
        self._flow = {}
        for ch in plant.channels:
            if ch.param.name == "FLOW":
                self._flow[ch.station.station_id] = (ch.index, ch.param.baseline)

    # ---- process model ----------------------------------------------------

    def _flow_ratio(self, station_id: str) -> float:
        if station_id not in self._flow:
            return 1.0
        idx, base = self._flow[station_id]
        return self.true[idx] / base

    def step(self, dt: float = 1.0) -> None:
        self.t += dt
        self._maybe_start_outage(dt)

        for ch in self.plant.channels:
            p = ch.param
            target = p.baseline
            if p.load_follow:
                target = p.baseline * self._flow_ratio(ch.station.station_id)

            x = self.true[ch.index]
            x += p.reversion * (target - x) + self.rng.gauss(0.0, p.drift_sd)
            self.true[ch.index] = min(max(x, p.min_val), p.max_val)

    def _maybe_start_outage(self, dt: float) -> None:
        if self.rng.random() < self.cfg.outage_probability_per_minute * dt / 60.0:
            station = self.rng.choice(self.plant.stations)
            low, high = self.cfg.outage_seconds
            self.outage_until[station.station_id] = self.t + self.rng.uniform(low, high)

    def _event_mode(self, station_id: str) -> str:
        for ev in self.cfg.calibration_events:
            if ev.station_id != station_id:
                continue
            if ev.start_s <= self.t < ev.start_s + ev.duration_s:
                return STATUS_CALIBRATION
            end = ev.start_s + ev.duration_s
            if end <= self.t < end + ev.recovery_s:
                return STATUS_MAINTENANCE   # post-calibration recovery
        return STATUS_VALID

    # ---- what the analysers report -----------------------------------------

    def sample(self) -> dict:
        out = {}
        for ch in self.plant.channels:
            st_id = ch.station.station_id
            p = ch.param

            if self.t < self.outage_until[st_id]:
                out[ch.index] = RawSample(None, STATUS_FAULT)
                continue

            mode = self._event_mode(st_id)
            if mode == STATUS_CALIBRATION:
                out[ch.index] = RawSample(p.calib_value, STATUS_CALIBRATION)
                continue

            if self.rng.random() < self.cfg.gap_probability:
                out[ch.index] = RawSample(None, STATUS_FAULT)
                continue

            measured = self.true[ch.index] + self.rng.gauss(0.0, p.noise_sd)
            out[ch.index] = RawSample(measured, mode)
        return out