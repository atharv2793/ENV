# """Modbus holding-register map. The DAS and the gateway must both use this file."""
# import struct

# LIVE_BASE = 0            # 4 registers per channel: float_hi, float_lo, status_code, spare
# LIVE_STRIDE = 4

# RECORD_BASE = 1000       # ASCII 115-char record + newline = 116 bytes = 58 registers
# RECORD_STRIDE = 60
# RECORD_REGS = 58

# HEARTBEAT_REG = 997      # increments on every DAS poll
# BATCH_SEQ_REG = 998      # increments on every 1-minute flush (written after the records)
# CHANNEL_COUNT_REG = 999  # number of channels served

# SPARE_REGS = 100
# NAN_BITS = 0x7FC00000    # used for "no value" in the live float block

# STATUS_TO_CODE = {"U": 0, "C": 1, "M": 2, "D": 3}
# CODE_TO_STATUS = {v: k for k, v in STATUS_TO_CODE.items()}


# def register_count(n_channels: int) -> int:
#     return RECORD_BASE + n_channels * RECORD_STRIDE + SPARE_REGS


# def live_addr(index: int) -> int:
#     return LIVE_BASE + index * LIVE_STRIDE


# def record_addr(index: int) -> int:
#     return RECORD_BASE + index * RECORD_STRIDE


# def float_to_regs(value):
#     """Split a float32 into two big-endian registers. None becomes NaN."""
#     if value is None:
#         bits = NAN_BITS
#     else:
#         bits = struct.unpack(">I", struct.pack(">f", value))[0]
#     return bits >> 16, bits & 0xFFFF


# def regs_to_float(hi: int, lo: int) -> float:
#     bits = (hi << 16) | lo
#     return struct.unpack(">f", struct.pack(">I", bits))[0]



"""Modbus holding-register map. The DAS and the gateway must both use this file."""
import struct

LIVE_BASE = 0            # 4 registers per channel: float_hi, float_lo, status_code, spare
LIVE_STRIDE = 4

RECORD_BASE = 1000       # ASCII 115-char record + newline = 116 bytes = 58 registers
RECORD_STRIDE = 60
RECORD_REGS = 58

UNIT_BASE = 7000         # ASCII unit text per channel, 8 characters = 4 registers
UNIT_STRIDE = 4
UNIT_CHARS = 8

HEARTBEAT_REG = 997      # increments on every DAS poll
BATCH_SEQ_REG = 998      # increments on every 1-minute flush (written after the records)
CHANNEL_COUNT_REG = 999  # number of channels served

SPARE_REGS = 100
NAN_BITS = 0x7FC00000    # used for "no value" in the live float block

STATUS_TO_CODE = {"U": 0, "C": 1, "M": 2, "F": 3, "Z": 4, "D": 5}
CODE_TO_STATUS = {v: k for k, v in STATUS_TO_CODE.items()}


def register_count(n_channels: int) -> int:
    return UNIT_BASE + n_channels * UNIT_STRIDE + SPARE_REGS


def live_addr(index: int) -> int:
    return LIVE_BASE + index * LIVE_STRIDE


def record_addr(index: int) -> int:
    return RECORD_BASE + index * RECORD_STRIDE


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