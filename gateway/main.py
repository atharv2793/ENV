"""Gateway service: polls the DAS over Modbus TCP, normalises records and stores them in PostgreSQL."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from common import register_map as rm
from common.config import load_plant_config
from gateway.database import Database
from gateway.decoder import RecordNormalizer
from gateway.modbus_reader import ModbusReader
from gateway.rollup import floor_to_block, refresh_15min_blocks
from gateway.settings import GatewaySettings

log = logging.getLogger("gateway")


def read_minute_batch(reader: ModbusReader, n_channels: int):
    """Read all channel records. Accept them only if the batch counter did not change during the read."""
    for _ in range(3):
        before = reader.read(rm.BATCH_SEQ_REG, 1)[0]
        lines = [reader.read_text(rm.record_addr(i), rm.RECORD_REGS) for i in range(n_channels)]
        after = reader.read(rm.BATCH_SEQ_REG, 1)[0]
        if before == after:
            return before, lines
    raise RuntimeError("batch changed during every read attempt")


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = GatewaySettings()
    plant = load_plant_config(cfg.plant_config)
    tz = ZoneInfo(plant.timezone)
    n = len(plant.channels)

    normalizer = RecordNormalizer(plant)
    db = Database(cfg.db_dsn)
    reader = ModbusReader(cfg.das_host, cfg.das_port, cfg.das_unit_id)
    last_batch = None

    log.info("Gateway started: DAS %s:%d, %d channels", cfg.das_host, cfg.das_port, n)

    while True:
        try:
            reader.ensure_connected()

            das_channels = reader.read(rm.CHANNEL_COUNT_REG, 1)[0]
            if das_channels != n:
                raise RuntimeError(f"DAS serves {das_channels} channels, config has {n}")

            batch = reader.read(rm.BATCH_SEQ_REG, 1)[0]
            if batch and batch != last_batch:
                batch, lines = read_minute_batch(reader, n)

                readings = []
                for line in lines:
                    try:
                        readings.append(normalizer.normalize(line, batch))
                    except ValueError as exc:
                        log.warning("batch %s: skipped record: %s", batch, exc)

                db.insert_minutes(readings)

                # Only blocks that are fully in the past (2 min grace for late minutes)
                until = floor_to_block(datetime.now(tz) - timedelta(minutes=2), 15)
                refresh_15min_blocks(db.conn, plant.validity.block_min_valid_fraction,
                                     until - timedelta(hours=2), until)

                db.log_batch(batch, len(readings))
                last_batch = batch
                log.info("batch %s stored: %d records", batch, len(readings))

        except Exception as exc:
            log.error("cycle failed: %s", exc)
            try:
                db.rollback()
            except Exception:
                pass
            reader.close()

        time.sleep(cfg.poll_seconds)


if __name__ == "__main__":
    run()