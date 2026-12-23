"""Simulator Modbus register map: a DAS that publishes 1-minute and 15-minute values.

Per channel (CH_STRIDE = 10 registers):
  +0, +1  1-minute value           float32 (NaN when not usable)
  +2      1-minute status code     0=U 1=C 2=M 3=F 4=Z 5=D
  +3, +4  1-minute start time      uint32, Unix seconds (0 = none yet)
  +5, +6  15-minute value          float32
  +7      15-minute status code
  +8, +9  15-minute start time     uint32, Unix seconds (0 = none yet)

Global registers:
  9000  heartbeat (changes every poll)
  9001  minute sequence (changes every minute)
  9002  channel count
Units: 8 ASCII characters per channel, starting at UNIT_BASE.

Other simulated DAS types (plant simulation.das_mode) reuse these registers:
  instant     +0..+2 hold the live value and its status (time 0); nothing else
  period_15m  only the 15-minute registers
  period_1h   1-hour values in the 15-minute registers (+5..+9)
With simulation.status_encoding: bits the status registers hold bits (SIM_STATUS_BITS)
instead of codes.
"""
import struct

CH_BASE = 0
CH_STRIDE = 10
MIN_VAL, MIN_STATUS, MIN_TS = 0, 2, 3
BLK_VAL, BLK_STATUS, BLK_TS = 5, 7, 8

UNIT_BASE = 7000
UNIT_STRIDE = 4
UNIT_CHARS = 8

HEARTBEAT_REG = 9000
MINUTE_SEQ_REG = 9001
CHANNEL_COUNT_REG = 9002
SPARE_REGS = 100
NAN_BITS = 0x7FC00000

STATUS_TO_CODE = {"U": 0, "C": 1, "M": 2, "F": 3, "Z": 4, "D": 5}
CODE_TO_STATUS = {v: k for k, v in STATUS_TO_CODE.items()}
# Status bits (like a Fuji-type DAHS): bit 0 = valid; one problem bit per flag.
SIM_STATUS_BITS = {"U": 0, "F": 3, "D": 4, "C": 5, "M": 6, "Z": 7}
# Priority list for a device file: first set bit wins; bit 0 (U) must be set otherwise.
SIM_STATUS_BITS_PRIORITY = [{"bit": SIM_STATUS_BITS[f], "flag": f} for f in "FDCMZ"] + [
    {"bit": 0, "flag": "U"}]


def status_word(status: str, encoding: str = "code") -> int:
    """The status register value for a flag: a code, or one bit."""
    if encoding == "bits":
        return 1 << SIM_STATUS_BITS[status]
    return STATUS_TO_CODE[status]


def register_count(n_channels: int) -> int:
    return CHANNEL_COUNT_REG + 1 + SPARE_REGS


def ch_base(index: int) -> int:
    return CH_BASE + index * CH_STRIDE


def unit_addr(index: int) -> int:
    return UNIT_BASE + index * UNIT_STRIDE


def float_to_regs(value):
    """Split a float32 into two big-endian registers. None becomes NaN."""
    if value is None:
        bits = NAN_BITS
    else:
        bits = struct.unpack(">I", struct.pack(">f", value))[0]
    return bits >> 16, bits & 0xFFFF


def regs_to_float(hi: int, lo: int) -> float:
    bits = (hi << 16) | lo
    return struct.unpack(">f", struct.pack(">I", bits))[0]


def uint32_to_regs(value: int):
    return (value >> 16) & 0xFFFF, value & 0xFFFF