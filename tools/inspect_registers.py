# """Quick Modbus check of the DAS (alternative to the Protocol Inspector app).
# Run from the project root:  python -m tools.inspect_registers --port 5020
# """
# import argparse
# import math

# from common import register_map as rm
# from gateway.modbus_reader import ModbusReader


# def main() -> None:
#     p = argparse.ArgumentParser()
#     p.add_argument("--host", default="127.0.0.1")
#     p.add_argument("--port", type=int, default=5020)
#     p.add_argument("--unit", type=int, default=1)
#     p.add_argument("--show-records", type=int, default=2)
#     a = p.parse_args()

#     r = ModbusReader(a.host, a.port, a.unit)
#     r.ensure_connected()

#     n = r.read(rm.CHANNEL_COUNT_REG, 1)[0]
#     batch = r.read(rm.BATCH_SEQ_REG, 1)[0]
#     beat = r.read(rm.HEARTBEAT_REG, 1)[0]
#     print(f"Channels: {n}   Batch: {batch}   Heartbeat: {beat}")

#     print("\nLive values (channel, value, status):")
#     for i in range(n):
#         hi, lo, code, _ = r.read(rm.live_addr(i), rm.LIVE_STRIDE)
#         val = rm.regs_to_float(hi, lo)
#         shown = "blank" if math.isnan(val) else f"{val:.2f}"
#         print(f"  ch {i + 1:02d}  {shown:>12}  {rm.CODE_TO_STATUS[code]}")

#     print("\nLatest 1-minute records (raw ASCII):")
#     for i in range(min(a.show_records, n)):
#         print(" ", r.read_text(rm.record_addr(i), rm.RECORD_REGS))

#     r.close()


# if __name__ == "__main__":
#     main()


"""Quick Modbus check of the DAS (alternative to the Protocol Inspector app).
Run from the project root:  python -m tools.inspect_registers --port 5020
"""
import argparse
import math

from common import register_map as rm
from gateway.modbus_reader import ModbusReader


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=5020)
    p.add_argument("--unit", type=int, default=1)
    p.add_argument("--show-records", type=int, default=2)
    a = p.parse_args()

    r = ModbusReader(a.host, a.port, a.unit)
    r.ensure_connected()

    n = r.read(rm.CHANNEL_COUNT_REG, 1)[0]
    batch = r.read(rm.BATCH_SEQ_REG, 1)[0]
    beat = r.read(rm.HEARTBEAT_REG, 1)[0]
    print(f"Channels: {n}   Batch: {batch}   Heartbeat: {beat}")

    print("\nLive values (channel, value, status, unit):")
    for i in range(n):
        hi, lo, code, _ = r.read(rm.live_addr(i), rm.LIVE_STRIDE)
        val = rm.regs_to_float(hi, lo)
        shown = "blank" if math.isnan(val) else f"{val:.2f}"
        unit = r.read_text(rm.unit_addr(i), rm.UNIT_STRIDE).strip()
        print(f"  ch {i + 1:02d}  {shown:>12}  {rm.CODE_TO_STATUS[code]}  {unit}")

    print("\nLatest 1-minute records (raw ASCII):")
    for i in range(min(a.show_records, n)):
        print(" ", r.read_text(rm.record_addr(i), rm.RECORD_REGS))

    r.close()


if __name__ == "__main__":
    main()