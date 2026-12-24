"""Reads a site once and prints what the DAS publishes. Stores nothing.

    python -m tools.new_site <site_id> [--device <DAS>]      (the site comes from the database)
"""
import sys

from common.state_rules import load_data_rules
from gateway.modbus_source import ModbusSource


def _fmt(v) -> str:
    return "blank" if v is None else f"{v:.2f}"


def _t(dt) -> str:
    return dt.strftime("%H:%M") if dt is not None else "-"


def main() -> None:
    from gateway.collector import device_profile
    from storage.site_config import load_site_config
    args = sys.argv[1:]
    if not args:
        print("usage: python -m tools.new_site <site_id> [--device <DAS>]")
        sys.exit(1)
    device = args[args.index("--device") + 1] if "--device" in args else None
    site = device_profile(load_site_config(args[0]), device)
    rules = load_data_rules(site.timezone)
    c = site.connection

    print(f"Site: {site.site_id} ({site.name}) | device: {site.device} | data rules: {rules.summary}")
    print(f"Connection: {c.type} {c.host or c.serial_port} port {c.port}, unit {c.unit_id}\n")

    source = ModbusSource(site)
    try:
        readings = source.read_snapshot()
    finally:
        source.close()

    print(f"{'station':<18}{'param':<7}{'1-min':>10} {'flag':<5}{'time':<6}"
          f"{'15-min':>10} {'flag':<5}{'time':<6}{'unit':<9}error")
    for r in readings:
        print(f"{r.station_id:<18}{r.parameter:<7}{_fmt(r.minute_value):>10} {r.minute_status:<5}"
              f"{_t(r.minute_start):<6}{_fmt(r.block_value):>10} {r.block_status:<5}"
              f"{_t(r.block_start):<6}{r.unit:<9}{r.error or ''}")

    usable = sum(1 for r in readings if r.minute_status == "U")
    print(f"\n{usable}/{len(readings)} channels have a usable 1-minute value. "
          "Compare with the DAS's own screen before going live.")


if __name__ == "__main__":
    main()