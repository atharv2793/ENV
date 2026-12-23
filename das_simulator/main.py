

"""Run the DAS simulator: plant model + DAS engine + Modbus TCP server.

    python -m das_simulator.main --port 5020
"""
import argparse
import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from common import register_map as rm
from common.config import load_plant_config
from common.state_rules import DATA_RULES_FILE, load_rules_file
from das_simulator.das_engine import DasEngine
from das_simulator.modbus_server import ModbusDatastore, run_server
from das_simulator.simulator import PlantSimulator

log = logging.getLogger("das")


async def simulation_loop(sim: PlantSimulator, das: DasEngine, poll_seconds: int, tz: ZoneInfo) -> None:
    while True:
        das.process_poll(sim.sample(), datetime.now(tz))
        await asyncio.sleep(poll_seconds)
        for _ in range(poll_seconds):
            sim.step(1.0)


async def main() -> None:
    parser = argparse.ArgumentParser(description="DAS simulator (Modbus TCP)")
    parser.add_argument("--config", default="config/plant_config.yaml")
    parser.add_argument("--rules", default=str(DATA_RULES_FILE), help="data rules file")
    parser.add_argument("--timezone", default="Asia/Kolkata")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=5020)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    plant = load_plant_config(args.config)
    rules = load_rules_file(args.rules, args.timezone)
    tz = ZoneInfo(rules.timezone)

    datastore = ModbusDatastore(rm.register_count(len(plant.channels)))
    das = DasEngine(plant, rules, datastore.write)
    sim = PlantSimulator(plant)

    log.info("DAS simulator on %s:%d - %d stations, %d channels, rules %s",
             args.host, args.port, len(plant.stations), len(plant.channels), rules.state)

    await asyncio.gather(
        run_server(datastore, args.host, args.port),
        simulation_loop(sim, das, plant.simulation.poll_seconds, tz),
    )


if __name__ == "__main__":
    asyncio.run(main())