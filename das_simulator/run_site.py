"""Runs the generic DAS simulator for one generated site config.

The plant profile is generated from an onboarded site file (tools/build_site_sim.py);
values are centred on the site's limits from the regulatory catalogue.

    python -m das_simulator.run_site --config-dir .runtime/sim/<site_id> --port 5020
"""
from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from common import register_map as rm
from common.config import load_plant_config
from common.device_profile import load_site_profile
from common.state_rules import load_data_rules
from das_simulator.das_engine import DasEngine
from das_simulator.modbus_server import ModbusDatastore, run_server
from das_simulator.simulator import PlantSimulator

log = logging.getLogger("site_sim")


async def simulation_loop(sim: PlantSimulator, das: DasEngine,
                          poll_seconds: int, tz: ZoneInfo) -> None:
    while True:
        das.process_poll(sim.sample(), datetime.now(tz))
        await asyncio.sleep(poll_seconds)
        for _ in range(poll_seconds):
            sim.step(1.0)


async def main() -> None:
    ap = argparse.ArgumentParser(description="Generic site simulator over Modbus TCP")
    ap.add_argument("--config-dir", required=True,
                    help="directory written by tools/build_site_sim.py")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=None,
                    help="Modbus TCP port (default: site/device connection port)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    config_dir = Path(args.config_dir)
    plant_path = config_dir / "plant_config.yaml"
    site_path = config_dir / "site.yaml"
    if not plant_path.exists() or not site_path.exists():
        raise SystemExit(f"missing generated simulator config in {config_dir}")

    profile = load_site_profile(site_path)
    port = int(args.port if args.port is not None else profile.connection.port)
    plant = load_plant_config(plant_path)
    rules = load_data_rules(profile.timezone)
    tz = ZoneInfo(profile.timezone or rules.timezone)
    n = len(plant.channels)

    datastore = ModbusDatastore(rm.register_count(n))
    das = DasEngine(plant, rules, datastore.write, mode=plant.simulation.das_mode,
                    status_encoding=plant.simulation.status_encoding,
                    period_minutes=plant.simulation.das_period_minutes)
    sim = PlantSimulator(plant)

    log.info("Site simulator: %s (%s) | %d stations | %d channels | state %s | port %d | "
             "DAS mode %s, status %s", profile.name, profile.site_id, len(plant.stations), n,
             rules.state, port, plant.simulation.das_mode, plant.simulation.status_encoding)

    await asyncio.gather(
        run_server(datastore, args.host, port),
        simulation_loop(sim, das, plant.simulation.poll_seconds, tz),
    )


if __name__ == "__main__":
    asyncio.run(main())
