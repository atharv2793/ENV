"""Runs the simulator for one industry (scenario file). Same Modbus output as das_simulator.main,
plus the industry name and each station's process name, and the scenario's planned excursions and gaps.

    python -m das_simulator.run_scenario scenarios/distillery.yaml --port 5020
"""
import argparse
import asyncio
import logging
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from common import register_map as rm
from common.config import STATUS_FAULT, load_plant_config
from common.state_rules import load_state
from das_simulator import metadata_map as mm
from das_simulator.das_engine import DasEngine
from das_simulator.modbus_server import ModbusDatastore, run_server
from das_simulator.simulator import PlantSimulator, RawSample
from tools.build_scenario import resolve_scenario

log = logging.getLogger("scenario")


class PlannedEvents:
    """Applies the scenario's planned excursions and gaps to the simulator's raw samples."""

    def __init__(self, raw: dict, plant):
        channel_index = {(ch.station.station_id, ch.param.name): ch.index for ch in plant.channels}
        param_of = {(u["station"], p["pollutant"]): p["name"]
                    for u in raw["units_of_operation"] for p in u["parameters"]}

        def index(station, pollutant):
            return channel_index[(station, param_of[(station, pollutant)])]

        self.excursions = []   # (channel index, start_s, end_s, level)
        self.gaps = []         # (channel index, start_s, end_s)
        for e in raw.get("planned_excursions") or []:
            start = e["start_minute"] * 60
            self.excursions.append((index(e["station"], e["pollutant"]), start,
                                    start + e["duration_minutes"] * 60, float(e["level"])))
        for g in raw.get("planned_gaps") or []:
            start = g["start_minute"] * 60
            self.gaps.append((index(g["station"], g["pollutant"]), start,
                              start + g["duration_minutes"] * 60))

    def apply(self, t: float, samples: dict) -> dict:
        for idx, start, end, level in self.excursions:
            if start <= t < end and idx in samples:
                samples[idx] = RawSample(level, "U")
        for idx, start, end in self.gaps:
            if start <= t < end and idx in samples:
                samples[idx] = RawSample(None, STATUS_FAULT)
        return samples


async def simulation_loop(sim: PlantSimulator, das: DasEngine, events: PlannedEvents,
                          poll_seconds: int, tz: ZoneInfo) -> None:
    while True:
        raw = events.apply(sim.t, sim.sample())
        das.process_poll(raw, datetime.now(tz))
        await asyncio.sleep(poll_seconds)
        for _ in range(poll_seconds):
            sim.step(1.0)


async def main() -> None:
    ap = argparse.ArgumentParser(description="Industry simulator (stack and effluent) over Modbus TCP")
    ap.add_argument("scenario", help="scenario file, e.g. scenarios/distillery.yaml")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=5020)
    ap.add_argument("--config-dir", default=None,
                    help="isolated runtime directory from tools.build_scenario.write_scenario_runtime")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    raw = resolve_scenario(a.scenario)
    sc = raw["scenario"]
    if a.config_dir:
        plant_path = Path(a.config_dir) / "plant_config.yaml"
        if not plant_path.exists():
            raise SystemExit(f"missing runtime plant config: {plant_path}")
    else:
        # Writes config/plant_config.yaml, config/devices/simulator.yaml and config/sites/simulator_site.yaml
        subprocess.run([sys.executable, "-m", "tools.build_scenario", a.scenario,
                        "--port", str(a.port)], check=True)
        plant_path = Path("config/plant_config.yaml")
    plant = load_plant_config(plant_path)
    rules = load_state(sc["state"])
    n = len(plant.channels)

    process_of = {u["station"]: u["process"] for u in raw["units_of_operation"]}
    meta = [(ch.index, ch.station.station_id, ch.station.monitoring_type,
             process_of[ch.station.station_id]) for ch in plant.channels]

    size = max(rm.register_count(n), mm.total_register_count(n))
    datastore = ModbusDatastore(size)
    das = DasEngine(plant, rules, datastore.write)
    mm.write_metadata(datastore.write, sc["industry_name"], meta)
    sim = PlantSimulator(plant)
    events = PlannedEvents(raw, plant)

    log.info("Industry simulator: %s | %d stations | %d channels | state %s | port %d",
             sc["industry_name"], len(plant.stations), n, rules.state, a.port)
    log.info("Planned: %d excursions, %d gaps", len(events.excursions), len(events.gaps))

    await asyncio.gather(
        run_server(datastore, a.host, a.port),
        simulation_loop(sim, das, events, plant.simulation.poll_seconds, ZoneInfo(rules.timezone)),
    )


if __name__ == "__main__":
    asyncio.run(main())