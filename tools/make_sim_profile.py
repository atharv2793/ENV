"""Generates the simulator's device file and site file.
The device exposes 1-minute and 15-minute values, like a real DAS.

    python -m tools.make_sim_profile
"""
from pathlib import Path

import yaml

from common import register_map as rm
from common.config import load_plant_config

STATUS_MAP = {0: "U", 1: "C", 2: "M", 3: "F", 4: "Z", 5: "D"}


def _value_tag(key, address, status_address, lo, hi):
    return {
        "key": key, "address": address, "count": 2, "datatype": "float32", "word_order": "big",
        "status_address": status_address, "status_map": dict(STATUS_MAP), "min": lo, "max": hi,
    }


def _time_tag(key, address):
    return {"key": key, "address": address, "count": 2, "datatype": "uint32", "word_order": "big"}


def main() -> None:
    plant = load_plant_config("config/plant_config.yaml")

    tags, channels = [], []
    for ch in plant.channels:
        base = f"ch{ch.channel_no}"
        b = rm.ch_base(ch.index)
        lo, hi = ch.param.min_val, ch.param.max_val
        tags += [
            _value_tag(f"{base}_min", b + rm.MIN_VAL, b + rm.MIN_STATUS, lo, hi),
            _time_tag(f"{base}_min_ts", b + rm.MIN_TS),
            _value_tag(f"{base}_blk", b + rm.BLK_VAL, b + rm.BLK_STATUS, lo, hi),
            _time_tag(f"{base}_blk_ts", b + rm.BLK_TS),
        ]
        channels.append({
            "station": ch.station.station_id,
            "type": ch.station.monitoring_type,
            "parameter": ch.param.name,
            "unit": ch.param.unit,
            "minute": f"{base}_min",
            "minute_ts": f"{base}_min_ts",
            "block": f"{base}_blk",
            "block_ts": f"{base}_blk_ts",
        })

    device = {
        "device": {
            "name": "DAS simulator (1-min and 15-min values)",
            "connection": {"type": "tcp", "host": "127.0.0.1", "port": 5020, "timeout_s": 3, "unit_id": 1},
            "polling": {"interval_s": 10, "retries": 3, "backoff_s": 1},
        },
        "tags": tags,
    }
    site = {
        "site": {
            "name": "Simulator test site",
            "state": "CPCB_MPCB",
            "timezone": plant.timezone,
            "device": "simulator",
        },
        "channels": channels,
    }

    Path("config/devices").mkdir(parents=True, exist_ok=True)
    Path("config/sites").mkdir(parents=True, exist_ok=True)
    with open("config/devices/simulator.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(device, f, sort_keys=False, allow_unicode=True)
    with open("config/sites/simulator_site.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(site, f, sort_keys=False, allow_unicode=True)

    print(f"Wrote {len(tags)} tags to config/devices/simulator.yaml")
    print(f"Wrote {len(channels)} channels to config/sites/simulator_site.yaml")


if __name__ == "__main__":
    main()